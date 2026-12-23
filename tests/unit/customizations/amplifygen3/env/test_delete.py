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
"""Unit tests for ``EnvDeleteCommand`` (``aws amplifygen3 env delete``).

Coverage:
* Happy path on a custom env — single api call with (app, env_name),
  success summary, RC 0.
* IAM role found after the delete → role deleted, message mentions IAM role.
* IAM role not found after the delete → success message with manual-removal note.
* IAM error after the delete → RC 1, no success output.
* Service failure → IAM cleanup never attempted.
* Both built-in rejections (``preview`` and ``production``) — assert
  ``validate_aws_credentials`` AND ``api.delete_environment`` mocks have
  ZERO calls, stderr contains the exact built-in rejection message.
* Validation failures (invalid name, empty name) — no api call.
* App not resolvable — no api call.
* AuthError from ``validate_aws_credentials``.
* Service 404 ``ResourceNotFoundException`` (not-found message).
* Service 409 ``ResourceConflictException`` with in-flight-deployments message.
* Network error.
* KeyboardInterrupt → RC 0 + "Cancelled.\\n" on stdout.
* ``--app`` / ``--config`` forwarded to ``resolve_app_name``.

Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9,
              6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7,
              7.1, 7.2, 7.3, 7.4
"""

import io
import json
import os
import unittest
from unittest.mock import ANY, MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.env.delete import EnvDeleteCommand
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    ConfigError,
    AmplifyError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)

# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_session():
    """Return a minimal botocore session mock."""
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    return session


def _make_command(session=None):
    return EnvDeleteCommand(session or _make_session())


def _make_parsed_args(env='staging', app=None, config=None, yes=True):
    args = MagicMock()
    args.env = env
    args.app = app
    args.config = config
    # Defaults to True (--yes) so every pre-existing test below drives
    # the confirmed delete path without having to know about the
    # confirmation gate; see TestConfirmation for the gate itself.
    args.yes = yes
    return args


def _make_parsed_globals(
    region='us-east-1', endpoint_url=None, output=None, query=None
):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    # Real parsed_globals always carry these; a bare MagicMock would make
    # `output` and `query` truthy Mocks and select structured output.
    pg.output = output
    pg.query = query
    pg.color = 'off'
    return pg


# Sentinel to distinguish "omit delete_result" from "pass None explicitly".
_DEFAULT = object()


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    delete_result=_DEFAULT,
    delete_side_effect=None,
    resolve_app_return='my-app',
    resolve_app_side_effect=None,
    creds_side_effect=None,
    iam_delete_return=True,
    iam_delete_side_effect=None,
    get_environment_return=_DEFAULT,
    list_branches_return=(),
    list_branches_side_effect=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls, mock_creds)``.

    Patches applied:
    * ``AmplifyApiClient`` in the delete module.
    * ``validate_aws_credentials`` in the delete module.
    * ``_resolve_app_or_exit`` in the delete module.
    * ``delete_iam_role_for_env`` in the delete module.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.env.delete.AmplifyApiClient'
        ) as mock_api_cls,
        patch(
            'awscli.customizations.amplifygen3.env.delete.validate_aws_credentials'
        ) as mock_creds,
        patch(
            'awscli.customizations.amplifygen3.env.delete._resolve_app_or_exit'
        ) as mock_resolve,
        patch(
            'awscli.customizations.amplifygen3.env.delete.delete_iam_role_for_env'
        ) as mock_iam_delete,
    ):
        api = mock_api_cls.return_value

        # Wire up get_environment (returns role ARN for IAM cleanup).
        if get_environment_return is _DEFAULT:
            api.get_environment.return_value = {
                'EnvironmentRoleArn': 'arn:aws:iam::123456789012:role/Amplify-my-app-staging-role-abcd1234',
            }
        else:
            api.get_environment.return_value = get_environment_return

        api.list_branches.return_value = list(list_branches_return)
        api.list_branches.side_effect = list_branches_side_effect

        # Wire up delete_environment.
        if delete_side_effect is not None:
            api.delete_environment.side_effect = delete_side_effect
        elif delete_result is _DEFAULT:
            api.delete_environment.return_value = None
        else:
            api.delete_environment.return_value = delete_result

        # Wire up app resolution.
        if resolve_app_side_effect is not None:
            mock_resolve.side_effect = resolve_app_side_effect
        else:
            mock_resolve.return_value = resolve_app_return

        # Wire up credentials.
        if creds_side_effect is not None:
            mock_creds.side_effect = creds_side_effect

        # Wire up IAM role deletion.
        if iam_delete_side_effect is not None:
            mock_iam_delete.side_effect = iam_delete_side_effect
        else:
            mock_iam_delete.return_value = iam_delete_return

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls, mock_creds


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestHappyPath(unittest.TestCase):
    """Successful deletion flow."""

    def test_rc_0_on_success(self):
        cmd = _make_command()
        rc, _, _, _, _ = _run(cmd)
        self.assertEqual(rc, 0)

    def test_single_api_call_with_app_and_env_name(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.delete_environment.assert_called_once_with('my-app', 'staging')

    def test_success_summary_contains_env_name(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='qa'),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        self.assertIn('qa', stdout)

    def test_success_summary_contains_app_name(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='qa'),
            resolve_app_return='other-app',
        )
        self.assertEqual(rc, 0)
        self.assertIn('other-app', stdout)

    def test_success_summary_contains_tick_mark(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd, parsed_args=_make_parsed_args(env='qa')
        )
        self.assertEqual(rc, 0)
        self.assertIn('\u2713', stdout)

    def test_success_summary_says_deleted(self):
        """Exact wording includes 'Deleted'."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        self.assertIn('Deleted', stdout)

    def test_stderr_is_empty_on_success(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(cmd)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')


# ---------------------------------------------------------------------------
# IAM role cleanup after a successful delete
# ---------------------------------------------------------------------------


class TestIamRoleCleanup(unittest.TestCase):
    """IAM role is cleaned up after a successful environment deletion."""

    def test_role_found_deleted_rc0(self):
        cmd = _make_command()
        rc, _, _, _, _ = _run(cmd, iam_delete_return=True)
        self.assertEqual(rc, 0)

    def test_role_found_stdout_mentions_iam_role(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            resolve_app_return='my-app',
            iam_delete_return=True,
        )
        self.assertEqual(rc, 0)
        self.assertIn('IAM role', stdout)

    def test_role_not_found_rc0(self):
        cmd = _make_command()
        rc, _, _, _, _ = _run(cmd, iam_delete_return=False)
        self.assertEqual(rc, 0)

    def test_role_not_found_stdout_mentions_custom_role(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            resolve_app_return='my-app',
            iam_delete_return=False,
        )
        self.assertEqual(rc, 0)
        self.assertIn('custom role', stdout)

    def test_role_not_found_note_follows_a_blank_line(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            resolve_app_return='my-app',
            iam_delete_return=False,
        )
        self.assertEqual(rc, 0)
        lines = stdout.splitlines()
        note = next(i for i, line in enumerate(lines) if 'Note:' in line)
        self.assertEqual(lines[note - 1], '')
        self.assertIn('Deleted environment', lines[note - 2])

    def test_iam_error_returns_rc1(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            iam_delete_side_effect=AmplifyError(
                'Failed to delete role: AccessDenied'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Failed to delete role', stderr)

    def test_iam_cleanup_not_called_on_service_failure(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.delete.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.delete.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.delete._resolve_app_or_exit'
            ) as mock_resolve,
            patch(
                'awscli.customizations.amplifygen3.env.delete.delete_iam_role_for_env'
            ) as mock_iam_delete,
        ):
            mock_resolve.return_value = 'my-app'
            api = mock_api_cls.return_value
            api.get_environment.return_value = {
                'EnvironmentRoleArn': 'arn:aws:iam::123:role/Amplify-my-app-staging-role-abcd1234',
            }
            api.delete_environment.side_effect = AmplifyError(
                'service failure'
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(env='staging'), _make_parsed_globals()
                )
            self.assertEqual(rc, GENERAL_ERROR_RC)
            mock_iam_delete.assert_not_called()

    def test_iam_delete_called_with_correct_args(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.delete.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.delete.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.delete._resolve_app_or_exit'
            ) as mock_resolve,
            patch(
                'awscli.customizations.amplifygen3.env.delete.delete_iam_role_for_env'
            ) as mock_iam_delete,
        ):
            mock_resolve.return_value = 'my-app'
            mock_iam_delete.return_value = True
            api = mock_api_cls.return_value
            api.get_environment.return_value = {
                'EnvironmentRoleArn': 'arn:aws:iam::123:role/Amplify-my-app-staging-role-ff001122',
            }
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(env='staging'),
                    _make_parsed_globals(region='us-west-2'),
                )
            mock_iam_delete.assert_called_once_with(
                cmd._session,
                'Amplify-my-app-staging-role-ff001122',
                region_name='us-west-2',
                parsed_globals=ANY,
            )


# ---------------------------------------------------------------------------
# Built-in environment guard
# ---------------------------------------------------------------------------


class TestBuiltInGuard(unittest.TestCase):
    """Built-in envs rejected before any wire call."""

    def _assert_exact_builtin_message(self, env_name, stderr):
        self.assertEqual(
            stderr,
            f"Environment '{env_name}' is built-in and cannot be deleted.\n",
        )

    def test_preview_rejected_rc1(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='preview'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self._assert_exact_builtin_message('preview', stderr)

    def test_production_rejected_rc1(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='production'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self._assert_exact_builtin_message('production', stderr)

    def test_preview_zero_api_calls(self):
        """No delete_environment call for built-in."""
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='preview'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        api = mock_api_cls.return_value
        self.assertEqual(api.delete_environment.call_count, 0)

    def test_production_zero_api_calls(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='production'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        api = mock_api_cls.return_value
        self.assertEqual(api.delete_environment.call_count, 0)

    def test_preview_zero_creds_calls(self):
        """No STS call for built-in (guard runs BEFORE validate_aws_credentials)."""
        cmd = _make_command()
        rc, _, _, _, mock_creds = _run(
            cmd,
            parsed_args=_make_parsed_args(env='preview'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(mock_creds.call_count, 0)

    def test_production_zero_creds_calls(self):
        cmd = _make_command()
        rc, _, _, _, mock_creds = _run(
            cmd,
            parsed_args=_make_parsed_args(env='production'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(mock_creds.call_count, 0)


# ---------------------------------------------------------------------------
# Validation failures — no STS / no api call
# ---------------------------------------------------------------------------


class TestValidationFailures(unittest.TestCase):
    """Local validation fails before any wire call."""

    def test_empty_name_returns_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env=''),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('non-empty string', stderr)
        self.assertEqual(
            mock_api_cls.return_value.delete_environment.call_count, 0
        )

    def test_name_too_long_returns_rc2(self):
        cmd = _make_command()
        long_name = 'a' * 64
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env=long_name),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('63-character limit', stderr)
        self.assertEqual(
            mock_api_cls.return_value.delete_environment.call_count, 0
        )

    def test_invalid_characters_returns_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='my_env'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertNotEqual(stderr, '')
        self.assertEqual(
            mock_api_cls.return_value.delete_environment.call_count, 0
        )

    def test_no_sts_call_on_validation_failure(self):
        """validate_aws_credentials must NOT be called on validation failure."""
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.delete.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.delete.validate_aws_credentials'
            ) as mock_creds,
            patch(
                'awscli.customizations.amplifygen3.env.delete._resolve_app_or_exit'
            ),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(env=''),
                    _make_parsed_globals(),
                )
            self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
            self.assertEqual(mock_creds.call_count, 0)


# ---------------------------------------------------------------------------
# App not resolvable
# ---------------------------------------------------------------------------


class TestAppResolutionFailure(unittest.TestCase):
    """App resolution failure → RC 2, no STS / api call."""

    def test_rc2_on_unresolvable_app(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            resolve_app_side_effect=ConfigError(
                "Could not resolve app name. Pass --app, run "
                "from a directory with amplify.jsonc, or run 'aws amplifygen3 "
                "create' first."
            ),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('Could not resolve app name', stderr)

    def test_no_api_call_on_unresolvable_app(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            resolve_app_side_effect=ConfigError('Could not resolve'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(
            mock_api_cls.return_value.delete_environment.call_count, 0
        )

    def test_no_sts_call_on_unresolvable_app(self):
        """validate_aws_credentials must NOT be called when
        app resolution fails."""
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.delete.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.delete.validate_aws_credentials'
            ) as mock_creds,
            patch(
                'awscli.customizations.amplifygen3.env.delete._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.side_effect = AmplifyError('Could not resolve')
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(env='staging'),
                    _make_parsed_globals(),
                )
            self.assertEqual(rc, GENERAL_ERROR_RC)
            self.assertEqual(mock_creds.call_count, 0)


# ---------------------------------------------------------------------------
# AuthError
# ---------------------------------------------------------------------------


class TestAuthFailure(unittest.TestCase):
    """AuthError → RC 1, no api call."""

    def test_auth_error_returns_rc1(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            creds_side_effect=AuthError(
                'AWS credentials not found. Configure credentials and try again.'
            ),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('credentials', stderr)

    def test_auth_error_no_api_call(self):
        """No service call when auth fails."""
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            creds_side_effect=AuthError('No credentials.'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(
            mock_api_cls.return_value.delete_environment.call_count, 0
        )

    def test_auth_error_no_stdout(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            creds_side_effect=AuthError('No credentials.'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# Service / wire errors
# ---------------------------------------------------------------------------


class TestCPErrors(unittest.TestCase):
    """Service error codes → RC 1 with expected message."""

    def test_resource_not_found_exception(self):
        """Environment not found → not-found message."""
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            delete_side_effect=AmplifyError(
                "Environment 'staging' not found in app 'my-app'."
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('not found', stderr)
        self.assertIn('staging', stderr)

    def test_resource_conflict_exception_in_flight(self):
        """Conflict (in-flight deployments) → in-flight message."""
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            delete_side_effect=AmplifyError(
                "Cannot delete environment 'staging': "
                "There are in-flight deployments."
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Cannot delete environment', stderr)
        self.assertIn('staging', stderr)

    def test_auth_error_from_service(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            delete_side_effect=AmplifyError(
                'Authentication failed: Access denied by IAM policy.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed', stderr)

    def test_internal_failure_exception(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            delete_side_effect=AmplifyError(
                'Internal error; try again in a moment.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Internal error', stderr)

    def test_stdout_is_empty_on_service_error(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            delete_side_effect=AmplifyError('Something went wrong.'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# Network / transport errors
# ---------------------------------------------------------------------------


class TestNetworkError(unittest.TestCase):
    """Network-transport errors → RC 1."""

    def test_network_error_returns_rc1(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            delete_side_effect=AmplifyError(
                'Network error calling Amplify: Connection refused.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Network error', stderr)

    def test_network_error_stdout_is_empty(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            delete_side_effect=AmplifyError(
                'Network error calling Amplify: Timeout.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# KeyboardInterrupt
# ---------------------------------------------------------------------------


class TestKeyboardInterrupt(unittest.TestCase):
    """KeyboardInterrupt → RC 0, "Cancelled.\\n" on stdout."""

    def test_keyboard_interrupt_returns_rc_130(self):
        cmd = _make_command()
        rc, _, _, _, _ = _run(
            cmd,
            delete_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)

    def test_keyboard_interrupt_writes_cancelled_to_stderr(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            delete_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)
        self.assertEqual(stderr, 'Cancelled.\n')

    def test_keyboard_interrupt_stdout_is_empty(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            delete_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# --app / --config overrides forwarded to _resolve_app_or_exit
# ---------------------------------------------------------------------------


class TestAppConfigOverrides(unittest.TestCase):
    """--app and --config are passed through."""

    def test_app_override_forwarded(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.delete.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.delete.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.delete._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'explicit-app'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(
                        env='staging',
                        app='explicit-app',
                    ),
                    _make_parsed_globals(),
                )
            call_args = mock_resolve.call_args
            passed_args = call_args[0][0]
            self.assertEqual(passed_args.app, 'explicit-app')

    def test_config_override_forwarded(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.delete.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.delete.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.delete._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'my-app'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(
                        env='staging',
                        config='/tmp/custom.jsonc',
                    ),
                    _make_parsed_globals(),
                )
            call_args = mock_resolve.call_args
            passed_args = call_args[0][0]
            self.assertEqual(passed_args.config, '/tmp/custom.jsonc')


# ---------------------------------------------------------------------------
# Confirmation (--yes/-y, y/N prompt)
# ---------------------------------------------------------------------------


class TestConfirmation(unittest.TestCase):
    """Shared confirm_deletion() gate: --yes/-y skips the prompt; without
    it, an interactive session is asked a plain y/N question and a
    headless (CI) session is rejected. Runs after the built-in guard but
    before validate_aws_credentials."""

    def test_yes_flag_skips_prompt_and_deletes(self):
        cmd = _make_command()
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input') as mock_input,
        ):
            rc, _, stderr, mock_api_cls, _ = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=True),
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.delete_environment.assert_called_once_with('my-app', 'staging')

    def test_interactive_yes_reply_deletes(self):
        cmd = _make_command()
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='y'),
        ):
            rc, _, _, mock_api_cls, _ = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=False),
            )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.delete_environment.assert_called_once_with('my-app', 'staging')

    def test_interactive_declined_reply_skips_wire_call(self):
        cmd = _make_command()
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='n'),
        ):
            rc, stdout, _, mock_api_cls, mock_creds = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=False),
            )
        self.assertEqual(rc, 0)
        self.assertIn('was not deleted', stdout)
        mock_api_cls.return_value.delete_environment.assert_not_called()
        # Confirmation runs before validate_aws_credentials.
        mock_creds.assert_not_called()

    def test_prompt_names_the_environment_and_app(self):
        cmd = _make_command()
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='n'),
        ):
            _rc, _out, stderr, _api, _creds = _run(
                cmd,
                parsed_args=_make_parsed_args(
                    env='staging',
                    yes=False,
                ),
                resolve_app_return='my-app',
            )
        self.assertIn('staging', stderr)
        self.assertIn('my-app', stderr)
        self.assertIn('[y/N]', stderr)

    def test_headless_without_yes_returns_rc_252(self):
        cmd = _make_command()
        with (
            patch.dict(os.environ, {'CI': 'true'}, clear=False),
            patch('builtins.input') as mock_input,
        ):
            rc, stdout, stderr, mock_api_cls, mock_creds = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=False),
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 252)
        self.assertIn('--yes', stderr)
        self.assertEqual(stdout, '')
        mock_api_cls.return_value.delete_environment.assert_not_called()
        mock_creds.assert_not_called()

    def test_headless_with_yes_deletes_without_prompting(self):
        cmd = _make_command()
        with (
            patch.dict(os.environ, {'CI': 'true'}, clear=False),
            patch('builtins.input') as mock_input,
        ):
            rc, _, _, mock_api_cls, _ = _run(
                cmd,
                parsed_args=_make_parsed_args(yes=True),
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.delete_environment.assert_called_once()

    def test_builtin_guard_runs_before_confirmation(self):
        # preview/production are rejected before any prompt, matching
        # the documented validation order.
        cmd = _make_command()
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input') as mock_input,
        ):
            rc, _, stderr, _, _ = _run(
                cmd,
                parsed_args=_make_parsed_args(
                    env='preview',
                    yes=False,
                ),
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('built-in', stderr)


# ---------------------------------------------------------------------------
# What the delete removes: help, prompt and success output
# ---------------------------------------------------------------------------

_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-2:123456789012:app/my-app/environment/'
    'staging/branch/main'
)


class TestDataDeletionDisclosure(unittest.TestCase):
    """Help, prompt and output say the backend database goes with the
    environment, can't be recovered, and that log groups are kept."""

    def _run_with_branches(self, branches=(), side_effect=None):
        return _run(
            _make_command(),
            list_branches_return=branches,
            list_branches_side_effect=side_effect,
        )

    def test_help_says_backend_database_is_deleted_without_recovery(self):
        description = EnvDeleteCommand.DESCRIPTION
        self.assertIn('its backend database', description)
        self.assertIn('tables, rows and auth users', description)
        self.assertIn('No final snapshot', description)
        self.assertIn('cannot be recovered', description)
        self.assertIn('in the background', description)
        self.assertIn('/aws/amplifygen3/<app>/<env>/', description)
        self.assertIn('are kept', description)

    def test_prompt_says_backend_database_is_deleted_and_logs_kept(self):
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='n'),
        ):
            _rc, _out, stderr, _api, _creds = _run(
                _make_command(),
                parsed_args=_make_parsed_args(env='staging', yes=False),
                resolve_app_return='my-app',
            )
        self.assertIn(
            'deletes the environment and its backend database', stderr
        )
        self.assertIn('tables, rows and auth users', stderr)
        self.assertIn('cannot be recovered', stderr)
        self.assertIn(
            'Log groups under /aws/amplifygen3/my-app/staging/ are kept',
            stderr,
        )

    def test_success_output_lists_the_backend_branch_it_deletes(self):
        rc, stdout, stderr, mock_api_cls, _ = self._run_with_branches(
            branches=[{'BranchName': 'main', 'BranchArn': _BRANCH_ARN}],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        mock_api_cls.return_value.list_branches.assert_called_once_with(
            'my-app', 'staging'
        )
        self.assertIn(
            'Its backend database is deleted with it, including all '
            'tables, rows and auth users',
            stdout,
        )
        self.assertIn('cannot be recovered', stdout)
        self.assertIn('can take a few minutes', stdout)
        self.assertIn(f'  Backend branch: {_BRANCH_ARN}\n', stdout)
        self.assertIn(
            'Log groups under /aws/amplifygen3/my-app/staging/ are kept',
            stdout,
        )

    def test_branches_are_listed_before_the_environment_is_deleted(self):
        _rc, _out, _err, mock_api_cls, _ = self._run_with_branches(
            branches=[{'BranchName': 'main', 'BranchArn': _BRANCH_ARN}],
        )
        names = [c[0] for c in mock_api_cls.return_value.method_calls]
        self.assertLess(
            names.index('list_branches'), names.index('delete_environment')
        )

    def test_success_output_omits_database_when_environment_has_no_backend(
        self,
    ):
        rc, stdout, _err, _api, _ = self._run_with_branches(branches=[])
        self.assertEqual(rc, 0)
        self.assertNotIn('database', stdout)
        self.assertIn(
            'Log groups under /aws/amplifygen3/my-app/staging/ are kept',
            stdout,
        )

    def test_success_output_hedges_when_branches_cannot_be_listed(self):
        rc, stdout, stderr, mock_api_cls, _ = self._run_with_branches(
            side_effect=AmplifyError('Failed to list branches: boom'),
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            "could not list the environment's backend branches", stderr
        )
        mock_api_cls.return_value.delete_environment.assert_called_once_with(
            'my-app', 'staging'
        )
        self.assertIn('Its backend database, if it has one,', stdout)
        self.assertNotIn('Backend branch:', stdout)

    def test_success_output_names_every_branch_of_a_multi_branch_env(self):
        other = _BRANCH_ARN.replace('/main', '/restored')
        rc, stdout, _err, _api, _ = self._run_with_branches(
            branches=[
                {'BranchName': 'main', 'BranchArn': _BRANCH_ARN},
                {'BranchName': 'restored', 'BranchArn': other},
            ]
        )
        self.assertEqual(rc, 0)
        self.assertIn('Its backend databases are deleted with it', stdout)
        self.assertIn(f'  Backend branch: {_BRANCH_ARN}\n', stdout)
        self.assertIn(f'  Backend branch: {other}\n', stdout)

    def test_unexpected_branch_listing_error_does_not_stop_the_delete(self):
        rc, _out, _err, mock_api_cls, _ = self._run_with_branches(
            side_effect=KeyError('BranchArn'),
        )
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.delete_environment.assert_called_once_with(
            'my-app', 'staging'
        )


# ---------------------------------------------------------------------------
# --output / --query
# ---------------------------------------------------------------------------


class TestStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document in place of the
    success summary, the same facts the summary is built from."""

    def _run_structured(self, query=None, **kwargs):
        return _run(
            _make_command(),
            parsed_globals=_make_parsed_globals(output='json', query=query),
            **kwargs,
        )

    def test_document_lists_the_deleted_branches(self):
        rc, stdout, stderr, _api, _ = self._run_structured(
            list_branches_return=[
                {'BranchName': 'main', 'BranchArn': _BRANCH_ARN},
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'EnvironmentName': 'staging',
                'AppName': 'my-app',
                'deleted': True,
                'EnvironmentRoleDeleted': True,
                'BranchArns': [_BRANCH_ARN],
            },
        )
        self.assertEqual(stderr, '')

    def test_document_says_when_no_managed_role_was_deleted(self):
        rc, stdout, _err, _api, _ = self._run_structured(
            iam_delete_return=False,
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertIs(payload['EnvironmentRoleDeleted'], False)
        # An environment without a backend has no branches; that is an
        # empty list, not an unknown.
        self.assertEqual(payload['BranchArns'], [])

    def test_branches_left_out_when_they_cannot_be_listed(self):
        rc, stdout, stderr, _api, _ = self._run_structured(
            list_branches_side_effect=AmplifyError('boom'),
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('BranchArns', json.loads(stdout))
        self.assertIn(
            "could not list the environment's backend branches", stderr
        )

    def test_query_is_applied_to_the_document(self):
        rc, stdout, _err, _api, _ = self._run_structured(
            query=jmespath.compile('deleted'),
        )
        self.assertEqual(rc, 0)
        self.assertIs(json.loads(stdout), True)

    def test_declined_prompt_prints_a_not_deleted_document(self):
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='n'),
        ):
            rc, stdout, _err, mock_api_cls, _ = self._run_structured(
                parsed_args=_make_parsed_args(env='staging', yes=False),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'EnvironmentName': 'staging',
                'AppName': 'my-app',
                'deleted': False,
                'message': "Environment 'staging' was not deleted.",
            },
        )
        mock_api_cls.return_value.delete_environment.assert_not_called()

    def test_a_failed_delete_prints_no_document(self):
        rc, stdout, stderr, _api, _ = self._run_structured(
            delete_side_effect=AmplifyError('Environment is busy'),
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(stdout, '')
        self.assertIn('Environment is busy', stderr)


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """Arg-table registers --name, --app, --config,
    --yes."""

    def setUp(self):
        self.cmd = _make_command()
        self.arg_table = self.cmd.arg_table

    def test_env_arg_is_present(self):
        self.assertIn('env', self.arg_table)

    def test_name_arg_is_absent(self):
        # --name selects nothing here; it is reserved for `env create`.
        self.assertNotIn('name', self.arg_table)

    def test_app_arg_is_present(self):
        self.assertIn('app', self.arg_table)

    def test_config_arg_is_present(self):
        self.assertIn('config', self.arg_table)

    def test_env_arg_is_optional_and_defaults_to_preview(self):
        # Defaulting to preview is safe: preview is built-in, so a bare
        # `amplifygen3 env delete` is refused by the built-in guard.
        self.assertFalse(self.arg_table['env'].required)
        self.assertEqual(self.arg_table['env']._default, 'preview')

    def test_env_arg_has_short_alias(self):
        self.assertEqual(self.arg_table['env']._short_name, '-e')

    def test_app_arg_is_optional(self):
        self.assertFalse(self.arg_table['app'].required)

    def test_config_arg_is_optional(self):
        self.assertFalse(self.arg_table['config'].required)

    def test_yes_arg_is_present_with_short_alias(self):
        self.assertIn('yes', self.arg_table)
        self.assertEqual(self.arg_table['yes']._short_name, '-y')

    def test_yes_arg_is_store_true_defaulting_false(self):
        self.assertEqual(self.arg_table['yes']._action, 'store_true')
        self.assertEqual(self.arg_table['yes']._default, False)


# ---------------------------------------------------------------------------
# _role_name_from_arn edge cases
# ---------------------------------------------------------------------------


class TestRoleNameFromArn(unittest.TestCase):
    """Unit tests for :func:`get_amplify_role_name_for_env`."""

    def setUp(self):
        from awscli.customizations.amplifygen3.iam import (
            get_amplify_role_name_for_env,
        )

        self._fn = get_amplify_role_name_for_env

    def test_valid_amplify_managed_arn(self):
        arn = (
            'arn:aws:iam::123456789012:role/Amplify-proj-staging-role-aabb1122'
        )
        self.assertEqual(
            self._fn(arn, 'proj', 'staging'),
            'Amplify-proj-staging-role-aabb1122',
        )

    def test_customer_provided_role_returns_none(self):
        arn = 'arn:aws:iam::123456789012:role/MyCustomRole'
        self.assertIsNone(self._fn(arn, 'proj', 'staging'))

    def test_none_input_returns_none(self):
        self.assertIsNone(self._fn(None, 'proj', 'staging'))

    def test_empty_string_returns_none(self):
        self.assertIsNone(self._fn('', 'proj', 'staging'))

    def test_malformed_arn_without_role_slash_returns_none(self):
        self.assertIsNone(
            self._fn(
                'arn:aws:iam::123456789012:policy/SomePolicy',
                'proj',
                'staging',
            )
        )

    def test_wrong_app_returns_none(self):
        arn = 'arn:aws:iam::123456789012:role/Amplify-other-staging-role-aabb1122'
        self.assertIsNone(self._fn(arn, 'proj', 'staging'))

    def test_wrong_env_returns_none(self):
        arn = 'arn:aws:iam::123456789012:role/Amplify-proj-production-role-aabb1122'
        self.assertIsNone(self._fn(arn, 'proj', 'staging'))

    def test_truncated_app_matches(self):
        """Long app names are truncated to 18 chars in the role name."""
        long_app = 'a' * 30
        role_name = f'Amplify-{"a" * 18}-staging-role-aabb1122'
        arn = f'arn:aws:iam::123456789012:role/{role_name}'
        self.assertEqual(self._fn(arn, long_app, 'staging'), role_name)

    def test_truncated_env_matches(self):
        """Long env names are truncated to 16 chars in the role name."""
        long_env = 'b' * 30
        role_name = f'Amplify-proj-{"b" * 16}-role-aabb1122'
        arn = f'arn:aws:iam::123456789012:role/{role_name}'
        self.assertEqual(self._fn(arn, 'proj', long_env), role_name)


if __name__ == '__main__':
    unittest.main()
