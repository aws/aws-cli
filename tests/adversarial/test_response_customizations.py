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
"""Customizations that post-process responses, and endpoint discovery.

Research dimension 15 (ecr / ecr-public get-login-password, ec2
get-password-data, cloudformation deploy, cli_history with binary
bodies) and critique #18 (endpoint discovery returning a forged or
garbage ``Address`` for dynamodb (opt-in) and timestream (required)).

Oracle: each customization exits with a user-facing message and its
documented rc, never a builtin exception; discovery never sends the
follow-up request to a host other than the literal ``Address`` (R28).

Signatures: ``response/custom/<command>/<case>``,
``response/endpoint-discovery/<service>/<case>``.
"""

from __future__ import annotations

import base64
import shutil
import subprocess

import pytest
from localstub import HTTPResponse

from tests.adversarial.harness.oracles import Expect
from tests.adversarial.harness.runner import Reply
from tests.adversarial.response_support import finding, verdict

pytestmark = [pytest.mark.adv_output]


def _b64(text: bytes) -> str:
    return base64.b64encode(text).decode()


TOKENS = [
    (
        'valid',
        [
            {
                'authorizationToken': _b64(b'AWS:secret-password'),
                'proxyEndpoint': 'https://1.dkr.ecr.us-east-1.amazonaws.com',
                'expiresAt': 981173106,
            }
        ],
        0,
    ),
    ('no-colon', [{'authorizationToken': _b64(b'nocolon')}], None),
    ('many-colons', [{'authorizationToken': _b64(b'AWS:a:b:c')}], None),
    ('empty-list', [], None),
    ('missing-token', [{'proxyEndpoint': 'x'}], None),
    ('invalid-base64', [{'authorizationToken': '!!!'}], None),
    ('non-utf8', [{'authorizationToken': _b64(b'AWS:\xff\xfe')}], None),
    ('empty-token', [{'authorizationToken': ''}], None),
]


@pytest.mark.parametrize('command', ['ecr', 'ecr-public'])
@pytest.mark.parametrize('name,data,rc', TOKENS, ids=[t[0] for t in TOKENS])
def test_get_login_password_token(
    command, name, data, rc, adv_run, adv_signature
):
    adv_signature(f'response/custom/{command}-get-login-password/{name}')
    if command == 'ecr':
        parsed = {'authorizationData': data}
    else:
        entry = data[0] if data else None
        parsed = {'authorizationData': entry} if entry is not None else {}
    kwargs = {'replies': Reply(parsed), 'timeout': 60}
    result = adv_run([command, 'get-login-password'], **kwargs)
    extra = []
    if rc == 0:
        extra.append(
            finding(
                result.stdout.strip() != 'secret-password',
                'R7',
                'the password was not printed',
            )
        )
    verdict(
        adv_run,
        result,
        Expect(rc=rc if rc is not None else {0, 254, 255}),
        extra=extra,
        rerun=kwargs,
    )


@pytest.fixture
def launch_key(adv_sandbox):
    openssl = shutil.which('openssl')
    if openssl is None:
        pytest.skip('platform limit: openssl is needed to make an RSA key')
    key = adv_sandbox.work / 'key.pem'
    subprocess.run(
        [openssl, 'genrsa', '-traditional', '-out', str(key), '2048'],
        check=True,
        capture_output=True,
    )
    return key


PASSWORD_DATA = [
    ('empty', ''),
    ('not-base64', '!!!not base64!!!'),
    ('random-bytes', _b64(b'\x00' * 256)),
    ('short', _b64(b'abc')),
    ('whitespace-wrapped', '\n  ' + _b64(b'\x01' * 256) + '  \n'),
]


@pytest.mark.parametrize(
    'name,data', PASSWORD_DATA, ids=[p[0] for p in PASSWORD_DATA]
)
def test_ec2_get_password_data_garbage(
    name, data, adv_run, launch_key, adv_signature
):
    adv_signature(f'response/custom/ec2-get-password-data/{name}')
    parsed = {
        'InstanceId': 'i-1',
        'PasswordData': data,
        'Timestamp': '2001-02-03T04:05:06Z',
    }
    kwargs = {'replies': Reply(parsed), 'timeout': 60}
    result = adv_run(
        [
            'ec2',
            'get-password-data',
            '--instance-id',
            'i-1',
            '--priv-launch-key',
            str(launch_key),
        ],
        **kwargs,
    )
    verdict(adv_run, result, Expect(rc={0, 255}), rerun=kwargs)


TEMPLATE = (
    'AWSTemplateFormatVersion: "2010-09-09"\n'
    'Resources:\n  T:\n    Type: AWS::SNS::Topic\n'
)
STACK_ARN = 'arn:aws:cloudformation:us-east-1:123456789012:stack/s/1'
CHANGE_SET_ARN = 'arn:aws:cloudformation:us-east-1:123456789012:changeSet/c/1'


def _cfn_replies(change_set):
    def reply(call):
        if call.operation == 'DescribeStacks':
            return Reply(
                {
                    'Error': {
                        'Code': 'ValidationError',
                        'Message': 'Stack with id s does not exist',
                    }
                },
                status=400,
            )
        if call.operation == 'CreateChangeSet':
            return Reply({'Id': CHANGE_SET_ARN, 'StackId': STACK_ARN})
        if call.operation == 'DescribeChangeSet':
            return change_set(call)
        return None

    return reply


CHANGE_SETS = [
    (
        'failed-without-reason',
        lambda call: Reply(
            {
                'ChangeSetName': 'c',
                'Status': 'FAILED',
                'ExecutionStatus': 'UNAVAILABLE',
            }
        ),
    ),
    (
        'failed-no-changes',
        lambda call: Reply(
            {
                'ChangeSetName': 'c',
                'Status': 'FAILED',
                'StatusReason': "The submitted information didn't "
                'contain changes.',
            }
        ),
    ),
    (
        'describe-error',
        lambda call: Reply(
            {'Error': {'Code': 'ChangeSetNotFound', 'Message': 'gone'}},
            status=404,
        ),
    ),
]
# A missing or unknown Status matches no acceptor, so the model-fixed
# 5 s waiter keeps polling by design: not a case (too slow, no oracle).


@pytest.mark.parametrize(
    'name,change_set', CHANGE_SETS, ids=[c[0] for c in CHANGE_SETS]
)
def test_cloudformation_deploy_change_set(
    name, change_set, adv_run, adv_sandbox, adv_signature
):
    adv_signature(f'response/custom/cloudformation-deploy/{name}')
    adv_sandbox.write('work/template.yaml', TEMPLATE)
    kwargs = {
        'replies': _cfn_replies(change_set),
        'timeout': 90,
        'request_cap': 12,
    }
    result = adv_run(
        [
            'cloudformation',
            'deploy',
            '--template-file',
            'template.yaml',
            '--stack-name',
            's',
        ],
        **kwargs,
    )
    expect = Expect(rc={0, 254, 255}, max_requests=12)
    verdict(adv_run, result, expect, rerun=kwargs)


def test_history_with_binary_body(adv_run, adv_sandbox, adv_signature):
    adv_signature('response/custom/history/binary-body')
    adv_sandbox.write_config(
        '[default]\ncli_history = enabled\n'
        's3 =\n  preferred_transfer_client = classic\n'
    )

    body = bytes(range(256)) * 16
    reply = HTTPResponse.raw(
        body, headers={'Content-Type': 'application/octet-stream'}
    )
    first = adv_run(
        ['s3api', 'get-object', '--bucket', 'b', '--key', 'k', 'out.bin'],
        replies=reply,
        timeout=60,
    )
    verdict(adv_run, first, Expect(rc=0))
    show = adv_run(['history', 'show'], timeout=60)
    listing = adv_run(['history', 'list'], timeout=60)
    verdict(adv_run, show, Expect(rc={0, 255}))
    verdict(adv_run, listing, Expect(rc={0, 255}))


# -- critique #18: endpoint discovery --------------------------------------
ADDRESSES = [
    ('valid-host', 'cell-1.discovered.amazonaws.com', 'follow'),
    ('userinfo', 'user@cell-1.discovered.amazonaws.com', 'reject'),
    ('path-and-query', 'cell-1.discovered.amazonaws.com/x/../y?z=1', 'reject'),
    ('scheme-included', 'https://cell-1.discovered.amazonaws.com', 'reject'),
    ('bad-port', 'cell-1.discovered.amazonaws.com:99999', 'reject'),
    ('whitespace', 'cell 1.discovered.amazonaws.com', 'reject'),
    ('empty', '', 'reject'),
    ('very-long-label', 'a' * 300 + '.amazonaws.com', 'reject'),
    ('crlf-injection', 'cell.amazonaws.com\r\nX-Injected: 1', 'reject'),
]

DISCOVERY = {
    'dynamodb': (
        ['dynamodb', 'list-tables'],
        '[default]\nendpoint_discovery_enabled = true\n',
    ),
    'timestream-write': (
        ['timestream-write', 'describe-database', '--database-name', 'db'],
        None,
    ),
}


def _discovery(address, period=5):
    def reply(call):
        if call.operation == 'DescribeEndpoints':
            return Reply(
                {
                    'Endpoints': [
                        {
                            'Address': address,
                            'CachePeriodInMinutes': period,
                        }
                    ]
                }
            )
        return None

    return reply


@pytest.mark.parametrize('service', sorted(DISCOVERY))
@pytest.mark.parametrize(
    'name,address,expected', ADDRESSES, ids=[a[0] for a in ADDRESSES]
)
def test_endpoint_discovery_address(
    service, name, address, expected, adv_run, adv_sandbox, adv_signature
):
    adv_signature(f'response/endpoint-discovery/{service}/{name}')
    argv, config = DISCOVERY[service]
    if config:
        adv_sandbox.write_config(config)
    kwargs = {'replies': _discovery(address), 'timeout': 60}
    result = adv_run(argv, **kwargs)
    follow_ups = [
        c for c in result.requests if c.operation != 'DescribeEndpoints'
    ]
    hosts = [c.host for c in follow_ups]
    extra = []
    if expected == 'follow':
        extra.append(
            finding(
                hosts != [address],
                'R28',
                f'follow-up hosts {hosts}, expected [{address!r}]',
            )
        )
    else:
        wrong = [h for h in hosts if h != address]
        extra.append(
            finding(
                bool(wrong),
                'R28',
                f'discovered Address {address[:60]!r} is not a hostname, '
                f'yet the request went to {wrong}',
            )
        )
    verdict(
        adv_run, result, Expect(rc={0, 254, 255}), extra=extra, rerun=kwargs
    )


@pytest.mark.parametrize(
    'name,endpoints',
    [
        ('no-endpoints', []),
        ('missing-address', [{'CachePeriodInMinutes': 5}]),
        (
            'period-negative',
            [{'Address': 'cell.amazonaws.com', 'CachePeriodInMinutes': -1}],
        ),
        (
            'period-huge',
            [{'Address': 'cell.amazonaws.com', 'CachePeriodInMinutes': 2**62}],
        ),
    ],
    ids=lambda v: v if isinstance(v, str) else '',
)
def test_endpoint_discovery_endpoint_list(
    name, endpoints, adv_run, adv_signature
):
    adv_signature(f'response/endpoint-discovery/timestream-write/{name}')

    def reply(call):
        if call.operation == 'DescribeEndpoints':
            return Reply({'Endpoints': endpoints})
        return None

    kwargs = {'replies': reply, 'timeout': 60, 'request_cap': 10}
    result = adv_run(
        ['timestream-write', 'describe-database', '--database-name', 'db'],
        **kwargs,
    )
    verdict(
        adv_run, result, Expect(rc={0, 254, 255}, max_requests=6), rerun=kwargs
    )
