# scripts/lint: diff-aware repo lint

> **For developers and coding agents.** Run `python scripts/ci/run-lint`
> (the same as `python scripts/lint/run.py --diff origin/v2`) before you
> finish a change; it is gating in `.github/workflows/run-lint.yml`. The
> other quality gates (API surface check, adversarial suites) are described
> in [tests/README-adversarial-framework.md](../../tests/README-adversarial-framework.md)
> and [tests/adversarial/README.md](../../tests/adversarial/README.md).

This lint is deterministic and uses only the standard library. Its rules
come from a year of pull request reviews. The goal is that a change, often
written by a coding agent with no project context, fails fast on things a
reviewer would otherwise flag by hand. It runs on Python 3.9 and later and
needs nothing beyond `git`.

Checks ruff already has (unused imports and variables, `return` in
`finally`, lazy `prompt_toolkit` imports, blackbox imports) are configured
in `pyproject.toml` and enforced on changed lines by `scripts/ci/run-ruff`;
these rules cover what ruff can't express.

## Running it

```bash
# Default: what the working tree changes against merge-base(origin/v2, HEAD).
# Committed, staged, unstaged and untracked files are all included.
python scripts/lint/run.py

python scripts/lint/run.py --diff HEAD        # only uncommitted work
python scripts/lint/run.py --diff upstream/v2 # another base ref
python scripts/lint/run.py --all              # the whole tree (legacy debt)
python scripts/lint/run.py --rule license-header-new-files --rule no-sys-exit-in-customizations
python scripts/lint/run.py --all awscli/customizations/s3   # restrict paths
python scripts/lint/run.py --format json      # for agents and CI
python scripts/lint/run.py --list             # rules, scope, evidence PRs
python scripts/lint/run.py --list --format json   # includes the rationale
```

Text output prints one line per violation on stdout:

```
path:line:col: RULE-ID message (fix: hint)
```

A summary goes to stderr. Warnings print as `RULE-ID warning: message`.

Exit status:
* 0: no errors (warnings may be present).
* 1: at least one error.
* 2: usage error or git error, for example an unknown rule or a base ref that
  has not been fetched.

`--no-untracked` ignores untracked files. `--repo PATH` lints another checkout
or worktree using these rules.

The changelog check is not a lint rule: it is about the pull request, not
the code, and runs separately (`scripts/ci/run-changelog-check`).

## Diff scoping

Every rule declares one of two modes:

* `diff_only = True`. In `--diff` mode the rule reports only what the change
  introduced. The `diff_scope` attribute says how that is decided:
  * `lines` (default): keep violations on added lines. In a new file, every
    line counts as added.
  * `file`: every changed file is checked in full. The rule can call
    `ctx.is_added(line)` for finer control. Example: the final-newline check
    always applies to a touched file, while the trailing-whitespace check
    only applies to added lines.
  * `new-vs-base`: the rule also runs on the merge-base version of the file.
    Violations whose `key` already existed there are dropped. This catches,
    for example, an import that became unused because the change deleted its
    last use.
* `diff_only = False`. The rule is enforced on every file it checks. In
  `--diff` mode that is every changed file in scope, and every violation in
  those files is reported.

In `--diff` mode only changed files are read. `--all` ignores the diff and
treats every line as added.

The diff library (`lint/diffscope.py`) provides:
* `merge_base`.
* `collect_changes`, which returns `{path: FileChange}`. Each `FileChange` has
  a `status` (A, M, R or D), `old_path` for renames, `added` (the set of added
  line numbers, from `git diff -U0`) and `removed` (the removed line texts).
* `tracked_and_untracked_files`.
* `Git.show_file(rev, path)`.

## Suppressions

```python
x = risky()  # lint: allow RULE-ID -- why this is acceptable
# lint: allow RULE-ID, OTHER-ID -- why (covers this line and the next code line)
# lint: allow-file RULE-ID -- why (whole file)
```

* The reason after `--` is mandatory. A suppression with no reason, a
  malformed `# lint:` comment, or an unknown rule id is reported as
  `bad-suppression`, and the violation is not suppressed.
* A suppression that matched nothing is reported as `unused-suppression`, so
  stale suppressions are removed.
* In `--diff` mode, both of these are reported only on added lines.
* Suppressions are read from real comments. For Python files the parser uses
  `tokenize`, so `# lint:` inside a string is ignored.
* Rules that port a ruff check list their codes in `noqa_codes`. For those
  rules, an existing `# noqa: ARG001` or a bare `# noqa` is also honoured, on the
  violation's line or on the first line of a multi-line statement. noqa
  comments are never reported as unused.

Policy: suppress only when the rule is wrong for that exact line. Say why in
the reason, and link an issue if the suppression should be temporary. Do not
blanket-suppress a file to get a PR green. Fix the code, or narrow the rule's
`scope` or `exclude` in a reviewed change to the rule.

## Rules

| id | kind | mode | what |
|---|---|---|---|
| `acronym-casing-in-class-names` | ast | diff / lines | Acronyms in class names are all caps (SSO, IAM, MFA, KMS, ...). |
| `blackbox-hermetic-and-asserts-traffic` | ast | diff / file | Blackbox run_cli calls use cli_env, and the test asserts the stub received requests. |
| `blackbox-implementation-independent` | ast | always | tests/blackbox must not dynamically import awscli, botocore or s3transfer or read service models. |
| `boolean-env-uses-ensure-boolean` | file | diff / lines | Parse boolean AWS_* env values with ensure_boolean, not ad-hoc string sets. |
| `class-constants-before-methods` | ast | diff / lines | Class-level UPPER_CASE constants go before the methods. |
| `dependabot-covers-v2` | file | always | Every Dependabot ecosystem that targets develop also has a v2 entry. |
| `error-code-via-get-parsed-error-code` | ast | diff / lines | Read an error code with get_parsed_error_code(), not .get('Error', {}).get(...). |
| `examples-style-extend-test-examples` | file | diff / lines | Example .rst files: no repeated sections, matching guide links, secrets from files, nothing after Output, clean continuations. |
| `hashlib-probe-catches-attributeerror` | ast | always | md5 goes through compat (MD5_AVAILABLE/get_md5) and hashlib probes catch AttributeError as well as ValueError. |
| `import-layering-contracts` | ast | always | Vendored botocore and s3transfer must not import CLI layers. |
| `imports-at-top-unless-lazy` | ast | diff / lines | Imports go at module top; function-level imports in awscli/ must be deliberate lazy loads. |
| `license-header-new-files` | file | diff / file | New Python files carry an Apache-2.0 header (short SPDX form) and existing headers are not removed. |
| `literal-regex-replacement` | ast | diff / lines | re.sub / pattern.sub with an opaque replacement must pass a callable. |
| `local-servers-bind-loopback` | ast | always | Local servers bind 127.0.0.1/::1, never '', 0.0.0.0 or ::. |
| `makedirs-no-check-then-create` | ast | diff / lines | Do not guard os.makedirs with an isdir/exists check. |
| `nested-config-section-isinstance` | ast | diff / new-vs-base | Chained .get() on a nested config section must check isinstance(section, dict). |
| `new-tests-pytest-style` | ast | diff / lines | New test classes do not subclass unittest.TestCase; tests/blackbox uses module-level test functions. |
| `no-defensive-getattr-on-parsed-args` | ast | diff / lines | Use parsed_args.x directly when x is in the class's ARG_TABLE. |
| `no-duplicate-test-fixtures` | ast | diff / file | Fixtures with the same name and body are defined once, and root conftests do not import feature modules. |
| `no-hardcoded-partition-dns-suffix-host-check` | ast | diff / lines | Host checks in customizations derive DNS suffixes from partition data, not amazonaws.com literals. |
| `no-sys-exit-in-customizations` | ast | always | Customizations do not call sys.exit/exit/os._exit or raise SystemExit. |
| `numeric-conversion-of-user-input-validated` | ast | diff / new-vs-base | int()/float()/Decimal() of parsed_args or CustomArgument values turn conversion errors into ParamValidationError. |
| `optional-feature-fs-writes-fail-soft` | ast | diff / lines | Filesystem writes in optional side features sit inside try/except OSError. |
| `output-settings-validated-before-request` | ast | diff / new-vs-base | CLIOperationCaller.invoke resolves the output formatter before _make_client_call. |
| `paths-not-hardcoded-posix` | ast | diff / lines | Build ~/.aws and home paths with os.path.join, not hard-coded '~/...' strings with '/'. |
| `posix-permission-tests-skip-windows` | ast | diff / lines | Tests asserting POSIX file modes skip on Windows, using awscli.testutils.skip_if_windows. |
| `powershell-env-drop-psmodulepath-case-insensitive` | ast | always | Copied environments are keyed case-insensitively, and child PowerShell processes drop PSModulePath. |
| `py39-compatible-syntax-and-apis` | ast | always | Code parses on Python 3.9 and avoids 3.10+ only stdlib APIs. |
| `pyinstaller-hook-references-resolve` | ast | diff / file | Modules and files named in the PyInstaller hook must exist. |
| `readme-python-versions-sync` | file | always | README supported Python versions match the pyproject classifiers. |
| `region-not-derived-from-az` | regex | always | Do not derive a region by slicing an availability-zone name. |
| `sensitive-file-permissions` | ast | diff / lines | Owner-only chmod is wrapped in try/except OSError and never branched on the platform. |
| `split-unpack-of-user-input-guarded` | ast | diff / new-vs-base | Unpacking str.split() of a user argument value into fixed names handles ValueError. |
| `test-no-duplicate-statements` | ast | diff / lines | No re-patching an active target or repeating an assertion. |
| `tests-must-not-pass-vacuously` | ast | diff / file | Tests fail rather than pass silently: strict xfail, an assertion in every test, no bare return before the first check. |
| `tests-no-sleep-synchronization` | ast | diff / lines | Test bodies do not synchronize with time.sleep; join threads, wait on events or use waiters. |
| `text-files-end-with-single-newline` | file | diff / file | Text files end with exactly one newline and added lines have no trailing whitespace. |
| `unused-function-params` | ast | diff / lines | No unused function parameters (ARG001); event-handler parameter names are exempt. |
| `user-message-prefix-casing` | ast | diff / lines | 'Note:' prefixes in customization messages are capitalized. |
| `user-messages-via-uni-print-and-stderr` | ast | diff / lines | Warning and error messages from customizations go to stderr. |
| `user-output-path-no-mode-change` | ast | diff / new-vs-base | Do not chmod, or os.open with a mode, a user-supplied output path unless it is a regular file. |
| `validates-models-one-record-per-case` | ast | always | validates_models tests call record_property once per key and never in a loop. |
| `windows-system-executables-absolute` | ast | diff / new-vs-base | Launch Windows system tools (powershell, cmd, ping, ...) by absolute path, not bare name. |
| `bad-suppression`, `unused-suppression`, `parse-error`, `internal-error` | meta | - | Emitted by the engine. |

Run `--list` for scope globs and evidence PRs, and `--list --format json`
for each rule's rationale.

## Adding a rule

1. Create `scripts/lint/rules/<topic>.py`. Every module in that package is
   imported automatically, so there is no list to edit. Start it with the
   short license header.
2. Subclass a kind and decorate the class with `@register`:

```python
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.core import AstRule, register


@register
class NoSleepInTests(AstRule):
    id = 'tests-no-sleep-synchronization'      # kebab-case, unique
    title = 'Tests synchronize on events, not time.sleep'
    rationale = 'Reviewers rejected sleep-based waits (PR 10234, ...).'
    evidence_prs = (10234,)                     # tuple of ints
    scope = ('tests/**/*.py',)                  # repo-relative globs
    exclude = ('tests/integration/**',)         # optional
    diff_only = True                            # default True
    diff_scope = 'lines'                        # lines | file | new-vs-base
    severity = 'error'                          # or 'warning' (exit 0)
    noqa_codes = ()                             # ruff codes honoured as noqa
    fix = 'wait on a threading.Event or poll with a deadline'

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'sleep'
            ):
                yield ctx.violation(node, '`time.sleep` in a test')
```

The kinds are all in `lint.core`:

* `AstRule`: use `ctx.tree`. A file that does not parse produces one
  `parse-error`.
* `RegexRule`: set `pattern` and `message`; `{match}` in the message is
  replaced by the matched text. Or override `check`.
* `FileRule`: use `ctx.text` and `ctx.lines`, for non-Python files and
  whole-file checks.

`FileContext` (`ctx`) provides:

* `path`, `text` and `lines`. `lines` is split on `\n` so the numbering
  matches git.
* `tree`.
* `comments`, a map from line to `(col, text)`.
* `status`: `'A'`, `'M'`, `'R'`, or `None` under `--all`. Also `is_new` and
  `old_path`.
* `added_lines` and `is_added(n)`. In `--all` mode every line counts as added.
* `removed_lines` and `diff_mode`.
* `root`: the repo root, or `None` in snippets.
* `violation(where, message, col=None, fix=None, severity=None, key=None)`.
  `where` is an AST node or a 1-based line number, and `col` is 1-based. Set
  `key` to something stable that does not contain a line number when you use
  `diff_scope = 'new-vs-base'`. You can also set `violation.suppress_lines` to
  extra lines whose suppression comments should cover the violation.

Shared AST helpers live in `lint/astutil.py`: `parent_map`, `walk_scope`,
`names_loaded`, `in_import_guard`, `in_platform_guard`, `is_stub_body`,
`DUMMY_RE` and others.

3. Add `tests/lint/test_rule_<topic>.py` with bad and good fixtures written as
   strings. Do not add fixture files to the tree: they would be linted
   themselves. If you must add some, `tests/lint/fixtures/**` is globally
   excluded.

```python
from lint.testing import check_snippet, lines_of

def test_bad():
    vs = check_snippet('tests-no-sleep-synchronization', 'tests/unit/test_x.py', '''\
        import time
        def test_x():
            time.sleep(1)
        ''')
    assert lines_of(vs) == [3]

def test_diff_scoping():
    vs = check_snippet(RULE, 'tests/unit/test_x.py', SRC,
                       mode='diff', status='M', added_lines={2})
```

`check_snippet` runs the real engine code path, including suppressions and
diff scoping. It asserts that the path is in the rule's scope. For
end-to-end tests, use the `repo` fixture in `tests/lint/conftest.py`, which
provides a throwaway git repository.

4. Run `python -m pytest tests/lint -n 8`, then
   `python scripts/lint/run.py --all --rule <id>` to see the legacy count.
   A rule with legacy hits must be `diff_only = True`.
