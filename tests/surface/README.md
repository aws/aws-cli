# Public API surface

`tests/surface/awscli.api` is a snapshot of the surface the CLI itself owns:
custom commands and arguments, customizations of model commands, global
options, settings, environment variables and plugin events.
Records that only follow the service models are left out, so a model update
does not change the file. Printed output is not recorded: nothing declares it
ahead of time, so it can only be sampled by running commands.

After changing any of these, regenerate the file (about 30 s) and commit it:

```
python scripts/surface/generate.py
```

`tests/functional/test_api_surface.py` checks the generator and the records
that do not depend on the models.

## Format

Every line is `<category> <key> :: <value>`. An empty value is `-`. The file
has the global block, then one block per command (its `C` line, then its `I`
lines), then the `P` block.

```
C s3 cp :: custom
I s3 cp --acl :: string choices=authenticated-read|aws-exec-read|...
I s3 cp <paths> :: string required nargs=2

C ec2 create-image :: model
I ec2 create-image --reboot :: action=store_false member=NoReboot
```

| Category | Key | Value |
|---|---|---|
| `C` | command path | `custom` or `model`, plus `hidden` |
| `I` | `<path> --arg` or `<path> <positional>` | type, `required` (a positional is unless its `nargs` is `?` or `*`), `nargs=`, `action=`, `choices=`, `default=`; `member=` for a customized model argument, plus `optional` when the CLI cleared the model's `required`; `model-typed` when the type comes from the model |
| `I` | `global --arg`, `standard --arg` | global options; arguments the CLI adds to every qualifying operation (`--cli-input-json`, pagination, `<outfile>`) |
| `I` | `setting <name>` | `env=`, `config=` and `default=` in lookup order |
| `I` | `env <NAME>` | `-`; every `AWS_*` string literal in `awscli/` |
| `I` | `paramfile`, `shorthand-legacy` | prefix options; legacy list cases |
| `I` | `rename svc.*.arg`, `alias svc.*.arg` | wildcard argument renames and hidden aliases, recorded once |
| `P` | `event <name>` | `-`; every event name passed to `emit` in `awscli/` |

A model operation (including waiters) gets a block only when the CLI changed
it: a renamed, added, hidden or no longer required argument, a custom
argument class, an operation alias (both names), a hidden operation that is
not deprecated, or a `ServiceOperation` subclass. Other arguments named after
their model member are skipped.

## CI check

The `API surface check` workflow runs `scripts/surface/check.py` on every
pull request (with `--base HEAD^1`, the base the PR is merged into) and on
every push to `v2` (staleness only). It also runs locally:

```
python scripts/surface/check.py [--base REF] [--summary FILE]
```

It fails when `awscli.api` is not what `generate.py` writes for the tree
(the diff is printed), and when the change from the `REF` snapshot has a
BREAKING finding that is not acknowledged. The report lists BREAKING, then
ADDITIVE, then INFO findings; `--summary` appends it as markdown (CI passes
`$GITHUB_STEP_SUMMARY`). A key is the record text before ` :: `.

| Rule | Finding | Severity |
|---|---|---|
| R1 `removed-command` | a `C` key is removed; the findings under that command are folded into it | BREAKING |
| R2 `removed` | any other key is removed | BREAKING |
| R3 `new-required` | an added argument is `required` and its command exists in the base | BREAKING |
| R4 `added` | any other added key | ADDITIVE |
| R5 `arg-changed` | an argument's value changed: widened or removed `choices`, dropped `required`, added `optional` and toggled `hidden` are ADDITIVE, anything else BREAKING | BREAKING or ADDITIVE |
| R6 `changed` | another `I` value changed: ADDITIVE if the new tokens include the old ones in the same order (a setting's tokens are its lookup order), else BREAKING. a `C` change is INFO, any other change BREAKING | as stated |
| R7 | the base has no `awscli.api`, or its header line differs | notice, passes |

The rules are in `classify.py`; `tests/unit/test_api_surface_classify.py`
has a case for each one and replays of past changes.

The Linux CI job is authoritative. If your local file differs from what
CI generates, apply the diff from the CI log. If the push-to-`v2` job
reports a stale file after a model update, regenerate it in a follow-up
PR and fix the leak in the ownership filter in `surface.py`.

## Acknowledging a break

To ship an intended break, add the `to acknowledge` line the report prints
to `acknowledged_breaks.txt` in the same pull request, with a reason:

```
I s3 presign --expires-in # renamed to --expires in 3.0
```

The part before ` # ` is an `fnmatch` pattern on the key, so one line can
cover several findings, e.g. `I s3 cp --*`.
Only lines the pull request adds count: lines already on the base
acknowledge nothing and can be deleted at any time.
