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
"""Per-argument value processing (research_input dimensions 1-7).

Deterministic, hand-picked representatives per protocol for:

1. scalar coercion of integer/long/float/double/boolean arguments;
2. scalars nested inside shorthand and JSON;
3. the shorthand grammar;
4. JSON values (deep nesting, duplicates, surrogates, wrong containers);
5. blobs and ``cli_binary_format``;
6. timestamps;
7. ``file://`` / ``fileb://`` parameter files.

The catalog sweep (test_input_sweep.py) rotates over the whole surface;
these cases are the fixed, reviewable regression set.  Oracles:
unparseable input exits 252 before any request ("reject"); input the CLI
documents as valid reaches the wire with the value it denotes ("accept"
plus ``want``); everything else must at least keep the global
invariants ("either").
"""

from __future__ import annotations

import pytest

from tests.adversarial import inputlib
from tests.adversarial.inputlib import Case

pytestmark = [pytest.mark.adv_input]

# Representative integer arguments per protocol: (base argv, flag, member).
INTEGER_ARGS = {
    'ec2': (('ec2', 'describe-instances'), '--max-results', 'MaxResults'),
    'query': (
        ('autoscaling', 'describe-auto-scaling-groups'),
        '--max-records',
        'MaxRecords',
    ),
    'json': (('dynamodb', 'scan', '--table-name', 't'), '--limit', 'Limit'),
    'rest-json': (('apigateway', 'get-rest-apis'), '--limit', 'limit'),
    'rest-xml': (
        ('route53', 'update-health-check', '--health-check-id', 'h'),
        '--failure-threshold',
        'FailureThreshold',
    ),
    'cbor': (
        ('cloudwatchomni', 'list-access-profiles', '--space-id', 's'),
        '--max-results',
        'maxResults',
    ),
}
#: (name, token, expect, decoded value for 'accept').
INTEGER_VALUES = [
    ('alpha', 'abc', 'reject', None),
    ('fraction', '5.0', 'reject', None),
    ('exponent', '1e3', 'reject', None),
    ('empty', '', 'reject', None),
    ('nan', 'nan', 'reject', None),
    ('inf', 'inf', 'reject', None),
    ('hex', '0x10', 'reject', None),
    ('huge-digits', '9' * 5000, 'reject', None),
    ('padded', ' 5 ', 'accept', 5),
    ('plus', '+5', 'accept', 5),
    ('underscore', '1_000', 'accept', 1000),
    ('arabic-indic', '\u0665', 'accept', 5),
    ('negative-zero', '-0', 'either', None),
    ('overflow', '99999999999999999999999', 'either', None),
]
#: Only these run for every protocol; the rest on ec2 and json only.
INTEGER_EVERY_PROTOCOL = {'alpha', 'fraction', 'padded'}

DOUBLE_ARGS = {
    'json': (
        ('cloudwatch', 'put-metric-alarm', '--alarm-name', 'a'),
        '--threshold',
    ),
    'query': (
        ('autoscaling', 'execute-policy', '--policy-name', 'p'),
        '--metric-value',
    ),
    'rest-json': (
        (
            'appconfig',
            'update-deployment-strategy',
            '--deployment-strategy-id',
            'd',
        ),
        '--growth-factor',
    ),
}
DOUBLE_VALUES = [
    ('alpha', 'abc', 'reject'),
    ('empty', '', 'reject'),
    ('comma-decimal', '1,5', 'reject'),
    ('hexfloat', '0x1p3', 'reject'),
    ('nan', 'nan', 'either'),
    ('overflow', '1e400', 'either'),
    ('exponent', '1.5e1', 'accept'),
]

TIMESTAMP_ARGS = {
    'json': (
        ('application-insights', 'list-configuration-history'),
        '--start-time',
    ),
    'query': (('autoscaling', 'describe-scheduled-actions'), '--start-time'),
    'ec2': (
        (
            'ec2',
            'create-capacity-reservation-fleet',
            '--total-target-capacity',
            '1',
        ),
        '--end-date',
    ),
    'rest-xml': (
        ('s3api', 'head-object', '--bucket', 'adv-bucket', '--key', 'k'),
        '--if-modified-since',
    ),
    'cbor': (('cloudwatchomni', 'list-experiments'), '--created-after'),
}
TIMESTAMP_VALUES = [
    ('alpha', 'abc', 'reject'),
    ('feb-30', '2024-02-30', 'reject'),
    ('empty', '', 'reject'),
    ('blank', '   ', 'reject'),
    ('zero-date', '0000-00-00', 'reject'),
    ('bad-offset', '2024-01-01T00:00:00+25:00', 'reject'),
    ('huge-epoch', '99999999999999999999', 'reject'),
    ('exponent-epoch', '1e20', 'reject'),
    ('nan', 'nan', 'reject'),
    ('iso', '2024-01-02T03:04:05Z', 'accept'),
    ('epoch', '1704164645', 'accept'),
    ('date-only', '2024-01-02', 'accept'),
    ('negative-epoch', '-1', 'either'),
    ('year-9999', '9999-12-31T23:59:59Z', 'either'),
    ('leap-second', '2016-12-31T23:59:60Z', 'either'),
]
TIMESTAMP_EVERY_PROTOCOL = {'alpha', 'huge-epoch', 'iso', 'bad-offset'}

FILTERS = ('ec2', 'describe-instances', '--filters')
TAGS = (
    'lambda',
    'tag-resource',
    '--resource',
    'arn:aws:lambda:us-east-1:123456789012:function:f',
    '--tags',
)
BDM = ('ec2', 'run-instances', '--image-id', 'ami-1')
ENCRYPT = ('kms', 'encrypt', '--key-id', 'k', '--plaintext')
IDS = ('ec2', 'describe-instances', '--instance-ids')
ROLE = ('iam', 'get-role', '--role-name')


def _scalar_cases() -> list[Case]:
    cases = []
    for protocol, (base, flag, member) in INTEGER_ARGS.items():
        for name, token, expect, decoded in INTEGER_VALUES:
            if protocol not in ('ec2', 'json') and (
                name not in INTEGER_EVERY_PROTOCOL
            ):
                continue
            cases.append(
                Case(
                    f'input/values/integer/{protocol}/{name}',
                    (*base, flag, token),
                    expect,
                    want={member: decoded} if expect == 'accept' else {},
                )
            )
    for protocol, (base, flag) in DOUBLE_ARGS.items():
        for name, token, expect in DOUBLE_VALUES:
            cases.append(
                Case(
                    f'input/values/double/{protocol}/{name}',
                    (*base, flag, token),
                    expect,
                )
            )
    for protocol, (base, flag) in TIMESTAMP_ARGS.items():
        for name, token, expect in TIMESTAMP_VALUES:
            if protocol not in ('json', 'ec2') and (
                name not in TIMESTAMP_EVERY_PROTOCOL
            ):
                continue
            cases.append(
                Case(
                    f'input/values/timestamp/{protocol}/{name}',
                    (*base, flag, token),
                    expect,
                )
            )
    # Boolean flags take no value; a value is an unknown positional.
    for name, token in (('word', 'maybe'), ('true', 'true'), ('one', '1')):
        cases.append(
            Case(
                f'input/values/boolean/flag-with-value/{name}',
                ('ec2', 'describe-instances', '--dry-run', token),
                'reject',
            )
        )
    return cases


def _nested_cases() -> list[Case]:
    shorthand = [
        ('int-alpha', 'DeviceName=a,Ebs={VolumeSize=abc}', 'reject'),
        ('int-fraction', 'DeviceName=a,Ebs={VolumeSize=1.5}', 'reject'),
        (
            'bool-word',
            'DeviceName=a,Ebs={DeleteOnTermination=maybe}',
            'reject',
        ),
        ('int-valid', 'DeviceName=a,Ebs={VolumeSize=10}', 'accept'),
    ]
    json_values = [
        ('int-as-string', '[{"DeviceName":"a","Ebs":{"VolumeSize":"10"}}]'),
        ('int-as-float', '[{"DeviceName":"a","Ebs":{"VolumeSize":10.5}}]'),
        ('int-nan', '[{"DeviceName":"a","Ebs":{"VolumeSize":NaN}}]'),
        ('int-infinite', '[{"DeviceName":"a","Ebs":{"VolumeSize":1e400}}]'),
        ('bool-as-string', '[{"DeviceName":"a","Ebs":{"Encrypted":"yes"}}]'),
    ]
    cases = [
        Case(
            f'input/values/nested/shorthand/{name}',
            (*BDM, '--block-device-mappings', token),
            expect,
            want=(
                {'BlockDeviceMappings.0.Ebs.VolumeSize': 10}
                if expect == 'accept'
                else {}
            ),
        )
        for name, token, expect in shorthand
    ]
    cases += [
        Case(
            f'input/values/nested/json/{name}',
            (*BDM, '--block-device-mappings', token),
            'reject',
        )
        for name, token in json_values
    ]
    return cases


def _shorthand_cases() -> list[Case]:
    reject = [
        ('empty', ''),
        ('blank', '   '),
        ('commas', ',,=,'),
        ('unknown-key', 'Name=a,Bogus=1'),
        ('case-variant-key', 'name=a'),
        ('unterminated-quote', 'Name="unterminated'),
        ('duplicate-key', 'Name=a,Name=b'),
        ('deep-nesting', 'Name=' + '{Name=' * 3000),
        ('unbalanced-list', 'Name=a,Values=[b'),
    ]
    accept = [
        (
            'unicode-value',
            'Name=\u65e5\u672c,Values=x',
            'Name',
            '\u65e5\u672c',
        ),
        ('quoted-comma', "Name='a,b',Values=x", 'Name', 'a,b'),
        ('escaped-quote', 'Name="a\\"b",Values=x', 'Name', 'a"b'),
        ('space-in-value', 'Name=a b,Values=x', 'Name', 'a b'),
        ('equals-in-value', 'Name=a=b,Values=x', 'Name', 'a=b'),
        ('list-values', 'Name=n,Values=a,b', 'Values', ['a', 'b']),
    ]
    cases = [
        Case(f'input/values/shorthand/{name}', (*FILTERS, token), 'reject')
        for name, token in reject
    ]
    cases += [
        Case(
            f'input/values/shorthand/{name}',
            (*FILTERS, token),
            'accept',
            want={f'Filters.0.{member}': value},
        )
        for name, token, member, value in accept
    ]
    cases += [
        Case(
            'input/values/shorthand/map-duplicate-key',
            (*TAGS, 'a=b,a=c'),
            'reject',
        ),
        Case(
            'input/values/shorthand/map-value-with-brackets',
            (*TAGS, 'a=[x]'),
            'either',
        ),
    ]
    return cases


def _json_cases() -> list[Case]:
    deep = '[' * 100_000 + ']' * 100_000
    reject = [
        ('truncated', (*FILTERS, '[{')),
        ('deep-nesting', (*FILTERS, 'file://deep.json')),
        ('lone-surrogate', (*FILTERS, '[{"Name":"\\ud800","Values":["x"]}]')),
        ('list-for-map', (*TAGS, '["a"]')),
        ('number-for-map-value', (*TAGS, '{"a":1}')),
        ('nan-literal-for-string', (*TAGS, '{"a":NaN}')),
        ('top-level-null-map', (*TAGS, 'null')),
        ('trailing-garbage', (*FILTERS, '[{"Name":"a"}] x')),
    ]
    cases = [
        Case(
            f'input/values/json/{name}',
            argv,
            'reject',
            files={'work/deep.json': deep} if name == 'deep-nesting' else {},
        )
        for name, argv in reject
    ]
    cases += [
        Case(
            'input/values/json/duplicate-keys-last-wins',
            (*FILTERS, '[{"Name":"a","Name":"b"}]'),
            'accept',
            want={'Filters.0.Name': 'b'},
        ),
        Case(
            'input/values/json/bom-prefixed-file',
            (*FILTERS, 'file://bom.json'),
            'either',
            files={'work/bom.json': b'\xef\xbb\xbf[{"Name":"a"}]'},
        ),
        Case(
            'input/values/json/leading-whitespace',
            (*FILTERS, '  \n [{"Name":"a"}]'),
            'accept',
            want={'Filters.0.Name': 'a'},
        ),
        Case(
            'input/values/json/large-document',
            (*FILTERS, 'file://large.json'),
            'sent',
            files={
                'work/large.json': '[{"Name":"n","Values":["'
                + 'v' * (4 << 20)
                + '"]}]'
            },
        ),
    ]
    return cases


def _blob_cases() -> list[Case]:
    reject = [
        ('invalid-chars', '!!!'),
        ('missing-padding', 'aGVsbG8'),
        ('url-safe-alphabet', 'aGVsbG8_'),
        ('embedded-invalid', 'aGVs!bG8='),
        ('fileb-missing', 'fileb:///nonexistent/adv'),
        ('fileb-directory', 'fileb://.'),
    ]
    cases = [
        Case(f'input/values/blob/{name}', (*ENCRYPT, token), 'reject')
        for name, token in reject
    ]
    cases += [
        Case(
            'input/values/blob/empty',
            (*ENCRYPT, ''),
            'either',
        ),
        Case(
            'input/values/blob/fileb-empty-file',
            (*ENCRYPT, 'fileb://empty.bin'),
            'either',
            files={'work/empty.bin': b''},
        ),
        Case(
            'input/values/blob/fileb-raw-bytes',
            (*ENCRYPT, 'fileb://raw.bin'),
            'accept',
            files={'work/raw.bin': b'\x00\xffraw'},
            want={'Plaintext': b'\x00\xffraw'},
        ),
        Case(
            'input/values/blob/config-raw-format',
            (*ENCRYPT, 'aGVsbG8='),
            'accept',
            config='[default]\ncli_binary_format = raw-in-base64-out\n',
            want={'Plaintext': b'aGVsbG8='},
        ),
        Case(
            'input/values/blob/flag-beats-config',
            (*ENCRYPT, 'aGVsbG8=', '--cli-binary-format', 'base64'),
            'accept',
            config='[default]\ncli_binary_format = raw-in-base64-out\n',
            want={'Plaintext': b'hello'},
        ),
        Case(
            'input/values/blob/config-bogus-format',
            (*ENCRYPT, 'aGVsbG8='),
            'local',
            config='[default]\ncli_binary_format = bogus\n',
        ),
        Case(
            'input/values/blob/streaming-directory',
            (
                's3api',
                'put-object',
                '--bucket',
                'adv-bucket',
                '--key',
                'k',
                '--body',
                '{work}',
            ),
            'reject',
        ),
        Case(
            'input/values/blob/streaming-tilde',
            (
                's3api',
                'put-object',
                '--bucket',
                'adv-bucket',
                '--key',
                'k',
                '--body',
                '~/body.bin',
            ),
            'either',
            files={'home/body.bin': b'body'},
        ),
    ]
    return cases


def _paramfile_cases() -> list[Case]:
    return [
        Case(
            'input/values/paramfile/missing',
            (*IDS, 'file:///nonexistent'),
            'reject',
        ),
        Case(
            'input/values/paramfile/directory',
            (*IDS, 'file://{work}'),
            'reject',
        ),
        Case(
            'input/values/paramfile/non-utf8',
            (*IDS, 'file://bad.txt'),
            'reject',
            files={'work/bad.txt': b'\xff\xfe\xfa'},
        ),
        Case(
            'input/values/paramfile/tilde',
            (*ROLE, 'file://~/role.txt'),
            'accept',
            files={'home/role.txt': 'role-tilde'},
            want={'RoleName': 'role-tilde'},
        ),
        Case(
            'input/values/paramfile/env-var',
            (*ROLE, 'file://$HOME/role.txt'),
            'accept',
            files={'home/role.txt': 'role-envvar'},
            want={'RoleName': 'role-envvar'},
        ),
        Case(
            'input/values/paramfile/relative',
            (*ROLE, 'file://role.txt'),
            'accept',
            files={'work/role.txt': 'role-relative'},
            want={'RoleName': 'role-relative'},
        ),
        Case(
            # A plain-text file for a list of strings must be one
            # element (or rejected), never one element per character.
            'input/values/paramfile/list-plain-text-not-split',
            (*IDS, 'file://ids.txt'),
            'accept',
            files={'work/ids.txt': 'i-0123456789abcdef0'},
            want={'InstanceIds.0': 'i-0123456789abcdef0'},
        ),
        Case(
            'input/values/paramfile/list-json-file',
            (*IDS, 'file://ids.json'),
            'accept',
            files={'work/ids.json': '["i-1", "i-2"]'},
            want={'InstanceIds.0': 'i-1', 'InstanceIds.1': 'i-2'},
        ),
        Case(
            'input/values/paramfile/uppercase-prefix-literal',
            (*IDS, 'FILE://ids.txt'),
            'accept',
            files={'work/ids.txt': 'i-x'},
            want={'InstanceIds.0': 'FILE://ids.txt'},
        ),
        Case(
            'input/values/paramfile/http-literal-not-fetched',
            (*IDS, 'http://example.invalid/x'),
            'accept',
            want={'InstanceIds.0': 'http://example.invalid/x'},
        ),
        Case(
            'input/values/paramfile/https-literal-not-fetched',
            ('ec2', 'describe-images', '--owners', 'https://example.invalid'),
            'accept',
            want={'Owners.0': 'https://example.invalid'},
        ),
        Case(
            'input/values/paramfile/multi-element-list-literal',
            (*IDS, 'file://ids.txt', 'i-2'),
            'accept',
            files={'work/ids.txt': 'i-file'},
            want={'InstanceIds.0': 'file://ids.txt', 'InstanceIds.1': 'i-2'},
        ),
        Case(
            'input/values/paramfile/fileb-for-text',
            (*IDS, 'fileb://ids.txt'),
            'either',
            files={'work/ids.txt': 'i-fileb'},
        ),
        Case(
            'input/values/paramfile/dev-stdin',
            (*ROLE, 'file:///dev/stdin'),
            'accept',
            stdin=b'role-stdin',
            want={'RoleName': 'role-stdin'},
        ),
        Case(
            'input/values/paramfile/dev-stdin-empty',
            (*IDS, 'file:///dev/stdin'),
            'either',
        ),
        Case(
            'input/values/paramfile/encoding-bogus',
            (*IDS, 'file://ids.txt'),
            'reject',
            env={'AWS_CLI_FILE_ENCODING': 'bogus'},
            files={'work/ids.txt': 'i-x'},
        ),
        Case(
            'input/values/paramfile/encoding-utf16',
            (*ROLE, 'file://role16.txt'),
            'accept',
            env={'AWS_CLI_FILE_ENCODING': 'utf-16'},
            files={'work/role16.txt': 'role-utf16'.encode('utf-16')},
            want={'RoleName': 'role-utf16'},
        ),
        Case(
            'input/values/paramfile/argv-surrogate',
            (*IDS, 'bad\udcff'),
            'reject',
        ),
    ]


CASES = (
    _scalar_cases()
    + _nested_cases()
    + _shorthand_cases()
    + _json_cases()
    + _blob_cases()
    + _paramfile_cases()
)


@pytest.mark.parametrize('case', inputlib.case_params(CASES))
def test_value(case, adv_run):
    inputlib.run_case(adv_run, case)
