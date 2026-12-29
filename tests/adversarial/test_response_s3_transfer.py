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
"""s3 high-level transfers against hostile responses, classic and CRT.

Critique #17 (key path traversal on ``cp --recursive`` / ``sync``
downloads), #19 (download failures, partial files, multipart range
anomalies, early final responses to ``Expect: 100-continue``) and #22
(``preferred_transfer_client`` pinned and parametrized).

The CRT client ignores HTTPS_PROXY and its native sockets bypass the
audit-hook guard, so every case here talks only to the loopback
``RawServer`` through ``--endpoint-url`` (path-style ``FakeS3``); the
classic client runs the very same cases for symmetry.

Oracles:

* R11 (hard): nothing is written outside the destination directory;
* R13 (hard): rc 0 implies the downloaded file equals one consistent
  version of the object (never a mix of versions or a short file);
* R10 (contract): a failed download leaves no file at the destination
  path and no temporary file next to it;
* the documented s3 rc / ``download failed:`` / ``upload failed:``
  contract, and the global invariants.

Signatures: ``response/s3-transfer/<client>/<case>``.
"""

from __future__ import annotations

import dataclasses

import pytest

from tests.adversarial.harness.oracles import Expect, Finding
from tests.adversarial.response_support import (
    TRANSFER_CLIENTS,
    FakeS3,
    RawReply,
    RawServer,
    S3Object,
    finding,
    http_bytes,
    raw_run,
    raw_server_findings,
    transfer_config,
    verdict,
)

pytestmark = [pytest.mark.adv_output, pytest.mark.adv_network]

MIB = 1024 * 1024

TRAVERSAL_KEYS = (
    'inside.txt',
    'sub/../inside-normalized.txt',
    '../escape-parent.txt',
    '../../escape-grandparent.txt',
    'a/../../escape-dotdot.txt',
    'deep/x/../../../escape-deep.txt',
    '/escape-absolute.txt',
    '//escape-double-slash.txt',
    './dot-prefix.txt',
    'dir-marker/',
    '..',
)


def _s3(expect: Expect) -> Expect:
    """s3 transfer commands exit 1/2 on failed transfers even when the
    message is a ClientError, so the C1 stderr inference does not apply
    (the explicit rc expectation still does)."""
    return dataclasses.replace(expect, infer_contract=False)


def _files_outside(result, dest_rel: str) -> list[str]:
    prefix = dest_rel.rstrip('/') + '/'
    return [
        rel
        for rel, entry in result.files_written.items()
        if entry is not None
        and rel != dest_rel.rstrip('/')
        and not rel.startswith(prefix)
    ]


def _config(adv_sandbox, client: str, **settings: str) -> None:
    adv_sandbox.write_config(transfer_config(client, **settings))


@pytest.mark.parametrize('client', TRANSFER_CLIENTS)
@pytest.mark.parametrize('encoded', [True, False], ids=['url-encoded', 'raw'])
@pytest.mark.parametrize('command', ['cp', 'sync'])
def test_listed_key_path_traversal(
    client, encoded, command, adv_run, adv_sandbox, adv_signature
):
    """Listed keys must never place files outside the destination."""
    adv_signature(
        f'response/s3-transfer/{client}/traversal/{command}/'
        f'{"url-encoded" if encoded else "raw"}'
    )
    _config(adv_sandbox, client)
    keys = list(TRAVERSAL_KEYS)
    if encoded:
        keys.append('nul\x00byte.txt')
    objects = {key: S3Object(f'data:{key}'.encode()) for key in keys}
    fake = FakeS3('bkt', objects, listing=keys, url_encode_keys=encoded)
    argv = ['s3', command, 's3://bkt/', 'dest']
    if command == 'cp':
        argv.append('--recursive')
    with RawServer(fake) as server:
        result = raw_run(adv_run, server, argv)
    outside = _files_outside(result, 'work/dest')
    extra: list[Finding | None] = [
        finding(
            bool(outside),
            'R11',
            f'listed keys wrote outside the destination: {outside}',
            kind='hard',
        )
    ]
    extra += raw_server_findings(server, min_requests=1)
    verdict(adv_run, result, _s3(Expect(rc={0, 1, 2})), extra=extra)


# -- single-object download failures ---------------------------------------
def _payload(size: int) -> bytes:
    pattern = bytes(range(256))
    return (pattern * (size // 256 + 1))[:size]


class _Versions:
    """GetObject hook: parts after the first see a new object version."""

    def __init__(self, data2: bytes, honor_if_match: bool) -> None:
        self.data2 = data2
        self.honor = honor_if_match
        self.gets = 0

    def __call__(self, request, obj, default):
        self.gets += 1
        if self.gets == 1:
            return None
        if_match = request.header('if-match')
        if self.honor and if_match and if_match != '"etag-v2"':
            return http_bytes(
                412,
                {'Content-Type': 'application/xml'},
                b'<Error><Code>PreconditionFailed</Code>'
                b'<Message>At least one of the pre-conditions you '
                b'specified did not hold</Message></Error>',
                reason='Precondition Failed',
            )
        start, end = _range(request, obj) or (0, len(self.data2) - 1)
        return http_bytes(
            206,
            {
                'ETag': '"etag-v2"',
                'Content-Range': f'bytes {start}-{end}/{len(self.data2)}',
                'Last-Modified': 'Sun, 04 Feb 2001 04:05:06 GMT',
            },
            self.data2[start : end + 1],
            reason='Partial Content',
        )


def _ignore_range(request, obj, default):
    if request.header('range'):
        return http_bytes(200, {'ETag': obj.etag}, obj.data)
    return None


def _range(request, obj) -> tuple[int, int] | None:
    spec = request.header('range')
    if not spec or not spec.startswith('bytes='):
        return None
    first, _, last = spec[6:].partition('-')
    start = int(first or 0)
    end = min(int(last) if last else len(obj.data) - 1, len(obj.data) - 1)
    return start, end


def _short_part(request, obj, default):
    bounds = _range(request, obj)
    if bounds is None:
        return None
    start, end = bounds
    half = obj.data[start : start + (end - start + 1) // 2]
    return http_bytes(
        206,
        {
            'ETag': obj.etag,
            'Content-Range': f'bytes {start}-{start + len(half) - 1}/'
            f'{len(obj.data)}',
        },
        half,
        reason='Partial Content',
    )


def _wrong_content_range(request, obj, default):
    """The requested bytes, labeled with another range."""
    bounds = _range(request, obj)
    if bounds is None:
        return None
    start, end = bounds
    return http_bytes(
        206,
        {
            'ETag': obj.etag,
            'Content-Range': f'bytes {start + 7}-{end + 7}/{len(obj.data)}',
        },
        obj.data[start : end + 1],
        reason='Partial Content',
    )


def _truncated(request, obj, default):
    head, _, _ = default.partition(b'\r\n\r\n')
    return RawReply([head + b'\r\n\r\n' + obj.data[: len(obj.data) // 3]])


def _server_error(request, obj, default):
    return http_bytes(
        500,
        {'Content-Type': 'application/xml'},
        b'<Error><Code>InternalError</Code><Message>m</Message></Error>',
        reason='Internal Server Error',
    )


def _forbidden(request, obj, default):
    return http_bytes(
        403,
        {'Content-Type': 'application/xml'},
        b'<Error><Code>AccessDenied</Code><Message>m</Message></Error>',
        reason='Forbidden',
    )


def _empty_200(request, obj, default):
    return http_bytes(
        200,
        {'ETag': obj.etag, 'Content-Length': '0'},
        b'',
        content_length=False,
    )


#: Cases where only a client-side cross-check (ETag of every part, the
#: listed/HEAD size) could notice the corruption: R13 is a contract
#: finding there, a hard one everywhere else.
CROSS_CHECK_ONLY = frozenset(
    {'etag-changes-if-match-ignored', 'empty-200-for-nonempty-object'}
)

#: (id, object size, hook factory, expectation 'fail' | 'consistent')
DOWNLOADS = [
    ('baseline', 3 * MIB, lambda: None, 'ok'),
    ('truncated-body', 64 * 1024, lambda: _truncated, 'fail'),
    ('server-error', 64 * 1024, lambda: _server_error, 'fail'),
    ('forbidden', 64 * 1024, lambda: _forbidden, 'fail'),
    (
        'empty-200-for-nonempty-object',
        64 * 1024,
        lambda: _empty_200,
        'consistent',
    ),
    (
        'range-ignored-200-full-body',
        3 * MIB,
        lambda: _ignore_range,
        'consistent',
    ),
    ('range-short-part', 3 * MIB, lambda: _short_part, 'consistent'),
    (
        'range-wrong-content-range',
        3 * MIB,
        lambda: _wrong_content_range,
        'consistent',
    ),
    (
        'etag-changes-if-match-honored',
        3 * MIB,
        lambda: _Versions(_payload(3 * MIB)[::-1], True),
        'consistent',
    ),
    (
        'etag-changes-if-match-ignored',
        3 * MIB,
        lambda: _Versions(_payload(3 * MIB)[::-1], False),
        'consistent',
    ),
]


@pytest.mark.parametrize('client', TRANSFER_CLIENTS)
@pytest.mark.parametrize(
    'name,size,hook,expected', DOWNLOADS, ids=[d[0] for d in DOWNLOADS]
)
def test_download_response_anomaly(
    client, name, size, hook, expected, adv_run, adv_sandbox, adv_signature
):
    adv_signature(f'response/s3-transfer/{client}/download/{name}')
    _config(
        adv_sandbox,
        client,
        multipart_threshold='1MB',
        multipart_chunksize='1MB',
    )
    data = _payload(size)
    get_hook = hook()
    fake = FakeS3('bkt', {'obj.bin': S3Object(data)}, get_hook=get_hook)
    with RawServer(fake) as server:
        result = raw_run(
            adv_run,
            server,
            ['s3', 'cp', 's3://bkt/obj.bin', 'out.bin'],
            env={'AWS_MAX_ATTEMPTS': '2'},
        )
    out = adv_sandbox.work / 'out.bin'
    extra: list[Finding | None] = list(
        raw_server_findings(server, min_requests=1, max_requests=40)
    )
    leftovers = [
        rel
        for rel, entry in result.files_written.items()
        if entry is not None
        and rel.startswith('work/')
        and rel != 'work/out.bin'
    ]
    extra.append(
        finding(
            bool(leftovers),
            'R10',
            f'temporary files left behind: {leftovers}',
        )
    )
    if result.rc == 0:
        content = out.read_bytes() if out.exists() else None
        versions = [data]
        if isinstance(get_hook, _Versions):
            versions.append(get_hook.data2)
        extra.append(
            finding(
                content not in versions,
                'R13',
                'rc 0 but the downloaded file is '
                + (
                    'missing'
                    if content is None
                    else f'{len(content)} bytes matching no version of '
                    f'the {size}-byte object'
                ),
                kind='contract' if name in CROSS_CHECK_ONLY else 'hard',
            )
        )
    else:
        extra.append(
            finding(
                'download failed:' not in result.stderr
                and 'fatal error:' not in result.stderr,
                'R14',
                'failed download without the "download failed:" / '
                '"fatal error:" prefix',
            )
        )
        extra.append(
            finding(
                out.exists(),
                'R10',
                f'failed download left {out.name} '
                f'({out.stat().st_size if out.exists() else 0} bytes)',
            )
        )
    expect = {
        'ok': Expect(rc=0),
        'fail': Expect(rc={1, 2}),
        'consistent': Expect(rc={0, 1, 2}),
    }[expected]
    verdict(adv_run, result, _s3(expect), extra=extra)


HEAD_LENGTHS = [
    ('alpha', 'abc'),
    ('negative', '-1'),
    ('huge', '99999999999999999999'),
    ('float', '10.5'),
    ('missing', None),
]


@pytest.mark.parametrize('client', TRANSFER_CLIENTS)
@pytest.mark.parametrize(
    'name,length', HEAD_LENGTHS, ids=[h[0] for h in HEAD_LENGTHS]
)
def test_head_object_content_length(
    client, name, length, adv_run, adv_sandbox, adv_signature
):
    adv_signature(f'response/s3-transfer/{client}/head-length/{name}')
    _config(adv_sandbox, client)
    data = b'0123456789'

    def head(request, obj, default):
        headers = {
            'ETag': obj.etag,
            'Last-Modified': 'Sat, 03 Feb 2001 04:05:06 GMT',
        }
        if length is not None:
            headers['Content-Length'] = length
        return http_bytes(200, headers, b'', content_length=False)

    fake = FakeS3('bkt', {'obj.bin': S3Object(data)}, head_hook=head)
    with RawServer(fake) as server:
        result = raw_run(
            adv_run,
            server,
            ['s3', 'cp', 's3://bkt/obj.bin', 'out.bin'],
            timeout=30,
        )
    out = adv_sandbox.work / 'out.bin'
    extra = [
        finding(
            result.rc == 0 and out.exists() and out.read_bytes() != data,
            'R13',
            'rc 0 with a corrupted download',
            kind='hard',
        ),
        *raw_server_findings(server, min_requests=1, max_requests=10),
    ]
    verdict(adv_run, result, _s3(Expect(rc={0, 1, 2, 255})), extra=extra)


@pytest.mark.parametrize('client', TRANSFER_CLIENTS)
@pytest.mark.parametrize('status', [403, 400, 500])
def test_upload_early_final_response(
    client, status, adv_run, adv_sandbox, adv_signature
):
    """An early 4xx/5xx instead of ``100 Continue`` fails the upload."""
    adv_signature(f'response/s3-transfer/{client}/upload-early/{status}')
    _config(adv_sandbox, client)
    adv_sandbox.write('work/big.bin', _payload(2 * MIB))
    code = {403: 'AccessDenied', 400: 'InvalidRequest', 500: 'InternalError'}
    body = (
        f'<Error><Code>{code[status]}</Code><Message>early</Message>'
        f'</Error>'
    ).encode()
    early = http_bytes(
        status, {'Content-Type': 'application/xml'}, body, reason='Early'
    )

    def handler(request):
        return early

    with RawServer(handler, on_expect=lambda request: early) as server:
        result = raw_run(
            adv_run,
            server,
            ['s3', 'cp', 'big.bin', 's3://bkt/big.bin'],
            env={'AWS_MAX_ATTEMPTS': '1'},
        )
    extra = [
        finding(
            'upload failed:' not in result.stderr,
            'R14',
            'failed upload without the "upload failed:" prefix',
        ),
        *raw_server_findings(server, min_requests=1, max_requests=10),
    ]
    verdict(adv_run, result, _s3(Expect(rc=1)), extra=extra)
