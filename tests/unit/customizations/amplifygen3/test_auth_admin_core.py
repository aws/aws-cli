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
"""Tests for how ``AuthAdminClient`` reports a 5xx and re-sends a refusal.

Shared by both ``user`` targets. The client runs over a recording stand-in
for the HTTP session, with an injected clock, sleep and notice sink, so no
test waits.
"""

import unittest
from email.utils import formatdate
from unittest.mock import patch

from botocore.auth import SigV4Auth
from botocore.credentials import Credentials
from botocore.exceptions import EndpointConnectionError, ReadTimeoutError

from awscli.customizations.amplifygen3 import auth_admin_core
from awscli.customizations.amplifygen3.auth_admin_core import (
    MAX_DETAIL_LENGTH,
    MAX_RETRY_WAIT_SECONDS,
    MIN_RETRY_WAIT_SECONDS,
    RETRY_BUDGET_SECONDS,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyServiceError,
    NetworkError,
    UnknownOutcomeError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import SERVICE_FAILURE_RC
from tests.unit.customizations.amplifygen3 import fake_auth_admin_http

_Response = fake_auth_admin_http.FakeResponse
_RecordingHttp = fake_auth_admin_http.RecordingHttp

_URL = 'https://bakery-main.us-east-2.prod.backend.example.aws'
_NOW = 1_800_000_000.0
_UNAVAILABLE_TEXT = (
    'The database is not taking connections right now. Retry after the '
    'Retry-After delay.'
)
_ROSIE = {'id': 'u' * 32, 'email': 'rosie@example.com', 'name': 'Rosie'}
_GET_COMMAND = 'aws amplifygen3 backend user get --env production'


def _refusal(code='DATABASE_UNAVAILABLE', retry_after='2', **headers):
    if retry_after is not None:
        headers['Retry-After'] = retry_after
    return _Response(
        503, {'code': code, 'message': _UNAVAILABLE_TEXT}, headers=headers
    )


class _Clock:
    """A wall clock that only ``sleep`` moves, recording each sleep."""

    def __init__(self):
        self.now = _NOW
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _Case(unittest.TestCase):
    def client(self, *responses, get_user_command=_GET_COMMAND):
        self.http = _RecordingHttp(*responses)
        self.clock = _Clock()
        self.notices = []
        return auth_admin_core.AuthAdminClient(
            Credentials('AKID', 'SECRET'),
            _URL,
            'us-east-2',
            http=self.http,
            refusal=('refused', None),
            get_user_command=get_user_command,
            _sleep=self.clock.sleep,
            _now=self.clock.time,
            _notify=self.notices.append,
        )

    def list_error(self, *responses):
        client = self.client(*responses)
        with self.assertRaises(AmplifyServiceError) as cm:
            client.list_users(limit=1, offset=0)
        return cm.exception


class TestServerFailureMessage(_Case):
    def test_names_the_route_status_code_and_message(self):
        client = self.client(_refusal(retry_after=None))
        with self.assertRaises(AmplifyServiceError) as cm:
            client.create_user(email='a@b.co', password='pw', name='a')
        self.assertEqual(
            str(cm.exception),
            'The backend failed create-user (HTTP 503 DATABASE_UNAVAILABLE): '
            + _UNAVAILABLE_TEXT,
        )

    def test_names_the_error_of_a_500(self):
        error = self.list_error(
            _Response(500, {'error': 'failed to list users'})
        )
        self.assertEqual(
            str(error),
            'The backend failed list-users (HTTP 500): failed to list users',
        )

    def test_a_code_without_a_message(self):
        error = self.list_error(_Response(502, {'code': 'BAD_GATEWAY'}))
        self.assertEqual(
            str(error), 'The backend failed list-users (HTTP 502 BAD_GATEWAY).'
        )

    def test_a_body_with_neither(self):
        for payload in ({}, ['not', 'an', 'object'], {'code': 7}):
            with self.subTest(payload=payload):
                error = self.list_error(_Response(500, payload))
                self.assertEqual(
                    str(error), 'The backend failed list-users (HTTP 500).'
                )

    def test_a_body_that_is_not_json(self):
        response = _Response(500, {})
        response.content = b'<html>Internal Server Error</html>'
        error = self.list_error(response)
        self.assertEqual(
            str(error), 'The backend failed list-users (HTTP 500).'
        )

    def test_the_backends_text_is_capped(self):
        error = self.list_error(_Response(500, {'error': 'x' * 5000}))
        detail = str(error).split(': ', 1)[1]
        self.assertEqual(len(detail), MAX_DETAIL_LENGTH)
        self.assertTrue(detail.endswith('...'))

    def test_control_characters_are_removed(self):
        error = self.list_error(
            _Response(
                500,
                {
                    'code': 'BAD\x1b[31mCODE',
                    'error': 'line one\nline\ttwo\x07\x1b]0;title\x07\u202e',
                },
            )
        )
        self.assertEqual(
            str(error),
            'The backend failed list-users (HTTP 500 BAD[31mCODE): '
            'line one line two]0;title',
        )

    def test_request_id_exit_code_and_class_are_kept(self):
        error = self.list_error(
            _Response(500, {'error': 'boom'}, headers={'x-request-id': 'r-1'})
        )
        self.assertEqual(error.request_id, 'r-1')
        self.assertEqual(error.status, 500)
        self.assertEqual(error.exit_code, SERVICE_FAILURE_RC)
        self.assertTrue(error.retryable)

    def test_without_retry_after_the_hint_is_retry_the_command(self):
        error = self.list_error(_Response(500, {}))
        self.assertEqual(error.hint, 'Retry the command.')

    def test_with_retry_after_the_hint_says_how_long(self):
        # A POST with an unknown body is not re-sent, so this is the first
        # answer, and the hint carries its Retry-After.
        client = self.client(
            _Response(503, {'error': 'busy'}, headers={'Retry-After': '7'})
        )
        with self.assertRaises(AmplifyServiceError) as cm:
            client.remove_user('u1')
        self.assertEqual(cm.exception.hint, 'Retry in 7 s.')
        self.assertEqual(len(self.http.requests), 1)


class TestRefusalRetry(_Case):
    def test_a_refused_create_user_is_resent_and_succeeds(self):
        client = self.client(_refusal(), _Response(200, {'user': _ROSIE}))
        user = client.create_user(email='a@b.co', password='pw', name='a')
        self.assertEqual(user, _ROSIE)
        self.assertEqual(len(self.http.requests), 2)
        self.assertEqual(self.clock.sleeps, [2])
        self.assertEqual(
            self.http.requests[0].body, self.http.requests[1].body
        )

    def test_each_attempt_is_signed_afresh(self):
        signed = []
        add_auth = SigV4Auth.add_auth

        def record(signer, request):
            add_auth(signer, request)
            signed.append(request)

        client = self.client(_refusal(), _refusal(), _Response(200, {}))
        with patch.object(SigV4Auth, 'add_auth', autospec=True) as signer:
            signer.side_effect = record
            client.remove_user('u1')
        self.assertEqual(len(self.http.requests), 3)
        self.assertEqual(len(signed), 3)
        self.assertEqual(len({id(r) for r in signed}), 3)
        for request in self.http.requests:
            self.assertIn('Authorization', request.headers)
            self.assertIn('X-Amz-Date', request.headers)

    def test_the_connection_limit_code_is_resent_too(self):
        client = self.client(
            _refusal(code='DATABASE_CONNECTION_LIMIT'),
            _Response(200, {}),
        )
        client.set_user_password('u1', 'pw')
        self.assertEqual(len(self.http.requests), 2)
        self.assertEqual(
            self.notices,
            [
                "The backend's database has no free connection "
                '(DATABASE_CONNECTION_LIMIT); retrying in 2 s.'
            ],
        )

    def test_every_route_resends_a_refusal(self):
        calls = {
            'list-users': lambda c: c.list_users(limit=1, offset=0),
            'get-user': lambda c: c.get_user('u1'),
            'create-user': lambda c: c.create_user(
                email='a@b.co', password='pw', name='a'
            ),
            'update-user': lambda c: c.update_user('u1', {'name': 'b'}),
            'set-user-password': lambda c: c.set_user_password('u1', 'pw'),
            'remove-user': lambda c: c.remove_user('u1'),
        }
        for route, call in calls.items():
            with self.subTest(route=route):
                client = self.client(_refusal(), _Response(200, {}))
                call(client)
                self.assertEqual(len(self.http.requests), 2)
                self.assertTrue(
                    self.http.requests[1]
                    .url.split('?')[0]
                    .endswith(f'/auth/admin/{route}')
                )

    def test_a_get_503_with_an_unknown_body_is_resent(self):
        client = self.client(
            _Response(
                503, {'error': 'upstream'}, headers={'Retry-After': '3'}
            ),
            _Response(200, {'user': _ROSIE}),
        )
        self.assertEqual(client.get_user('u1'), _ROSIE)
        self.assertEqual(self.clock.sleeps, [3])
        self.assertEqual(
            self.notices,
            ['The backend answered get-user with HTTP 503; retrying in 3 s.'],
        )

    def test_a_get_503_names_an_unknown_code_in_the_notice(self):
        client = self.client(
            _refusal(code='GATEWAY_BUSY'), _Response(200, {'users': []})
        )
        client.list_users(limit=1, offset=0)
        self.assertEqual(
            self.notices,
            [
                'The backend answered list-users with HTTP 503 '
                '(GATEWAY_BUSY); retrying in 2 s.'
            ],
        )

    def test_a_post_503_with_an_unknown_body_is_not_resent(self):
        for payload in ({}, {'error': 'upstream'}, {'code': 'GATEWAY_BUSY'}):
            with self.subTest(payload=payload):
                client = self.client(
                    _Response(503, payload, headers={'Retry-After': '2'})
                )
                with self.assertRaises(AmplifyServiceError):
                    client.create_user(email='a@b.co', password='pw', name='a')
                self.assertEqual(len(self.http.requests), 1)
                self.assertEqual(self.clock.sleeps, [])

    def test_no_resend_of_another_5xx(self):
        for status in (500, 502, 504):
            with self.subTest(status=status):
                error = self.list_error(
                    _Response(
                        status,
                        {'code': 'DATABASE_UNAVAILABLE'},
                        headers={'Retry-After': '2'},
                    )
                )
                self.assertEqual(error.status, status)
                self.assertEqual(len(self.http.requests), 1)
                self.assertEqual(self.notices, [])

    def test_no_resend_of_a_503_without_retry_after(self):
        error = self.list_error(_refusal(retry_after=None))
        self.assertEqual(len(self.http.requests), 1)
        self.assertEqual(error.hint, 'Retry the command.')

    def test_no_resend_after_a_connection_error(self):
        client = self.client(EndpointConnectionError(endpoint_url=_URL))
        with self.assertRaises(NetworkError):
            client.list_users(limit=1, offset=0)
        self.assertEqual(len(self.http.requests), 1)
        self.assertEqual(self.clock.sleeps, [])

    def test_no_resend_after_an_unknown_outcome(self):
        client = self.client(_refusal(), ReadTimeoutError(endpoint_url=_URL))
        with self.assertRaises(UnknownOutcomeError):
            client.remove_user('u1')
        self.assertEqual(len(self.http.requests), 2)

    def test_a_case_insensitive_retry_after_header(self):
        client = self.client(
            _refusal(retry_after=None, **{'retry-after': '4'}),
            _Response(200, {}),
        )
        client.remove_user('u1')
        self.assertEqual(self.clock.sleeps, [4])


class TestRetryAfter(_Case):
    def waits_for(self, value):
        client = self.client(_refusal(retry_after=value), _Response(200, {}))
        client.remove_user('u1')
        return self.clock.sleeps

    def test_delta_seconds(self):
        self.assertEqual(self.waits_for('5'), [5])
        self.assertEqual(self.waits_for(' 3 '), [3])

    def test_an_http_date(self):
        when = formatdate(_NOW + 6, usegmt=True)
        self.assertEqual(self.waits_for(when), [6])

    def test_an_http_date_in_the_past_waits_the_floor(self):
        when = formatdate(_NOW - 60, usegmt=True)
        self.assertEqual(self.waits_for(when), [MIN_RETRY_WAIT_SECONDS])

    def test_below_the_floor(self):
        self.assertEqual(self.waits_for('0'), [MIN_RETRY_WAIT_SECONDS])

    def test_above_the_ceiling(self):
        self.assertEqual(self.waits_for('120'), [MAX_RETRY_WAIT_SECONDS])
        when = formatdate(_NOW + 3600, usegmt=True)
        self.assertEqual(self.waits_for(when), [MAX_RETRY_WAIT_SECONDS])

    def test_a_value_with_too_many_digits_is_a_long_wait(self):
        self.assertEqual(self.waits_for('9' * 5000), [MAX_RETRY_WAIT_SECONDS])
        client = self.client(
            _Response(503, {}, headers={'Retry-After': '9' * 50})
        )
        with self.assertRaises(AmplifyServiceError) as cm:
            client.remove_user('u1')
        self.assertEqual(cm.exception.hint, 'Retry the command later.')

    def test_a_malformed_value_counts_as_absent(self):
        for value in ('soon', '-1', '1.5', '', '\u0662', 'Mon, 99 Foo 2026'):
            with self.subTest(value=value):
                client = self.client(_refusal(retry_after=value))
                with self.assertRaises(AmplifyServiceError) as cm:
                    client.remove_user('u1')
                self.assertEqual(len(self.http.requests), 1)
                self.assertEqual(cm.exception.hint, 'Retry the command.')

    def test_the_hint_keeps_a_long_retry_after(self):
        # The cap bounds the command's own waits, not the advice.
        client = self.client(
            _Response(503, {}, headers={'Retry-After': '120'})
        )
        with self.assertRaises(AmplifyServiceError) as cm:
            client.remove_user('u1')
        self.assertEqual(cm.exception.hint, 'Retry in 120 s.')


class TestRetryBudget(_Case):
    def test_stops_before_the_waits_pass_the_budget(self):
        refusals = [_refusal(retry_after='10') for _ in range(10)]
        client = self.client(*refusals)
        with self.assertRaises(AmplifyServiceError) as cm:
            client.remove_user('u1')
        self.assertEqual(self.clock.sleeps, [10, 10, 10])
        self.assertEqual(sum(self.clock.sleeps), RETRY_BUDGET_SECONDS)
        self.assertEqual(len(self.http.requests), 4)
        self.assertEqual(len(self.notices), 3)
        self.assertEqual(
            str(cm.exception),
            'The backend failed remove-user (HTTP 503 DATABASE_UNAVAILABLE): '
            + _UNAVAILABLE_TEXT,
        )
        self.assertEqual(
            cm.exception.hint, 'The command retried for 30 s. Retry in 10 s.'
        )

    def test_a_wait_that_would_pass_the_budget_is_not_taken(self):
        client = self.client(
            _refusal(retry_after='10'),
            _refusal(retry_after='10'),
            _refusal(retry_after='9'),
            _refusal(retry_after='2'),
        )
        with self.assertRaises(AmplifyServiceError) as cm:
            client.remove_user('u1')
        self.assertEqual(self.clock.sleeps, [10, 10, 9])
        self.assertEqual(len(self.http.requests), 4)
        self.assertEqual(
            cm.exception.hint, 'The command retried for 29 s. Retry in 2 s.'
        )

    def test_a_final_answer_without_retry_after_after_retries(self):
        client = self.client(_refusal(), _Response(500, {'error': 'boom'}))
        with self.assertRaises(AmplifyServiceError) as cm:
            client.remove_user('u1')
        self.assertEqual(cm.exception.status, 500)
        self.assertEqual(
            cm.exception.hint,
            'The command retried for 2 s. Retry the command.',
        )


class TestCreateUserAlreadyExists(_Case):
    def create(self, *responses, **kwargs):
        client = self.client(*responses, **kwargs)
        with self.assertRaises(ValidationError) as cm:
            client.create_user(
                email='rosie+x@example.com', password='pw', name='r'
            )
        return cm.exception

    def test_after_a_retry_the_hint_says_check_whether_it_exists(self):
        error = self.create(
            _refusal(),
            _Response(
                400, {'error': 'user already exists; use another email'}
            ),
        )
        self.assertEqual(
            str(error),
            'The backend rejected create-user: user already exists; use '
            'another email',
        )
        self.assertEqual(
            error.hint,
            'An earlier attempt of this command may have created the user '
            'before the database went away. Check whether it exists: '
            f'{_GET_COMMAND} --email rosie+x@example.com',
        )
        self.assertEqual(error.status, 400)

    def test_a_better_auth_message_after_a_retry(self):
        error = self.create(
            _refusal(),
            _Response(
                400,
                {
                    'code': 'USER_ALREADY_EXISTS_USE_ANOTHER_EMAIL',
                    'message': 'User already exists. Use another email.',
                },
            ),
        )
        self.assertIn('may have created the user', error.hint)

    def test_without_a_get_command(self):
        error = self.create(
            _refusal(),
            _Response(400, {'error': 'user already exists'}),
            get_user_command=None,
        )
        self.assertTrue(
            error.hint.endswith('Check whether it exists before you retry.')
        )

    def test_the_email_is_quoted_for_the_shell(self):
        client = self.client(
            _refusal(), _Response(400, {'error': 'user already exists'})
        )
        with self.assertRaises(ValidationError) as cm:
            client.create_user(email="o'brien@x.co", password='pw', name='o')
        self.assertTrue(
            cm.exception.hint.endswith(
                f"{_GET_COMMAND} --email 'o'\"'\"'brien@x.co'"
            )
        )

    def test_no_hint_without_a_retry(self):
        error = self.create(_Response(400, {'error': 'user already exists'}))
        self.assertIsNone(error.hint)

    def test_no_hint_for_another_rejection_after_a_retry(self):
        error = self.create(
            _refusal(), _Response(400, {'error': 'password too short'})
        )
        self.assertIsNone(error.hint)


if __name__ == '__main__':
    unittest.main()
