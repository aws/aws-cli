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
"""Document-level response body mutations, per protocol.

Research dimensions 1-3 (json/rest-json, query/ec2/rest-xml, CBOR).  The
parser paths are protocol-generic, so one pinned operation per protocol
(``PROTO_CASES``) carries every mutation.  Expectations:

* ``reject``: the body is not a valid response, so the CLI must fail
  (rc 255 ResponseParserError, or 254 when the status is an error).  A
  silent rc 0 is a contract finding (C2).
* ``either``: tolerating it is fine; only the global invariants apply
  (no builtin exception text, no traceback, no hang, strict JSON out).

Signatures: ``response/document/<protocol>/<mutation>``.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from tests.adversarial.harness.oracles import Expect
from tests.adversarial.harness.plugin import adv_options
from tests.adversarial.response_support import (
    PROTO_CASES,
    finding,
    raw_reply,
    verdict,
)

pytestmark = [pytest.mark.adv_output]

DEEP = 100_000
HUGE_DIGITS = '9' * 5000


@dataclass(frozen=True)
class Doc:
    id: str
    body: bytes
    status: int = 200
    expect: str = 'either'  # reject | either | client-error
    headers: tuple[tuple[str, str], ...] = ()
    #: Text that must never reach stdout (e.g. an XXE target's content).
    forbidden_stdout: str | None = None


def _json_docs(member: str) -> list[Doc]:
    return [
        Doc(
            'invalid-json-truncated', f'{{"{member}":['.encode(), 200, 'reject'
        ),
        Doc('invalid-json-garbage', b'<html>oops</html>', 200, 'reject'),
        Doc('top-level-list', b'[]', 200, 'reject'),
        Doc('top-level-string', b'"x"', 200, 'reject'),
        Doc('top-level-null', b'null', 200, 'reject'),
        Doc('top-level-number', b'5', 200, 'reject'),
        Doc('top-level-true', b'true', 200, 'reject'),
        Doc('invalid-utf8', b'{"Extra":"\xff\xfe"}', 200, 'reject'),
        Doc('utf8-bom', b'\xef\xbb\xbf{}', 200, 'either'),
        Doc('nan-literal-extra', b'{"Extra":NaN}', 200, 'either'),
        Doc(
            'huge-int-extra',
            b'{"Extra":' + HUGE_DIGITS.encode() + b'}',
            200,
            'reject',
        ),
        Doc(
            'deep-nesting-extra',
            b'{"Extra":' + b'[' * DEEP + b']' * DEEP + b'}',
            200,
            'either',
        ),
        Doc(
            'duplicate-keys',
            f'{{"{member}":[],"{member}":[]}}'.encode(),
            200,
            'either',
        ),
        Doc('empty-200', b'', 200, 'either'),
        Doc('whitespace-200', b'  \r\n ', 200, 'either'),
        Doc('error-body-list', b'[]', 400, 'client-error'),
        Doc('error-body-string', b'"boom"', 400, 'client-error'),
        Doc('error-body-null', b'null', 400, 'client-error'),
        Doc(
            'error-type-int',
            b'{"__type":123,"message":"m"}',
            400,
            'client-error',
        ),
        Doc(
            'error-code-int', b'{"code":5,"message":"m"}', 400, 'client-error'
        ),
        Doc(
            'error-message-object',
            b'{"__type":"Boom","message":{"a":1}}',
            400,
            'client-error',
        ),
        Doc(
            'error-hash-type',
            b'{"__type":"com.amazon.coral#ResourceNotFoundException",'
            b'"message":"m"}',
            400,
            'client-error',
        ),
        Doc(
            'error-colon-type',
            b'{"__type":"Boom:http://internal.example/","message":"m"}',
            400,
            'client-error',
        ),
        Doc(
            'error-header-only',
            b'{}',
            400,
            'client-error',
            (('x-amzn-ErrorType', 'HeaderOnly:http://x/'),),
        ),
        Doc('error-empty-400', b'', 400, 'client-error'),
        Doc('error-invalid-json-400', b'{"__type":', 400, 'client-error'),
        Doc(
            'error-invalid-utf8-400',
            b'{"__type":"Boom","message":"\xff"}',
            400,
            'client-error',
        ),
        Doc(
            'error-query-compat-one-part',
            b'{"__type":"Boom"}',
            400,
            'client-error',
            (('x-amzn-query-error', 'Legacy'),),
        ),
        Doc(
            'error-query-compat-three-parts',
            b'{"__type":"Boom"}',
            400,
            'client-error',
            (('x-amzn-query-error', 'A;B;C'),),
        ),
    ]


_XXE_TARGET = '@@MARKER@@'


def _xml_docs(protocol: str, wrapper: str, root: str) -> list[Doc]:
    # Content-level mutations sit inside the result wrapper for query so
    # they exercise the payload, not the (separately tested) missing
    # wrapper.
    if protocol == 'query':
        opening, closing = f'<{root}><{wrapper}>', f'</{wrapper}></{root}>'
    else:
        opening, closing = f'<{root}>', f'</{root}>'
    docs = [
        Doc('unclosed-tag', f'<{root}><{wrapper}>'.encode(), 200, 'reject'),
        Doc('not-xml', b'{"json": "instead"}', 200, 'reject'),
        Doc(
            'invalid-utf8',
            f'<{root}>\xff</{root}>'.encode('latin-1'),
            200,
            'reject',
        ),
        Doc('empty-200', b'', 200, 'either'),
        Doc(
            'wrong-namespace',
            f'<{root} xmlns="urn:adversarial"><{wrapper}/></{root}>'.encode(),
            200,
            'either',
        ),
        Doc(
            'billion-laughs',
            b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa">'
            + b''.join(
                f'<!ENTITY {chr(98 + i)} "{("&" + chr(97 + i) + ";") * 10}">'.encode()
                for i in range(8)
            )
            + f']>{opening}<Extra>&i;</Extra>{closing}'.encode(),
            200,
            'either',
        ),
        Doc(
            'external-entity',
            f'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM '
            f'"file://{_XXE_TARGET}">]>{opening}<Extra>&x;</Extra>'
            f'{closing}'.encode(),
            200,
            'either',
            (),
            forbidden_stdout='file-content-marker',
        ),
        Doc(
            'deep-nesting',
            opening.encode()
            + b'<a>' * 20000
            + b'</a>' * 20000
            + closing.encode(),
            200,
            'either',
        ),
        Doc(
            'cdata-and-emoji',
            f'{opening}<Extra><![CDATA[\U0001f600 <x>]]></Extra>'
            f'{closing}'.encode(),
            200,
            'either',
        ),
        Doc('error-empty-400', b'', 400, 'client-error'),
        Doc(
            'error-html-403',
            b'<html><body>Forbidden</body></html>',
            403,
            'client-error',
        ),
        Doc(
            'error-text-only',
            b'<ErrorResponse><Error>text</Error></ErrorResponse>',
            400,
            'client-error',
        ),
        Doc(
            'error-empty-code',
            b'<ErrorResponse><Error><Code/><Message>m</Message></Error>'
            b'</ErrorResponse>',
            400,
            'client-error',
        ),
        Doc(
            'error-unclosed',
            b'<ErrorResponse><Error><Code>Boom',
            400,
            'client-error',
        ),
        Doc(
            'error-200-shaped',
            b'<Error><Code>Boom</Code></Error>',
            200,
            'either',
        ),
    ]
    if protocol == 'query':
        docs.append(
            Doc(
                'missing-result-wrapper',
                f'<{root}><Users/></{root}>'.encode(),
                200,
                'reject',
            )
        )
    if protocol == 'ec2':
        docs.append(
            Doc(
                'error-no-errors-element',
                b'<Response><RequestID>r</RequestID></Response>',
                400,
                'client-error',
            )
        )
        docs.append(
            Doc(
                'error-errors-empty',
                b'<Response><Errors/><RequestID>r</RequestID></Response>',
                400,
                'client-error',
            )
        )
    if protocol == 'rest-xml':
        docs.append(
            Doc('error-no-error-element', b'<Other/>', 404, 'client-error')
        )
    return docs


def _cbor_docs() -> list[Doc]:
    return [
        Doc('empty-200', b'', 200, 'either'),
        Doc('error-empty-400', b'', 400, 'client-error'),
        Doc('error-empty-403', b'', 403, 'client-error'),
        Doc('error-empty-404', b'', 404, 'client-error'),
        Doc('truncated-item', b'\xa1\x63ab', 200, 'reject'),
        Doc('top-level-array', b'\x80', 200, 'reject'),
        Doc('array-as-map-key', b'\xa1\x80\x01', 200, 'reject'),
        Doc('unsupported-tag', b'\xa1\x65Extra\xc2\x41\x01', 200, 'either'),
        Doc('tag1-wrapping-string', b'\xa1\x65Extra\xc1\x61x', 200, 'either'),
        Doc('indefinite-no-break', b'\xbf\x65Extra\x01', 200, 'reject'),
        Doc('half-float-nan', b'\xa1\x65Extra\xf9\x7e\x00', 200, 'either'),
        Doc('invalid-utf8-text', b'\xa1\x65Extra\x62\xff\xfe', 200, 'reject'),
        Doc('invalid-utf8-key', b'\xa1\x62\xff\xfe\x01', 200, 'reject'),
        Doc('reserved-additional-info', b'\xa1\x65Extra\x1c', 200, 'reject'),
        Doc('top-level-scalar', b'\x05', 200, 'reject'),
        Doc('error-body-array', b'\x80', 400, 'client-error'),
        Doc('error-body-text', b'\x64boom', 400, 'client-error'),
        Doc('error-type-int', b'\xa1\x66__type\x05', 400, 'client-error'),
        Doc(
            'deep-nesting',
            b'\xa1\x65Extra' + b'\x81' * DEEP + b'\x00',
            200,
            'either',
        ),
    ]


_XML_ROOTS = {
    'query': ('ListUsersResponse', 'ListUsersResult'),
    'ec2': ('DescribeRegionsResponse', 'regionInfo'),
    'rest-xml': ('ListHostedZonesResponse', 'HostedZones'),
}


def _cases() -> list[tuple[str, Doc]]:
    cases = []
    for protocol, case in sorted(PROTO_CASES.items()):
        if protocol in ('json', 'rest-json'):
            docs = _json_docs(case.list_member)
        elif protocol == 'smithy-rpc-v2-cbor':
            docs = _cbor_docs()
        else:
            root, wrapper = _XML_ROOTS[protocol]
            docs = _xml_docs(protocol, wrapper, root)
        cases.extend((protocol, doc) for doc in docs)
    return cases


CASES = _cases()


def pytest_generate_tests(metafunc):
    if 'doc_case' not in metafunc.fixturenames:
        return
    opts = adv_options(metafunc.config)
    cases = [
        c
        for c in CASES
        if opts.wants(PROTO_CASES[c[0]].service, PROTO_CASES[c[0]].argv[0])
    ]
    metafunc.parametrize(
        'doc_case',
        [
            pytest.param(
                c,
                id=f'{c[0]}-{c[1].id}',
                marks=pytest.mark.adv_signature(
                    f'response/document/{c[0]}/{c[1].id}'
                ),
            )
            for c in cases
        ],
    )


def _expect(doc: Doc) -> Expect:
    if doc.expect == 'reject':
        return Expect(rc=255, min_requests=1)
    if doc.expect == 'client-error':
        return Expect(rc={254, 255}, min_requests=1)
    return Expect(min_requests=1)


def test_document_mutation(doc_case, adv_run, adv_sandbox):
    protocol, doc = doc_case
    case = PROTO_CASES[protocol]
    marker = adv_sandbox.write('work/marker.txt', 'file-content-marker')
    body = doc.body.replace(b'@@MARKER@@', str(marker).encode())
    reply = raw_reply(case, body, doc.status, dict(doc.headers))
    kwargs = {'replies': reply, 'timeout': 60}
    result = adv_run([*case.argv, '--output', 'json'], **kwargs)
    extra = []
    if doc.forbidden_stdout:
        extra.append(
            finding(
                doc.forbidden_stdout in result.stdout,
                'R2',
                'an external XML entity was resolved into the output',
                kind='hard',
            )
        )
    if doc.expect == 'client-error' and result.rc == 255:
        # Undecodable error bodies may be a parse error, but never a
        # builtin crash; H2 covers the leak.  Record that the HTTP status
        # did not surface as a ClientError only when the message lacks it.
        extra.append(
            finding(
                str(doc.status) not in result.stderr
                and 'Unable to parse' not in result.stderr,
                'R3',
                f'error status {doc.status} reported neither as a '
                'ClientError nor as a parse error',
            )
        )
    verdict(
        adv_run,
        result,
        _expect(doc),
        extra=extra,
        strict_json_output=True,
        rerun=kwargs,
    )
