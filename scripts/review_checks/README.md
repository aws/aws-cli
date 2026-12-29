# review_checks

Repository-specific checks for the AWS CLI. Each rule comes from feedback
that reviewers gave on real pull requests, so a change can fail fast in CI
instead of waiting for a reviewer to repeat the same comment. Ruff covers
generic Python lint; these rules cover what ruff cannot express.

The checker uses only the standard library (`yaml-parses` also needs
`ruamel.yaml`, a CLI dependency), runs on Python 3.9 and later on Linux,
macOS and Windows, and needs `git`.

## Running it

```bash
python scripts/review-checks                   # the whole repository
python scripts/review-checks awscli/customizations/s3 setup.cfg
python scripts/review-checks --rule RULE-ID    # repeatable
python scripts/review-checks --list            # the rules
```

Files are the tracked and untracked (not ignored) files of the git checkout
containing the current directory; `PATHS` keeps only files under them.
Binary files and symlinks are skipped. Each violation is printed as
`path:line:col: RULE-ID message`. Exit status: 0 when clean, 1 when there
are violations, 2 for a usage error.

## Suppressing a violation

Name the rules in a `review-check: allow` comment, in any file type that
has comments (`ctx.file_type`: Python, YAML, TOML, cfg/ini, shell,
Dockerfile, Makefile, and `..` comments in RST):

```python
value = thing()  # review-check: allow RULE-ID
# review-check: allow RULE-ID, OTHER-ID
value = thing()  # the next code line is covered
```

```rst
.. review-check: allow RULE-ID
```

A comment at the end of a line covers that line; a comment on its own
line covers the next line that is not blank or a comment. A suppression
that matches nothing or names an unknown rule is reported as
`bad-suppression`. In files without comments, such as JSON, narrow the
rule's `scope` or `exclude`. A file whose `tree` a rule reads but that
does not parse as Python 3.9 is reported once as `parse-error`.

## How to add a rule

```python
from review_checks.core import Rule, register


@register
class AcronymCasing(Rule):
    id = 'acronym-casing-in-class-names'  # kebab-case, unique
    title = 'Acronyms in class names are all caps'
    scope = ('awscli/**/*.py',)  # repo-relative globs with '/'
    exclude = ()  # optional

    def check(self, ctx):
        yield ctx.violation(node_or_line, 'message')
```

In globs, `**/` matches any number of directories and `*` never matches a
`/`. `check` receives a `FileContext` with `path`, `file_type` (`'python'`,
`'rst'`, `'yaml'`, ... or None), `text` (original line endings), `lines`
(without line endings), `tree` (the `ast.Module`) and
`violation(node_or_line, message, col=None)`. A rule that reads `tree`
should scope Python files only.

1. Add `scripts/review_checks/rules/<topic>.py`; every module there is
   imported automatically.
2. Add `tests/unit/review_checks/test_rule_<topic>.py`, using
   `review_checks.testing.check_snippet(RuleClass, path, text)`.
3. Fix every existing violation in the same pull request without changing
   CLI behavior, or suppress it.
