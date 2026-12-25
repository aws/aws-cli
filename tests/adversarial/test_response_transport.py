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
"""Transport framing of responses (research dimension 6).

Content-Length lies, chunked framing, Content-Encoding, garbage status
lines, early close and stalls.  The TLS intercept proxy buffers whole
responses, so these cases use a plain-HTTP raw-socket stub
(``RawServer``) with ``--endpoint-url http://127.0.0.1:PORT`` and no
proxy.  Byte-offset faults that the proxy *can* carry (drop, byte flip,
stall) run through it with ``faults``.

Oracle: a framing error is never a silent rc 0 on a truncated body
(rc 255 ConnectionClosedError / IncompleteReadError / ReadTimeout), it is
retried up to ``AWS_MAX_ATTEMPTS`` when the error is transient, no
builtin exception text leaks, and the run ends within its time bound.

Signatures: ``response/transport/<protocol>/<case>``.
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass

import pytest

from tests.adversarial.harness import faults, responsegen
from tests.adversarial.harness.oracles import Expect, Finding
from tests.adversarial.harness.runner import default_protocol
from tests.adversarial.response_support import (
    PROTO_CASES,
    RawReply,
    RawServer,
    base_headers,
    finding,
    gzip_bytes,
    http_bytes,
    raw_reply,
    raw_run,
    raw_server_findings,
    valid_body,
    verdict,
)

pytestmark = [pytest.mark.adv_network, pytest.mark.adv_output]

#: Protocols carried by the raw stub (framing is protocol independent;
#: json and query cover both body parsers).
RAW_PROTOCOLS = ('json', 'query')


def _parsed(protocol: str) -> dict:
    case = PROTO_CASES[protocol]
    if protocol == 'json':
        return {'TableNames': ['alpha', 'beta', 'gamma']}
    return {
        'Users': [dict(case.item)],
        'IsTruncated': False,
    }


def _headers(protocol: str) -> list[tuple[str, str]]:
    return list(base_headers(PROTO_CASES[protocol]).items())


def _chunked(body: bytes, *, size: int = 7, ext: bool = False) -> bytes:
    out = b''
    for i in range(0, len(body), size):
        chunk = body[i : i + size]
        out += f'{len(chunk):x}'.encode()
        out += b';adv=1' if ext else b''
        out += b'\r\n' + chunk + b'\r\n'
    return out


@dataclass(frozen=True)
class Framing:
    id: str
    #: 'ok' (rc 0 and the data printed), 'fail' (rc 255), 'either'.
    expect: str
    attempts: int = 1
    extra_args: tuple[str, ...] = ()
    max_seconds: float = 30.0

    def reply(self, protocol: str) -> RawReply:
        body = valid_body(PROTO_CASES[protocol], _parsed(protocol))
        headers = _headers(protocol)
        te = [('Transfer-Encoding', 'chunked')]
        name = self.id
        if name == 'baseline':
            return RawReply([http_bytes(200, headers, body)])
        if name == 'content-length-larger-then-close':
            return RawReply(
                [
                    http_bytes(
                        200,
                        headers + [('Content-Length', str(len(body) + 50))],
                        body,
                    )
                ]
            )
        if name == 'content-length-smaller':
            return RawReply(
                [
                    http_bytes(
                        200,
                        headers + [('Content-Length', str(len(body) - 5))],
                        body,
                    )
                ]
            )
        if name == 'content-length-alpha':
            return RawReply(
                [http_bytes(200, headers + [('Content-Length', 'abc')], body)]
            )
        if name == 'content-length-duplicate-conflict':
            return RawReply(
                [
                    http_bytes(
                        200,
                        headers
                        + [
                            ('Content-Length', str(len(body))),
                            ('Content-Length', str(len(body) + 3)),
                        ],
                        body,
                    )
                ]
            )
        if name == 'close-delimited':
            return RawReply(
                [http_bytes(200, headers, body, content_length=False)]
            )
        if name == 'chunked-valid':
            return RawReply(
                [
                    http_bytes(
                        200,
                        headers + te,
                        _chunked(body) + b'0\r\n\r\n',
                        content_length=False,
                    )
                ]
            )
        if name == 'chunked-extensions-trailers':
            return RawReply(
                [
                    http_bytes(
                        200,
                        headers + te,
                        _chunked(body, ext=True)
                        + b'0\r\nX-Trailer: t\r\n\r\n',
                        content_length=False,
                    )
                ]
            )
        if name == 'chunked-truncated':
            data = _chunked(body)
            return RawReply(
                [
                    http_bytes(
                        200,
                        headers + te,
                        data[: len(data) // 2],
                        content_length=False,
                    )
                ]
            )
        if name == 'chunked-bad-size':
            return RawReply(
                [
                    http_bytes(
                        200,
                        headers + te,
                        b'zz\r\n' + body + b'\r\n',
                        content_length=False,
                    )
                ]
            )
        if name == 'chunked-and-content-length':
            return RawReply(
                [
                    http_bytes(
                        200,
                        headers + te + [('Content-Length', str(len(body)))],
                        _chunked(body) + b'0\r\n\r\n',
                        content_length=False,
                    )
                ]
            )
        if name in ('gzip-unrequested', 'gzip-truncated'):
            data = gzip_bytes(body)
            if name == 'gzip-truncated':
                data = data[: len(data) // 2]
            return RawReply(
                [
                    http_bytes(
                        200, headers + [('Content-Encoding', 'gzip')], data
                    )
                ]
            )
        if name == 'deflate-unrequested':
            return RawReply(
                [
                    http_bytes(
                        200,
                        headers + [('Content-Encoding', 'deflate')],
                        zlib.compress(body),
                    )
                ]
            )
        if name == 'brotli-label-identity-body':
            return RawReply(
                [http_bytes(200, headers + [('Content-Encoding', 'br')], body)]
            )
        if name == 'garbage-status-line':
            return RawReply([b'HTTP/1.1 abc\r\n\r\n' + body])
        if name == 'not-http':
            return RawReply([b'SSH-2.0-OpenSSH_9.0\r\n'])
        if name == 'close-zero-bytes':
            return RawReply([b''])
        if name == 'close-mid-headers':
            return RawReply([b'HTTP/1.1 200 OK\r\nContent-Ty'])
        if name == 'http10':
            return RawReply(
                [http_bytes(200, headers, body, version='HTTP/1.0')]
            )
        if name == 'informational-102-first':
            return RawReply(
                [
                    b'HTTP/1.1 102 Processing\r\n\r\n',
                    http_bytes(200, headers, body),
                ]
            )
        if name == 'continue-100-first':
            return RawReply(
                [
                    b'HTTP/1.1 100 Continue\r\n\r\n',
                    http_bytes(200, headers, body),
                ]
            )
        if name == 'non-ascii-header-name':
            head = http_bytes(200, [('X-\xdcnicode', 'v')] + headers, body)
            return RawReply([head])
        if name == 'header-line-folding':
            return RawReply(
                [http_bytes(200, headers + [('X-Folded', 'a\r\n  b')], body)]
            )
        if name == 'huge-header':
            return RawReply(
                [http_bytes(200, headers + [('X-Big', 'h' * 70_000)], body)]
            )
        if name == 'stall-after-headers':
            data = http_bytes(200, headers, body)
            split = data.index(b'\r\n\r\n') + 4
            return RawReply([data[:split], 5.0, data[split:]])
        if name == 'stall-mid-body':
            data = http_bytes(200, headers, body)
            split = data.index(b'\r\n\r\n') + 4 + len(body) // 2
            return RawReply([data[:split], 5.0, data[split:]])
        raise AssertionError(name)


FRAMINGS = [
    Framing('baseline', 'ok'),
    Framing('content-length-larger-then-close', 'fail'),
    Framing('content-length-larger-then-close', 'fail', attempts=3),
    Framing('content-length-smaller', 'fail'),
    Framing('content-length-alpha', 'either'),
    Framing('content-length-duplicate-conflict', 'either'),
    Framing('close-delimited', 'ok'),
    Framing('chunked-valid', 'ok'),
    Framing('chunked-extensions-trailers', 'ok'),
    Framing('chunked-truncated', 'fail'),
    Framing('chunked-bad-size', 'fail'),
    Framing('chunked-and-content-length', 'either'),
    Framing('gzip-unrequested', 'either'),
    Framing('gzip-truncated', 'either'),
    Framing('deflate-unrequested', 'either'),
    Framing('brotli-label-identity-body', 'either'),
    Framing('garbage-status-line', 'fail'),
    Framing('not-http', 'fail'),
    Framing('close-zero-bytes', 'fail'),
    Framing('close-zero-bytes', 'fail', attempts=3),
    Framing('close-mid-headers', 'fail'),
    Framing('http10', 'ok'),
    Framing('informational-102-first', 'either'),
    Framing('continue-100-first', 'either'),
    Framing('non-ascii-header-name', 'either'),
    Framing('header-line-folding', 'either'),
    Framing('huge-header', 'either'),
    Framing(
        'stall-after-headers',
        'fail',
        extra_args=('--cli-read-timeout', '1'),
        max_seconds=20,
    ),
    Framing(
        'stall-mid-body',
        'fail',
        extra_args=('--cli-read-timeout', '1'),
        max_seconds=20,
    ),
]


def _framing_id(framing: Framing) -> str:
    suffix = f'-attempts{framing.attempts}' if framing.attempts > 1 else ''
    return framing.id + suffix


@pytest.mark.parametrize('protocol', RAW_PROTOCOLS)
@pytest.mark.parametrize('framing', FRAMINGS, ids=_framing_id)
def test_raw_framing(protocol, framing, adv_run, adv_signature):
    adv_signature(f'response/transport/{protocol}/{_framing_id(framing)}')
    case = PROTO_CASES[protocol]
    reply = framing.reply(protocol)
    env = {'AWS_MAX_ATTEMPTS': str(framing.attempts)}
    with RawServer(lambda request: reply) as server:
        result = raw_run(
            adv_run,
            server,
            [*case.argv, '--output', 'json', *framing.extra_args],
            env=env,
        )
    extra: list[Finding | None] = list(
        raw_server_findings(
            server,
            min_requests=1,
            max_requests=framing.attempts,
        )
    )
    if framing.expect == 'fail' and framing.attempts > 1:
        extra.append(
            finding(
                len(server.requests) != framing.attempts,
                'R6',
                f'transient framing error sent {len(server.requests)} '
                f'request(s), expected a retry up to {framing.attempts}',
            )
        )
    if framing.expect == 'ok':
        first = next(iter(_parsed(protocol).values()))[0]
        token = first if isinstance(first, str) else first['UserName']
        extra.append(
            finding(
                f'"{token}"' not in result.stdout,
                'R7',
                'a well-framed response was not rendered',
            )
        )
    extra.append(
        finding(
            result.elapsed > framing.max_seconds,
            'R8',
            f'took {result.elapsed:.1f}s (bound {framing.max_seconds}s)',
            kind='hard',
        )
    )
    expect = {
        'ok': Expect(rc=0),
        'fail': Expect(rc=255),
        'either': Expect(rc={0, 254, 255}),
    }[framing.expect]
    verdict(adv_run, result, expect, extra=extra, strict_json_output=True)


# -- byte-offset faults through the TLS intercept proxy ---------------------
PROXY_FAULTS = [
    ('drop-mid-body', lambda n: faults.drop(n // 2), 'fail'),
    ('drop-before-body', lambda n: faults.drop(0), 'fail'),
    ('byte-flip-1', lambda n: faults.byte_flip(1), 'either'),
    ('byte-flip-high-bit', lambda n: faults.byte_flip(3, 0x80), 'either'),
    ('stall-past-read-timeout', lambda n: faults.stall(n // 2, 6.0), 'fail'),
]


@pytest.mark.parametrize('protocol', sorted(PROTO_CASES))
@pytest.mark.parametrize(
    'name,make,expected', PROXY_FAULTS, ids=[f[0] for f in PROXY_FAULTS]
)
def test_proxy_body_fault(
    protocol, name, make, expected, adv_run, adv_signature
):
    adv_signature(f'response/fault/{protocol}/{name}')
    case = PROTO_CASES[protocol]
    parsed = responsegen.output_for(
        default_protocol(), case.service, case.operation, mode='maximal'
    )
    body = valid_body(case, parsed)
    reply = raw_reply(case, body)
    kwargs = {
        'replies': reply,
        'fault': make(len(body)),
        'timeout': 60,
    }
    result = adv_run(
        [*case.argv, '--output', 'json', '--cli-read-timeout', '2'],
        **kwargs,
    )
    expect = Expect(rc=255) if expected == 'fail' else Expect(rc={0, 254, 255})
    extra = [
        finding(
            result.elapsed > 30,
            'R8',
            f'took {result.elapsed:.1f}s for a 2s read timeout',
            kind='hard',
        )
    ]
    verdict(adv_run, result, expect, extra=extra, strict_json_output=True)
