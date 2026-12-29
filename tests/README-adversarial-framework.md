# Quality gates for developers and coding agents

This tree has five checks on top of the existing unit and functional tests.
They catch what reviewers used to flag by hand. Each one runs hermetically,
with no network beyond loopback and no real credentials, and none of them
modifies `awscli/`.

| component | where | what it catches | CI | gating |
|---|---|---|---|---|
| Diff-aware lint | `scripts/lint/` (tests in `tests/lint/`) | Review rules learned from past PRs: license headers, py3.9 compatibility, import hygiene, user-message style, and more | `run-lint.yml` | yes |
| Changelog check | `scripts/ci/run-changelog-check` (tests in `tests/unit/test_changelog_check.py`) | Changes under `awscli/` add a `.changes/next-release` entry (not needed for tests, examples, topics or `testutils.py`), and entries are well formed. Opt-out: `no-changelog` label. | `run-changelog-check.yml` | yes |
| API surface check | `tests/surface/`, `scripts/surface/{generate,compare}.py` | Breaking changes between the PR's base and head: removed input (commands, arguments, choices, env vars, config keys, or an argument becoming required), removed output (model output members, customized command output keys) and changed exit codes. Additions and message changes never break. Nothing is checked in. | `run-api-surface-check.yml` | yes |
| Test adequacy | `scripts/adequacy/` (tests in `tests/adequacy/`) | Changed tests that don't prove the change: they must fail on the base code and pass on the head. Tests that can't run on the base (new features) are excluded. | `run-test-adequacy.yml` | yes |
| Adversarial blackbox suites | `tests/adversarial/` | Hostile input, hostile responses, network faults and odd environments, run against the real `aws` entry point behind a TLS-intercepting stub | `run-adversarial-tests.yml` | no (gated on NEW failures only) |
| Known-failure ledger | `tests/adversarial/known-failures.txt` | Labels the CLI bugs already found. They stay as failing tests and are never hidden with xfail or skip. | part of the above | n/a |

Details: [scripts/lint/README.md](../scripts/lint/README.md),
[tests/surface/README.md](surface/README.md),
[scripts/adequacy/README.md](../scripts/adequacy/README.md),
[tests/adversarial/README.md](adversarial/README.md).

## Setup

The surface and adversarial suites need Python 3.12 or later, awscli
installed **editable** from this checkout, and the blackbox requirements.
The lint needs only Python 3.9+ and `git`.

```
python -m pip install --no-build-isolation -r requirements-dev-lock.txt
python -m pip install --no-build-isolation -e .
python -m pip install -r requirements-test-blackbox-lock.txt
```

## Before you finish a change

Run these from the repository root, in this order:

```
python scripts/ci/run-lint                                 # 1. lint the diff vs origin/v2
python scripts/ci/run-changelog-check                      # 2. changelog entry exists and is well formed
python scripts/ci/run-surface-tests --compare-base origin/v2  # 3. API surface vs base
python scripts/ci/run-test-adequacy                        # 4. changed tests prove the change
python scripts/ci/run-adversarial-tests --tier targeted \
    --since origin/v2 --gate new-only                      # 5. adversarial, for what you changed
```

* The lint takes seconds. It reports only what your diff introduced,
  untracked files included.
* The surface compare takes about 3.5 minutes cold (it generates both
  trees) and seconds when cached.
* Test adequacy runs only the changed tests, twice; typically 20-60 s.
* `--tier smoke` is the fixed per-PR sample. `targeted` runs at full depth
  for the services and customizations that changed since `--since`. A change
  to a core file (clidriver, argprocess, serializers, ...) selects
  everything, and that run takes several minutes.

All five exit 0 when you are done. Arguments after `--` go straight to
the underlying tool, for example
`python scripts/ci/run-adversarial-tests -- -k s3 -x` or
`python scripts/ci/run-lint -- --format json`.

## Reading failures

**Lint.** Each violation is one line,
`path:line:col: RULE-ID message (fix: hint)`. Fix what the hint says. If
the rule is genuinely wrong for that line, suppress it with
`# lint: allow RULE-ID -- reason`. The README explains each rule:
`python scripts/lint/run.py --list`. Exit 1 means errors, and exit 2 means
a usage error or a missing base ref (run `git fetch origin v2`).

**API surface.** The report lists each finding with a severity and a
source (model, customization, cli.json, configprovider, cli-core):

* `ADDITIVE` and `INFO` (including any message or help text change) never
  fail.
* `BREAKING` means you removed an input or output customers rely on, made
  an argument required, or changed an exit code. Undo it, or, if the break
  is intended and approved, add a line to
  `tests/surface/acknowledged_breaks.txt` with the rule, path and reason.

**Test adequacy.** Each changed test is listed as `FAIL-TO-PASS` (proves
the change), `PASS-TO-PASS` (passes without your change),
`NOT-RUNNABLE` (needs code that doesn't exist on the base, so it's a new
feature test) or broken on head. The check fails if a changed test fails
on head, or if you changed shipped code and every changed test passes
without your change. Make at least one test reproduce the bug on the
base code.

**Adversarial.** The suite is red by design: the ledger lists the known
CLI bugs, and they keep failing until someone fixes them. Read the
`adversarial ledger` section at the end of the run:

```
known failing N, NEW failing K, stale ledger entries S
```

* **NEW failing.** Your change broke an invariant, or you found a new bug.
  Each failure message names the invariant (H1 traceback, H2 leak pattern,
  H3 rc outside the contract, H4 hang, H5 secret leak, ..., CONTRACT) and
  gives a repro: argv, env overrides, seed, case id and sandbox path.
  * If your change caused it, fix your change.
  * If it is a pre-existing CLI bug, leave the test failing and add the
    printed ledger line to `known-failures.txt` with its kind (`hard` or
    `contract`) and a reason. Never xfail or skip it.
* **Stale.** A known failure now passes, probably because you fixed it.
  Delete its line from `known-failures.txt`.
* An exit status of 3 at session start means the startup probe failed: the
  guard did not load, the stub was not reached, or awscli was not imported
  from this checkout. Reinstall with `pip install -e .`.

With `--gate new-only`, only NEW failures and stale entries make the exit
status non-zero. To replay a nightly failure, pass the seed and shard from
the job summary:
`--tier nightly --seed <S> --shard <i>/<n>`.

## CI wiring

* `run-lint.yml` runs on every PR on Python 3.9 and 3.14 with full history.
  It is gating.
* `run-changelog-check.yml` runs on every PR, and again when labels change,
  with the PR's labels. It is gating.
* `run-api-surface-check.yml` generates the surface of the PR's base and
  head, compares them, writes the report to the job summary, and fails
  only on an unacknowledged BREAKING finding.
* `run-test-adequacy.yml` runs the PR's changed tests on base and head on
  Python 3.14. It is gating.
* `run-adversarial-tests.yml` is non-gating (`continue-on-error`).
  * On PRs it runs smoke plus targeted (`--since origin/<base>`) with
    `--gate new-only` on Python 3.12 and 3.14, and writes the ledger
    summary to the job summary.
  * Nightly it runs `--tier nightly` across 8 shards, with a seed that
    rotates daily and is printed in the job summary.
