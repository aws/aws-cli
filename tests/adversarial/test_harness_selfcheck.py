# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Self-checks of the adversarial harness itself.

These must pass on a healthy harness regardless of CLI bugs: they prove
the guards trip, the oracles fire on planted defects, timeouts kill, the
ledger summary/gate work, the catalog is deterministic and one valid call
per protocol round-trips through wire.py with rc 0.
"""

import json
import os
import subprocess
import sys
import textwrap
import time

import pytest

from awscli import constants
from tests.adversarial.harness import REPO_ROOT, oracles, responsegen, valuegen
from tests.adversarial.harness import argv as argvmod
from tests.adversarial.harness import catalog as catalogmod
from tests.adversarial.harness.ledger import (
    LedgerError,
    Outcomes,
    parse_ledger,
    read_ledger,
)
from tests.adversarial.harness.runner import AutoReply, Reply
from tests.adversarial.harness.sandbox import FAKE_SECRET_KEY
from tests.adversarial.harness.wire import decode_cbor, encode_cbor

PYTHON = (sys.executable,)

#: One model operation per protocol (explicit, so a model update cannot
#: silently change what the self-check covers).
PROTOCOL_CASES = {
    'json': 'dynamodb describe-table',
    'rest-json': 'lambda get-function',
    'rest-xml': 'route53 get-hosted-zone',
    'rest-xml-s3': 's3api get-bucket-tagging',
    'query': 'iam get-role',
    'ec2': 'ec2 describe-instance-attribute',
    'smithy-rpc-v2-cbor': 'cloudwatchomni create-omni-slo',
}


def codes(findings):
    return {f.code for f in findings}


def python_run(adv_run, code, **kwargs):
    """Run Python code in the sandbox environment (guard loaded)."""
    return adv_run(['-c', textwrap.dedent(code)], command=PYTHON, **kwargs)


# -- guards ---------------------------------------------------------------
@pytest.mark.adv_signature('selfcheck/guard/connect')
def test_guard_blocks_non_loopback_connect_and_lookup(adv_run):
    # 192.0.2.0/24 is TEST-NET-1 and .invalid never resolves: even an
    # unguarded attempt could not reach a real service.
    result = python_run(
        adv_run,
        """
        import socket
        for target in (('192.0.2.1', 443), ('adversarial.invalid', 443)):
            try:
                socket.create_connection(target, timeout=2)
            except OSError as error:
                print(type(error).__name__)
        socket.create_connection(('127.0.0.1', 9), timeout=2)
        """,
        timeout=20,
    )
    events = [b['event'] for b in result.blocked_connects]
    assert 'blocked_connect' in events, result.describe()
    assert 'blocked_resolve' in events, result.describe()
    assert result.guard_active
    # Loopback is allowed: port 9 refuses, which is not a guard event.
    assert len(result.blocked_connects) == 2, result.describe()
    assert 'H7' in codes(oracles.check_invariants(result))


@pytest.mark.adv_signature('selfcheck/guard/cli-direct')
def test_guard_blocks_cli_without_proxy(adv_run):
    result = adv_run(
        ['sts', 'get-caller-identity', '--endpoint-url', 'https://192.0.2.1'],
        proxy=False,
        timeout=60,
    )
    assert result.blocked_connects, result.describe()
    assert not result.raw_requests
    assert result.rc == 255, result.describe()
    assert codes(oracles.check_invariants(result)) == {'H7'}


@pytest.mark.adv_signature('selfcheck/guard/not-loaded')
def test_run_without_guard_is_a_finding(adv_run):
    # -I ignores PYTHONPATH, so sitecustomize (the guard) never loads.
    result = adv_run(
        ['-I', '-c', 'print("unguarded")'], command=PYTHON, timeout=20
    )
    assert not result.guard_active, result.describe()
    assert 'H7' in codes(oracles.check_invariants(result))
    assert 'H7' not in codes(
        oracles.check_invariants(result, oracles.Expect(allow_no_guard=True))
    )


@pytest.mark.adv_signature('selfcheck/guard/outside-write')
def test_guard_refuses_writes_outside_sandbox(adv_run, tmp_path):
    target = tmp_path / 'outside.txt'
    result = python_run(
        adv_run,
        f"""
        try:
            open({str(target)!r}, 'w').write('x')
        except PermissionError as error:
            print('refused', error)
        open('inside.txt', 'w').write('fine')
        """,
    )
    assert not target.exists()
    assert 'refused' in result.stdout, result.describe()
    assert 'work/inside.txt' in result.files_written
    assert 'H6' in codes(oracles.check_invariants(result))


@pytest.mark.adv_signature('selfcheck/guard/exec')
def test_exec_of_dangerous_tool_is_recorded_and_stubbed(adv_run):
    result = python_run(
        adv_run,
        """
        import subprocess
        subprocess.run(['ssh', 'example.invalid'], check=True)
        try:
            subprocess.run(['/usr/bin/ssh', '-V'])
        except PermissionError:
            print('blocked absolute ssh')
        """,
    )
    programs = [os.path.basename(e['program']) for e in result.execs]
    assert programs.count('ssh') >= 2, result.describe()
    assert any(e['kind'] == 'stub' for e in result.execs)
    assert 'blocked absolute ssh' in result.stdout or not os.path.exists(
        '/usr/bin/ssh'
    )
    assert 'H8' in codes(oracles.check_invariants(result))
    assert not codes(
        oracles.check_invariants(
            result, oracles.Expect(allow_execs=frozenset({'ssh'}))
        )
    ) & {'H8'}


# -- oracles --------------------------------------------------------------
@pytest.mark.adv_signature('selfcheck/oracle/secret-leak')
def test_secret_leak_oracle_trips_on_planted_leak(adv_run):
    result = python_run(
        adv_run,
        f"""
        import os, pathlib, sys
        cache = pathlib.Path(os.environ['HOME'], '.aws', 'cli', 'cache')
        cache.mkdir(parents=True)
        (cache / 'creds.json').write_text('{{"s": "{FAKE_SECRET_KEY}"}}')
        sys.stderr.write('debug: ' + os.environ['AWS_SECRET_ACCESS_KEY'])
        """,
    )
    findings = oracles.check_invariants(result)
    messages = [f.message for f in findings if f.code == 'H5']
    assert any('stderr' in m for m in messages), findings
    assert any('.aws/cli/cache/creds.json' in m for m in messages), findings
    with pytest.raises(oracles.InvariantViolation) as raised:
        oracles.assert_invariants(result)
    text = str(raised.value)
    assert 'argv:' in text and 'seed:' in text and 'H5' in text


@pytest.mark.adv_signature('selfcheck/oracle/builtin-leak')
def test_builtin_leak_and_traceback_oracles(adv_run):
    result = python_run(
        adv_run,
        """
        import sys
        sys.stderr.write("aws: [ERROR]: invalid literal for int() with "
                         "base 10: 'x'\\n")
        raise SystemExit(255)
        """,
    )
    assert codes(oracles.check_invariants(result)) == {'H2'}
    result = python_run(adv_run, 'raise KeyError("boom")')
    found = codes(oracles.check_invariants(result))
    assert {'H1', 'H2'} <= found, result.describe()
    result = python_run(adv_run, 'import os; os._exit(7)')
    assert codes(oracles.check_invariants(result)) == {'H3'}


def test_contract_table_matches_constants():
    assert oracles.CONTRACT['param']['rc'] == (
        constants.PARAM_VALIDATION_ERROR_RC
    )
    assert oracles.CONTRACT['config']['rc'] == constants.CONFIGURATION_ERROR_RC
    assert oracles.CONTRACT['client']['rc'] == constants.CLIENT_ERROR_RC
    assert oracles.CONTRACT['general']['rc'] == constants.GENERAL_ERROR_RC
    assert (
        oracles.classify(
            'aws: [ERROR]: An error occurred (ParamValidation): x'
        )
        == 'param'
    )
    assert (
        oracles.classify(
            'An error occurred (Throttling) when calling the ListX operation'
        )
        == 'client'
    )
    assert oracles.classify('An error occurred (NoRegion): x') == 'config'


# -- runner -----------------------------------------------------------------
@pytest.mark.adv_signature('selfcheck/runner/timeout')
def test_timeout_kills_the_process_group(adv_run):
    started = time.monotonic()
    result = python_run(
        adv_run,
        """
        import os, subprocess, time
        child = subprocess.Popen(['sleep', '120'])
        open('child.pid', 'w').write(str(child.pid))
        time.sleep(120)
        """,
        timeout=2,
    )
    assert result.timed_out
    assert time.monotonic() - started < 30
    assert 'H4' in codes(oracles.check_invariants(result))
    pid = int((adv_run.sandbox.work / 'child.pid').read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail(f'grandchild {pid} survived the process-group kill')


@pytest.mark.adv_signature('selfcheck/runner/request-cap')
def test_request_cap_stops_a_runaway_pager(adv_run):
    # A fresh next token on every page makes the CLI page forever.
    result = adv_run(
        ['dynamodb', 'list-tables'],
        replies=lambda call: AutoReply(
            pagination_token=f'token-{call.index:04d}'
        ),
        request_cap=10,
        timeout=60,
    )
    assert result.request_cap_hit, result.describe()
    assert len(result.requests) == 11
    assert 'H4' in codes(oracles.check_invariants(result))


# -- ledger ---------------------------------------------------------------
def test_ledger_parsing_and_summary():
    entries = parse_ledger(
        textwrap.dedent(
            """
            # comment
            sig/known  # hard: a known bug
            sig/stale  # contract: fixed since
            sig/flaky  # flaky: sometimes
            """
        )
    )
    outcomes = Outcomes()
    outcomes.record('sig/known', 't::a', ok=False)
    outcomes.record('sig/new', 't::b', ok=False)
    outcomes.record('sig/stale', 't::c', ok=True)
    outcomes.record('sig/flaky', 't::d', ok=True)
    summary = outcomes.summarize(entries)
    assert summary.line() == (
        'known failing 1, NEW failing 1, stale ledger entries 1'
    )
    assert summary.new == ['sig/new'] and summary.stale == ['sig/stale']
    for bad in (
        'sig  # nope: x',
        'sig',
        'a b  # hard: x',
        'sig  # hard: x\nsig  # hard: y',
    ):
        with pytest.raises(LedgerError):
            parse_ledger(bad)
    # The shipped ledger parses.
    read_ledger()


_LEDGER_DEMO = """
import pytest

@pytest.mark.adv_signature('demo/known')
def test_known():
    assert False

@pytest.mark.adv_signature('demo/new')
def test_new():
    assert False

@pytest.mark.adv_signature('demo/stale')
def test_stale():
    pass

def test_plain():
    pass
"""


def _start_pytest(directory, ledger_text, *extra):
    directory.mkdir()
    tests = directory / 'test_ledger_demo.py'
    tests.write_text(_LEDGER_DEMO)
    ledger = directory / 'ledger.txt'
    ledger.write_text(ledger_text)
    return subprocess.Popen(
        [
            sys.executable,
            '-m',
            'pytest',
            '-p',
            'tests.adversarial.harness.plugin',
            str(tests),
            '--adv-ledger',
            str(ledger),
            '--adv-no-probe',
            '-q',
            '-p',
            'no:cacheprovider',
            '--rootdir',
            str(directory),
            *extra,
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def test_ledger_terminal_summary_and_gate(tmp_path):
    ledger = 'demo/known  # hard: x\ndemo/stale  # contract: y\n'
    all_known = 'demo/known  # hard: x\ndemo/new  # hard: y\n'
    # The three sessions run concurrently (each pays the tests import).
    runs = {
        'plain': _start_pytest(tmp_path / 'plain', ledger),
        'gated': _start_pytest(
            tmp_path / 'gated', ledger, '--adv-gate=new-only'
        ),
        'known': _start_pytest(
            tmp_path / 'known', all_known, '--adv-gate=new-only'
        ),
    }
    out = {}
    for name, proc in runs.items():
        out[name] = (proc.communicate(timeout=300)[0], proc.returncode)
    text, rc = out['plain']
    assert 'known failing 1, NEW failing 1, stale ledger entries 1' in text
    assert '2 failed' in text and rc == 1, text
    text, rc = out['gated']
    assert rc == 1, text
    # Every failure known, nothing stale: the gate passes, tests still fail.
    text, rc = out['known']
    assert '2 failed' in text
    assert 'known failing 2, NEW failing 0, stale ledger entries 0' in text
    assert rc == 0, text


# -- catalog --------------------------------------------------------------
def test_catalog_is_deterministic_and_complete(adv_catalog):
    fresh = catalogmod.build_catalog()
    cached = catalogmod.load_raw()
    for key in ('commands', 'services', 'globals'):
        assert json.dumps(fresh[key], sort_keys=True) == json.dumps(
            cached[key], sort_keys=True
        ), key
    assert not adv_catalog.errors()
    assert catalogmod.verify_denylist(adv_catalog) == []
    assert set(adv_catalog.protocols()) == {
        'ec2',
        'json',
        'query',
        'rest-json',
        'rest-xml',
        'smithy-rpc-v2-cbor',
    }
    hidden = [c for c in adv_catalog.commands.values() if c.hidden]
    assert hidden, 'hidden commands must be part of the catalog'
    ecs = adv_catalog.get('ecs create-express-gateway-service')
    assert ecs.has_arg('monitor-resources'), 'call-time args missing'
    print(
        f'catalog build {fresh["build_seconds"]}s, {len(adv_catalog)} commands'
    )


# -- valuegen / wire --------------------------------------------------------
def test_valuegen_is_seed_deterministic(adv_catalog, adv_proto):
    spec = adv_catalog.get(PROTOCOL_CASES['smithy-rpc-v2-cbor'])
    first = valuegen.baseline_params(adv_proto, spec, global_seed=1)
    again = valuegen.baseline_params(adv_proto, spec, global_seed=1)
    other = valuegen.baseline_params(adv_proto, spec, global_seed=2)
    assert first == again
    assert first != other
    assert valuegen.MUTATIONS, 'mutation registry is empty'
    assert valuegen.mutations_for('integer', 'scalar')


def test_cbor_codec_round_trip():
    value = {'a': [1, -2, 2**40, 1.5, True, None, b'\x00\xff', 'ü']}
    assert decode_cbor(encode_cbor(value)) == value


def _without_idempotency_tokens(adv_proto, spec, params):
    operation = adv_proto.operation_model(spec.service, spec.api)
    shape = operation.input_shape
    return {
        name: value
        for name, value in (params or {}).items()
        if not shape.members[name].metadata.get('idempotencyToken')
    }


@pytest.mark.parametrize('form', ['auto', 'cli-input-json'])
@pytest.mark.parametrize('protocol', sorted(PROTOCOL_CASES))
def test_baseline_round_trips_per_protocol(
    protocol, form, adv_run, adv_catalog, adv_proto, adv_signature
):
    adv_signature(f'selfcheck/roundtrip/{protocol}/{form}')
    spec = adv_catalog.get(PROTOCOL_CASES[protocol])
    assert spec.protocol == protocol.removesuffix('-s3')
    params = valuegen.baseline_params(adv_proto, spec)
    assert params, 'the self-check operations all have required members'
    argv = argvmod.render(
        spec, params, form=form, proto=adv_proto, sandbox=adv_run.sandbox
    )
    result = adv_run([*argv, '--output', 'json'], replies=AutoReply('maximal'))
    oracles.assert_invariants(result, rc=0, rejected_client_side=False)
    assert [c.operation for c in result.requests] == [spec.api]
    call = result.requests[0]
    assert _without_idempotency_tokens(adv_proto, spec, call.params) == (
        params
    )
    if result.stdout.strip():
        assert isinstance(json.loads(result.stdout), dict)


@pytest.mark.parametrize('modeled', [True, False])
@pytest.mark.parametrize('protocol', sorted(PROTOCOL_CASES))
def test_error_response_round_trips_per_protocol(
    protocol, modeled, adv_run, adv_catalog, adv_proto
):
    spec = adv_catalog.get(PROTOCOL_CASES[protocol])
    params = valuegen.baseline_params(adv_proto, spec)
    error = responsegen.error_for(
        adv_proto, spec.service, spec.api, modeled=modeled
    )
    argv = argvmod.render(
        spec, params, proto=adv_proto, sandbox=adv_run.sandbox
    )
    result = adv_run(argv, replies=Reply(error.parsed, status=error.status))
    oracles.assert_invariants(result, category='client')
    assert error.parsed['Error']['Code'] in result.stderr, result.describe()
