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
