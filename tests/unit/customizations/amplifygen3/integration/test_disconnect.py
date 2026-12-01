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
"""Unit tests for ``IntegrationDisconnectCommand``."""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.integration import (
    AmplifyIntegrationCommand,
)
from awscli.customizations.amplifygen3.integration.disconnect import (
    IntegrationDisconnectCommand,
)
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand

_INTEGRATION_ARN = (
    'arn:aws:amplifygen3:us-west-2:123456789012:'
    'integration-configuration/my_db'
)
_ENVIRONMENT_ARN = (
    'arn:aws:amplifygen3:us-west-2:123456789012:app/my_app/environment/preview'
)
_CONNECTION_ID = '7f0bd3a0-4a0c-4b01-9c26-2c8e5e5e5e5e'


def _make_session(
    region='us-west-2', account='123456789012', sts_raises=False
):
    session = MagicMock()
    session.get_config_variable.return_value = region
    sts = MagicMock()
    if sts_raises:
        from botocore.exceptions import NoCredentialsError

        sts.get_caller_identity.side_effect = NoCredentialsError()
    else:
        sts.get_caller_identity.return_value = {'Account': account}
    session.create_client.return_value = sts
    return session


def _make_command(session=None):
    return IntegrationDisconnectCommand(session or _make_session())


def _make_parsed_args(name='my_db', env='preview', app=None, config=None):
    args = MagicMock()
    args.name = name
    args.env = env
    args.app = app
    args.config = config
    return args


def _make_parsed_globals(region='us-west-2', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


def _make_connection_summary(
    connection_id=_CONNECTION_ID,
    integration_arn=_INTEGRATION_ARN,
    environment_arn=_ENVIRONMENT_ARN,
    status='ACTIVE',
):
    return {
        'ConnectionId': connection_id,
        'IntegrationArn': integration_arn,
        'EnvironmentArn': environment_arn,
        'Status': status,
        'CreatedAt': '2026-05-06T17:42:13Z',
    }


def _make_delete_response(
    connection_id=_CONNECTION_ID, integration_name='my_db', status='DELETED'
):
    return {
        'ConnectionId': connection_id,
        'IntegrationName': integration_name,
        'IntegrationArn': _INTEGRATION_ARN,
        'EnvironmentArn': _ENVIRONMENT_ARN,
        'Status': status,
        'CreatedAt': '2026-05-06T17:42:13Z',
        'UpdatedAt': '2026-05-13T19:00:00Z',
    }


_DEFAULT = object()


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    get_result=_DEFAULT,
    get_side_effect=None,
    list_result=_DEFAULT,
    list_side_effect=None,
    delete_result=_DEFAULT,
    delete_side_effect=None,
    resolve_app_side_effect=None,
    resolve_app_return='my_app',
    validate_credentials_side_effect=None,
):
    """Dispatch ``cmd._run_main`` against patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls)``.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.integration.disconnect.AmplifyApiClient'
        ) as mock_api_cls,
        patch(
            'awscli.customizations.amplifygen3.integration.disconnect.resolve_app_name'
        ) as mock_resolve,
        patch(
            'awscli.customizations.amplifygen3.integration.disconnect.validate_aws_credentials'
        ) as mock_validate_creds,
    ):
        api = mock_api_cls.return_value

        # Pre-flight GetIntegrationConfiguration
        if get_side_effect is not None:
            api.get_integration_configuration.side_effect = get_side_effect
        elif get_result is _DEFAULT:
            api.get_integration_configuration.return_value = {
                'IntegrationArn': _INTEGRATION_ARN
            }
        else:
            api.get_integration_configuration.return_value = get_result

        # ListIntegrationConnections
        if list_side_effect is not None:
            api.list_integration_connections.side_effect = list_side_effect
        elif list_result is _DEFAULT:
            api.list_integration_connections.return_value = [
                _make_connection_summary(),
            ]
        else:
            api.list_integration_connections.return_value = list_result

        # DeleteIntegrationConnection
        if delete_side_effect is not None:
            api.delete_integration_connection.side_effect = delete_side_effect
        elif delete_result is _DEFAULT:
            api.delete_integration_connection.return_value = (
                _make_delete_response()
            )
        else:
            api.delete_integration_connection.return_value = delete_result

        # resolve_app_name
        if resolve_app_side_effect is not None:
            mock_resolve.side_effect = resolve_app_side_effect
        else:
            mock_resolve.return_value = resolve_app_return

        # validate_aws_credentials
        if validate_credentials_side_effect is not None:
            mock_validate_creds.side_effect = validate_credentials_side_effect

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)
    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls


# ---------------------------------------------------------------------
# Usage errors (validation)
# ---------------------------------------------------------------------


class TestUsageErrors(unittest.TestCase):
    def test_empty_name_returns_rc_2(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name='   '),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(stderr, '--name must be a non-empty string.\n')
        self.assertEqual(stdout, '')
        api = mock_api_cls.return_value
        self.assertEqual(
            api.get_integration_configuration.call_count,
            0,
        )
        self.assertEqual(
            api.list_integration_connections.call_count,
            0,
        )
        self.assertEqual(
            api.delete_integration_connection.call_count,
            0,
        )

    def test_empty_env_returns_rc_2(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='   '),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(stderr, '--env must be a non-empty string.\n')
        self.assertEqual(stdout, '')

    def test_slash_in_name_returns_rc_2(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(name='foo/bar'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr,
            "--name must not contain '/' (got 'foo/bar').\n",
        )
        self.assertEqual(stdout, '')

    def test_slash_in_env_returns_rc_2(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='pre/view'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr,
            "--env must not contain '/' (got 'pre/view').\n",
        )
        self.assertEqual(stdout, '')

    def test_name_exceeding_140_chars_returns_rc_2(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(name='a' * 141),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr,
            '--name exceeds the 140-character limit (got 141 chars).\n',
        )
        self.assertEqual(stdout, '')

    def test_unresolvable_app_returns_rc_2(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            resolve_app_side_effect=AmplifyError('malformed jsonc'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr,
            "Could not resolve app name. Pass --app, run "
            "from a directory with amplify.jsonc, or run 'aws amplifygen3 "
            "create' first.\n",
        )
        self.assertEqual(stdout, '')

    def test_the_configured_region_names_the_connection_lookup(self):
        # With no --region, the region the caller configured is the
        # resource region (resolve_resource_region), so the EnvironmentArn
        # for the connection lookup is built there.
        cmd = _make_command(session=_make_session(region='eu-west-1'))
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            parsed_globals=_make_parsed_globals(region=None),
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        _, kwargs = api.list_integration_connections.call_args
        self.assertIn(
            'arn:aws:amplifygen3:eu-west-1:',
            kwargs['environment_arn'],
        )

    def test_no_region_anywhere_fails_before_any_call(self):
        # Neither --region nor a configured region: there is no region to
        # build the ARN or sign for, so the command says so.
        cmd = _make_command(session=_make_session(region=None))
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            parsed_globals=_make_parsed_globals(region=None),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('No AWS region is configured', stderr)
        mock_api_cls.return_value.list_integration_connections.assert_not_called()


# ---------------------------------------------------------------------
# Credentials / STS failures
# ---------------------------------------------------------------------


class TestCredentialsFailure(unittest.TestCase):
    def test_invalid_credentials_returns_rc_1(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            validate_credentials_side_effect=AmplifyError(
                'AWS credentials not found. Configure credentials and '
                'try again.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(
            stderr,
            'AWS credentials not found. Configure credentials and '
            'try again.\n',
        )
        self.assertEqual(stdout, '')
        api = mock_api_cls.return_value
        self.assertEqual(
            api.get_integration_configuration.call_count,
            0,
        )

    def test_sts_empty_account_field_returns_rc_1(self):
        session = MagicMock()
        session.get_config_variable.return_value = 'us-west-2'
        sts = MagicMock()
        sts.get_caller_identity.return_value = {}
        session.create_client.return_value = sts

        cmd = _make_command(session=session)
        rc, stdout, stderr, _ = _run(cmd)
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(
            stderr,
            'Could not determine your AWS account ID.\n'
            'Hint: Check that your AWS credentials are configured.\n',
        )
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------
# Pre-flight (GetIntegrationConfiguration)
# ---------------------------------------------------------------------


class TestPreflight(unittest.TestCase):
    def test_preflight_404_returns_rc_1(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(cmd, get_result=None)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(stderr, "Integration 'my_db' not found.\n")
        self.assertEqual(stdout, '')
        api = mock_api_cls.return_value
        self.assertEqual(
            api.list_integration_connections.call_count,
            0,
        )
        self.assertEqual(
            api.delete_integration_connection.call_count,
            0,
        )

    def test_preflight_amplify_error_propagates(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            get_side_effect=AmplifyError('Authentication failed: denied'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stderr, 'Authentication failed: denied\n')
        self.assertEqual(stdout, '')
        api = mock_api_cls.return_value
        self.assertEqual(
            api.list_integration_connections.call_count,
            0,
        )
        self.assertEqual(
            api.delete_integration_connection.call_count,
            0,
        )


# ---------------------------------------------------------------------
# Lookup outcomes (zero / one / many connections)
# ---------------------------------------------------------------------


class TestLookupOutcomes(unittest.TestCase):
    def test_zero_connections_is_idempotent_skip(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            list_result=[],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn(
            "Integration 'my_db' is not connected to environment "
            "'preview' in app 'my_app'. Nothing to do.",
            stdout,
        )
        # No delete call on the skip path.
        api = mock_api_cls.return_value
        self.assertEqual(
            api.delete_integration_connection.call_count,
            0,
        )

    def test_zero_connections_is_idempotent_skip_no_hint(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(cmd, list_result=[])
        self.assertEqual(rc, 0)
        self.assertIn(
            "Integration 'my_db' is not connected to environment "
            "'preview' in app 'my_app'. Nothing to do.",
            stdout,
        )
        self.assertNotIn('amplify.jsonc', stdout)
        self.assertNotIn('\u2190 remove this line', stdout)
        self.assertNotIn('\u26a0\ufe0f', stdout)

    def test_more_than_one_connection_returns_rc_1(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            list_result=[
                _make_connection_summary(connection_id='c1'),
                _make_connection_summary(connection_id='c2'),
            ],
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(
            stderr,
            "Multiple connections found for integration 'my_db' in "
            "environment 'preview'. This is unexpected; please "
            "contact the Amplify service team.\n",
        )
        self.assertEqual(stdout, '')
        api = mock_api_cls.return_value
        self.assertEqual(
            api.delete_integration_connection.call_count,
            0,
        )

    def test_lookup_amplify_error_returns_rc_1(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            list_side_effect=AmplifyError('Authentication failed: denied'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stderr, 'Authentication failed: denied\n')
        self.assertEqual(stdout, '')
        api = mock_api_cls.return_value
        self.assertEqual(
            api.delete_integration_connection.call_count,
            0,
        )

    def test_list_called_with_both_filters(self):
        cmd = _make_command()
        _, _, _, mock_api_cls = _run(cmd)
        api = mock_api_cls.return_value
        api.list_integration_connections.assert_called_once_with(
            integration_arn=_INTEGRATION_ARN,
            environment_arn=_ENVIRONMENT_ARN,
        )


# ---------------------------------------------------------------------
# Delete outcomes (service errors, race-404)
# ---------------------------------------------------------------------


class TestDeleteOutcomes(unittest.TestCase):
    def test_happy_path_call_sequence(self):
        cmd = _make_command()
        rc, stdout, _, mock_api_cls = _run(cmd)
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        # Sequence property: get → list → delete, each once.
        api.get_integration_configuration.assert_called_once_with('my_db')
        api.list_integration_connections.assert_called_once()
        api.delete_integration_connection.assert_called_once_with(
            _CONNECTION_ID,
        )
        self.assertIn(
            "\u2713 Disconnected integration 'my_db' from environment "
            "'preview' in app 'my_app'",
            stdout,
        )

    def test_race_404_treated_as_idempotent_skip(self):
        cmd = _make_command()
        rc, stdout, stderr, mock_api_cls = _run(
            cmd,
            delete_result=None,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        # On race-404 we deliberately render the "Nothing to do." line,
        # not the "Disconnected" line — we don't claim credit for a
        # deletion that wasn't ours.
        self.assertIn('Nothing to do.', stdout)
        self.assertNotIn('\u2713 Disconnected', stdout)
        api = mock_api_cls.return_value
        api.delete_integration_connection.assert_called_once_with(
            _CONNECTION_ID,
        )

    def test_delete_auth_error_returns_rc_1(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyError('Authentication failed: denied'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stderr, 'Authentication failed: denied\n')
        self.assertEqual(stdout, '')

    def test_delete_invalid_request_returns_rc_1(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyError('Invalid request: malformed'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stderr, 'Invalid request: malformed\n')
        self.assertEqual(stdout, '')

    def test_delete_internal_error_returns_rc_1(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyError(
                'Internal error; try again in a moment.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(
            stderr,
            'Internal error; try again in a moment.\n',
        )
        self.assertEqual(stdout, '')

    def test_delete_network_error_returns_rc_1(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyError(
                'Network error calling Amplify: timeout'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(
            stderr,
            'Network error calling Amplify: timeout\n',
        )
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------
# Happy-path render
# ---------------------------------------------------------------------


class TestHappyPathRender(unittest.TestCase):
    def test_default_output_contains_summary(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(cmd)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        # Summary line.
        self.assertIn(
            "\u2713 Disconnected integration 'my_db' from environment "
            "'preview' in app 'my_app'",
            stdout,
        )
        # No amplify.jsonc removal hint or override warning.
        self.assertNotIn('amplify.jsonc', stdout)
        self.assertNotIn('\u2190 remove this line', stdout)
        self.assertNotIn('\u26a0\ufe0f', stdout)

    def test_default_output_notes_the_required_redeploy(self):
        """The running app keeps the integration's variables until the
        environment is deployed again."""
        cmd = _make_command()
        _, stdout, _, _ = _run(cmd)
        flat = ' '.join(stdout.split())
        self.assertIn('environment variables', flat)
        self.assertIn('session policy', flat)
        # Disconnect's direction: they are still there, not absent.
        self.assertIn('stay in place on the running app', flat)
        # The deploy that applies it is a next step, in the Next section.
        self.assertTrue(
            stdout.endswith(
                'deployed again.\n'
                '\n'
                'Next:\n'
                '  Deploy preview to apply it:\n'
                '    aws amplifygen3 deploy --env preview\n'
            ),
            stdout,
        )

    def test_idempotent_skip_omits_the_redeploy_note(self):
        """Nothing was disconnected, so there is nothing to apply."""
        cmd = _make_command()
        _, stdout, _, _ = _run(cmd, list_result=[])
        self.assertIn('Nothing to do.', stdout)
        self.assertNotIn('aws amplifygen3 deploy', stdout)
        self.assertNotIn('next deployment', stdout)


# ---------------------------------------------------------------------
# JSON output
# ---------------------------------------------------------------------


class TestJsonOutput(unittest.TestCase):
    def test_output_json_global_triggers_pass_through(self):
        cmd = _make_command()
        response = _make_delete_response()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
            delete_result=response,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), response)
        self.assertEqual(stderr, '')
        self.assertNotIn('\u2713 Disconnected', stdout)
        self.assertNotIn('amplify.jsonc', stdout)
        self.assertNotIn('\u26a0', stdout)

    def test_idempotent_skip_emits_synthetic_json(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
            list_result=[],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        payload = json.loads(stdout)
        self.assertEqual(
            payload,
            {
                'IntegrationName': 'my_db',
                'Disconnected': False,
                'Reason': 'NotConnected',
            },
        )
        self.assertNotIn('Nothing to do.', stdout)
        self.assertNotIn('amplify.jsonc', stdout)

    def test_race_404_emits_synthetic_json(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            parsed_globals=_make_parsed_globals(output='json'),
            delete_result=None,
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['Disconnected'], False)
        self.assertEqual(payload['Reason'], 'NotConnected')


# ---------------------------------------------------------------------
# Snippet/hint suppression on non-zero RC
# ---------------------------------------------------------------------


class TestHintSuppressionOnFailure(unittest.TestCase):
    def test_usage_error_empty_stdout(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(name='foo/bar'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertNotEqual(stderr, '')

    def test_preflight_404_empty_stdout(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(cmd, get_result=None)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(stdout, '')
        self.assertNotEqual(stderr, '')

    def test_lookup_error_empty_stdout(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            list_side_effect=AmplifyError(
                'Authentication failed: denied',
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertNotEqual(stderr, '')

    def test_invariant_violation_empty_stdout(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            list_result=[
                _make_connection_summary(connection_id='c1'),
                _make_connection_summary(connection_id='c2'),
            ],
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertNotEqual(stderr, '')

    def test_delete_error_empty_stdout(self):
        cmd = _make_command()
        rc, stdout, stderr, _ = _run(
            cmd,
            delete_side_effect=AmplifyError(
                'Internal error; try again in a moment.',
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertNotEqual(stderr, '')


# ---------------------------------------------------------------------
# Flag short-form parsing
# ---------------------------------------------------------------------


class TestFlagShortForms(unittest.TestCase):
    def _parse(self, *argv):
        import argparse

        cmd = IntegrationDisconnectCommand(MagicMock())
        parser = argparse.ArgumentParser()
        for arg in cmd.arg_table.values():
            arg.add_to_parser(parser)
        return parser.parse_args(list(argv))

    def test_long_form(self):
        ns = self._parse(
            '--name',
            'my_db',
            '--env',
            'preview',
            '--app',
            'my_app',
            '--config',
            'custom/amplify.jsonc',
        )
        self.assertEqual(ns.name, 'my_db')
        self.assertEqual(ns.env, 'preview')
        self.assertEqual(ns.app, 'my_app')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')

    def test_short_form(self):
        ns = self._parse(
            '-n',
            'my_db',
            '-e',
            'preview',
            '-a',
            'my_app',
            '-c',
            'custom/amplify.jsonc',
        )
        self.assertEqual(ns.name, 'my_db')
        self.assertEqual(ns.env, 'preview')
        self.assertEqual(ns.app, 'my_app')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')


# ---------------------------------------------------------------------
# End-to-end dispatch through AmplifyCommand
# ---------------------------------------------------------------------


class TestEndToEndDispatch(unittest.TestCase):
    def test_dispatch_reaches_delete_integration_connection(self):
        session = _make_session()
        amplify = AmplifyCommand(session)
        amplify_integ = amplify._build_subcommand_table()['integration']
        self.assertIsInstance(amplify_integ, AmplifyIntegrationCommand)
        disconnect_cmd = amplify_integ._build_subcommand_table()['disconnect']
        self.assertIsInstance(disconnect_cmd, IntegrationDisconnectCommand)

        rc, _, _, mock_api_cls = _run(
            disconnect_cmd,
            parsed_args=_make_parsed_args(),
            parsed_globals=_make_parsed_globals(),
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.get_integration_configuration.assert_called_once_with('my_db')
        api.list_integration_connections.assert_called_once_with(
            integration_arn=_INTEGRATION_ARN,
            environment_arn=_ENVIRONMENT_ARN,
        )
        api.delete_integration_connection.assert_called_once_with(
            _CONNECTION_ID,
        )

    def test_integ_alias_reaches_same_command_class(self):
        session = _make_session()
        amplify = AmplifyCommand(session)
        integ_group = amplify._build_subcommand_table()['integ']
        disconnect_cmd = integ_group._build_subcommand_table()['disconnect']
        self.assertIsInstance(disconnect_cmd, IntegrationDisconnectCommand)


if __name__ == '__main__':
    unittest.main()
