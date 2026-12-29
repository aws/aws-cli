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
"""Shared helpers of the adversarial *response* suites (test_response_*).

Everything here sits on top of the core harness (runner / wire /
responsegen / faults / oracles):

* :data:`PROTO_CASES`: one pinned representative operation per protocol
  (explicit, so a model update cannot silently change what is covered).
* :func:`raw_reply`: a hand-made body with the protocol's real response
  headers, sent through the TLS intercept proxy.
* :class:`RawServer`: a plain-HTTP raw-socket stub on 127.0.0.1 for the
  cases the proxy cannot carry (it buffers whole responses): framing,
  Content-Length lies, chunked, gzip, garbage status lines, IMDS and
  container credential endpoints, and every s3 transfer (the CRT client
  ignores HTTPS_PROXY, so it may only ever talk to a loopback endpoint).
* :func:`verdict`: the one assertion per case.  It runs the core
  invariants plus response-specific findings (``R*`` codes) and, on
  failure, re-runs the case with ``--debug`` to name the final exception.
* :func:`event_stream_message`: a vnd.amazon.eventstream encoder (the
  core wire layer has none: harness gap closed here for s3 select).
"""

from __future__ import annotations

import base64
import contextlib
import gzip
import json
import re
import socket
import threading
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from localstub import HTTPResponse

from tests.adversarial.harness import oracles
from tests.adversarial.harness.oracles import Expect, Finding
from tests.adversarial.harness.runner import default_protocol


# -- representative operations --------------------------------------------
@dataclass(frozen=True)
class OpCase:
    """A pinned operation used for protocol-generic response paths."""

    protocol: str
    service: str  # botocore service name
    operation: str
    argv: tuple[str, ...]
    #: A list-typed top-level output member (type-confusion target).
    list_member: str
    #: A scalar string member inside a list element, for value cases.
    item: Mapping[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return self.protocol


PROTO_CASES: dict[str, OpCase] = {
    'json': OpCase(
        'json',
        'dynamodb',
        'ListTables',
        ('dynamodb', 'list-tables'),
        'TableNames',
    ),
    'rest-json': OpCase(
        'rest-json',
        'lambda',
        'ListFunctions',
        ('lambda', 'list-functions'),
        'Functions',
        {'FunctionName': 'fn'},
    ),
    'query': OpCase(
        'query',
        'iam',
        'ListUsers',
        ('iam', 'list-users'),
        'Users',
        {
            'Path': '/',
            'UserName': 'u',
            'UserId': 'AIDAADVERSARIAL0000001',
            'Arn': 'arn:aws:iam::123456789012:user/u',
            'CreateDate': '2020-01-01T00:00:00Z',
        },
    ),
    'ec2': OpCase(
        'ec2',
        'ec2',
        'DescribeRegions',
        ('ec2', 'describe-regions'),
        'Regions',
        {'RegionName': 'us-east-1', 'Endpoint': 'ec2.us-east-1.x'},
    ),
    'rest-xml': OpCase(
        'rest-xml',
        'route53',
        'ListHostedZones',
        ('route53', 'list-hosted-zones'),
        'HostedZones',
        {'Id': '/hostedzone/Z1', 'Name': 'a.example.', 'CallerReference': 'c'},
    ),
    'smithy-rpc-v2-cbor': OpCase(
        'smithy-rpc-v2-cbor',
        'cloudwatchomni',
        'ListDomains',
        ('cloudwatchomni', 'list-domains'),
        'items',
    ),
}

PROTOCOLS = tuple(sorted(PROTO_CASES))


def operation_model(service: str, operation: str):
    return default_protocol().operation_model(service, operation)


def serialized(
    service: str,
    operation: str,
    parsed: Mapping[str, Any],
    status: int | None = None,
) -> HTTPResponse:
    """The wire response for a parsed success or error dict."""
    return default_protocol().serialize_parsed_response(
        operation_model(service, operation), parsed, status_code=status
    )


def base_headers(case: OpCase) -> dict[str, str]:
    """The protocol's real success-response headers (minus length)."""
    response = serialized(case.service, case.operation, {})
    headers = {
        k: v
        for k, v in response.headers.items()
        if k.lower() != 'content-length'
    }
    headers.setdefault('x-amzn-RequestId', 'adversarial-request-id')
    if case.protocol == 'json':
        headers['Content-Type'] = 'application/x-amz-json-1.0'
    elif case.protocol == 'rest-json':
        headers.setdefault('Content-Type', 'application/json')
    elif case.protocol in ('query', 'ec2', 'rest-xml'):
        headers['Content-Type'] = 'text/xml'
    elif case.protocol == 'smithy-rpc-v2-cbor':
        headers['Content-Type'] = 'application/cbor'
        headers['smithy-protocol'] = 'rpc-v2-cbor'
    return headers


def raw_reply(
    case: OpCase,
    body: bytes | str,
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> HTTPResponse:
    """``body`` verbatim with the protocol's headers (sent via the proxy)."""
    data = body.encode('utf-8') if isinstance(body, str) else body
    merged = base_headers(case)
    merged.update(headers or {})
    return HTTPResponse.raw(data, status=status, headers=merged)


def valid_body(case: OpCase, parsed: Mapping[str, Any]) -> bytes:
    body = serialized(case.service, case.operation, parsed).body
    return body.encode('utf-8') if isinstance(body, str) else body


# -- strict output checks ---------------------------------------------------
def _reject_constant(name: str) -> Any:
    raise ValueError(f'non-standard JSON constant {name}')


def strict_json(text: str) -> Any:
    """``json.loads`` that refuses NaN / Infinity (RFC 8259 JSON)."""
    return json.loads(text, parse_constant=_reject_constant)


def strict_json_finding(result: Any) -> Finding | None:
    """R1: rc 0 with ``--output json`` must print RFC 8259 JSON."""
    if result.rc != 0 or not result.stdout.strip():
        return None
    try:
        strict_json(result.stdout)
    except ValueError as error:
        return Finding(
            'hard', 'R1', f'--output json printed non-RFC-8259 JSON: {error}'
        )
    return None


# -- verdict ----------------------------------------------------------------
_EXC_LINE = re.compile(
    r'^([A-Za-z_][\w.]*(?:Error|Exception|Interrupt|Exit|Iteration)'
    r'[\w.]*)(?::.*)?$'
)


def final_exception(debug_stderr: str) -> str | None:
    """The last exception line of the last traceback in --debug stderr."""
    marker = debug_stderr.rfind('Traceback (most recent call last)')
    if marker < 0:
        return None
    tail = debug_stderr[marker:].splitlines()
    for line in tail[1:]:
        if line.startswith((' ', '\t')):
            continue
        match = _EXC_LINE.match(line.strip())
        if match:
            return line.strip()[:300]
    return None


def verdict(
    adv_run: Any,
    result: Any,
    expect: Expect | None = None,
    *,
    extra: Iterable[Finding | None] = (),
    strict_json_output: bool = False,
    rerun: Mapping[str, Any] | None = None,
) -> None:
    """One assertion per case: core invariants + response findings.

    ``rerun`` holds the run kwargs; on failure the case runs once more
    with ``--debug`` so the message names the final exception (the
    verdict itself is always the non-debug run, critique #26).
    """
    findings = list(oracles.check_invariants(result, expect))
    leak = extra_leak_finding(result)
    if leak is not None:
        findings.append(leak)
    findings.extend(f for f in extra if f is not None)
    if strict_json_output:
        finding = strict_json_finding(result)
        if finding is not None:
            findings.append(finding)
    if not findings:
        return
    message = oracles.format_findings(result, findings)
    if rerun is not None and '--debug' not in result.argv:
        try:
            debug = adv_run([*result.argv, '--debug'], **dict(rerun))
            exc = final_exception(debug.stderr)
        except Exception as error:  # noqa: BLE001 - diagnostics only
            exc = f'(debug re-run failed: {error!r})'
        message += f'\n--- --debug final exception ---\n{exc}'
    raise oracles.InvariantViolation(message, findings)


#: Raw exception text that BUILTIN_LEAK_PATTERNS (core oracles.py) does
#: not cover yet.  Expat / ElementTree messages are only a leak without
#: botocore's own "Unable to parse response" wrapper.
EXTRA_LEAK_PATTERNS = (
    'is not a container or iterable',
    'cannot use a string pattern',
    'Invalid isoformat string',
    'must be real number, not',
    "Expecting ',' delimiter",
)
#: datetime errors are a leak unless botocore wrapped them.
DATE_LEAK_PATTERNS = (
    'year must be in 1..9999',
    'year 0 is out of range',
    'day is out of range for month',
    'month must be in 1..12',
)
XML_LEAK_PATTERNS = (
    'no element found:',
    'not well-formed (invalid token)',
    'mismatched tag:',
    'junk after document element',
    'unbound prefix:',
    'syntax error: line',
)


def extra_leak_finding(result: Any) -> Finding | None:
    """R4: raw Python / expat exception text in stderr (no --debug)."""
    if '--debug' in result.argv:
        return None
    stderr = result.stderr
    leaked = [p for p in EXTRA_LEAK_PATTERNS if p in stderr]
    if 'Unable to parse' not in stderr:
        leaked += [p for p in XML_LEAK_PATTERNS if p in stderr]
    if 'Invalid timestamp' not in stderr:
        leaked += [p for p in DATE_LEAK_PATTERNS if p in stderr]
    # str(KeyError('X')) is just "'X'": GeneralExceptionHandler then
    # prints a bare quoted key, which no fixed pattern can match.
    leaked += [
        f'bare KeyError {m.group(1)}' for m in _BARE_KEY_ERROR.finditer(stderr)
    ]
    if not leaked:
        return None
    return Finding('hard', 'R4', f'raw exception text in stderr: {leaked}')


_BARE_KEY_ERROR = re.compile(r"^aws: \[ERROR\]: ('[^'\n]{1,80}')\s*$", re.M)


def finding(
    condition: bool, code: str, message: str, kind: str = 'contract'
) -> Finding | None:
    """A Finding when ``condition`` holds (helper for ``extra=``)."""
    return Finding(kind, code, message) if condition else None


# -- raw-socket HTTP stub ---------------------------------------------------
@dataclass
class RawRequest:
    index: int
    method: str
    target: str
    headers: dict[str, str]
    body: bytes

    @property
    def path(self) -> str:
        return unquote(urlsplit(self.target).path)

    @property
    def raw_path(self) -> str:
        return urlsplit(self.target).path

    @property
    def query(self) -> dict[str, list[str]]:
        return parse_qs(urlsplit(self.target).query, keep_blank_values=True)

    def header(self, name: str, default: str | None = None) -> str | None:
        return self.headers.get(name.lower(), default)


@dataclass
class RawReply:
    """Bytes to write verbatim, then optionally pause and/or close.

    ``parts`` is a sequence of ``bytes`` or float pauses (seconds).
    """

    parts: Sequence[bytes | float]
    close: bool = True


RawHandler = Callable[[RawRequest], 'RawReply | bytes | HTTPResponse']


def http_bytes(
    status: int,
    headers: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
    body: bytes = b'',
    *,
    reason: str = 'OK',
    content_length: bool = True,
    version: str = 'HTTP/1.1',
) -> bytes:
    """A complete HTTP/1.x response as bytes (``Connection: close``)."""
    items = list(
        headers.items() if isinstance(headers, Mapping) else headers or ()
    )
    names = {k.lower() for k, _ in items}
    if content_length and 'content-length' not in names:
        items.append(('Content-Length', str(len(body))))
    if 'connection' not in names:
        items.append(('Connection', 'close'))
    head = f'{version} {status} {reason}\r\n'.encode('latin-1')
    for name, value in items:
        head += f'{name}: {value}\r\n'.encode('latin-1')
    return head + b'\r\n' + body


def response_bytes(response: HTTPResponse) -> bytes:
    body = response.body
    if isinstance(body, str):
        body = body.encode('utf-8')
    items = [
        (k, v)
        for k, v in response.headers.items()
        if k.lower() != 'content-length'
    ]
    return http_bytes(response.status, items, body)


class RawServer:
    """Threaded raw-socket HTTP/1.1 stub on 127.0.0.1 (plain HTTP).

    ``handler(RawRequest)`` returns raw bytes, a :class:`RawReply` or a
    localstub ``HTTPResponse``.  Every request is recorded; after
    ``request_cap`` requests the stub answers 599 so a looping CLI stops.
    """

    def __init__(
        self,
        handler: RawHandler,
        *,
        request_cap: int = 50,
        on_expect: Callable[[RawRequest], bytes | None] | None = None,
    ) -> None:
        self.handler = handler
        #: Called for ``Expect: 100-continue`` before the body is read;
        #: bytes returned are sent instead of ``100 Continue`` and the
        #: connection closes (an early final response).
        self.on_expect = on_expect
        self.request_cap = request_cap
        self.requests: list[RawRequest] = []
        self.errors: list[str] = []
        self.cap_hit = False
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []

    # -- lifecycle --
    def __enter__(self) -> RawServer:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('127.0.0.1', 0))
        sock.listen(64)
        sock.settimeout(0.2)
        self._sock = sock
        thread = threading.Thread(target=self._accept_loop, daemon=True)
        thread.start()
        self._threads.append(thread)
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stop.set()
        if self._sock is not None:
            self._sock.close()
        for conn in list(self._conns):
            with contextlib.suppress(OSError):
                conn.close()
        for thread in self._threads:
            thread.join(timeout=5)

    @property
    def port(self) -> int:
        assert self._sock is not None
        return self._sock.getsockname()[1]

    @property
    def url(self) -> str:
        return f'http://127.0.0.1:{self.port}'

    # -- internals --
    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.settimeout(30)
            self._conns.append(conn)
            thread = threading.Thread(
                target=self._serve, args=(conn,), daemon=True
            )
            thread.start()
            self._threads.append(thread)

    def _serve(self, conn: socket.socket) -> None:
        buffer = b''
        try:
            while not self._stop.is_set():
                request, buffer = self._read_request(conn, buffer)
                if request is None:
                    return
                close = self._answer(conn, request)
                if close:
                    return
        except (OSError, ValueError) as error:
            if not self._stop.is_set() and not isinstance(
                error, ConnectionError | TimeoutError
            ):
                self.errors.append(repr(error))
        finally:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                conn.close()

    def _read_request(self, conn, buffer):
        while b'\r\n\r\n' not in buffer:
            chunk = conn.recv(65536)
            if not chunk:
                return None, b''
            buffer += chunk
        head, _, rest = buffer.partition(b'\r\n\r\n')
        lines = head.decode('latin-1').split('\r\n')
        method, target, _ = (lines[0].split(' ', 2) + ['', ''])[:3]
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, _, value = line.partition(':')
            headers[name.strip().lower()] = value.strip()
        if headers.get('expect', '').lower() == '100-continue':
            early = None
            if self.on_expect is not None:
                with self._lock:
                    index = len(self.requests)
                    probe = RawRequest(index, method, target, headers, b'')
                    early = self.on_expect(probe)
                    if early is not None:
                        self.requests.append(probe)
            if early is not None:
                conn.sendall(early)
                return None, b''
            conn.sendall(b'HTTP/1.1 100 Continue\r\n\r\n')
        if 'chunked' in headers.get('transfer-encoding', '').lower():
            body, rest = self._read_chunked(conn, rest)
        else:
            length = int(headers.get('content-length', '0') or 0)
            while len(rest) < length:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                rest += chunk
            body, rest = rest[:length], rest[length:]
        with self._lock:
            index = len(self.requests)
            request = RawRequest(index, method, target, headers, body)
            self.requests.append(request)
        return request, rest

    @staticmethod
    def _read_chunked(conn, data):
        body = b''
        while True:
            while b'\r\n' not in data:
                data += conn.recv(65536)
            size_line, _, data = data.partition(b'\r\n')
            size = int(size_line.split(b';')[0].strip() or b'0', 16)
            if size == 0:
                while b'\r\n' not in data:
                    data += conn.recv(65536)
                # Skip trailers up to the blank line.
                while not data.startswith(b'\r\n'):
                    _, _, data = data.partition(b'\r\n')
                    while b'\r\n' not in data:
                        data += conn.recv(65536)
                return body, data[2:]
            while len(data) < size + 2:
                data += conn.recv(65536)
            body += data[:size]
            data = data[size + 2 :]

    def _answer(self, conn, request: RawRequest) -> bool:
        if request.index >= self.request_cap:
            self.cap_hit = True
            conn.sendall(
                http_bytes(599, {'Content-Type': 'text/plain'}, b'cap')
            )
            return True
        try:
            reply = self.handler(request)
        except Exception as error:  # noqa: BLE001 - reported as harness gap
            self.errors.append(f'handler failed: {error!r}')
            reply = http_bytes(500, {'Content-Type': 'text/plain'}, b'')
        if isinstance(reply, HTTPResponse):
            reply = response_bytes(reply)
        if isinstance(reply, bytes):
            reply = RawReply([reply])
        for part in reply.parts:
            if isinstance(part, int | float):
                if self._stop.wait(part):
                    return True
            else:
                conn.sendall(part)
        return reply.close


def raw_run(
    adv_run: Any,
    server: RawServer,
    argv: Sequence[str],
    *,
    endpoint: bool = True,
    **kwargs: Any,
):
    """Run against ``server`` directly (no proxy, ``--endpoint-url``)."""
    full = list(argv)
    if endpoint:
        full += ['--endpoint-url', server.url]
    kwargs.setdefault('timeout', 60)
    return adv_run(full, proxy=False, **kwargs)


def raw_server_findings(
    server: RawServer,
    *,
    min_requests: int | None = None,
    max_requests: int | None = None,
) -> list[Finding]:
    """C4 / H4 / X1 equivalents for requests the raw stub answered."""
    found = []
    count = len(server.requests)
    if server.cap_hit:
        found.append(
            Finding('hard', 'H4', f'raw stub request cap hit ({count})')
        )
    if max_requests is not None and count > max_requests:
        found.append(
            Finding(
                'contract',
                'C4',
                f'{count} requests reached the raw stub, at most '
                f'{max_requests} expected',
            )
        )
    if min_requests is not None and count < min_requests:
        found.append(
            Finding(
                'contract',
                'C4',
                f'{count} requests reached the raw stub, at least '
                f'{min_requests} expected',
            )
        )
    if server.errors:
        found.append(
            Finding('harness', 'X1', f'raw stub: {server.errors[0][:300]}')
        )
    return found


def gzip_bytes(data: bytes) -> bytes:
    return gzip.compress(data, mtime=0)


# -- event streams ----------------------------------------------------------
def _es_headers(headers: Mapping[str, str | bytes]) -> bytes:
    out = b''
    for name, value in headers.items():
        encoded = name.encode('utf-8')
        if isinstance(value, bytes):
            out += bytes([len(encoded)]) + encoded + b'\x06'
            out += len(value).to_bytes(2, 'big') + value
        else:
            data = value.encode('utf-8')
            out += bytes([len(encoded)]) + encoded + b'\x07'
            out += len(data).to_bytes(2, 'big') + data
    return out


def event_stream_message(
    headers: Mapping[str, str | bytes],
    payload: bytes = b'',
    *,
    corrupt_prelude_crc: bool = False,
    corrupt_message_crc: bool = False,
) -> bytes:
    """One application/vnd.amazon.eventstream message."""
    header_bytes = _es_headers(headers)
    total = 12 + len(header_bytes) + len(payload) + 4
    prelude = total.to_bytes(4, 'big') + len(header_bytes).to_bytes(4, 'big')
    prelude_crc = zlib.crc32(prelude) ^ (1 if corrupt_prelude_crc else 0)
    message = prelude + prelude_crc.to_bytes(4, 'big') + header_bytes
    message += payload
    message_crc = zlib.crc32(message) ^ (1 if corrupt_message_crc else 0)
    return message + message_crc.to_bytes(4, 'big')


def s3_event(event_type: str, payload: bytes = b'', **extra: str) -> bytes:
    headers: dict[str, str] = {
        ':message-type': 'event',
        ':event-type': event_type,
    }
    if event_type == 'Records':
        headers[':content-type'] = 'application/octet-stream'
    elif payload:
        headers[':content-type'] = 'text/xml'
    headers.update(extra)
    return event_stream_message(headers, payload)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


# -- a small path-style S3 for transfer tests -------------------------------
S3_XMLNS = 'http://s3.amazonaws.com/doc/2006-03-01/'
FIXED_LAST_MODIFIED = 'Sat, 03 Feb 2001 04:05:06 GMT'


@dataclass
class S3Object:
    data: bytes
    etag: str = '"adversarial-etag"'
    #: Extra or overriding headers for GET/HEAD of this object.
    headers: dict[str, str] = field(default_factory=dict)


def _xml_escape(text: str) -> str:
    return text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


class FakeS3:
    """Answers path-style ListObjectsV2 / HeadObject / GetObject.

    ``listing`` overrides the listed keys (they may differ from the
    stored objects, e.g. traversal keys); ``get_hook(request, obj,
    default_bytes) -> bytes | RawReply | None`` can replace any GetObject
    reply (None keeps the default).
    """

    def __init__(
        self,
        bucket: str,
        objects: Mapping[str, S3Object],
        *,
        listing: Sequence[str] | None = None,
        url_encode_keys: bool = False,
        get_hook: Callable[..., Any] | None = None,
        head_hook: Callable[..., Any] | None = None,
    ) -> None:
        self.bucket = bucket
        self.objects = dict(objects)
        self.listing = list(listing) if listing is not None else None
        self.url_encode_keys = url_encode_keys
        self.get_hook = get_hook
        self.head_hook = head_hook

    def _split(self, request: RawRequest) -> tuple[str, str | None]:
        path = request.raw_path.lstrip('/')
        bucket, sep, key = path.partition('/')
        return unquote(bucket), (unquote(key) if sep else None)

    def __call__(self, request: RawRequest):
        bucket, key = self._split(request)
        if bucket != self.bucket:
            return http_bytes(
                404,
                {'Content-Type': 'application/xml'},
                _s3_error('NoSuchBucket', 'no bucket'),
                reason='Not Found',
            )
        if key in (None, '') and request.method == 'GET':
            return self._list(request)
        obj = self.objects.get(key or '')
        if obj is None:
            if request.method == 'HEAD':
                return http_bytes(404, {}, b'', reason='Not Found')
            return http_bytes(
                404,
                {'Content-Type': 'application/xml'},
                _s3_error('NoSuchKey', 'no key'),
                reason='Not Found',
            )
        if request.method == 'HEAD':
            default = self._object_head(obj)
            if self.head_hook is not None:
                replaced = self.head_hook(request, obj, default)
                if replaced is not None:
                    return replaced
            return default
        if request.method == 'GET':
            default = self._get(request, obj)
            if self.get_hook is not None:
                replaced = self.get_hook(request, obj, default)
                if replaced is not None:
                    return replaced
            return default
        return http_bytes(405, {}, b'', reason='Method Not Allowed')

    def _list(self, request: RawRequest) -> bytes:
        keys = (
            self.listing if self.listing is not None else sorted(self.objects)
        )
        prefix = (request.query.get('prefix') or [''])[0]
        entries = []
        for key in keys:
            if not key.startswith(prefix):
                continue
            obj = self.objects.get(key)
            size = len(obj.data) if obj else 3
            name = quote_key(key) if self.url_encode_keys else key
            entries.append(
                f'<Contents><Key>{_xml_escape(name)}</Key>'
                f'<LastModified>2001-02-03T04:05:06.000Z</LastModified>'
                f'<ETag>&quot;adversarial-etag&quot;</ETag>'
                f'<Size>{size}</Size><StorageClass>STANDARD</StorageClass>'
                f'</Contents>'
            )
        encoding = (
            '<EncodingType>url</EncodingType>' if self.url_encode_keys else ''
        )
        body = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<ListBucketResult xmlns="{S3_XMLNS}">'
            f'<Name>{self.bucket}</Name><Prefix>{_xml_escape(prefix)}'
            f'</Prefix><KeyCount>{len(entries)}</KeyCount>'
            f'<MaxKeys>1000</MaxKeys>{encoding}'
            f'<IsTruncated>false</IsTruncated>{"".join(entries)}'
            f'</ListBucketResult>'
        ).encode()
        return http_bytes(200, {'Content-Type': 'application/xml'}, body)

    @staticmethod
    def _base_headers(obj: S3Object) -> dict[str, str]:
        headers = {
            'ETag': obj.etag,
            'Last-Modified': FIXED_LAST_MODIFIED,
            'Content-Type': 'application/octet-stream',
            'Accept-Ranges': 'bytes',
            'x-amz-request-id': 'adversarial',
        }
        headers.update(obj.headers)
        return headers

    def _object_head(self, obj: S3Object) -> bytes:
        headers = self._base_headers(obj)
        headers.setdefault('Content-Length', str(len(obj.data)))
        return http_bytes(200, headers, b'', content_length=False)

    def _get(self, request: RawRequest, obj: S3Object) -> bytes:
        headers = self._base_headers(obj)
        spec = request.header('range')
        data = obj.data
        if spec and spec.startswith('bytes='):
            first, _, last = spec[6:].partition('-')
            start = int(first or 0)
            end = min(int(last) if last else len(data) - 1, len(data) - 1)
            part = data[start : end + 1]
            headers['Content-Range'] = f'bytes {start}-{end}/{len(data)}'
            return http_bytes(206, headers, part, reason='Partial Content')
        return http_bytes(200, headers, data)


def quote_key(key: str) -> str:
    return quote(key, safe='')


def _s3_error(code: str, message: str) -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><Error><Code>{code}</Code>'
        f'<Message>{message}</Message><RequestId>r</RequestId></Error>'
    ).encode()


TRANSFER_CLIENTS = ('classic', 'crt')


def transfer_config(client: str, **s3_settings: str) -> str:
    """A config file pinning ``preferred_transfer_client`` (critique #22)."""
    lines = ['[default]', 's3 =', f'  preferred_transfer_client = {client}']
    lines += [f'  {k} = {v}' for k, v in s3_settings.items()]
    return '\n'.join(lines) + '\n'
