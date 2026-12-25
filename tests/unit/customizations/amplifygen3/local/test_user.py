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
"""Tests for ``aws amplifygen3 local backend user [list|get|delete]``.

The local twin of ``backend user``. The leaves run through ``_run_main``
against a project directory whose amplify.local.json names the local
stack, over a recording stand-in for the HTTP session, so the tests see the
exact requests the local gateway would get.
"""

import argparse
import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from botocore.credentials import Credentials
from botocore.exceptions import ConnectionClosedError, EndpointConnectionError

from awscli.customizations.amplifygen3.auth_admin_core import AuthAdminClient
from awscli.customizations.amplifygen3.backend import _db as cloud_db
from awscli.customizations.amplifygen3.backend import user as cloud_user
from awscli.customizations.amplifygen3.backend._auth_admin import (
    BRANCH_REFUSAL,
)
from awscli.customizations.amplifygen3.backend.command import BackendCommand
from awscli.customizations.amplifygen3.backend.user import (
    UserListCommand as CloudUserListCommand,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_FAILURE_RC,
    SERVICE_NOT_AUTHORIZED_RC,
    SERVICE_NOT_FOUND_RC,
    SERVICE_VALIDATION_RC,
    UNKNOWN_OUTCOME_RC,
    UNREACHABLE_RC,
)
from awscli.customizations.amplifygen3.local import user as local_user
from awscli.customizations.amplifygen3.local.backend import (
    LocalBackendCommand,
)
from awscli.customizations.amplifygen3.local.db import _leaf as local_db
from tests.unit.customizations.amplifygen3 import fake_auth_admin_http

_Response = fake_auth_admin_http.FakeResponse
_RecordingHttp = fake_auth_admin_http.RecordingHttp
_query = fake_auth_admin_http.query_of

_ENDPOINT = 'http://localhost:3001'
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


def _subcommands(group):
    return {s['name']: s['command_class'] for s in group.SUBCOMMANDS}


def _user_group(test):
    """The ``local backend user`` group, or a failed assertion."""
    groups = _subcommands(LocalBackendCommand)
    test.assertIn('user', groups, 'local backend has no user command')
    return groups['user']


def _leaf(test, name):
    """The ``local backend user <name>`` class, or a failed assertion."""
    leaves = _subcommands(_user_group(test))
    test.assertIn(name, leaves, f'local backend user has no {name} command')
    return leaves[name]


def _globals(output=None):
    return argparse.Namespace(
        region=None,
        endpoint_url=None,
        output=output,
        query=None,
    )


def _args(**overrides):
    # No --app, --env or --branch-arn: a leaf that read one would raise.
    base = dict(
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


class _ProjectCase(unittest.TestCase):
    """A project directory with a local stack recorded in amplify.local.json."""

    endpoint = _ENDPOINT

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, cwd)
        if self.endpoint is not None:
            with open('amplify.local.json', 'w') as f:
                json.dump({'local': {'endpoint': self.endpoint}}, f)
        self.session = MagicMock()

    def run_leaf(self, name, args, *responses, output=None):
        """``(rc, stdout, stderr, http)`` of one leaf run over ``responses``."""
        http = _RecordingHttp(*responses)
        cmd = _leaf(self, name)(self.session)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch(
                'botocore.httpsession.URLLib3Session.send',
                new=lambda _self, request: http.send(request),
            ),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(args, _globals(output))
        return rc, stdout.getvalue(), stderr.getvalue(), http


class TestLocalUserList(_ProjectCase):
    def test_lists_the_local_stacks_users_signed_without_aws_credentials(self):
        rc, out, _, http = self.run_leaf(
            'list',
            _args(),
            _Response(200, {'users': [_ROSIE], 'total': 1}),
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out),
            {
                'Items': [
                    {
                        'Id': _ROSIE['id'],
                        'Email': 'rosie@example.com',
                        'Name': 'Rosie',
                        'EmailVerified': True,
                        'Role': 'user',
                        'Banned': False,
                        'CreatedAt': _ROSIE['createdAt'],
                        'UpdatedAt': _ROSIE['updatedAt'],
                    }
                ],
                'Total': 1,
            },
        )
        [request] = http.requests
        self.assertEqual(request.method, 'GET')
        self.assertEqual(
            request.url.split('?')[0],
            f'{_ENDPOINT}/auth/admin/list-users',
        )
        self.assertEqual(_query(request)['sortBy'], 'email')
        authorization = request.headers['Authorization']
        self.assertTrue(authorization.startswith('AWS4-HMAC-SHA256 '))
        self.assertIn('/amplifygen3/aws4_request', authorization)
        # The local gateway checks only that a request is signed: no AWS
        # credentials are read, and none are needed.
        self.session.get_credentials.assert_not_called()

    def test_human_output_names_the_local_stack(self):
        rc, out, _, _ = self.run_leaf(
            'list',
            _args(),
            _Response(200, {'users': [_ROSIE], 'total': 1}),
        )
        self.assertEqual(rc, 0)
        self.assertIn('Sign-in users in the local stack', out)
        self.assertIn(_ENDPOINT, out)
        self.assertIn('rosie@example.com', out)
        # No Next section, as other list commands.
        self.assertNotIn('Next:', out)

    def test_email_search_is_forwarded(self):
        _, _, _, http = self.run_leaf(
            'list',
            _args(email='ros'),
            _Response(200, {'users': [_ROSIE], 'total': 1}),
        )
        query = _query(http.requests[0])
        self.assertEqual(query['searchField'], 'email')
        self.assertEqual(query['searchValue'], 'ros')
        self.assertEqual(query['searchOperator'], 'contains')

    def test_an_empty_stack_says_so(self):
        rc, out, _, _ = self.run_leaf(
            'list',
            _args(),
            _Response(200, {'users': [], 'total': 0}),
        )
        self.assertEqual(rc, 0)
        self.assertIn('No sign-in users in the local stack', out)

    def test_the_same_answer_renders_as_the_cloud_leaf_renders_it(self):
        answer = {'users': [_ROSIE], 'total': 1}
        _, local_out, _, _ = self.run_leaf(
            'list',
            _args(),
            _Response(200, answer),
            output='json',
        )
        http = _RecordingHttp(_Response(200, answer))
        client = AuthAdminClient(
            Credentials('AKID', 'SECRET'),
            'https://b.example.aws',
            'us-east-2',
            http=http,
            refusal=BRANCH_REFUSAL,
        )
        stdout = io.StringIO()
        with (
            patch.object(
                cloud_user.BRANCH,
                'connect',
                return_value=(client, 'the branch'),
            ),
            patch('sys.stdout', stdout),
        ):
            rc = CloudUserListCommand(MagicMock())._run_main(
                argparse.Namespace(
                    **vars(_args()), app=None, env=None, branch_arn=None
                ),
                _globals('json'),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(local_out), json.loads(stdout.getvalue()))


class TestLocalUserGet(_ProjectCase):
    def test_by_email_picks_the_exact_match(self):
        other = dict(_ROSIE, id='v' * 32, email='rosie2@example.com')
        rc, out, _, http = self.run_leaf(
            'get',
            _args(email='Rosie@Example.com'),
            _Response(200, {'users': [_ROSIE, other], 'total': 2}),
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Id'], _ROSIE['id'])
        self.assertEqual(
            _query(http.requests[0])['searchOperator'], 'starts_with'
        )

    def test_by_id(self):
        rc, out, _, http = self.run_leaf(
            'get',
            _args(id=_ROSIE['id']),
            _Response(200, {'user': _ROSIE}),
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Email'], 'rosie@example.com')
        self.assertEqual(_query(http.requests[0]), {'id': _ROSIE['id']})

    def test_an_unknown_id_is_not_found(self):
        rc, _, err, _ = self.run_leaf(
            'get',
            _args(id='nobody'),
            _Response(404, {'error': 'user not found'}),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("No sign-in user has id 'nobody'", err)

    def test_needs_exactly_one_of_id_or_email_before_any_request(self):
        # In CI; outside it, neither flag lists the users to pick from.
        with patch.dict('os.environ', {'CI': 'true'}):
            rc, _, err, http = self.run_leaf('get', _args())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('exactly one of --id or --email', err)
        self.assertEqual(http.requests, [])


class TestLocalUserDelete(_ProjectCase):
    def test_yes_deletes_by_email(self):
        rc, out, _, http = self.run_leaf(
            'delete',
            _args(email='rosie@example.com', yes=True),
            _Response(200, {'users': [_ROSIE], 'total': 1}),
            _Response(200, {'success': True}),
        )
        self.assertEqual(rc, 0)
        lookup, remove = http.requests
        self.assertEqual(
            remove.url,
            f'{_ENDPOINT}/auth/admin/remove-user',
        )
        self.assertEqual(json.loads(remove.body), {'userId': _ROSIE['id']})
        self.assertIn('Authorization', remove.headers)
        self.assertIn(
            'Deleted sign-in user rosie@example.com',
            out,
        )
        self.assertIn('from the local stack', out)

    def test_json_output_matches_the_cloud_leaf(self):
        rc, out, _, _ = self.run_leaf(
            'delete',
            _args(id=_ROSIE['id'], yes=True),
            _Response(200, {'user': _ROSIE}),
            _Response(200, {'success': True}),
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out),
            {
                'Id': _ROSIE['id'],
                'Email': 'rosie@example.com',
                'deleted': True,
            },
        )

    def test_the_prompt_names_the_local_stack(self):
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='y'),
        ):
            env.pop('CI', None)
            rc, _, err, http = self.run_leaf(
                'delete',
                _args(id=_ROSIE['id']),
                _Response(200, {'user': _ROSIE}),
                _Response(200, {'success': True}),
            )
        self.assertEqual(rc, 0)
        self.assertIn(
            f"Delete the sign-in user with id '{_ROSIE['id']}' from the "
            'local stack?',
            err,
        )
        self.assertEqual(len(http.requests), 2)

    def test_declined_prompt_sends_nothing(self):
        with (
            patch.dict('os.environ', {}, clear=False) as env,
            patch('builtins.input', return_value='n'),
        ):
            env.pop('CI', None)
            rc, out, _, http = self.run_leaf(
                'delete',
                _args(email='rosie@example.com'),
            )
        self.assertEqual(rc, 0)
        self.assertIn('was not deleted', out)
        self.assertEqual(http.requests, [])

    def test_ci_without_yes_is_refused_before_any_request(self):
        with patch.dict('os.environ', {'CI': 'true'}):
            rc, _, err, http = self.run_leaf(
                'delete',
                _args(email='rosie@example.com'),
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--yes', err)
        self.assertEqual(http.requests, [])


def _stdin(text):
    """A piped standard input holding ``text`` (not a terminal)."""
    return patch('sys.stdin', io.StringIO(text))


class TestLocalUserCreate(_ProjectCase):
    def test_creates_a_user_with_the_piped_password(self):
        with _stdin('correct-horse-battery\n'):
            rc, out, _, http = self.run_leaf(
                'create',
                _args(email='rosie@example.com', name='Rosie'),
                _Response(200, {'user': _ROSIE}),
                output='json',
            )
        self.assertEqual(rc, 0)
        [request] = http.requests
        self.assertEqual(request.method, 'POST')
        self.assertEqual(request.url, f'{_ENDPOINT}/auth/admin/create-user')
        self.assertIn('Authorization', request.headers)
        self.assertEqual(
            json.loads(request.body),
            {
                'email': 'rosie@example.com',
                'name': 'Rosie',
                'password': 'correct-horse-battery',
            },
        )
        self.assertEqual(json.loads(out)['Id'], _ROSIE['id'])

    def test_the_name_defaults_to_the_emails_local_part(self):
        with _stdin('correct-horse-battery'):
            _, _, _, http = self.run_leaf(
                'create',
                _args(email='rosie@example.com'),
                _Response(200, {'user': _ROSIE}),
            )
        self.assertEqual(json.loads(http.requests[0].body)['name'], 'rosie')

    def test_email_verified_marks_the_new_user_verified(self):
        with _stdin('correct-horse-battery'):
            _, _, _, http = self.run_leaf(
                'create',
                _args(email='rosie@example.com', email_verified=True),
                _Response(200, {'user': dict(_ROSIE, emailVerified=True)}),
            )
        self.assertEqual(
            json.loads(http.requests[0].body)['data'],
            {'emailVerified': True},
        )

    def test_human_output_names_the_user_and_the_local_stack(self):
        with _stdin('correct-horse-battery'):
            rc, out, _, _ = self.run_leaf(
                'create',
                _args(email='rosie@example.com'),
                _Response(200, {'user': _ROSIE}),
            )
        self.assertEqual(rc, 0)
        self.assertIn(
            f"Created sign-in user rosie@example.com ({_ROSIE['id']}) in the "
            'local stack',
            out,
        )
        self.assertNotIn('correct-horse-battery', out)

    def test_an_empty_password_is_refused_before_any_request(self):
        for leaf, args in (
            ('create', _args(email='rosie@example.com')),
            ('edit', _args(id=_ROSIE['id'], password=True)),
        ):
            with self.subTest(leaf=leaf), _stdin(''):
                rc, _, err, http = self.run_leaf(leaf, args)
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertIn('A password is required', err)
                self.assertEqual(http.requests, [])

    def test_ci_on_a_terminal_says_to_pipe_the_password_to_this_command(self):
        tty = MagicMock()
        tty.isatty.return_value = True
        with patch('sys.stdin', tty), patch.dict('os.environ', {'CI': 'true'}):
            rc, _, err, http = self.run_leaf(
                'create',
                _args(email='rosie@example.com'),
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('aws amplifygen3 local backend user create', err)
        self.assertNotIn('var set', err)
        self.assertEqual(http.requests, [])

    def test_the_backends_refusal_is_its_reason(self):
        with _stdin('correct-horse-battery'):
            rc, _, err, _ = self.run_leaf(
                'create',
                _args(email='rosie@example.com'),
                _Response(
                    400, {'error': 'user already exists; use another email'}
                ),
            )
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        self.assertIn('user already exists', err)


class TestLocalUserEdit(_ProjectCase):
    def test_no_change_is_refused_before_any_request(self):
        # In CI; outside it, no change flag opens the picker (below).
        with patch.dict('os.environ', {'CI': 'true'}):
            rc, _, err, http = self.run_leaf('edit', _args(id=_ROSIE['id']))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('No changes requested', err)
        self.assertEqual(http.requests, [])

    def test_no_change_flag_picks_the_user_and_the_change(self):
        # The local twin shares the picker: neither --id nor a change flag
        # lists the stack's users, then asks what to change.
        renamed = dict(_ROSIE, name='Rosie Q')
        with (
            patch(
                'awscli.customizations.amplifygen3.user_core.pick_required_option',
                side_effect=lambda title, rows: next(iter(rows.values())),
            ),
            patch(
                'awscli.customizations.amplifygen3.user_core.select',
                return_value={'--name: Rosie'},
            ),
            patch('builtins.input', return_value='Rosie Q'),
        ):
            rc, out, err, http = self.run_leaf(
                'edit',
                _args(),
                _Response(200, {'users': [_ROSIE], 'total': 1}),
                _Response(200, {'user': renamed}),
                output='json',
            )
        self.assertEqual(rc, 0, err)
        listing, update = http.requests
        self.assertEqual(
            listing.url.split('?')[0],
            f'{_ENDPOINT}/auth/admin/list-users',
        )
        self.assertEqual(
            json.loads(update.body),
            {
                'userId': _ROSIE['id'],
                'data': {'name': 'Rosie Q'},
            },
        )
        self.assertEqual(json.loads(out)['Name'], 'Rosie Q')

    def test_renames_the_user_found_by_email(self):
        renamed = dict(_ROSIE, name='Rosie Q')
        rc, out, _, http = self.run_leaf(
            'edit',
            _args(email='rosie@example.com', name='Rosie Q'),
            _Response(200, {'users': [_ROSIE], 'total': 1}),
            _Response(200, {'user': renamed}),
            output='json',
        )
        self.assertEqual(rc, 0)
        _, update = http.requests
        self.assertEqual(update.url, f'{_ENDPOINT}/auth/admin/update-user')
        self.assertEqual(
            json.loads(update.body),
            {
                'userId': _ROSIE['id'],
                'data': {'name': 'Rosie Q'},
            },
        )
        self.assertEqual(json.loads(out)['Name'], 'Rosie Q')

    def test_by_id_the_change_is_one_update_with_no_lookup(self):
        rc, _, _, http = self.run_leaf(
            'edit',
            _args(
                id=_ROSIE['id'],
                new_email='rq@example.com',
                email_verified=True,
            ),
            _Response(200, {'user': dict(_ROSIE, email='rq@example.com')}),
        )
        self.assertEqual(rc, 0)
        [update] = http.requests
        self.assertEqual(update.url, f'{_ENDPOINT}/auth/admin/update-user')
        self.assertEqual(
            json.loads(update.body)['data'],
            {
                'email': 'rq@example.com',
                'emailVerified': True,
            },
        )

    def test_a_new_email_is_unverified_unless_said_otherwise(self):
        _, _, _, http = self.run_leaf(
            'edit',
            _args(id=_ROSIE['id'], new_email='rq@example.com'),
            _Response(200, {'user': dict(_ROSIE, email='rq@example.com')}),
        )
        self.assertEqual(
            json.loads(http.requests[0].body)['data'],
            {
                'email': 'rq@example.com',
                'emailVerified': False,
            },
        )

    def test_a_blank_change_is_refused_before_any_request(self):
        for args in (
            _args(id=_ROSIE['id'], new_email='  '),
            _args(id=_ROSIE['id'], name=''),
        ):
            with self.subTest(args=args):
                rc, _, err, http = self.run_leaf('edit', args)
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertIn('must not be blank', err)
                self.assertEqual(http.requests, [])

    def test_a_refused_password_leaves_the_other_changes_unsent(self):
        with _stdin('short'):
            rc, _, err, http = self.run_leaf(
                'edit',
                _args(id=_ROSIE['id'], name='Rosie Q', password=True),
                _Response(
                    400, {'error': 'password must be at least 8 characters'}
                ),
            )
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        self.assertIn('at least 8 characters', err)
        [reset] = http.requests
        self.assertEqual(
            reset.url, f'{_ENDPOINT}/auth/admin/set-user-password'
        )

    def test_ctrl_d_at_the_prompt_is_a_clean_refusal(self):
        tty = MagicMock()
        tty.isatty.return_value = True
        with (
            patch('sys.stdin', tty),
            patch.dict('os.environ', {}, clear=False) as env,
            patch('getpass.getpass', side_effect=EOFError),
        ):
            env.pop('CI', None)
            rc, _, err, http = self.run_leaf(
                'edit',
                _args(id=_ROSIE['id'], password=True),
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('no password provided', err)
        self.assertEqual(http.requests, [])

    def test_ci_on_a_terminal_names_the_password_flag(self):
        tty = MagicMock()
        tty.isatty.return_value = True
        with patch('sys.stdin', tty), patch.dict('os.environ', {'CI': 'true'}):
            rc, _, err, _ = self.run_leaf(
                'edit',
                _args(id=_ROSIE['id'], password=True),
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'aws amplifygen3 local backend user edit ... --password', err
        )

    def test_password_sets_the_piped_password(self):
        with _stdin('new-horse-battery\n'):
            rc, out, _, http = self.run_leaf(
                'edit',
                _args(id=_ROSIE['id'], password=True),
                _Response(200, {'user': _ROSIE}),
                _Response(200, {'success': True}),
            )
        self.assertEqual(rc, 0)
        _, reset = http.requests
        self.assertEqual(
            reset.url, f'{_ENDPOINT}/auth/admin/set-user-password'
        )
        self.assertEqual(
            json.loads(reset.body),
            {
                'userId': _ROSIE['id'],
                'newPassword': 'new-horse-battery',
            },
        )
        self.assertIn('Updated sign-in user rosie@example.com', out)
        self.assertNotIn('new-horse-battery', out)

    def test_an_unknown_user_is_not_found(self):
        rc, _, err, http = self.run_leaf(
            'edit',
            _args(id='nobody', name='x'),
            _Response(404, {'error': 'user not found'}),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("No sign-in user has id 'nobody'", err)
        self.assertEqual(len(http.requests), 1)


class TestNoLocalStack(_ProjectCase):
    endpoint = None

    def test_a_project_with_no_local_stack_is_a_config_error(self):
        rc, _, err, http = self.run_leaf('list', _args())
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('aws amplifygen3 local run', err)
        self.assertEqual(http.requests, [])


class TestMalformedLocalStack(_ProjectCase):
    endpoint = 8443

    def test_a_non_text_endpoint_is_no_local_stack(self):
        rc, _, err, http = self.run_leaf('list', _args())
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('No local stack configured', err)
        self.assertEqual(http.requests, [])


class TestLocalStackDown(_ProjectCase):
    def test_a_stack_that_does_not_answer_points_at_local_status(self):
        rc, _, err, _ = self.run_leaf(
            'list',
            _args(),
            EndpointConnectionError(endpoint_url=_ENDPOINT),
        )
        self.assertEqual(rc, UNREACHABLE_RC)
        self.assertIn(f'Could not reach the backend at {_ENDPOINT}', err)
        self.assertIn('aws amplifygen3 local status', err)

    def test_a_reset_during_delete_says_to_check_before_retrying(self):
        rc, _, err, _ = self.run_leaf(
            'delete',
            _args(id=_ROSIE['id'], yes=True),
            _Response(200, {'user': _ROSIE}),
            ConnectionClosedError(endpoint_url=_ENDPOINT),
        )
        self.assertEqual(rc, UNKNOWN_OUTCOME_RC)
        self.assertIn(f'The backend at {_ENDPOINT} did not answer.', err)
        self.assertNotIn('in time', err)
        self.assertIn('Check whether the change took effect', err)

    def test_a_refusal_does_not_ask_for_aws_credentials(self):
        rc, _, err, _ = self.run_leaf(
            'list',
            _args(),
            _Response(401, {'message': 'unauthorized'}),
        )
        self.assertEqual(rc, SERVICE_NOT_AUTHORIZED_RC)
        self.assertIn('The local stack refused the signed request', err)
        self.assertNotIn('AWS account', err)
        self.assertNotIn('get-caller-identity', err)

    def test_invalid_credential_is_the_local_refusal(self):
        rc, _, err, _ = self.run_leaf(
            'list',
            _args(),
            _Response(401, {'code': 'invalid_credential'}),
        )
        self.assertEqual(rc, SERVICE_NOT_AUTHORIZED_RC)
        self.assertIn('The local stack refused the signed request', err)
        self.assertNotIn('could not verify', err)


def _db_refusal():
    return _Response(
        503,
        {
            'code': 'DATABASE_UNAVAILABLE',
            'message': 'The database is not taking connections right now.',
        },
        headers={'Retry-After': '2'},
    )


class TestLocalDatabaseRefusal(_ProjectCase):
    """A 503 refusal is waited out on stderr; stdout keeps only the result."""

    def run_leaf(self, *args, **kwargs):
        with patch(
            'awscli.customizations.amplifygen3.auth_admin_core.time.sleep'
        ) as sleep:
            result = super().run_leaf(*args, **kwargs)
        self.sleeps = [c.args[0] for c in sleep.call_args_list]
        return result

    def test_list_waits_then_prints_the_same_json(self):
        page = _Response(200, {'users': [_ROSIE], 'total': 1})
        _, direct, _, _ = self.run_leaf('list', _args(), page, output='json')
        page = _Response(200, {'users': [_ROSIE], 'total': 1})
        rc, out, err, http = self.run_leaf(
            'list', _args(), _db_refusal(), page, output='json'
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, direct)
        self.assertEqual(len(http.requests), 2)
        self.assertEqual(self.sleeps, [2])
        self.assertEqual(
            err,
            "The backend's database is not taking connections "
            '(DATABASE_UNAVAILABLE); retrying in 2 s.\n',
        )

    def test_a_refusal_that_outlasts_the_budget_says_what_and_when(self):
        rc, out, err, _ = self.run_leaf(
            'list', _args(), *[_db_refusal() for _ in range(16)]
        )
        self.assertEqual(rc, SERVICE_FAILURE_RC)
        self.assertEqual(out, '')
        self.assertIn(
            'The backend failed list-users (HTTP 503 DATABASE_UNAVAILABLE): '
            'The database is not taking connections right now.',
            err,
        )
        self.assertIn('The command retried for 30 s. Retry in 2 s.', err)
        self.assertEqual(sum(self.sleeps), 30)

    def test_create_already_exists_after_a_retry_names_the_local_get(self):
        with _stdin('correct-horse-battery'):
            rc, _, err, _ = self.run_leaf(
                'create',
                _args(email='rosie@example.com'),
                _db_refusal(),
                _Response(400, {'error': 'user already exists'}),
            )
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        self.assertIn(
            'aws amplifygen3 local backend user get --email rosie@example.com',
            err,
        )
        self.assertIn('may have created the user', err)

    def test_create_already_exists_without_a_retry_has_no_such_hint(self):
        with _stdin('correct-horse-battery'):
            rc, _, err, _ = self.run_leaf(
                'create',
                _args(email='rosie@example.com'),
                _Response(400, {'error': 'user already exists'}),
            )
        self.assertEqual(rc, SERVICE_VALIDATION_RC)
        self.assertNotIn('may have created the user', err)
        self.assertEqual(self.sleeps, [])


class TestLocalBackendUserGroup(unittest.TestCase):
    def test_the_same_verbs_as_backend_user(self):
        self.assertEqual(
            [s['name'] for s in _user_group(self).SUBCOMMANDS],
            [s['name'] for s in cloud_user.BackendUserCommand.SUBCOMMANDS],
        )

    def test_no_leaf_takes_a_cloud_target(self):
        for name, command in _subcommands(_user_group(self)).items():
            table = command(MagicMock())._build_arg_table()
            for cloud_arg in ('app', 'env', 'branch-arn'):
                self.assertNotIn(cloud_arg, table, name)

    def test_each_leaf_takes_the_cloud_leafs_other_arguments(self):
        cloud = _subcommands(cloud_user.BackendUserCommand)
        for name, command in _subcommands(_user_group(self)).items():
            local_args = set(command(MagicMock())._build_arg_table())
            cloud_args = set(cloud[name](MagicMock())._build_arg_table())
            self.assertEqual(
                local_args,
                cloud_args - {'app', 'env', 'branch-arn'},
                name,
            )


class TestTheAuthSchemaRefusalPointsAtTheUserCommand(unittest.TestCase):
    """``db query`` on ``auth."user"`` is refused by design; the note says what
    to run instead, on each target its own twin."""

    def test_local_db_names_local_backend_user(self):
        self.assertIn(
            'aws amplifygen3 local backend user',
            local_db.PRIVILEGE_NOTE,
        )

    def test_cloud_db_names_backend_user(self):
        note = cloud_db.CLOUD_PRIVILEGE_NOTE
        self.assertIn('aws amplifygen3 backend user', note)
        self.assertNotIn('local backend user', note)

    def test_notes_name_every_user_verb(self):
        for note, group in (
            (cloud_db.CLOUD_PRIVILEGE_NOTE, cloud_user.BackendUserCommand),
            (local_db.PRIVILEGE_NOTE, local_user.LocalBackendUserCommand),
        ):
            for verb in (sub['name'] for sub in group.SUBCOMMANDS):
                with self.subTest(group=group.__name__, verb=verb):
                    self.assertRegex(note, rf'\b{verb}\b')


class TestTheBackendGroupHelpNamesEveryUserVerb(unittest.TestCase):
    """The ``backend`` group's help and its ``user`` summary list the verbs
    ``backend user`` has, so a new verb cannot stay unadvertised there."""

    def test_description_and_summary(self):
        summary = next(
            sub['summary']
            for sub in BackendCommand.SUBCOMMANDS
            if sub['name'] == 'user'
        )
        for verb in (
            sub['name'] for sub in cloud_user.BackendUserCommand.SUBCOMMANDS
        ):
            with self.subTest(verb=verb):
                self.assertRegex(BackendCommand.DESCRIPTION, rf'\b{verb}\b')
                self.assertRegex(summary.lower(), rf'\b{verb}\b')


if __name__ == '__main__':
    unittest.main()
