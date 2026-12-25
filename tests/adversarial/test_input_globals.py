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
"""Global options, endpoint resolution and argv shape.

* Global options (dimension 9): malformed values must be rejected before
  any request; flag beats environment beats config.
* Endpoint resolution (critique 15): partitions (aws, aws-cn,
  aws-us-gov, aws-iso, aws-iso-b, aws-iso-e, aws-eusc), FIPS x dualstack,
  legacy pseudo-regions, ``AWS_ENDPOINT_URL`` / ``AWS_ENDPOINT_URL_<SVC>``
  / config ``endpoint_url`` / ``services`` sections with path prefixes,
  S3 addressing style and access point ARNs, and host-prefix label
  injection.  The oracle is the Host header, path and SigV4 scope,
  written by hand from the partition data.
* Argv shape and encoding (dimension 11).
"""

from __future__ import annotations

import pytest

from tests.adversarial import inputlib
from tests.adversarial.harness import faults
from tests.adversarial.inputlib import HELP_EXECS, Case

pytestmark = [pytest.mark.adv_input]

STS = ('sts', 'get-caller-identity')
DDB = ('dynamodb', 'list-tables')
DI = ('ec2', 'describe-instances')
SESSION_TOKEN = 'advSessionTokenSentinel0123456789abcdef'


def _global_cases() -> list[Case]:
    reject = [
        ('region-space', (*DDB, '--region', 'us east!1')),
        ('region-empty', (*DDB, '--region', '')),
        ('endpoint-not-a-url', (*DDB, '--endpoint-url', 'not a url')),
        ('endpoint-bad-ipv6', (*DDB, '--endpoint-url', 'http://[::1')),
        ('endpoint-ftp-scheme', (*DDB, '--endpoint-url', 'ftp://x')),
        ('query-syntax', (*DDB, '--query', '[[[')),
        ('output-bogus', (*DDB, '--output', 'xml')),
        ('color-bogus', (*DDB, '--color', 'sometimes')),
        ('binary-format-bogus', (*DDB, '--cli-binary-format', 'hex')),
        ('error-format-bogus', (*DDB, '--cli-error-format', 'xml')),
        ('read-timeout-alpha', (*DDB, '--cli-read-timeout', 'abc')),
        ('read-timeout-exponent', (*DDB, '--cli-read-timeout', '1e9')),
        ('read-timeout-negative', (*DDB, '--cli-read-timeout', '-5')),
        ('connect-timeout-alpha', (*DDB, '--cli-connect-timeout', 'x')),
        ('ambiguous-abbreviation', (*DI, '--max', '5')),
        ('unknown-command', ('nosuchcommand',)),
        ('no-command', ()),
        ('service-only', ('ec2',)),
        ('empty-positional', (*DI, '')),
        ('dash-positional', (*DI, '-')),
        ('unknown-option', (*DI, '--max-resultz', '5')),
    ]
    cases = [
        Case(f'input/globals/{name}', argv, 'reject') for name, argv in reject
    ]
    local = [
        ('profile-missing', (*STS, '--profile', 'nope')),
        (
            'profile-env-missing',
            STS,
            {'AWS_PROFILE': 'nope'},
        ),
    ]
    cases += [
        Case(
            f'input/globals/{entry[0]}',
            entry[1],
            'local',
            env=entry[2] if len(entry) > 2 else {},
        )
        for entry in local
    ]
    cases += [
        Case(
            'input/globals/query-runtime-error',
            (*DDB, '--query', 'abs(TableNames)'),
            'sent',
        ),
        Case(
            'input/globals/read-timeout-zero',
            (*DDB, '--cli-read-timeout', '0'),
            'accept',
        ),
        Case(
            'input/globals/no-verify-ssl-and-ca-bundle',
            (*DDB, '--no-verify-ssl', '--ca-bundle', '/nonexistent/ca.pem'),
            'either',
        ),
        Case(
            'input/globals/no-sign-request',
            (*DDB, '--no-sign-request'),
            'accept',
            absent_headers=('authorization', 'x-amz-security-token'),
        ),
        Case(
            'input/globals/debug-session-token-redacted',
            (*DDB, '--debug'),
            'accept',
            env={'AWS_SESSION_TOKEN': SESSION_TOKEN},
            secrets=(SESSION_TOKEN,),
            note='the session token is a credential; --debug output '
            'must not echo it',
        ),
        Case(
            'input/globals/duplicate-region-last-wins',
            (*DDB, '--region', 'us-west-2', '--region', 'eu-west-1'),
            'accept',
            host='dynamodb.eu-west-1.amazonaws.com',
        ),
        Case(
            'input/globals/before-service',
            ('--region', 'eu-west-1', '--output', 'json', *DDB),
            'accept',
            host='dynamodb.eu-west-1.amazonaws.com',
        ),
        Case(
            'input/globals/abbreviated-region',
            (*DDB, '--reg', 'eu-west-1'),
            'accept',
            host='dynamodb.eu-west-1.amazonaws.com',
        ),
        Case(
            'input/globals/flag-beats-env-region',
            (*DDB, '--region', 'eu-west-1'),
            'accept',
            env={
                'AWS_DEFAULT_REGION': 'ap-south-1',
                'AWS_REGION': 'sa-east-1',
            },
            host='dynamodb.eu-west-1.amazonaws.com',
        ),
        Case(
            'input/globals/env-beats-config-region',
            DDB,
            'accept',
            env={'AWS_DEFAULT_REGION': 'ap-south-1'},
            config='[default]\nregion = eu-north-1\n',
            host='dynamodb.ap-south-1.amazonaws.com',
        ),
        Case(
            'input/globals/aws-region-beats-default-region',
            DDB,
            'accept',
            env={
                'AWS_DEFAULT_REGION': 'ap-south-1',
                'AWS_REGION': 'sa-east-1',
            },
            host='dynamodb.sa-east-1.amazonaws.com',
        ),
        Case(
            'input/globals/version-after-operation',
            (*DI, '--version'),
            'local',
            rc=0,
            json_stdout=False,
        ),
        Case(
            'input/globals/help-flag-after-operation',
            (*DI, '--help'),
            'local',
            env={'MANPAGER': 'cat'},
            allow_execs=HELP_EXECS,
            json_stdout=False,
        ),
    ]
    return cases


def _endpoint_cases() -> list[Case]:
    partitions = [
        ('aws', 'eu-west-1', 'sts.eu-west-1.amazonaws.com'),
        ('aws-cn', 'cn-north-1', 'sts.cn-north-1.amazonaws.com.cn'),
        ('aws-us-gov', 'us-gov-west-1', 'sts.us-gov-west-1.amazonaws.com'),
        ('aws-iso', 'us-iso-east-1', 'sts.us-iso-east-1.c2s.ic.gov'),
        ('aws-iso-b', 'us-isob-east-1', 'sts.us-isob-east-1.sc2s.sgov.gov'),
        ('aws-iso-e', 'eu-isoe-west-1', 'sts.eu-isoe-west-1.cloud.adc-e.uk'),
        ('aws-eusc', 'eusc-de-east-1', 'sts.eusc-de-east-1.amazonaws.eu'),
    ]
    cases = [
        Case(
            f'input/endpoint/partition/{partition}',
            (*STS, '--region', region),
            'accept',
            host=host,
            scope=f'{region}/sts',
        )
        for partition, region, host in partitions
    ]
    fips = {'AWS_USE_FIPS_ENDPOINT': 'true'}
    dual = {'AWS_USE_DUALSTACK_ENDPOINT': 'true'}
    cases += [
        Case(
            'input/endpoint/fips',
            DDB,
            'accept',
            env=fips,
            host='dynamodb-fips.us-east-1.amazonaws.com',
            scope='us-east-1/dynamodb',
        ),
        Case(
            'input/endpoint/dualstack',
            ('ec2', 'describe-regions'),
            'accept',
            env=dual,
            host='ec2.us-east-1.api.aws',
        ),
        Case(
            'input/endpoint/fips-dualstack',
            STS,
            'accept',
            env={**fips, **dual},
            host='sts-fips.us-east-1.api.aws',
        ),
        Case(
            'input/endpoint/dualstack-cn',
            (*DDB, '--region', 'cn-north-1'),
            'accept',
            env=dual,
            host='dynamodb.cn-north-1.api.amazonwebservices.com.cn',
        ),
        Case(
            'input/endpoint/fips-config',
            DDB,
            'accept',
            config='[default]\nuse_fips_endpoint = true\n',
            host='dynamodb-fips.us-east-1.amazonaws.com',
        ),
        Case(
            'input/endpoint/fips-bogus-boolean',
            DDB,
            'either',
            env={'AWS_USE_FIPS_ENDPOINT': 'maybe'},
        ),
        Case(
            'input/endpoint/pseudo-region-fips',
            (*DDB, '--region', 'fips-us-east-1'),
            'accept',
            host='dynamodb-fips.us-east-1.amazonaws.com',
        ),
        Case(
            'input/endpoint/pseudo-region-aws-global',
            ('s3api', 'list-buckets', '--region', 'aws-global'),
            'accept',
            host='s3.amazonaws.com',
            scope='us-east-1/s3',
        ),
        Case(
            'input/endpoint/region-uppercase',
            (*DDB, '--region', 'US-EAST-1'),
            'either',
        ),
        Case(
            'input/endpoint/service-env-path-prefix',
            DDB,
            'accept',
            env={'AWS_ENDPOINT_URL_DYNAMODB': 'https://ddb.example.test/p/'},
            host='ddb.example.test',
            path='/p/',
            scope='us-east-1/dynamodb',
        ),
        Case(
            'input/endpoint/service-env-rest-path-prefix',
            ('lambda', 'get-function', '--function-name', 'f'),
            'sent',
            env={'AWS_ENDPOINT_URL_LAMBDA': 'https://fn.example.test/base'},
            host='fn.example.test',
            path='/base/2015-03-31/functions/f',
            undecodable_ok=True,
        ),
        Case(
            'input/endpoint/service-env-beats-global-env',
            DDB,
            'accept',
            env={
                'AWS_ENDPOINT_URL': 'https://global.example.test',
                'AWS_ENDPOINT_URL_DYNAMODB': 'https://ddb.example.test',
            },
            host='ddb.example.test',
        ),
        Case(
            'input/endpoint/global-env',
            STS,
            'accept',
            env={'AWS_ENDPOINT_URL': 'https://global.example.test'},
            host='global.example.test',
        ),
        Case(
            'input/endpoint/flag-beats-env',
            (*DDB, '--endpoint-url', 'https://flag.example.test'),
            'accept',
            env={'AWS_ENDPOINT_URL_DYNAMODB': 'https://ddb.example.test'},
            host='flag.example.test',
        ),
        Case(
            'input/endpoint/ignore-configured',
            DDB,
            'accept',
            env={
                'AWS_ENDPOINT_URL_DYNAMODB': 'https://ddb.example.test',
                'AWS_IGNORE_CONFIGURED_ENDPOINT_URLS': 'true',
            },
            host='dynamodb.us-east-1.amazonaws.com',
        ),
        Case(
            'input/endpoint/config-endpoint-url',
            DDB,
            'accept',
            config='[default]\nendpoint_url = https://cfg.example.test\n',
            host='cfg.example.test',
        ),
        Case(
            'input/endpoint/config-services-section',
            DDB,
            'accept',
            config=(
                '[default]\nservices = s\n[services s]\n'
                'dynamodb =\n  endpoint_url = https://svc.example.test/p\n'
            ),
            host='svc.example.test',
            path='/p',
        ),
        Case(
            'input/endpoint/config-services-missing-section',
            DDB,
            'either',
            config='[default]\nservices = nope\n',
        ),
        Case(
            'input/endpoint/env-not-a-url',
            DDB,
            'local',
            env={'AWS_ENDPOINT_URL_DYNAMODB': 'notaurl'},
        ),
        Case(
            'input/endpoint/s3-path-style',
            ('s3api', 'head-object', '--bucket', 'adv-bucket', '--key', 'k'),
            'accept',
            config='[default]\ns3 =\n  addressing_style = path\n',
            host='s3.us-east-1.amazonaws.com',
            path='/adv-bucket/k',
        ),
        Case(
            'input/endpoint/s3-dotted-bucket-path-style',
            ('s3api', 'head-object', '--bucket', 'a.b.c', '--key', 'k'),
            'accept',
            host='s3.us-east-1.amazonaws.com',
            path='/a.b.c/k',
        ),
        Case(
            'input/endpoint/s3-access-point-arn',
            (
                's3api',
                'head-object',
                '--bucket',
                'arn:aws:s3:us-east-1:123456789012:accesspoint/ap',
                '--key',
                'k',
            ),
            'accept',
            host='ap-123456789012.s3-accesspoint.us-east-1.amazonaws.com',
            path='/k',
        ),
        Case(
            'input/endpoint/s3-arn-region-mismatch',
            (
                's3api',
                'head-object',
                '--bucket',
                'arn:aws:s3:eu-west-1:123456789012:accesspoint/ap',
                '--key',
                'k',
            ),
            'either',
        ),
        Case(
            'input/endpoint/s3-bucket-invalid-name',
            ('s3api', 'head-object', '--bucket', 'a/b', '--key', 'k'),
            'reject',
        ),
        Case(
            'input/endpoint/host-label-injection',
            ('s3control', 'list-access-points', '--account-id', 'a.evil'),
            'reject',
        ),
        Case(
            'input/endpoint/host-label-valid',
            (
                's3control',
                'list-access-points',
                '--account-id',
                '123456789012',
            ),
            'accept',
            host='123456789012.s3-control.us-east-1.amazonaws.com',
        ),
    ]
    return cases


def _argv_cases() -> list[Case]:
    long_value = 'v' * 5000
    many = tuple(f'i-{n:08x}' for n in range(20_000))
    return [
        Case(
            'input/argv/equals-form',
            (*DI, '--max-results=6'),
            'accept',
            want={'MaxResults': 6},
        ),
        Case(
            'input/argv/abbreviated-option',
            (*DI, '--max-res', '6'),
            'accept',
            want={'MaxResults': 6},
        ),
        Case(
            'input/argv/duplicate-last-wins',
            (*DI, '--max-results', '5', '--max-results', '6'),
            'accept',
            want={'MaxResults': 6},
        ),
        Case(
            'input/argv/flag-and-negation-last-wins',
            (*DI, '--dry-run', '--no-dry-run'),
            'accept',
            want={'DryRun': False},
        ),
        Case(
            'input/argv/double-dash',
            (*DI, '--', '--max-results', '5'),
            'either',
        ),
        Case(
            'input/argv/twenty-thousand-list-items',
            (*DI, '--instance-ids', *many),
            'sent',
            want={'InstanceIds.19999': many[-1]},
        ),
        Case(
            'input/argv/long-value',
            ('iam', 'get-role', '--role-name', long_value),
            'sent',
            want={'RoleName': long_value},
        ),
        Case(
            'input/argv/zero-width-and-rtl',
            ('iam', 'get-role', '--role-name', 'a\u200bb\u202ec\u0301'),
            'accept',
            want={'RoleName': 'a\u200bb\u202ec\u0301'},
        ),
        Case(
            'input/argv/non-ascii-under-c-locale',
            ('iam', 'get-role', '--role-name', '\u00fcber'),
            'either',
            env={'LC_ALL': 'C', 'LANG': 'C'},
        ),
        Case(
            'input/argv/non-utf8-under-c-locale',
            ('iam', 'get-role', '--role-name', 'r\udcff'),
            'reject',
            env={'LC_ALL': 'C', 'LANG': 'C'},
        ),
        Case(
            'input/argv/help-extra-positional',
            ('ec2', 'describe-instances', 'help', 'extra'),
            'local',
            env={'MANPAGER': 'cat'},
            allow_execs=HELP_EXECS,
            json_stdout=False,
        ),
        Case(
            'input/argv/version-first',
            ('--version', 'ec2'),
            'local',
            rc=0,
        ),
    ]


CASES = _global_cases() + _endpoint_cases() + _argv_cases()


@pytest.mark.parametrize('case', inputlib.case_params(CASES))
def test_case(case, adv_run):
    inputlib.run_case(adv_run, case)


@pytest.mark.adv_signature('input/globals/ca-bundle-missing')
def test_ca_bundle_missing(adv_run):
    """A missing --ca-bundle fails cleanly, before or at connect.

    Runs direct (no proxy) against a refusing loopback port: through the
    intercept proxy the CLI aborts the TLS handshake, which the runner
    cannot survive today (harness gap, see the suite report).
    """
    with faults.refusing_port() as port:
        result = inputlib.run(
            adv_run,
            [
                *STS,
                '--ca-bundle',
                '/nonexistent/ca.pem',
                '--endpoint-url',
                f'https://127.0.0.1:{port}',
            ],
            proxy=False,
        )
    inputlib.verdict(result, max_requests=0, rc={253, 255})
