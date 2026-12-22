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
"""Hand-written golden wire expectations (critique P0.3).

The sweep's round-trip check decodes the request with the same botocore
models the CLI serialized it with, so a serializer that agrees with
itself passes.  The cases here pin what the *service* expects, written
by hand from the protocol specifications (awsQuery, ec2Query, awsJson,
restJson, restXml, rpcv2Cbor) and decoded without the models: form
bodies with ``urllib.parse``, JSON with ``json``, XML with ElementTree
and CBOR with the small independent decoder in inputlib.

Each protocol is covered for its value types and serialization
locations, including input canonicalization: values the CLI accepts in
a lenient spelling (padded or underscored integers, offsets and epoch
timestamps, raw blobs) must reach the wire in the canonical form.
"""

from __future__ import annotations

import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from typing import Any

import pytest

from tests.adversarial import inputlib
from tests.adversarial.inputlib import CborTag

pytestmark = [pytest.mark.adv_input]

FORM = 'application/x-www-form-urlencoded; charset=utf-8'
QUERY_VERSION = {'iam': '2010-05-08', 'sns': '2010-03-31', 'ec2': '2016-11-15'}
S3_NS = '{http://s3.amazonaws.com/doc/2006-03-01/}'
FN_ARN = 'arn:aws:lambda:us-east-1:123456789012:function:f'


@dataclass(frozen=True)
class Golden:
    id: str  # <protocol>/<type>/<location>/<name>
    argv: tuple[str, ...]
    method: str
    host: str
    path: str  # raw (percent-encoded) path
    query: dict[str, list[str]] | None = None
    headers: dict[str, str] = field(default_factory=dict)
    form: dict[str, str] | None = None
    json: Any = None
    cbor: Any = None
    xml: Any = None  # (tag, [children] | text) tree
    env: dict[str, str] = field(default_factory=dict)


def _ec2(action, **form):
    return {'Action': action, 'Version': QUERY_VERSION['ec2'], **form}


GOLDEN = [
    # -- awsQuery ------------------------------------------------------
    Golden(
        'query/string/body/iam-get-role',
        ('iam', 'get-role', '--role-name', 'adv-role'),
        'POST',
        'iam.amazonaws.com',
        '/',
        headers={'Content-Type': FORM},
        form={
            'Action': 'GetRole',
            'Version': QUERY_VERSION['iam'],
            'RoleName': 'adv-role',
        },
    ),
    Golden(
        'query/map/body/sns-publish-attributes',
        (
            'sns',
            'publish',
            '--topic-arn',
            'arn:aws:sns:us-east-1:123456789012:t',
            '--message',
            'm',
            '--message-attributes',
            '{"a":{"DataType":"String","StringValue":"v"}}',
        ),
        'POST',
        'sns.us-east-1.amazonaws.com',
        '/',
        form={
            'Action': 'Publish',
            'Version': QUERY_VERSION['sns'],
            'TopicArn': 'arn:aws:sns:us-east-1:123456789012:t',
            'Message': 'm',
            'MessageAttributes.entry.1.Name': 'a',
            'MessageAttributes.entry.1.Value.DataType': 'String',
            'MessageAttributes.entry.1.Value.StringValue': 'v',
        },
    ),
    Golden(
        'query/integer/body/padded-canonical',
        (
            'iam',
            'list-roles',
            '--max-items',
            '1',
            '--page-size',
            ' 7 ',
        ),
        'POST',
        'iam.amazonaws.com',
        '/',
        form={
            'Action': 'ListRoles',
            'Version': QUERY_VERSION['iam'],
            'MaxItems': '7',
        },
    ),
    # -- ec2Query ------------------------------------------------------
    Golden(
        'ec2/list/body/describe-instances',
        (
            'ec2',
            'describe-instances',
            '--instance-ids',
            'i-1',
            'i-2',
            '--max-results',
            '5',
            '--dry-run',
        ),
        'POST',
        'ec2.us-east-1.amazonaws.com',
        '/',
        headers={'Content-Type': FORM},
        form=_ec2(
            'DescribeInstances',
            **{
                'InstanceId.1': 'i-1',
                'InstanceId.2': 'i-2',
                'MaxResults': '5',
                'DryRun': 'true',
            },
        ),
    ),
    Golden(
        'ec2/structure/body/filters-shorthand',
        (
            'ec2',
            'describe-instances',
            '--filters',
            'Name=instance-state-name,Values=running,stopped',
        ),
        'POST',
        'ec2.us-east-1.amazonaws.com',
        '/',
        form=_ec2(
            'DescribeInstances',
            **{
                'Filter.1.Name': 'instance-state-name',
                'Filter.1.Value.1': 'running',
                'Filter.1.Value.2': 'stopped',
            },
        ),
    ),
    Golden(
        'ec2/boolean/body/no-dry-run',
        ('ec2', 'describe-regions', '--no-dry-run', '--all-regions'),
        'POST',
        'ec2.us-east-1.amazonaws.com',
        '/',
        form=_ec2('DescribeRegions', DryRun='false', AllRegions='true'),
    ),
    Golden(
        'ec2/integer/body/underscore-canonical',
        ('ec2', 'describe-instances', '--max-results', '1_000'),
        'POST',
        'ec2.us-east-1.amazonaws.com',
        '/',
        form=_ec2('DescribeInstances', MaxResults='1000'),
    ),
    Golden(
        'ec2/integer/body/non-ascii-digit-canonical',
        ('ec2', 'describe-instances', '--max-results', '\u0665'),
        'POST',
        'ec2.us-east-1.amazonaws.com',
        '/',
        form=_ec2('DescribeInstances', MaxResults='5'),
    ),
    Golden(
        'ec2/timestamp/body/offset-to-utc',
        (
            'ec2',
            'describe-spot-price-history',
            '--start-time',
            '2024-01-02T04:04:05+01:00',
        ),
        'POST',
        'ec2.us-east-1.amazonaws.com',
        '/',
        form=_ec2(
            'DescribeSpotPriceHistory', StartTime='2024-01-02T03:04:05Z'
        ),
    ),
    Golden(
        'ec2/timestamp/body/epoch-to-iso',
        ('ec2', 'describe-spot-price-history', '--start-time', '1704164645'),
        'POST',
        'ec2.us-east-1.amazonaws.com',
        '/',
        form=_ec2(
            'DescribeSpotPriceHistory', StartTime='2024-01-02T03:04:05Z'
        ),
    ),
    # -- awsJson -------------------------------------------------------
    Golden(
        'json/structure/body/dynamodb-get-item',
        (
            'dynamodb',
            'get-item',
            '--table-name',
            't',
            '--key',
            '{"k":{"S":"v"}}',
            '--consistent-read',
        ),
        'POST',
        'dynamodb.us-east-1.amazonaws.com',
        '/',
        headers={
            'X-Amz-Target': 'DynamoDB_20120810.GetItem',
            'Content-Type': 'application/x-amz-json-1.0',
        },
        json={
            'TableName': 't',
            'Key': {'k': {'S': 'v'}},
            'ConsistentRead': True,
        },
    ),
    Golden(
        'json/string/body/dynamodb-number-kept-verbatim',
        (
            'dynamodb',
            'put-item',
            '--table-name',
            't',
            '--item',
            '{"n":{"N":"1.50"}}',
        ),
        'POST',
        'dynamodb.us-east-1.amazonaws.com',
        '/',
        json={'TableName': 't', 'Item': {'n': {'N': '1.50'}}},
    ),
    Golden(
        'json/timestamp/body/iso-to-epoch',
        (
            'cloudtrail',
            'lookup-events',
            '--start-time',
            '2024-01-02T03:04:05Z',
            '--max-results',
            '5',
        ),
        'POST',
        'cloudtrail.us-east-1.amazonaws.com',
        '/',
        headers={
            'X-Amz-Target': (
                'com.amazonaws.cloudtrail.v20131101.'
                'CloudTrail_20131101.LookupEvents'
            ),
            'Content-Type': 'application/x-amz-json-1.1',
        },
        json={'StartTime': 1704164645, 'MaxResults': 5},
    ),
    Golden(
        'json/long/body/logs-start-time',
        (
            'logs',
            'get-log-events',
            '--log-group-name',
            'g',
            '--log-stream-name',
            's',
            '--start-time',
            '1704164645000',
            '--start-from-head',
        ),
        'POST',
        'logs.us-east-1.amazonaws.com',
        '/',
        json={
            'logGroupName': 'g',
            'logStreamName': 's',
            'startTime': 1704164645000,
            'startFromHead': True,
        },
    ),
    Golden(
        'json/blob/body/base64-default',
        ('kms', 'encrypt', '--key-id', 'k', '--plaintext', 'aGVsbG8='),
        'POST',
        'kms.us-east-1.amazonaws.com',
        '/',
        headers={'X-Amz-Target': 'TrentService.Encrypt'},
        json={'KeyId': 'k', 'Plaintext': 'aGVsbG8='},
    ),
    Golden(
        'json/blob/body/raw-in-base64-out',
        (
            'kms',
            'encrypt',
            '--key-id',
            'k',
            '--plaintext',
            'hello',
            '--cli-binary-format',
            'raw-in-base64-out',
        ),
        'POST',
        'kms.us-east-1.amazonaws.com',
        '/',
        json={'KeyId': 'k', 'Plaintext': 'aGVsbG8='},
    ),
    Golden(
        'json/blob/body/base64-whitespace-stripped',
        ('kms', 'encrypt', '--key-id', 'k', '--plaintext', 'aGVs\nbG8='),
        'POST',
        'kms.us-east-1.amazonaws.com',
        '/',
        json={'KeyId': 'k', 'Plaintext': 'aGVsbG8='},
    ),
    # -- restJson ------------------------------------------------------
    Golden(
        'rest-json/string/querystring/lambda-qualifier',
        (
            'lambda',
            'get-function',
            '--function-name',
            'my-fn',
            '--qualifier',
            '$LATEST',
        ),
        'GET',
        'lambda.us-east-1.amazonaws.com',
        '/2015-03-31/functions/my-fn',
        query={'Qualifier': ['$LATEST']},
    ),
    Golden(
        'rest-json/string/uri/label-escapes-slash-and-space',
        ('lambda', 'get-function', '--function-name', 'a b/c'),
        'GET',
        'lambda.us-east-1.amazonaws.com',
        '/2015-03-31/functions/a%20b%2Fc',
        query={},
    ),
    Golden(
        'rest-json/map/body/lambda-tags-shorthand',
        (
            'lambda',
            'tag-resource',
            '--resource',
            FN_ARN,
            '--tags',
            'k1=v1,k2=v2',
        ),
        'POST',
        'lambda.us-east-1.amazonaws.com',
        '/2017-03-31/tags/'
        'arn%3Aaws%3Alambda%3Aus-east-1%3A123456789012%3Afunction%3Af',
        headers={'Content-Type': 'application/json'},
        json={'Tags': {'k1': 'v1', 'k2': 'v2'}},
    ),
    Golden(
        'rest-json/integer/querystring/apigateway-limit',
        ('apigateway', 'get-rest-apis', '--limit', '5'),
        'GET',
        'apigateway.us-east-1.amazonaws.com',
        '/restapis',
        query={'limit': ['5']},
    ),
    # -- restXml -------------------------------------------------------
    Golden(
        'rest-xml/string/uri/route53-hosted-zone',
        ('route53', 'get-hosted-zone', '--id', 'Z123'),
        'GET',
        'route53.amazonaws.com',
        '/2013-04-01/hostedzone/Z123',
    ),
    Golden(
        'rest-xml/string/uri/route53-id-prefix-stripped',
        ('route53', 'get-hosted-zone', '--id', '/hostedzone/Z123'),
        'GET',
        'route53.amazonaws.com',
        '/2013-04-01/hostedzone/Z123',
    ),
    Golden(
        'rest-xml/timestamp/header/s3-head-object',
        (
            's3api',
            'head-object',
            '--bucket',
            'adv-bucket',
            '--key',
            'a b/c?d#e',
            '--if-match',
            '"etag"',
            '--if-modified-since',
            '2024-01-02T03:04:05Z',
        ),
        'HEAD',
        'adv-bucket.s3.us-east-1.amazonaws.com',
        '/a%20b/c%3Fd%23e',
        headers={
            'If-Match': '"etag"',
            'If-Modified-Since': 'Tue, 02 Jan 2024 03:04:05 GMT',
        },
    ),
    Golden(
        'rest-xml/string/uri/s3-key-double-slash-trailing',
        ('s3api', 'head-object', '--bucket', 'adv-bucket', '--key', 'a//b/'),
        'HEAD',
        'adv-bucket.s3.us-east-1.amazonaws.com',
        '/a//b/',
    ),
    Golden(
        'rest-xml/map/headers/s3-metadata',
        (
            's3api',
            'put-object',
            '--bucket',
            'adv-bucket',
            '--key',
            'k',
            '--metadata',
            'a=b,c=d',
            '--content-type',
            'text/plain',
        ),
        'PUT',
        'adv-bucket.s3.us-east-1.amazonaws.com',
        '/k',
        headers={
            'x-amz-meta-a': 'b',
            'x-amz-meta-c': 'd',
            'Content-Type': 'text/plain',
        },
    ),
    Golden(
        'rest-xml/integer/querystring/s3-list-objects-v2',
        (
            's3api',
            'list-objects-v2',
            '--bucket',
            'adv-bucket',
            '--prefix',
            'p/',
            '--max-keys',
            '7',
            '--no-paginate',
        ),
        'GET',
        'adv-bucket.s3.us-east-1.amazonaws.com',
        '/',
        query={
            'list-type': ['2'],
            'max-keys': ['7'],
            'prefix': ['p/'],
            'encoding-type': ['url'],
        },
    ),
    Golden(
        'rest-xml/structure/payload/s3-put-object-tagging',
        (
            's3api',
            'put-object-tagging',
            '--bucket',
            'adv-bucket',
            '--key',
            'k',
            '--tagging',
            'TagSet=[{Key=k,Value=v}]',
        ),
        'PUT',
        'adv-bucket.s3.us-east-1.amazonaws.com',
        '/k',
        query={'tagging': ['']},
        xml=(
            'Tagging',
            [('TagSet', [('Tag', [('Key', 'k'), ('Value', 'v')])])],
        ),
    ),
    # -- rpcv2Cbor -----------------------------------------------------
    Golden(
        'smithy-rpc-v2-cbor/integer/body/list-access-profiles',
        (
            'cloudwatchomni',
            'list-access-profiles',
            '--space-id',
            's',
            '--max-results',
            '3',
        ),
        'POST',
        'cloudwatch-omni.us-east-1.api.aws',
        '/service/CloudWatchOmniFrontend/operation/ListAccessProfiles',
        headers={
            'smithy-protocol': 'rpc-v2-cbor',
            'Content-Type': 'application/cbor',
        },
        cbor={'spaceId': 's', 'maxResults': 3},
    ),
    Golden(
        'smithy-rpc-v2-cbor/timestamp/body/epoch-tag',
        (
            'cloudwatchomni',
            'get-context-graph',
            '--start-time',
            '2024-01-02T03:04:05Z',
            '--end-time',
            '1704164646',
        ),
        'POST',
        'cloudwatch-omni.us-east-1.api.aws',
        '/service/CloudWatchOmniFrontend/operation/GetContextGraph',
        cbor={
            'startTime': CborTag((1, 1704164645)),
            'endTime': CborTag((1, 1704164646)),
        },
    ),
]


def _xml_tree(element) -> Any:
    tag = element.tag.removeprefix(S3_NS)
    children = list(element)
    if not children:
        return (tag, element.text or '')
    return (tag, [_xml_tree(child) for child in children])


def _golden_findings(case: Golden, call) -> list:
    findings = []
    check = findings.extend
    check(inputlib.mismatch('IN4', 'method', call.request.method, case.method))
    check(inputlib.mismatch('IN4', 'host', call.host, case.host))
    check(inputlib.mismatch('IN4', 'path', inputlib.raw_path(call), case.path))
    if case.query is not None:
        _path, query = inputlib.split_target(call)
        check(inputlib.mismatch('IN4', 'query', query, case.query))
    for name, value in case.headers.items():
        check(
            inputlib.mismatch(
                'IN4', f'header {name}', inputlib.header(call, name), value
            )
        )
    if case.form is not None:
        check(
            inputlib.mismatch(
                'IN4', 'form body', inputlib.form_body(call), case.form
            )
        )
    if case.json is not None:
        check(
            inputlib.mismatch(
                'IN4', 'JSON body', inputlib.json_body(call), case.json
            )
        )
    if case.cbor is not None:
        body = inputlib.cbor_body(call)
        # Client tokens are random; the case lists every other member.
        body = {k: v for k, v in body.items() if k != 'clientToken'}
        check(inputlib.mismatch('IN4', 'CBOR body', body, case.cbor))
    if case.xml is not None:
        root = ElementTree.fromstring(call.request.body or b'')
        check(inputlib.mismatch('IN4', 'XML body', _xml_tree(root), case.xml))
    return findings


@pytest.mark.parametrize(
    'case',
    [
        pytest.param(
            c, marks=pytest.mark.adv_signature(f'input/golden/{c.id}')
        )
        for c in GOLDEN
    ],
    ids=[c.id for c in GOLDEN],
)
def test_golden_wire(case, adv_run):
    result = inputlib.run(adv_run, list(case.argv), env=case.env)
    extra = []
    if result.raw_requests:
        extra = _golden_findings(case, result.requests[0])
    inputlib.verdict(
        result, extra=extra, rc=0, rejected_client_side=False, max_requests=1
    )
