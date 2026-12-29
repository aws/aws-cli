# review_checks

Repository-specific checks for the AWS CLI. Each rule comes from feedback
that reviewers gave on real pull requests, so a change can fail fast in CI
instead of waiting for a reviewer to repeat the same comment. Ruff covers
generic Python lint; these rules cover what ruff cannot express.

Every rule is enforced on the whole repository, and the repository is kept
clean: the pull request that adds a rule also fixes every existing
violation. The checker uses only the standard library and runs on
Python 3.9 and later, on Linux, macOS and Windows. It needs `git`.
A rule may lazily import a dependency the CLI already has: `yaml-parses`
needs `ruamel.yaml`, which installing the CLI provides.

## Running it

```bash
python scripts/review-checks                      # the whole repository
python scripts/review-checks awscli/customizations/s3 setup.cfg
python scripts/review-checks --rule RULE-ID       # repeatable
python scripts/review-checks --list               # rules and their sources
python scripts/review-checks --format json
```

Files are the tracked and untracked (not ignored) files of the git checkout
containing the current directory. `PATHS` restricts the check to files
under those files or directories. `awscli/botocore/data`,
`awscli/botocore/vendored` and binary files are never checked.

Text output is one line per violation, then a summary on stderr:

```
path:line:col: RULE-ID message
```

`--format json` prints `{"violations": [...], "files_checked": N}`, where
each violation has `path`, `line`, `col`, `rule_id` and `message`.

Exit status: 0 when clean, 1 when there are violations, 2 for a usage
error (unknown rule id, bad path, not a git checkout).

CI runs it in `.github/workflows/run-review-checks.yml`. The tests in
`tests/unit/review_checks` run with the other unit tests.

## Suppressing a violation

Suppress only when the rule is wrong for that exact line, and say why. The
reason after `--` is mandatory.

```python
value = thing()  # review-check: allow RULE-ID -- why this is fine here
# review-check: allow RULE-ID, OTHER-ID -- why (covers the next code line)
# review-check: allow-file RULE-ID -- why (covers the whole file)
```

This works in any file with `#` comments: Python, YAML, TOML, shell, cfg
and ini. Python comments are found with `tokenize`, so text inside strings
is never a suppression. A comment on a line of its own covers the next line
that is not blank or a comment.

In reStructuredText, use an RST comment:

```rst
.. review-check: allow RULE-ID -- why
```

The framework reports these itself (`--list` shows them with source
`framework`); they cannot be suppressed:

* `bad-suppression`: a malformed `review-check:` comment, a missing reason,
  or an unknown rule id. The comment suppresses nothing.
* `unused-suppression`: a suppression that matched no violation of a rule
  that ran. Remove it.
* `parse-error`: a Python file in the scope of a `python = True` rule does
  not parse on Python 3.9. Newer Pythons check this only on a best-effort
  basis (some newer syntax is accepted), so CI runs the checks on 3.9.
* `internal-error`: a rule crashed on the file. Fix the rule.

## How to add a rule

```python
from review_checks.core import Rule, register


@register
class AcronymCasing(Rule):
    id = 'acronym-casing-in-class-names'  # kebab-case, unique
    title = 'Acronyms in class names are all caps'
    why = 'One-sentence reason.'
    source = ('https://github.com/aws/aws-cli/pull/NNNN#discussion_rNNNN',)
    scope = ('awscli/**/*.py',)  # repo-relative globs with '/'
    exclude = ('awscli/botocore/**',)  # optional
    python = True  # needs ctx.tree; False for text rules

    def check(self, ctx):
        yield ctx.violation(node_or_line, 'message')
```

`check` receives a `FileContext`:

* `ctx.path`: repo-relative path with `/` separators.
* `ctx.text`: the contents with the original line endings, so a text rule
  can see `\r\n` and a missing final newline.
* `ctx.lines`: the lines without line endings; line 1 is `ctx.lines[0]`.
* `ctx.tree`: the `ast.Module` (rules with `python = True`, which only run
  on Python files).
* `ctx.comments`: the comments, with line, column and text.
* `ctx.violation(node_or_line, message, col=None)`: a violation of this
  rule at an AST node or a 1-based line. Columns are 1-based and count
  characters.

In globs, `**/` matches any number of directories, and `*`, `?` and
`[...]` (`[!...]` negates) never match a `/`.

Checklist for the pull request:

1. Add `scripts/review_checks/rules/<topic>.py` with the license header.
   Every module in that package is imported automatically.
2. Set `source` to the review comment URL(s) the rule comes from.
3. Add `tests/unit/review_checks/test_rule_<topic>.py` with flagged,
   allowed and suppressed cases, using
   `review_checks.testing.check_snippet(RuleClass, path, text)`.
4. Fix every existing violation in the same pull request, so
   `python scripts/review-checks` exits 0. Fixes must not change CLI
   behavior (output, exit codes, files written, environment variables,
   logger names, public imports); renamed classes keep an alias. When a
   violation cannot be fixed that way, suppress it with a precise reason
   or narrow the rule's `scope`/`exclude` with a comment explaining why.
