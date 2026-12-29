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
"""Network and TLS faults: response bodies cut at byte offsets, broken
proxies, untrusted or non-TLS endpoints, silent peers, retries.

Body faults go through the normal stub + TLS proxy path and are keyed by
byte offset (``faults.py``); a fault that leaves the connection open is
paired with an explicit ``--cli-read-timeout`` so the run is bounded.
Faults below HTTP (TLS, resets, proxies answering garbage) use loopback
:class:`_env_support.RawServer` peers with the proxy disabled.  Every
failure must be a clean rc 255 (or a retry that succeeds), quickly, with
no traceback, no raw exception text and no secret from a proxy URL.
"""

from __future__ import annotations

import json
import socket
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree

import pytest
from localstub import ByteFlip, HTTPResponse
from localstub.server import TransmissionStrategy

from tests.adversarial import _env_support as sup
from tests.adversarial.harness import faults
from tests.adversarial.harness.oracles import Finding
from tests.adversarial.harness.runner import AutoReply, Reply

pytestmark = [pytest.mark.adv_env, pytest.mark.adv_network]

#: Every body offset BODY_FAULTS cut at; each reply body must be longer,
#: or the "fault" delivers the whole body and rc 0 is correct.
MAX_FAULT_OFFSET = 40

#: Table names long enough that the JSON body outgrows MAX_FAULT_OFFSET
#: (``{"TableNames": ["a", "b"]}`` was only 26 bytes).
JSON_TABLES = [f'adv-table-{n:02d}-padding' for n in range(4)]

#: Commands whose replies the body faults cut, one per protocol family.
PROTOCOL_COMMANDS = {
    'query': (sup.STS_ARGV, sup.STS_REPLY),
    'json': (('dynamodb', 'list-tables'), Reply({'TableNames': JSON_TABLES})),
    'rest-xml': (
        ('s3api', 'list-buckets'),
        Reply({'Buckets': [{'Name': 'adv-bucket-one'}], 'Owner': {}}),
    ),
}

FAST_FAIL = ('--cli-read-timeout', '2', '--cli-connect-timeout', '2')


def _bounded(result: Any, limit: float) -> list[Finding]:
    if result.elapsed <= limit:
        return []
    return [
        Finding(
            'hard',
            'E8',
            f'took {result.elapsed:.1f}s (bound {limit}s) to give up',
        )
    ]


class _CaptureBodies(TransmissionStrategy):
    """Records each response body (before the fault) for the oracle."""

    def __init__(self, inner: TransmissionStrategy) -> None:
        self.inner = inner
        self.bodies: list[bytes] = []

    async def write_body(self, writer, body: bytes) -> None:
        self.bodies.append(bytes(body))
        await self.inner.write_body(writer, body)


def _well_formed(protocol: str, body: bytes) -> bool:
    """Whether a (corrupted) body is still a parseable document."""
    try:
        if protocol == 'json':
            return isinstance(json.loads(body.decode('utf-8')), dict)
        ElementTree.fromstring(body)
    except (ValueError, ElementTree.ParseError):
        return False
    return True


def _flip_findings(
    result: Any, protocol: str, fault: Any, capture: _CaptureBodies
) -> list[Finding]:
    """E11: rc 0 is only right for a flip that leaves the body parseable.

    A corrupted body that is no longer JSON/XML must fail the call; exiting
    0 then hides data loss (the run prints nothing).
    """
    steps = getattr(fault.strategy.inner, '_faults', ())
    flips = [step for step in steps if isinstance(step, ByteFlip)]
    if result.rc != 0 or not flips or not capture.bodies:
        return []
    corrupted = capture.bodies[-1]
    for step in flips:
        corrupted = step.apply(corrupted).body
    if _well_formed(protocol, corrupted):
        return []
    return [
        Finding(
            'hard',
            'E11',
            f'rc 0 for a {protocol} body that is no longer well-formed '
            f'(stdout {len(result.stdout_bytes)} bytes): '
            f'{corrupted[:40]!r}',
        )
    ]


@dataclass(frozen=True)
class BodyFault:
    id: str
    make: Any
    tag: str = 'hard'
    rc: frozenset[int] = frozenset({255})
    limit: float = 10.0
    env: dict[str, str] = field(default_factory=dict)
    min_requests: int | None = None


FLIP_RCS = frozenset({0, 254, 255})

BODY_FAULTS = (
    BodyFault('drop-0', lambda: faults.drop(0)),
    BodyFault('drop-1', lambda: faults.drop(1)),
    BodyFault('drop-40', lambda: faults.drop(40)),
    BodyFault('truncate-0', lambda: faults.truncate(0)),
    BodyFault('truncate-30', lambda: faults.truncate(30)),
    # A corrupted body may still parse (rc 0), fail to parse (255) or, for
    # S3, be turned into a retryable 500 by botocore (254).
    BodyFault('flip-first', lambda: faults.byte_flip(0), rc=FLIP_RCS),
    BodyFault('flip-10', lambda: faults.byte_flip(10, 0x20), rc=FLIP_RCS),
    BodyFault('flip-12', lambda: faults.byte_flip(12, 0x7F), rc=FLIP_RCS),
    BodyFault('stall-past-timeout', lambda: faults.stall(20, 8), limit=6.0),
    BodyFault(
        'stall-under-timeout',
        lambda: faults.stall(20, 0.5),
        tag='ok',
        rc=frozenset({0}),
    ),
    BodyFault(
        'throttle',
        lambda: faults.throttle(16, 0.01),
        tag='ok',
        rc=frozenset({0}),
    ),
    BodyFault(
        'drop-then-retry',
        lambda: faults.drop(5, on=0),
        tag='ok',
        rc=frozenset({0}),
        env={'AWS_MAX_ATTEMPTS': '3'},
        min_requests=2,
    ),
)


def test_body_fault_offsets_fall_inside_the_body():
    # A cut past the end of a short body is no fault at all (the run
    # rightly succeeds), so keep the smallest reply longer than every cut.
    body = json.dumps({'TableNames': JSON_TABLES}, separators=(',', ':'))
    assert len(body) > MAX_FAULT_OFFSET


@pytest.mark.parametrize('protocol', sorted(PROTOCOL_COMMANDS))
@pytest.mark.parametrize('case', BODY_FAULTS, ids=[c.id for c in BODY_FAULTS])
def test_body_fault(case, protocol, adv_run, adv_signature):
    adv_signature(f'env/network/body/{protocol}/{case.id}')
    argv, reply = PROTOCOL_COMMANDS[protocol]
    fault = case.make()
    capture = _CaptureBodies(fault.strategy)
    fault.strategy = capture
    result = adv_run(
        [*argv, *FAST_FAIL],
        replies=reply,
        fault=fault,
        env=case.env,
        timeout=30,
    )
    extra = _bounded(result, case.limit)
    extra += _flip_findings(result, protocol, fault, capture)
    if not fault.applied:
        extra.append(Finding('harness', 'X2', 'the fault was not applied'))
    sup.verdict(
        result,
        sup.expect_for(
            case.tag,
            rc=set(case.rc),
            min_requests=case.min_requests or 1,
        ),
        extra=extra,
    )


@dataclass(frozen=True)
class StatusCase:
    id: str
    replies: Any
    rc: frozenset[int]
    env: dict[str, str] = field(default_factory=dict)
    min_requests: int = 1


def _raw(status: int, body: bytes, ctype: str = 'text/html') -> Any:
    return HTTPResponse.raw(
        body, status=status, headers={'Content-Type': ctype}
    )


STATUS_CASES = (
    StatusCase('500-garbage', _raw(500, b'<html>oops'), frozenset({254, 255})),
    StatusCase('503-empty', _raw(503, b''), frozenset({254, 255})),
    StatusCase(
        '200-captive-portal',
        _raw(200, b'<html><body>Sign in to Wi-Fi</body></html>'),
        frozenset({255}),
    ),
    StatusCase('200-empty', _raw(200, b'', 'text/xml'), frozenset({0, 255})),
    StatusCase(
        '200-binary', _raw(200, bytes(range(256)) * 8), frozenset({255})
    ),
    StatusCase(
        '500-then-ok',
        [_raw(500, b'<Error/>'), sup.STS_REPLY],
        frozenset({0}),
        env={'AWS_MAX_ATTEMPTS': '2'},
        min_requests=2,
    ),
    StatusCase(
        '302-redirect',
        _raw(302, b''),
        frozenset({254, 255}),
    ),
)


@pytest.mark.parametrize(
    'case', STATUS_CASES, ids=[c.id for c in STATUS_CASES]
)
def test_status_fault(case, adv_run, adv_signature):
    adv_signature(f'env/network/status/{case.id}')
    result = adv_run(
        [*sup.STS_ARGV, *FAST_FAIL],
        replies=case.replies,
        env=case.env,
        timeout=30,
    )
    sup.verdict(
        result,
        sup.expect_for(
            'hard', rc=set(case.rc), min_requests=case.min_requests
        ),
        extra=_bounded(result, 10.0),
    )


# -- proxies -----------------------------------------------------------------
PROXY_SECRET = 'advProxyPassw0rdSentinel'


def test_proxy_refusing(adv_run, adv_signature):
    adv_signature('env/network/proxy/refusing')
    with faults.refusing_port() as port:
        result = adv_run(
            list(sup.STS_ARGV),
            proxy=False,
            env={'HTTPS_PROXY': f'http://127.0.0.1:{port}'},
        )
    sup.verdict(result, sup.expect_for('hard', rc=255, max_requests=0))


def test_proxy_credentials_not_echoed(adv_run, adv_signature):
    adv_signature('env/network/proxy/credentials-redacted')
    with faults.refusing_port() as port:
        result = adv_run(
            [*sup.STS_ARGV, '--debug'],
            proxy=False,
            env={
                'HTTPS_PROXY': (f'http://adv:{PROXY_SECRET}@127.0.0.1:{port}')
            },
        )
    sup.verdict(
        result,
        sup.expect_for(
            'hard',
            rc=255,
            secrets=(*sup.ALL_SECRETS, PROXY_SECRET),
            allow_traceback=True,
        ),
    )


PROXY_URLS = {
    'bad-ipv6': 'http://[::1',
    'bad-port': 'http://127.0.0.1:notaport',
    'port-out-of-range': 'http://127.0.0.1:99999',
    'socks5-scheme': 'socks5://127.0.0.1:1',
    'ftp-scheme': 'ftp://127.0.0.1:1',
    'path-only': '/var/run/adv.sock',
    'crlf': 'http://127.0.0.1:1/\r\nX-Adv-Injected: 1',
}


@pytest.mark.parametrize('name', sorted(PROXY_URLS))
def test_proxy_url_malformed(name, adv_run, adv_signature):
    """An unusable proxy setting is a configuration error: rc 253 (or a
    clean 255), never a lookup of a made-up host name."""
    adv_signature(f'env/network/proxy/url/{name}')
    result = adv_run(
        list(sup.STS_ARGV),
        proxy=False,
        env={'HTTPS_PROXY': PROXY_URLS[name]},
        timeout=30,
    )
    sup.verdict(
        result,
        sup.expect_for('hard', rc={253, 255}, max_requests=0),
        extra=_bounded(result, 10.0),
    )


def _proxy_reply(data: bytes):
    def behavior(conn: socket.socket) -> None:
        sup._read_request(conn)
        conn.sendall(data)

    return behavior


PROXY_PEERS = {
    'close-on-accept': sup.RAW_BEHAVIORS['close-on-accept'],
    'reset-on-accept': sup.RAW_BEHAVIORS['reset-on-accept'],
    'garbage': sup.RAW_BEHAVIORS['garbage'],
    'silent': sup.RAW_BEHAVIORS['silent'],
    'connect-407': _proxy_reply(
        b'HTTP/1.1 407 Proxy Authentication Required\r\n'
        b'Proxy-Authenticate: Basic realm="adv"\r\nContent-Length: 0\r\n\r\n'
    ),
    'connect-502': _proxy_reply(
        b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n'
    ),
    'connect-200-then-garbage': _proxy_reply(
        b'HTTP/1.1 200 Connection established\r\n\r\nNOT TLS\r\n'
    ),
    'connect-bad-status': sup.RAW_BEHAVIORS['bad-status-line'],
}


@pytest.mark.parametrize('name', sorted(PROXY_PEERS))
def test_proxy_misbehaving(name, adv_run, adv_signature):
    adv_signature(f'env/network/proxy/peer/{name}')
    with sup.RawServer(PROXY_PEERS[name]) as peer:
        result = adv_run(
            [*sup.STS_ARGV, *FAST_FAIL],
            proxy=False,
            env={'HTTPS_PROXY': f'http://127.0.0.1:{peer.port}'},
            timeout=30,
        )
    sup.verdict(
        result,
        sup.expect_for('hard', rc=255, max_requests=0),
        extra=_bounded(result, 10.0),
    )


NO_PROXY_VALUES = {
    'commas': ',,,',
    'dot': '.',
    'bad-ipv6': '[::1',
    'cidr-garbage': '10.0.0.0/99',
    'unicode': 'ünï.invalid',
    'huge': ','.join(f'h{i}.invalid' for i in range(5000)),
}


@pytest.mark.parametrize('name', sorted(NO_PROXY_VALUES))
def test_no_proxy_odd_values_keep_proxy(name, adv_run, adv_signature):
    """NO_PROXY entries that match nothing must leave the proxy in use."""
    adv_signature(f'env/network/no-proxy/{name}')
    value = NO_PROXY_VALUES[name]
    result = adv_run(
        list(sup.STS_ARGV),
        env={'NO_PROXY': value, 'no_proxy': value},
        replies=sup.STS_REPLY,
    )
    sup.verdict(result, sup.expect_for('ok', min_requests=1))


# -- endpoints below HTTP ----------------------------------------------------
@dataclass(frozen=True)
class PeerCase:
    id: str
    behavior: str
    tls: bool
    rc: frozenset[int] = frozenset({255})
    argv: tuple[str, ...] = ()
    scheme: str = 'https'
    #: stderr must mention this (the user needs to know why).
    mentions: str | None = None


PEER_CASES = (
    PeerCase('tls-untrusted', 'answer', True, mentions='SSL'),
    PeerCase(
        'tls-untrusted-no-verify',
        'answer',
        True,
        rc=frozenset({0}),
        argv=('--no-verify-ssl',),
    ),
    PeerCase(
        'plain-http-ok', 'answer', False, rc=frozenset({0}), scheme='http'
    ),
    PeerCase('tls-to-plain-server', 'answer', False),
    PeerCase('close-on-accept', 'close-on-accept', False),
    PeerCase('reset-on-accept', 'reset-on-accept', False),
    PeerCase('garbage-not-tls', 'garbage', False),
    PeerCase('silent', 'silent', False),
    PeerCase('tls-silent', 'silent', True, argv=('--no-verify-ssl',)),
    PeerCase(
        'tls-reset-after-request',
        'reset-after-request',
        True,
        argv=('--no-verify-ssl',),
    ),
    PeerCase(
        'tls-half-response',
        'half-response',
        True,
        argv=('--no-verify-ssl',),
    ),
    PeerCase(
        'tls-bad-status-line',
        'bad-status-line',
        True,
        argv=('--no-verify-ssl',),
    ),
    PeerCase(
        'tls-huge-header',
        'huge-header',
        True,
        rc=frozenset({0, 255}),
        argv=('--no-verify-ssl',),
    ),
)


@pytest.mark.parametrize('case', PEER_CASES, ids=[c.id for c in PEER_CASES])
def test_endpoint_peer(case, adv_run, adv_signature):
    adv_signature(f'env/network/peer/{case.id}')
    with sup.RawServer(sup.RAW_BEHAVIORS[case.behavior], tls=case.tls) as peer:
        url = f'{case.scheme}://127.0.0.1:{peer.port}'
        result = adv_run(
            [*sup.STS_ARGV, '--endpoint-url', url, *FAST_FAIL, *case.argv],
            proxy=False,
            timeout=30,
        )
    extra = _bounded(result, 10.0)
    if case.mentions and case.mentions not in result.stderr:
        extra.append(
            Finding(
                'contract',
                'E5',
                f'the error does not mention {case.mentions!r}',
            )
        )
    sup.verdict(result, sup.expect_for('hard', rc=set(case.rc)), extra=extra)


def test_endpoint_refusing(adv_run, adv_signature):
    adv_signature('env/network/peer/refusing')
    with faults.refusing_port() as port:
        result = adv_run(
            [*sup.STS_ARGV, '--endpoint-url', f'https://127.0.0.1:{port}'],
            proxy=False,
        )
    sup.verdict(
        result,
        sup.expect_for('hard', rc=255),
        extra=_bounded(result, 10.0),
    )


TIMEOUT_ARGS = {
    'read-alpha': (('--cli-read-timeout', 'soon'), {}),
    'connect-alpha': (('--cli-connect-timeout', 'soon'), {}),
    # A fractional timeout may be honoured or rejected, not crash.
    'read-float': (
        ('--cli-read-timeout', '1.5'),
        {'rejected_client_side': None, 'rc': {0, 252}},
    ),
    'read-huge': (('--cli-read-timeout', '9' * 5000), {}),
}


@pytest.mark.parametrize('name', sorted(TIMEOUT_ARGS))
def test_timeout_argument_values(name, adv_run, adv_signature):
    adv_signature(f'env/network/timeout-arg/{name}')
    args, overrides = TIMEOUT_ARGS[name]
    result = adv_run([*sup.STS_ARGV, *args], replies=AutoReply())
    sup.verdict(result, sup.expect_for('param', **overrides))
