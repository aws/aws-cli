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
"""Large responses with time and memory bounds (critique #21).

The CLI runs under a tiny Python wrapper that ``os.wait4``s it and
records the child's peak RSS, so every case asserts:

* R8: wall time under a generous bound (per MB of response);
* R32: peak RSS under ``RSS_PER_MB`` x the response size plus a fixed
  interpreter baseline (catches quadratic copies / unbounded buffering);
* the output is complete (item count) and, for json, RFC 8259.

The smoke tier runs the ~5 MB cases; the 50 MB+ ones are
``targeted``/``nightly`` only.

Signatures: ``response/large/<protocol>/<case>``.
"""

from __future__ import annotations

import json
import sys
import textwrap

import pytest
from localstub import HTTPResponse

from tests.adversarial.harness.oracles import Expect
from tests.adversarial.harness.runner import Reply, aws_command
from tests.adversarial.response_support import (
    PROTO_CASES,
    finding,
    strict_json,
    valid_body,
    verdict,
)

pytestmark = [pytest.mark.adv_output, pytest.mark.adv_slow]

#: Interpreter + botocore models baseline, and the allowed growth.
BASE_RSS_MB = 250
RSS_PER_MB = 12
SECONDS_PER_MB = 1.5
BASE_SECONDS = 20

WRAPPER = textwrap.dedent(
    """
    import os, sys
    pid = os.fork()
    if pid == 0:
        os.execv(sys.argv[2], sys.argv[2:])
    _, status, usage = os.wait4(pid, 0)
    with open(sys.argv[1], 'w') as handle:
        handle.write(str(usage.ru_maxrss))
    sys.exit(os.waitstatus_to_exitcode(status))
    """
)


def _measured(adv_run, adv_sandbox, argv, **kwargs):
    wrapper = adv_sandbox.write('work/measure.py', WRAPPER)
    rss_file = adv_sandbox.work / 'rss.txt'
    command = (sys.executable, str(wrapper), str(rss_file), *aws_command())
    result = adv_run(argv, command=command, **kwargs)
    try:
        rss_mb = int(rss_file.read_text()) / 1024
    except (OSError, ValueError):
        rss_mb = None
    return result, rss_mb


def _bounds(result, rss_mb, size_mb, label):
    seconds = BASE_SECONDS + SECONDS_PER_MB * size_mb
    rss_bound = BASE_RSS_MB + RSS_PER_MB * size_mb
    return [
        finding(
            result.elapsed > seconds,
            'R8',
            f'{label}: {result.elapsed:.1f}s for {size_mb:.1f} MB '
            f'(bound {seconds:.0f}s)',
            kind='hard',
        ),
        finding(
            rss_mb is not None and rss_mb > rss_bound,
            'R32',
            f'{label}: peak RSS {rss_mb:.0f} MB for a {size_mb:.1f} MB '
            f'response (bound {rss_bound:.0f} MB)',
            kind='contract',
        ),
    ]


def _table_names(count: int) -> bytes:
    names = [f'table-{i:08d}-{"x" * 24}' for i in range(count)]
    return json.dumps({'TableNames': names}).encode()


JSON_SIZES = [
    pytest.param(150_000, id='json-5mb'),
    pytest.param(
        1_500_000,
        id='json-60mb',
        marks=pytest.mark.adv_tiers('targeted', 'nightly'),
    ),
]


@pytest.mark.parametrize('output', ['json', 'text'])
@pytest.mark.parametrize('count', JSON_SIZES)
def test_large_json_list(count, output, adv_run, adv_sandbox, adv_signature):
    adv_signature(f'response/large/json/list-{count}/{output}')
    body = _table_names(count)
    size_mb = len(body) / 2**20
    reply = HTTPResponse.raw(
        body, headers={'Content-Type': 'application/x-amz-json-1.0'}
    )
    result, rss = _measured(
        adv_run,
        adv_sandbox,
        ['dynamodb', 'list-tables', '--output', output],
        replies=reply,
        timeout=300,
    )
    extra = _bounds(result, rss, size_mb, f'{count} names')
    if output == 'json' and result.rc == 0:
        try:
            got = len(strict_json(result.stdout)['TableNames'])
        except (ValueError, KeyError):
            got = -1
        extra.append(
            finding(got != count, 'R20', f'{got} of {count} names printed')
        )
    elif result.rc == 0:
        lines = result.stdout.count('TABLENAMES')
        extra.append(
            finding(lines != count, 'R20', f'{lines} of {count} text rows')
        )
    verdict(
        adv_run,
        result,
        Expect(rc=0, allow_execs=frozenset({'aws', 'python3', 'python'})),
        extra=extra,
    )


@pytest.mark.parametrize(
    'users',
    [
        pytest.param(20_000, id='xml-8mb'),
        pytest.param(
            150_000,
            id='xml-60mb',
            marks=pytest.mark.adv_tiers('targeted', 'nightly'),
        ),
    ],
)
def test_large_query_xml(users, adv_run, adv_sandbox, adv_signature):
    adv_signature(f'response/large/query/users-{users}')
    case = PROTO_CASES['query']
    item = dict(case.item)
    parsed = {
        'Users': [{**item, 'UserName': f'user-{i:07d}'} for i in range(users)],
        'IsTruncated': False,
    }
    body = valid_body(case, parsed)
    size_mb = len(body) / 2**20
    result, rss = _measured(
        adv_run,
        adv_sandbox,
        ['iam', 'list-users', '--output', 'json'],
        replies=HTTPResponse.raw(body, headers={'Content-Type': 'text/xml'}),
        timeout=300,
    )
    extra = _bounds(result, rss, size_mb, f'{users} users')
    if result.rc == 0:
        try:
            got = len(strict_json(result.stdout)['Users'])
        except (ValueError, KeyError):
            got = -1
        extra.append(
            finding(got != users, 'R20', f'{got} of {users} users printed')
        )
    verdict(
        adv_run,
        result,
        Expect(rc=0, allow_execs=frozenset({'aws', 'python3', 'python'})),
        extra=extra,
    )


@pytest.mark.parametrize('output', ['json', 'yaml-stream'])
def test_many_pages_stream(output, adv_run, adv_sandbox, adv_signature):
    """40 pages x 5k items: bounded time and memory, nothing lost."""
    adv_signature(f'response/large/json/many-pages/{output}')
    pages, per_page = 40, 5_000

    def reply(call):
        index = call.index
        names = [f'p{index:03d}-t{i:05d}' for i in range(per_page)]
        parsed = {'TableNames': names}
        if index + 1 < pages:
            parsed['LastEvaluatedTableName'] = f'page-{index:03d}'
        return Reply(parsed)

    result, rss = _measured(
        adv_run,
        adv_sandbox,
        ['dynamodb', 'list-tables', '--output', output],
        replies=reply,
        timeout=300,
        request_cap=pages + 5,
    )
    size_mb = pages * per_page * 16 / 2**20
    extra = _bounds(result, rss, size_mb, f'{pages} pages')
    total = result.stdout.count('-t0')
    extra.append(
        finding(
            result.rc == 0 and total != pages * per_page,
            'R20',
            f'{total} of {pages * per_page} items printed',
        )
    )
    verdict(
        adv_run,
        result,
        Expect(
            rc=0,
            min_requests=pages,
            max_requests=pages,
            allow_execs=frozenset({'aws', 'python3', 'python'}),
        ),
        extra=extra,
    )
