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
"""Tests for ``aws amplifygen3 backend user [list|get|delete]``.

The signed edge (``auth_admin_core``) runs over a recording stand-in for the
HTTP session, so the tests see the exact requests: method, URL, body and
the SigV4 ``Authorization`` header. The leaves run through ``_run_main``.
"""

import argparse
import io
import json
import unittest
from unittest.mock import MagicMock, call, patch
from urllib.parse import urlsplit

from botocore.credentials import Credentials
from botocore.exceptions import EndpointConnectionError, ReadTimeoutError

from awscli.customizations.amplifygen3 import auth_admin_core
from awscli.customizations.amplifygen3 import user_core as user_mod_core
from awscli.customizations.amplifygen3.backend import _auth_admin
from awscli.customizations.amplifygen3.backend import user as user_mod
from awscli.customizations.amplifygen3.backend.command import BackendCommand
from awscli.customizations.amplifygen3.backend.user import (
    BackendUserCommand,
    UserCreateCommand,
    UserDeleteCommand,
    UserEditCommand,
    UserGetCommand,
    UserListCommand,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    AmplifyServiceError,
    AuthError,
    NetworkError,
    SelectionCancelled,
    UnknownOutcomeError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_FAILURE_RC,
    SERVICE_NOT_AUTHORIZED_RC,
    SERVICE_NOT_FOUND_RC,
    SERVICE_VALIDATION_RC,
)
from tests.unit.customizations.amplifygen3 import fake_auth_admin_http

_Response = fake_auth_admin_http.FakeResponse
_RecordingHttp = fake_auth_admin_http.RecordingHttp
_query = fake_auth_admin_http.query_of

_HOST = 'bakery-main.us-east-2.prod.backend.example.aws'
_URL = f'https://{_HOST}'
_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-west-2:123456789012:app/bakery/environment/'
    'production/branch/main'
)
_ROSIE = {
    'id': 'u' * 32,
    'email': 'rosie@example.com',
    'name': 'Rosie',
    'emailVerified': True,
    'role': 'user',
    'banned': False,
    'createdAt': '2026-10-30T20:39:03.800Z',
    'updatedAt': '2026-10-30T20:39:03.800Z',
}
_ROSIE_TWO = dict(_ROSIE, id='v' * 32, email='rosie2@example.com')


def _client(*responses):
    http = _RecordingHttp(*responses)
    client = auth_admin_core.AuthAdminClient(
        Credentials('AKID', 'SECRET'),
        _URL,
        'us-east-2',
        http=http,
        refusal=_auth_admin.BRANCH_REFUSAL,
        signature_refusal=_auth_admin.signature_refusal(_URL),
    )
    return client, http


class TestSigningRegion(unittest.TestCase):
    def test_the_hosts_rightmost_region_label(self):
        self.assertEqual(
            _auth_admin.signing_region(_HOST, 'us-west-2'),
            'us-east-2',
        )
        # A backend named like a region is left of the real one.
        self.assertEqual(
            _auth_admin.signing_region(
                'eu-west-1.us-east-2.prod.backend.example.aws',
                'x',
            ),
            'us-east-2',
        )

    def test_no_region_label_falls_back(self):
        for host in ('localhost', 'my-service-2.example.com'):
            with self.subTest(host=host):
                self.assertEqual(
                    _auth_admin.signing_region(host, 'us-west-2'),
                    'us-west-2',
                )


class TestCheckedBackendUrl(unittest.TestCase):
    def test_a_bare_https_endpoint(self):
        for url in (_URL, _URL + '/'):
            with self.subTest(url=url):
                self.assertEqual(_auth_admin.checked_backend_url(url), _URL)

    def test_a_url_with_a_path_is_refused(self):
        with self.assertRaises(ValidationError) as cm:
            _auth_admin.checked_backend_url('https://bakery.example.com/rest')
        self.assertIn('has a path', str(cm.exception))

    def test_plain_http_is_refused(self):
        with self.assertRaises(ValidationError):
            _auth_admin.checked_backend_url(f'http://{_HOST}')


class TestResolveBackend(unittest.TestCase):
    def _args(self, **overrides):
        base = dict(app=None, env='production', branch_arn=None)
        base.update(overrides)
        return argparse.Namespace(**base)

    def test_branch_arn_names_the_branch_get_branch_reads(self):
        api = MagicMock()
        api.get_branch.return_value = {'Backend': {'Url': _URL + '/'}}
        url, region, label = _auth_admin.resolve_backend(
            api,
            self._args(branch_arn=_BRANCH_ARN),
        )
        api.get_branch.assert_called_once_with('bakery', 'production', 'main')
        self.assertEqual(
            (url, region, label), (_URL, 'us-east-2', _BRANCH_ARN)
        )

    def test_app_and_env_resolve_through_list_branches(self):
        api = MagicMock()
        api.get_branch.return_value = {'Backend': {'Url': _URL}}
        with patch.object(
            _auth_admin,
            'resolve_branch_arn',
            return_value=(_BRANCH_ARN, 'bakery'),
        ) as resolve:
            _, _, label = _auth_admin.resolve_backend(api, self._args())
        resolve.assert_called_once()
        self.assertEqual(label, "environment 'production' of app 'bakery'")

    def test_branch_name_names_the_branch_and_the_label_says_so(self):
        api = MagicMock()
        api.get_branch.return_value = {
            'BranchArn': _BRANCH_ARN,
            'Backend': {'Url': _URL},
        }
        url, _, label = _auth_admin.resolve_backend(
            api, self._args(app='bakery', branch_name='main')
        )
        self.assertEqual(url, _URL)
        self.assertEqual(
            label,
            "branch 'main' of environment 'production' of app 'bakery'",
        )

    def test_a_branch_name_the_environment_lacks_stops_the_command(self):
        api = MagicMock()
        api.get_branch.side_effect = AmplifyResourceNotFoundError(
            'The specified branch does not exist.'
        )
        api.list_branches.return_value = [{'BranchArn': _BRANCH_ARN}]
        with self.assertRaises(AmplifyResourceNotFoundError) as cm:
            _auth_admin.resolve_backend(
                api, self._args(app='bakery', branch_name='nope')
            )
        self.assertIn("no branch named 'nope'", str(cm.exception))
        self.assertIn('Its branches: main.', str(cm.exception))

    def test_a_branch_name_that_differs_from_the_arn_stops_the_command(self):
        api = MagicMock()
        with self.assertRaises(ValidationError) as cm:
            _auth_admin.resolve_backend(
                api,
                self._args(branch_arn=_BRANCH_ARN, branch_name='other'),
            )
        self.assertIn('name different branches', str(cm.exception))
        api.get_branch.assert_not_called()

    def test_a_branch_without_a_backend_url_is_not_found(self):
        api = MagicMock()
        api.get_branch.return_value = {'BranchArn': _BRANCH_ARN}
        with self.assertRaises(AmplifyResourceNotFoundError) as cm:
            _auth_admin.resolve_backend(
                api, self._args(branch_arn=_BRANCH_ARN)
            )
        self.assertIn('no backend URL yet', str(cm.exception))

    def test_the_host_without_a_region_signs_for_the_arns(self):
        api = MagicMock()
        api.get_branch.return_value = {'Backend': {'Url': 'https://b.example'}}
        _, region, _ = _auth_admin.resolve_backend(
            api,
            self._args(branch_arn=_BRANCH_ARN),
        )
        self.assertEqual(region, 'us-west-2')


class TestAuthAdminClient(unittest.TestCase):
    def test_list_users_is_a_signed_get_sorted_by_email(self):
        client, http = _client(_Response(200, {'users': [_ROSIE], 'total': 1}))
        users, total = client.list_users(
            limit=10,
            offset=0,
            search_field='email',
            search_value='rosie+cakes@example.com',
        )
        self.assertEqual((users, total), ([_ROSIE], 1))
        [request] = http.requests
        self.assertEqual(request.method, 'GET')
        self.assertEqual(
            urlsplit(request.url).path,
            '/auth/admin/list-users',
        )
        self.assertEqual(urlsplit(request.url).hostname, _HOST)
        self.assertEqual(
            _query(request),
            {
                'limit': '10',
                'offset': '0',
                'sortBy': 'email',
                'sortDirection': 'asc',
                'searchField': 'email',
                'searchValue': 'rosie+cakes@example.com',
            },
        )
        # The query is encoded as SigV4 canonicalizes it: '+' and '@' are
        # percent-encoded, so the signed string is the one sent.
        self.assertIn('rosie%2Bcakes%40example.com', request.url)
        auth = request.headers['Authorization']
        self.assertTrue(auth.startswith('AWS4-HMAC-SHA256 '))
        self.assertIn('/us-east-2/amplifygen3/aws4_request', auth)
        self.assertIn('Credential=AKID/', auth)
        self.assertIn('host', auth)
        self.assertIn('X-Amz-Date', request.headers)
        self.assertNotIn('apikey', {k.lower() for k in request.headers})

    def test_session_credentials_carry_their_token(self):
        http = _RecordingHttp(_Response(200, {'users': [], 'total': 0}))
        client = auth_admin_core.AuthAdminClient(
            Credentials('AKID', 'SECRET', 'TOKEN'),
            _URL,
            'us-east-2',
            http=http,
            refusal=_auth_admin.BRANCH_REFUSAL,
        )
        client.list_users(limit=1, offset=0)
        self.assertEqual(
            http.requests[0].headers['X-Amz-Security-Token'],
            'TOKEN',
        )

    def test_list_all_users_pages_until_the_total(self):
        client, http = _client(
            _Response(200, {'users': [_ROSIE, _ROSIE_TWO], 'total': 3}),
            _Response(200, {'users': [dict(_ROSIE, id='w' * 32)], 'total': 3}),
        )
        users, total = client.list_all_users(page_size=2)
        self.assertEqual((len(users), total), (3, 3))
        self.assertEqual(
            [_query(r)['offset'] for r in http.requests],
            ['0', '2'],
        )

    def test_list_all_users_stops_on_an_empty_page(self):
        # The total moved under the listing (a user deleted meanwhile).
        client, http = _client(
            _Response(200, {'users': [_ROSIE], 'total': 5}),
            _Response(200, {'users': [], 'total': 1}),
        )
        users, _ = client.list_all_users(page_size=1)
        self.assertEqual(len(users), 1)
        self.assertEqual(len(http.requests), 2)

    def test_find_user_by_email_picks_the_exact_match(self):
        client, http = _client(
            _Response(200, {'users': [_ROSIE, _ROSIE_TWO], 'total': 2}),
        )
        self.assertEqual(
            client.find_user_by_email('Rosie@Example.com'), _ROSIE
        )
        query = _query(http.requests[0])
        self.assertEqual(query['searchOperator'], 'starts_with')
        self.assertEqual(query['searchValue'], 'rosie@example.com')

    def test_find_user_by_email_with_no_exact_match_is_not_found(self):
        client, _ = _client(
            _Response(200, {'users': [_ROSIE_TWO], 'total': 1})
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.find_user_by_email('rosie@example.com')

    def test_get_user_of_an_unknown_id_is_not_found(self):
        client, http = _client(_Response(404, {'error': 'user not found'}))
        with self.assertRaises(AmplifyResourceNotFoundError) as cm:
            client.get_user('nope')
        self.assertIn("id 'nope'", str(cm.exception))
        self.assertEqual(_query(http.requests[0]), {'id': 'nope'})

    def test_remove_user_posts_the_id_signed(self):
        client, http = _client(_Response(200, {'success': True}))
        client.remove_user(_ROSIE['id'])
        [request] = http.requests
        self.assertEqual(request.method, 'POST')
        self.assertEqual(urlsplit(request.url).path, '/auth/admin/remove-user')
        self.assertEqual(json.loads(request.body), {'userId': _ROSIE['id']})
        self.assertIn('content-type', request.headers['Authorization'])

    def test_a_refused_signature_names_the_account_and_action(self):
        for status, payload in (
            (403, {'code': 'forbidden', 'message': 'not allowed'}),
            (401, {'message': 'invalid credential'}),
            (401, {'code': 'session_expired'}),
            (401, {}),
        ):
            with self.subTest(status=status, payload=payload):
                client, _ = _client(
                    _Response(
                        status, payload, headers={'x-request-id': 'req-1'}
                    ),
                )
                with self.assertRaises(AuthError) as cm:
                    client.list_users(limit=1, offset=0)
                self.assertEqual(
                    str(cm.exception),
                    _auth_admin.BRANCH_REFUSAL[0],
                )
                self.assertIn('get-caller-identity', cm.exception.hint)
                self.assertEqual(cm.exception.request_id, 'req-1')
                self.assertEqual(cm.exception.status, status)

    def test_a_401_with_no_json_body_is_a_refusal(self):
        response = _Response(401, {})
        response.content = b'Unauthorized'
        client, _ = _client(response)
        with self.assertRaises(AuthError) as cm:
            client.list_users(limit=1, offset=0)
        self.assertEqual(str(cm.exception), _auth_admin.BRANCH_REFUSAL[0])

    def test_an_unverified_signature_names_the_host_not_the_account(self):
        client, _ = _client(
            _Response(
                401,
                {
                    'code': 'invalid_credential',
                    'message': 'The request signature is not valid for this '
                    'backend.',
                },
                headers={'x-request-id': 'req-1'},
            ),
        )
        with self.assertRaises(AuthError) as cm:
            client.list_users(limit=1, offset=0)
        self.assertEqual(
            str(cm.exception),
            f'The backend at {_HOST} could not verify the request signature.',
        )
        self.assertIsNone(cm.exception.hint)
        self.assertEqual(cm.exception.request_id, 'req-1')
        self.assertEqual(cm.exception.status, 401)
        self.assertEqual(cm.exception.exit_code, SERVICE_NOT_AUTHORIZED_RC)

    def test_invalid_credential_on_a_403_is_a_refusal(self):
        client, _ = _client(_Response(403, {'code': 'invalid_credential'}))
        with self.assertRaises(AuthError) as cm:
            client.list_users(limit=1, offset=0)
        self.assertEqual(str(cm.exception), _auth_admin.BRANCH_REFUSAL[0])

    def test_without_a_signature_refusal_invalid_credential_is_a_refusal(self):
        client = auth_admin_core.AuthAdminClient(
            Credentials('AKID', 'SECRET'),
            _URL,
            'us-east-2',
            http=_RecordingHttp(
                _Response(401, {'code': 'invalid_credential'}),
            ),
            refusal=_auth_admin.BRANCH_REFUSAL,
        )
        with self.assertRaises(AuthError) as cm:
            client.list_users(limit=1, offset=0)
        self.assertEqual(str(cm.exception), _auth_admin.BRANCH_REFUSAL[0])

    def test_a_backend_answer_exits_with_the_service_code(self):
        # The backend answered, so the service-side exit code applies, not
        # the one for the same class raised by the CLI before any call.
        for status, payload, error, rc in (
            (401, {}, AuthError, SERVICE_NOT_AUTHORIZED_RC),
            (400, {'error': 'bad'}, ValidationError, SERVICE_VALIDATION_RC),
            (500, {}, AmplifyServiceError, SERVICE_FAILURE_RC),
        ):
            with self.subTest(status=status):
                client, _ = _client(_Response(status, payload))
                with self.assertRaises(error) as cm:
                    client.list_users(limit=1, offset=0)
                self.assertEqual(cm.exception.status, status)
                self.assertEqual(cm.exception.exit_code, rc)

    def test_a_bad_request_carries_the_backends_reason(self):
        client, _ = _client(_Response(400, {'error': 'limit must be ...'}))
        with self.assertRaises(ValidationError) as cm:
            client.list_users(limit=1, offset=0)
        self.assertIn('limit must be', str(cm.exception))

    def test_a_server_failure_is_retryable(self):
        client, _ = _client(_Response(503, {}))
        with self.assertRaises(AmplifyServiceError) as cm:
            client.list_users(limit=1, offset=0)
        self.assertTrue(cm.exception.retryable)

    def test_an_unreachable_backend_is_a_network_error(self):
        client, _ = _client(EndpointConnectionError(endpoint_url=_URL))
        with self.assertRaises(NetworkError) as cm:
            client.list_users(limit=1, offset=0)
        self.assertTrue(cm.exception.retryable)

    def test_a_read_timeout_on_remove_user_is_an_unknown_outcome(self):
        # The request went out, so the user may already be deleted: no
        # invitation to retry.
        client, _ = _client(ReadTimeoutError(endpoint_url=_URL))
        with self.assertRaises(UnknownOutcomeError) as cm:
            client.remove_user(_ROSIE['id'])
        self.assertIsNone(cm.exception.retryable)


def _globals(output=None):
    return argparse.Namespace(
        region=None,
        endpoint_url=None,
        output=output,
        query=None,
    )


def _args(**overrides):
    base = dict(
        app=None,
        env='production',
        branch_arn=None,
        branch_name=None,
        id=None,
        email=None,
        name=None,
        max_results=None,
        yes=False,
        new_email=None,
        email_verified=False,
        password=False,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def _run(command_cls, args, parsed_globals=None):
    cmd = command_cls(MagicMock())
    stdout, stderr = io.StringIO(), io.StringIO()
    with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
        rc = cmd._run_main(args, parsed_globals or _globals())
    return rc, stdout.getvalue(), stderr.getvalue()


class _LeafCase(unittest.TestCase):
    """A leaf over a mocked admin client, so only the leaf's logic runs."""

    def setUp(self):
        self.client = MagicMock()
        patcher = patch.object(
            user_mod.BRANCH,
            'connect',
            return_value=(
                self.client,
                "environment 'production' of app 'bakery'",
            ),
        )
        self.admin_client = patcher.start()
        self.addCleanup(patcher.stop)


class TestUserList(_LeafCase):
    def test_human_output(self):
        self.client.list_all_users.return_value = ([_ROSIE, _ROSIE_TWO], 2)
        rc, out, _ = _run(UserListCommand, _args())
        self.assertEqual(rc, 0)
        self.assertIn(
            "Sign-in users in environment 'production' of app 'bakery' (2):",
            out,
        )
        self.assertEqual(
            out.splitlines()[1].split(),
            [
                'ID',
                'EMAIL',
                'EMAIL',
                'STATUS',
                'UPDATED',
                'AT',
                'NAME',
                'NOTE',
            ],
        )
        self.assertIn('rosie@example.com', out)
        self.assertIn('verified', out)
        # No Next section, as other list commands.
        self.assertNotIn('Next:', out)

    def test_updated_column_shows_the_update_time(self):
        edited = dict(
            _ROSIE,
            createdAt='2026-10-30T20:39:03Z',
            updatedAt='2026-11-02T08:15:00Z',
        )
        never_updated = dict(_ROSIE_TWO)
        del never_updated['updatedAt']
        self.client.list_all_users.return_value = (
            [edited, never_updated],
            2,
        )
        with patch.object(
            user_mod_core,
            'format_timestamp',
            side_effect=lambda v: f'<{v}>',
        ):
            rc, out, _ = _run(UserListCommand, _args())
        self.assertEqual(rc, 0)
        rows = out.splitlines()[2:]
        self.assertIn('<2026-11-02T08:15:00Z>', rows[0])
        self.assertNotIn('2026-10-30', rows[0])
        # A user with no update time shows its creation time.
        self.assertIn(f"<{_ROSIE_TWO['createdAt']}>", rows[1])

    def test_json_output(self):
        self.client.list_all_users.return_value = ([_ROSIE], 1)
        rc, out, _ = _run(UserListCommand, _args(), _globals(output='json'))
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload['Total'], 1)
        self.assertEqual(payload['Items'][0]['Email'], 'rosie@example.com')
        self.assertEqual(payload['Items'][0]['Id'], _ROSIE['id'])
        self.assertTrue(payload['Items'][0]['EmailVerified'])

    def test_email_search_is_forwarded(self):
        self.client.list_all_users.return_value = ([], 0)
        rc, out, _ = _run(UserListCommand, _args(email='@example.com'))
        self.assertEqual(rc, 0)
        self.client.list_all_users.assert_called_once_with(
            page_size=100,
            search_field='email',
            search_value='@example.com',
            search_operator='contains',
        )
        self.assertIn("with email containing '@example.com'", out)

    def test_no_search_sends_no_operator(self):
        self.client.list_all_users.return_value = ([], 0)
        _run(UserListCommand, _args())
        self.client.list_all_users.assert_called_once_with(
            page_size=100,
            search_field=None,
            search_value=None,
            search_operator=None,
        )

    def test_email_and_name_together_are_refused_before_any_call(self):
        rc, _, err = _run(UserListCommand, _args(email='a', name='b'))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--email or --name', err)
        self.admin_client.assert_not_called()

    def test_max_results_out_of_range_is_refused(self):
        rc, _, err = _run(UserListCommand, _args(max_results='101'))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('between 1 and 100', err)
        self.admin_client.assert_not_called()


class TestUserGet(_LeafCase):
    def test_by_email(self):
        self.client.find_user_by_email.return_value = _ROSIE
        rc, out, _ = _run(
            UserGetCommand,
            _args(email='rosie@example.com'),
            _globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Id'], _ROSIE['id'])
        self.client.get_user.assert_not_called()

    def test_by_id(self):
        self.client.get_user.return_value = _ROSIE
        rc, out, _ = _run(UserGetCommand, _args(id=_ROSIE['id']))
        self.assertEqual(rc, 0)
        self.assertRegex(out, r'(?m)^Email: +rosie@example\.com$')
        # Every value starts in one column, after the longest label.
        columns = {
            len(line) - len(line.split(':', 1)[1].lstrip())
            for line in out.splitlines()
        }
        self.assertEqual(columns, {len('EmailStatus: ')})
        self.client.get_user.assert_called_once_with(_ROSIE['id'])

    def test_human_view_words_the_email_status_as_the_list_does(self):
        for verified, word in ((True, 'verified'), (False, 'unverified')):
            with self.subTest(verified=verified):
                self.client.get_user.return_value = dict(
                    _ROSIE,
                    emailVerified=verified,
                )
                rc, out, _ = _run(UserGetCommand, _args(id=_ROSIE['id']))
                self.assertEqual(rc, 0)
                self.assertRegex(out, rf'(?m)^EmailStatus: +{word}$')
                self.assertNotIn('EmailVerified', out)

    def test_human_view_leaves_out_the_ban_reason(self):
        self.client.get_user.return_value = dict(
            _ROSIE,
            banned=True,
            banReason='spam',
        )
        rc, out, _ = _run(UserGetCommand, _args(id=_ROSIE['id']))
        self.assertEqual(rc, 0)
        self.assertRegex(out, r'(?m)^Banned: +yes$')
        self.assertNotIn('BanReason', out)
        self.assertNotIn('spam', out)

    def test_human_view_words_banned_as_yes_or_no(self):
        for banned, word in ((True, 'yes'), (False, 'no')):
            with self.subTest(banned=banned):
                self.client.get_user.return_value = dict(
                    _ROSIE,
                    banned=banned,
                )
                rc, out, _ = _run(UserGetCommand, _args(id=_ROSIE['id']))
                self.assertEqual(rc, 0)
                self.assertRegex(out, rf'(?m)^Banned: +{word}$')
                self.assertNotIn('True', out)
                self.assertNotIn('False', out)

    def test_human_view_labels_the_times_as_their_json_keys(self):
        # Two different times, so each label is pinned to its own field.
        self.client.get_user.return_value = dict(
            _ROSIE,
            updatedAt='2026-11-02T08:15:00Z',
        )
        with patch.object(
            user_mod_core,
            'format_timestamp',
            side_effect=lambda v: f'<{v}>',
        ):
            rc, out, _ = _run(UserGetCommand, _args(id=_ROSIE['id']))
        self.assertEqual(rc, 0)
        self.assertRegex(
            out,
            rf"(?m)^CreatedAt: +<{_ROSIE['createdAt']}>$",
        )
        self.assertRegex(out, r'(?m)^UpdatedAt: +<2026-11-02T08:15:00Z>$')

    def test_json_view_keeps_ban_reason_and_email_verified(self):
        view = user_mod_core.user_view(
            dict(
                _ROSIE,
                emailVerified=False,
                banReason='spam',
            )
        )
        self.assertIs(view['EmailVerified'], False)
        self.assertEqual(view['BanReason'], 'spam')
        self.assertNotIn('EmailStatus', view)
        self.assertEqual(view['CreatedAt'], _ROSIE['createdAt'])
        self.assertNotIn('Created', view)

    def test_needs_exactly_one_of_id_or_email(self):
        # Neither is refused only in CI; outside it, the user is picked.
        for overrides in ({}, {'id': 'x', 'email': 'y@z'}):
            with (
                self.subTest(**overrides),
                patch.dict('os.environ', {'CI': 'true'}),
            ):
                rc, _, err = _run(UserGetCommand, _args(**overrides))
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertIn('exactly one of --id or --email', err)
        self.admin_client.assert_not_called()

    def test_an_unknown_user_is_not_found(self):
        self.client.find_user_by_email.side_effect = (
            AmplifyResourceNotFoundError("No sign-in user has the email 'x'.")
        )
        rc, _, err = _run(UserGetCommand, _args(email='x'))
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('No sign-in user', err)


class TestUserDelete(_LeafCase):
    def test_yes_deletes_by_email(self):
        self.client.find_user_by_email.return_value = _ROSIE
        rc, out, _ = _run(
            UserDeleteCommand,
            _args(email='rosie@example.com', yes=True),
        )
        self.assertEqual(rc, 0)
        self.client.remove_user.assert_called_once_with(_ROSIE['id'])
        self.assertIn('Deleted sign-in user rosie@example.com', out)

    def test_confirmed_prompt_deletes(self):
        self.client.get_user.return_value = _ROSIE
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='y'),
        ):
            env.pop('CI', None)
            rc, _, err = _run(UserDeleteCommand, _args(id=_ROSIE['id']))
        self.assertEqual(rc, 0)
        self.assertIn(f"Delete the sign-in user with id '{_ROSIE['id']}'", err)
        self.assertIn("environment 'production'", err)
        self.client.remove_user.assert_called_once_with(_ROSIE['id'])

    def test_the_prompt_names_a_branch_given_by_name(self):
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='n'),
        ):
            env.pop('CI', None)
            rc, _, err = _run(
                UserDeleteCommand,
                _args(email='rosie@example.com', branch_name='main'),
            )
        self.assertEqual(rc, 0)
        self.assertIn("branch 'main' of environment 'production'", err)

    def test_declined_prompt_sends_nothing(self):
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='n'),
        ):
            env.pop('CI', None)
            rc, out, _ = _run(
                UserDeleteCommand, _args(email='rosie@example.com')
            )
        self.assertEqual(rc, 0)
        self.assertIn('was not deleted', out)
        self.admin_client.assert_not_called()

    def test_declined_prompt_json_output(self):
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='n'),
        ):
            env.pop('CI', None)
            rc, out, _ = _run(
                UserDeleteCommand,
                _args(email='rosie@example.com'),
                _globals(output='json'),
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload['Email'], 'rosie@example.com')
        self.assertFalse(payload['deleted'])

    def test_ci_without_yes_is_refused_before_any_call(self):
        with patch.dict('os.environ', {'CI': 'true'}):
            rc, _, err = _run(
                UserDeleteCommand, _args(email='rosie@example.com')
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--yes', err)
        self.admin_client.assert_not_called()


_CORE = 'awscli.customizations.amplifygen3.user_core'


class TestUserPicker(_LeafCase):
    """Without --id or --email, outside CI, the user is picked from one
    page of the backend's users."""

    def _pick(self, user=_ROSIE_TWO):
        return patch(f'{_CORE}.pick_required_option', return_value=user)

    def test_get_picks_from_one_list_call(self):
        self.client.list_users.return_value = ([_ROSIE, _ROSIE_TWO], 2)
        with self._pick() as pick:
            rc, out, _ = _run(UserGetCommand, _args(), _globals(output='json'))
        self.assertEqual(rc, 0)
        self.client.list_users.assert_called_once_with(limit=100, offset=0)
        title, rows = pick.call_args.args
        self.assertEqual(title, 'Select the sign-in user to show:')
        self.assertEqual(
            list(rows),
            [
                f"rosie@example.com ({_ROSIE['id']})",
                f"rosie2@example.com ({_ROSIE_TWO['id']})",
            ],
        )
        self.assertEqual(json.loads(out)['Id'], _ROSIE_TWO['id'])
        # The picked user is shown as listed: no second read.
        self.client.get_user.assert_not_called()
        self.client.find_user_by_email.assert_not_called()

    def test_more_users_than_one_call_lists_asks_for_the_email(self):
        self.client.list_users.return_value = ([_ROSIE], 150)
        self.client.find_user_by_email.return_value = _ROSIE
        with (
            self._pick() as pick,
            patch('builtins.input', return_value='rosie@example.com'),
        ):
            rc, _, err = _run(UserGetCommand, _args())
        self.assertEqual(rc, 0)
        pick.assert_not_called()
        self.assertIn('the email of the user to show', err)
        self.assertIn('has 150 users', err)
        self.client.find_user_by_email.assert_called_once_with(
            'rosie@example.com',
        )

    def test_no_users_is_not_found(self):
        self.client.list_users.return_value = ([], 0)
        with self._pick() as pick:
            rc, _, err = _run(UserGetCommand, _args())
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('No sign-in users in', err)
        pick.assert_not_called()

    def test_cancelling_the_pick_ends_the_command(self):
        self.client.list_users.return_value = ([_ROSIE], 1)
        with patch(
            f'{_CORE}.pick_required_option',
            side_effect=SelectionCancelled('Selection cancelled.'),
        ):
            rc, _, err = _run(UserDeleteCommand, _args())
        self.assertNotEqual(rc, 0)
        self.assertIn('Selection cancelled', err)
        self.client.remove_user.assert_not_called()

    def test_delete_confirms_the_picked_user_by_email(self):
        self.client.list_users.return_value = ([_ROSIE], 1)
        with self._pick(_ROSIE), patch('builtins.input', return_value='y'):
            rc, out, err = _run(UserDeleteCommand, _args())
        self.assertEqual(rc, 0)
        self.assertIn(
            "Delete the sign-in user with email 'rosie@example.com'",
            err,
        )
        self.client.remove_user.assert_called_once_with(_ROSIE['id'])
        self.client.find_user_by_email.assert_not_called()
        # One connection for the pick and the delete.
        self.admin_client.assert_called_once()
        self.assertIn('Deleted sign-in user rosie@example.com', out)

    def test_delete_declined_after_the_pick_deletes_nothing(self):
        self.client.list_users.return_value = ([_ROSIE], 1)
        with self._pick(_ROSIE), patch('builtins.input', return_value='n'):
            rc, out, _ = _run(UserDeleteCommand, _args())
        self.assertEqual(rc, 0)
        self.assertIn('was not deleted', out)
        self.client.remove_user.assert_not_called()


class TestUserEditPicker(_LeafCase):
    """With no change flag, outside CI, ``edit`` shows the user's settings
    and asks which to change; the answers run as the flags would."""

    def _edit(self, rows, replies=(), password='new-horse-battery', **args):
        replies = iter(replies)
        with (
            patch(f'{_CORE}.select', return_value=set(rows)) as select,
            patch('builtins.input', lambda *a: next(replies)),
            patch(f'{_CORE}.secret_prompt', return_value=password),
        ):
            result = _run(UserEditCommand, _args(**args))
        return result, select

    def test_the_menu_shows_the_current_settings(self):
        self.client.get_user.return_value = _ROSIE
        (rc, out, _), select = self._edit([], id=_ROSIE['id'])
        self.assertEqual(rc, 0)
        title, rows = select.call_args.args
        self.assertEqual(title, 'Select what to change for rosie@example.com:')
        self.assertEqual(
            rows,
            [
                '--name: Rosie',
                '--new-email: rosie@example.com',
                '--email-verified: verified',
                '--password: (hidden)',
            ],
        )
        self.assertTrue(select.call_args.kwargs['multi'])
        self.assertEqual(out, 'No changes.\n')
        self.client.update_user.assert_not_called()
        self.client.set_user_password.assert_not_called()

    def test_a_picked_name_is_one_update(self):
        self.client.get_user.return_value = _ROSIE
        self.client.update_user.return_value = dict(_ROSIE, name='Rosie Q')
        (rc, out, err), _ = self._edit(
            ['--name: Rosie'],
            replies=['Rosie Q'],
            id=_ROSIE['id'],
        )
        self.assertEqual(rc, 0)
        self.assertIn('New value for --name: ', err)
        self.client.update_user.assert_called_once_with(
            _ROSIE['id'],
            {'name': 'Rosie Q'},
        )
        self.client.set_user_password.assert_not_called()
        self.assertIn('Updated sign-in user rosie@example.com', out)

    def test_new_email_verified_and_password_run_as_their_flags(self):
        self.client.find_user_by_email.return_value = _ROSIE
        calls = MagicMock()
        self.client.set_user_password.side_effect = lambda *a: calls(
            'password', *a
        )
        self.client.update_user.side_effect = lambda *a: (
            calls('update', *a) or dict(_ROSIE, email='rq@x.com')
        )
        (rc, _, _), _ = self._edit(
            [
                '--new-email: rosie@example.com',
                '--email-verified: verified',
                '--password: (hidden)',
            ],
            replies=['rq@x.com'],
            email='rosie@example.com',
        )
        self.assertEqual(rc, 0)
        # The password first, as with the flags.
        self.assertEqual(
            calls.call_args_list,
            [
                call('password', _ROSIE['id'], 'new-horse-battery'),
                call(
                    'update',
                    _ROSIE['id'],
                    {'email': 'rq@x.com', 'emailVerified': True},
                ),
            ],
        )

    def test_blank_answers_are_no_change(self):
        self.client.get_user.return_value = _ROSIE
        (rc, out, _), _ = self._edit(
            ['--name: Rosie', '--new-email: rosie@example.com'],
            replies=['', ''],
            id=_ROSIE['id'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, 'No changes.\n')
        self.client.update_user.assert_not_called()

    def test_cancelling_the_menu_is_no_change(self):
        self.client.get_user.return_value = _ROSIE
        with patch(
            f'{_CORE}.select',
            side_effect=SelectionCancelled('cancelled'),
        ):
            rc, out, _ = _run(UserEditCommand, _args(id=_ROSIE['id']))
        self.assertEqual(rc, 0)
        self.assertEqual(out, 'No changes.\n')

    def test_neither_user_nor_change_picks_both_from_one_connection(self):
        self.client.list_users.return_value = ([_ROSIE], 1)
        self.client.update_user.return_value = dict(_ROSIE, name='Rosie Q')
        with patch(f'{_CORE}.pick_required_option', return_value=_ROSIE):
            (rc, _, _), _ = self._edit(['--name: Rosie'], replies=['Rosie Q'])
        self.assertEqual(rc, 0)
        self.client.get_user.assert_not_called()
        self.client.find_user_by_email.assert_not_called()
        self.client.update_user.assert_called_once_with(
            _ROSIE['id'],
            {'name': 'Rosie Q'},
        )
        self.admin_client.assert_called_once()

    def test_a_change_flag_without_a_user_picks_only_the_user(self):
        self.client.list_users.return_value = ([_ROSIE], 1)
        self.client.update_user.return_value = dict(_ROSIE, name='Rosie Q')
        with (
            patch(f'{_CORE}.pick_required_option', return_value=_ROSIE),
            patch(f'{_CORE}.select') as select,
        ):
            rc, _, _ = _run(UserEditCommand, _args(name='Rosie Q'))
        self.assertEqual(rc, 0)
        select.assert_not_called()
        self.client.update_user.assert_called_once_with(
            _ROSIE['id'],
            {'name': 'Rosie Q'},
        )

    def test_ci_with_no_change_is_refused_before_any_call(self):
        with patch.dict('os.environ', {'CI': 'true'}):
            rc, _, err = _run(UserEditCommand, _args(id=_ROSIE['id']))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('No changes requested', err)
        self.admin_client.assert_not_called()


class TestUserCreateEmailPrompt(_LeafCase):
    """Without --email, ``create`` asks for it outside CI."""

    def test_the_typed_email_is_the_new_users(self):
        self.client.create_user.return_value = dict(_ROSIE, email='new@x.com')
        with (
            patch('builtins.input', return_value=' new@x.com '),
            patch(f'{_CORE}.secret_prompt', return_value='pw-123456'),
        ):
            rc, _, err = _run(UserCreateCommand, _args())
        self.assertEqual(rc, 0)
        self.assertIn('Enter the email of the new user', err)
        self.client.create_user.assert_called_once_with(
            email='new@x.com',
            password='pw-123456',
            name='new',
            email_verified=False,
        )

    def test_ci_without_email_is_refused_before_any_call(self):
        with patch.dict('os.environ', {'CI': 'true'}):
            rc, _, err = _run(UserCreateCommand, _args())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--email is required', err)
        self.admin_client.assert_not_called()

    def test_email_is_documented_as_required(self):
        table = UserCreateCommand(MagicMock())._build_arg_table()
        self.assertFalse(table['email'].required)
        self.assertTrue(table['email']._DOCUMENT_AS_REQUIRED)


class TestUserEndToEnd(unittest.TestCase):
    """``list`` from the leaf down to the signed request, over the real edge."""

    def test_list_signs_with_the_sessions_credentials(self):
        api = MagicMock()
        api.get_branch.return_value = {'Backend': {'Url': _URL}}
        http = _RecordingHttp(_Response(200, {'users': [_ROSIE], 'total': 1}))
        cmd = UserListCommand(MagicMock())
        cmd._session.get_credentials.return_value = Credentials(
            'AKID', 'SECRET'
        )
        stdout = io.StringIO()
        with (
            patch.object(user_mod, 'AmplifyApiClient', return_value=api),
            patch.object(user_mod, 'validate_aws_credentials'),
            patch.object(auth_admin_core, 'URLLib3Session', return_value=http),
            patch('sys.stdout', stdout),
        ):
            rc = cmd._run_main(
                _args(branch_arn=_BRANCH_ARN),
                _globals(output='json'),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout.getvalue())['Total'], 1)
        [request] = http.requests
        self.assertEqual(urlsplit(request.url).hostname, _HOST)
        self.assertIn(
            'Credential=AKID/',
            request.headers['Authorization'],
        )
        self.assertIn(
            '/us-east-2/amplifygen3/aws4_request',
            request.headers['Authorization'],
        )

    def test_an_unverified_signature_does_not_blame_the_account(self):
        api = MagicMock()
        api.get_branch.return_value = {'Backend': {'Url': _URL}}
        http = _RecordingHttp(_Response(401, {'code': 'invalid_credential'}))
        cmd = UserListCommand(MagicMock())
        cmd._session.get_credentials.return_value = Credentials(
            'AKID', 'SECRET'
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(user_mod, 'AmplifyApiClient', return_value=api),
            patch.object(user_mod, 'validate_aws_credentials'),
            patch.object(auth_admin_core, 'URLLib3Session', return_value=http),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(_args(branch_arn=_BRANCH_ARN), _globals())
        self.assertEqual(rc, SERVICE_NOT_AUTHORIZED_RC)
        err = stderr.getvalue()
        self.assertIn(
            f'The backend at {_HOST} could not verify the request signature.',
            err,
        )
        self.assertNotIn('AWS account', err)
        self.assertNotIn('get-caller-identity', err)


class TestBackendUserGroup(unittest.TestCase):
    def test_subcommands(self):
        self.assertEqual(
            [s['name'] for s in BackendUserCommand.SUBCOMMANDS],
            ['create', 'delete', 'edit', 'get', 'list'],
        )

    def test_registered_under_backend(self):
        self.assertIn(
            BackendUserCommand,
            [s['command_class'] for s in BackendCommand.SUBCOMMANDS],
        )

    def test_every_leaf_takes_the_branch_target_not_the_backend_branch(self):
        for entry in BackendUserCommand.SUBCOMMANDS:
            command = entry['command_class']
            table = command(MagicMock())._build_arg_table()
            self.assertIn('branch-arn', table, command.NAME)
            self.assertIn('env', table, command.NAME)
            self.assertNotIn('backend-branch-arn', table, command.NAME)
