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
"""Shape-aware response value mutations (type confusion per member).

Research dimensions 4 (type confusion, timestamps in every format, empty
vs null, extra and missing fields) and 5 (header/status-bound members).

For each selected operation the valid ``maximal`` output is generated
from its output shape (responsegen), one body member of each type is
picked deterministically, and its *wire* value is replaced:

* json / rest-json / CBOR: structurally, in the decoded body document;
* query / ec2 / rest-xml: by replacing the element text of a sentinel
  scalar (structure is the document suite's job).

Oracle: the CLI renders the value (rc 0, RFC 8259 JSON) or fails with a
parse error (rc 255); a builtin exception (H2), a traceback, or a
*silent coercion* (R5: a string member iterated into characters, a dict
into its keys, ``true`` into epoch 1) is a finding.  Timestamp cases run
under ``cli_timestamp_format`` ``iso8601`` and ``wire``.

Signatures: ``response/value/<protocol>/<type>/<mutation>`` (operation
independent, so model churn cannot stale the ledger).
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import pytest
from localstub import HTTPResponse
from localstub.http.headers import Headers

from tests.adversarial.harness import argv as argvmod
from tests.adversarial.harness import responsegen, valuegen
from tests.adversarial.harness.catalog import load_catalog
from tests.adversarial.harness.oracles import Expect, Finding
from tests.adversarial.harness.plugin import adv_options
from tests.adversarial.harness.runner import default_protocol
from tests.adversarial.harness.wire import decode_cbor, encode_cbor
from tests.adversarial.response_support import (
    PROTO_CASES,
    OpCase,
    base_headers,
    raw_reply,
    serialized,
    strict_json,
    verdict,
)

pytestmark = [pytest.mark.adv_output]

RAW = '@@ADVRAW@@'
SENTINEL_TS = datetime(2001, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
SENTINEL_INT = 987654321
SENTINEL_FLOAT = 98765.25
SENTINEL_STR = 'ADVSENTINELSTRING'


@dataclass(frozen=True)
class Mut:
    id: str
    #: A python value for json/cbor documents (RAW + raw_text for
    #: non-JSON tokens); ``xml`` is the element text for XML protocols.
    value: Any = None
    raw_text: str | None = None
    xml: str | None = None
    #: Output that proves a silent coercion (R5) when rc is 0.
    coerced: Any = None


_TS_FORMATS = [
    Mut('iso8601', '2001-02-03T04:05:06Z', xml='2001-02-03T04:05:06Z'),
    Mut(
        'iso8601-fraction',
        '2001-02-03T04:05:06.123456Z',
        xml='2001-02-03T04:05:06.123456Z',
    ),
    Mut('iso8601-no-tz', '2001-02-03T04:05:06', xml='2001-02-03T04:05:06'),
    Mut(
        'iso8601-offset',
        '2001-02-03T04:05:06+05:30',
        xml='2001-02-03T04:05:06+05:30',
    ),
    Mut(
        'rfc822',
        'Sat, 03 Feb 2001 04:05:06 GMT',
        xml='Sat, 03 Feb 2001 04:05:06 GMT',
    ),
    Mut('epoch-seconds', 981173106, xml='981173106'),
    Mut('epoch-fraction', 981173106.125, xml='981173106.125'),
    Mut('epoch-millis', 981173106000, xml='981173106000'),
    Mut('leap-second', '2016-12-31T23:59:60Z', xml='2016-12-31T23:59:60Z'),
    Mut('invalid-date', '2020-02-30T00:00:00Z', xml='2020-02-30T00:00:00Z'),
    Mut('alpha', 'notatime', xml='notatime'),
    Mut('empty', '', xml=''),
    Mut('huge', RAW, raw_text='1e300', xml='1e300'),
    Mut('negative-huge', -99999999999999, xml='-99999999999999'),
    Mut('bool', True, coerced='1970-01-01T00:00:01'),
    Mut('year-zero', '0000-01-01T00:00:00Z', xml='0000-01-01T00:00:00Z'),
]

TABLE: dict[str, list[Mut]] = {
    'list': [
        Mut('string', 'xyz', coerced=['x', 'y', 'z']),
        Mut('object', {'zq': 1}, coerced=['zq']),
        Mut('int', 5),
        Mut('null', None),
    ],
    'map': [Mut('list', [1, 2]), Mut('string', 'xyz'), Mut('null', None)],
    'structure': [
        Mut('string', 'x'),
        Mut('list', []),
        Mut('null', None),
        Mut('extra-member', {'AdversarialUnknown': {'deep': [1, 2]}}),
    ],
    'integer': [
        Mut('alpha', 'abc', xml='abc'),
        Mut('numeric-string', '12', xml=' 12 '),
        Mut('float', 1.5, xml='1.5'),
        Mut('huge', 2**64, xml=str(2**64)),
        Mut('digits-5000', RAW, raw_text='9' * 5000, xml='9' * 5000),
        Mut('bool', True, xml='true'),
        Mut('empty', '', xml=''),
    ],
    'float': [
        Mut('alpha', 'abc', xml='abc'),
        Mut('nan-string', 'NaN', xml='NaN'),
        Mut('infinity-string', 'Infinity', xml='Infinity'),
        Mut('overflow', RAW, raw_text='1e400', xml='1e400'),
        Mut('bool', True, xml='true'),
    ],
    'boolean': [Mut('string', 'true'), Mut('int', 1), Mut('null', None)],
    'timestamp': _TS_FORMATS,
    'blob': [
        Mut('invalid-base64', '!!!', xml='!!!'),
        Mut('int', 5, xml='5'),
        Mut('unpadded', 'YWJj', xml='YWJ'),
    ],
    'string': [
        Mut('int', 123, xml='123'),
        Mut('object', {}),
        Mut('list', []),
        Mut('control-chars', 'a\x00b\x1b[31mred\u202e', xml='a&#x1b;b'),
        Mut('long', 'x' * 200_000, xml='x' * 200_000),
        Mut('empty', '', xml=''),
    ],
}
TABLE['long'] = TABLE['integer']
TABLE['double'] = TABLE['float']

XML_PROTOCOLS = ('query', 'ec2', 'rest-xml')

#: Pinned operations: the protocol representatives plus a few with rich
#: output shapes (timestamps, maps, blobs, floats, nested structures).
PINNED = (
    'dynamodb describe-table',
    'dynamodb describe-limits',
    'lambda get-function-configuration',
    'lambda list-functions',
    'iam list-users',
    'iam get-account-summary',
    'ec2 describe-regions',
    'ec2 describe-instances',
    'route53 list-hosted-zones',
    's3api list-buckets',
    'cloudwatchomni list-domains',
    'sqs get-queue-attributes',
    'kms list-keys',
)


def _shape_type(shape) -> str:
    return shape.type_name


def _body_members(operation) -> dict[str, Any]:
    shape = operation.output_shape
    if shape is None:
        return {}
    if shape.serialization.get('payload'):
        return {}
    return {
        name: member
        for name, member in shape.members.items()
        if member.serialization.get('location') in (None, 'body')
        and not member.serialization.get('eventstream')
        and not member.serialization.get('streaming')
    }


def _walk(shape, value, path, depth=0) -> Iterator[tuple[tuple, Any]]:
    """(parsed path, shape) for every value present in ``value``."""
    yield path, shape
    if depth > 6:
        return
    kind = shape.type_name
    if kind == 'structure' and isinstance(value, dict):
        for name, member in sorted(shape.members.items()):
            if name in value:
                yield from _walk(member, value[name], (*path, name), depth + 1)
    elif kind == 'list' and isinstance(value, list) and value:
        yield from _walk(shape.member, value[0], (*path, 0), depth + 1)
    elif kind == 'map' and isinstance(value, dict) and value:
        key = sorted(value)[0]
        yield from _walk(shape.value, value[key], (*path, key), depth + 1)


def _output(spec_service: str, api: str) -> dict:
    return responsegen.output_for(
        default_protocol(), spec_service, api, mode='maximal'
    )


def _signature_kind(shape) -> str:
    """The member class used in signatures.

    A list or map is labelled with its element type: a string given to a
    list of structures crashes the parser while the same string given to
    a list of strings is silently split into characters, so the two must
    not share one ledger signature.
    """
    kind = shape.type_name
    if kind == 'list':
        return f'list-of-{shape.member.type_name}'
    if kind == 'map':
        return f'map-of-{shape.value.type_name}'
    return kind


def _leaf_shapes(service: str, api: str) -> dict[str, tuple[tuple, Any]]:
    proto = default_protocol()
    operation = proto.operation_model(service, api)
    parsed = _output(service, api)
    found: dict[str, tuple[tuple, Any]] = {}
    for name, member in sorted(_body_members(operation).items()):
        if name not in parsed:
            continue
        for path, shape in _walk(member, parsed[name], (name,)):
            kind = _shape_type(shape)
            if kind in TABLE and kind not in found:
                found[kind] = (path, shape)
    return found


def leaf_paths(service: str, api: str) -> dict[str, tuple]:
    """First (sorted) body path per member type in the maximal output."""
    return {k: v[0] for k, v in _leaf_shapes(service, api).items()}


def _protocol_of(service: str) -> str:
    return str(default_protocol().service_model(service).resolved_protocol)


def _ops(opts) -> list[tuple[str, str, str, tuple]]:
    catalog = load_catalog()
    specs = [catalog.get(path) for path in PINNED]
    if opts.tier != 'smoke':
        extra = [
            s
            for s in catalog.iter_operations()
            if s.kind == 'operation'
            and not s.required_args
            and not s.streaming
            and s.protocol
        ]
        specs += opts.sample_items(
            extra,
            default=40,
            label='response-values',
            key=lambda s: s.path,
            group=lambda s: s.protocol,
        )
    seen = set()
    result = []
    for spec in specs:
        if spec is None or spec.path in seen:
            continue
        seen.add(spec.path)
        if not opts.wants(spec.service, spec.top):
            continue
        result.append((spec.path, spec.service, spec.api, tuple(spec.argv)))
    return result


def _cases(opts) -> list[Any]:
    params = []
    for path, service, api, argv in _ops(opts):
        protocol = _protocol_of(service)
        try:
            shapes = _leaf_shapes(service, api)
        except Exception:  # noqa: BLE001 - model oddity: no cases
            continue
        for kind, (leaf, leaf_shape) in sorted(shapes.items()):
            sig_kind = _signature_kind(leaf_shape)
            if protocol in XML_PROTOCOLS and kind in (
                'list',
                'map',
                'structure',
                'boolean',
            ):
                continue
            muts = [
                m
                for m in TABLE[kind]
                if protocol not in XML_PROTOCOLS or m.xml is not None
            ]
            if opts.tier == 'smoke' and kind != 'timestamp':
                rng = opts.rng(f'response-values:{path}:{kind}')
                muts = sorted(
                    rng.sample(muts, min(2, len(muts))), key=lambda m: m.id
                )
            formats = ('iso8601', 'wire') if kind == 'timestamp' else (None,)
            if opts.tier == 'smoke' and kind == 'timestamp':
                # Every format, but only on one operation per protocol.
                if path not in _first_with_timestamp(opts, protocol):
                    continue
            for mut in muts:
                for fmt in formats:
                    suffix = f'/{fmt}' if fmt else ''
                    params.append(
                        pytest.param(
                            (
                                argv,
                                service,
                                api,
                                protocol,
                                kind,
                                leaf,
                                mut,
                                fmt,
                            ),
                            id=f'{path.replace(" ", "-")}-{kind}-{mut.id}'
                            + (f'-{fmt}' if fmt else ''),
                            marks=pytest.mark.adv_signature(
                                f'response/value/{protocol}/{sig_kind}/'
                                f'{mut.id}{suffix}'
                            ),
                        )
                    )
    return params


_FIRST_TS: dict[str, str] = {}


def _first_with_timestamp(opts, protocol: str) -> set[str]:
    if not _FIRST_TS:
        for path, service, api, _ in _ops(opts):
            proto = _protocol_of(service)
            if proto in _FIRST_TS:
                continue
            try:
                if 'timestamp' in leaf_paths(service, api):
                    _FIRST_TS[proto] = path
            except Exception:  # noqa: BLE001
                continue
    return {_FIRST_TS.get(protocol, '')}


def pytest_generate_tests(metafunc):
    if 'value_case' in metafunc.fixturenames:
        metafunc.parametrize(
            'value_case', _cases(adv_options(metafunc.config))
        )


# -- mutation of the wire document -----------------------------------------
def _serial_key(shape, name: str, protocol: str) -> str:
    member = shape.members[name]
    if protocol == 'smithy-rpc-v2-cbor':
        return name
    return member.serialization.get('name', name)


def _doc_path(operation, path: tuple, protocol: str) -> list:
    """Translate a parsed path to keys of the decoded body document."""
    shape = operation.output_shape
    out = []
    for step in path:
        if isinstance(step, int):
            out.append(step)
            shape = shape.member
        elif shape.type_name == 'map':
            out.append(step)
            shape = shape.value
        else:
            out.append(_serial_key(shape, step, protocol))
            shape = shape.members[step]
    return out


def _set(doc, path: list, value) -> Any:
    if not path:
        return value
    target = doc
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value
    return doc


def _xml_sentinel(kind: str):
    return {
        'integer': SENTINEL_INT,
        'long': SENTINEL_INT,
        'float': SENTINEL_FLOAT,
        'double': SENTINEL_FLOAT,
        'timestamp': SENTINEL_TS,
        'blob': b'ADVSENTINELBLOB',
        'string': SENTINEL_STR,
    }[kind]


_XML_TOKENS = {
    'integer': [str(SENTINEL_INT)],
    'long': [str(SENTINEL_INT)],
    'float': ['98765.25'],
    'double': ['98765.25'],
    'timestamp': [
        '2001-02-03T04:05:06Z',
        '2001-02-03T04:05:06.000Z',
        '2001-02-03T04:05:06.000000Z',
        'Sat, 03 Feb 2001 04:05:06 GMT',
        '981173106',
    ],
    'blob': ['QURWU0VOVElORUxCTE9C'],
    'string': [SENTINEL_STR],
}


def _mutated_body(case: tuple) -> tuple[bytes, dict]:
    argv, service, api, protocol, kind, leaf, mut, _ = case
    proto = default_protocol()
    operation = proto.operation_model(service, api)
    parsed = _output(service, api)
    if protocol in XML_PROTOCOLS:
        parsed = _set(copy.deepcopy(parsed), list(leaf), _xml_sentinel(kind))
        response = serialized(service, api, parsed)
        body = response.body
        body = body.encode() if isinstance(body, str) else body
        for token in _XML_TOKENS[kind]:
            needle = f'>{token}<'.encode()
            if needle in body:
                text = (
                    mut.xml.replace('&', '&amp;')
                    if '&#' not in mut.xml
                    else mut.xml
                )
                body = body.replace(needle, f'>{text}<'.encode(), 1)
                break
        else:
            raise AssertionError(
                f'harness: sentinel for {kind} not found in the body'
            )
        return body, {}
    response = serialized(service, api, parsed)
    body = response.body
    body = body.encode() if isinstance(body, str) else body
    if protocol == 'smithy-rpc-v2-cbor':
        doc = decode_cbor(body)
        value = mut.value
        if value == RAW:
            value = float(mut.raw_text)
        doc = _set(doc, _doc_path(operation, leaf, protocol), value)
        return encode_cbor(doc), {}
    doc = json.loads(body) if body else {}
    doc = _set(doc, _doc_path(operation, leaf, protocol), mut.value)
    text = json.dumps(doc)
    if mut.value == RAW:
        text = text.replace(f'"{RAW}"', mut.raw_text, 1)
    return text.encode('utf-8'), {}


def command_argv(argv: tuple, sandbox) -> list[str]:
    """The command words plus a valid baseline for required args."""
    spec = load_catalog().get(' '.join(argv))
    if spec is None or not spec.required_args:
        return list(argv)
    proto = default_protocol()
    params = valuegen.baseline_params(proto, spec)
    return argvmod.render(spec, params, proto=proto, sandbox=sandbox)


def _contains(obj: Any, needle: Any) -> bool:
    if obj == needle:
        return True
    if isinstance(needle, str) and isinstance(obj, str):
        return obj.startswith(needle)
    if isinstance(obj, dict):
        return any(_contains(v, needle) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains(v, needle) for v in obj)
    return False


def test_value_mutation(value_case, adv_run, adv_sandbox):
    argv, service, api, protocol, kind, leaf, mut, fmt = value_case
    body, _ = _mutated_body(value_case)
    argv = command_argv(argv, adv_sandbox)
    case = OpCase(protocol, service, api, argv, '')
    if fmt is not None:
        adv_sandbox.write_config(
            '[default]\ncli_timestamp_format = '
            f'{fmt}\ns3 =\n  preferred_transfer_client = classic\n'
        )
    headers = base_headers(case)
    reply = raw_reply(case, body, 200, headers)
    kwargs = {'replies': reply, 'timeout': 60}
    result = adv_run([*argv, '--output', 'json'], **kwargs)
    extra: list[Finding | None] = []
    if mut.coerced is not None and result.rc == 0:
        try:
            output = strict_json(result.stdout) if result.stdout else {}
        except ValueError:
            output = {}
        if _contains(output, mut.coerced):
            extra.append(
                Finding(
                    'contract',
                    'R5',
                    f'{kind} member {".".join(map(str, leaf))} given '
                    f'{mut.id} was silently coerced to {mut.coerced!r}',
                )
            )
    verdict(
        adv_run,
        result,
        Expect(rc={0, 255}, min_requests=1),
        extra=extra,
        strict_json_output=True,
        rerun=kwargs,
    )


# -- header / status bound members (dimension 5) ---------------------------
HEAD_OBJECT = OpCase(
    'rest-xml',
    's3',
    'HeadObject',
    ('s3api', 'head-object', '--bucket', 'bkt', '--key', 'k'),
    '',
)
GET_CONCURRENCY = OpCase(
    'rest-json',
    'lambda',
    'GetFunctionConcurrency',
    ('lambda', 'get-function-concurrency', '--function-name', 'f'),
    '',
)
GET_OBJECT_TAGGING = OpCase(
    'rest-xml',
    's3',
    'GetObjectTagging',
    ('s3api', 'get-object-tagging', '--bucket', 'bkt', '--key', 'k'),
    '',
)

HEADER_CASES = [
    ('content-length-alpha', HEAD_OBJECT, {'Content-Length-Override': 'abc'}),
    (
        'content-length-negative',
        HEAD_OBJECT,
        {'Content-Length-Override': '-1'},
    ),
    (
        'content-length-huge',
        HEAD_OBJECT,
        {'Content-Length-Override': '99999999999999999999'},
    ),
    ('parts-count-alpha', HEAD_OBJECT, {'x-amz-mp-parts-count': 'abc'}),
    ('last-modified-never', HEAD_OBJECT, {'Last-Modified': 'never'}),
    ('last-modified-epoch', HEAD_OBJECT, {'Last-Modified': '981173106'}),
    ('expires-garbage', HEAD_OBJECT, {'Expires': 'soon-ish'}),
    (
        'meta-mixed-case',
        HEAD_OBJECT,
        {'x-amz-meta-MiXeD': 'v', 'x-amz-meta-': 'empty-name'},
    ),
    ('meta-non-ascii-value', HEAD_OBJECT, {'x-amz-meta-k': 'caf\xe9'}),
    ('delete-marker-not-bool', HEAD_OBJECT, {'x-amz-delete-marker': 'yes'}),
    ('missing-meta-count-alpha', HEAD_OBJECT, {'x-amz-missing-meta': 'many'}),
    (
        'version-id-header-only',
        GET_OBJECT_TAGGING,
        {'x-amz-version-id': 'v' * 5000},
    ),
]

BODY_INT_CASES = [
    ('reserved-concurrency-alpha', b'{"ReservedConcurrentExecutions":"abc"}'),
    ('reserved-concurrency-float', b'{"ReservedConcurrentExecutions":1.5}'),
    (
        'reserved-concurrency-huge',
        b'{"ReservedConcurrentExecutions":' + b'9' * 5000 + b'}',
    ),
]


@pytest.mark.parametrize(
    'name,case,headers',
    [
        pytest.param(
            n,
            c,
            h,
            id=n,
            marks=pytest.mark.adv_signature(f'response/header/{n}'),
        )
        for n, c, h in HEADER_CASES
    ],
)
def test_header_bound_member(name, case, headers, adv_run):
    headers = dict(headers)
    response = serialized(case.service, case.operation, {})
    merged = dict(response.headers.items())
    override = headers.pop('Content-Length-Override', None)
    merged.update(headers)
    merged.setdefault('x-amz-request-id', 'adversarial')
    body = response.body if isinstance(response.body, bytes) else b''
    if case.operation == 'GetObjectTagging':
        body = (
            b'<Tagging><TagSet><Tag><Key>k</Key><Value>v</Value></Tag>'
            b'</TagSet></Tagging>'
        )
    items = [
        (k, v) for k, v in merged.items() if k.lower() != 'content-length'
    ]
    items.append(('Content-Length', override or str(len(body))))
    reply = HTTPResponse(
        status=200, headers=Headers.from_items(items), body=body
    )
    kwargs = {'replies': reply, 'timeout': 60}
    result = adv_run([*case.argv, '--output', 'json'], **kwargs)
    verdict(
        adv_run,
        result,
        Expect(rc={0, 255}, min_requests=1),
        strict_json_output=True,
        rerun=kwargs,
    )


@pytest.mark.parametrize(
    'name,body',
    [
        pytest.param(
            n,
            b,
            id=n,
            marks=pytest.mark.adv_signature(f'response/body-int/{n}'),
        )
        for n, b in BODY_INT_CASES
    ],
)
def test_rest_json_integer_member(name, body, adv_run):
    reply = raw_reply(GET_CONCURRENCY, body)
    kwargs = {'replies': reply, 'timeout': 60}
    result = adv_run([*GET_CONCURRENCY.argv, '--output', 'json'], **kwargs)
    verdict(
        adv_run,
        result,
        Expect(rc={0, 255}, min_requests=1),
        strict_json_output=True,
        rerun=kwargs,
    )


@pytest.mark.adv_signature('response/value/missing-required-members')
@pytest.mark.parametrize('protocol', sorted(PROTO_CASES))
def test_missing_required_members_render(protocol, adv_run):
    """Every required output member missing: tolerated, rc 0."""
    case = PROTO_CASES[protocol]
    response = serialized(case.service, case.operation, {})
    kwargs = {'replies': response, 'timeout': 60}
    result = adv_run([*case.argv, '--output', 'json'], **kwargs)
    verdict(
        adv_run,
        result,
        Expect(rc=0, min_requests=1),
        strict_json_output=True,
        rerun=kwargs,
    )
