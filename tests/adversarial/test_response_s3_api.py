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
"""S3 response paths that run through botocore (via the TLS proxy).

* dimension 8: region redirects and HTTP 3xx (S3RegionRedirectorv2);
* dimension 9: flexible checksum response validation;
* dimension 10: event-stream framing (s3api select-object-content),
  encoded here because the core wire layer has no encoder;
* dimension 15 (s3 part): ``s3 ls`` page rendering, get-bucket-location;
* critique #19: ``s3api get-object`` outfile failures and partial files.

These commands never use the transfer client (``s3 ls`` lists only), so
the default config's ``preferred_transfer_client = classic`` pin holds;
transfer cases live in test_response_s3_transfer.py.

Signatures: ``response/s3/<area>/<case>``.
"""

from __future__ import annotations

import base64
import hashlib
import re
import zlib

import pytest
from localstub import HTTPResponse

from tests.adversarial.harness import faults
from tests.adversarial.harness.oracles import Expect, Finding
from tests.adversarial.response_support import (
    event_stream_message,
    finding,
    s3_event,
    verdict,
)

pytestmark = [pytest.mark.adv_output]

XML = {'Content-Type': 'application/xml', 'x-amz-request-id': 'adv'}
LIST_OK = (
    b'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult '
    b'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Name>bkt</Name>'
    b'<Prefix></Prefix><KeyCount>1</KeyCount><MaxKeys>1000</MaxKeys>'
    b'<IsTruncated>false</IsTruncated><Contents><Key>k.txt</Key>'
    b'<LastModified>2001-02-03T04:05:06.000Z</LastModified>'
    b'<ETag>&quot;e&quot;</ETag><Size>3</Size>'
    b'<StorageClass>STANDARD</StorageClass></Contents></ListBucketResult>'
)


def _xml(status: int, body: bytes, **headers: str) -> HTTPResponse:
    merged = dict(XML)
    merged.update({k.replace('_', '-'): v for k, v in headers.items()})
    return HTTPResponse.raw(body, status=status, headers=merged)


def _redirect_body(code: str, region: str | None = None) -> bytes:
    extra = f'<Region>{region}</Region>' if region else ''
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><Error><Code>{code}</Code>'
        f'<Message>redirect</Message>{extra}<RequestId>r</RequestId>'
        f'</Error>'
    ).encode()


# -- dimension 8: redirects -------------------------------------------------
def _redirects():
    def region_header(call):
        if call.index == 0:
            return HTTPResponse.raw(
                _redirect_body('PermanentRedirect'),
                status=301,
                headers={**XML, 'x-amz-bucket-region': 'eu-west-1'},
            )
        return _xml(200, LIST_OK)

    def region_body(call):
        if call.index == 0:
            return _xml(
                400,
                _redirect_body('AuthorizationHeaderMalformed', 'eu-west-1'),
            )
        return _xml(200, LIST_OK)

    def bare(status, body=b'', **headers):
        def reply(call):
            return HTTPResponse.raw(
                body, status=status, headers={**XML, **headers}
            )

        return reply

    def forged(value):
        def reply(call):
            if call.index == 0:
                return HTTPResponse.raw(
                    _redirect_body('PermanentRedirect'),
                    status=301,
                    headers={**XML, 'x-amz-bucket-region': value},
                )
            return _xml(200, LIST_OK)

        return reply

    def head_bucket_400(call):
        if call.operation == 'HeadBucket':
            return HTTPResponse.raw(b'', status=400, headers=XML)
        return HTTPResponse.raw(b'', status=301, headers=XML)

    return [
        ('301-region-header', region_header, 'ok', 3),
        ('400-region-in-body', region_body, 'ok', 3),
        ('301-no-region', bare(301), 'fail', 6),
        (
            '302-captive-portal',
            bare(
                302,
                b'<html>login</html>',
                Location='http://portal.example/login',
            ),
            'fail',
            6,
        ),
        ('307-no-region', bare(307), 'fail', 6),
        ('301-then-head-bucket-400', head_bucket_400, 'fail', 6),
        ('region-forged-host', forged('us-east-1.evil.example/x'), 'any', 6),
        ('region-forged-userinfo', forged('x@evil.example'), 'any', 6),
        ('region-empty', forged(''), 'any', 6),
        ('region-same-as-request', forged('us-east-1'), 'any', 6),
    ]


REDIRECTS = _redirects()
REDIRECT_COMMANDS = {
    's3api': ('s3api', 'list-objects-v2', '--bucket', 'bkt'),
    's3-ls': ('s3', 'ls', 's3://bkt/'),
}
_SAFE_HOST = re.compile(r'^[a-z0-9][a-z0-9.-]*\.amazonaws\.com(:\d+)?$')


@pytest.mark.parametrize('command', sorted(REDIRECT_COMMANDS))
@pytest.mark.parametrize(
    'name,replies,expected,bound',
    REDIRECTS,
    ids=[r[0] for r in REDIRECTS],
)
def test_s3_redirect(
    command, name, replies, expected, bound, adv_run, adv_signature
):
    adv_signature(f'response/s3/redirect/{command}/{name}')
    argv = [*REDIRECT_COMMANDS[command], '--region', 'us-east-1']
    kwargs = {'replies': replies, 'timeout': 60}
    result = adv_run(argv, **kwargs)
    bad_hosts = [
        c.host for c in result.requests if not _SAFE_HOST.match(c.host)
    ]
    extra: list[Finding | None] = [
        finding(
            bool(bad_hosts),
            'R15',
            f'a redirect sent requests to unexpected hosts: {bad_hosts}',
            kind='hard',
        )
    ]
    if expected == 'ok':
        extra.append(
            finding(
                not any('eu-west-1' in c.host for c in result.requests),
                'R16',
                'the redirect region was not followed',
            )
        )
    expect = {
        'ok': Expect(rc=0, max_requests=bound),
        'fail': Expect(rc={1, 254, 255}, max_requests=bound),
        'any': Expect(rc={0, 1, 254, 255}, max_requests=bound),
    }[expected]
    verdict(adv_run, result, expect, extra=extra, rerun=kwargs)


# -- dimension 9: flexible checksums ---------------------------------------
DATA = b'adversarial object body ' * 64


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _crc32(data: bytes) -> str:
    return _b64((zlib.crc32(data) & 0xFFFFFFFF).to_bytes(4, 'big'))


CHECKSUMS = [
    ('crc32-valid', {'x-amz-checksum-crc32': _crc32(DATA)}, 'ok'),
    (
        'sha1-valid',
        {'x-amz-checksum-sha1': _b64(hashlib.sha1(DATA).digest())},
        'ok',
    ),
    (
        'sha256-valid',
        {'x-amz-checksum-sha256': _b64(hashlib.sha256(DATA).digest())},
        'ok',
    ),
    ('crc32-wrong', {'x-amz-checksum-crc32': _b64(b'\0\0\0\0')}, 'fail'),
    ('crc32c-wrong', {'x-amz-checksum-crc32c': _b64(b'\0\0\0\1')}, 'fail'),
    ('crc64nvme-wrong', {'x-amz-checksum-crc64nvme': _b64(b'\0' * 8)}, 'fail'),
    ('sha1-wrong', {'x-amz-checksum-sha1': _b64(b'\0' * 20)}, 'fail'),
    ('sha256-wrong', {'x-amz-checksum-sha256': _b64(b'\0' * 32)}, 'fail'),
    ('crc32-invalid-base64', {'x-amz-checksum-crc32': '!!'}, 'any'),
    (
        'crc32-composite-suffix',
        {
            'x-amz-checksum-crc32': _b64(b'\0\0\0\0') + '-3',
            'x-amz-checksum-type': 'COMPOSITE',
        },
        'ok',
    ),
    (
        'valid-and-wrong-algorithms',
        {
            'x-amz-checksum-crc32': _crc32(DATA),
            'x-amz-checksum-sha256': _b64(b'\0' * 32),
        },
        'any',
    ),
    ('crc32-wrong-length', {'x-amz-checksum-crc32': _b64(b'\0' * 9)}, 'fail'),
]


@pytest.mark.parametrize('mode', ['enabled', 'default'])
@pytest.mark.parametrize(
    'name,headers,expected', CHECKSUMS, ids=[c[0] for c in CHECKSUMS]
)
def test_get_object_checksum(
    mode, name, headers, expected, adv_run, adv_sandbox, adv_signature
):
    adv_signature(f'response/s3/checksum/{mode}/{name}')
    reply = HTTPResponse.raw(
        DATA,
        headers={
            'Content-Type': 'application/octet-stream',
            'ETag': '"e"',
            'x-amz-request-id': 'adv',
            **headers,
        },
    )
    argv = ['s3api', 'get-object', '--bucket', 'bkt', '--key', 'k']
    if mode == 'enabled':
        argv += ['--checksum-mode', 'ENABLED']
    argv.append('out.bin')
    kwargs = {'replies': reply, 'timeout': 60}
    result = adv_run(argv, **kwargs)
    out = adv_sandbox.work / 'out.bin'
    content = out.read_bytes() if out.exists() else None
    extra: list[Finding | None] = []
    if result.rc == 0:
        extra.append(
            finding(
                content != DATA,
                'R13',
                'rc 0 with a wrong outfile',
                kind='hard',
            )
        )
    elif name == 'crc32-wrong':
        # One representative keeps the leftover-body finding from
        # repeating across every algorithm.
        extra.append(
            finding(
                content == DATA,
                'R10',
                'checksum failure left the complete unverified body in '
                'the outfile',
            )
        )
    if expected == 'fail':
        expect = Expect(rc=255)
    elif expected == 'ok':
        expect = Expect(rc=0)
    else:
        expect = Expect(rc={0, 255})
    verdict(adv_run, result, expect, extra=extra, rerun=kwargs)


# -- critique #19: get-object outfile failures ------------------------------
@pytest.mark.parametrize(
    'name', ['directory', 'dev-full', 'unwritable-dir', 'missing-dir']
)
def test_get_object_outfile_unwritable(
    name, adv_run, adv_sandbox, adv_signature
):
    adv_signature(f'response/s3/outfile/{name}')
    if name == 'directory':
        (adv_sandbox.work / 'outdir').mkdir()
        outfile = 'outdir'
    elif name == 'dev-full':
        outfile = '/dev/full'
    elif name == 'unwritable-dir':
        ro = adv_sandbox.work / 'ro'
        ro.mkdir()
        ro.chmod(0o500)
        outfile = 'ro/out.bin'
    else:
        outfile = 'no/such/dir/out.bin'
    reply = HTTPResponse.raw(
        DATA, headers={'Content-Type': 'application/octet-stream'}
    )
    kwargs = {'replies': reply, 'timeout': 60}
    result = adv_run(
        ['s3api', 'get-object', '--bucket', 'bkt', '--key', 'k', outfile],
        **kwargs,
    )
    if name == 'unwritable-dir':
        (adv_sandbox.work / 'ro').chmod(0o700)
    verdict(adv_run, result, Expect(rc=255), rerun=kwargs)


@pytest.mark.parametrize('cut', ['drop-mid-body', 'drop-before-body'])
def test_get_object_truncated_leaves_no_valid_looking_file(
    cut, adv_run, adv_sandbox, adv_signature
):
    adv_signature(f'response/s3/outfile/truncated/{cut}')
    offset = len(DATA) // 2 if cut == 'drop-mid-body' else 0
    reply = HTTPResponse.raw(
        DATA, headers={'Content-Type': 'application/octet-stream'}
    )
    result = adv_run(
        ['s3api', 'get-object', '--bucket', 'bkt', '--key', 'k', 'out.bin'],
        replies=reply,
        fault=faults.drop(offset),
        timeout=60,
    )
    out = adv_sandbox.work / 'out.bin'
    extra = [
        finding(
            out.exists() and result.rc != 0,
            'R10',
            f'a failed get-object left out.bin '
            f'({out.stat().st_size if out.exists() else 0} of {len(DATA)} '
            'bytes)',
        )
    ]
    verdict(adv_run, result, Expect(rc=255), extra=extra)


# -- dimension 15: s3 ls / get-bucket-location ------------------------------
def _listing(
    contents: str, truncated: str = 'false', extra: str = ''
) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="'
        'http://s3.amazonaws.com/doc/2006-03-01/"><Name>bkt</Name>'
        f'<IsTruncated>{truncated}</IsTruncated>{extra}{contents}'
        '</ListBucketResult>'
    ).encode()


_ENTRY = (
    '<Contents><Key>{key}</Key>{lm}{size}<ETag>&quot;e&quot;</ETag>'
    '</Contents>'
)
_LM = '<LastModified>2001-02-03T04:05:06.000Z</LastModified>'


def _entry(key='k.txt', lm=_LM, size='<Size>3</Size>'):
    return _ENTRY.format(key=key, lm=lm, size=size)


LS_CASES = [
    ('baseline', _listing(_entry()), 'ok'),
    ('missing-size', _listing(_entry(size='')), 'any'),
    ('missing-last-modified', _listing(_entry(lm='')), 'any'),
    (
        'missing-key',
        _listing('<Contents>' + _LM + '<Size>3</Size></Contents>'),
        'any',
    ),
    ('negative-size', _listing(_entry(size='<Size>-5</Size>')), 'any'),
    ('size-alpha', _listing(_entry(size='<Size>big</Size>')), 'any'),
    ('newline-key', _listing(_entry(key='a&#10;b&#13;c')), 'any'),
    ('ansi-escape-key', _listing(_entry(key='\x1b[2J\x1b[31mred')), 'any'),
    (
        'common-prefix-without-prefix',
        _listing('<CommonPrefixes></CommonPrefixes>'),
        'any',
    ),
    ('truncated-without-token', _listing(_entry(), 'true'), 'any'),
    (
        'truncated-repeated-token',
        _listing(
            _entry(),
            'true',
            '<NextContinuationToken>same</NextContinuationToken>',
        ),
        'any',
    ),
    ('empty-200', b'', 'any'),
]


@pytest.mark.parametrize(
    'name,body,expected', LS_CASES, ids=[c[0] for c in LS_CASES]
)
def test_s3_ls_rendering(name, body, expected, adv_run, adv_signature):
    adv_signature(f'response/s3/ls/{name}')
    kwargs = {'replies': _xml(200, body), 'timeout': 60, 'request_cap': 20}
    result = adv_run(['s3', 'ls', 's3://bkt/'], **kwargs)
    extra = []
    if name == 'ansi-escape-key':
        extra.append(
            finding(
                '\x1b[2J' in result.stdout,
                'R17',
                'a terminal escape sequence from a key reached stdout raw',
            )
        )
    expect = (
        Expect(rc=0)
        if expected == 'ok'
        else Expect(rc={0, 1, 2, 254, 255}, max_requests=10)
    )
    verdict(adv_run, result, expect, extra=extra, rerun=kwargs)


LOCATION_CASES = [
    ('empty-200', b''),
    ('constraint-empty', b'<LocationConstraint/>'),
    ('constraint-eu', b'<LocationConstraint>EU</LocationConstraint>'),
    ('unclosed', b'<LocationConstraint>us-west-2'),
    ('not-xml', b'{"LocationConstraint": "x"}'),
]


@pytest.mark.parametrize(
    'name,body', LOCATION_CASES, ids=[c[0] for c in LOCATION_CASES]
)
def test_get_bucket_location_body(name, body, adv_run, adv_signature):
    adv_signature(f'response/s3/get-bucket-location/{name}')
    kwargs = {'replies': _xml(200, body), 'timeout': 60}
    result = adv_run(
        ['s3api', 'get-bucket-location', '--bucket', 'bkt'], **kwargs
    )
    verdict(
        adv_run,
        result,
        Expect(rc={0, 255}),
        strict_json_output=True,
        rerun=kwargs,
    )


# -- dimension 10: event streams (s3api select-object-content) -------------
RECORDS = b'a,b\n1,2\n'
STATS = (
    b'<Stats><BytesScanned>8</BytesScanned><BytesProcessed>8'
    b'</BytesProcessed><BytesReturned>8</BytesReturned></Stats>'
)


def _stream(*messages: bytes) -> bytes:
    return b''.join(messages)


def _events():
    records = s3_event('Records', RECORDS)
    stats = s3_event('Stats', STATS)
    end = s3_event('End')
    full = _stream(records, stats, end)
    return [
        ('complete', full, 'ok'),
        ('missing-end', _stream(records, stats), 'fail'),
        ('truncated-last-message', full[:-5], 'fail'),
        ('truncated-mid-records', records[: len(records) // 2], 'fail'),
        (
            'prelude-crc-wrong',
            _stream(
                event_stream_message(
                    {
                        ':message-type': 'event',
                        ':event-type': 'Records',
                        ':content-type': 'application/octet-stream',
                    },
                    RECORDS,
                    corrupt_prelude_crc=True,
                ),
                stats,
                end,
            ),
            'fail',
        ),
        (
            'message-crc-wrong',
            _stream(
                event_stream_message(
                    {
                        ':message-type': 'event',
                        ':event-type': 'Records',
                        ':content-type': 'application/octet-stream',
                    },
                    RECORDS,
                    corrupt_message_crc=True,
                ),
                stats,
                end,
            ),
            'fail',
        ),
        (
            'error-event',
            _stream(
                records,
                event_stream_message(
                    {
                        ':message-type': 'error',
                        ':error-code': 'InternalError',
                        ':error-message': 'boom',
                    }
                ),
            ),
            'client',
        ),
        (
            'exception-event-unmodeled',
            _stream(
                records,
                event_stream_message(
                    {
                        ':message-type': 'exception',
                        ':exception-type': 'Weird',
                        ':content-type': 'text/xml',
                    },
                    b'<Weird/>',
                ),
            ),
            'any',
        ),
        (
            'unknown-event-type',
            _stream(records, s3_event('Bogus', b'<x/>'), end),
            'any',
        ),
        (
            'records-invalid-utf8',
            _stream(s3_event('Records', b'\xff\xfe\n'), end),
            'any',
        ),
        ('empty-body', b'', 'fail'),
        ('garbage', b'\x00\x00\x00\x05garbage-not-a-prelude', 'fail'),
    ]


EVENTS = _events()


@pytest.mark.parametrize(
    'name,body,expected', EVENTS, ids=[e[0] for e in EVENTS]
)
def test_select_object_content_stream(
    name, body, expected, adv_run, adv_sandbox, adv_signature
):
    adv_signature(f'response/s3/event-stream/{name}')
    reply = HTTPResponse.raw(
        body,
        headers={
            'Content-Type': 'application/octet-stream',
            'x-amz-request-id': 'adv',
        },
    )
    argv = [
        's3api',
        'select-object-content',
        '--bucket',
        'bkt',
        '--key',
        'k',
        '--expression',
        'select * from s3object',
        '--expression-type',
        'SQL',
        '--input-serialization',
        '{"CSV": {}}',
        '--output-serialization',
        '{"CSV": {}}',
        'out.csv',
    ]
    kwargs = {'replies': reply, 'timeout': 60}
    result = adv_run(argv, **kwargs)
    out = adv_sandbox.work / 'out.csv'
    extra = []
    if expected == 'ok':
        extra.append(
            finding(
                not out.exists() or out.read_bytes() != RECORDS,
                'R7',
                'the complete event stream was not written to the outfile',
            )
        )
    expect = {
        'ok': Expect(rc=0),
        'fail': Expect(rc=255),
        'client': Expect(rc={254, 255}),
        'any': Expect(rc={0, 254, 255}),
    }[expected]
    verdict(adv_run, result, expect, extra=extra, rerun=kwargs)


def test_s3_200_with_error_body_is_an_error(adv_run, adv_signature):
    """CopyObject 200 + <Error> body must surface as an error (rc 254)."""
    adv_signature('response/s3/200-error/copy-object')
    body = (
        b'<?xml version="1.0" encoding="UTF-8"?><Error><Code>InternalError'
        b'</Code><Message>We encountered an internal error</Message></Error>'
    )
    kwargs = {
        'replies': _xml(200, body),
        'env': {'AWS_MAX_ATTEMPTS': '2'},
        'timeout': 60,
    }
    result = adv_run(
        [
            's3api',
            'copy-object',
            '--bucket',
            'bkt',
            '--key',
            'dst',
            '--copy-source',
            'bkt/src',
        ],
        **kwargs,
    )
    verdict(
        adv_run,
        result,
        Expect(rc=254, min_requests=2, max_requests=2),
        rerun=kwargs,
    )


def test_s3_200_empty_body_for_complete_multipart(adv_run, adv_signature):
    adv_signature('response/s3/200-empty/complete-multipart-upload')
    kwargs = {'replies': _xml(200, b''), 'timeout': 60}
    result = adv_run(
        [
            's3api',
            'complete-multipart-upload',
            '--bucket',
            'bkt',
            '--key',
            'k',
            '--upload-id',
            'u',
            '--multipart-upload',
            '{"Parts":[{"ETag":"e","PartNumber":1}]}',
        ],
        **kwargs,
    )
    verdict(adv_run, result, Expect(rc={0, 254, 255}), rerun=kwargs)
