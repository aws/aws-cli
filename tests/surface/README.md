# Public API surface check

Nothing is checked in. One command **generates** the customer-facing
surface of a source tree into a directory; a second **compares** two
generated surfaces and classifies every change. The pull request job
(`.github/workflows/run-api-surface-check.yml`) generates the surface of
the PR's base and of the PR, compares them, writes the report to the job
summary, and fails only on an unacknowledged BREAKING change.

```
python scripts/surface/generate.py --out /tmp/surface-head
python scripts/surface/generate.py --out /tmp/surface-base --source-root ../base-checkout
python scripts/surface/compare.py /tmp/surface-base /tmp/surface-head [--format text|json|markdown]
python scripts/surface/compare.py --base-ref origin/v2          # one step, locally
python scripts/ci/run-surface-tests [--compare-base origin/v2]  # unit tests (+ the compare)
```

`compare.py` exits 0 when there is no unacknowledged BREAKING finding, 1
when there is one, and 2 on a usage or extraction error. `--summary FILE`
appends the markdown report (CI passes `$GITHUB_STEP_SUMMARY`),
`--json-out FILE` writes the JSON one. `--base-ref REF` generates the base
from `git archive` of merge-base(REF, HEAD) (`--exact-ref` for REF
itself) and the head from the working tree.

## What is recorded

One record per line, sorted, sharded by top-level command (format in
`surface.py`):

| input | output | exit codes |
|---|---|---|
| command tree, hidden aliases (`C`) | flattened output members of every operation, e.g. `O ec2 describe-instances :: Reservations[].Instances[].InstanceId string` (`model/_outputs/`) | `*_RC` constants (`R`) |
| arguments with type, nargs, choices, required, positional, shorthand, paramfile, default (`A`), global options (`G`), per-operation standard args (`S`) | paginator result keys (`P`) | exception class -> rc of the error handler chains (`X`) |
| nested input shapes and enums (`model/_shapes/`) | golden output structure of customized commands (`golden/`) | the rc of every golden scenario |
| config chains (`V`), env vars read (`E`), config-file keys (`K`), built-in defaults (`D`) | | |
| paramfile prefixes (`F`), shorthand grammar (`H`, `L`), `--query` functions (`J`), parser abbreviations (`B`) | | |

Also recorded, never breaking: message templates (`M`), plugin events and
plugin-facing signatures (`N`, `Y`), the completer interface (`Q`).

**Golden outputs** (`goldens.py`). 49 scenarios (59 runs) run the real CLI of
the tree under test through the adversarial harness: hermetic sandbox,
localstub with canned replies, network/write guard, `python -m awscli`
with the tree first on PYTHONPATH (checked per run). They cover `s3`
(ls, cp, mv, rm, sync, mb, rb, presign), `ddb`, `cloudformation deploy`
and `package`, `configure` (list, get, list-profiles, export-credentials),
`ecr`/`ecr-public get-login-password`, `eks get-token`,
`rds generate-db-auth-token`, `logs tail`, `ec2 wait`, the json, yaml,
text and table formatters, auto-pagination, and the exit-code contract
(client error, unknown option or command, missing required argument, bad
shorthand or JSON, no credentials, no region, unknown profile). Only the
*structure* of stdout is kept: JSON/YAML key paths, URL query parameter
names, and per-line layouts in which values become classes (`<num>`,
`<date>`, `<ts>`, `<s3>`, `<v>`) while keys, text labels and keywords
stay literal. Both sides of a compare run the scenarios of the checkout
running the tool.

## Classification (`classify.py`)

* **BREAKING**: an *input* is removed (a command or hidden alias, an
  argument or alias, an accepted choice or input enum value, a positional,
  a global option, an env var or config key that is read, a paramfile
  prefix, shorthand, a `--query` function, option abbreviation), an
  argument becomes required, a type or nargs change rejects previously
  accepted values; an *output* is removed (an output member, a paginator
  result key, a printed key or column); an *exit code* changes.
* **ADDITIVE**: anything new. Never breaking.
* **INFO**: everything else, including every message, help and description
  text change, defaults, precedence, hidden-but-accepted arguments.

Every finding names its source: `model` (botocore data), `customization`,
`cli.json`, `configprovider` or `cli-core`. Model-sourced removals are
BREAKING too. To ship an intended break, add the line the report prints to
`acknowledged_breaks.txt` (`rule | path pattern | reason`) in the same PR.
Every rule has a unit test in `test_classifier.py`.

## Validation

`test_simulated_breaks.py` mutates a generated surface of this tree and
checks the report. The same was done end to end on an edited checkout
(`git worktree`): removing `s3 presign --expires-in`, changing
`CLIENT_ERROR_RC`, removing `SourceIdentity` from the sts model and
rewording an argparse error gave exactly the first three as BREAKING
(the rc change also as `error-mapping-changed` and two
`golden-exit-code-changed`) and the message as INFO.

Timings on an 8-core host: generating a tree takes about 50 s uncached
(catalog 25 s, models 12 s, goldens 20 s) and 1 s from the cache in
`.pytest_cache/surface/` (keyed by tree content or git tree id, and the
tool); a compare takes about 6 s. The full surface is about 800,000
records (100 MB).

## Limits

* Help prose and error message text never block (by policy).
* Mutual-exclusion validators registered on `operation-args-parsed` are not
  introspectable, so they are not recorded.
* Scalar constraints (min, max, pattern) are not recorded.
* Env vars and config keys are found by AST scan; a read through an
  unusual helper is missed, and moving a read to one shows as a removal.
* Golden scenarios cover the listed commands only; adding a scenario
  makes the base side run it too (a new flag the base rejects is
  `golden-newly-supported`, not a break).
* The suite needs Python >= 3.12, because the harness imports localstub.
