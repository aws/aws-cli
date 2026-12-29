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
"""Output formatters, --query, error rendering and modeled exceptions.

Research dimensions 13 (every ``--output`` x hostile data x ``--query``,
EPIPE, pager), 14 (``--cli-error-format``) and 17 (modeled exception
mapping, query-compatible error codes).

Oracles:

* ``json``: RFC 8259 JSON (R1, no NaN/Infinity);
* ``yaml``: loads (ruamel, YAML 1.2) to the same data as ``json`` (R22);
  ``yaml-stream``: every document loads;
* ``text`` / ``table``: never a builtin exception; ``off``: no stdout
  (R24); a raw terminal escape from service data is R17 (contract);
* errors: rc 254, the code in the message, a parsable structured error
  document for json/yaml, modeled members present (R26) and unmodeled
  extras absent (R25).

Signatures: ``response/output/...``, ``response/error-format/...``,
``response/modeled-error/<protocol>/...``.
"""

from __future__ import annotations

import io
import json
import re
from typing import Any

import pytest
from localstub import HTTPResponse
from ruamel.yaml import YAML

from tests.adversarial.harness import argv as argvmod
from tests.adversarial.harness import responsegen, valuegen
from tests.adversarial.harness.catalog import load_catalog
from tests.adversarial.harness.oracles import Expect, Finding
from tests.adversarial.harness.plugin import adv_options
from tests.adversarial.harness.runner import (
    Reply,
    aws_command,
    default_protocol,
)
from tests.adversarial.response_support import finding, verdict

pytestmark = [pytest.mark.adv_output]

JSON10 = {'Content-Type': 'application/x-amz-json-1.0'}
OUTPUTS = ('json', 'yaml', 'yaml-stream', 'text', 'table', 'off')


def _yaml_load_all(text: str) -> list[Any]:
    yaml = YAML(typ='safe', pure=True)
    return list(yaml.load_all(io.StringIO(text)))


#: (id, command argv, raw JSON body) for dynamodb (json protocol).
PAYLOADS = [
    (
        'nan-infinity',
        ('dynamodb', 'describe-limits'),
        b'{"AccountMaxReadCapacityUnits":NaN,"AccountMaxWriteCapacityUnits":'
        b'Infinity,"TableMaxReadCapacityUnits":-Infinity}',
    ),
    (
        'huge-ints',
        ('dynamodb', 'describe-limits'),
        b'{"AccountMaxReadCapacityUnits":'
        + str(2**70).encode()
        + b',"AccountMaxWriteCapacityUnits":-'
        + str(2**65).encode()
        + b'}',
    ),
    (
        'control-chars',
        ('dynamodb', 'list-tables'),
        json.dumps(
            {
                'TableNames': [
                    'tab\there',
                    'new\nline',
                    'cr\rret',
                    'nul\x00byte',
                    'esc\x1b[31mred\x1b[0m',
                    'rtl\u202eevil',
                    'emoji\U0001f600',
                    'wide\u4e2d\u6587',
                    'bell\x07',
                    'back\\slash',
                ]
            }
        ).encode(),
    ),
    (
        'yaml-ambiguous',
        ('dynamodb', 'list-tables'),
        json.dumps(
            {
                'TableNames': [
                    'yes',
                    'no',
                    'on',
                    'off',
                    'null',
                    '~',
                    '1e3',
                    '0o17',
                    '0x1F',
                    '- x',
                    ': x',
                    '#c',
                    '!tag',
                    '&anchor',
                    '*alias',
                    '12:30:00',
                    '2001-02-03',
                    '.inf',
                    '.nan',
                    '',
                    ' lead',
                    'trail ',
                    "'q'",
                    '"dq"',
                    '%percent',
                    '@at',
                    '`tick`',
                ]
            }
        ).encode(),
    ),
    ('empty-result', ('dynamodb', 'list-tables'), b'{}'),
    ('empty-list', ('dynamodb', 'list-tables'), b'{"TableNames":[]}'),
    (
        'many-items',
        ('dynamodb', 'list-tables'),
        json.dumps(
            {'TableNames': [f't{i:05d}' for i in range(3000)]}
        ).encode(),
    ),
    (
        'nested-document',
        ('dynamodb', 'describe-table'),
        json.dumps(
            {
                'Table': {
                    'TableName': 'tbl',
                    'KeySchema': [{'AttributeName': 'a', 'KeyType': 'HASH'}],
                    'AttributeDefinitions': [],
                    'Replicas': [
                        {'RegionName': 'r', 'GlobalSecondaryIndexes': []}
                    ],
                }
            }
        ).encode(),
    ),
]


def _argv(command: tuple[str, ...]) -> list[str]:
    if command == ('dynamodb', 'describe-table'):
        return [*command, '--table-name', 'tbl']
    return list(command)


@pytest.mark.parametrize('output', OUTPUTS)
@pytest.mark.parametrize(
    'name,command,body', PAYLOADS, ids=[p[0] for p in PAYLOADS]
)
def test_output_format_with_hostile_data(
    output, name, command, body, adv_run, adv_signature
):
    adv_signature(f'response/output/{output}/{name}')
    reply = HTTPResponse.raw(body, headers=JSON10)
    kwargs = {'replies': reply, 'timeout': 60}
    result = adv_run([*_argv(command), '--output', output], **kwargs)
    extra: list[Finding | None] = []
    if result.rc == 0:
        if output == 'off':
            extra.append(
                finding(
                    bool(result.stdout),
                    'R24',
                    '--output off printed to stdout',
                )
            )
        elif output in ('yaml', 'yaml-stream'):
            try:
                docs = _yaml_load_all(result.stdout)
            except Exception as error:  # noqa: BLE001 - any YAML error
                extra.append(
                    Finding(
                        'hard',
                        'R22',
                        f'--output {output} is not loadable YAML: '
                        f'{type(error).__name__}: {str(error)[:200]}',
                    )
                )
            else:
                if output == 'yaml' and name != 'nan-infinity':
                    expected = json.loads(body) if body.strip() else {}
                    got = docs[0] if docs else None
                    if expected and got != expected:
                        extra.append(
                            Finding(
                                'contract',
                                'R22',
                                '--output yaml loads (YAML 1.2) to data '
                                'different from the response',
                            )
                        )
        elif output in ('text', 'table'):
            extra.append(
                finding(
                    '\x1b[31m' in result.stdout,
                    'R17',
                    f'raw terminal escape from service data on '
                    f'--output {output}',
                )
            )
    verdict(
        adv_run,
        result,
        Expect(rc={0, 255}, min_requests=1),
        extra=extra,
        strict_json_output=(output == 'json'),
        rerun=kwargs,
    )


QUERIES = [
    ('scalar', 'Table.TableName'),
    ('null', 'Table.Nope'),
    ('projection', 'Table.KeySchema[*].AttributeName'),
    ('function', 'length(Table.KeySchema)'),
    ('mixed-list-dict-then-scalar', '[Table, Table.TableName]'),
    ('mixed-list-scalar-then-dict', '[Table.TableName, Table]'),
    ('nested-empty-lists', '[[], [[]]]'),
    ('list-of-null', '[Table.Nope]'),
    ('number-literal', '`1e400`'),
    ('string-with-newline', '`"a\\nb"`'),
    ('object-with-odd-keys', '{"a b": Table.TableName, "": Table}'),
    ('syntax-error', 'Table.[['),
    ('unknown-function', 'nope(Table)'),
]


@pytest.mark.parametrize('output', ['json', 'text', 'table', 'yaml'])
@pytest.mark.parametrize('name,query', QUERIES, ids=[q[0] for q in QUERIES])
def test_query_over_response(output, name, query, adv_run, adv_signature):
    adv_signature(f'response/query/{output}/{name}')
    body = PAYLOADS[-1][2]
    reply = HTTPResponse.raw(body, headers=JSON10)
    kwargs = {'replies': reply, 'timeout': 60}
    result = adv_run(
        [
            'dynamodb',
            'describe-table',
            '--table-name',
            'tbl',
            '--output',
            output,
            '--query',
            query,
        ],
        **kwargs,
    )
    verdict(
        adv_run,
        result,
        Expect(rc={0, 252, 255}),
        strict_json_output=(output == 'json'),
        rerun=kwargs,
    )


@pytest.mark.parametrize('output', ['json', 'text', 'yaml-stream', 'table'])
def test_closed_stdout_epipe(output, adv_run, adv_signature):
    """The reader goes away after 1 byte: no traceback, sane rc."""
    adv_signature(f'response/output/epipe/{output}')
    body = PAYLOADS[6][2]
    reply = HTTPResponse.raw(body, headers=JSON10)
    script = 'set -o pipefail; "$@" | head -c 1 > /dev/null'
    result = adv_run(
        ['dynamodb', 'list-tables', '--output', output],
        command=('/bin/bash', '-c', script, 'bash', *aws_command()),
        replies=reply,
        timeout=60,
    )
    verdict(
        adv_run,
        result,
        Expect(rc={0, 1, 255, 141}, allow_execs=frozenset({'head'})),
    )


@pytest.mark.parametrize(
    'pager,expected',
    # stdout is a pipe under the runner, so the pager may be skipped
    # entirely (rc 0); a missing pager may only fail cleanly.
    [
        ('false', {0, 255}),
        ('adversarial-no-such-pager', {0, 253, 255}),
        ('cat', {0}),
    ],
    ids=['pager-fails', 'pager-missing', 'pager-cat'],
)
def test_pager_variants(pager, expected, adv_run, adv_signature):
    adv_signature(f'response/output/pager/{pager.split("-")[0]}')
    body = PAYLOADS[6][2]
    kwargs = {
        'replies': HTTPResponse.raw(body, headers=JSON10),
        'env': {'AWS_PAGER': pager},
        'timeout': 60,
    }
    result = adv_run(['dynamodb', 'list-tables'], **kwargs)
    verdict(
        adv_run,
        result,
        Expect(rc=expected, allow_execs=frozenset({pager, 'sh'})),
        rerun=kwargs,
    )


# -- dimension 14: --cli-error-format --------------------------------------
ERROR_FORMATS = ('legacy', 'enhanced', 'json', 'yaml', 'text', 'table')

#: lambda invoke EC2UnexpectedException: modeled members Type and
#: EC2ErrorCode; ``Unmodeled`` is an extra field that must not appear.
MODELED_ERROR_BODY = json.dumps(
    {
        'Type': 'Service',
        'Message': 'modeled boom',
        'EC2ErrorCode': 'ec2-code-123',
        'UnmodeledExtraField': 'must-not-appear',
    }
).encode()


def _lambda_error(
    body: bytes, code: str = 'EC2UnexpectedException', status: int = 502
) -> HTTPResponse:
    return HTTPResponse.raw(
        body,
        status=status,
        headers={
            'Content-Type': 'application/json',
            'x-amzn-ErrorType': code,
            'x-amzn-RequestId': 'adv',
        },
    )


def _structured_error(stderr: str, error_format: str) -> Any:
    if error_format == 'json':
        start = stderr.find('{')
        return json.loads(stderr[start:]) if start >= 0 else None
    if error_format == 'yaml':
        docs = _yaml_load_all(stderr)
        return docs[0] if docs else None
    return None


ERROR_BODIES = [
    ('modeled-with-members', MODELED_ERROR_BODY, 'EC2UnexpectedException'),
    (
        'message-newlines-ansi',
        json.dumps({'Message': 'line1\nline2\x1b[31m\u202e'}).encode(),
        'EC2UnexpectedException',
    ),
    (
        'message-very-long',
        json.dumps({'Message': 'm' * 100_000}).encode(),
        'EC2UnexpectedException',
    ),
    ('code-empty', b'{"message":"m"}', ''),
    (
        'unmodeled-extra-fields',
        json.dumps(
            {'message': 'm', 'Nested': {'a': [1, {'b': None}]}, 'Number': 5}
        ).encode(),
        'WeirdUnmodeledError',
    ),
    (
        'nested-member-wrong-type',
        json.dumps(
            {
                'Message': 'm',
                'Type': {'not': 'a string'},
                'EC2ErrorCode': [1, 2],
            }
        ).encode(),
        'EC2UnexpectedException',
    ),
]


@pytest.mark.parametrize('error_format', ERROR_FORMATS)
@pytest.mark.parametrize(
    'name,body,code', ERROR_BODIES, ids=[b[0] for b in ERROR_BODIES]
)
def test_error_format_rendering(
    error_format, name, body, code, adv_run, adv_signature
):
    adv_signature(f'response/error-format/{error_format}/{name}')
    kwargs = {'replies': _lambda_error(body, code), 'timeout': 60}
    result = adv_run(
        [
            'lambda',
            'invoke',
            '--function-name',
            'f',
            'out.json',
            '--cli-error-format',
            error_format,
        ],
        **kwargs,
    )
    extra: list[Finding | None] = []
    if error_format in ('json', 'yaml'):
        try:
            doc = _structured_error(result.stderr, error_format)
        except Exception as error:  # noqa: BLE001 - any decode error
            doc = None
            extra.append(
                Finding(
                    'hard',
                    'R27',
                    f'--cli-error-format {error_format} printed an '
                    f'unparsable error document: {error!r}'[:300],
                )
            )
        if isinstance(doc, dict):
            extra.append(
                finding(
                    'UnmodeledExtraField' in json.dumps(doc, default=str),
                    'R25',
                    'an unmodeled error field was rendered',
                )
            )
            if name == 'modeled-with-members':
                extra.append(
                    finding(
                        'EC2ErrorCode' not in doc,
                        'R26',
                        'the modeled member EC2ErrorCode is missing',
                    )
                )
        elif doc is None and not extra:
            extra.append(
                Finding(
                    'contract',
                    'R27',
                    f'--cli-error-format {error_format} printed no '
                    'structured error document',
                )
            )
    if error_format == 'enhanced' and name == 'modeled-with-members':
        extra.append(
            finding(
                'ec2-code-123' not in result.stderr,
                'R26',
                'enhanced format omitted the modeled member',
            )
        )
    verdict(adv_run, result, Expect(rc=254), extra=extra, rerun=kwargs)


# -- dimension 17: modeled exception mapping --------------------------------
def _simple_spec(spec) -> bool:
    if spec.kind != 'operation' or spec.streaming or spec.denylisted:
        return False
    for arg in spec.required_args:
        if arg.source != 'model' or arg.type not in ('string', None):
            return False
    return True


def _modeled_cases(opts) -> list[Any]:
    catalog = load_catalog()
    proto = default_protocol()
    pinned = [
        'dynamodb describe-table',
        'iam get-role',
        'lambda get-function',
        'ec2 describe-instance-attribute',
        'route53 get-hosted-zone',
        'cloudwatchomni list-domains',
        'sqs get-queue-url',
        's3api get-bucket-tagging',
    ]
    specs = [catalog.get(p) for p in pinned]
    candidates = [
        s
        for s in catalog.iter_operations()
        if _simple_spec(s) and opts.wants(s.service, s.top)
    ]
    specs += opts.sample_items(
        candidates,
        default=12,
        label='modeled-errors',
        key=lambda s: s.path,
        group=lambda s: s.protocol,
    )
    params = []
    seen = set()
    for spec in specs:
        if spec is None or spec.path in seen:
            continue
        seen.add(spec.path)
        if not opts.wants(spec.service, spec.top):
            continue
        names = responsegen.modeled_errors(proto, spec.service, spec.api)
        limit = None if opts.tier == 'nightly' else 2
        for index, shape in enumerate(names[:limit]):
            params.append(
                pytest.param(
                    spec.path,
                    index,
                    shape,
                    id=f'{spec.path.replace(" ", "-")}-{shape}',
                    marks=pytest.mark.adv_signature(
                        f'response/modeled-error/{spec.protocol}/'
                        f'{"pinned" if spec.path in pinned else "sampled"}'
                    ),
                )
            )
    return params


def pytest_generate_tests(metafunc):
    if 'modeled_path' in metafunc.fixturenames:
        metafunc.parametrize(
            'modeled_path,error_index,shape_name',
            _modeled_cases(adv_options(metafunc.config)),
        )


def test_modeled_error_maps_to_client_error(
    modeled_path, error_index, shape_name, adv_run, adv_sandbox
):
    proto = default_protocol()
    spec = load_catalog().get(modeled_path)
    shapes = sorted(
        proto.operation_model(spec.service, spec.api).error_shapes,
        key=lambda s: s.name,
    )
    error = responsegen.error_for(
        proto,
        spec.service,
        spec.api,
        modeled=True,
        index=[s.name for s in shapes].index(shape_name),
    )
    params = valuegen.baseline_params(proto, spec)
    argv = argvmod.render(spec, params, proto=proto, sandbox=adv_sandbox)
    kwargs = {
        'replies': Reply(error.parsed, status=error.status),
        'timeout': 60,
    }
    result = adv_run([*argv, '--cli-error-format', 'json'], **kwargs)
    code = error.parsed['Error']['Code']
    pattern = re.compile(
        rf'An error occurred \({re.escape(code)}\) when calling the '
        rf'{re.escape(spec.api)} operation'
    )
    extra = [
        finding(
            not pattern.search(result.stderr)
            and f'"Code": "{code}"' not in result.stderr,
            'R26',
            f'the modeled error {code} was not reported with its code',
        )
    ]
    verdict(
        adv_run, result, Expect(category='client'), extra=extra, rerun=kwargs
    )


@pytest.mark.parametrize(
    'header,expected_code',
    [
        (
            'AWS.SimpleQueueService.NonExistentQueue;Sender',
            'AWS.SimpleQueueService.NonExistentQueue',
        ),
        # Only the two-part form is specified; other shapes just must
        # not crash.
        ('OnlyCode', None),
        ('A;B;C', None),
        (';Sender', None),
    ],
    ids=['two-parts', 'one-part', 'three-parts', 'empty-code'],
)
def test_query_compatible_error_code(
    header, expected_code, adv_run, adv_signature
):
    adv_signature(f'response/modeled-error/json/query-compat/{header[:9]}')
    reply = HTTPResponse.raw(
        b'{"__type":"com.amazonaws.sqs#QueueDoesNotExist","message":"m"}',
        status=400,
        headers={
            'Content-Type': 'application/x-amz-json-1.0',
            'x-amzn-query-error': header,
        },
    )
    kwargs = {'replies': reply, 'timeout': 60}
    result = adv_run(['sqs', 'get-queue-url', '--queue-name', 'q'], **kwargs)
    extra = []
    if expected_code:
        extra.append(
            finding(
                f'({expected_code})' not in result.stderr,
                'R26',
                f'x-amzn-query-error {header!r} did not yield code '
                f'{expected_code}',
            )
        )
    verdict(adv_run, result, Expect(rc=254), extra=extra, rerun=kwargs)
