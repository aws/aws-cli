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
"""Retries, throttling, clock skew and DynamoDB CRC32 (dimension 7).

Oracles (independent of botocore's own code lists: the codes below are
the documented AWS throttling / transient codes):

* a retryable error followed by a success gives rc 0 with exactly
  ``index of the success + 1`` requests;
* exhausting ``AWS_MAX_ATTEMPTS`` gives rc 254, exactly ``max_attempts``
  requests and ``(reached max retries: N)`` with ``N = attempts - 1``;
* a non-retryable error is sent once;
* timing is bounded with ``x-amz-retry-after`` (deterministic lower bound;
  the cap is ``t_i + 5`` s) and ``AWS_MAX_ATTEMPTS <= 3`` (critique #23),
  and no assertion is made on adaptive-mode timing;
* a DynamoDB ``x-amz-crc32`` mismatch never yields rc 0.

Signatures: ``response/retry/<protocol>/<case>``.
"""

from __future__ import annotations

import binascii
import json

import pytest

from tests.adversarial.harness.oracles import Expect
from tests.adversarial.harness.runner import Reply
from tests.adversarial.response_support import (
    PROTO_CASES,
    finding,
    raw_reply,
    valid_body,
    verdict,
)

pytestmark = [pytest.mark.adv_error, pytest.mark.adv_output]

THROTTLING_CODES = (
    'Throttling',
    'ThrottlingException',
    'ThrottledException',
    'RequestThrottledException',
    'TooManyRequestsException',
    'ProvisionedThroughputExceededException',
    'TransactionInProgressException',
    'RequestLimitExceeded',
    'BandwidthLimitExceeded',
    'LimitExceededException',
    'RequestThrottled',
    'SlowDown',
    'PriorRequestNotComplete',
    'EC2ThrottledException',
)
TRANSIENT_CODES = (
    'RequestTimeout',
    'RequestTimeoutException',
    'PriorRequestNotComplete',
)
NON_RETRYABLE_CODES = (
    'ValidationException',
    'AccessDeniedException',
    'InvalidClientTokenId',
    'UnrecognizedClientException',
)


def _error(code: str, status: int = 400, headers=None) -> Reply:
    return Reply(
        {'Error': {'Code': code, 'Message': f'adversarial {code}'}},
        status=status,
        headers=headers or {},
    )


def _ok(protocol: str) -> Reply:
    return Reply({})


def _run(adv_run, protocol, replies, attempts, extra_env=None, args=()):
    case = PROTO_CASES[protocol]
    env = {'AWS_MAX_ATTEMPTS': str(attempts)}
    env.update(extra_env or {})
    kwargs = {'replies': replies, 'env': env, 'timeout': 90}
    result = adv_run([*case.argv, '--output', 'json', *args], **kwargs)
    return result, kwargs


@pytest.mark.parametrize('code', THROTTLING_CODES + TRANSIENT_CODES)
def test_retryable_code_then_success(code, adv_run, adv_signature):
    adv_signature(f'response/retry/json/code-then-success/{code}')
    result, kwargs = _run(
        adv_run, 'json', [_error(code), _ok('json')], attempts=2
    )
    verdict(
        adv_run,
        result,
        Expect(rc=0, min_requests=2, max_requests=2),
        rerun=kwargs,
    )


@pytest.mark.parametrize('protocol', sorted(PROTO_CASES))
@pytest.mark.parametrize(
    'status,body',
    [
        (500, b''),
        (502, b'<html><body>Bad Gateway</body></html>'),
        (503, b'<html><body>Service Unavailable</body></html>'),
        (504, b'Gateway Timeout'),
        (429, b'<html>Too Many Requests</html>'),
    ],
    ids=['500-empty', '502-html', '503-html', '504-text', '429-html'],
)
def test_transient_status_then_success(
    protocol, status, body, adv_run, adv_signature
):
    adv_signature(f'response/retry/{protocol}/status-then-success/{status}')
    case = PROTO_CASES[protocol]
    first = raw_reply(case, body, status, {'Content-Type': 'text/html'})
    result, kwargs = _run(adv_run, protocol, [first, _ok(protocol)], 2)
    verdict(
        adv_run,
        result,
        Expect(rc=0, min_requests=2, max_requests=2),
        rerun=kwargs,
    )


@pytest.mark.parametrize('protocol', sorted(PROTO_CASES))
def test_retries_exhausted_reports_attempts(protocol, adv_run, adv_signature):
    adv_signature(f'response/retry/{protocol}/exhausted')
    case = PROTO_CASES[protocol]
    reply = raw_reply(case, b'', 503, {'Content-Type': 'text/plain'})
    result, kwargs = _run(adv_run, protocol, reply, attempts=3)
    verdict(
        adv_run,
        result,
        Expect(rc=254, min_requests=3, max_requests=3),
        extra=[
            finding(
                '(reached max retries: 2)' not in result.stderr,
                'R9',
                'the final error does not report "(reached max retries: 2)"',
            )
        ],
        rerun=kwargs,
    )


@pytest.mark.parametrize('code', ['ExpiredToken', 'ExpiredTokenException'])
def test_expired_token_with_static_credentials_is_bounded(
    code, adv_run, adv_signature
):
    # By design an expired-token error invalidates refreshable
    # credentials and retries; static ones cannot refresh, so the only
    # requirement is a bounded number of attempts and rc 254.
    adv_signature(f'response/retry/json/expired-static/{code}')
    result, kwargs = _run(adv_run, 'json', _error(code), attempts=3)
    verdict(
        adv_run,
        result,
        Expect(rc=254, min_requests=1, max_requests=3),
        rerun=kwargs,
    )


@pytest.mark.parametrize('code', NON_RETRYABLE_CODES)
def test_non_retryable_error_sent_once(code, adv_run, adv_signature):
    adv_signature(f'response/retry/json/non-retryable/{code}')
    result, kwargs = _run(adv_run, 'json', _error(code), attempts=3)
    verdict(
        adv_run,
        result,
        Expect(rc=254, min_requests=1, max_requests=1),
        rerun=kwargs,
    )


#: (id, header value, minimum seconds, maximum seconds)
RETRY_AFTER = [
    ('1500ms', '1500', 1.4, 15.0),
    ('zero', '0', 0.0, 15.0),
    ('negative', '-5000', 0.0, 15.0),
    ('alpha', 'soon', 0.0, 15.0),
    ('float', '1.5', 0.0, 15.0),
    ('huge', '9' * 30, 0.0, 15.0),
    ('http-date', 'Wed, 21 Oct 2015 07:28:00 GMT', 0.0, 15.0),
]


@pytest.mark.parametrize(
    'name,value,low,high', RETRY_AFTER, ids=[r[0] for r in RETRY_AFTER]
)
def test_retry_after_header_bounds(
    name, value, low, high, adv_run, adv_signature
):
    adv_signature(f'response/retry/json/retry-after/{name}')
    first = _error('ThrottlingException', 400, {'x-amz-retry-after': value})
    result, kwargs = _run(adv_run, 'json', [first, _ok('json')], 2)
    verdict(
        adv_run,
        result,
        Expect(rc=0, min_requests=2, max_requests=2),
        extra=[
            finding(
                not (low <= result.elapsed <= high),
                'R8',
                f'elapsed {result.elapsed:.2f}s outside [{low}, {high}] '
                f'for x-amz-retry-after: {value[:40]}',
                kind='hard' if result.elapsed > high else 'contract',
            )
        ],
        rerun=kwargs,
    )


@pytest.mark.parametrize('protocol', ['json', 'query', 'rest-xml'])
def test_clock_skew_error_is_bounded(protocol, adv_run, adv_signature):
    adv_signature(f'response/retry/{protocol}/clock-skew')
    headers = {'Date': 'Mon, 01 Jan 2001 00:00:00 GMT'}
    reply = _error('RequestTimeTooSkewed', 403, headers)
    result, kwargs = _run(adv_run, protocol, reply, attempts=3)
    verdict(
        adv_run,
        result,
        Expect(rc=254, min_requests=1, max_requests=3),
        rerun=kwargs,
    )


def test_sts_idp_communication_error_is_retried(adv_run, adv_signature):
    adv_signature('response/retry/query/sts-idp-communication-error')
    replies = [_error('IDPCommunicationError'), Reply({})]
    kwargs = {
        'replies': replies,
        'env': {'AWS_MAX_ATTEMPTS': '2'},
        'timeout': 60,
    }
    result = adv_run(['sts', 'get-caller-identity'], **kwargs)
    verdict(
        adv_run,
        result,
        Expect(rc=0, min_requests=2, max_requests=2),
        rerun=kwargs,
    )


@pytest.mark.parametrize('mode', ['standard', 'adaptive'])
def test_retry_modes_count_attempts(mode, adv_run, adv_signature):
    adv_signature(f'response/retry/json/mode/{mode}')
    replies = [
        _error('ThrottlingException'),
        _error('ThrottlingException'),
        _ok('json'),
    ]
    result, kwargs = _run(
        adv_run, 'json', replies, 3, extra_env={'AWS_RETRY_MODE': mode}
    )
    verdict(
        adv_run,
        result,
        Expect(rc=0, min_requests=3, max_requests=3),
        rerun=kwargs,
    )


# -- DynamoDB x-amz-crc32 ---------------------------------------------------
def _ddb_body() -> bytes:
    return valid_body(PROTO_CASES['json'], {'TableNames': ['t1', 't2']})


def _crc(body: bytes) -> str:
    return str(binascii.crc32(body) & 0xFFFFFFFF)


CRC_CASES = [
    # (id, header value or callable(body), attempts, expectation)
    ('valid', _crc, 1, 'ok'),
    ('mismatch', lambda b: str((int(_crc(b)) + 1) % 2**32), 1, 'fail'),
    ('mismatch', lambda b: str((int(_crc(b)) + 1) % 2**32), 3, 'fail'),
    ('non-integer', lambda b: 'abc', 1, 'either'),
    ('non-integer', lambda b: 'abc', 2, 'either'),
    ('negative', lambda b: '-1', 2, 'either'),
    ('huge', lambda b: '9' * 40, 2, 'either'),
]


@pytest.mark.parametrize(
    'name,header,attempts,expected',
    CRC_CASES,
    ids=[f'{c[0]}-attempts{c[2]}' for c in CRC_CASES],
)
def test_dynamodb_crc32(
    name, header, attempts, expected, adv_run, adv_signature
):
    adv_signature(f'response/retry/json/ddb-crc32/{name}/attempts{attempts}')
    body = _ddb_body()
    reply = raw_reply(
        PROTO_CASES['json'], body, 200, {'x-amz-crc32': header(body)}
    )
    result, kwargs = _run(adv_run, 'json', reply, attempts)
    if expected == 'ok':
        expect = Expect(rc=0, min_requests=1, max_requests=1)
    elif expected == 'fail':
        expect = Expect(
            rc={254, 255}, min_requests=attempts, max_requests=attempts
        )
    else:
        expect = Expect(rc={0, 254, 255}, max_requests=attempts)
    extra = []
    if expected == 'ok':
        extra.append(
            finding(
                json.loads(result.stdout or '{}').get('TableNames')
                != ['t1', 't2'],
                'R7',
                'valid CRC32 response not rendered',
            )
        )
    verdict(adv_run, result, expect, extra=extra, rerun=kwargs)
