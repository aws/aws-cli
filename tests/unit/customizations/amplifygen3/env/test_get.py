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
"""Unit tests for ``EnvGetCommand`` (``aws amplifygen3 env get``).

Coverage:
* Happy path with full response — every section rendered; both names
  appear; URL / status / active deployment / integrations / domains /
  settings all rendered.
* Happy path with sparse response — every optional field omitted; the
  ``-`` placeholders appear; no crash.
* Service 404 — environment not found → RC 1, exact message.
* Auth failure — RC 1, no api call.
* ``--output json`` pass-through — verifies the JSON output is exactly
  ``json.dumps(response, indent=2, default=str) + '\\n'`` and that the
  human-readable layout is NOT emitted.
* Validation failure rejected before api call.
* KeyboardInterrupt → RC 0, "Cancelled.\\n" on stdout.
* ``--app`` / ``--config`` overrides forwarded.

Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 6.1-6.7, 7.1-7.4
Properties: 1, 2, 11
"""

import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.env.get import (
    EnvGetCommand,
    _get_deployment_info,
    _get_leader_url_and_active_deployment,
    _print_environment_detail,
    _rollout_display,
)
from awscli.customizations.amplifygen3.env.utils import (
    applied_backend_config,
    applied_backend_rows,
    deployment_branch_name,
)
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
# Fixture data
# ---------------------------------------------------------------------------

# The raw GetEnvironmentResponse (does NOT include Url,
# Status, or ActiveDeployment — those are enriched client-side).
GET_ENV_RESPONSE = {
    'EnvironmentName': 'staging',
    'EnvironmentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/staging',
    'Type': 'CUSTOM',
    'EnvironmentRoleArn': 'arn:aws:iam::123456789012:role/MyRole',
    'CreatedAt': '2026-01-01T00:00:00Z',
    'UpdatedAt': '2026-06-01T00:00:00Z',
}

GET_ENV_RESPONSE_SPARSE = {
    'EnvironmentName': 'preview',
    'EnvironmentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/preview',
    'Type': 'PREVIEW',
    'EnvironmentRoleArn': 'arn:aws:iam::123456789012:role/DefaultRole',
    'CreatedAt': '2026-01-01T00:00:00Z',
}

# ListAliases response containing an ENVIRONMENT alias with URL and
# RoutingConfig pointing to the active deployment.
ALIASES_RESPONSE = [
    {
        'AliasName': 'staging-env',
        'AliasArn': 'arn:aws:amplifygen3:us-east-1:123456789012:alias/staging-env',
        'Type': 'ENVIRONMENT',
        'Url': 'https://staging.my-app.example.com',
        'RoutingConfig': [
            {'DeploymentId': 'dep-abc123', 'Weight': 100},
        ],
        'CreatedAt': '2026-01-01T00:00:00Z',
    },
]

ALIASES_RESPONSE_EMPTY = []

# GetDeployment response for the active deployment.
DEPLOYMENT_RESPONSE = {
    'AppName': 'my-app',
    'DeploymentId': 'dep-abc123',
    'DeploymentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:deployment/dep-abc123',
    'EnvironmentName': 'staging',
    'Status': 'SUCCEEDED',
    'CreatedAt': '2026-01-01T00:00:00Z',
}

# The enriched response that _get produces after merging data from
# get_environment + list_aliases + get_deployment.
FULL_RESPONSE = {
    'EnvironmentName': 'staging',
    'EnvironmentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/staging',
    'Type': 'CUSTOM',
    'EnvironmentRoleArn': 'arn:aws:iam::123456789012:role/MyRole',
    'Url': 'https://staging.my-app.example.com',
    'ActiveDeployment': {
        'DeploymentId': 'dep-abc123',
        'Status': 'SUCCEEDED',
    },
    'CreatedAt': '2026-01-01T00:00:00Z',
    'UpdatedAt': '2026-06-01T00:00:00Z',
}

SPARSE_RESPONSE = {
    'EnvironmentName': 'preview',
    'EnvironmentArn': 'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/preview',
    'Type': 'PREVIEW',
    'EnvironmentRoleArn': 'arn:aws:iam::123456789012:role/DefaultRole',
    'Url': '-',
    'ActiveDeployment': None,
    'CreatedAt': '2026-01-01T00:00:00Z',
}


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_session():
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    return session


def _make_command(session=None):
    return EnvGetCommand(session or _make_session())


def _make_parsed_args(
    env='staging', app=None, config=None, include_tags=False
):
    args = MagicMock()
    args.env = env
    args.app = app
    args.config = config
    args.include_tags = include_tags
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


_DEFAULT = object()


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    get_result=_DEFAULT,
    get_side_effect=None,
    aliases_result=_DEFAULT,
    aliases_side_effect=None,
    deployment_result=_DEFAULT,
    deployment_side_effect=None,
    branch_result=_DEFAULT,
    branch_side_effect=None,
    resolve_app_return='my-app',
    resolve_app_side_effect=None,
    creds_side_effect=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls, mock_creds)``.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.env.get.AmplifyApiClient'
        ) as mock_api_cls,
        patch(
            'awscli.customizations.amplifygen3.env.get.validate_aws_credentials'
        ) as mock_creds,
        patch(
            'awscli.customizations.amplifygen3.env.get._resolve_app_or_exit'
        ) as mock_resolve,
    ):
        api = mock_api_cls.return_value

        if get_side_effect is not None:
            api.get_environment.side_effect = get_side_effect
        elif get_result is _DEFAULT:
            api.get_environment.return_value = dict(GET_ENV_RESPONSE)
        else:
            api.get_environment.return_value = get_result

        if aliases_side_effect is not None:
            api.list_aliases.side_effect = aliases_side_effect
        elif aliases_result is _DEFAULT:
            api.list_aliases.return_value = list(ALIASES_RESPONSE)
        else:
            api.list_aliases.return_value = aliases_result

        if deployment_side_effect is not None:
            api.get_deployment.side_effect = deployment_side_effect
        elif deployment_result is _DEFAULT:
            api.get_deployment.return_value = dict(DEPLOYMENT_RESPONSE)
        else:
            api.get_deployment.return_value = deployment_result

        # Only read for a deployment that ran on a backend branch, which
        # the default DEPLOYMENT_RESPONSE did not.
        if branch_side_effect is not None:
            api.get_branch.side_effect = branch_side_effect
        elif branch_result is not _DEFAULT:
            api.get_branch.return_value = branch_result

        if resolve_app_side_effect is not None:
            mock_resolve.side_effect = resolve_app_side_effect
        else:
            mock_resolve.return_value = resolve_app_return

        if creds_side_effect is not None:
            mock_creds.side_effect = creds_side_effect

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls, mock_creds


# ---------------------------------------------------------------------------
# Happy path — full response
# ---------------------------------------------------------------------------


class TestHappyPathFullResponse(unittest.TestCase):
    """Full service response renders every section."""

    def _run_full(self):
        cmd = _make_command()
        return _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            resolve_app_return='my-app',
        )

    def test_rc_0_on_success(self):
        rc, _, _, _, _ = self._run_full()
        self.assertEqual(rc, 0)

    def test_stderr_empty_on_success(self):
        _, _, stderr, _, _ = self._run_full()
        self.assertEqual(stderr, '')

    def test_env_name_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('staging', stdout)

    def test_app_name_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('my-app', stdout)

    def test_url_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('https://staging.my-app.example.com', stdout)

    def test_active_deployment_id_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('dep-abc123', stdout)

    def test_active_deployment_status_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('SUCCEEDED', stdout)

    def test_section_headers_rendered(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('Active deployment:', stdout)

    def test_api_called_with_app_and_env_name(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            resolve_app_return='my-app',
        )
        api = mock_api_cls.return_value
        api.get_environment.assert_called_once_with('my-app', 'staging')

    def test_list_aliases_called(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            resolve_app_return='my-app',
        )
        api = mock_api_cls.return_value
        api.list_aliases.assert_called_once_with('my-app', 'staging')

    def test_get_deployment_called_with_active_id(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            resolve_app_return='my-app',
        )
        api = mock_api_cls.return_value
        api.get_deployment.assert_called_once_with(
            'my-app', 'staging', 'dep-abc123'
        )


# ---------------------------------------------------------------------------
# Happy path — sparse response
# ---------------------------------------------------------------------------


class TestHappyPathSparseResponse(unittest.TestCase):
    """Optional fields omitted render placeholders without crashing."""

    def _run_sparse(self):
        cmd = _make_command()
        return _run(
            cmd,
            parsed_args=_make_parsed_args(env='preview'),
            get_result=dict(GET_ENV_RESPONSE_SPARSE),
            aliases_result=ALIASES_RESPONSE_EMPTY,
            deployment_result=None,
            resolve_app_return='other-app',
        )

    def test_rc_0_on_sparse_response(self):
        rc, _, _, _, _ = self._run_sparse()
        self.assertEqual(rc, 0)

    def test_no_crash_on_sparse_response(self):
        """Simply calling _run_sparse without error proves no crash."""
        self._run_sparse()

    def test_env_name_rendered_from_sparse(self):
        _, stdout, _, _, _ = self._run_sparse()
        self.assertIn('preview', stdout)

    def test_app_rendered_from_sparse(self):
        _, stdout, _, _, _ = self._run_sparse()
        self.assertIn('other-app', stdout)

    def test_url_dash_placeholder_rendered(self):
        """Missing Url renders as '-'."""
        _, stdout, _, _, _ = self._run_sparse()
        self.assertIn('URL:         -', stdout)

    def test_active_deployment_none_placeholders(self):
        """Missing ActiveDeployment renders '-' for both fields."""
        _, stdout, _, _, _ = self._run_sparse()
        self.assertIn('  ID:        -', stdout)
        self.assertIn('  Status:    -', stdout)


# ---------------------------------------------------------------------------
# _print_environment_detail unit tests (pure renderer)
# ---------------------------------------------------------------------------


class TestPrintEnvironmentDetail(unittest.TestCase):
    """Direct unit tests for the private renderer — testable against fixture dicts."""

    def _capture(self, response, app='my-app'):
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            _print_environment_detail(response, app)
        return buf.getvalue()

    def test_full_response_contains_env_header(self):
        out = self._capture(FULL_RESPONSE)
        self.assertTrue(out.startswith('Environment: staging\n'))

    def test_full_response_contains_app(self):
        out = self._capture(FULL_RESPONSE)
        self.assertIn('App:         my-app', out)

    def test_full_response_url_line(self):
        out = self._capture(FULL_RESPONSE)
        self.assertIn('URL:         https://staging.my-app.example.com', out)

    def test_full_response_deployment_id_line(self):
        out = self._capture(FULL_RESPONSE)
        self.assertIn('  ID:        dep-abc123', out)

    def test_full_response_deployment_status_line(self):
        out = self._capture(FULL_RESPONSE)
        self.assertIn('  Status:    SUCCEEDED', out)

    def test_sparse_url_dash(self):
        out = self._capture(SPARSE_RESPONSE)
        self.assertIn('URL:         -', out)

    def test_sparse_active_deployment_none(self):
        out = self._capture(SPARSE_RESPONSE)
        self.assertIn('  ID:        -', out)
        self.assertIn('  Status:    -', out)

    def test_null_active_deployment_renders_none(self):
        resp = dict(SPARSE_RESPONSE, ActiveDeployment=None)
        out = self._capture(resp)
        self.assertIn('  ID:        -', out)
        self.assertIn('  Status:    -', out)

    def test_output_ends_with_newline(self):
        out = self._capture(FULL_RESPONSE)
        self.assertTrue(out.endswith('\n'))

    def test_permission_mode_rendered_when_present(self):
        resp = dict(FULL_RESPONSE, EnvironmentRolePermissionMode='SCOPED')
        out = self._capture(resp)
        self.assertIn('  Permissions:       Scoped\n', out)

    def test_permission_mode_full_rendered(self):
        resp = dict(FULL_RESPONSE, EnvironmentRolePermissionMode='FULL')
        out = self._capture(resp)
        self.assertIn('  Permissions:       Full\n', out)

    def test_unrecognized_permission_mode_rendered_verbatim(self):
        resp = dict(FULL_RESPONSE, EnvironmentRolePermissionMode='RESTRICTED')
        out = self._capture(resp)
        self.assertIn('  Permissions:       RESTRICTED\n', out)

    def test_permission_mode_line_absent_when_missing(self):
        # The field is absent: no line, no placeholder.
        out = self._capture(FULL_RESPONSE)
        self.assertNotIn('Permissions:', out)

    def test_permission_mode_line_absent_when_none(self):
        resp = dict(FULL_RESPONSE, EnvironmentRolePermissionMode=None)
        out = self._capture(resp)
        self.assertNotIn('Permissions:', out)


# ---------------------------------------------------------------------------
# Service 404
# ---------------------------------------------------------------------------


class TestBackendLogLines(unittest.TestCase):
    """The database log line under Settings: shown only once configured,
    like the firewall line."""

    def _capture(self, response):
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            _print_environment_detail(response, 'my-app')
        return buf.getvalue()

    def test_enabled_and_disabled_lines(self):
        out = self._capture(
            {
                'EnvironmentName': 'staging',
                'Backend': {
                    'DatabaseLogConfig': {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'LogGroupArn': (
                                'arn:aws:logs:us-east-1:123456789012:log-group:'
                                '/aws/amplifygen3/my-app/staging/database-logs'
                            ),
                        }
                    }
                },
            }
        )
        self.assertIn('  Database logs:     Enabled\n', out)

    def test_backend_access_config_is_not_shown(self):
        config = {'CloudWatchLogsConfig': {'Status': 'DISABLED'}}
        out = self._capture(
            {
                'EnvironmentName': 'staging',
                'BackendAccessLogConfig': config,
                'Backend': {'AccessLogConfig': config},
            }
        )
        self.assertNotIn('Backend access logs', out)
        # No log line at all, under any label. (The git trigger lines
        # always render, so 'Disabled' alone does not prove this.)
        self.assertNotIn('logs:', out)

    def test_lines_omitted_when_not_configured(self):
        out = self._capture({'EnvironmentName': 'staging'})
        self.assertNotIn('Database logs', out)
        self.assertNotIn('Backend access logs', out)

    def test_unknown_status_rendered_verbatim(self):
        out = self._capture(
            {
                'EnvironmentName': 'staging',
                'Backend': {
                    'DatabaseLogConfig': {
                        'CloudWatchLogsConfig': {
                            'Status': 'PAUSED',
                        }
                    }
                },
            }
        )
        self.assertIn('  Database logs:     PAUSED\n', out)


class TestCPNotFound(unittest.TestCase):
    """ResourceNotFoundException → RC 1, not-found message."""

    def test_404_returns_rc1(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            get_side_effect=AmplifyError(
                "Environment 'staging' not found in app 'my-app'."
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)

    def test_404_message_in_stderr(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            get_side_effect=AmplifyError(
                "Environment 'staging' not found in app 'my-app'."
            ),
            resolve_app_return='my-app',
        )
        self.assertIn('not found', stderr)
        self.assertIn('staging', stderr)

    def test_404_no_human_output(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_side_effect=AmplifyError(
                "Not found: Environment 'staging' not found in app 'my-app'."
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# Auth failure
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
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            creds_side_effect=AuthError('No credentials.'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(
            mock_api_cls.return_value.get_environment.call_count, 0
        )

    def test_auth_error_no_stdout(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            creds_side_effect=AuthError('No credentials.'),
        )
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# --output json pass-through
# ---------------------------------------------------------------------------


class TestJsonOutput(unittest.TestCase):
    """--output json emits raw service response, no human-readable layout."""

    def test_json_output_contains_enriched_fields(self):
        """JSON output must include the enriched Url and ActiveDeployment fields."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(parsed['Url'], 'https://staging.my-app.example.com')
        self.assertEqual(
            parsed['ActiveDeployment']['DeploymentId'], 'dep-abc123'
        )
        self.assertEqual(parsed['ActiveDeployment']['Status'], 'SUCCEEDED')

    def test_json_output_does_not_contain_human_layout(self):
        """Human-readable section headers must NOT appear in JSON output."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        # These strings appear in the human-readable layout but not in raw JSON
        self.assertNotIn('Active deployment:', stdout)

    def test_json_output_parses_as_valid_json(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(parsed['EnvironmentName'], 'staging')

    def test_non_json_output_does_not_emit_json(self):
        """Default output (non-json) should NOT emit a JSON object."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            parsed_globals=_make_parsed_globals(output=None),
        )
        self.assertEqual(rc, 0)
        # The human-readable layout should NOT start with '{' (JSON)
        self.assertFalse(stdout.strip().startswith('{'))
        self.assertIn('Environment:', stdout)


# ---------------------------------------------------------------------------
# Validation failures — no STS / no api call
# ---------------------------------------------------------------------------


class TestValidationFailures(unittest.TestCase):
    """Local validation fires before any wire call."""

    def test_empty_name_returns_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env=''),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('non-empty string', stderr)
        self.assertEqual(
            mock_api_cls.return_value.get_environment.call_count, 0
        )

    def test_name_too_long_returns_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='a' * 64),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('63-character limit', stderr)
        self.assertEqual(
            mock_api_cls.return_value.get_environment.call_count, 0
        )

    def test_invalid_name_characters_returns_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='my_env'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertNotEqual(stderr, '')
        self.assertEqual(
            mock_api_cls.return_value.get_environment.call_count, 0
        )

    def test_no_sts_call_on_validation_failure(self):
        """validate_aws_credentials must NOT be called on validation failure."""
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.get.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.get.validate_aws_credentials'
            ) as mock_creds,
            patch(
                'awscli.customizations.amplifygen3.env.get._resolve_app_or_exit'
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

    def test_validation_failure_no_stdout(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env=''),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(stdout, '')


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
            mock_api_cls.return_value.get_environment.call_count, 0
        )

    def test_no_sts_call_on_unresolvable_app(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.get.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.get.validate_aws_credentials'
            ) as mock_creds,
            patch(
                'awscli.customizations.amplifygen3.env.get._resolve_app_or_exit'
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
# Service / wire errors
# ---------------------------------------------------------------------------


class TestCPErrors(unittest.TestCase):
    """Service error codes → RC 1 with message."""

    def test_bad_request_exception(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            get_side_effect=AmplifyError(
                'Invalid request: Environment is invalid.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Invalid request', stderr)

    def test_internal_failure_exception(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            get_side_effect=AmplifyError(
                'Internal error; try again in a moment.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Internal error', stderr)

    def test_auth_from_service(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            get_side_effect=AmplifyError(
                'Authentication failed: Access denied.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed', stderr)

    def test_network_error(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            get_side_effect=AmplifyError(
                'Network error calling Amplify: Connection refused.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Network error', stderr)

    def test_stdout_empty_on_service_error(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_side_effect=AmplifyError('Something went wrong.'),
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
            get_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)

    def test_keyboard_interrupt_writes_cancelled(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            get_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)
        self.assertEqual(stderr, 'Cancelled.\n')

    def test_keyboard_interrupt_stdout_empty(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# --app / --config overrides
# ---------------------------------------------------------------------------


class TestAppConfigOverrides(unittest.TestCase):
    """--app and --config are passed through."""

    def test_app_override_forwarded(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.get.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.get.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.get._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'explicit-app'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(env='staging', app='explicit-app'),
                    _make_parsed_globals(),
                )
            call_args = mock_resolve.call_args
            passed_args = call_args[0][0]
            self.assertEqual(passed_args.app, 'explicit-app')

    def test_config_override_forwarded(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.get.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.get.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.get._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'my-app'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(
                        env='staging', config='/tmp/custom.jsonc'
                    ),
                    _make_parsed_globals(),
                )
            call_args = mock_resolve.call_args
            passed_args = call_args[0][0]
            self.assertEqual(passed_args.config, '/tmp/custom.jsonc')


# ---------------------------------------------------------------------------
# Whitespace stripping
# ---------------------------------------------------------------------------


class TestWhitespaceStripping(unittest.TestCase):
    """Surrounding whitespace stripped before API call."""

    def test_whitespace_stripped_from_name(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='  staging  '),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.get_environment.assert_called_once_with(
            'my-app', 'staging'
        )

    def test_whitespace_only_name_fails_validation(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='   '),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('non-empty', stderr)


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """Arg-table registers --env, --app, --config."""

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
        self.assertFalse(self.arg_table['env'].required)
        self.assertEqual(self.arg_table['env']._default, 'preview')

    def test_env_arg_has_short_alias(self):
        self.assertEqual(self.arg_table['env']._short_name, '-e')

    def test_app_arg_is_optional(self):
        self.assertFalse(self.arg_table['app'].required)

    def test_config_arg_is_optional(self):
        self.assertFalse(self.arg_table['config'].required)


# ---------------------------------------------------------------------------
# amplify.jsonc mtime unchanged
# ---------------------------------------------------------------------------


class TestAmplifyJsoncMtimeUnchanged(unittest.TestCase):
    """amplify.jsonc is never written on any code path."""

    _AMPLIFY_JSONC_CONTENT = '{"name": "my-app"}\n'

    def _make_amplify_jsonc(self, tmpdir):
        path = os.path.join(tmpdir, 'amplify.jsonc')
        with open(path, 'w') as f:
            f.write(self._AMPLIFY_JSONC_CONTENT)
        return path

    def _record(self, path):
        stat = os.stat(path)
        with open(path, 'rb') as f:
            content = f.read()
        return stat.st_mtime_ns, content

    def _assert_unchanged(self, path, mtime_ns_before, content_before):
        mtime_ns_after, content_after = self._record(path)
        self.assertEqual(
            mtime_ns_before,
            mtime_ns_after,
            'amplify.jsonc mtime changed unexpectedly',
        )
        self.assertEqual(
            content_before,
            content_after,
            'amplify.jsonc content changed unexpectedly',
        )

    def _run_with_real_resolver(
        self,
        amplify_jsonc_path,
        *,
        env='staging',
        get_side_effect=None,
        auth_side_effect=None,
    ):
        cmd = _make_command()
        parsed_args = _make_parsed_args(env=env, config=amplify_jsonc_path)

        with (
            patch(
                'awscli.customizations.amplifygen3.env.get.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.get.validate_aws_credentials'
            ) as mock_creds,
        ):
            if get_side_effect is not None:
                mock_api_cls.return_value.get_environment.side_effect = (
                    get_side_effect
                )
            else:
                mock_api_cls.return_value.get_environment.return_value = dict(
                    GET_ENV_RESPONSE
                )
            mock_api_cls.return_value.list_aliases.return_value = list(
                ALIASES_RESPONSE
            )
            mock_api_cls.return_value.get_deployment.return_value = dict(
                DEPLOYMENT_RESPONSE
            )
            if auth_side_effect is not None:
                mock_creds.side_effect = auth_side_effect

            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                return cmd._run_main(parsed_args, _make_parsed_globals())

    def test_happy_path_does_not_mutate_amplify_jsonc(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._make_amplify_jsonc(tmpdir)
            mtime_ns, content = self._record(path)
            rc = self._run_with_real_resolver(path)
            self.assertEqual(rc, 0)
            self._assert_unchanged(path, mtime_ns, content)

    def test_service_error_does_not_mutate_amplify_jsonc(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._make_amplify_jsonc(tmpdir)
            mtime_ns, content = self._record(path)
            self._run_with_real_resolver(
                path,
                get_side_effect=AmplifyError(
                    "Not found: Environment 'staging' not found."
                ),
            )
            self._assert_unchanged(path, mtime_ns, content)

    def test_auth_failure_does_not_mutate_amplify_jsonc(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._make_amplify_jsonc(tmpdir)
            mtime_ns, content = self._record(path)
            self._run_with_real_resolver(
                path,
                auth_side_effect=AuthError('No credentials.'),
            )
            self._assert_unchanged(path, mtime_ns, content)

    def test_validation_failure_does_not_mutate_amplify_jsonc(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._make_amplify_jsonc(tmpdir)
            mtime_ns, content = self._record(path)
            self._run_with_real_resolver(path, env='')
            self._assert_unchanged(path, mtime_ns, content)


# ---------------------------------------------------------------------------
# URL and Active Deployment enrichment tests
# ---------------------------------------------------------------------------


class TestUrlEnrichment(unittest.TestCase):
    """Verify that URL is correctly extracted from list_aliases."""

    def test_url_from_environment_alias(self):
        """URL comes from the ENVIRONMENT-type alias's Url field."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
        )
        self.assertEqual(rc, 0)
        self.assertIn('https://staging.my-app.example.com', stdout)

    def test_url_dash_when_no_environment_alias(self):
        """URL is '-' when no alias has Type == ENVIRONMENT."""
        aliases_no_env = [
            {
                'AliasName': 'branch-main',
                'AliasArn': 'arn:aws:amplifygen3:us-east-1:123456789012:alias/branch-main',
                'Type': 'BRANCH',
                'Url': 'https://branch.example.com',
                'CreatedAt': '2026-01-01T00:00:00Z',
            },
        ]
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=aliases_no_env,
        )
        self.assertEqual(rc, 0)
        self.assertIn('URL:         -', stdout)

    def test_url_dash_when_list_aliases_fails(self):
        """URL falls back to '-' if list_aliases raises AmplifyError."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_side_effect=AmplifyError('Failed to list aliases'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('URL:         -', stdout)

    def test_url_dash_when_aliases_list_empty(self):
        """URL is '-' when list_aliases returns empty list."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=[],
        )
        self.assertEqual(rc, 0)
        self.assertIn('URL:         -', stdout)


class TestActiveDeploymentEnrichment(unittest.TestCase):
    """Verify that active deployment is extracted from RoutingConfig."""

    def test_active_deployment_from_routing_config(self):
        """Deployment ID comes from RoutingConfig[0].DeploymentId."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
        )
        self.assertEqual(rc, 0)
        self.assertIn('dep-abc123', stdout)
        self.assertIn('SUCCEEDED', stdout)

    def test_deployment_none_when_no_routing_config(self):
        """ActiveDeployment is '-' when RoutingConfig is empty."""
        aliases_no_routing = [
            {
                'AliasName': 'staging-env',
                'AliasArn': 'arn:aws:amplifygen3:us-east-1:123456789012:alias/staging-env',
                'Type': 'ENVIRONMENT',
                'Url': 'https://staging.my-app.example.com',
                'RoutingConfig': [],
                'CreatedAt': '2026-01-01T00:00:00Z',
            },
        ]
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=aliases_no_routing,
        )
        self.assertEqual(rc, 0)
        self.assertIn('  ID:        -', stdout)
        self.assertIn('  Status:    -', stdout)

    def test_deployment_none_when_list_aliases_fails(self):
        """ActiveDeployment is '-' if list_aliases raises."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_side_effect=AmplifyError('Failed to list aliases'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('  ID:        -', stdout)

    def test_deployment_id_shown_even_when_get_deployment_fails(self):
        """If get_deployment fails, we still show the ID with status '-'."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=list(ALIASES_RESPONSE),
            deployment_side_effect=AmplifyError('Failed to get deployment'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('  ID:        dep-abc123', stdout)
        self.assertIn('  Status:    -', stdout)

    def test_get_deployment_not_called_when_no_active_deployment(self):
        """get_deployment should NOT be called when there's no active deployment ID."""
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            get_result=dict(GET_ENV_RESPONSE),
            aliases_result=ALIASES_RESPONSE_EMPTY,
        )
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.get_deployment.assert_not_called()


# ---------------------------------------------------------------------------
# Unit tests for helper functions
# ---------------------------------------------------------------------------


class TestGetLeaderUrlAndActiveDeployment(unittest.TestCase):
    """Direct unit tests for _get_leader_url_and_active_deployment."""

    def _make_api(self, aliases=None, aliases_error=None):
        api = MagicMock()
        if aliases_error:
            api.list_aliases.side_effect = aliases_error
        else:
            api.list_aliases.return_value = aliases or []
        return api

    def test_returns_url_and_deployment_id(self):
        api = self._make_api(aliases=ALIASES_RESPONSE)
        url, dep_id = _get_leader_url_and_active_deployment(
            api, 'my-app', 'staging'
        )
        self.assertEqual(url, 'https://staging.my-app.example.com')
        self.assertEqual(dep_id, 'dep-abc123')

    def test_returns_dash_and_none_on_error(self):
        api = self._make_api(aliases_error=AmplifyError('fail'))
        url, dep_id = _get_leader_url_and_active_deployment(
            api, 'my-app', 'staging'
        )
        self.assertEqual(url, '-')
        self.assertIsNone(dep_id)

    def test_returns_dash_and_none_when_no_env_alias(self):
        aliases = [
            {'Type': 'BRANCH', 'Url': 'https://branch.example.com'},
        ]
        api = self._make_api(aliases=aliases)
        url, dep_id = _get_leader_url_and_active_deployment(
            api, 'my-app', 'staging'
        )
        self.assertEqual(url, '-')
        self.assertIsNone(dep_id)

    def test_returns_url_and_none_when_routing_config_empty(self):
        aliases = [
            {
                'Type': 'ENVIRONMENT',
                'Url': 'https://env.example.com',
                'RoutingConfig': [],
            },
        ]
        api = self._make_api(aliases=aliases)
        url, dep_id = _get_leader_url_and_active_deployment(
            api, 'my-app', 'staging'
        )
        self.assertEqual(url, 'https://env.example.com')
        self.assertIsNone(dep_id)

    def test_returns_url_and_none_when_routing_config_absent(self):
        aliases = [
            {'Type': 'ENVIRONMENT', 'Url': 'https://env.example.com'},
        ]
        api = self._make_api(aliases=aliases)
        url, dep_id = _get_leader_url_and_active_deployment(
            api, 'my-app', 'staging'
        )
        self.assertEqual(url, 'https://env.example.com')
        self.assertIsNone(dep_id)


# ---------------------------------------------------------------------------
# Rollout line rendering
# ---------------------------------------------------------------------------


def _rollout_response(preset_type):
    """Build a GetEnvironmentResponse carrying a GradualRolloutConfig."""
    return dict(
        FULL_RESPONSE,
        GradualRolloutConfig={'PresetConfig': {'Preset': preset_type}},
    )


class TestRolloutDisplay(unittest.TestCase):
    """_rollout_display reverse-maps the service RolloutPreset enum."""

    def test_recognized_gradual_enum_maps_to_friendly_name(self):
        out = _rollout_display(
            _rollout_response('CANARY_10_PERCENT_15_MINUTES')
        )
        self.assertEqual(out, 'canary-10pct-15m')

    def test_all_at_once_maps_to_instant(self):
        out = _rollout_display(_rollout_response('ALL_AT_ONCE'))
        self.assertEqual(out, 'Instant')

    def test_absent_gradual_rollout_config_is_instant(self):
        out = _rollout_display(dict(FULL_RESPONSE))
        self.assertEqual(out, 'Instant')

    def test_null_gradual_rollout_config_is_instant(self):
        out = _rollout_display(dict(FULL_RESPONSE, GradualRolloutConfig=None))
        self.assertEqual(out, 'Instant')

    def test_null_preset_config_is_instant(self):
        resp = dict(FULL_RESPONSE, GradualRolloutConfig={'PresetConfig': None})
        self.assertEqual(_rollout_display(resp), 'Instant')

    def test_empty_type_is_instant(self):
        resp = dict(
            FULL_RESPONSE,
            GradualRolloutConfig={'PresetConfig': {'Preset': ''}},
        )
        self.assertEqual(_rollout_display(resp), 'Instant')

    def test_unrecognized_future_enum_falls_back_to_raw_value(self):
        out = _rollout_display(
            _rollout_response('CANARY_5_PERCENT_15_MINUTES')
        )
        self.assertEqual(out, 'CANARY_5_PERCENT_15_MINUTES')

    def test_every_linear_and_canary_preset_round_trips(self):
        cases = {
            'CANARY_10_PERCENT_5_MINUTES': 'canary-10pct-5m',
            'CANARY_10_PERCENT_15_MINUTES': 'canary-10pct-15m',
            'CANARY_10_PERCENT_30_MINUTES': 'canary-10pct-30m',
            'LINEAR_10_PERCENT_EVERY_1_MINUTE': 'linear-10pct-1m',
            'LINEAR_10_PERCENT_EVERY_3_MINUTES': 'linear-10pct-3m',
            'LINEAR_10_PERCENT_EVERY_10_MINUTES': 'linear-10pct-10m',
        }
        for enum_value, friendly in cases.items():
            self.assertEqual(
                _rollout_display(_rollout_response(enum_value)), friendly
            )


class TestRolloutLineInDetail(unittest.TestCase):
    """The Rollout line appears in the rendered detail block."""

    def _capture(self, response, app='my-app'):
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            _print_environment_detail(response, app)
        return buf.getvalue()

    def test_canary_preset_rendered_on_rollout_line(self):
        out = self._capture(_rollout_response('CANARY_10_PERCENT_15_MINUTES'))
        self.assertIn('Rollout:           canary-10pct-15m', out)

    def test_all_at_once_rendered_as_instant(self):
        out = self._capture(_rollout_response('ALL_AT_ONCE'))
        self.assertIn('Rollout:           Instant\n', out)

    def test_sparse_response_renders_instant_without_crash(self):
        out = self._capture(dict(SPARSE_RESPONSE))
        self.assertIn('Rollout:           Instant\n', out)

    def test_unrecognized_future_enum_raw_value_on_line(self):
        out = self._capture(_rollout_response('CANARY_5_PERCENT_15_MINUTES'))
        self.assertIn('Rollout:           CANARY_5_PERCENT_15_MINUTES', out)

    def test_settings_section_header_present(self):
        out = self._capture(_rollout_response('ALL_AT_ONCE'))
        self.assertIn('Settings:', out)


class TestAutoPromoteLineInDetail(unittest.TestCase):
    """The Auto-promote line shows what ``env edit --auto-promote`` set."""

    def _capture(self, response, app='my-app'):
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            _print_environment_detail(response, app)
        return buf.getvalue()

    def _response(self, key, mode):
        return dict(
            SPARSE_RESPONSE,
            **{key: {'EnvironmentAliasConfig': {'RoutingMode': mode}}},
        )

    def test_route_to_latest_is_enabled(self):
        out = self._capture(self._response('Web', 'AUTO_ROUTE_TO_LATEST'))
        self.assertIn('  Auto-promote:      Enabled\n', out)

    def test_manual_is_disabled(self):
        out = self._capture(self._response('Web', 'MANUAL'))
        self.assertIn('  Auto-promote:      Disabled\n', out)

    def test_unrecognized_mode_renders_verbatim(self):
        out = self._capture(self._response('Web', 'SOMETHING_NEW'))
        self.assertIn('  Auto-promote:      SOMETHING_NEW\n', out)

    def test_no_line_without_a_routing_mode(self):
        out = self._capture(dict(SPARSE_RESPONSE))
        self.assertNotIn('Auto-promote', out)

    def test_line_follows_rollout(self):
        out = self._capture(self._response('Web', 'MANUAL'))
        lines = out.splitlines()
        rollout = next(i for i, line in enumerate(lines) if 'Rollout:' in line)
        self.assertIn('Auto-promote:', lines[rollout + 1])


def _git_source_response(git_source):
    """Build a response whose SourceConfig carries *git_source*."""
    return dict(SPARSE_RESPONSE, SourceConfig={'GitSource': git_source})


class TestGitSourceLinesInDetail(unittest.TestCase):
    """The git lines show what ``env edit --git-branch`` and
    ``--deploy-on-*`` set, read from ``SourceConfig.GitSource``."""

    def _capture(self, response, app='my-app'):
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            _print_environment_detail(response, app)
        return buf.getvalue()

    def test_tracked_branches_and_triggers_rendered(self):
        out = self._capture(
            _git_source_response(
                {
                    'BranchMatchPatterns': ['main', 'release/*'],
                    'DeploymentTriggerEvents': ['PUSH', 'PULL_REQUEST'],
                }
            )
        )
        self.assertIn('  Git branches:      main, release/*\n', out)
        self.assertIn('  Deploy on push:    Enabled\n', out)
        self.assertIn('  Deploy on PR:      Enabled\n', out)
        self.assertIn('  Deploy on fork PR: Disabled\n', out)

    def test_fork_pull_request_trigger_enabled(self):
        out = self._capture(
            _git_source_response(
                {
                    'BranchMatchPatterns': ['main'],
                    'DeploymentTriggerEvents': ['FORK_PULL_REQUEST'],
                }
            )
        )
        self.assertIn('  Deploy on push:    Disabled\n', out)
        self.assertIn('  Deploy on PR:      Disabled\n', out)
        self.assertIn('  Deploy on fork PR: Enabled\n', out)

    def test_exclusion_pattern_rendered_verbatim(self):
        out = self._capture(
            _git_source_response(
                {
                    'BranchMatchPatterns': ['*', '!main'],
                    'DeploymentTriggerEvents': ['PUSH'],
                }
            )
        )
        self.assertIn('  Git branches:      *, !main\n', out)

    def test_no_trigger_events_renders_every_trigger_disabled(self):
        out = self._capture(
            _git_source_response(
                {
                    'BranchMatchPatterns': ['main'],
                }
            )
        )
        self.assertIn('  Git branches:      main\n', out)
        self.assertIn('  Deploy on push:    Disabled\n', out)
        self.assertIn('  Deploy on PR:      Disabled\n', out)
        self.assertIn('  Deploy on fork PR: Disabled\n', out)

    def test_absent_source_config_says_nothing_is_tracked(self):
        # An environment that tracks no branch comes back with no
        # SourceConfig; the lines say so rather than disappearing.
        out = self._capture(dict(SPARSE_RESPONSE))
        self.assertIn('  Git branches:      None\n', out)
        self.assertIn('  Deploy on push:    Disabled\n', out)
        self.assertIn('  Deploy on PR:      Disabled\n', out)
        self.assertIn('  Deploy on fork PR: Disabled\n', out)

    def test_null_source_config_says_nothing_is_tracked(self):
        out = self._capture(dict(SPARSE_RESPONSE, SourceConfig=None))
        self.assertIn('  Git branches:      None\n', out)
        self.assertIn('  Deploy on push:    Disabled\n', out)

    def test_unknown_source_member_renders_placeholders(self):
        # Not proof that nothing is tracked, so no 'none' / 'Disabled'.
        out = self._capture(
            dict(
                SPARSE_RESPONSE,
                SourceConfig={'SDK_UNKNOWN_MEMBER': {'name': 'S3Source'}},
            )
        )
        self.assertIn('  Git branches:      -\n', out)
        self.assertIn('  Deploy on push:    -\n', out)
        self.assertIn('  Deploy on PR:      -\n', out)
        self.assertIn('  Deploy on fork PR: -\n', out)
        self.assertNotIn('None', out)
        self.assertNotIn('Disabled', out)

    def test_lines_follow_permissions_and_precede_firewall_logs(self):
        response = dict(
            _git_source_response(
                {
                    'BranchMatchPatterns': ['main'],
                    'DeploymentTriggerEvents': ['PUSH'],
                }
            ),
            EnvironmentRolePermissionMode='SCOPED',
            WafLogConfigs=[{'CloudWatchLogsConfig': {'SamplingRate': 10}}],
        )
        lines = self._capture(response).splitlines()
        permissions = next(
            i for i, line in enumerate(lines) if 'Permissions:' in line
        )
        self.assertEqual(
            [
                line.split(':')[0].strip()
                for line in lines[permissions + 1 : permissions + 6]
            ],
            [
                'Git branches',
                'Deploy on push',
                'Deploy on PR',
                'Deploy on fork PR',
                'Firewall logs',
            ],
        )


class TestGitSourceThroughCommand(unittest.TestCase):
    """``env get`` renders the GetEnvironment SourceConfig, and
    ``--output json`` passes it through unchanged."""

    _SOURCE_CONFIG = {
        'GitSource': {
            'BranchMatchPatterns': ['main'],
            'DeploymentTriggerEvents': ['PUSH'],
        },
    }

    def test_text_output_renders_git_lines(self):
        rc, stdout, _, _, _ = _run(
            _make_command(),
            get_result=dict(
                GET_ENV_RESPONSE, SourceConfig=self._SOURCE_CONFIG
            ),
        )
        self.assertEqual(rc, 0)
        self.assertIn('  Git branches:      main\n', stdout)
        self.assertIn('  Deploy on push:    Enabled\n', stdout)
        self.assertIn('  Deploy on PR:      Disabled\n', stdout)

    def test_json_output_preserves_raw_source_config(self):
        rc, stdout, _, _, _ = _run(
            _make_command(),
            get_result=dict(
                GET_ENV_RESPONSE, SourceConfig=self._SOURCE_CONFIG
            ),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(parsed['SourceConfig'], self._SOURCE_CONFIG)
        self.assertNotIn('Git branches:', stdout)


class TestRolloutJsonPassThrough(unittest.TestCase):
    """--output json preserves the raw GradualRolloutConfig."""

    def test_json_preserves_raw_gradual_rollout_config(self):
        cmd = _make_command()
        raw_config = {
            'PresetConfig': {'Preset': 'CANARY_10_PERCENT_15_MINUTES'}
        }
        env_response = dict(GET_ENV_RESPONSE, GradualRolloutConfig=raw_config)
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=env_response,
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(parsed['GradualRolloutConfig'], raw_config)

    def test_json_does_not_render_friendly_name(self):
        """The JSON branch must not reverse-map to the friendly preset."""
        cmd = _make_command()
        env_response = dict(
            GET_ENV_RESPONSE,
            GradualRolloutConfig={
                'PresetConfig': {'Preset': 'CANARY_10_PERCENT_15_MINUTES'}
            },
        )
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=env_response,
            aliases_result=list(ALIASES_RESPONSE),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('CANARY_10_PERCENT_15_MINUTES', stdout)
        self.assertNotIn('canary-10pct-15m', stdout)


class TestGetDeploymentInfo(unittest.TestCase):
    """Direct unit tests for _get_deployment_info."""

    def _make_api(self, deployment=None, deployment_error=None):
        api = MagicMock()
        if deployment_error:
            api.get_deployment.side_effect = deployment_error
        else:
            api.get_deployment.return_value = deployment or {}
        return api

    def test_returns_none_when_deployment_id_is_none(self):
        api = self._make_api()
        result = _get_deployment_info(api, 'p', 'e', None)
        self.assertIsNone(result)
        api.get_deployment.assert_not_called()

    def test_returns_deployment_info_on_success(self):
        api = self._make_api(deployment=DEPLOYMENT_RESPONSE)
        result = _get_deployment_info(api, 'my-app', 'staging', 'dep-abc123')
        self.assertEqual(result['DeploymentId'], 'dep-abc123')
        self.assertEqual(result['Status'], 'SUCCEEDED')

    def test_returns_id_with_dash_status_on_error(self):
        api = self._make_api(deployment_error=AmplifyError('fail'))
        result = _get_deployment_info(api, 'my-app', 'staging', 'dep-abc123')
        self.assertEqual(result['DeploymentId'], 'dep-abc123')
        self.assertEqual(result['Status'], '-')


if __name__ == '__main__':
    unittest.main()


class TestBackendConfigLines(unittest.TestCase):
    def _render(self, response):
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            _print_environment_detail(response, 'my-app')
        return buf.getvalue()

    def test_backend_config_is_printed(self):
        out = self._render(
            {
                'EnvironmentName': 'preview',
                'Backend': {
                    'Auth': '{"appName":"shop"}',
                    'Database': {'BackupRetentionDays': 7},
                },
            }
        )
        self.assertIn('Stored backend config:', out)
        self.assertIn('"appName": "shop"', out)
        self.assertIn('Backup retention days:', out)

    def test_no_backend_config_prints_nothing(self):
        self.assertNotIn(
            'ackend config', self._render({'EnvironmentName': 'preview'})
        )

    def test_backend_with_only_log_configs_prints_no_stored_section(self):
        out = self._render(
            {
                'EnvironmentName': 'preview',
                'Backend': {
                    'DatabaseLogConfig': {
                        'CloudWatchLogsConfig': {'Status': 'ENABLED'}
                    },
                },
            }
        )
        self.assertNotIn('Stored backend config', out)

    def test_unknown_backend_config_key_is_ignored(self):
        """The stored settings are read from Backend; a BackendConfig key
        is not shown."""
        out = self._render(
            {
                'EnvironmentName': 'preview',
                'BackendConfig': {
                    'Database': {'MaxBackendCapacityUnits': 4},
                },
            }
        )
        self.assertNotIn('Stored backend config', out)

    def test_applied_config_is_printed_before_the_stored_one(self):
        out = self._render(
            {
                'EnvironmentName': 'preview',
                'AppliedBackendConfig': {
                    'BranchName': 'main',
                    'Database': {
                        'MaxBackendCapacityUnits': 8,
                        'BackupRetentionDays': 5,
                    },
                    'Auth': '{"trustedOrigins":["https://shop.example"]}',
                },
                'Backend': {'Database': {'MaxBackendCapacityUnits': 6}},
            }
        )
        applied, _, stored = out.partition('Stored backend config:')
        self.assertIn("Applied backend config (branch 'main'):", applied)
        self.assertRegex(applied, r'\n  Max capacity \(BCU\): +8\n')
        self.assertRegex(applied, r'\n  Backup retention days: +5\n')
        self.assertIn('"https://shop.example"', applied)
        self.assertRegex(stored, r'\n  Max capacity \(BCU\): +6\n')

    def test_unreported_applied_settings_say_so(self):
        out = self._render(
            {
                'EnvironmentName': 'preview',
                'AppliedBackendConfig': {
                    'BranchName': 'main',
                    'Database': None,
                    'Auth': None,
                },
            }
        )
        self.assertRegex(out, r'\n  Database settings: +\(not reported\)\n')
        self.assertRegex(out, r'\n  Auth: +\(not reported\)\n')
        self.assertNotIn('Stored backend config', out)

    def test_unreadable_branch_shows_the_error(self):
        out = self._render(
            {
                'EnvironmentName': 'preview',
                'AppliedBackendConfig': {
                    'BranchName': 'main',
                    'Error': 'Failed to get branch: throttled',
                },
            }
        )
        self.assertIn("Applied backend config (branch 'main'):", out)
        self.assertRegex(out, r'\n  Error: +Failed to get branch: throttled\n')


class TestDeploymentBranchName(unittest.TestCase):
    def test_name_of_a_branch_with_a_backend(self):
        self.assertEqual(
            deployment_branch_name(
                {
                    'Branch': {
                        'BranchName': 'main',
                        'Backend': {'Url': 'https://b'},
                    }
                }
            ),
            'main',
        )

    def test_none_without_a_backend_branch(self):
        for deployment in (
            None,
            {},
            {'Status': '-'},
            {'Branch': None},
            {'Branch': {'BranchName': 'main'}},
            {'Branch': {'BranchName': 'main', 'Backend': None}},
        ):
            with self.subTest(deployment=deployment):
                self.assertIsNone(deployment_branch_name(deployment))


class TestAppliedBackendConfig(unittest.TestCase):
    def test_none_without_a_branch(self):
        api = MagicMock()
        self.assertIsNone(applied_backend_config(api, 'a', 'e', None))
        api.get_branch.assert_not_called()

    def test_maps_the_branch_backend_to_backend_config_shape(self):
        api = MagicMock()
        api.get_branch.return_value = {
            'BranchName': 'main',
            'Backend': {
                'Url': 'https://b',
                'DatabaseConfig': {'MaxBackendCapacityUnits': 8},
                'Auth': '{}',
            },
        }
        self.assertEqual(
            applied_backend_config(api, 'my-app', 'preview', 'main'),
            {
                'BranchName': 'main',
                'Database': {'MaxBackendCapacityUnits': 8},
                'Auth': '{}',
            },
        )
        api.get_branch.assert_called_once_with('my-app', 'preview', 'main')

    def test_unreported_members_are_none(self):
        api = MagicMock()
        for response in ({}, {'Backend': None}, {'Backend': {'Url': 'u'}}):
            api.get_branch.return_value = response
            with self.subTest(response=response):
                self.assertEqual(
                    applied_backend_config(api, 'a', 'e', 'main'),
                    {'BranchName': 'main', 'Database': None, 'Auth': None},
                )

    def test_a_failed_read_is_returned_not_raised(self):
        api = MagicMock()
        api.get_branch.side_effect = AmplifyError('Failed to get branch: x')
        self.assertEqual(
            applied_backend_config(api, 'a', 'e', 'main'),
            {'BranchName': 'main', 'Error': 'Failed to get branch: x'},
        )


class TestAppliedBackendRows(unittest.TestCase):
    def test_database_rows_then_auth(self):
        rows = applied_backend_rows(
            {
                'BranchName': 'main',
                'Database': {
                    'MaxBackendCapacityUnits': 8,
                    'BackupRetentionDays': 5,
                },
                'Auth': '{"a":1}',
            }
        )
        self.assertEqual(
            [label for label, _ in rows],
            [
                'Max capacity (BCU)',
                'Backup retention days',
                'Auth',
            ],
        )
        self.assertEqual(rows[2][1], '{\n  "a": 1\n}')

    def test_error_is_the_only_row(self):
        self.assertEqual(
            applied_backend_rows({'BranchName': 'main', 'Error': 'boom'}),
            [('Error', 'boom')],
        )


# A GetDeployment body for a backend app: the deployment ran on branch
# ``main``, which has a backend.
_BACKEND_DEPLOYMENT = dict(
    DEPLOYMENT_RESPONSE,
    Branch={'BranchName': 'main', 'Backend': {'Url': 'https://b'}},
)

_BRANCH_RESPONSE = {
    'BranchName': 'main',
    'Backend': {
        'Url': 'https://b',
        'DatabaseConfig': {
            'MaxBackendCapacityUnits': 8,
            'BackupRetentionDays': 5,
        },
        'Auth': '{"trustedOrigins":["https://shop.example"]}',
    },
}


class TestAppliedBackendConfigCommand(unittest.TestCase):
    """``env get`` reads the serving deployment's branch with GetBranch."""

    def test_human_output_shows_applied_settings(self):
        rc, stdout, _, api_cls, _ = _run(
            _make_command(),
            deployment_result=dict(_BACKEND_DEPLOYMENT),
            branch_result=dict(_BRANCH_RESPONSE),
        )
        self.assertEqual(rc, 0)
        api_cls.return_value.get_branch.assert_called_once_with(
            'my-app',
            'staging',
            'main',
        )
        self.assertIn("Applied backend config (branch 'main'):", stdout)
        self.assertRegex(stdout, r'\n  Max capacity \(BCU\): +8\n')
        self.assertIn('"https://shop.example"', stdout)

    def test_json_output_carries_applied_backend_config(self):
        rc, stdout, _, _, _ = _run(
            _make_command(),
            deployment_result=dict(_BACKEND_DEPLOYMENT),
            branch_result=dict(_BRANCH_RESPONSE),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(
            parsed['AppliedBackendConfig'],
            {
                'BranchName': 'main',
                'Database': {
                    'MaxBackendCapacityUnits': 8,
                    'BackupRetentionDays': 5,
                },
                'Auth': '{"trustedOrigins":["https://shop.example"]}',
            },
        )
        # The active deployment entry keeps its shape.
        self.assertEqual(
            parsed['ActiveDeployment'],
            {'DeploymentId': 'dep-abc123', 'Status': 'SUCCEEDED'},
        )

    def test_deployment_without_a_backend_branch_reads_no_branch(self):
        rc, stdout, _, api_cls, _ = _run(
            _make_command(),
            deployment_result=dict(DEPLOYMENT_RESPONSE),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        api_cls.return_value.get_branch.assert_not_called()
        self.assertIsNone(json.loads(stdout)['AppliedBackendConfig'])

    def test_failed_branch_read_still_prints_the_environment(self):
        rc, stdout, _, _, _ = _run(
            _make_command(),
            deployment_result=dict(_BACKEND_DEPLOYMENT),
            branch_side_effect=AmplifyError('Failed to get branch: throttled'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('Environment: staging', stdout)
        self.assertRegex(
            stdout, r'\n  Error: +Failed to get branch: throttled\n'
        )

    def test_get_deployment_called_once(self):
        _, _, _, api_cls, _ = _run(
            _make_command(),
            deployment_result=dict(_BACKEND_DEPLOYMENT),
            branch_result=dict(_BRANCH_RESPONSE),
        )
        api_cls.return_value.get_deployment.assert_called_once()

    def test_get_branch_response_parses_through_the_bundled_model(self):
        """The bundled model must model Backend.DatabaseConfig and
        Backend.Auth, or the parser drops them and every applied setting
        reads as not reported."""
        parsed = _parse_with_bundled_model('GetBranch', _BRANCH_RESPONSE)
        self.assertEqual(parsed['Backend'], _BRANCH_RESPONSE['Backend'])

    def test_wire_responses_render_both_sections(self):
        """GetEnvironment, GetDeployment and GetBranch bodies as the
        service sends them, parsed with the bundled model, render the
        applied and the stored settings."""
        environment = _parse_with_bundled_model(
            'GetEnvironment',
            dict(
                GET_ENV_RESPONSE,
                Backend={
                    'Auth': '{"trustedOrigins":["https://stored.example"]}',
                    'Database': {'MaxBackendCapacityUnits': 6},
                    'DatabaseLogConfig': {
                        'CloudWatchLogsConfig': {'Status': 'ENABLED'},
                    },
                },
            ),
        )
        deployment = _parse_with_bundled_model(
            'GetDeployment',
            dict(
                _BACKEND_DEPLOYMENT,
                # What this deployment sent the backend; env get does not show it.
                Backend={'Database': {'MaxBackendCapacityUnits': 2}},
            ),
        )
        branch = _parse_with_bundled_model('GetBranch', _BRANCH_RESPONSE)
        rc, stdout, _, _, _ = _run(
            _make_command(),
            get_result=environment,
            deployment_result=deployment,
            branch_result=branch,
        )
        self.assertEqual(rc, 0)
        applied, _, stored = stdout.partition('Stored backend config:')
        self.assertIn("Applied backend config (branch 'main'):", applied)
        self.assertRegex(applied, r'\n  Max capacity \(BCU\): +8\n')
        self.assertRegex(applied, r'\n  Backup retention days: +5\n')
        self.assertIn('"https://shop.example"', applied)
        self.assertRegex(stored, r'\n  Max capacity \(BCU\): +6\n')
        self.assertIn('"https://stored.example"', stored)
        self.assertNotRegex(stdout, r'Max capacity.*: +2\n')
        # The log config beside them still renders as its own line.
        self.assertIn('Database logs:', stdout)


def _parse_with_bundled_model(operation, body):
    """``body`` as the CLI receives it: serialized, then parsed with the
    bundled service model, so members the model lacks are dropped."""
    from awscli.botocore.loaders import create_loader
    from awscli.botocore.model import ServiceModel
    from awscli.botocore.parsers import create_parser

    service_model = ServiceModel(
        create_loader().load_service_model(
            'amplifygen3', 'service-2', '2025-09-18'
        ),
        'amplifygen3',
    )
    parsed = create_parser('rest-json').parse(
        {
            'status_code': 200,
            'headers': {},
            'body': json.dumps(body).encode('utf-8'),
        },
        service_model.operation_model(operation).output_shape,
    )
    parsed.pop('ResponseMetadata', None)
    return parsed


class TestIncludeTags(unittest.TestCase):
    """``--include-tags`` adds the environment's tags; without it they are
    not read."""

    _MODULE = 'awscli.customizations.amplifygen3.env.get'

    def _run(self, include_tags, output=None, tags=None):
        with patch(
            f'{self._MODULE}.read_tags', return_value=tags or {}
        ) as read_tags:
            rc, out, _, api_cls, _ = _run(
                _make_command(),
                parsed_args=_make_parsed_args(include_tags=include_tags),
                parsed_globals=_make_parsed_globals(output=output),
            )
        return rc, out, read_tags, api_cls.return_value

    def test_no_tags_read_without_the_flag(self):
        rc, out, read_tags, _ = self._run(include_tags=False)
        self.assertEqual(rc, 0)
        read_tags.assert_not_called()
        self.assertNotIn('Tags:', out)

    def test_tags_are_read_for_the_environment_arn(self):
        _, _, read_tags, api = self._run(include_tags=True)
        read_tags.assert_called_once_with(
            api,
            GET_ENV_RESPONSE['EnvironmentArn'],
            "environment 'staging' of app 'my-app'",
        )

    def test_json_has_the_tags_beside_the_arn(self):
        rc, out, _, _ = self._run(True, output='json', tags={'team': 'web'})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Tags'], {'team': 'web'})

    def test_text_ends_with_the_tags(self):
        rc, out, _, _ = self._run(True, tags={'team': 'web'})
        self.assertEqual(rc, 0)
        self.assertTrue(out.endswith('\n\nTags:\n  team:  web\n'), out)
