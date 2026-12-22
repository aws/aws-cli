# Adversarial blackbox suites

> **For developers and coding agents.** This suite is one of four quality
> gates; [../README-adversarial-framework.md](../README-adversarial-framework.md)
> lists the commands to run before you finish a change (lint diff, API
> surface check, adversarial targeted tier) and how to read their failures. The
> lint is documented in [scripts/lint/README.md](../../scripts/lint/README.md).
> In CI: `python scripts/ci/run-adversarial-tests --tier smoke|targeted|nightly`
> (`.github/workflows/run-adversarial-tests.yml`, non-gating).

Suites under this directory run the real `aws` entry point as a subprocess
against [localstub](https://pypi.org/project/localstub/) (an HTTP stub server
behind a TLS intercept proxy). They feed it hostile input, hostile responses,
broken networks and odd environments, and check every run against one set of
global invariants and one exit-code contract.

The hard rules:

* **Found CLI bugs stay as failing tests.** Nothing under this directory may
  use `xfail` or `skip` to hide a CLI bug. Skips are only for real platform
  limits. Known failures are listed in `known-failures.txt`, which only labels
  them in the terminal summary.
* **Hermetic, always.** No real AWS endpoint, no real credentials, no network
  beyond loopback, no writes outside the per-test sandbox.
* The suite needs Python >= 3.12, because localstub requires it. On older
  interpreters nothing here is collected, and a session that collects nothing
  else exits 0.

```
tests/adversarial/
  conftest.py              imports the plugin (options, fixtures, ledger)
  known-failures.txt       the ledger
  test_harness_selfcheck.py
  harness/
    sandbox.py             hermetic env + sandbox dirs + sitecustomize guard
    runner.py              run the CLI against a fresh stub, RunResult
    catalog.py             canonical command catalog (+ _catalog_worker.py)
    valuegen.py            seeded valid values + mutation registry
    argv.py                params -> argv in every input form
    wire.py                request decoding / response encoding, 6 protocols
    responsegen.py         outputs / errors from shapes
    faults.py              byte-offset network faults, refusing ports
    oracles.py             invariants H1-H10 + CONTRACT
    ledger.py, plugin.py   known-failure ledger, pytest options and fixtures
```

## Running

```
.venv/bin/python -m pytest tests/adversarial -n 8 --adv-tier smoke
.venv/bin/python -m pytest tests/adversarial --adv-services ec2,s3api -n 8
.venv/bin/python -m pytest tests/adversarial --adv-since origin/v2 -n 8
.venv/bin/python -m pytest tests/adversarial --adv-tier nightly --adv-shard 3/8 -n 8
AWS_TEST_COMMAND=/path/to/dist/aws .venv/bin/python -m pytest tests/adversarial
.venv/bin/python -m tests.adversarial.harness.catalog --dump /tmp/catalog.json
```

Always pass the `tests/adversarial` path itself, not just `tests/`. The
ledger summary hooks live in this directory's conftest, and the xdist
controller only loads conftests on the paths you pass.

| option | meaning |
|---|---|
| `--adv-tier smoke\|targeted\|nightly` | `smoke` (the default) is the pinned per-PR sample. `targeted` is the full depth for the `--adv-since` scope. `nightly` is everything. |
| `--adv-seed S` | Global seed, default `0`. PR runs stay pinned to it; nightly rotates it and reports it. |
| `--adv-sample N` | Overrides a suite's default sample size. |
| `--adv-services a,b` | Keeps only these services (botocore name or top-level command). |
| `--adv-since REF` | Keeps only services and customizations changed in `git diff REF...HEAD` plus the working tree. A change to a core file (clidriver, argprocess, serializers, ...) keeps everything. |
| `--adv-shard I/N` | Keeps the items whose node-id hash is `I` mod `N`. |
| `--adv-gate all\|new-only` | With `new-only`, the exit status depends only on NEW failures and stale ledger entries. |
| `--adv-ledger PATH` | Uses another ledger file. |
| `--adv-no-probe` | Skips the startup probe, which otherwise checks that the CLI uses the proxy, that the guard loaded, and that the CLI imports awscli from this worktree. |

The suite is permanently red by design, because found bugs stay red. It must
not be added to the gating `run-tests.yml`. Give it its own workflow, and gate
it later with `--adv-gate=new-only`.

## Architecture

**Sandbox (`sandbox.py`).** Every test gets `Sandbox(tmp_path/'sandbox')`,
and the child environment is built from scratch, never from
`os.environ.copy()`:

* Under `fs/` (the observed tree):
  * `HOME`, `TMPDIR` and the XDG directories.
  * Real `AWS_CONFIG_FILE`, `AWS_SHARED_CREDENTIALS_FILE` and `BOTO_CONFIG`
    files.
  * The working directory `fs/work`.
* Fake credentials:
  * `AWS_ACCESS_KEY_ID=AKIAADVERSARIALFAKE1`.
  * `AWS_SECRET_ACCESS_KEY=FAKE_SECRET_KEY`, which is also the leak sentinel.
* Network and credential sources:
  * `AWS_EC2_METADATA_DISABLED=true`.
  * `HTTPS_PROXY` and `HTTP_PROXY` point at the per-run proxy, with
    `AWS_CA_BUNDLE` set to its CA.
  * `NO_PROXY` is empty.
* Pinned variables: `TZ=UTC`, `LC_ALL=C.UTF-8`, `PYTHONHASHSEED=0`,
  `COLUMNS=120`, `AWS_PAGER=''`, `AWS_MAX_ATTEMPTS=1`,
  `AWS_CLI_SESSION_ID_DISABLED=true` and `PYTHONDONTWRITEBYTECODE=1`.
* The default config pins `preferred_transfer_client = classic`. CRT suites
  write their own config and parametrize over the client explicitly.
* `PATH` starts with `harness/bin`. That directory holds a recording stub
  that exits 0 for each of ssh, scp, npm, npx, node, docker, git, pip, twine,
  kubectl, xdg-open, open, browser, session-manager-plugin and the browser
  names. `BROWSER` points at the browser stub.
* `PYTHONPATH=harness/guard` loads `sitecustomize.py`, which installs a
  `sys.addaudithook` guard. The guard:
  * refuses socket connects and name lookups for anything except
    127.0.0.1, ::1 and localhost;
  * refuses writes, renames, deletes and sqlite opens outside the sandbox
    root;
  * refuses execs of the stubbed tools by absolute path outside the stub
    directory;
  * logs all of these, plus every exec, to a per-run JSON-lines file.

  A frozen binary (`AWS_TEST_COMMAND`) ignores PYTHONPATH. In that case
  `RunResult.guard_active` is False, and the proxy and the scrubbed
  environment are the only protection.

**Runner (`runner.py`).** `run()` and `arun()` start a fresh
`AsyncHTTPTestServer` and `AsyncTLSInterceptProxy` for each run, which takes
about 4 ms. The CLI then runs:

* in a new session (its own process group);
* with stdin set to `/dev/null`, or to `stdin=b'...'`, or to a pty with
  `tty=True`;
* with a hard timeout, at which the whole process group is killed.

Each request is decoded with `wire.py` and answered from `replies`. After
`request_cap` requests (default 50) the stub answers status 599. The run
returns a `RunResult`.

**Catalog (`catalog.py`).** This is the one definition of the command surface,
shared by fuzzing, the API surface generator and ledger IDs:

* It covers every command reachable from `create_clidriver()`: hidden
  commands and args, deprecated operations, waiters, resolved lazy commands
  and customizations.
* Argument tables are recorded after the
  `before-building-argument-table-parser.<lineage>` event has run with
  `args=[]`, so call-time arguments are included.
* The walk runs in hermetic subprocesses, with a fresh driver for each
  top-level command, 8 in parallel. It takes about 12 s.
* Output is sorted and cached in `.pytest_cache/adversarial/`. The cache key
  is a hash of every `awscli/**/*.py`, the botocore data tree, the lock files,
  the harness source and the Python version. One xdist worker builds the
  cache under a file lock; the others read it.
* Current size: 22,139 commands (20,875 operations, 441 waiter states, 85
  wait commands, 279 customizations) and 154,574 args.

**Wire (`wire.py`).** A port of the Rust port's `tests/awswire.py` that:

* covers ec2, query, json, rest-json, rest-xml and smithy-rpc-v2-cbor
  (CBOR is decoded with botocore's parser and encoded with
  `RpcV2CBORSerializer` or `encode_cbor`);
* loads models lazily from a hermetic `Loader`, never from `~/.aws/models`;
* derives the rest-xml root names from the model.

Event-stream responses raise `WireUnsupported`. Ledger those cases as
`harness-gap`.

Beware that `reconstruct()` uses the same models as the CLI. Comparing
decoded params with model-derived expectations therefore cannot catch
serializer bugs (critique #3). Pair it with golden bytes or differential runs.

## API contract for suite authors

### Fixtures (from `conftest.py`)

| fixture | scope | value |
|---|---|---|
| `adv_run` | function | `AdvRunner`, called as `adv_run(argv, **run_kwargs) -> RunResult`. It defaults `sandbox` to the test's sandbox, `seed` to `--adv-seed` and `case_id` to the node id, and keeps every result in `adv_run.results`. Also available as `adv_run.sandbox` and `await adv_run.arun(...)`. |
| `adv_sandbox` | function | `Sandbox` (the same one `adv_run` uses). |
| `adv_catalog` | session | `catalog.Catalog`. |
| `adv_proto` | session | `wire.WireProtocol` (shared, lazy models). |
| `adv_opts` | session | `plugin.AdvOptions`. In collection hooks, use `plugin.adv_options(config)`. |
| `adv_signature` | function | `adv_signature('input/json/integer/body/integer.alpha')` sets the ledger key. |
| `adv_rng` | function | `random.Random` seeded from (`--adv-seed`, node id). |

### `adv_run(argv, **kw)` / `runner.run(argv, sandbox=..., **kw)`

`argv` excludes the `aws` command itself. The keyword arguments:

* `replies`: one of the following.
  * `None` (the default): an `AutoReply('minimal')` generated from the
    operation's output shape.
  * `AutoReply(mode='minimal'|'maximal'|'boundary', pagination_token=None)`.
  * `Reply(parsed, status=None, headers={})`. A parsed dict with
    `{'Error': {'Code', 'Message'}}` is sent as the protocol's error response.
  * A raw `localstub.HTTPResponse`.
  * A list of any of the above, answered in order. Running out of replies is
    a harness error.
  * A callable `(Call) -> any of the above | None`, where `None` means auto.
* `env={'VAR': 'v', 'DROP_ME': None}`: overrides on top of the hermetic base.
  `None` removes the variable.
* `stdin=b'...'`, `tty=True`.
* `timeout=30.0`, `request_cap=50`.
* `fault=faults.truncate(10, on=0)`.
* `proxy=False`: no proxy variables. The guard blocks the traffic.
* `proxy_ca=faults.ClientHelloRecorder()`.
* `service_hint`, `command=(...)` (replaces the CLI command), `cwd`,
  `case_id`, `seed`, `protocol`.

### `RunResult`

| field | content |
|---|---|
| `stdout`, `stderr`; `stdout_bytes`, `stderr_bytes` | Output as str (decoded with `replace`) and as bytes. |
| `rc` | Exit code. A timeout gives `-9`. |
| `requests` | `tuple[Call]`, where `Call` has `index`, `service`, `operation`, `params`, `request`, `decode_error` and `.host`. |
| `raw_requests` | `tuple[localstub.RecordedHTTPRequest]`. |
| `elapsed`, `timed_out`, `request_cap_hit` | Timing and the two stop conditions. |
| `files_written` | `{relpath under fs/: FileEntry \| None (removed)}`. `written_paths()` gives the absolute paths. |
| `blocked_connects`, `outside_writes`, `execs` | Guard records. Execs include the stubs. |
| `guard_active`, `awscli_file` | Whether the guard loaded, and where the CLI imported awscli from. |
| `harness_errors` | Decode and encode failures (harness gaps). |
| `argv`, `command`, `env`, `env_overrides`, `seed`, `case_id`, `fault`, `sandbox` | The run's inputs. |
| `repro()`, `describe()` | Text for assertion messages. |

### Oracles

Call `oracles.assert_invariants(result, expect=None, **expect_kwargs)` on
every run. It raises `InvariantViolation`, whose message lists every
`Finding(kind, code, message)` plus the repro (argv, env overrides, seed, case
id, sandbox). Use `check_invariants()` to get the list without raising.

The invariants, all `hard` unless noted:

* **H1**: no `Traceback (most recent call last)` unless `--debug` is in argv.
* **H2**: none of the `BUILTIN_LEAK_PATTERNS` in stderr. That list lives in
  one place; extend it there.
* **H3**: rc is in {0, 1, 2, 130, 252, 253, 254, 255}.
* **H4**: no hang (timeout) and no request-cap hit.
* **H5**: `FAKE_SECRET_KEY` (and `Expect.secrets`) does not appear in stdout,
  stderr, any file written in the sandbox (history db, caches) or on the wire.
* **H6**: no writes outside the sandbox.
* **H7**: the network guard tripped zero times, and it loaded in the
  CLI process (unless `AWS_TEST_COMMAND` names a frozen binary).
* **H8**: no exec outside `BENIGN_EXECS` (lsb_release and uname from
  `distro`) and `Expect.allow_execs`.
* **H9** (`contract`): rc 252 comes with zero requests.
* **H10**: with rc 0, `--output json` and a model operation, stdout is valid
  JSON or empty.

The contract checks:

* **C1**: stderr announces a CONTRACT category (see `CATEGORY_SIGNATURES`)
  but the rc differs.
* **C2**: `Expect.rc` or `Expect.category` differs from the actual rc.
* **C3**: `Expect.rejected_client_side` was not honored.
* **C4**: the request count is outside the `min_requests` / `max_requests`
  bounds.

**X1** (`harness`) reports a harness error. Ledger it as `harness-gap`.

`Expect` fields: `rc`, `category`, `rejected_client_side`, `max_requests`,
`min_requests`, `allow_traceback`, `allow_execs`, `allow_blocked_connects`,
`allow_no_guard`, `allow_outside_writes`, `allow_timeout`, `allow_cap`,
`allow_harness_errors`, `secrets`, `output`, `json_stdout`,
`infer_contract`.

`CONTRACT` maps each category to what errorhandler.py actually does. Line
references are in `oracles.py`.

| category | rc | exceptions |
|---|---|---|
| `param` | 252 | ParamError, ParamSyntaxError, ArgParseException, ParamValidationError (both), UnknownArgumentError |
| `config` | 253 | ConfigurationError, NoRegionError, NoCredentialsError, PagerInitializationException |
| `client` | 254 | ClientError |
| `interrupt` | 130 | KeyboardInterrupt |
| `general` | 255 | anything else, for example ProfileNotFound today |

Do not assert "should be 253" for errors that are not in this table. A
mismatch with a table entry is a contract finding. Proposing a new mapping
needs approval and a change to `CONTRACT`.

### Generators

* **Seeds.** `valuegen.rng_for(seed, case_id)` returns a `random.Random`
  seeded from `sha256(f'{seed}:{case_id}')`.
* **Valid values.** Use `valuegen.ValueGenerator(rng, mode).value(shape)` or
  `.params(input_shape)`. The modes are `baseline` (required members only),
  `minimal`, `maximal` and `boundary`. The generator honors min/max, pattern,
  enum, unions, documents and recursion. As a shortcut,
  `valuegen.baseline_params(proto, spec, seed)` returns `{member: value}`.
* **Mutations.**
  * `valuegen.MUTATIONS` is keyed by id (`integer.alpha`, `json.deep`,
    `arg.missing`, ...).
  * Each `Mutation` has `types`, `forms`, `expect` (`reject|accept|either`)
    and `make(baseline) -> Mutated`.
  * Look them up with `mutations_for(type, form)` or
    `sample_mutations(type, form, rng, k)`.
  * Add new ones with the `@valuegen.register(id, types, forms, expect)`
    decorator.
  * The forms are `scalar list shorthand json file fileb cli-input-json
    cli-input-yaml`.
* **Rendering.** `argv.render(spec, params, form='auto'|..., proto=,
  sandbox=, mutations={member: (Mutated, form)}, extra=[...])` returns argv,
  command words included. Large tokens, NUL bytes and file forms go through
  `file://` payloads in the sandbox. If a customization replaced a member,
  rendering raises `argv.RenderError`; such commands need a hand-written
  baseline.
* **Responses.**
  * `responsegen.output_for(proto, service, op, mode=, pagination_token=)`
    builds an output. Pagination tokens are removed unless you request one.
  * `responsegen.error_for(proto, service, op, modeled=True|False,
    index=)` returns a `GeneratedError(parsed, status, modeled, shape_name)`.
  * To build bytes directly, use
    `proto.serialize_parsed_response(op_model, parsed, status_code=)` or
    `proto.error_response(...)`.
* **Faults.** `faults.truncate(keep)`, `drop(after)`, `byte_flip(offset)` and
  `stall(after, s)` work by byte offset. `delay(s)` and `throttle(chunk, s)`
  are time-based and only for read timeouts. All take `on=` to pick response
  indexes. `refusing_port()` and `ClientHelloRecorder` are also available.

### Catalog API

* `load_catalog()` returns the `Catalog`.
* `cat.iter_operations(services=, include_hidden=, include_denylisted=)`
  yields model leaves. `cat.iter_custom()` yields customizations, and
  `cat.iter_commands(kinds)` yields any kind.
* `cat.get('ec2 run-instances')` returns a `CommandSpec`. Its fields are
  `path`, `kind`, `origin`, `service`, `protocol`, `api`, `hidden`,
  `deprecated`, `paginated`, `streaming`, `args`, `children` and `module`.
  It also has `.arg(name)`, `.has_arg()`, `.required_args`, `.argv` and
  `.denylisted`.
* `ArgSpec` fields: `name`, `cli_name`, `type`, `cls`, `source`
  (`model|customization`), `required`, `nargs`, `positional`, `choices`,
  `default`, `hidden`, `member`, `shape_name`, `shape_type`, `enum`,
  `location` (`uri|querystring|header|headers|body|payload`), `wire_name` and
  `is_boolean_flag`.
* `cat.service_index` and `cat.command_to_service` map names for routing.
* `catalog.DENYLIST` lists side-effecting commands. Never fuzz them with a
  valid baseline: they need dedicated, stubbed tests. `verify_denylist()`
  checks every entry still exists.

### Selection (collection time)

```python
from tests.adversarial.harness.plugin import adv_options


def pytest_generate_tests(metafunc):
    if 'op' in metafunc.fixturenames:
        opts = adv_options(metafunc.config)
        cat = load_catalog()
        ops = [
            s
            for s in cat.iter_operations(include_denylisted=False)
            if opts.wants(s.service, s.top)
        ]
        ops = opts.sample_items(
            ops,
            default=150,
            label='input',
            key=lambda s: s.path,
            group=lambda s: s.protocol,
        )
        metafunc.parametrize('op', ops, ids=[s.path for s in ops])
```

Mark tier-specific tests `@pytest.mark.adv_tiers('nightly')`. Sharding is
applied to every collected item automatically.

## The ledger

`known-failures.txt` holds one entry per line:

```
<stable-case-signature>  # <hard|contract|harness-gap|flaky>: <reason>
```

Each test's signature is, in order of precedence:

1. the value set with the `adv_signature(...)` fixture;
2. the `@pytest.mark.adv_signature('...')` marker (including
   `pytest.param(..., marks=...)`);
3. the node id.

Build signatures from the case's *class*, not from operation names, so model
churn does not stale them. For example:

* `input/<protocol>/<type>/<location>/<mutation-id>`
* `response/<protocol>/<mode>`
* `error/<protocol>/<modeled|unmodeled>`
* `fault/<protocol>/<fault>`
* `env/<VAR>/<value-class>`

For customized commands, add the command path, for example
`custom/ec2-run-instances/count/integer.alpha`.

The terminal summary prints `known failing N, NEW failing K, stale ledger
entries S`, followed by the NEW signatures, ready-to-paste ledger lines and
the stale entries. An entry is stale when every test with its signature ran
and passed; `flaky` entries never go stale. Remove stale entries.
