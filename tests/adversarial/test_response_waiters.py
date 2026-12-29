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
"""Waiter acceptors against hostile responses (research dimension 12).

Waiter delays are fixed by the models (no CLI override), so only
1-second-delay waiters are used, and every scripted sequence reaches a
terminal acceptor within a few polls:

* ``lambda wait function-active-v2`` (rest-json; path acceptors on
  ``Configuration.State``: Active success, Failed failure, Pending retry);
* ``iam wait user-exists`` (query; status success, NoSuchEntity retry);
* ``ec2 wait vpc-exists`` (ec2; maxAttempts 5, for exhaustion).

Oracle: rc 0 only after a success acceptor matched (request count equals
the scripted position of the success); otherwise rc 255 with
``Waiter <Name> failed:``; never a builtin exception.

Signatures: ``response/waiter/<protocol>/<case>``.
"""

from __future__ import annotations

import pytest
from localstub import HTTPResponse

from tests.adversarial.harness.oracles import Expect
from tests.adversarial.harness.runner import Reply
from tests.adversarial.response_support import finding, verdict

pytestmark = [pytest.mark.adv_output, pytest.mark.adv_slow]

LAMBDA_WAIT = ('lambda', 'wait', 'function-active-v2', '--function-name', 'f')
IAM_WAIT = ('iam', 'wait', 'user-exists', '--user-name', 'u')
VPC_WAIT = ('ec2', 'wait', 'vpc-exists', '--vpc-ids', 'vpc-1')


def _state(state):
    return Reply({'Configuration': {'FunctionName': 'f', 'State': state}})


def _raw_json(body: bytes, status: int = 200):
    return HTTPResponse.raw(
        body, status=status, headers={'Content-Type': 'application/json'}
    )


ERR = {'Error': {'Code': 'ServiceException', 'Message': 'boom'}}

LAMBDA_CASES = [
    # (id, replies, expected rc, expected request count)
    ('active-first', [_state('Active')], 0, 1),
    (
        'pending-then-active',
        [_state('Pending'), _state('Pending'), _state('Active')],
        0,
        3,
    ),
    ('failed', [_state('Failed')], 255, 1),
    (
        'state-missing-then-active',
        [Reply({'Configuration': {'FunctionName': 'f'}}), _state('Active')],
        0,
        2,
    ),
    ('configuration-missing-then-active', [Reply({}), _state('Active')], 0, 2),
    (
        'state-wrong-type-then-active',
        [_raw_json(b'{"Configuration":{"State":5}}'), _state('Active')],
        0,
        2,
    ),
    (
        'state-null-then-active',
        [_raw_json(b'{"Configuration":{"State":null}}'), _state('Active')],
        0,
        2,
    ),
    (
        'state-unknown-enum-then-active',
        [_state('Exploding'), _state('Active')],
        0,
        2,
    ),
    (
        'state-case-variant-then-active',
        [_state('active'), _state('Active')],
        0,
        2,
    ),
    (
        'configuration-is-list',
        [
            _raw_json(b'{"Configuration":[{"State":"Active"}]}'),
            _state('Active'),
        ],
        None,
        None,
    ),
    (
        'unmodeled-error',
        [Reply({'Error': {'Code': 'Weird', 'Message': 'm'}}, status=400)],
        255,
        1,
    ),
    ('modeled-error', [Reply(ERR, status=500)], 255, 1),
    (
        'invalid-json-then-active',
        [_raw_json(b'{"Configuration":'), _state('Active')],
        None,
        None,
    ),
    ('top-level-list', [_raw_json(b'[]'), _state('Active')], None, None),
]


@pytest.mark.parametrize(
    'name,replies,rc,count', LAMBDA_CASES, ids=[c[0] for c in LAMBDA_CASES]
)
def test_lambda_function_active_waiter(
    name, replies, rc, count, adv_run, adv_signature
):
    adv_signature(f'response/waiter/rest-json/{name}')
    kwargs = {'replies': list(replies), 'timeout': 60, 'request_cap': 10}
    result = adv_run(list(LAMBDA_WAIT), **kwargs)
    extra = []
    if result.rc not in (0, None) and rc != 0:
        extra.append(
            finding(
                'Waiter FunctionActiveV2 failed' not in result.stderr
                and result.rc == 255,
                'R21',
                'a failed waiter did not say "Waiter FunctionActiveV2 '
                'failed"',
            )
        )
    if rc is None:
        expect = Expect(rc={0, 255}, max_requests=len(replies))
    else:
        expect = Expect(rc=rc, min_requests=count, max_requests=count)
    verdict(adv_run, result, expect, extra=extra, rerun=kwargs)


def _user():
    return {
        'Path': '/',
        'UserName': 'u',
        'UserId': 'AIDAADVERSARIAL0000001',
        'Arn': 'arn:aws:iam::123456789012:user/u',
        'CreateDate': '2020-01-01T00:00:00Z',
    }


def _no_such_entity():
    return Reply(
        {'Error': {'Code': 'NoSuchEntity', 'Message': 'no user'}}, status=404
    )


IAM_CASES = [
    ('exists-first', [Reply({'User': _user()})], 0, 1),
    (
        'no-such-entity-twice-then-exists',
        [_no_such_entity(), _no_such_entity(), Reply({'User': _user()})],
        0,
        3,
    ),
    (
        'unmodeled-error',
        [Reply({'Error': {'Code': 'Weird', 'Message': 'm'}}, status=400)],
        255,
        1,
    ),
    (
        'error-code-case-variant',
        [
            Reply(
                {'Error': {'Code': 'nosuchentity', 'Message': 'm'}}, status=404
            )
        ],
        255,
        1,
    ),
    (
        'throttled-then-exists',
        [
            Reply(
                {'Error': {'Code': 'Throttling', 'Message': 'm'}}, status=400
            ),
            Reply({'User': _user()}),
        ],
        0,
        2,
    ),
]


@pytest.mark.parametrize(
    'name,replies,rc,count', IAM_CASES, ids=[c[0] for c in IAM_CASES]
)
def test_iam_user_exists_waiter(
    name, replies, rc, count, adv_run, adv_signature
):
    adv_signature(f'response/waiter/query/{name}')
    kwargs = {
        'replies': list(replies),
        'timeout': 60,
        'request_cap': 10,
        'env': {'AWS_MAX_ATTEMPTS': '2'},
    }
    result = adv_run(list(IAM_WAIT), **kwargs)
    verdict(
        adv_run,
        result,
        Expect(rc=rc, min_requests=count, max_requests=count),
        rerun=kwargs,
    )


def test_vpc_exists_waiter_max_attempts(adv_run, adv_signature):
    adv_signature('response/waiter/ec2/max-attempts-exceeded')
    reply = Reply(
        {'Error': {'Code': 'InvalidVpcID.NotFound', 'Message': 'm'}},
        status=400,
    )
    kwargs = {'replies': reply, 'timeout': 60, 'request_cap': 10}
    result = adv_run(list(VPC_WAIT), **kwargs)
    verdict(
        adv_run,
        result,
        Expect(rc=255, min_requests=5, max_requests=5),
        extra=[
            finding(
                'Max attempts exceeded' not in result.stderr,
                'R21',
                'waiter exhaustion not reported as "Max attempts exceeded"',
            )
        ],
        rerun=kwargs,
    )
