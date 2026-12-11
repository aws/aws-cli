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
"""Unit tests for ``EnvCreateCommand`` (``aws amplifygen3 env create``).

Coverage:
* Happy path — single api call with (app, env_name), success summary
  contains both names AND ``aws amplifygen3 deploy -e <env_name>``, RC 0.
* Each validation failure (no STS / no api call): empty name, whitespace,
  name too long, leading-hyphen, bad-chars.
* App not resolvable → RC 2, no STS / api call.
* AuthError → RC 1, no api call.
* Service errors (ResourceConflictException, ResourceNotFoundException,
  BadRequestException, TooManyRequestsException, InternalFailureException,
  AccessDeniedException, UnauthorizedException) → RC 1, exact message.
* Network / transport error → RC 1.
* KeyboardInterrupt → RC 0, "Cancelled.\\n" on stdout.
* Surrounding whitespace is stripped before the name reaches the api.
* --app / --config overrides are forwarded to resolve_app_name.
* amplify.jsonc mtime is unchanged across success and failure paths.

Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 6.1, 6.2, 6.3,
              6.4, 6.5, 6.6, 6.7, 7.1, 7.2, 7.3, 7.4
Properties: 1, 2, 11
"""

import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import ANY, MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.env.create import EnvCreateCommand
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    ConfigError,
    AmplifyError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
)

# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_session(sts_raises=False):
    """Return a minimal botocore session mock.

    When *sts_raises* is True the STS ``get_caller_identity`` call raises
    ``NoCredentialsError``, simulating missing credentials.
    """
    session = MagicMock()
    sts = MagicMock()
    if sts_raises:
        from botocore.exceptions import NoCredentialsError

        sts.get_caller_identity.side_effect = NoCredentialsError()
    else:
        sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    return session


def _make_command(session=None):
    return EnvCreateCommand(session or _make_session())


def _make_parsed_args(
    name='staging',
    app=None,
    config=None,
    role_permissions_mode=None,
    auth_config=None,
    max_backend_capacity_units=None,
    backup_retention_days=None,
    git_branch=None,
    tags=None,
):
    args = MagicMock()
    args.name = name
    args.app = app
    args.config = config
    args.role_permissions_mode = role_permissions_mode
    args.auth_config = auth_config
    args.max_backend_capacity_units = max_backend_capacity_units
    args.backup_retention_days = backup_retention_days
    # argparse's append action: None when the flag is absent, else a list.
    args.git_branch = git_branch
    # The map the CLI parsed from --tags, or None when it is absent.
    args.tags = tags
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


# Sentinel to distinguish "omit create_result" from "pass None explicitly".
_DEFAULT = object()


def _connected_app():
    """A GetApp response for an app connected to a GitHub repository."""
    return {
        'AppName': 'my-app',
        'SourceConfig': {
            'GitHubSource': {
                'RepositoryUrl': 'https://github.com/acme/app',
                'ProductionBranch': 'main',
            }
        },
    }


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    create_result=_DEFAULT,
    create_side_effect=None,
    resolve_app_return='my-app',
    resolve_app_side_effect=None,
    iam_delete_side_effect=None,
    get_environment_side_effect=_DEFAULT,
    get_app_return=_DEFAULT,
    create_role_mock=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls)``.

    ``get_app_return`` is what ``api.get_app`` returns. It is read only
    with ``--git-branch``, and defaults to an app connected to a GitHub
    repository. ``create_role_mock`` replaces ``create_iam_role_for_env``
    so a caller can assert whether the role was created.

    Patches applied:
    * ``AmplifyApiClient`` in the create module.
    * ``validate_aws_credentials`` in the create module.
    * ``_resolve_app_or_exit`` in the create module.
    * ``create_iam_role_for_env`` in the create module.
    * ``delete_iam_role_for_env`` in the create module.

    ``get_environment_side_effect`` drives the step-4 pre-flight conflict
    check. It defaults to raising ``AmplifyResourceNotFoundError`` -- the
    "name is free" path every test other than the conflict tests wants.
    Leaving it as a bare ``MagicMock`` return would look like an existing
    environment and short-circuit every test into the conflict branch.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
        ) as mock_api_cls,
        patch(
            'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
        ) as mock_creds,
        patch(
            'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
        ) as mock_resolve,
        patch(
            'awscli.customizations.amplifygen3.env.create.create_iam_role_for_env',
            **(
                {'new': create_role_mock}
                if create_role_mock is not None
                else {
                    'return_value': {
                        'role_name': 'Amplify-my-app-staging-role-abcd1234',
                        'role_arn': 'arn:aws:iam::123456789012:role/Amplify-my-app-staging-role-abcd1234',
                    }
                }
            ),
        ),
        patch(
            'awscli.customizations.amplifygen3.env.create.delete_iam_role_for_env',
        ) as mock_iam_delete,
    ):
        api = mock_api_cls.return_value

        # Wire up the step-4 pre-flight check. Default: the environment
        # does not exist yet, so creation proceeds.
        if get_environment_side_effect is _DEFAULT:
            api.get_environment.side_effect = AmplifyResourceNotFoundError(
                "Environment 'staging' not found in app 'my-app'."
            )
        else:
            api.get_environment.side_effect = get_environment_side_effect

        api.get_app.return_value = (
            _connected_app() if get_app_return is _DEFAULT else get_app_return
        )

        # Wire up create_environment.
        if create_side_effect is not None:
            api.create_environment.side_effect = create_side_effect
        elif create_result is _DEFAULT:
            api.create_environment.return_value = {}
        else:
            api.create_environment.return_value = create_result

        # Wire up app resolution.
        if resolve_app_side_effect is not None:
            mock_resolve.side_effect = resolve_app_side_effect
        else:
            mock_resolve.return_value = resolve_app_return

        if iam_delete_side_effect is not None:
            mock_iam_delete.side_effect = iam_delete_side_effect

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestHappyPath(unittest.TestCase):
    """Successful creation flow."""

    def test_rc_0_on_success(self):
        cmd = _make_command()
        rc, _, _, _ = _run(cmd)
        self.assertEqual(rc, 0)

    def test_single_api_call_with_app_and_env_name(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name='staging'),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        api.create_environment.assert_called_once_with(
            'my-app',
            'staging',
            'arn:aws:iam::123456789012:role/Amplify-my-app-staging-role-abcd1234',
            role_permissions_mode=None,
            backend_config=None,
            git_branch=None,
            tags=None,
        )

    def test_success_summary_contains_env_name(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(name='qa'),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        self.assertIn('qa', stdout)

    def test_success_summary_contains_app_name(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(name='qa'),
            resolve_app_return='other-app',
        )
        self.assertEqual(rc, 0)
        self.assertIn('other-app', stdout)

    def test_success_summary_contains_deploy_command(self):
        """'aws amplifygen3 deploy -e <env_name>' must appear."""
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(name='staging'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('aws amplifygen3 deploy -e staging', stdout)

    def test_success_summary_contains_tick_mark(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(cmd, parsed_args=_make_parsed_args(name='qa'))
        self.assertEqual(rc, 0)
        self.assertIn('\u2713', stdout)

    def test_stderr_is_empty_on_success(self):
        cmd = _make_command()
        rc, _, stderr, _ = _run(cmd)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')


class TestStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document naming what was created,
    instead of the human banner (which ignored the flags entirely)."""

    _ARN = 'arn:aws:amplifygen3:us-east-2:123456789012:app/my-app/environment/staging'

    def _run_json(self, **globals_kwargs):
        globals_kwargs.setdefault('output', 'json')
        session = _make_session()
        # A real session resolves an unset ``output`` config to None, which
        # the formatter then defaults to json.
        session.get_config_variable.return_value = None
        return _run(
            _make_command(session),
            parsed_args=_make_parsed_args(name='staging'),
            parsed_globals=_make_parsed_globals(**globals_kwargs),
            create_result={
                'EnvironmentArn': self._ARN,
                'ResponseMetadata': {'HTTPStatusCode': 201},
            },
        )

    def test_json_output_is_a_single_document(self):
        rc, stdout, stderr, _ = self._run_json()
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': 'my-app',
                'EnvironmentName': 'staging',
                'EnvironmentArn': self._ARN,
            },
        )
        self.assertEqual(stderr, '')

    def test_json_output_has_no_human_banner(self):
        _, stdout, _, _ = self._run_json()
        self.assertNotIn('\u2713', stdout)
        self.assertNotIn('Created environment', stdout)
        self.assertNotIn('Deploy to it', stdout)

    def test_json_output_drops_response_metadata(self):
        _, stdout, _, _ = self._run_json()
        self.assertNotIn('ResponseMetadata', stdout)

    def test_query_selects_from_the_document(self):
        # The CLI hands commands --query as a compiled JMESPath expression.
        rc, stdout, _, _ = self._run_json(
            output=None,
            query=jmespath.compile('EnvironmentArn'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), self._ARN)

    def test_other_formats_take_the_structured_path(self):
        rc, stdout, _, _ = self._run_json(output='text')
        self.assertEqual(rc, 0)
        self.assertIn(self._ARN, stdout)
        self.assertNotIn('Created environment', stdout)

    @staticmethod
    def _role_waiting_on_stdout(*args, **kwargs):
        # What iam.py's propagation wait prints off a terminal.
        sys.stdout.write('Waiting for IAM role to become available...\n')
        return {
            'role_name': 'Amplify-my-app-staging-role-abcd1234',
            'role_arn': 'arn:aws:iam::123456789012:role/'
            'Amplify-my-app-staging-role-abcd1234',
        }

    def test_json_output_moves_the_iam_wait_to_stderr(self):
        session = _make_session()
        session.get_config_variable.return_value = None
        rc, stdout, stderr, _ = _run(
            _make_command(session),
            parsed_args=_make_parsed_args(name='staging'),
            parsed_globals=_make_parsed_globals(output='json'),
            create_result={'EnvironmentArn': self._ARN},
            create_role_mock=MagicMock(
                side_effect=self._role_waiting_on_stdout
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout)['EnvironmentName'], 'staging')
        self.assertIn('Waiting for IAM role to become available', stderr)

    def test_human_output_keeps_the_iam_wait_on_stdout(self):
        rc, stdout, stderr, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='staging'),
            create_role_mock=MagicMock(
                side_effect=self._role_waiting_on_stdout
            ),
        )
        self.assertEqual(rc, 0)
        self.assertIn('Waiting for IAM role to become available', stdout)
        self.assertNotIn('Waiting for IAM role', stderr)

    def test_every_output_format_renders_the_document(self):
        for fmt, expected in (
            ('table', '|  EnvironmentName|  staging'),
            ('yaml', 'EnvironmentName: staging'),
            ('yaml-stream', '- AppName: my-app'),
        ):
            with self.subTest(output=fmt):
                rc, stdout, stderr, _ = self._run_json(output=fmt)
                self.assertEqual(rc, 0)
                self.assertIn(expected, stdout)
                self.assertIn(self._ARN, stdout)
                self.assertNotIn('Created environment', stdout)
                self.assertEqual(stderr, '')

    def test_output_off_prints_nothing(self):
        rc, stdout, stderr, _ = self._run_json(output='off')
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, '')
        self.assertEqual(stderr, '')

    def test_without_output_flag_the_human_banner_is_unchanged(self):
        rc, stdout, _, _ = _run(_make_command())
        self.assertEqual(rc, 0)
        self.assertIn("Created environment 'staging' in app 'my-app'", stdout)
        self.assertIn(
            'Next:\n  Deploy to it:\n    aws amplifygen3 deploy -e staging\n',
            stdout,
        )


# ---------------------------------------------------------------------------
# Surrounding whitespace is stripped
# ---------------------------------------------------------------------------


class TestWhitespacStripping(unittest.TestCase):
    """Surrounding whitespace is stripped before validation."""

    def test_whitespace_stripped_from_name_before_api_call(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name='  staging  '),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        # The api must receive the stripped name, not the padded one.
        api.create_environment.assert_called_once_with(
            'my-app',
            'staging',
            'arn:aws:iam::123456789012:role/Amplify-my-app-staging-role-abcd1234',
            role_permissions_mode=None,
            backend_config=None,
            git_branch=None,
            tags=None,
        )

    def test_whitespace_only_name_rejected_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name='   '),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('non-empty string', stderr)
        api = mock_api_cls.return_value
        self.assertEqual(api.create_environment.call_count, 0)


# ---------------------------------------------------------------------------
# Validation failures — no STS / no api call
# ---------------------------------------------------------------------------


class TestValidationFailures(unittest.TestCase):
    """Local validation fails before any wire call."""

    def _assert_no_wire_calls(self, mock_api_cls, mock_creds=None):
        api = mock_api_cls.return_value
        self.assertEqual(api.create_environment.call_count, 0)

    def test_empty_name_returns_rc2_and_no_api_call(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name=''),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('non-empty string', stderr)
        self._assert_no_wire_calls(mock_api_cls)

    def test_name_too_long_returns_rc2(self):
        cmd = _make_command()
        long_name = 'a' * 64
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name=long_name),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('63-character limit', stderr)
        self._assert_no_wire_calls(mock_api_cls)

    def test_leading_hyphen_returns_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name='-staging'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('hyphen', stderr)
        self._assert_no_wire_calls(mock_api_cls)

    def test_invalid_characters_returns_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name='my_env'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('letters, digits, and hyphens', stderr)
        self._assert_no_wire_calls(mock_api_cls)

    def test_no_sts_call_on_validation_failure(self):
        """validate_aws_credentials must NOT be called on validation failure."""
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ) as mock_creds,
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(name=''),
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
        rc, _, stderr, _ = _run(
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
        rc, _, _, mock_api_cls = _run(
            cmd,
            resolve_app_side_effect=ConfigError('Could not resolve'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        api = mock_api_cls.return_value
        self.assertEqual(api.create_environment.call_count, 0)

    def test_no_sts_call_on_unresolvable_app(self):
        """validate_aws_credentials must NOT be called when
        app resolution fails."""
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ) as mock_creds,
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.side_effect = AmplifyError('Could not resolve')
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(name='staging'),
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
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ) as mock_creds,
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'my-app'
            mock_api_cls.return_value.get_environment.side_effect = (
                AmplifyResourceNotFoundError('not found')
            )
            mock_creds.side_effect = AuthError(
                'AWS credentials not found. Configure credentials and try again.'
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(name='staging'),
                    _make_parsed_globals(),
                )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('credentials', stderr.getvalue())

    def test_auth_error_no_api_call(self):
        """No service call when auth fails."""
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ) as mock_creds,
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'my-app'
            mock_api_cls.return_value.get_environment.side_effect = (
                AmplifyResourceNotFoundError('not found')
            )
            mock_creds.side_effect = AuthError('No credentials.')
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(name='staging'),
                    _make_parsed_globals(),
                )
        api = mock_api_cls.return_value
        self.assertEqual(api.create_environment.call_count, 0)


# ---------------------------------------------------------------------------
# Service / wire errors
# ---------------------------------------------------------------------------


class TestCPErrors(unittest.TestCase):
    """Service error codes → RC 1 with exact message."""

    def test_resource_conflict_exception(self):
        """Already exists."""
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(name='staging'),
            create_side_effect=AmplifyError(
                "Environment 'staging' already exists in app 'my-app'."
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('already exists', stderr)
        self.assertIn('staging', stderr)

    def test_resource_not_found_exception(self):
        """App not found."""
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            create_side_effect=AmplifyError("App 'my-app' not found."),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('not found', stderr)

    def test_bad_request_exception(self):
        """Invalid request."""
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            create_side_effect=AmplifyError(
                'Invalid request: EnvironmentName is too short.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Invalid request', stderr)

    def test_too_many_requests_exception(self):
        """Rate / limit exceeded."""
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            create_side_effect=AmplifyError("Throttled: limit exceeded."),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertNotEqual(stderr, '')

    def test_internal_failure_exception(self):
        """Internal service error."""
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            create_side_effect=AmplifyError(
                'Internal error; try again in a moment.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Internal error', stderr)

    def test_access_denied_exception(self):
        """Auth failure."""
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            create_side_effect=AmplifyError(
                'Authentication failed: Access denied by IAM policy.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed', stderr)

    def test_unauthorized_exception(self):
        """Unauthorized."""
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            create_side_effect=AmplifyError(
                'Authentication failed: Not authorized.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed', stderr)

    def test_stdout_is_empty_on_service_error(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            create_side_effect=AmplifyError('Something went wrong.'),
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
        rc, _, stderr, _ = _run(
            cmd,
            create_side_effect=AmplifyError(
                'Network error calling Amplify: Connection refused.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Network error', stderr)

    def test_network_error_stdout_is_empty(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            create_side_effect=AmplifyError(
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
        rc, _, _, _ = _run(
            cmd,
            create_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)

    def test_keyboard_interrupt_writes_cancelled_to_stderr(self):
        cmd = _make_command()
        rc, _, stderr, _ = _run(
            cmd,
            create_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)
        self.assertEqual(stderr, 'Cancelled.\n')

    def test_keyboard_interrupt_stdout_is_empty(self):
        cmd = _make_command()
        rc, stdout, _, _ = _run(
            cmd,
            create_side_effect=KeyboardInterrupt(),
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
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'explicit-app'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(
                        name='staging',
                        app='explicit-app',
                    ),
                    _make_parsed_globals(),
                )
            # parsed_args with app='explicit-app' was passed to
            # _resolve_app_or_exit; verify the mock was called with
            # the args object (content-based assertion).
            call_args = mock_resolve.call_args
            passed_args = call_args[0][0]
            self.assertEqual(passed_args.app, 'explicit-app')

    def test_config_override_forwarded(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials',
                return_value='123456789012',
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'my-app'
            mock_api_cls.return_value.get_environment.side_effect = (
                AmplifyResourceNotFoundError('not found')
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(
                        name='staging',
                        config='/tmp/custom.jsonc',
                    ),
                    _make_parsed_globals(),
                )
            call_args = mock_resolve.call_args
            passed_args = call_args[0][0]
            self.assertEqual(passed_args.config, '/tmp/custom.jsonc')


# ---------------------------------------------------------------------------
# amplify.jsonc mtime unchanged
# ---------------------------------------------------------------------------


class TestAmplifyJsoncMtimeUnchanged(unittest.TestCase):
    """amplify.jsonc is never written on any code path.

    Uses the real _resolve_app_or_exit so production code actually
    reads the file on disk. Only the network boundary (AmplifyApiClient,
    validate_aws_credentials) is mocked. After each run the file's mtime
    and bytes are asserted unchanged.
    """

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
        name='staging',
        create_side_effect=None,
        auth_side_effect=None,
    ):
        """Run _run_main with real _resolve_app_or_exit.

        Passes config=amplify_jsonc_path so the resolver reads the real
        file. Only the network boundary is mocked.
        """
        cmd = _make_command()
        parsed_args = _make_parsed_args(name=name, config=amplify_jsonc_path)

        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials',
                return_value='123456789012',
            ) as mock_creds,
        ):
            # Step-4 pre-flight: the environment does not exist yet, so
            # creation proceeds. Unconditional -- every caller of this
            # helper needs it, not just the create-failure cases.
            mock_api_cls.return_value.get_environment.side_effect = (
                AmplifyResourceNotFoundError('not found')
            )
            if create_side_effect is not None:
                mock_api_cls.return_value.create_environment.side_effect = (
                    create_side_effect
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
                create_side_effect=AmplifyError(
                    "Environment 'staging' already exists in app 'my-app'."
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


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """Arg-table registers --name, --app, --config."""

    def setUp(self):
        self.cmd = _make_command()
        self.arg_table = self.cmd.arg_table

    def test_name_arg_is_present(self):
        self.assertIn('name', self.arg_table)

    def test_app_arg_is_present(self):
        self.assertIn('app', self.arg_table)

    def test_config_arg_is_present(self):
        self.assertIn('config', self.arg_table)

    def test_name_arg_is_required(self):
        self.assertTrue(self.arg_table['name'].required)

    def test_app_arg_is_optional(self):
        self.assertFalse(self.arg_table['app'].required)

    def test_config_arg_is_optional(self):
        self.assertFalse(self.arg_table['config'].required)


# ---------------------------------------------------------------------------
# IAM role rollback on service failure
# ---------------------------------------------------------------------------


class TestIamRoleRollbackOnCPFailure(unittest.TestCase):
    """IAM role is deleted when create_environment fails."""

    def test_iam_role_deleted_on_service_error(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ) as mock_resolve,
            patch(
                'awscli.customizations.amplifygen3.env.create.create_iam_role_for_env',
                return_value={
                    'role_name': 'Amplify-my-app-staging-role-abcd1234',
                    'role_arn': 'arn:aws:iam::123:role/Amplify-my-app-staging-role-abcd1234',
                },
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create.delete_iam_role_for_env',
            ) as mock_iam_delete,
        ):
            mock_resolve.return_value = 'my-app'
            mock_api_cls.return_value.get_environment.side_effect = (
                AmplifyResourceNotFoundError('not found')
            )
            mock_api_cls.return_value.create_environment.side_effect = (
                AmplifyError('service failure')
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(name='staging'),
                    _make_parsed_globals(region='us-east-1'),
                )
            self.assertEqual(rc, GENERAL_ERROR_RC)
            mock_iam_delete.assert_called_once_with(
                cmd._session,
                'Amplify-my-app-staging-role-abcd1234',
                region_name='us-east-1',
                parsed_globals=ANY,
            )

    def test_iam_role_not_deleted_on_success(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ) as mock_resolve,
            patch(
                'awscli.customizations.amplifygen3.env.create.create_iam_role_for_env',
                return_value={
                    'role_name': 'Amplify-my-app-staging-role-abcd1234',
                    'role_arn': 'arn:aws:iam::123:role/Amplify-my-app-staging-role-abcd1234',
                },
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create.delete_iam_role_for_env',
            ) as mock_iam_delete,
        ):
            mock_resolve.return_value = 'my-app'
            mock_api_cls.return_value.get_environment.side_effect = (
                AmplifyResourceNotFoundError('not found')
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(name='staging'),
                    _make_parsed_globals(),
                )
            self.assertEqual(rc, 0)
            mock_iam_delete.assert_not_called()

    def test_iam_role_deleted_on_keyboard_interrupt(self):
        """KeyboardInterrupt from create_environment triggers rollback."""
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ) as mock_resolve,
            patch(
                'awscli.customizations.amplifygen3.env.create.create_iam_role_for_env',
                return_value={
                    'role_name': 'Amplify-my-app-staging-role-abcd1234',
                    'role_arn': 'arn:aws:iam::123:role/Amplify-my-app-staging-role-abcd1234',
                },
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create.delete_iam_role_for_env',
            ) as mock_iam_delete,
        ):
            mock_resolve.return_value = 'my-app'
            mock_api_cls.return_value.get_environment.side_effect = (
                AmplifyResourceNotFoundError('not found')
            )
            mock_api_cls.return_value.create_environment.side_effect = (
                KeyboardInterrupt()
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(name='staging'),
                    _make_parsed_globals(),
                )
            self.assertEqual(rc, 130)
            mock_iam_delete.assert_called_once()

    def test_iam_role_not_deleted_on_keyboard_interrupt_during_create(self):
        """KeyboardInterrupt from create_iam_role_for_env itself means the
        role_result was never assigned, so delete cannot be called (the role
        name is unknown)."""
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ) as mock_resolve,
            patch(
                'awscli.customizations.amplifygen3.env.create.create_iam_role_for_env',
                side_effect=KeyboardInterrupt(),
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create.delete_iam_role_for_env',
            ) as mock_iam_delete,
        ):
            mock_resolve.return_value = 'my-app'
            mock_api_cls.return_value.get_environment.side_effect = (
                AmplifyResourceNotFoundError('not found')
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(name='staging'),
                    _make_parsed_globals(),
                )
            self.assertEqual(rc, 130)
            mock_iam_delete.assert_not_called()


# ---------------------------------------------------------------------------
# Step-4 pre-flight conflict check
# ---------------------------------------------------------------------------


class TestExistingEnvironmentPreflight(unittest.TestCase):
    """A name that is already taken is rejected before any IAM write.

    Checking first spares the user a role create and an IAM propagation
    wait just to reach a predictable error.
    """

    _EXISTING = {'EnvironmentName': 'staging', 'AppName': 'my-app'}

    def _run_with_existing_env(self, name='staging'):
        """Drive the command with get_environment reporting a hit.

        Returns ``(rc, stdout, stderr, mock_create_role, mock_delete_role,
        api)`` so callers can assert both the outcome and that the IAM
        path was never entered.
        """
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit',
                return_value='my-app',
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create.create_iam_role_for_env',
            ) as mock_create_role,
            patch(
                'awscli.customizations.amplifygen3.env.create.delete_iam_role_for_env',
            ) as mock_delete_role,
        ):
            api = mock_api_cls.return_value
            api.get_environment.return_value = self._EXISTING
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(name=name),
                    _make_parsed_globals(),
                )
        return (
            rc,
            stdout.getvalue(),
            stderr.getvalue(),
            mock_create_role,
            mock_delete_role,
            api,
        )

    def test_returns_conflict_exit_code(self):
        rc, _, _, _, _, _ = self._run_with_existing_env()
        self.assertEqual(rc, SERVICE_CONFLICT_RC)

    def test_no_iam_role_is_created(self):
        # The whole point: the expensive path is never entered.
        _, _, _, mock_create_role, _, _ = self._run_with_existing_env()
        mock_create_role.assert_not_called()

    def test_no_iam_role_rollback_is_attempted(self):
        # Nothing was created, so there is nothing to roll back.
        _, _, _, _, mock_delete_role, _ = self._run_with_existing_env()
        mock_delete_role.assert_not_called()

    def test_create_environment_is_not_called(self):
        _, _, _, _, _, api = self._run_with_existing_env()
        api.create_environment.assert_not_called()

    def test_does_not_print_the_iam_propagation_wait(self):
        # The reported symptom: "Waiting for IAM role to become
        # available..." on a name that already exists.
        _, stdout, stderr, _, _, _ = self._run_with_existing_env()
        self.assertNotIn('Waiting for IAM role', stdout)
        self.assertNotIn('Waiting for IAM role', stderr)

    def test_error_names_the_environment_and_app(self):
        _, _, stderr, _, _, _ = self._run_with_existing_env()
        self.assertIn('staging', stderr)
        self.assertIn('my-app', stderr)
        self.assertIn('already exists', stderr)

    def test_error_suggests_deploying_to_the_existing_environment(self):
        _, _, stderr, _, _, _ = self._run_with_existing_env()
        self.assertIn('aws amplifygen3 deploy -e staging', stderr)

    def test_preflight_is_a_get_on_the_resolved_app_and_name(self):
        _, _, _, _, _, api = self._run_with_existing_env()
        api.get_environment.assert_called_once_with('my-app', 'staging')

    def test_no_success_summary_is_printed(self):
        _, stdout, _, _, _, _ = self._run_with_existing_env()
        self.assertNotIn('Created environment', stdout)

    def test_absent_environment_proceeds_to_role_creation(self):
        # The complementary path: NotFound means the name is free, so the
        # command must carry on rather than treating it as an error.
        cmd = _make_command()
        rc, stdout, _, mock_api_cls = _run(cmd)
        self.assertEqual(rc, 0)
        self.assertIn('Created environment', stdout)
        mock_api_cls.return_value.create_environment.assert_called_once()

    def test_preflight_runs_before_the_role_is_created(self):
        # Ordering matters, not just the outcome: assert the read happens
        # before the IAM write on the success path too.
        cmd = _make_command()
        order = []
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit',
                return_value='my-app',
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create.create_iam_role_for_env',
            ) as mock_create_role,
            patch(
                'awscli.customizations.amplifygen3.env.create.delete_iam_role_for_env',
            ),
        ):
            api = mock_api_cls.return_value

            def _get_env(*a, **k):
                order.append('get_environment')
                raise AmplifyResourceNotFoundError('not found')

            def _create_role(*a, **k):
                order.append('create_iam_role_for_env')
                return {'role_name': 'r', 'role_arn': 'arn:aws:iam::1:role/r'}

            api.get_environment.side_effect = _get_env
            mock_create_role.side_effect = _create_role
            with (
                patch('sys.stdout', io.StringIO()),
                patch('sys.stderr', io.StringIO()),
            ):
                cmd._run_main(
                    _make_parsed_args(name='staging'),
                    _make_parsed_globals(),
                )
        self.assertEqual(order, ['get_environment', 'create_iam_role_for_env'])

    def test_unexpected_preflight_error_does_not_create_an_environment(self):
        # A transient failure on the pre-flight read must not be mistaken
        # for "name is free" -- proceeding would land back in the
        # expensive-failure path this check exists to avoid.
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            get_environment_side_effect=AmplifyError('throttled'),
        )
        self.assertNotEqual(rc, 0)
        self.assertIn('throttled', stderr)
        mock_api_cls.return_value.create_environment.assert_not_called()


# ---------------------------------------------------------------------------
# IAM role provisioning
# ---------------------------------------------------------------------------


class TestRoleProvisioningWiring(unittest.TestCase):
    """The environment role is always created via direct IAM CreateRole
    (create_iam_role_for_env) and the returned role_arn is forwarded
    unchanged to api.create_environment."""

    _ROLE_NAME = 'Amplify-my-app-staging-role-abcd1234'
    _ROLE_ARN = (
        'arn:aws:iam::123456789012:role/Amplify-my-app-staging-role-abcd1234'
    )

    def _run(self, parsed_args=None):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit'
            ) as mock_resolve,
            patch(
                'awscli.customizations.amplifygen3.env.create.create_iam_role_for_env',
                return_value={
                    'role_name': self._ROLE_NAME,
                    'role_arn': self._ROLE_ARN,
                },
            ) as mock_create_role,
            patch(
                'awscli.customizations.amplifygen3.env.create.delete_iam_role_for_env',
            ),
        ):
            mock_resolve.return_value = 'my-app'
            mock_api_cls.return_value.get_environment.side_effect = (
                AmplifyResourceNotFoundError('not found')
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    parsed_args or _make_parsed_args(name='staging'),
                    _make_parsed_globals(),
                )
        return rc, mock_create_role, mock_api_cls

    def test_role_arn_forwarded_unchanged_to_create_environment(self):
        rc, _, mock_api_cls = self._run()
        self.assertEqual(rc, 0)
        args, _ = mock_api_cls.return_value.create_environment.call_args
        # create_environment(app, env_name, role_arn)
        self.assertEqual(args[2], self._ROLE_ARN)


# ---------------------------------------------------------------------------
# --role-permissions-mode wiring
# ---------------------------------------------------------------------------


class TestRolePermissionsMode(unittest.TestCase):
    """--role-permissions-mode is validated, normalized, and forwarded."""

    def test_scoped_forwarded_as_uppercase(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                name='staging',
                role_permissions_mode='scoped',
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        _, kwargs = api.create_environment.call_args
        self.assertEqual(kwargs['role_permissions_mode'], 'SCOPED')

    def test_full_forwarded_as_uppercase(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                name='staging',
                role_permissions_mode='full',
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        _, kwargs = api.create_environment.call_args
        self.assertEqual(kwargs['role_permissions_mode'], 'FULL')

    def test_case_insensitive_mixed_case(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                name='staging',
                role_permissions_mode='FuLl',
            ),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        _, kwargs = api.create_environment.call_args
        self.assertEqual(kwargs['role_permissions_mode'], 'FULL')

    def test_invalid_value_returns_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(
                name='staging',
                role_permissions_mode='invalid',
            ),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--role-permissions-mode must be SCOPED or FULL', stderr)
        api = mock_api_cls.return_value
        self.assertEqual(api.create_environment.call_count, 0)

    def test_omitted_not_sent_to_api(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls = _run(
            cmd,
            parsed_args=_make_parsed_args(name='staging'),
            resolve_app_return='my-app',
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        _, kwargs = api.create_environment.call_args
        self.assertEqual(kwargs.get('role_permissions_mode'), None)

    def test_arg_table_contains_role_permissions_mode(self):
        cmd = _make_command()
        self.assertIn('role-permissions-mode', cmd.arg_table)

    def test_arg_table_role_permissions_mode_is_optional(self):
        cmd = _make_command()
        self.assertFalse(cmd.arg_table['role-permissions-mode'].required)


# ---------------------------------------------------------------------------
# --git-branch
# ---------------------------------------------------------------------------


class TestGitBranch(unittest.TestCase):
    """--git-branch sets the new environment's branch tracking."""

    def _create(self, git_branch, **kwargs):
        """Run env create with *git_branch*; returns (rc, stdout, stderr,
        api, roles_mock)."""
        roles_mock = MagicMock(
            return_value={
                'role_name': 'Amplify-my-app-staging-role-abcd1234',
                'role_arn': 'arn:aws:iam::123456789012:role/'
                'Amplify-my-app-staging-role-abcd1234',
            }
        )
        rc, out, err, mock_api_cls = _run(
            _make_command(),
            _make_parsed_args(git_branch=git_branch),
            create_role_mock=roles_mock,
            **kwargs,
        )
        return rc, out, err, mock_api_cls.return_value, roles_mock

    def _assert_nothing_created(self, api, roles_mock):
        roles_mock.assert_not_called()
        api.create_environment.assert_not_called()

    # --- the patterns reach CreateEnvironment ---

    def test_patterns_reach_create_environment(self):
        rc, _, err, api, _ = self._create(['main', 'release/*', '!hotfix'])
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            api.create_environment.call_args.kwargs['git_branch'],
            ['main', 'release/*', '!hotfix'],
        )

    def test_patterns_are_stripped_and_deduplicated(self):
        rc, _, _, api, _ = self._create([' main ', 'main', 'release/*'])
        self.assertEqual(rc, 0)
        self.assertEqual(
            api.create_environment.call_args.kwargs['git_branch'],
            ['main', 'release/*'],
        )

    def test_without_the_flag_no_patterns_are_sent_and_the_app_is_not_read(
        self,
    ):
        rc, out, _, api, _ = self._create(None)
        self.assertEqual(rc, 0)
        self.assertIsNone(
            api.create_environment.call_args.kwargs['git_branch'],
        )
        api.get_app.assert_not_called()
        self.assertNotIn('Tracks branches', out)

    def test_summary_lists_the_tracked_branches(self):
        rc, out, _, _, _ = self._create(['main', 'release/*'])
        self.assertEqual(rc, 0)
        self.assertIn(
            "Created environment 'staging' in app 'my-app'\n"
            '  Tracks branches: main, release/*. A push to a matching '
            'branch deploys here.\n',
            out,
        )
        self.assertIn('aws amplifygen3 deploy -e staging', out)

    # --- the app must be connected, checked before the role ---

    def test_unconnected_app_is_rejected_before_the_role(self):
        rc, out, err, api, roles_mock = self._create(
            ['main'],
            get_app_return={'AppName': 'my-app'},
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self._assert_nothing_created(api, roles_mock)
        self.assertIn(
            "App 'my-app' is not connected to a Git repository, so the new "
            "environment can't track branches. No environment was created.",
            err,
        )
        self.assertIn('aws amplifygen3 app edit --git <repo-url>', err)
        self.assertEqual(out, '')

    def test_disconnected_app_is_rejected(self):
        rc, _, _, api, roles_mock = self._create(
            ['main'],
            get_app_return={
                'AppName': 'my-app',
                'SourceConfig': {'NoSource': {}},
            },
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self._assert_nothing_created(api, roles_mock)

    def test_gitlab_app_is_accepted(self):
        rc, _, err, api, _ = self._create(
            ['main'],
            get_app_return={
                'AppName': 'my-app',
                'SourceConfig': {
                    'GitLabSource': {
                        'RepositoryUrl': 'https://gitlab.com/grp/app',
                        'ProductionBranch': 'main',
                        'Owner': 'grp',
                    },
                },
            },
        )
        self.assertEqual(rc, 0, err)
        api.create_environment.assert_called_once()

    def test_missing_app_is_rejected_before_the_role(self):
        from awscli.customizations.amplifygen3.exit_codes import (
            SERVICE_NOT_FOUND_RC,
        )

        rc, _, err, api, roles_mock = self._create(
            ['main'],
            get_app_return=None,
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self._assert_nothing_created(api, roles_mock)
        self.assertIn("App 'my-app' does not exist.", err)

    def test_app_is_read_after_the_name_check(self):
        order = []
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
            patch(
                'awscli.customizations.amplifygen3.env.create.'
                'validate_aws_credentials',
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create._resolve_app_or_exit',
                return_value='my-app',
            ),
            patch(
                'awscli.customizations.amplifygen3.env.create.'
                'create_iam_role_for_env',
                side_effect=lambda *a, **kw: (
                    order.append('role')
                    or {
                        'role_name': 'r',
                        'role_arn': 'arn:r',
                    }
                ),
            ),
            patch('sys.stdout', io.StringIO()),
        ):
            api = mock_api_cls.return_value

            def _get_environment(*a, **kw):
                order.append('env')
                raise AmplifyResourceNotFoundError('free')

            api.get_environment.side_effect = _get_environment
            api.get_app.side_effect = lambda *a, **kw: (
                order.append('app') or _connected_app()
            )
            rc = cmd._run_main(
                _make_parsed_args(git_branch=['main']),
                _make_parsed_globals(),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(order, ['env', 'app', 'role'])

    # --- bad values fail locally, before any API call ---

    def _assert_rejected_locally(self, git_branch, message):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.create.'
                'validate_aws_credentials',
            ) as creds,
            patch(
                'awscli.customizations.amplifygen3.env.create.AmplifyApiClient'
            ) as mock_api_cls,
        ):
            stderr = io.StringIO()
            with patch('sys.stderr', stderr), patch('sys.stdout'):
                rc = cmd._run_main(
                    _make_parsed_args(git_branch=git_branch),
                    _make_parsed_globals(),
                )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        creds.assert_not_called()
        mock_api_cls.assert_not_called()
        self.assertIn(message, stderr.getvalue())

    def test_empty_value_is_rejected(self):
        for value in ([''], ['   '], ['main', '']):
            with self.subTest(value=value):
                self._assert_rejected_locally(
                    value,
                    '--git-branch needs a branch name or pattern.',
                )

    def test_invalid_pattern_is_rejected(self):
        for pattern in ('feat+x', 'rel*ease', '!', 'a b', '**', 'main!'):
            with self.subTest(pattern=pattern):
                self._assert_rejected_locally(
                    [pattern],
                    f"--git-branch '{pattern}' is not a valid branch pattern.",
                )

    def test_too_many_patterns_are_rejected(self):
        self._assert_rejected_locally(
            [f'b{i}' for i in range(51)],
            '--git-branch accepts at most 50 patterns (got 51).',
        )

    def test_too_long_pattern_is_rejected(self):
        self._assert_rejected_locally(
            ['a' * 257],
            '--git-branch patterns must be at most 256',
        )

    # --- argument table ---

    def test_flag_is_optional_and_repeatable(self):
        arg = _make_command().arg_table['git-branch']
        self.assertFalse(arg.required)
        self.assertEqual(arg._action, 'append')

    def test_help_says_pushes_deploy_and_a_repository_is_needed(self):
        help_text = _make_command().arg_table['git-branch'].documentation
        self.assertIn('A push to a matching branch deploys', help_text)
        self.assertIn('connected to a git repository', help_text)
        self.assertIn('--deploy-on-pull-request enable', help_text)

    # The same unit name as env edit's help and the output.
    def test_capacity_help_names_the_bcu_unit(self):
        arg_table = _make_command().arg_table
        help_text = arg_table['max-backend-capacity-units'].documentation
        self.assertIn('in backend capacity units (BCUs), 1 to 256', help_text)
        self.assertIn(
            "The backend database's backup retention days, 1 to 35.",
            arg_table['backup-retention-days'].documentation,
        )


if __name__ == '__main__':
    unittest.main()


class TestBackendConfigFlags(unittest.TestCase):
    """--auth-config and the database flags are sent as BackendConfig."""

    def test_flags_are_sent_as_backend_config(self):
        import tempfile

        with tempfile.NamedTemporaryFile(
            'w', suffix='.jsonc', delete=False
        ) as f:
            f.write('// sign-in\n{"emailAndPassword": {"enabled": true}}')
        rc, _, _, mock_api_cls = _run(
            _make_command(),
            parsed_args=_make_parsed_args(
                auth_config=f.name,
                max_backend_capacity_units='4',
                backup_retention_days=7,
            ),
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.create_environment.call_args
        self.assertEqual(
            kwargs['backend_config'],
            {
                'Auth': '{"emailAndPassword":{"enabled":true}}',
                'Database': {
                    'MaxBackendCapacityUnits': 4,
                    'BackupRetentionDays': 7,
                },
            },
        )

    def test_no_flag_sends_no_backend_config(self):
        rc, _, _, mock_api_cls = _run(
            _make_command(), parsed_args=_make_parsed_args()
        )
        self.assertEqual(rc, 0)
        _, kwargs = mock_api_cls.return_value.create_environment.call_args
        self.assertIsNone(kwargs['backend_config'])

    def test_out_of_range_setting_fails_before_any_call(self):
        rc, _, stderr, mock_api_cls = _run(
            _make_command(),
            parsed_args=_make_parsed_args(backup_retention_days=36),
        )
        self.assertNotEqual(rc, 0)
        self.assertIn(
            '--backup-retention-days must be between 1 and 35', stderr
        )
        mock_api_cls.return_value.create_environment.assert_not_called()


# ---------------------------------------------------------------------------
# --tags
# ---------------------------------------------------------------------------


class TestTagFlag(unittest.TestCase):
    """``--tags`` reaches ``CreateEnvironment`` as ``Tags``."""

    def test_tags_reach_create_environment(self):
        rc, _, _, mock_api_cls = _run(
            _make_command(),
            parsed_args=_make_parsed_args(tags={'team': 'web', 'stage': 'qa'}),
        )
        self.assertEqual(rc, 0)
        kwargs = mock_api_cls.return_value.create_environment.call_args.kwargs
        self.assertEqual(kwargs['tags'], {'team': 'web', 'stage': 'qa'})

    def test_tags_reach_the_environment_role(self):
        create_role = MagicMock(
            return_value={
                'role_name': 'r',
                'role_arn': 'arn:aws:iam::1:role/r',
            }
        )
        rc, _, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(tags={'team': 'web'}),
            create_role_mock=create_role,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(create_role.call_args.kwargs['tags'], {'team': 'web'})

    def test_bad_tag_fails_before_the_role_is_created(self):
        create_role = MagicMock()
        rc, _, stderr, mock_api_cls = _run(
            _make_command(),
            parsed_args=_make_parsed_args(tags={'team': 'a#b'}),
            create_role_mock=create_role,
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("The value of tag 'team' has a character", stderr)
        create_role.assert_not_called()
        mock_api_cls.return_value.create_environment.assert_not_called()
