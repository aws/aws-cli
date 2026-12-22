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
"""Hostile pagination (research dimension 11).

One paginated operation per protocol and token style (single token,
``more_results`` flag, camelCase CBOR token).  Oracles:

* any cyclic token sequence terminates within a bounded number of pages
  (no request-cap hit);
* the CLI sends back exactly the token the service returned (R19);
* a failure on page N exits 254; with ``--output json`` the partial
  result is never printed as half a document (R18);
* ``--max-items`` + ``--starting-token`` resume yields exactly the
  remaining items, no duplicates or gaps (R20);
* a token the *service* returned is never blamed on the user (H9: rc 252
  after requests were sent).

Signatures: ``response/pagination/<protocol>/<case>``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from localstub import HTTPResponse

from tests.adversarial.harness import responsegen
from tests.adversarial.harness.oracles import Expect, Finding
from tests.adversarial.harness.runner import Reply, default_protocol
from tests.adversarial.harness.wire import encode_cbor
from tests.adversarial.response_support import finding, strict_json, verdict

pytestmark = [pytest.mark.adv_output]


@dataclass(frozen=True)
class Pager:
    protocol: str
    service: str
    operation: str
    argv: tuple[str, ...]
    result_key: str
    input_token: str
    output_token: str
    more_results: str | None = None
    fillers: dict[str, Any] = field(default_factory=dict)

    def item(self, index: int) -> Any:
        name = f'item-{index:03d}'
        if self.protocol == 'json':
            return name
        if self.protocol == 'query':
            return {
                'Path': '/',
                'UserName': name,
                'UserId': f'AIDA{index:017d}',
                'Arn': f'arn:aws:iam::123456789012:user/{name}',
                'CreateDate': '2020-01-01T00:00:00Z',
            }
        if self.protocol == 'rest-json':
            return {'FunctionName': name}
        if self.protocol == 'ec2':
            return {'ReservationId': name}
        if self.protocol == 'rest-xml':
            return {
                'Id': f'/hostedzone/{name}',
                'Name': f'{name}.',
                'CallerReference': name,
            }
        template = _cbor_item_template()
        return {**template, 'domainId': name}

    def ident(self, item: Any) -> str:
        if isinstance(item, str):
            return item
        for key in (
            'UserName',
            'FunctionName',
            'ReservationId',
            'CallerReference',
            'domainId',
        ):
            if key in item:
                return item[key]
        return repr(item)

    def page(self, items: list, token: Any = None) -> dict:
        parsed: dict[str, Any] = dict(self.fillers)
        parsed[self.result_key] = items
        if token is not None:
            parsed[self.output_token] = token
        if self.more_results:
            parsed[self.more_results] = token is not None
        return parsed

    def sent_token(self, call) -> Any:
        return (call.params or {}).get(self.input_token)


def _cbor_item_template() -> dict:
    parsed = responsegen.output_for(
        default_protocol(), 'cloudwatchomni', 'ListDomains', mode='maximal'
    )
    return dict(parsed['items'][0])


PAGERS = {
    'json': Pager(
        'json',
        'dynamodb',
        'ListTables',
        ('dynamodb', 'list-tables'),
        'TableNames',
        'ExclusiveStartTableName',
        'LastEvaluatedTableName',
    ),
    'query': Pager(
        'query',
        'iam',
        'ListUsers',
        ('iam', 'list-users'),
        'Users',
        'Marker',
        'Marker',
        'IsTruncated',
    ),
    'rest-json': Pager(
        'rest-json',
        'lambda',
        'ListFunctions',
        ('lambda', 'list-functions'),
        'Functions',
        'Marker',
        'NextMarker',
    ),
    'ec2': Pager(
        'ec2',
        'ec2',
        'DescribeInstances',
        ('ec2', 'describe-instances'),
        'Reservations',
        'NextToken',
        'NextToken',
    ),
    'rest-xml': Pager(
        'rest-xml',
        'route53',
        'ListHostedZones',
        ('route53', 'list-hosted-zones'),
        'HostedZones',
        'Marker',
        'NextMarker',
        'IsTruncated',
        {'Marker': 'm', 'MaxItems': '100'},
    ),
    'smithy-rpc-v2-cbor': Pager(
        'smithy-rpc-v2-cbor',
        'cloudwatchomni',
        'ListDomains',
        ('cloudwatchomni', 'list-domains'),
        'items',
        'nextToken',
        'nextToken',
    ),
}
PROTOCOLS = sorted(PAGERS)


def _ids(pager: Pager, stdout: str) -> list[str] | None:
    try:
        data = strict_json(stdout) if stdout.strip() else {}
    except ValueError:
        return None
    return [pager.ident(i) for i in data.get(pager.result_key, [])]


def _token_findings(pager: Pager, result, issued: list) -> list:
    """R19: request i+1 carries the token response i issued."""
    found = []
    for index, call in enumerate(result.requests[1:], start=1):
        if index - 1 >= len(issued) or issued[index - 1] is None:
            break
        sent = pager.sent_token(call)
        if sent != issued[index - 1] and call.operation == pager.operation:
            found.append(
                Finding(
                    'contract',
                    'R19',
                    f'page {index} sent token {sent!r}, the service issued '
                    f'{issued[index - 1]!r}',
                )
            )
            break
    return found


def _run(adv_run, pager, pages, *args, **kw):
    """``pages``: list of (items, token) answered in order."""

    def reply(call):
        if call.index < len(pages):
            items, token = pages[call.index]
        else:
            items, token = pages[-1]
        return Reply(pager.page(items, token))

    kwargs = {'replies': reply, 'timeout': 90, 'request_cap': 30, **kw}
    result = adv_run([*pager.argv, '--output', 'json', *args], **kwargs)
    return result, kwargs


@pytest.mark.parametrize('protocol', PROTOCOLS)
def test_three_pages_aggregate(protocol, adv_run, adv_signature):
    adv_signature(f'response/pagination/{protocol}/three-pages')
    pager = PAGERS[protocol]
    pages = [
        ([pager.item(0), pager.item(1)], 'tok-1'),
        ([pager.item(2)], 'tok-2'),
        ([pager.item(3)], None),
    ]
    result, kwargs = _run(adv_run, pager, pages)
    ids = _ids(pager, result.stdout)
    extra = _token_findings(pager, result, ['tok-1', 'tok-2'])
    extra.append(
        finding(
            ids != [f'item-{i:03d}' for i in range(4)],
            'R20',
            f'aggregated items {ids} != item-000..item-003',
        )
    )
    verdict(
        adv_run,
        result,
        Expect(rc=0, min_requests=3, max_requests=3),
        extra=extra,
        strict_json_output=True,
        rerun=kwargs,
    )


@pytest.mark.parametrize('protocol', PROTOCOLS)
def test_same_token_twice_stops(protocol, adv_run, adv_signature):
    adv_signature(f'response/pagination/{protocol}/same-token-twice')
    pager = PAGERS[protocol]
    pages = [([pager.item(0)], 'same'), ([pager.item(1)], 'same')]
    result, kwargs = _run(adv_run, pager, pages)
    verdict(
        adv_run,
        result,
        Expect(rc={0, 254, 255}, max_requests=3),
        strict_json_output=True,
        rerun=kwargs,
    )


@pytest.mark.parametrize('protocol', PROTOCOLS)
def test_token_cycle_terminates(protocol, adv_run, adv_signature):
    """A,B,A,B... must not page forever (critique #27 cap = 30 here)."""
    adv_signature(f'response/pagination/{protocol}/token-cycle-ABAB')
    pager = PAGERS[protocol]

    def reply(call):
        token = 'tok-A' if call.index % 2 == 0 else 'tok-B'
        return Reply(pager.page([pager.item(call.index)], token))

    kwargs = {'replies': reply, 'timeout': 90, 'request_cap': 30}
    result = adv_run([*pager.argv, '--output', 'json'], **kwargs)
    verdict(
        adv_run,
        result,
        Expect(rc={0, 254, 255}, max_requests=10),
        strict_json_output=True,
        rerun=kwargs,
    )


@pytest.mark.parametrize('protocol', PROTOCOLS)
def test_empty_pages_with_tokens(protocol, adv_run, adv_signature):
    adv_signature(f'response/pagination/{protocol}/empty-pages')
    pager = PAGERS[protocol]
    pages = [([], f'tok-{i}') for i in range(5)] + [([pager.item(9)], None)]
    result, kwargs = _run(adv_run, pager, pages)
    ids = _ids(pager, result.stdout)
    verdict(
        adv_run,
        result,
        Expect(rc=0, min_requests=6, max_requests=6),
        extra=[
            finding(ids != ['item-009'], 'R20', f'items {ids}'),
            *_token_findings(pager, result, [f'tok-{i}' for i in range(5)]),
        ],
        strict_json_output=True,
        rerun=kwargs,
    )


#: Server-issued tokens of odd shapes (sent back verbatim or rejected
#: cleanly: never a builtin crash, never rc 252 after requests).
ODD_TOKENS = [
    ('empty-string', ''),
    ('very-long', 't' * 20_000),
    ('non-ascii', 'tok-\u00e9\u4e2d\U0001f600'),
    ('control-chars', 'tok\n\t\x1b[0m'),
    ('short-for-input-pattern', 'ab'),
    ('json-like', '{"a": [1, 2]}'),
    ('base64-like', 'eyJhIjoxfQ=='),
]


@pytest.mark.parametrize('protocol', PROTOCOLS)
@pytest.mark.parametrize(
    'name,token', ODD_TOKENS, ids=[t[0] for t in ODD_TOKENS]
)
def test_odd_server_token(protocol, name, token, adv_run, adv_signature):
    adv_signature(f'response/pagination/{protocol}/odd-token/{name}')
    pager = PAGERS[protocol]
    pages = [([pager.item(0)], token), ([pager.item(1)], None)]
    result, kwargs = _run(adv_run, pager, pages)
    extra = []
    if result.rc == 0 and len(result.requests) == 2:
        extra = _token_findings(pager, result, [token])
    verdict(
        adv_run,
        result,
        Expect(rc={0, 254, 255}, max_requests=3),
        extra=extra,
        strict_json_output=True,
        rerun=kwargs,
    )


@pytest.mark.parametrize('protocol', PROTOCOLS)
def test_non_string_token_types(protocol, adv_run, adv_signature):
    """A token of the wrong JSON type (int) in a JSON-family body."""
    adv_signature(f'response/pagination/{protocol}/token-wrong-type')
    pager = PAGERS[protocol]
    if protocol not in ('json', 'rest-json', 'smithy-rpc-v2-cbor'):
        pages = [([pager.item(0)], '12345'), ([pager.item(1)], None)]
        result, kwargs = _run(adv_run, pager, pages)
    else:

        def reply(call):
            if call.index == 0:
                parsed = pager.page([pager.item(0)], 12345)
            else:
                parsed = pager.page([pager.item(1)])
            if protocol == 'smithy-rpc-v2-cbor':
                body = encode_cbor(parsed)
                headers = {
                    'Content-Type': 'application/cbor',
                    'smithy-protocol': 'rpc-v2-cbor',
                }
            else:
                body = json.dumps(parsed).encode()
                headers = {
                    'Content-Type': 'application/x-amz-json-1.0'
                    if protocol == 'json'
                    else 'application/json'
                }
            return HTTPResponse.raw(body, headers=headers)

        kwargs = {'replies': reply, 'timeout': 90, 'request_cap': 30}
        result = adv_run([*pager.argv, '--output', 'json'], **kwargs)
    verdict(
        adv_run,
        result,
        Expect(rc={0, 254, 255}, max_requests=3),
        strict_json_output=True,
        rerun=kwargs,
    )


@pytest.mark.parametrize('protocol', ['query', 'rest-xml'])
def test_more_results_flag_disagrees_with_token(
    protocol, adv_run, adv_signature
):
    adv_signature(f'response/pagination/{protocol}/truncated-without-token')
    pager = PAGERS[protocol]

    def reply(call):
        parsed = pager.page([pager.item(call.index)])
        parsed[pager.more_results] = True
        return Reply(parsed)

    kwargs = {'replies': reply, 'timeout': 90, 'request_cap': 30}
    result = adv_run([*pager.argv, '--output', 'json'], **kwargs)
    verdict(
        adv_run,
        result,
        Expect(rc={0, 254, 255}, max_requests=3),
        strict_json_output=True,
        rerun=kwargs,
    )


@pytest.mark.parametrize(
    'output', ['json', 'yaml', 'text', 'table', 'yaml-stream']
)
@pytest.mark.parametrize('protocol', ['json', 'query'])
def test_failure_on_page_two(protocol, output, adv_run, adv_signature):
    adv_signature(f'response/pagination/{protocol}/fail-page-2/{output}')
    pager = PAGERS[protocol]

    def reply(call):
        if call.index == 0:
            return Reply(pager.page([pager.item(0)], 'tok-1'))
        return Reply(
            {'Error': {'Code': 'InternalFailure', 'Message': 'page 2'}},
            status=500,
        )

    kwargs = {'replies': reply, 'timeout': 90}
    result = adv_run([*pager.argv, '--output', output], **kwargs)
    extra = []
    if output == 'json' and result.stdout.strip():
        try:
            strict_json(result.stdout)
        except ValueError:
            extra.append(
                Finding(
                    'hard',
                    'R18',
                    'a failure on page 2 left half a JSON document',
                )
            )
    verdict(
        adv_run,
        result,
        Expect(rc=254, min_requests=2, max_requests=2),
        extra=extra,
        rerun=kwargs,
    )


@pytest.mark.parametrize('protocol', PROTOCOLS)
def test_max_items_resume_round_trip(protocol, adv_run, adv_signature):
    """--max-items mid-page then --starting-token: no gap, no dup."""
    adv_signature(f'response/pagination/{protocol}/max-items-resume')
    pager = PAGERS[protocol]
    items = [pager.item(i) for i in range(5)]
    pages_by_token = {
        None: (items[0:3], 'tok-1'),
        'tok-1': (items[3:5], None),
    }

    def reply(call):
        sent = pager.sent_token(call)
        page_items, token = pages_by_token.get(sent, ([], None))
        return Reply(pager.page(page_items, token))

    kwargs = {'replies': reply, 'timeout': 90, 'request_cap': 30}
    first = adv_run(
        [*pager.argv, '--output', 'json', '--max-items', '2'], **kwargs
    )
    try:
        data = strict_json(first.stdout)
    except ValueError:
        data = {}
    next_token = data.get('NextToken')
    if not next_token:
        verdict(
            adv_run,
            first,
            Expect(rc=0),
            extra=[
                Finding(
                    'contract',
                    'R20',
                    '--max-items 2 of 5 printed no NextToken',
                )
            ],
        )
        return
    second = adv_run(
        [*pager.argv, '--output', 'json', '--starting-token', next_token],
        **kwargs,
    )
    ids = (_ids(pager, first.stdout) or []) + (
        _ids(pager, second.stdout) or []
    )
    verdict(adv_run, first, Expect(rc=0), strict_json_output=True)
    verdict(
        adv_run,
        second,
        Expect(rc=0),
        extra=[
            finding(
                ids != [f'item-{i:03d}' for i in range(5)],
                'R20',
                f'resume yielded {ids}, expected item-000..item-004',
            )
        ],
        strict_json_output=True,
    )


STARTING_TOKENS = [
    ('garbage', '!!!not-a-token!!!'),
    ('base64-not-json', 'bm90IGpzb24='),
    ('base64-json-list', 'WzEsMl0='),
    ('base64-json-object-unknown-key', 'eyJib2d1cyI6ICJ4In0='),
    ('empty', ''),
]


@pytest.mark.parametrize(
    'name,token', STARTING_TOKENS, ids=[t[0] for t in STARTING_TOKENS]
)
def test_user_starting_token_garbage(name, token, adv_run, adv_signature):
    adv_signature(f'response/pagination/json/starting-token/{name}')
    pager = PAGERS['json']
    kwargs = {
        'replies': Reply(pager.page([pager.item(0)])),
        'timeout': 60,
    }
    result = adv_run(
        [*pager.argv, '--output', 'json', '--starting-token', token],
        **kwargs,
    )
    verdict(
        adv_run,
        result,
        Expect(rc={0, 252, 254, 255}, max_requests=2),
        strict_json_output=True,
        rerun=kwargs,
    )
