# scripts/adequacy: fail-to-pass test check

A test that passes without your change does not show that the change works.
This check runs the tests a change adds or modifies twice: once on the
**base source** and once on the **head source**. Both runs use the head's
test code. A test that fails on base and passes on head proves the change.

```bash
python scripts/ci/run-test-adequacy              # working tree vs origin/v2
python scripts/adequacy/run.py --base origin/v2  # the same
python scripts/adequacy/run.py --base abc123~1 --head abc123
python scripts/adequacy/run.py --base origin/v2 --format json   # or markdown
python scripts/adequacy/run.py --base origin/v2 -- -x           # pytest args
```

Exit status: 0 adequate, 1 inadequate or a changed test fails on head,
2 usage, git or harness error. The check is gating in
`.github/workflows/run-test-adequacy.yml`, which also writes the markdown
report to the job summary.

## How it works

1. **Diff.** The check diffs `merge-base(BASE, HEAD)` against HEAD. HEAD is
   the working tree by default, untracked files included.
2. **Select.** It compares the test files under `tests/unit` and
   `tests/functional` (`test_*.py`) by AST, so comments and formatting are
   ignored. A test is selected when:
   * it is new;
   * its body, signature or decorators changed (parametrize lists included);
   * a helper, fixture, class attribute or import it names changed
     (through helpers that call it, too);
   * a `setUp`-like method, an autouse fixture, or the class header of its
     class (or a base class in the same file) changed.
3. **Run.** The selected tests run on head: the checkout itself, or a
   temporary worktree when `--head` is given. They then run on a
   temporary worktree of the merge base whose `tests/` is replaced by the
   head's. Each run is a pytest subprocess with `PYTHONPATH=<tree>`.
   `AWS_*`, `PYTEST_*`, coverage and path variables are removed, `HOME` is
   a temp dir, and `-p no:cacheprovider -p no:xdist` is passed. A probe
   plugin keeps only the selected items, records each outcome, and checks
   that `awscli` and `botocore` were imported from the tree under test. The
   run aborts if they were not. The git-ignored `awscli/data/ac.index` is
   copied into the temporary trees. The worktrees are always removed.
4. **Classify** each test (parametrized cases separately):

| result | meaning |
|---|---|
| `fail-to-pass` | fails on base, passes on head: proves the change |
| `pass-to-pass` | passes on base too: does not exercise the change |
| `not-runnable` | cannot run on base because it tests code new in this change: the module does not import, the test id does not exist on base, it is skipped on base, or it fails with an `ImportError`, `AttributeError` or unexpected-keyword `TypeError` for a name that appears nowhere in the base `awscli/` source. Excluded. |
| `broken-on-head` | fails or errors on head |
| `skipped` | skipped on head (for example, a platform-specific test) |
| `passes-on-head` | no shipped source changed, so base was not run |
| `not-collected` | the selected function yields no pytest item (for example, a mixin) |

## Verdict

* Any `broken-on-head` test, or a changed test file that does not parse,
  fails the check.
* If no **shipped source** changed, the check passes. Shipped source is
  everything under `awscli/`, service models and other data included,
  except `awscli/examples/` and `*.rst`. A `.py` file whose AST is
  unchanged once docstrings are removed (comments, docstrings or formatting
  only) does not count. In this case only head is run.
* If shipped source changed, the check passes when at least one test is
  `fail-to-pass` or `not-runnable`. It fails when every evaluated test is
  `pass-to-pass`. `not-runnable` counts because a test of code that does
  not exist on base cannot pass there.
* If shipped source changed but no test was selected, the check passes and
  says so.

To fix a `pass-to-pass` failure, revert your source change locally and
strengthen an assertion until the test fails. Then restore the change.

## Limitations

* Only test functions in `test_*.py` files are diffed. Test methods
  inherited from a mixin in a non-test module are not selected.
* A brand-new feature reached through the CLI (an unknown option gives
  rc 252) fails on base by assertion. Its tests are reported as
  `fail-to-pass`, not `not-runnable`. Both satisfy the check.
* The `not-runnable` name heuristic looks for the name anywhere in the base
  source. A missing attribute whose name exists elsewhere on base counts as
  a genuine failure (`fail-to-pass`).
* Platform-specific tests are evaluated only on the runner's platform
  (Linux in CI).
* Flaky tests can show up as `fail-to-pass` or `broken-on-head`.

Tests: `python -m pytest tests/adequacy`.
