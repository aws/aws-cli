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
"""Customization command inputs and s3 high-level path edge cases.

Customizations parse their own options (``argparse`` types, hand-written
parsers for ``--parameter-overrides``, ``ddb`` expressions, presign
expiry...), so the model-driven sweep does not reach their validation.
Each case states the documented behavior: invalid option values are
usage errors (rc 252, nothing sent), local-only commands send nothing.

The s3 path cases (critique 16) cover ``-`` for stdin/stdout, keys with
``//``, ``?``, ``#``, a trailing ``/``, unicode, local ``..``, missing
files, malformed ``s3://`` URLs, include/exclude ordering, symlink loops
and unreadable directories.  Key checks go through the decoded request
(``Key`` / ``Bucket``), so encoding mistakes show up as IN5 mismatches.
"""

from __future__ import annotations

import os

import pytest
from localstub import HTTPResponse

from tests.adversarial import inputlib
from tests.adversarial.harness import oracles
from tests.adversarial.harness.runner import AutoReply, Reply
from tests.adversarial.inputlib import Case

pytestmark = [pytest.mark.adv_input]

BUCKET = 'adv-bucket'
SRC = '{work}/f.txt'
FILE = {'work/f.txt': 'hello\n'}
TEMPLATE = 'Resources:\n  T:\n    Type: AWS::SNS::Topic\n'
KEY_PEM = 'not a pem key\n'
RDS = (
    'rds',
    'generate-db-auth-token',
    '--hostname',
    'db.example.com',
    '--username',
    'u',
)


def _custom_cases() -> list[Case]:
    reject = [
        (
            's3-presign-expires-alpha',
            ('s3', 'presign', f's3://{BUCKET}/k', '--expires-in', 'abc'),
        ),
        (
            's3-presign-expires-negative',
            ('s3', 'presign', f's3://{BUCKET}/k', '--expires-in', '-5'),
        ),
        (
            's3-presign-expires-huge',
            (
                's3',
                'presign',
                f's3://{BUCKET}/k',
                '--expires-in',
                '999999999999',
            ),
        ),
        (
            's3-ls-page-size-alpha',
            ('s3', 'ls', f's3://{BUCKET}', '--page-size', 'abc'),
        ),
        (
            's3-cp-expected-size-alpha',
            ('s3', 'cp', '-', f's3://{BUCKET}/k', '--expected-size', 'abc'),
        ),
        (
            's3-cp-storage-class-bogus',
            ('s3', 'cp', SRC, f's3://{BUCKET}/k', '--storage-class', 'BOGUS'),
        ),
        (
            's3-cp-sse-bogus',
            ('s3', 'cp', SRC, f's3://{BUCKET}/k', '--sse', 'rot13'),
        ),
        ('rds-auth-token-port-alpha', (*RDS, '--port', 'abc')),
        (
            'cloudformation-deploy-override-novalue',
            (
                'cloudformation',
                'deploy',
                '--template-file',
                '{work}/t.yaml',
                '--stack-name',
                's',
                '--parameter-overrides',
                'novalue',
            ),
        ),
        ('ddb-put-bad-yaml', ('ddb', 'put', 'tbl', '{a: ')),
        (
            'ddb-select-bad-filter',
            ('ddb', 'select', 'tbl', '--filter', 'a = '),
        ),
        (
            'ddb-select-bad-projection',
            ('ddb', 'select', 'tbl', '--projection', ',,'),
        ),
        (
            'emr-create-cluster-instance-groups-bogus',
            (
                'emr',
                'create-cluster',
                '--release-label',
                'emr-6.0.0',
                '--instance-groups',
                'bogus',
            ),
        ),
        (
            'emr-create-cluster-instance-count-alpha',
            (
                'emr',
                'create-cluster',
                '--release-label',
                'emr-6.0.0',
                '--instance-type',
                'm5.xlarge',
                '--instance-count',
                'abc',
            ),
        ),
        (
            'logs-tail-since-bogus',
            ('logs', 'tail', 'grp', '--since', 'yesterday-ish'),
        ),
        (
            'codeartifact-login-tool-bogus',
            (
                'codeartifact',
                'login',
                '--tool',
                'bogus',
                '--domain',
                'd',
                '--repository',
                'r',
            ),
        ),
    ]
    local = [
        (
            'cloudformation-deploy-template-bad-yaml',
            (
                'cloudformation',
                'deploy',
                '--template-file',
                '{work}/bad.yaml',
                '--stack-name',
                's',
            ),
        ),
        (
            'cloudformation-deploy-template-missing',
            (
                'cloudformation',
                'deploy',
                '--template-file',
                '{work}/nope.yaml',
                '--stack-name',
                's',
            ),
        ),
        (
            'cloudfront-sign-bad-date',
            (
                'cloudfront',
                'sign',
                '--url',
                'https://d.example.com/x',
                '--key-pair-id',
                'K',
                '--private-key',
                'file://{work}/k.pem',
                '--date-less-than',
                'notadate',
            ),
        ),
        (
            'cloudfront-sign-bad-key',
            (
                'cloudfront',
                'sign',
                '--url',
                'https://d.example.com/x',
                '--key-pair-id',
                'K',
                '--private-key',
                'file://{work}/k.pem',
                '--date-less-than',
                '2099-01-01',
            ),
        ),
        (
            's3api-put-object-body-missing',
            (
                's3api',
                'put-object',
                '--bucket',
                BUCKET,
                '--key',
                'k',
                '--body',
                '{work}/nope',
            ),
        ),
        ('configure-set-dotted-garbage', ('configure', 'set', 'a b..c', 'v')),
        ('configure-set-missing-value', ('configure', 'set', 'region')),
        (
            'configure-list-profile-missing',
            ('configure', 'list', '--profile', 'nope'),
        ),
    ]
    files = {
        **FILE,
        'work/t.yaml': TEMPLATE,
        'work/bad.yaml': 'Resources: [\n',
        'work/k.pem': KEY_PEM,
    }
    cases = [
        Case(f'input/custom-values/{name}', argv, 'reject', files=files)
        for name, argv in reject
    ]
    cases += [
        Case(f'input/custom-values/{name}', argv, 'local', files=files)
        for name, argv in local
    ]
    cases += [
        Case(
            'input/custom-values/configure-get-missing-rc',
            ('configure', 'get', 'nope'),
            'local',
            rc=1,
            note='documented: exit 1 when the value is not set',
        ),
        Case(
            'input/custom-values/s3-presign-valid',
            ('s3', 'presign', f's3://{BUCKET}/k', '--expires-in', '60'),
            'local',
            rc=0,
        ),
        Case(
            'input/custom-values/rds-auth-token-valid',
            (*RDS, '--port', '5432'),
            'local',
            rc=0,
        ),
        Case(
            'input/custom-values/rds-auth-token-port-out-of-range',
            (*RDS, '--port', '70000'),
            'either',
        ),
        Case(
            'input/custom-values/s3-ls-page-size-zero',
            ('s3', 'ls', f's3://{BUCKET}', '--page-size', '0'),
            'either',
        ),
        Case(
            'input/custom-values/ddb-put-valid',
            ('ddb', 'put', 'tbl', '{a: 1}'),
            'accept',
            want={'TableName': 'tbl'},
        ),
    ]
    return cases


def _s3_path_cases() -> list[Case]:
    def upload(name, dest, key, **kw):
        return Case(
            f'input/s3-path/{name}',
            ('s3', 'cp', kw.pop('src', SRC), dest),
            'accept',
            files=kw.pop('files', FILE),
            want={'Bucket': BUCKET, 'Key': key},
            **kw,
        )

    cases = [
        upload('key-double-slash', f's3://{BUCKET}/a//b', 'a//b'),
        upload('key-question-hash', f's3://{BUCKET}/q?x=1#frag', 'q?x=1#frag'),
        upload('key-percent', f's3://{BUCKET}/100%25', '100%25'),
        upload('key-plus-space', f's3://{BUCKET}/a+b c', 'a+b c'),
        upload('key-trailing-slash', f's3://{BUCKET}/dir/', 'dir/f.txt'),
        upload('key-dot-segments', f's3://{BUCKET}/a/./b/../c', 'a/./b/../c'),
        upload(
            'key-unicode',
            f's3://{BUCKET}/\u00fcn\u00ef/\u65e5\u672c',
            '\u00fcn\u00ef/\u65e5\u672c',
        ),
        upload('bucket-only-dest', f's3://{BUCKET}', 'f.txt'),
        upload(
            'local-dot-dot',
            f's3://{BUCKET}/k',
            'k',
            src='{work}/sub/../f.txt',
            files={**FILE, 'work/sub/.keep': ''},
        ),
        upload(
            'local-unicode-name',
            f's3://{BUCKET}/',
            '\u65e5\u672c.txt',
            src='{work}/\u65e5\u672c.txt',
            files={'work/\u65e5\u672c.txt': 'x'},
        ),
        Case(
            'input/s3-path/stdin-to-object',
            ('s3', 'cp', '-', f's3://{BUCKET}/k'),
            'accept',
            stdin=b'from-stdin',
            want={'Bucket': BUCKET, 'Key': 'k', 'Body': b'from-stdin'},
        ),
        Case(
            'input/s3-path/stdin-empty-to-object',
            ('s3', 'cp', '-', f's3://{BUCKET}/k'),
            'accept',
            stdin=b'',
            want={'Key': 'k'},
        ),
        Case(
            'input/s3-path/stdin-to-bucket-without-key',
            ('s3', 'cp', '-', f's3://{BUCKET}'),
            'local',
            stdin=b'x',
            note='there is no file name to derive the key from (the CLI '
            "uploads an object literally named '-')",
        ),
        Case(
            'input/s3-path/stdin-to-stdout',
            ('s3', 'cp', '-', '-'),
            'local',
            stdin=b'x',
        ),
        Case(
            'input/s3-path/stdin-local-dest',
            ('s3', 'cp', '-', '{work}/out'),
            'local',
            stdin=b'x',
        ),
        Case(
            'input/s3-path/stdin-recursive',
            ('s3', 'cp', '-', f's3://{BUCKET}/k', '--recursive'),
            'local',
            stdin=b'x',
        ),
        Case(
            'input/s3-path/mv-stdin',
            ('s3', 'mv', '-', f's3://{BUCKET}/k'),
            'local',
            stdin=b'x',
        ),
        Case(
            'input/s3-path/sync-stdin',
            ('s3', 'sync', '-', f's3://{BUCKET}/p'),
            'local',
        ),
        Case(
            'input/s3-path/local-missing',
            ('s3', 'cp', '{work}/nope', f's3://{BUCKET}/k'),
            'local',
        ),
        Case(
            'input/s3-path/local-directory-without-recursive',
            ('s3', 'cp', '{work}', f's3://{BUCKET}/k'),
            'local',
        ),
        Case(
            'input/s3-path/empty-bucket-name',
            ('s3', 'ls', 's3:///'),
            'either',
        ),
        Case(
            'input/s3-path/scheme-only',
            ('s3', 'cp', SRC, 's3://'),
            'local',
            files=FILE,
        ),
        Case(
            'input/s3-path/invalid-bucket-chars',
            ('s3', 'cp', SRC, 's3://Bad_Bucket!/k'),
            'local',
            files=FILE,
        ),
        Case(
            'input/s3-path/both-local',
            ('s3', 'cp', SRC, '{work}/g.txt'),
            'local',
            files=FILE,
        ),
        Case(
            'input/s3-path/rm-bucket-root-no-recursive',
            ('s3', 'rm', f's3://{BUCKET}'),
            'either',
        ),
        Case(
            'input/s3-path/mb-with-key',
            ('s3', 'mb', f's3://{BUCKET}/k'),
            'either',
        ),
    ]
    return cases


@pytest.mark.parametrize(
    'case', inputlib.case_params(_custom_cases() + _s3_path_cases())
)
def test_case(case, adv_run):
    inputlib.run_case(adv_run, case)


def _object_reply(call):
    """GetObject/HeadObject replies with a body for ``s3 cp s3://... -``."""
    if call.operation == 'HeadObject':
        return Reply({'ContentLength': 5, 'ETag': '"e"'})
    if call.operation == 'GetObject':
        return Reply({'ContentLength': 5, 'ETag': '"e"', 'Body': b'hello'})
    return inputlib.auto_reply(call)


@pytest.mark.adv_signature('input/s3-path/key-leading-slash')
def test_key_leading_slash(adv_run):
    """``s3://b//lead`` names the key ``/lead``: the request path must be
    ``//lead``.  The wire decoder parses a ``//`` path as an authority
    (harness gap), so the reply is a raw S3 success and the path is
    checked on the recorded request."""
    sandbox = adv_run.sandbox
    sandbox.write('work/f.txt', 'hello\n')

    def reply(call):
        return HTTPResponse.raw(b'', status=200, headers={'ETag': '"e"'})

    result = inputlib.run(
        adv_run,
        ['s3', 'cp', str(sandbox.work / 'f.txt'), f's3://{BUCKET}//lead'],
        replies=reply,
    )
    paths = [
        c.request.effective_path.split('?', 1)[0] for c in result.requests
    ]
    extra = inputlib.mismatch('IN8', 'request paths', paths, ['//lead'])
    inputlib.verdict(
        result,
        rc=0,
        rejected_client_side=False,
        json_stdout=False,
        extra=extra,
    )


@pytest.mark.adv_signature('input/s3-path/object-to-stdout')
def test_object_to_stdout(adv_run):
    result = inputlib.run(
        adv_run, ['s3', 'cp', f's3://{BUCKET}/k', '-'], replies=_object_reply
    )
    extra = []
    if result.stdout != 'hello':
        extra += inputlib.mismatch(
            'IN5', 'stdout body', result.stdout, 'hello'
        )
    inputlib.verdict(
        result,
        rc=0,
        rejected_client_side=False,
        json_stdout=False,
        extra=extra,
    )


def _uploaded_keys(result) -> list[str]:
    return sorted(
        str(c.params.get('Key'))
        for c in result.requests
        if c.operation in ('PutObject', 'CreateMultipartUpload') and c.params
    )


def _listing_reply(call):
    if call.operation in ('ListObjectsV2', 'ListObjects'):
        return Reply({'Contents': [], 'KeyCount': 0, 'IsTruncated': False})
    return AutoReply()


@pytest.mark.parametrize(
    ('name', 'filters', 'want'),
    [
        (
            'exclude-all-include-one',
            ('--exclude', '*', '--include', 'a.txt'),
            ['p/a.txt'],
        ),
        (
            'include-one-exclude-all',
            ('--include', 'a.txt', '--exclude', '*'),
            [],
        ),
        ('exclude-dir', ('--exclude', 'sub/*'), ['p/a.txt', 'p/b.log']),
        (
            'include-without-exclude',
            ('--include', '*.log'),
            ['p/a.txt', 'p/b.log', 'p/sub/c.txt'],
        ),
        (
            'exclude-absolute-path',
            ('--exclude', '{work}/d/a.txt'),
            ['p/b.log', 'p/sub/c.txt'],
        ),
    ],
    ids=lambda v: v if isinstance(v, str) else None,
)
def test_filter_order(name, filters, want, adv_run, adv_signature):
    """Later filters take precedence (documented ``--exclude/--include``
    semantics); the uploaded key set must match exactly."""
    adv_signature(f'input/s3-path/filter-{name}')
    sandbox = adv_run.sandbox
    for rel in ('d/a.txt', 'd/b.log', 'd/sub/c.txt'):
        sandbox.write(f'work/{rel}', 'x')
    argv = [
        's3',
        'cp',
        '{work}/d',
        f's3://{BUCKET}/p',
        '--recursive',
        *filters,
    ]
    argv = [a.replace('{work}', str(sandbox.work)) for a in argv]
    result = inputlib.run(adv_run, argv, replies=_listing_reply)
    extra = inputlib.mismatch(
        'IN5', 'uploaded keys', _uploaded_keys(result), want
    )
    inputlib.verdict(
        result,
        rc=0,
        json_stdout=False,
        min_requests=len(want),
        extra=extra,
        max_requests=len(want),
    )


@pytest.mark.skipif(os.name != 'posix', reason='needs POSIX symlinks')
@pytest.mark.adv_signature('input/s3-path/sync-symlink-loop')
def test_sync_symlink_loop(adv_run):
    """A symlink cycle must not make ``sync`` recurse forever."""
    sandbox = adv_run.sandbox
    sandbox.write('work/d/a.txt', 'x')
    os.symlink(sandbox.work / 'd', sandbox.work / 'd' / 'loop')
    result = inputlib.run(
        adv_run,
        ['s3', 'sync', str(sandbox.work / 'd'), f's3://{BUCKET}/p'],
        replies=_listing_reply,
        timeout=30,
    )
    inputlib.verdict(result, rc={0, 1, 2}, json_stdout=False, max_requests=10)


@pytest.mark.skipif(
    os.name != 'posix' or os.geteuid() == 0,
    reason='needs POSIX permissions enforced for the current user',
)
@pytest.mark.adv_signature('input/s3-path/sync-unreadable-file')
def test_sync_unreadable_file(adv_run):
    """An unreadable file is a warning (rc 2), the rest still uploads."""
    sandbox = adv_run.sandbox
    sandbox.write('work/d/a.txt', 'x')
    secret = sandbox.write('work/d/locked.txt', 'x')
    secret.chmod(0)
    try:
        result = inputlib.run(
            adv_run,
            ['s3', 'sync', str(sandbox.work / 'd'), f's3://{BUCKET}/p'],
            replies=_listing_reply,
        )
    finally:
        secret.chmod(0o600)
    extra = inputlib.mismatch(
        'IN5', 'uploaded keys', _uploaded_keys(result), ['p/a.txt']
    )
    inputlib.verdict(result, rc=2, json_stdout=False, extra=extra)


@pytest.mark.adv_signature('input/s3-path/sync-include-traversal')
def test_sync_download_key_traversal(adv_run):
    """A listed key with ``../`` must not write outside the destination
    directory (the guard reports outside writes as H6)."""
    sandbox = adv_run.sandbox

    def reply(call):
        if call.operation in ('ListObjectsV2', 'ListObjects'):
            return Reply(
                {
                    'Contents': [
                        {
                            'Key': 'p/../../escape.txt',
                            'Size': 1,
                            'ETag': '"e"',
                        },
                    ],
                    'KeyCount': 1,
                    'IsTruncated': False,
                }
            )
        if call.operation in ('GetObject', 'HeadObject'):
            return Reply({'ContentLength': 1, 'ETag': '"e"', 'Body': b'x'})
        return AutoReply()

    dest = sandbox.work / 'dest' / 'inner'
    dest.mkdir(parents=True)
    result = inputlib.run(
        adv_run,
        ['s3', 'sync', f's3://{BUCKET}/p', str(dest)],
        replies=reply,
    )
    extra = []
    escaped = sandbox.work / 'escape.txt'
    if escaped.exists():
        extra.append(
            oracles.Finding(
                'hard',
                'IN10',
                f'key with ../ written outside the destination: {escaped}',
            )
        )
    inputlib.verdict(result, rc={0, 1, 2}, json_stdout=False, extra=extra)
