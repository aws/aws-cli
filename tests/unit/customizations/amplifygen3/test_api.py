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
"""Tests for the Amplify API client (botocore-backed).

Tests verify error translation logic — that botocore ClientError codes
are correctly mapped to AmplifyError, AmplifyResourceNotFoundError, and
GitConnectionError with the expected messages. The underlying botocore
client is mocked so no network calls are made.
"""

import argparse
import json
import socket
import unittest

import urllib3
from unittest import mock
from unittest.mock import MagicMock, patch

from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoRegionError,
    ParamValidationError,
    ReadTimeoutError,
    SSLError,
)

from awscli.botocore.loaders import create_loader
from awscli.botocore.model import ServiceModel
from awscli.botocore.serialize import create_serializer
from awscli.botocore.validate import validate_parameters
from awscli.customizations.amplifygen3.api import (
    GIT_ACCOUNT_NOT_CONNECTED,
    GIT_REPOSITORY_ACCESS_DENIED,
    ROLE_PERMISSIONS_MODES,
    UNSET,
    AmplifyApiClient,
    SERVICE_NAME,
    configured_region,
    WAF_REGION,
    console_url_host,
    git_authorization_redirect_url,
    git_connect_url,
    _TranslatingClient,
    build_access_control_rule,
    normalize_role_permissions_mode,
    resolve_account_id,
    split_access_control_rule,
)
from awscli.customizations.amplifygen3.constants import CONSOLE_URL_HOST
from awscli.customizations.amplifygen3.framework import (
    DEFAULT_OUTPUT_DIRECTORY,
)
from awscli.customizations.globalargs import (
    resolve_cli_connect_timeout,
    resolve_cli_read_timeout,
)
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    GitConnectionError,
    AmplifyError,
    AmplifyQuotaExceededError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    AmplifyServiceError,
    AmplifyThrottledError,
    NetworkError,
    UnknownOutcomeError,
    ValidationError,
    UnexpectedResponseError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_FAILURE_RC,
    UNKNOWN_OUTCOME_RC,
    UNREACHABLE_RC,
    SERVICE_NOT_FOUND_RC,
)

_ROLE_ARNS = [
    {'environment_type': 'production', 'role_arn': 'arn:prod'},
    {'environment_type': 'preview', 'role_arn': 'arn:preview'},
]


def _make_client():
    session = MagicMock()
    client = AmplifyApiClient(session)
    return client, session


# The two git failure messages CreateApp and UpdateApp return
_GIT_REPO_ACCESS_DENIED_MESSAGE = (
    'The repository does not exist or we do not have permissions to the '
    'specified repository. Verify your repository and its permissions and '
    'try again.'
)
_GIT_CONNECTION_NOT_FOUND_MESSAGE = (
    'The Git account is not connected for use. Check the app in your '
    'account and try again.'
)


def _client_error(code, message='error', status=400):
    """Build a botocore ClientError."""
    return ClientError(
        {
            'Error': {'Code': code, 'Message': message},
            'ResponseMetadata': {'HTTPStatusCode': status},
        },
        'TestOperation',
    )


# ------------------------------------------------------------------
# Init
# ------------------------------------------------------------------


class TestAmplifyApiClientInit(unittest.TestCase):
    def test_nothing_is_forced_when_no_region_or_endpoint_is_given(self):
        # The configured region and the service's endpoint rule set decide both.
        session = MagicMock()
        AmplifyApiClient(session)
        session.create_client.assert_called_once_with(SERVICE_NAME)

    def test_any_region_is_passed_through(self):
        for region in (
            'us-east-1',
            'us-east-2',
            'eu-west-1',
            'ap-southeast-2',
        ):
            with self.subTest(region=region):
                session = MagicMock()
                AmplifyApiClient(session, region_name=region)
                session.create_client.assert_called_once_with(
                    SERVICE_NAME,
                    region_name=region,
                )

    def test_custom_endpoint_is_passed_through(self):
        session = MagicMock()
        AmplifyApiClient(session, endpoint_url='https://custom/')
        session.create_client.assert_called_once_with(
            SERVICE_NAME,
            endpoint_url='https://custom/',
        )

    def test_no_configured_region_is_a_validation_error_naming_the_fix(self):
        session = MagicMock()
        session.create_client.side_effect = NoRegionError()
        with self.assertRaises(ValidationError) as ctx:
            AmplifyApiClient(session)
        err = ctx.exception
        self.assertEqual(err.exit_code, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('No AWS region is configured', str(err))
        self.assertIn('--region', err.hint)
        self.assertIn('AWS_REGION', err.hint)

    def test_creates_botocore_client(self):
        session = MagicMock()
        AmplifyApiClient(
            session, region_name='eu-west-1', endpoint_url='https://test/'
        )
        session.create_client.assert_any_call(
            SERVICE_NAME,
            region_name='eu-west-1',
            endpoint_url='https://test/',
        )

    def test_creates_only_the_amplifygen3_client(self):
        # Git account listing goes through the service's
        # ListGitConnections, so no second (console) client exists.
        session = MagicMock()
        AmplifyApiClient(session)
        self.assertEqual(session.create_client.call_count, 1)
        self.assertEqual(session.create_client.call_args[0][0], SERVICE_NAME)


class TestConfiguredRegion(unittest.TestCase):
    def test_the_flag_wins_over_the_session(self):
        session = MagicMock()
        session.get_config_variable.return_value = 'us-west-2'
        self.assertEqual(
            configured_region(session, argparse.Namespace(region='eu-west-1')),
            'eu-west-1',
        )

    def test_the_session_region_is_next(self):
        session = MagicMock()
        session.get_config_variable.return_value = 'us-west-2'
        self.assertEqual(configured_region(session), 'us-west-2')

    def test_nothing_configured_is_an_error_not_a_guess(self):
        session = MagicMock()
        session.get_config_variable.return_value = None
        with self.assertRaises(ValidationError):
            configured_region(session)


# ------------------------------------------------------------------
# GetApp
# ------------------------------------------------------------------


class TestGetApp(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.get_app = MagicMock(return_value={'AppName': 'proj'})
        result = client.get_app('proj')
        self.assertEqual(result, {'AppName': 'proj'})

    def test_passes_app_name_to_client(self):
        client, _ = _make_client()
        client._client.get_app = MagicMock(return_value={})
        client.get_app('my-app')
        client._client.get_app.assert_called_once_with(AppName='my-app')

    def test_returns_none_on_resource_not_found(self):
        client, _ = _make_client()
        client._client.get_app = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'not found', 404
            )
        )
        self.assertIsNone(client.get_app('missing'))

    def test_returns_none_on_not_found_exception(self):
        client, _ = _make_client()
        client._client.get_app = MagicMock(
            side_effect=_client_error('NotFoundException', 'not found', 404)
        )
        self.assertIsNone(client.get_app('missing'))

    def test_returns_none_on_404_status(self):
        client, _ = _make_client()
        client._client.get_app = MagicMock(
            side_effect=_client_error('SomeOther', 'gone', 404)
        )
        self.assertIsNone(client.get_app('missing'))

    def test_auth_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.get_app = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_app('proj')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_other_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.get_app = MagicMock(
            side_effect=_client_error('InternalFailureException', 'oops', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_app('proj')
        self.assertIn('Failed to check app', str(ctx.exception))


# ------------------------------------------------------------------
# CreateApp
# ------------------------------------------------------------------


class TestCreateApp(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={'AppName': 'p'})
        result = client.create_app('p', _ROLE_ARNS)
        self.assertEqual(result, {'AppName': 'p'})

    def test_passes_default_environments_configuration(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app('p', _ROLE_ARNS)
        kwargs = client._client.create_app.call_args.kwargs
        self.assertNotIn('EnvironmentRoles', kwargs)
        self.assertEqual(
            kwargs['DefaultEnvironmentsConfiguration'],
            [
                {
                    'EnvironmentType': 'PRODUCTION',
                    'EnvironmentPermissionsConfig': {
                        'ExecutionRoleArn': 'arn:prod'
                    },
                },
                {
                    'EnvironmentType': 'PREVIEW',
                    'EnvironmentPermissionsConfig': {
                        'ExecutionRoleArn': 'arn:preview'
                    },
                },
            ],
        )

    def test_does_not_send_environment_network_config(self):
        # create has no connector flags; connectors are attached later
        # with `network connect`.
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app('p', _ROLE_ARNS)
        kwargs = client._client.create_app.call_args.kwargs
        for entry in kwargs['DefaultEnvironmentsConfiguration']:
            self.assertNotIn('EnvironmentNetworkConfig', entry)

    def test_rejects_role_list_missing_an_environment_type(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        with self.assertRaises(ValidationError) as ctx:
            client.create_app('p', _ROLE_ARNS[:1])
        self.assertIn('PRODUCTION and PREVIEW', str(ctx.exception))
        self.assertIn('got 1 (PRODUCTION)', str(ctx.exception))
        client._client.create_app.assert_not_called()

    def test_includes_source_config_when_git_source_dict(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app(
            'p',
            _ROLE_ARNS,
            git_source={
                'repository_url': 'https://github.com/user/repo',
                'production_branch': 'main',
            },
        )
        kwargs = client._client.create_app.call_args.kwargs
        # AppSourceConfigRequest is a union of GitHubSource / GitLabSource;
        # a github.com URL selects GitHubSource, which declares no Owner.
        self.assertEqual(
            kwargs['SourceConfig'],
            {
                'GitHubSource': {
                    'RepositoryUrl': 'https://github.com/user/repo',
                    'ProductionBranch': 'main',
                }
            },
        )

    def test_includes_source_config_when_git_source_string(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app('p', _ROLE_ARNS, git_source='https://gh.com/r')
        kwargs = client._client.create_app.call_args.kwargs
        # Anything that is not a gitlab.com URL is treated as GitHub.
        source = kwargs['SourceConfig']['GitHubSource']
        self.assertEqual(source['RepositoryUrl'], 'https://gh.com/r')
        self.assertEqual(source['ProductionBranch'], 'main')

    def test_production_branch_sets_the_git_member_branch(self):
        for url, member in (
            ('https://github.com/acme/app', 'GitHubSource'),
            ('https://gitlab.com/grp/app', 'GitLabSource'),
        ):
            with self.subTest(member=member):
                client, _ = _make_client()
                client._client.create_app = MagicMock(return_value={})
                client.create_app(
                    'p',
                    _ROLE_ARNS,
                    git_source=url,
                    owner='acct',
                    production_branch='develop',
                )
                kwargs = client._client.create_app.call_args.kwargs
                self.assertEqual(
                    kwargs['SourceConfig'][member]['ProductionBranch'],
                    'develop',
                )

    def test_production_branch_without_git_source_raises(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        with self.assertRaises(AmplifyError):
            client.create_app('p', _ROLE_ARNS, production_branch='develop')
        client._client.create_app.assert_not_called()

    def test_gitlab_source_selects_gitlab_member_with_owner(self):
        # AppGitLabSourceRequest requires Owner; GitHub has no such member.
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app(
            'p',
            _ROLE_ARNS,
            git_source='https://gitlab.com/group/app',
            owner='acct',
        )
        kwargs = client._client.create_app.call_args.kwargs
        self.assertEqual(
            kwargs['SourceConfig'],
            {
                'GitLabSource': {
                    'RepositoryUrl': 'https://gitlab.com/group/app',
                    'ProductionBranch': 'main',
                    'Owner': 'acct',
                }
            },
        )

    def test_gitlab_source_without_owner_raises(self):
        # Fail with a message naming the flag rather than letting botocore
        # report a missing required member on a shape name.
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        with self.assertRaises(ValidationError) as ctx:
            client.create_app(
                'p',
                _ROLE_ARNS,
                git_source='https://gitlab.com/group/app',
            )
        self.assertIn('--git-owner', str(ctx.exception))

    def test_includes_build_config(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app(
            'p',
            _ROLE_ARNS,
            build_config={
                'install': 'pnpm i',
                'build': 'pnpm build',
                'output_directory': 'out',
                'root_directory': 'apps/web',
            },
        )
        kwargs = client._client.create_app.call_args.kwargs
        bc = kwargs['Web']['BuildConfig']
        self.assertEqual(bc['InstallCommand'], 'pnpm i')
        self.assertEqual(bc['BuildCommand'], 'pnpm build')
        self.assertEqual(bc['OutputDirectory'], 'out')
        self.assertEqual(bc['RootDirectory'], 'apps/web')

    def test_build_config_without_output_directory_names_no_framework(self):
        """'amplifygen3 app create' and 'amplifygen3 deploy' fill in missing
        build settings first (framework.complete_build_config). If a build
        config still has no output_directory, the fallback is the
        framework-neutral default, not one framework's folder."""
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app(
            'p',
            _ROLE_ARNS,
            build_config={
                'install': 'npm ci',
                'build': 'npm run build',
            },
        )
        bc = client._client.create_app.call_args.kwargs['Web']['BuildConfig']
        self.assertEqual(bc['OutputDirectory'], DEFAULT_OUTPUT_DIRECTORY)

    def test_omits_backend_config_by_default(self):
        """No backend_config means a frontend-only app: CreateApp carries no
        Backend at all (there is no baseline backend anymore)."""
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app('p', _ROLE_ARNS)
        kwargs = client._client.create_app.call_args.kwargs
        self.assertNotIn('Backend', kwargs)

    def test_passes_backend_config_through_verbatim(self):
        """A supplied backend_config is sent as Backend exactly as
        given -- the caller owns the shape, the client adds no defaults."""
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        backend = {'MigrationsDirectory': 'db/migrations'}
        client.create_app('p', _ROLE_ARNS, backend_config=backend)
        kwargs = client._client.create_app.call_args.kwargs
        self.assertEqual(kwargs['Backend'], backend)

    def test_empty_backend_config_is_sent(self):
        """An empty ``backend`` section ({}) still means "create with a
        backend" and is sent verbatim, not dropped as falsy."""
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app('p', _ROLE_ARNS, backend_config={})
        kwargs = client._client.create_app.call_args.kwargs
        self.assertIn('Backend', kwargs)
        self.assertEqual(kwargs['Backend'], {})

    def test_backend_config_passes_model_validation(self):
        """A passed-through Backend is a valid CreateApp request per the
        shipped service model (ProjectBackendConfigRequest).

        The app-level shape carries only where the migrations live. The
        backend's auth and database settings are per-environment, so they
        belong in DefaultEnvironmentsConfiguration[].Backend, not here;
        test_database_settings_are_not_app_level pins that.
        """
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        # Full-length role ARNs so validation exercises the Backend
        # this test is about, not the short placeholders in _ROLE_ARNS
        # (EnvironmentRoleArn has a min length of 20 in the model).
        role_arns = [
            {
                'environment_type': 'production',
                'role_arn': 'arn:aws:iam::000000000000:role/amplify-prod',
            },
            {
                'environment_type': 'preview',
                'role_arn': 'arn:aws:iam::000000000000:role/amplify-preview',
            },
        ]
        client.create_app(
            'p',
            role_arns,
            backend_config={'MigrationsDirectory': 'db/migrations'},
        )
        kwargs = client._client.create_app.call_args.kwargs

        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        shape = service_model.operation_model('CreateApp').input_shape
        # Raises ParamValidationError if the assembled request is invalid.
        validate_parameters(kwargs, shape)

    def test_the_model_has_no_database_auth_token_operation(self):
        """``aws amplifygen3`` cannot call GenerateDatabaseAuthToken, not even
        as a raw command: a cloud database is reached only through its
        Postgres endpoint with an AWS Sign-In token."""
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        self.assertNotIn(
            'GenerateDatabaseAuthToken',
            service_model.operation_names,
        )
        for shape in service_model.shape_names:
            with self.subTest(shape=shape):
                self.assertNotIn('DatabaseAuthToken', shape)

    def test_database_settings_are_not_app_level(self):
        """The database settings have no app-level member, so a caller that
        forwards them here is caught by parameter validation rather than
        silently dropping them.

        This is why ``config.resolve_backend_config`` reports only whether
        amplify.jsonc asks for a backend instead of forwarding the section:
        the settings customers write there are read per deployment by the
        service, which needs them in the per-environment shape.
        """
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        app_backend = service_model.operation_model(
            'CreateApp'
        ).input_shape.members['Backend']
        self.assertEqual(list(app_backend.members), ['MigrationsDirectory'])

        env_backend = (
            service_model.operation_model('CreateApp')
            .input_shape.members['DefaultEnvironmentsConfiguration']
            .member.members['Backend']
        )
        self.assertIn('Database', env_backend.members)
        self.assertIn('Auth', env_backend.members)

    def test_includes_role_permissions_mode_when_set(self):
        """CreateApp carries the mode PER ENVIRONMENT.

        Wire contract: ``EnvironmentPermissionsConfigRequest`` (nested in
        each ``DefaultEnvironmentConfiguration``) owns ``PermissionMode``;
        ``CreateAppRequest`` has no top-level field for it.
        """
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app('p', _ROLE_ARNS, role_permissions_mode='FULL')
        kwargs = client._client.create_app.call_args.kwargs
        self.assertNotIn('EnvironmentRolePermissionMode', kwargs)
        self.assertNotIn('PermissionMode', kwargs)
        self.assertEqual(
            kwargs['DefaultEnvironmentsConfiguration'],
            [
                {
                    'EnvironmentType': 'PRODUCTION',
                    'EnvironmentPermissionsConfig': {
                        'ExecutionRoleArn': 'arn:prod',
                        'PermissionMode': 'FULL',
                    },
                },
                {
                    'EnvironmentType': 'PREVIEW',
                    'EnvironmentPermissionsConfig': {
                        'ExecutionRoleArn': 'arn:preview',
                        'PermissionMode': 'FULL',
                    },
                },
            ],
        )

    def test_omits_role_permissions_mode_when_absent(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(return_value={})
        client.create_app('p', _ROLE_ARNS)
        kwargs = client._client.create_app.call_args.kwargs
        self.assertNotIn('EnvironmentRolePermissionMode', kwargs)
        self.assertNotIn('PermissionMode', kwargs)
        for entry in kwargs['DefaultEnvironmentsConfiguration']:
            self.assertNotIn(
                'PermissionMode',
                entry['EnvironmentPermissionsConfig'],
            )

    def test_git_connection_error_raises_git_connection_error(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(
            side_effect=_client_error(
                'GitAccountNotConnectedException',
                'git account is not connected',
                400,
            )
        )
        with self.assertRaises(GitConnectionError):
            client.create_app(
                'p',
                _ROLE_ARNS,
                git_source='https://github.com/acme/app',
            )

    def test_git_failures_carry_the_reported_case(self):
        # The two messages CreateApp uses (AppErrorMessages). The code
        # lets the command word the guidance for the case it hit.
        for wire_code, status, message, expected in (
            (
                'AccessDeniedException',
                403,
                _GIT_REPO_ACCESS_DENIED_MESSAGE,
                GIT_REPOSITORY_ACCESS_DENIED,
            ),
            (
                'ValidationException',
                400,
                _GIT_CONNECTION_NOT_FOUND_MESSAGE,
                GIT_ACCOUNT_NOT_CONNECTED,
            ),
        ):
            with self.subTest(wire_code=wire_code):
                client, _ = _make_client()
                client._client.create_app = MagicMock(
                    side_effect=_client_error(wire_code, message, status),
                )
                with self.assertRaises(GitConnectionError) as ctx:
                    client.create_app(
                        'p',
                        _ROLE_ARNS,
                        git_source='https://github.com/acme/app',
                    )
                self.assertEqual(ctx.exception.code, expected)
                self.assertEqual(
                    ctx.exception.exit_code,
                    CONFIGURATION_ERROR_RC,
                )

    def test_git_message_without_git_source_is_not_translated(self):
        # Without a repository there is no git failure to explain.
        client, _ = _make_client()
        client._client.create_app = MagicMock(
            side_effect=_client_error(
                'AccessDeniedException',
                _GIT_REPO_ACCESS_DENIED_MESSAGE,
                403,
            )
        )
        with self.assertRaises(AuthError):
            client.create_app('p', _ROLE_ARNS)

    def test_auth_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_app('p', _ROLE_ARNS)
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_other_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.create_app = MagicMock(
            side_effect=_client_error('InternalFailureException', 'oops', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_app('p', _ROLE_ARNS)
        self.assertIn('Failed to create app', str(ctx.exception))


class TestCreateAppDefaultEnvironmentsConfiguration(unittest.TestCase):
    """``CreateApp`` requires ``DefaultEnvironmentsConfiguration``.

    The field groups each prescribed environment's permissions and
    network config into their own nested blocks, and is ``@required``.
    These tests check the shipped model and that the request
    ``create_app`` builds validates against it.
    """

    _ROLE = 'arn:aws:iam::123456789012:role/amplify-exec'

    def _create_app_input_shape(self):
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        return service_model.operation_model('CreateApp').input_shape

    def _env_config(self, **overrides):
        entry = {
            'EnvironmentType': 'PRODUCTION',
            'EnvironmentPermissionsConfig': {
                'ExecutionRoleArn': self._ROLE,
            },
        }
        entry.update(overrides)
        return entry

    def test_default_environments_configuration_is_required(self):
        self.assertEqual(
            self._create_app_input_shape().required_members,
            ['AppName', 'DefaultEnvironmentsConfiguration'],
        )

    def test_default_environments_configuration_is_accepted(self):
        validate_parameters(
            {
                'AppName': 'my-app',
                'DefaultEnvironmentsConfiguration': [
                    self._env_config(),
                    self._env_config(
                        EnvironmentType='PREVIEW',
                        EnvironmentPermissionsConfig={
                            'ExecutionRoleArn': self._ROLE,
                            'PermissionMode': 'FULL',
                        },
                    ),
                ],
            },
            self._create_app_input_shape(),
        )

    def test_environment_network_config_is_optional(self):
        connector = (
            'arn:aws:amplifygen3:us-east-2:123456789012:'
            'networkconnector/my-connector'
        )
        validate_parameters(
            {
                'AppName': 'my-app',
                'DefaultEnvironmentsConfiguration': [
                    self._env_config(
                        EnvironmentNetworkConfig={
                            'BuildNetworkConnectorArn': connector,
                            'ComputeNetworkConnectorArn': connector,
                        }
                    ),
                    self._env_config(EnvironmentType='PREVIEW'),
                ],
            },
            self._create_app_input_shape(),
        )

    #: Realistic role ARNs. The module-level ``_ROLE_ARNS`` fixture uses
    #: stubs (``arn:prod``) that are shorter than the model's
    #: ``EnvironmentRoleArn`` ``min: 20``, so it cannot be used for a test
    #: that actually validates the emitted request.
    _EMITTED_ROLE_ARNS = [
        {
            'environment_type': 'production',
            'role_arn': 'arn:aws:iam::123456789012:role/amplify-production',
        },
        {
            'environment_type': 'preview',
            'role_arn': 'arn:aws:iam::123456789012:role/amplify-preview',
        },
    ]

    def test_the_request_the_cli_emits_validates(self):
        # Not a hand-written payload: the actual kwargs create_app
        # builds, checked against the shipped model.
        for mode in (None, 'FULL'):
            with self.subTest(role_permissions_mode=mode):
                client, _ = _make_client()
                client._client.create_app = MagicMock(
                    return_value={'AppArn': 'arn:aws:amplifygen3:::app/my-app'}
                )
                client.create_app(
                    'my-app',
                    self._EMITTED_ROLE_ARNS,
                    role_permissions_mode=mode,
                )
                validate_parameters(
                    client._client.create_app.call_args.kwargs,
                    self._create_app_input_shape(),
                )

    def test_request_without_default_environments_is_rejected(self):
        with self.assertRaises(ParamValidationError) as ctx:
            validate_parameters(
                {'AppName': 'my-app'},
                self._create_app_input_shape(),
            )
        self.assertIn(
            'DefaultEnvironmentsConfiguration',
            str(ctx.exception),
        )

    def test_execution_role_arn_is_required_within_the_permissions_block(self):
        with self.assertRaises(ParamValidationError):
            validate_parameters(
                {
                    'AppName': 'my-app',
                    'DefaultEnvironmentsConfiguration': [
                        self._env_config(EnvironmentPermissionsConfig={}),
                        self._env_config(EnvironmentType='PREVIEW'),
                    ],
                },
                self._create_app_input_shape(),
            )

    def test_default_environments_rejects_fewer_than_two_entries(self):
        # Only the lower bound is checked here: botocore's validator
        # enforces a list's ``min`` but never its ``max`` (see
        # ``botocore.validate``), so the ``max: 2`` half of the modeled
        # ``@length(min: 2, max: 2)`` is enforced service-side.
        with self.assertRaises(ParamValidationError):
            validate_parameters(
                {
                    'AppName': 'my-app',
                    'DefaultEnvironmentsConfiguration': [self._env_config()],
                },
                self._create_app_input_shape(),
            )

    def test_default_environments_is_modeled_with_exactly_two_entries(self):
        # The max the validator does not check is still part of the
        # contract, so assert it on the model itself.
        shapes = create_loader().load_service_model(
            SERVICE_NAME, 'service-2', '2025-09-18'
        )['shapes']
        self.assertEqual(shapes['DefaultEnvironmentsConfiguration']['min'], 2)
        self.assertEqual(shapes['DefaultEnvironmentsConfiguration']['max'], 2)


# ------------------------------------------------------------------
# UpdateApp
# ------------------------------------------------------------------


class TestConsoleUrls(unittest.TestCase):
    """The console links are to the console of the region the command ran in.

    GitLab has no dedicated config key, so its URL is built from
    ``console_url_host``. A fixed region would send a user in another region
    to a console that does not hold their app.
    """

    REGION = 'eu-west-1'

    def test_the_console_host_follows_the_region(self):
        for region in (
            'us-east-1',
            'us-east-2',
            'eu-west-1',
            'ap-southeast-2',
        ):
            with self.subTest(region=region):
                self.assertEqual(
                    console_url_host(region),
                    CONSOLE_URL_HOST.format(region=region),
                )
                self.assertIn(region, console_url_host(region))

    def test_both_urls_are_the_connect_page_in_the_region(self):
        base = f'{console_url_host(self.REGION)}/amplifygen3/create'
        for provider in ('github', 'gitlab'):
            with self.subTest(provider=provider):
                self.assertTrue(
                    git_connect_url(provider, self.REGION).startswith(base),
                    git_connect_url(provider, self.REGION),
                )

    def test_urls_select_their_provider_by_query_param(self):
        # The console has one connect page and picks the provider from
        # the query string; there is no per-provider path.
        github = git_connect_url('github', self.REGION)
        gitlab = git_connect_url('gitlab', self.REGION)
        self.assertIn('provider=github', github)
        self.assertIn('provider=gitlab', gitlab)
        self.assertNotIn('provider=gitlab', github)
        self.assertNotIn('provider=github', gitlab)

    def test_urls_carry_the_region_and_git_source(self):
        for region in ('us-east-2', 'eu-west-1'):
            for provider in ('github', 'gitlab'):
                with self.subTest(region=region, provider=provider):
                    url = git_connect_url(provider, region)
                    self.assertIn(f'region={region}', url)
                    self.assertIn('source=git', url)

    def test_urls_differ_only_by_provider(self):
        self.assertEqual(
            git_connect_url('github', self.REGION).replace(
                'provider=github', 'provider=gitlab'
            ),
            git_connect_url('gitlab', self.REGION),
        )

    def test_the_authorization_redirect_is_the_console_home_in_the_region(
        self,
    ):
        self.assertEqual(
            git_authorization_redirect_url(self.REGION),
            f'{console_url_host(self.REGION)}/amplifygen3/home',
        )

    def test_builders_follow_the_config(self):
        # Exercised through the builders with a synthetic config rather than
        # by reloading the module -- reloading rebinds AmplifyApiClient to a
        # new class object and breaks every later test that patches it.
        from awscli.customizations.amplifygen3 import api

        with patch.object(
            api, 'CONSOLE_URL_HOST', 'https://{region}.console.example.test'
        ):
            self.assertEqual(
                api.git_connect_url('gitlab', 'xx-fake-1'),
                'https://xx-fake-1.console.example.test/amplifygen3/create'
                '?provider=gitlab&region=xx-fake-1&source=git',
            )
            self.assertEqual(
                api.git_authorization_redirect_url('xx-fake-1'),
                'https://xx-fake-1.console.example.test/amplifygen3/home',
            )

    def test_the_client_reports_the_region_it_calls(self):
        session = MagicMock()
        client = AmplifyApiClient(session, region_name='eu-west-1')
        session.create_client.return_value.meta.region_name = 'eu-west-1'
        self.assertEqual(client.region_name, 'eu-west-1')


class TestUpdateApp(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={'ok': True})
        result = client.update_app('p', install_command='npm ci')
        self.assertEqual(result, {'ok': True})

    def test_builds_nested_build_config(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app(
            'p',
            install_command='npm ci',
            build_command='npm run build',
            output_dir='dist',
        )
        kwargs = client._client.update_app.call_args.kwargs
        self.assertEqual(
            kwargs['Web']['BuildConfig'],
            {
                'InstallCommand': 'npm ci',
                'BuildCommand': 'npm run build',
                'OutputDirectory': 'dist',
            },
        )

    def test_root_dir_goes_under_build_config(self):
        # AppUpdateBuildConfigRequest declares RootDirectory; the git source
        # members do not. Sending it under SourceConfig fails botocore
        # validation outright, so --root-dir would never be applied.
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app('p', root_dir='apps/web')
        kwargs = client._client.update_app.call_args.kwargs
        self.assertEqual(
            kwargs['Web'], {'BuildConfig': {'RootDirectory': 'apps/web'}}
        )
        self.assertNotIn('SourceConfig', kwargs)

    def test_omits_empty_sub_objects(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app('p', install_command='npm ci')
        kwargs = client._client.update_app.call_args.kwargs
        self.assertNotIn('SourceConfig', kwargs)

    def test_no_fields_raises(self):
        client, _ = _make_client()
        with self.assertRaises(AmplifyError) as ctx:
            client.update_app('p')
        self.assertIn('no fields to update', str(ctx.exception))

    def test_git_source_nests_under_source_config(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app('p', git_source='https://github.com/acme/app')
        kwargs = client._client.update_app.call_args.kwargs
        self.assertEqual(
            kwargs['SourceConfig'],
            {
                'GitHubSource': {
                    'RepositoryUrl': 'https://github.com/acme/app',
                },
            },
        )
        self.assertNotIn('Web', kwargs)

    def test_git_source_sends_no_production_branch(self):
        # AppUpdateGitHubSourceRequest / AppUpdateGitLabSourceRequest
        # don't declare ProductionBranch; the branch lives on the
        # production environment instead.
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        for url, member in (
            ('https://github.com/acme/app', 'GitHubSource'),
            ('https://gitlab.com/group/app', 'GitLabSource'),
        ):
            with self.subTest(member=member):
                client.update_app(
                    'p',
                    git_source=url,
                    git_owner=(
                        'someuser' if member == 'GitLabSource' else None
                    ),
                )
                git_source = client._client.update_app.call_args.kwargs[
                    'SourceConfig'
                ][member]
                self.assertNotIn('ProductionBranch', git_source)

    def test_production_branch_is_not_an_update_app_kwarg(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        with self.assertRaises(TypeError):
            client.update_app(
                'p',
                git_source='https://github.com/acme/app',
                production_branch='main',
            )
        self.assertEqual(client._client.update_app.call_count, 0)

    def test_git_owner_included_when_supplied(self):
        # A GitLab URL selects GitLabSource, the only member with Owner.
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app(
            'p',
            git_source='https://gitlab.com/group/sub/app',
            git_owner='someuser',
        )
        git_source = client._client.update_app.call_args.kwargs[
            'SourceConfig'
        ]['GitLabSource']
        self.assertEqual(git_source['Owner'], 'someuser')

    def test_git_owner_omitted_when_not_supplied(self):
        # GitHubSource does not declare Owner at all.
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app('p', git_source='https://github.com/acme/app')
        git_source = client._client.update_app.call_args.kwargs[
            'SourceConfig'
        ]['GitHubSource']
        self.assertNotIn('Owner', git_source)

    def test_git_source_alone_satisfies_the_field_guard(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app('p', git_source='https://github.com/acme/app')
        self.assertEqual(client._client.update_app.call_count, 1)

    def test_empty_git_source_sends_no_source_config_union_member(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app('p', git_source='')
        kwargs = client._client.update_app.call_args.kwargs
        self.assertEqual(kwargs['SourceConfig'], {'NoSource': {}})

    def test_empty_git_source_alone_satisfies_the_field_guard(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app('p', git_source='')
        self.assertEqual(client._client.update_app.call_count, 1)

    def test_git_connection_failure_becomes_git_connection_error(self):
        # The service names the problem but cannot know the page that fixes
        # it, so the command words the guidance from the error's code.
        client, _ = _make_client()
        client._client.update_app = MagicMock(
            side_effect=AmplifyError(
                'The Git account is not connected to this app.'
            )
        )
        with self.assertRaises(GitConnectionError) as ctx:
            client.update_app(
                'p',
                git_source='https://github.com/acme/app',
            )
        self.assertEqual(ctx.exception.code, GIT_ACCOUNT_NOT_CONNECTED)

    def test_git_failures_carry_the_reported_case(self):
        # "not connected" arrives as a ValidationException. Each git
        # failure is translated to its own case, so "not connected" and
        # "no access to this repository" are reported apart.
        for wire_code, status, message, expected in (
            (
                'AccessDeniedException',
                403,
                _GIT_REPO_ACCESS_DENIED_MESSAGE,
                GIT_REPOSITORY_ACCESS_DENIED,
            ),
            (
                'ValidationException',
                400,
                _GIT_CONNECTION_NOT_FOUND_MESSAGE,
                GIT_ACCOUNT_NOT_CONNECTED,
            ),
        ):
            with self.subTest(wire_code=wire_code):
                client, _ = _make_client()
                client._client.update_app = MagicMock(
                    side_effect=_client_error(wire_code, message, status),
                )
                with self.assertRaises(GitConnectionError) as ctx:
                    client.update_app(
                        'p',
                        git_source='https://github.com/acme/app',
                    )
                self.assertEqual(ctx.exception.code, expected)
                self.assertEqual(
                    ctx.exception.exit_code,
                    CONFIGURATION_ERROR_RC,
                )

    def test_other_validation_errors_still_pass_through(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(
            side_effect=_client_error(
                'ValidationException',
                'The provided repository URL is not a supported format.',
                400,
            )
        )
        with self.assertRaises(ValidationError) as ctx:
            client.update_app('p', git_source='https://github.com/acme/app')
        self.assertNotIsInstance(ctx.exception, GitConnectionError)
        self.assertEqual(
            str(ctx.exception),
            'The provided repository URL is not a supported format.',
        )

    def test_git_connection_failure_matches_create_app_wording(self):
        # Same failure, same guidance, whichever command the user ran.
        client, _ = _make_client()
        error = AmplifyError('unable to connect to the repository')
        client._client.create_app = MagicMock(side_effect=error)
        client._client.update_app = MagicMock(side_effect=error)
        with self.assertRaises(GitConnectionError) as create_ctx:
            client.create_app(
                'p',
                _ROLE_ARNS,
                git_source='https://github.com/acme/app',
            )
        with self.assertRaises(GitConnectionError) as update_ctx:
            client.update_app(
                'p',
                git_source='https://github.com/acme/app',
            )
        self.assertEqual(
            str(create_ctx.exception),
            str(update_ctx.exception),
        )

    def test_remove_path_does_not_claim_git_is_unconnected(self):
        # git_source='' detaches a repository; telling the user to
        # install an app for it would be nonsense, so the guard is on
        # truthiness rather than `is not None`.
        client, _ = _make_client()
        client._client.update_app = MagicMock(
            side_effect=AmplifyError(
                'The Git account is not connected to this app.'
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_app('p', git_source='')
        self.assertNotIsInstance(ctx.exception, GitConnectionError)
        self.assertIn('Failed to update app', str(ctx.exception))

    def test_non_git_edit_does_not_get_git_guidance(self):
        # A build-setting-only edit never mentions git, even if the service
        # message happens to match a git fragment.
        client, _ = _make_client()
        client._client.update_app = MagicMock(
            side_effect=AmplifyError('unable to connect to something')
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_app('p', build_command='npm run build')
        self.assertNotIsInstance(ctx.exception, GitConnectionError)

    def test_unrelated_failure_on_connect_keeps_generic_wrapper(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(
            side_effect=AmplifyError('Some unrelated backend failure.')
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_app(
                'p',
                git_source='https://github.com/acme/app',
            )
        self.assertNotIsInstance(ctx.exception, GitConnectionError)
        self.assertIn('Failed to update app', str(ctx.exception))

    def test_empty_git_source_with_owner_raises(self):
        # The union admits one member; NoSource carries no owner.
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        with self.assertRaises(AmplifyError):
            client.update_app('p', git_source='', git_owner='someuser')
        self.assertEqual(client._client.update_app.call_count, 0)

    def test_git_owner_without_url_raises(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        with self.assertRaises(AmplifyError) as ctx:
            client.update_app('p', git_owner='someuser')
        self.assertIn('requires a repository URL', str(ctx.exception))
        self.assertEqual(client._client.update_app.call_count, 0)

    def test_git_source_batches_with_build_config_in_one_call(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app(
            'p',
            git_source='https://github.com/acme/app',
            build_command='npm run build',
        )
        self.assertEqual(client._client.update_app.call_count, 1)
        kwargs = client._client.update_app.call_args.kwargs
        self.assertIn('SourceConfig', kwargs)
        self.assertEqual(
            kwargs['Web'],
            {'BuildConfig': {'BuildCommand': 'npm run build'}},
        )

    def test_bad_request_surfaces_message(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad input', 400)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_app('p', install_command='x')
        self.assertIn('bad input', str(ctx.exception))

    def test_not_found_passes_the_service_message_through(self):
        # The service already names the app, so the CLI adds no
        # wording of its own and the class is preserved.
        client, _ = _make_client()
        client._client.update_app = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.update_app('my-proj', install_command='x')
        self.assertEqual(str(ctx.exception), 'missing')
        self.assertNotIn('does not exist on the', str(ctx.exception))

    def test_throttle_surfaces_message(self):
        client, _ = _make_client()
        client._client.update_app = MagicMock(
            side_effect=_client_error(
                'TooManyRequestsException', 'slow down', 429
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_app('p', install_command='x')
        self.assertIsInstance(ctx.exception, AmplifyThrottledError)

    def test_backend_config_passed_through_verbatim(self):
        """A supplied backend_config is sent as Backend exactly as
        given -- the caller owns the shape, the client adds no defaults
        (mirrors create_app)."""
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        backend = {'MigrationsDirectory': 'db/migrations'}
        client.update_app('p', backend_config=backend)
        kwargs = client._client.update_app.call_args.kwargs
        self.assertEqual(kwargs['Backend'], backend)

    def test_backend_config_omitted_by_default(self):
        """No backend_config leaves the app's backend untouched: UpdateApp
        carries no Backend at all."""
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app('p', install_command='npm ci')
        kwargs = client._client.update_app.call_args.kwargs
        self.assertNotIn('Backend', kwargs)

    def test_empty_backend_config_is_sent(self):
        """An empty ``backend`` section ({}) still means "add a backend" and
        is sent verbatim, not dropped as falsy."""
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app('p', backend_config={})
        kwargs = client._client.update_app.call_args.kwargs
        self.assertIn('Backend', kwargs)
        self.assertEqual(kwargs['Backend'], {})

    def test_backend_config_alone_satisfies_the_field_guard(self):
        """An update of only the backend is a real update -- it must not trip the
        "no fields to update" guard."""
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app('p', backend_config={})
        self.assertEqual(client._client.update_app.call_count, 1)

    def test_backend_config_passes_model_validation(self):
        """A passed-through Backend is a valid UpdateApp request per the
        shipped service model (ProjectBackendConfigRequest).

        Where the migrations live is the only member, and on an app that
        already has a backend it is the only thing UpdateApp can change.
        """
        client, _ = _make_client()
        client._client.update_app = MagicMock(return_value={})
        client.update_app(
            'p',
            backend_config={'MigrationsDirectory': 'db/migrations'},
        )
        kwargs = client._client.update_app.call_args.kwargs

        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        shape = service_model.operation_model('UpdateApp').input_shape
        # Raises ParamValidationError if the assembled request is invalid.
        validate_parameters(kwargs, shape)


# ------------------------------------------------------------------
# DeleteApp
# ------------------------------------------------------------------


class TestDeleteApp(unittest.TestCase):
    def test_returns_none_on_success(self):
        client, _ = _make_client()
        client._client.delete_app = MagicMock(return_value={})
        result = client.delete_app('p')
        self.assertIsNone(result)

    def test_not_found_raises_resource_not_found_error(self):
        client, _ = _make_client()
        client._client.delete_app = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.delete_app('p')

    def test_conflict_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.delete_app = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'has children', 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.delete_app('p')


class TestDeleteBackendFromApp(unittest.TestCase):
    def test_calls_delete_backend_with_app_name(self):
        client, _ = _make_client()
        client._client.delete_backend_from_app = MagicMock(return_value={})
        result = client.delete_backend_from_app('my-app')
        client._client.delete_backend_from_app.assert_called_once_with(
            AppName='my-app'
        )
        self.assertIsNone(result)

    def test_not_found_raises_resource_not_found_error(self):
        client, _ = _make_client()
        client._client.delete_backend_from_app = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.delete_backend_from_app('p')

    def test_request_passes_model_validation(self):
        client, _ = _make_client()
        captured = {}
        client._client.delete_backend_from_app = MagicMock(
            side_effect=lambda **kw: captured.update(kw) or {}
        )
        client.delete_backend_from_app('my-app')

        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        shape = service_model.operation_model(
            'DeleteBackendFromApp'
        ).input_shape
        validate_parameters(captured, shape)


# ------------------------------------------------------------------
# ListApps
# ------------------------------------------------------------------


class TestListApps(unittest.TestCase):
    def test_returns_all_apps(self):
        client, _ = _make_client()
        client._client.list_apps = MagicMock(
            return_value={'Apps': [{'AppName': 'a'}]}
        )
        result = client.list_apps()
        self.assertEqual(result, [{'AppName': 'a'}])

    def test_paginates(self):
        client, _ = _make_client()
        client._client.list_apps = MagicMock(
            side_effect=[
                {'Apps': [{'AppName': 'a'}], 'NextToken': 'tok'},
                {'Apps': [{'AppName': 'b'}]},
            ]
        )
        result = client.list_apps()
        self.assertEqual(len(result), 2)
        self.assertEqual(client._client.list_apps.call_count, 2)

    def test_auth_error(self):
        client, _ = _make_client()
        client._client.list_apps = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_apps()
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))


# ------------------------------------------------------------------
# CreateEnvironment
# ------------------------------------------------------------------


class TestCreateEnvironment(unittest.TestCase):
    def test_success(self):
        client, _ = _make_client()
        client._client.create_environment = MagicMock(
            return_value={'EnvironmentName': 'staging'}
        )
        result = client.create_environment('p', 'staging', role_arn='arn:r')
        self.assertEqual(result, {'EnvironmentName': 'staging'})
        kwargs = client._client.create_environment.call_args.kwargs
        self.assertEqual(kwargs['EnvironmentRoleArn'], 'arn:r')
        # No branches: the environment tracks nothing.
        self.assertNotIn('SourceConfig', kwargs)

    def test_git_branch_sends_branch_patterns_without_triggers(self):
        # Like the console's create form: no DeploymentTriggerEvents, so
        # the service's defaults apply (deploy on push only).
        client, _ = _make_client()
        client._client.create_environment = MagicMock(return_value={})
        client.create_environment(
            'p',
            'staging',
            'arn:r',
            git_branch=['main', 'release/*'],
        )
        kwargs = client._client.create_environment.call_args.kwargs
        self.assertEqual(
            kwargs['SourceConfig'],
            {
                'GitSource': {'BranchMatchPatterns': ['main', 'release/*']},
            },
        )

    def test_empty_git_branch_sends_no_source_config(self):
        client, _ = _make_client()
        client._client.create_environment = MagicMock(return_value={})
        client.create_environment('p', 'staging', 'arn:r', git_branch=[])
        kwargs = client._client.create_environment.call_args.kwargs
        self.assertNotIn('SourceConfig', kwargs)

    def test_conflict_raises(self):
        client, _ = _make_client()
        client._client.create_environment = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'exists', 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.create_environment('p', 'staging', 'role_arn')

    def test_not_found_raises(self):
        client, _ = _make_client()
        client._client.create_environment = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.create_environment('p', 'staging', 'role_arn')

    def _sent(self, **kwargs):
        """The CreateEnvironment request, checked against the bundled
        model (raises ParamValidationError if it is invalid)."""
        client, _ = _make_client()
        client._client.create_environment = MagicMock(return_value={})
        client.create_environment(
            'p',
            'staging',
            'arn:aws:iam::111122223333:role/app-role',
            **kwargs,
        )
        sent = client._client.create_environment.call_args.kwargs
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        validate_parameters(
            sent,
            service_model.operation_model('CreateEnvironment').input_shape,
        )
        return sent

    def test_backend_settings_are_sent_in_backend(self):
        backend = {
            'Auth': '{"emailAndPassword":{"enabled":true}}',
            'Database': {
                'MaxBackendCapacityUnits': 4,
                'BackupRetentionDays': 7,
            },
        }
        sent = self._sent(backend_config=backend)
        self.assertEqual(sent['Backend'], backend)

    def test_auth_alone_or_database_alone(self):
        for backend in (
            {'Auth': '{}'},
            {'Database': {'MaxBackendCapacityUnits': 2}},
        ):
            with self.subTest(backend=backend):
                self.assertEqual(
                    self._sent(backend_config=backend)['Backend'],
                    backend,
                )

    def test_no_backend_without_backend_flags(self):
        for backend_config in (None, {}):
            with self.subTest(backend_config=backend_config):
                self.assertNotIn(
                    'Backend',
                    self._sent(backend_config=backend_config),
                )


# ------------------------------------------------------------------
# DeleteEnvironment
# ------------------------------------------------------------------


class TestDeleteEnvironment(unittest.TestCase):
    def test_returns_none_on_success(self):
        client, _ = _make_client()
        client._client.delete_environment = MagicMock(return_value={})
        result = client.delete_environment('p', 'staging')
        self.assertIsNone(result)

    def test_not_found_raises_resource_not_found_error(self):
        client, _ = _make_client()
        client._client.delete_environment = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.delete_environment('p', 'staging')


# ------------------------------------------------------------------
# GetEnvironment
# ------------------------------------------------------------------


class TestGetEnvironment(unittest.TestCase):
    def test_returns_response(self):
        client, _ = _make_client()
        client._client.get_environment = MagicMock(
            return_value={'EnvironmentName': 'prod'}
        )
        result = client.get_environment('p', 'prod')
        self.assertEqual(result, {'EnvironmentName': 'prod'})

    def test_surfaces_network_connector_arn_fields(self):
        # The disconnect no-op pre-check reads the environment's
        # NetworkConfig.BuildNetworkConnectorArn /
        # NetworkConfig.ComputeNetworkConnectorArn. Since get_environment
        # passes the GetEnvironment response through, that block must reach
        # the caller untouched when present.
        client, _ = _make_client()
        build_arn = (
            'arn:aws:amplifygen3:us-west-2:123456789012:'
            'network-connector/build-conn'
        )
        compute_arn = (
            'arn:aws:amplifygen3:us-west-2:123456789012:'
            'network-connector/compute-conn'
        )
        client._client.get_environment = MagicMock(
            return_value={
                'AppName': 'p',
                'EnvironmentName': 'prod',
                'NetworkConfig': {
                    'BuildNetworkConnectorArn': build_arn,
                    'ComputeNetworkConnectorArn': compute_arn,
                },
            }
        )
        result = client.get_environment('p', 'prod')
        self.assertEqual(
            result['NetworkConfig']['BuildNetworkConnectorArn'], build_arn
        )
        self.assertEqual(
            result['NetworkConfig']['ComputeNetworkConnectorArn'], compute_arn
        )
        client._client.get_environment.assert_called_once_with(
            AppName='p',
            EnvironmentName='prod',
        )

    def test_network_connector_arn_fields_absent_when_unset(self):
        # When the connector fields are not assigned, the service omits them
        # from the response; the pre-check treats their absence (or an
        # empty value) as "no attachment".
        client, _ = _make_client()
        client._client.get_environment = MagicMock(
            return_value={
                'AppName': 'p',
                'EnvironmentName': 'prod',
            }
        )
        result = client.get_environment('p', 'prod')
        self.assertNotIn('NetworkConfig', result)

    def test_not_found_raises(self):
        client, _ = _make_client()
        client._client.get_environment = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'env missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.get_environment('p', 'prod')


# ------------------------------------------------------------------
# ListEnvironments
# ------------------------------------------------------------------


class TestListEnvironments(unittest.TestCase):
    def test_returns_all_environments(self):
        client, _ = _make_client()
        client._client.list_environments = MagicMock(
            return_value={'Environments': [{'EnvironmentName': 'prod'}]}
        )
        result = client.list_environments('p')
        self.assertEqual(result, [{'EnvironmentName': 'prod'}])

    def test_paginates(self):
        client, _ = _make_client()
        client._client.list_environments = MagicMock(
            side_effect=[
                {
                    'Environments': [{'EnvironmentName': 'a'}],
                    'NextToken': 'tok',
                },
                {'Environments': [{'EnvironmentName': 'b'}]},
            ]
        )
        result = client.list_environments('p')
        self.assertEqual(len(result), 2)

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.list_environments = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.list_environments('p')


# ------------------------------------------------------------------
# UpdateEnvironment
# ------------------------------------------------------------------


class TestUpdateEnvironmentBackendSettings(unittest.TestCase):
    """``backend_config`` (Auth, Database) is sent in ``Backend``, beside
    the backend log configs, as the bundled model requires."""

    def _sent(self, **kwargs):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'preview', **kwargs)
        sent = client._client.update_environment.call_args.kwargs
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        # Raises ParamValidationError if the request is invalid.
        validate_parameters(
            sent,
            service_model.operation_model('UpdateEnvironment').input_shape,
        )
        return sent

    def test_auth_is_sent_in_backend(self):
        sent = self._sent(backend_config={'Auth': '{"a":1}'})
        self.assertEqual(sent['Backend'], {'Auth': '{"a":1}'})

    def test_database_is_sent_in_backend(self):
        sent = self._sent(
            backend_config={
                'Database': {
                    'MaxBackendCapacityUnits': 8,
                    'BackupRetentionDays': 5,
                },
            }
        )
        self.assertEqual(
            sent['Backend'],
            {
                'Database': {
                    'MaxBackendCapacityUnits': 8,
                    'BackupRetentionDays': 5,
                }
            },
        )

    def test_settings_and_log_configs_share_one_backend_block(self):
        sent = self._sent(
            backend_config={'Auth': '{}'},
            database_log_cwl_sampling_rate=20,
        )
        self.assertEqual(
            sent['Backend'],
            {
                'Auth': '{}',
                'DatabaseLogConfig': {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 20,
                    },
                },
            },
        )

    def test_no_backend_block_without_backend_flags(self):
        for backend_config in (None, {}):
            with self.subTest(backend_config=backend_config):
                sent = self._sent(
                    role_arn='arn:aws:iam::111122223333:role/app-role',
                    backend_config=backend_config,
                )
                self.assertNotIn('Backend', sent)


class TestUpdateEnvironment(unittest.TestCase):
    def test_success(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_arn='arn:r')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(kwargs['EnvironmentRoleArn'], 'arn:r')

    def test_auto_promote_enabled(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', auto_promote='enable')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Web']['EnvironmentAliasConfig'],
            {'RoutingMode': 'AUTO_ROUTE_TO_LATEST'},
        )

    def test_skew_protection_disabled(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', skew_protection='disable')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Web']['SkewProtectionConfig'],
            {'Status': 'DISABLED'},
        )

    def test_rollout_gradual_preset_maps_to_full_config(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', rollout='canary-10pct-15m')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['GradualRolloutConfig'],
            {'PresetConfig': {'Preset': 'CANARY_10_PERCENT_15_MINUTES'}},
        )

    def test_rollout_instant_maps_to_all_at_once_full_config(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', rollout='instant')
        kwargs = client._client.update_environment.call_args.kwargs
        # instant is a full config value (ALL_AT_ONCE), NOT a null clear.
        self.assertEqual(
            kwargs['GradualRolloutConfig'],
            {'PresetConfig': {'Preset': 'ALL_AT_ONCE'}},
        )
        self.assertIsNotNone(kwargs['GradualRolloutConfig'])

    def test_role_permissions_mode_is_top_level(self):
        """UpdateEnvironment carries the mode TOP-LEVEL.

        Wire contract: ``UpdateEnvironmentRequest`` mixes in
        ``$EnvironmentRolePermissionMode`` directly.
        """
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_permissions_mode='FULL')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(kwargs['EnvironmentRolePermissionMode'], 'FULL')

    def test_role_permissions_mode_alone_is_enough(self):
        """The mode alone satisfies the 'at least one setting' kwarg guard."""
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_permissions_mode='SCOPED')
        self.assertEqual(client._client.update_environment.call_count, 1)

    def test_omits_role_permissions_mode_when_absent(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_arn='arn:r')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertNotIn('EnvironmentRolePermissionMode', kwargs)

    def test_rollout_omitted_has_no_gradual_rollout_config(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_arn='arn:r')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertNotIn('GradualRolloutConfig', kwargs)

    def test_git_branch_nests_under_git_source(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p', 'prod', git_branch=['release/*', 'hotfix']
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['SourceConfig'],
            {
                'GitSource': {
                    'BranchMatchPatterns': ['release/*', 'hotfix'],
                },
            },
        )

    def test_git_branch_omitted_has_no_source_config(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_arn='arn:r')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertNotIn('SourceConfig', kwargs)

    def test_empty_git_branch_sends_no_source_config_union_member(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', git_branch=[])
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(kwargs['SourceConfig'], {'NoSource': {}})

    def test_git_branch_alone_satisfies_the_setting_guard(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', git_branch=['main'])
        self.assertEqual(client._client.update_environment.call_count, 1)

    def test_deploy_triggers_map_to_enable_members(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            git_branch=['main'],
            deploy_on_push='enable',
            deploy_on_pull_request='disable',
        )
        kwargs = client._client.update_environment.call_args.kwargs
        # The three EnableDeployOn* booleans collapsed into one
        # DeploymentTriggerEvents set. A disabled trigger is expressed by
        # absence from the set, not by a False member.
        self.assertEqual(
            kwargs['SourceConfig'],
            {
                'GitSource': {
                    'BranchMatchPatterns': ['main'],
                    'DeploymentTriggerEvents': ['PUSH'],
                },
            },
        )

    def test_deploy_trigger_events_are_ordered_by_the_wire_enum(self):
        # Ordered by the enum rather than by the order the flags were
        # passed, so the request body is stable and diffable.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            git_branch=['main'],
            deploy_on_fork_pull_request='enable',
            deploy_on_push='enable',
            deploy_on_pull_request='enable',
        )
        git_source = client._client.update_environment.call_args.kwargs[
            'SourceConfig'
        ]['GitSource']
        self.assertEqual(
            git_source['DeploymentTriggerEvents'],
            ['PUSH', 'PULL_REQUEST', 'FORK_PULL_REQUEST'],
        )

    def test_deploy_triggers_accept_carried_over_bools(self):
        # Values carried over from a GetEnvironment read arrive as bools.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            git_branch=['main'],
            deploy_on_pull_request=True,
            deploy_on_fork_pull_request=False,
        )
        git_source = client._client.update_environment.call_args.kwargs[
            'SourceConfig'
        ]['GitSource']
        self.assertEqual(
            git_source['DeploymentTriggerEvents'],
            ['PULL_REQUEST'],
        )

    def test_trigger_without_patterns_raises(self):
        # BranchMatchPatterns is required on EnvironmentGitSourceRequest.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        with self.assertRaises(AmplifyError):
            client.update_environment('p', 'prod', deploy_on_push='enable')
        self.assertEqual(client._client.update_environment.call_count, 0)

    def test_trigger_with_cleared_patterns_raises(self):
        # SourceConfig is a union: NoSource cannot carry triggers.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        with self.assertRaises(AmplifyError):
            client.update_environment(
                'p', 'prod', git_branch=[], deploy_on_push='enable'
            )
        self.assertEqual(client._client.update_environment.call_count, 0)

    def test_git_branch_batches_with_other_fields_in_one_call(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p', 'prod', git_branch=['main'], auto_promote='enable'
        )
        self.assertEqual(client._client.update_environment.call_count, 1)
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertIn('SourceConfig', kwargs)
        self.assertEqual(
            kwargs['Web']['EnvironmentAliasConfig'],
            {'RoutingMode': 'AUTO_ROUTE_TO_LATEST'},
        )

    def test_rollout_batches_into_same_put_with_other_fields(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p', 'prod', auto_promote='enable', rollout='linear-10pct-3m'
        )
        # A single wire call carries both the rollout and the other field.
        self.assertEqual(client._client.update_environment.call_count, 1)
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Web']['EnvironmentAliasConfig'],
            {'RoutingMode': 'AUTO_ROUTE_TO_LATEST'},
        )
        self.assertEqual(
            kwargs['GradualRolloutConfig'],
            {'PresetConfig': {'Preset': 'LINEAR_10_PERCENT_EVERY_3_MINUTES'}},
        )

    def test_access_log_cwl_sampling_rate_nests_under_cwl_config(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p', 'prod', access_log_cwl_sampling_rate=100
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Web']['AccessLogConfig'],
            {
                'CloudWatchLogsConfig': {
                    'Status': 'ENABLED',
                    'SamplingRate': 100,
                }
            },
        )

    def test_access_log_s3_sampling_rate_nests_under_s3_config(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', access_log_s3_sampling_rate=50)
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Web']['AccessLogConfig'],
            {'S3Config': {'Status': 'ENABLED', 'SamplingRate': 50}},
        )

    def test_access_log_both_rates_produce_both_keys(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            access_log_cwl_sampling_rate=25,
            access_log_s3_sampling_rate=75,
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Web']['AccessLogConfig'],
            {
                'CloudWatchLogsConfig': {
                    'Status': 'ENABLED',
                    'SamplingRate': 25,
                },
                'S3Config': {'Status': 'ENABLED', 'SamplingRate': 75},
            },
        )

    def test_access_log_zero_rate_disables_the_destination(self):
        # A rate of 0 means "stop delivering", so the destination is
        # disabled (Status=DISABLED) rather than left enabled at 0%.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', access_log_cwl_sampling_rate=0)
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Web']['AccessLogConfig'],
            {
                'CloudWatchLogsConfig': {
                    'Status': 'DISABLED',
                    'SamplingRate': 0,
                }
            },
        )

    def test_access_log_zero_s3_rate_disables_the_destination(self):
        # Same for the S3 destination: rate 0 -> Status=DISABLED.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', access_log_s3_sampling_rate=0)
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Web']['AccessLogConfig'],
            {'S3Config': {'Status': 'DISABLED', 'SamplingRate': 0}},
        )

    def test_access_log_omitted_has_no_access_log_config(self):
        # When neither sampling rate is supplied, the request
        # must not carry an AccessLogConfig at all -- other fields (e.g.
        # role_arn) still go out on the wire untouched.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_arn='arn:r')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertNotIn('AccessLogConfig', kwargs.get('Web', {}))
        # Pins that the request was real: without this the assertion
        # above would pass just as well on an empty body.
        self.assertEqual(kwargs['EnvironmentRoleArn'], 'arn:r')

    def test_database_log_cwl_rate_sends_database_log_config(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            database_log_cwl_sampling_rate=25,
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Backend']['DatabaseLogConfig'],
            {
                'CloudWatchLogsConfig': {
                    'Status': 'ENABLED',
                    'SamplingRate': 25,
                }
            },
        )
        # No backend access log is sent.
        self.assertNotIn('AccessLogConfig', kwargs['Backend'])

    def test_database_log_cwl_rate_zero_sends_disabled(self):
        # Same rule as the access and firewall logs: 0 turns delivery off.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            database_log_cwl_sampling_rate=0,
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Backend']['DatabaseLogConfig'],
            {
                'CloudWatchLogsConfig': {
                    'Status': 'DISABLED',
                    'SamplingRate': 0,
                }
            },
        )

    def test_database_log_s3_rate_sends_enabled(self):
        # No bucket is given, so only Status and SamplingRate are sent.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            database_log_s3_sampling_rate=50,
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Backend']['DatabaseLogConfig'],
            {'S3Config': {'Status': 'ENABLED', 'SamplingRate': 50}},
        )

    def test_database_log_s3_rate_zero_sends_disabled(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            database_log_s3_sampling_rate=0,
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Backend']['DatabaseLogConfig'],
            {'S3Config': {'Status': 'DISABLED', 'SamplingRate': 0}},
        )

    def test_database_log_both_destinations_sent_together(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            database_log_cwl_sampling_rate=100,
            database_log_s3_sampling_rate=50,
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Backend']['DatabaseLogConfig'],
            {
                'CloudWatchLogsConfig': {
                    'Status': 'ENABLED',
                    'SamplingRate': 100,
                },
                'S3Config': {'Status': 'ENABLED', 'SamplingRate': 50},
            },
        )

    def test_database_log_status_kwargs_are_not_accepted(self):
        # The rate alone decides the status, as for the other log types.
        client, _ = _make_client()
        for kwarg in ('database_log_cwl_status', 'database_log_s3_status'):
            with self.subTest(kwarg=kwarg):
                with self.assertRaises(TypeError):
                    client.update_environment('p', 'prod', **{kwarg: 'enable'})

    def test_s3_bucket_arns_ride_on_each_s3_destination(self):
        # Each log type's bucket lands as BucketArn on its own S3Config,
        # beside the Status and SamplingRate (and the WAF Scope).
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            access_log_s3_sampling_rate=10,
            access_log_s3_bucket_arn='arn:aws:s3:::access-bucket',
            firewall_log_s3_sampling_rate=20,
            firewall_log_scope='BLOCKED_ONLY',
            firewall_log_s3_bucket_arn='arn:aws:s3:::waf-bucket',
            database_log_s3_sampling_rate=30,
            database_log_s3_bucket_arn='arn:aws:s3:::db-bucket',
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['Web']['AccessLogConfig']['S3Config'],
            {
                'Status': 'ENABLED',
                'SamplingRate': 10,
                'BucketArn': 'arn:aws:s3:::access-bucket',
            },
        )
        self.assertEqual(
            kwargs['WafLogConfigs'],
            [
                {
                    'S3Config': {
                        'Status': 'ENABLED',
                        'SamplingRate': 20,
                        'Scope': 'BLOCKED_ONLY',
                        'BucketArn': 'arn:aws:s3:::waf-bucket',
                    }
                }
            ],
        )
        self.assertEqual(
            kwargs['Backend']['DatabaseLogConfig'],
            {
                'S3Config': {
                    'Status': 'ENABLED',
                    'SamplingRate': 30,
                    'BucketArn': 'arn:aws:s3:::db-bucket',
                }
            },
        )

    def test_s3_bucket_arn_without_its_destination_raises(self):
        # S3 delivery shapes require Status, so a bucket cannot be sent
        # on its own: dropping it silently would hide a caller bug.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        for bucket_kwarg, needs in (
            ('access_log_s3_bucket_arn', 'access_log_s3_sampling_rate'),
            ('firewall_log_s3_bucket_arn', 'firewall_log_s3_sampling_rate'),
            ('database_log_s3_bucket_arn', 'database_log_s3_sampling_rate'),
        ):
            with self.subTest(bucket_kwarg=bucket_kwarg):
                with self.assertRaises(AmplifyError) as ctx:
                    client.update_environment(
                        'p',
                        'prod',
                        **{bucket_kwarg: 'arn:aws:s3:::b'},
                    )
                self.assertIn(needs, str(ctx.exception))
        client._client.update_environment.assert_not_called()

    def test_backend_access_log_cwl_status_is_not_accepted(self):
        client, _ = _make_client()
        with self.assertRaises(TypeError):
            client.update_environment(
                'p', 'prod', backend_access_log_cwl_status='disable'
            )

    def test_backend_log_statuses_omitted_send_neither_config(self):
        """No database log status supplied means no Backend block at all.

        The config lives under ``Backend``, so its absence is the whole
        assertion -- checking for the member name instead would
        pass whether or not the block was sent.
        """
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_arn='arn:r')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertNotIn('Backend', kwargs)
        self.assertEqual(kwargs['EnvironmentRoleArn'], 'arn:r')

    def test_firewall_log_cwl_rate_nests_under_cloud_watch_logs_config(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p', 'prod', firewall_log_cwl_sampling_rate=100
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['WafLogConfigs'],
            [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 100,
                    }
                }
            ],
        )

    def test_firewall_log_s3_sampling_rate_nests_under_s3_config(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p', 'prod', firewall_log_s3_sampling_rate=50
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['WafLogConfigs'],
            [{'S3Config': {'Status': 'ENABLED', 'SamplingRate': 50}}],
        )

    def test_firewall_log_both_rates_produce_both_keys(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            firewall_log_cwl_sampling_rate=25,
            firewall_log_s3_sampling_rate=75,
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['WafLogConfigs'],
            [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 25,
                    },
                    'S3Config': {'Status': 'ENABLED', 'SamplingRate': 75},
                }
            ],
        )

    def test_firewall_log_zero_rate_disables_the_destination(self):
        # Same 0-means-disable rule as access logs, carried by the WAF
        # shapes' Status enum rather than an Enabled boolean.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p', 'prod', firewall_log_cwl_sampling_rate=0
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['WafLogConfigs'],
            [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'DISABLED',
                        'SamplingRate': 0,
                    }
                }
            ],
        )

    def test_firewall_log_zero_s3_rate_disables_the_destination(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', firewall_log_s3_sampling_rate=0)
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['WafLogConfigs'],
            [{'S3Config': {'Status': 'DISABLED', 'SamplingRate': 0}}],
        )

    def test_firewall_log_omitted_has_no_waf_log_config(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_arn='arn:r')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertNotIn('WafLogConfigs', kwargs)

    def test_firewall_log_scope_nests_under_cwl_destination(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            firewall_log_cwl_sampling_rate=25,
            firewall_log_scope='BLOCKED_ONLY',
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['WafLogConfigs'],
            [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 25,
                        'Scope': 'BLOCKED_ONLY',
                    },
                }
            ],
        )

    def test_firewall_log_scope_nests_under_both_destinations_when_both_rates_supplied(
        self,
    ):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            firewall_log_cwl_sampling_rate=25,
            firewall_log_s3_sampling_rate=75,
            firewall_log_scope='ALL_REQUESTS',
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['WafLogConfigs'],
            [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 25,
                        'Scope': 'ALL_REQUESTS',
                    },
                    'S3Config': {
                        'Status': 'ENABLED',
                        'SamplingRate': 75,
                        'Scope': 'ALL_REQUESTS',
                    },
                }
            ],
        )

    def test_firewall_log_scope_not_applied_to_destination_with_no_rate(self):
        # Scope is only attached to destinations this call already sends
        # a rate for; a destination the caller left alone stays alone.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            firewall_log_cwl_sampling_rate=25,
            firewall_log_scope='BLOCKED_ONLY',
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertNotIn('S3Config', kwargs['WafLogConfigs'][0])

    def test_firewall_log_scope_without_any_rate_raises(self):
        # Scope alone has nowhere to attach: both WAF destination shapes
        # require Status, which is only sent alongside a rate.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        with self.assertRaises(AmplifyError):
            client.update_environment(
                'p',
                'prod',
                firewall_log_scope='BLOCKED_ONLY',
            )
        client._client.update_environment.assert_not_called()

    def test_firewall_log_scope_config_validates_against_service_model(self):
        # Guards the wire contract against the real shipped Amplify service
        # model: Scope is a sibling of Status/SamplingRate on both WAF
        # destination request shapes.
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        shape = service_model.operation_model(
            'UpdateEnvironment'
        ).input_shape.members['WafLogConfigs']

        validate_parameters(
            [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 25,
                        'Scope': 'BLOCKED_ONLY',
                    },
                    'S3Config': {
                        'Status': 'ENABLED',
                        'SamplingRate': 75,
                        'Scope': 'ALL_REQUESTS',
                    },
                }
            ],
            shape,
        )

    def test_access_and_firewall_configs_are_independent(self):
        # Supplying an access rate must not create a WafLogConfigs entry,
        # and vice versa -- the service merge leaves the unsent one untouched.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            access_log_cwl_sampling_rate=10,
            firewall_log_s3_sampling_rate=20,
        )
        kwargs = client._client.update_environment.call_args.kwargs
        # Both families now gate a destination with the same Status enum:
        # the access-log shapes lost their Enabled boolean and their
        # CwlConfig key was spelled out to CloudWatchLogsConfig.
        self.assertEqual(
            kwargs['Web']['AccessLogConfig'],
            {
                'CloudWatchLogsConfig': {
                    'Status': 'ENABLED',
                    'SamplingRate': 10,
                }
            },
        )
        self.assertEqual(
            kwargs['WafLogConfigs'],
            [{'S3Config': {'Status': 'ENABLED', 'SamplingRate': 20}}],
        )

    def test_firewall_log_config_validates_against_service_model(self):
        # Guards the wire contract against the real shipped Amplify service
        # model (not the mock): WafLogConfigRequestList wraps a
        # WafLogConfigRequest, which nests the CloudWatch destination
        # under 'CloudWatchLogsConfig', and both destinations require a
        # 'Status' ENABLED/DISABLED enum.
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        shape = service_model.operation_model(
            'UpdateEnvironment'
        ).input_shape.members['WafLogConfigs']

        validate_parameters(
            [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'DISABLED',
                        'SamplingRate': 0,
                    },
                    'S3Config': {'Status': 'ENABLED', 'SamplingRate': 100},
                }
            ],
            shape,
        )

    def test_firewall_log_payload_with_unknown_keys_is_rejected(self):
        # Negative counterpart to the test above, so that guard cannot go
        # vacuous: a payload with an abbreviated 'CwlConfig' key, or a
        # destination gated by an Enabled boolean, must fail validation
        # against the shipped model.
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        shape = service_model.operation_model(
            'UpdateEnvironment'
        ).input_shape.members['WafLogConfigs']

        with self.assertRaises(ParamValidationError):
            validate_parameters(
                [{'CwlConfig': {'Status': 'DISABLED', 'SamplingRate': 0}}],
                shape,
            )
        with self.assertRaises(ParamValidationError):
            validate_parameters(
                [
                    {
                        'CloudWatchLogsConfig': {
                            'Enabled': False,
                            'SamplingRate': 0,
                        }
                    }
                ],
                shape,
            )

    # ------------------------------------------------------------------
    # Emitted-kwargs validation against the shipped model
    #
    # The mocked botocore client accepts any keyword, so a member that
    # moves between shapes keeps every assertion above passing while the
    # real request is rejected by parameter validation before it is sent.
    # That is exactly how the connector ARNs stayed nested under Web
    # after the model split them out into NetworkConfig. These validate the
    # kwargs the client actually emits, so the next such move fails here.
    # ------------------------------------------------------------------

    def _update_environment_input_shape(self):
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        return service_model.operation_model('UpdateEnvironment').input_shape

    def _emitted_update_environment(self, **kwargs):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('my-app', 'preview', **kwargs)
        return client._client.update_environment.call_args.kwargs

    def test_emitted_connector_assign_validates_against_model(self):
        arn = (
            'arn:aws:amplifygen3:us-east-1:123456789012:'
            'network-connector/my-connector'
        )
        params = self._emitted_update_environment(
            build_network_connector_name=arn,
            compute_network_connector_name=arn,
        )
        validate_parameters(params, self._update_environment_input_shape())
        self.assertEqual(
            params['NetworkConfig'],
            {
                'BuildNetworkConnectorArn': arn,
                'ComputeNetworkConnectorArn': arn,
            },
        )

    def test_emitted_connector_clear_validates_against_model(self):
        params = self._emitted_update_environment(
            build_network_connector_name='',
            compute_network_connector_name='',
        )
        validate_parameters(params, self._update_environment_input_shape())

    def test_connectors_are_rejected_under_web_config(self):
        # Negative counterpart so the guard above cannot go vacuous: the
        # pre-fix nesting must fail against the shipped model.
        with self.assertRaises(ParamValidationError):
            validate_parameters(
                {
                    'AppName': 'my-app',
                    'EnvironmentName': 'preview',
                    'Web': {'BuildNetworkConnectorArn': 'arn:x'},
                },
                self._update_environment_input_shape(),
            )

    def test_every_emitted_option_group_validates_against_model(self):
        # Sweeps the option groups that build nested members, so a member
        # moving out of Web (or into it) is caught for all of them,
        # not just the connectors.
        cases = {
            'connectors': {
                'build_network_connector_name': 'arn:aws:x:::c/a',
                'compute_network_connector_name': 'arn:aws:x:::c/b',
            },
            'auto_promote': {'auto_promote': 'enable'},
            'skew_protection': {'skew_protection': 'disable'},
            'access_logs': {
                'access_log_cwl_sampling_rate': 100,
                'access_log_s3_sampling_rate': 50,
            },
            'firewall_logs': {
                'firewall_log_cwl_sampling_rate': 25,
                'firewall_log_s3_sampling_rate': 0,
            },
            'rollout': {'rollout': 'instant'},
            'role': {'role_arn': 'arn:aws:iam::123456789012:role/R'},
            'role_permissions_mode': {'role_permissions_mode': 'SCOPED'},
        }
        shape = self._update_environment_input_shape()
        for label, kwargs in cases.items():
            with self.subTest(group=label):
                validate_parameters(
                    self._emitted_update_environment(**kwargs), shape
                )

    def test_role_permissions_mode_included_when_set(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_permissions_mode='SCOPE')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(kwargs['EnvironmentRolePermissionMode'], 'SCOPE')

    def test_role_permissions_mode_omitted_when_absent(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_arn='arn:r')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertNotIn('EnvironmentRolePermissionMode', kwargs)

    def test_permission_mode_alone_satisfies_the_no_op_guard(self):
        # The mode counts as a setting, so it does not trip the
        # "At least one setting kwarg is required" guard.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_permissions_mode='FULL')
        self.assertEqual(client._client.update_environment.call_count, 1)

    def test_no_settings_raises(self):
        client, _ = _make_client()
        with self.assertRaises(AmplifyError) as ctx:
            client.update_environment('p', 'prod')
        self.assertIn('At least one setting', str(ctx.exception))

    def test_not_found_raises(self):
        client, _ = _make_client()
        client._client.update_environment = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.update_environment('p', 'prod', role_arn='arn:r')
        # Passed through verbatim -- no 'Not found: ' prefix added.
        self.assertEqual(str(ctx.exception), 'missing')

    # -- Network connector attachment fields (build/compute) ----------

    def test_network_connector_unset_omits_both_arn_fields(self):
        # The UNSET sentinel means "leave unchanged": neither connector
        # field is sent when the params are omitted (default UNSET).
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_arn='arn:r')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertNotIn(
            'BuildNetworkConnectorArn', kwargs.get('NetworkConfig', {})
        )
        self.assertNotIn(
            'ComputeNetworkConnectorArn', kwargs.get('NetworkConfig', {})
        )

    def test_network_connector_empty_string_serializes_to_remove(self):
        # An explicit '' is distinct from UNSET: it is sent on the wire as
        # an empty string to remove the assignment.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            build_network_connector_name='',
            compute_network_connector_name='',
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['NetworkConfig']['BuildNetworkConnectorArn'], ''
        )
        self.assertEqual(
            kwargs['NetworkConfig']['ComputeNetworkConnectorArn'], ''
        )

    def test_network_connector_arn_serializes_to_assign_arn_wire_field(self):
        # A connector ARN value assigns the attachment and MUST map to the
        # ``...Arn`` wire fields -- never a bare ``...Name`` field.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        arn = 'arn:aws:amplifygen3:us-west-2:123456789012:network-connector/my-conn'
        client.update_environment(
            'p',
            'prod',
            build_network_connector_name=arn,
            compute_network_connector_name=arn,
        )
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs['NetworkConfig']['BuildNetworkConnectorArn'], arn
        )
        self.assertEqual(
            kwargs['NetworkConfig']['ComputeNetworkConnectorArn'], arn
        )
        self.assertNotIn('BuildNetworkConnectorName', kwargs)
        self.assertNotIn('ComputeNetworkConnectorName', kwargs)

    def test_network_connector_empty_string_alone_satisfies_no_op_guard(self):
        # Clearing the attachment (disconnect) is a real update: sending ''
        # alone must not trip the "at least one setting" guard.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment(
            'p',
            'prod',
            build_network_connector_name='',
            compute_network_connector_name='',
        )
        self.assertEqual(client._client.update_environment.call_count, 1)

    def test_existing_callers_unaffected_by_new_connector_params(self):
        # Backward compatibility: a prior-style call that never mentions the
        # new params produces exactly the request body it did before -- the
        # connector params default to UNSET and add nothing to the wire.
        client, _ = _make_client()
        client._client.update_environment = MagicMock(return_value={})
        client.update_environment('p', 'prod', role_arn='arn:r')
        kwargs = client._client.update_environment.call_args.kwargs
        self.assertEqual(
            kwargs,
            {
                'AppName': 'p',
                'EnvironmentName': 'prod',
                'EnvironmentRoleArn': 'arn:r',
            },
        )

    def test_network_connector_params_default_to_unset_sentinel(self):
        # Guards the sentinel contract itself: the default is the UNSET
        # sentinel (not None/''), which is what keeps "omit" distinct from
        # "remove".
        import inspect

        sig = inspect.signature(AmplifyApiClient.update_environment)
        self.assertIs(
            sig.parameters['build_network_connector_name'].default, UNSET
        )
        self.assertIs(
            sig.parameters['compute_network_connector_name'].default, UNSET
        )


# ------------------------------------------------------------------
# Integration Configurations
# ------------------------------------------------------------------


class TestCreateIntegrationConfiguration(unittest.TestCase):
    def test_success(self):
        client, _ = _make_client()
        client._client.create_integration_configuration = MagicMock(
            return_value={'IntegrationName': 'my-int'}
        )
        result = client.create_integration_configuration(
            'my-int', 'aws:s3:bucket', {'s3': {'BucketArn': 'arn:b'}}
        )
        self.assertEqual(result, {'IntegrationName': 'my-int'})

    def test_conflict_raises(self):
        client, _ = _make_client()
        client._client.create_integration_configuration = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'exists', 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.create_integration_configuration(
                'my-int', 'aws:s3:bucket', {}
            )

    def test_limit_exceeded_raises(self):
        """The integrations service raises LimitExceededException here.

        It is a quota, not a throttle: 'Account limit of 100 integration
        configurations exceeded'. Retrying does not help.
        """
        client, _ = _make_client()
        client._client.create_integration_configuration = MagicMock(
            side_effect=_client_error(
                'LimitExceededException',
                'Account limit of 100 integration configurations exceeded',
                400,
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_integration_configuration('x', 'y', {})
        self.assertIsInstance(ctx.exception, AmplifyQuotaExceededError)
        self.assertFalse(ctx.exception.retryable)
        self.assertIn('100 integration configurations', str(ctx.exception))

    def test_optional_env_vars_and_tags(self):
        client, _ = _make_client()
        client._client.create_integration_configuration = MagicMock(
            return_value={}
        )
        client.create_integration_configuration(
            'n',
            't',
            {},
            environment_variables=[{'Key': 'A'}],
            tags={'k': 'v'},
        )
        kwargs = (
            client._client.create_integration_configuration.call_args.kwargs
        )
        self.assertEqual(kwargs['EnvironmentVariables'], [{'Key': 'A'}])
        # The lowercase 'tags' member was capitalised to 'Tags'.
        self.assertEqual(kwargs['Tags'], {'k': 'v'})

    def test_omits_none_env_vars_and_tags(self):
        client, _ = _make_client()
        client._client.create_integration_configuration = MagicMock(
            return_value={}
        )
        client.create_integration_configuration('n', 't', {})
        kwargs = (
            client._client.create_integration_configuration.call_args.kwargs
        )
        self.assertNotIn('EnvironmentVariables', kwargs)
        self.assertNotIn('Tags', kwargs)

    def test_env_var_entries_pass_through_verbatim(self):
        # The request builders own the entry shape; api.py must not
        # filter, reorder or rename fields.
        client, _ = _make_client()
        client._client.create_integration_configuration = MagicMock(
            return_value={}
        )
        entries = [
            {'Key': 'QUEUE_URL', 'Value': 'https://sqs', 'Type': 'PLAINTEXT'},
            {
                'Key': 'TOKEN',
                'Value': 'shh',
                'Type': 'SENSITIVE',
                'KeyOverride': 'APP_TOKEN',
            },
        ]
        client.create_integration_configuration(
            'n',
            't',
            {},
            environment_variables=entries,
        )
        kwargs = (
            client._client.create_integration_configuration.call_args.kwargs
        )
        self.assertEqual(kwargs['EnvironmentVariables'], entries)


class TestUpdateIntegrationConfiguration(unittest.TestCase):
    def test_env_var_entries_pass_through_verbatim(self):
        client, _ = _make_client()
        client._client.update_integration_configuration = MagicMock(
            return_value={}
        )
        entries = [
            {'Key': 'A', 'Value': '1', 'Type': 'PLAINTEXT'},
            {
                'Key': 'B',
                'Value': 'shh',
                'Type': 'SENSITIVE',
                'KeyOverride': 'PFX_B',
            },
        ]
        client.update_integration_configuration(
            'n',
            't',
            {},
            environment_variables=entries,
        )
        kwargs = (
            client._client.update_integration_configuration.call_args.kwargs
        )
        self.assertEqual(kwargs['EnvironmentVariables'], entries)

    def test_includes_remove_environment_variable_keys(self):
        client, _ = _make_client()
        client._client.update_integration_configuration = MagicMock(
            return_value={}
        )
        client.update_integration_configuration(
            'n',
            't',
            {},
            remove_environment_variable_keys=['A', 'B'],
        )
        kwargs = (
            client._client.update_integration_configuration.call_args.kwargs
        )
        self.assertEqual(kwargs['RemoveEnvironmentVariableKeys'], ['A', 'B'])

    def test_omits_remove_environment_variable_keys_when_absent(self):
        client, _ = _make_client()
        client._client.update_integration_configuration = MagicMock(
            return_value={}
        )
        client.update_integration_configuration('n', 't', {})
        kwargs = (
            client._client.update_integration_configuration.call_args.kwargs
        )
        self.assertNotIn('RemoveEnvironmentVariableKeys', kwargs)

    def test_omits_remove_environment_variable_keys_when_empty(self):
        # An empty removal list is nothing to remove -- do not send an
        # empty list the service would reject on min-length.
        client, _ = _make_client()
        client._client.update_integration_configuration = MagicMock(
            return_value={}
        )
        client.update_integration_configuration(
            'n',
            't',
            {},
            remove_environment_variable_keys=[],
        )
        kwargs = (
            client._client.update_integration_configuration.call_args.kwargs
        )
        self.assertNotIn('RemoveEnvironmentVariableKeys', kwargs)

    def test_omits_resource_configuration_when_none(self):
        # Env-var-only edit: the PATCH carries no ResourceConfiguration so
        # the stored resource reference is left untouched.
        client, _ = _make_client()
        client._client.update_integration_configuration = MagicMock(
            return_value={}
        )
        client.update_integration_configuration(
            'n',
            't',
            None,
            environment_variables=[{'Key': 'A'}],
        )
        kwargs = (
            client._client.update_integration_configuration.call_args.kwargs
        )
        self.assertNotIn('ResourceConfiguration', kwargs)
        self.assertEqual(kwargs['EnvironmentVariables'], [{'Key': 'A'}])

    def test_includes_resource_configuration_when_given(self):
        client, _ = _make_client()
        client._client.update_integration_configuration = MagicMock(
            return_value={}
        )
        client.update_integration_configuration(
            'n',
            'aws:s3:bucket',
            {'s3': {'BucketArn': 'arn:b'}},
        )
        kwargs = (
            client._client.update_integration_configuration.call_args.kwargs
        )
        self.assertEqual(
            kwargs['ResourceConfiguration'], {'s3': {'BucketArn': 'arn:b'}}
        )

    def test_not_found_raises(self):
        client, _ = _make_client()
        client._client.update_integration_configuration = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.update_integration_configuration('x', 'y', {})
        self.assertEqual(str(ctx.exception), 'missing')

    def test_conflict_raises(self):
        client, _ = _make_client()
        client._client.update_integration_configuration = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'concurrent', 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.update_integration_configuration('x', 'y', {})


class TestGetIntegrationConfiguration(unittest.TestCase):
    def test_returns_none_on_not_found(self):
        client, _ = _make_client()
        client._client.get_integration_configuration = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        self.assertIsNone(client.get_integration_configuration('missing'))


class TestDeleteIntegrationConfiguration(unittest.TestCase):
    def test_returns_none_on_not_found(self):
        client, _ = _make_client()
        client._client.delete_integration_configuration = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        self.assertIsNone(client.delete_integration_configuration('missing'))

    def test_conflict_raises_with_instructions(self):
        client, _ = _make_client()
        client._client.delete_integration_configuration = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'in use', 409
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_integration_configuration('my-int')
        message = str(ctx.exception)
        self.assertIn('still connected', message)
        # The message must name the fix, not just the diagnosis: a user
        # told only that it is in use has no way to know a disconnect is
        # what unblocks the delete.
        self.assertIn('Disconnect it from each environment first', message)
        self.assertIn(
            'aws amplifygen3 integ disconnect --name my-int -e <env>',
            message,
        )

    def test_conflict_message_separates_cause_from_remediation(self):
        client, _ = _make_client()
        client._client.delete_integration_configuration = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'in use', 409
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_integration_configuration('my-int')
        lines = str(ctx.exception).split('\n')
        self.assertTrue(lines[0].endswith('cannot be deleted.'))
        self.assertEqual(lines[1], '')
        # Each command sits alone on an indented line so it can be
        # copy-pasted.
        commands = [ln for ln in lines if ln.startswith('  aws ')]
        self.assertEqual(
            commands,
            [
                '  aws amplifygen3 integ disconnect --name my-int -e <env>',
                '  aws amplifygen3 integ list',
            ],
        )


# ------------------------------------------------------------------
# Integration Connections
# ------------------------------------------------------------------


class TestCreateIntegrationConnection(unittest.TestCase):
    def test_conflict_raises(self):
        client, _ = _make_client()
        client._client.create_integration_connection = MagicMock(
            side_effect=_client_error('ResourceConflictException', 'dup', 409)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_integration_connection('arn:i', 'arn:e')
        self.assertIn('already connected', str(ctx.exception))


class TestListIntegrationConnections(unittest.TestCase):
    def test_paginates(self):
        client, _ = _make_client()
        client._client.list_integration_connections = MagicMock(
            side_effect=[
                {
                    'IntegrationConnections': [{'ConnectionId': 'a'}],
                    'NextToken': 'tok',
                },
                {'IntegrationConnections': [{'ConnectionId': 'b'}]},
            ]
        )
        result = client.list_integration_connections()
        self.assertEqual(len(result), 2)


class TestDeleteIntegrationConnection(unittest.TestCase):
    def test_returns_none_on_not_found(self):
        client, _ = _make_client()
        client._client.delete_integration_connection = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        self.assertIsNone(client.delete_integration_connection('conn-id'))


# ------------------------------------------------------------------
# Deployments
# ------------------------------------------------------------------


class TestListDeployments(unittest.TestCase):
    def test_returns_deployments(self):
        client, _ = _make_client()
        client._client.list_deployments_for_app = MagicMock(
            return_value={'Deployments': [{'DeploymentId': 'd1'}]}
        )
        result = client.list_deployments('p')
        self.assertEqual(result, [{'DeploymentId': 'd1'}])

    def test_without_env_calls_the_app_level_operation(self):
        # Listing deployments is two operations: with no environment the
        # call is ListDeploymentsForApp, not a request that omits the
        # environment.
        client, _ = _make_client()
        client._client.list_deployments_for_app = MagicMock(
            return_value={'Deployments': []}
        )
        client._client.list_deployments_for_environment = MagicMock(
            return_value={'Deployments': []}
        )
        client.list_deployments('p')
        client._client.list_deployments_for_app.assert_called_once()
        client._client.list_deployments_for_environment.assert_not_called()
        kwargs = client._client.list_deployments_for_app.call_args.kwargs
        self.assertEqual(kwargs['AppName'], 'p')
        self.assertNotIn('EnvironmentName', kwargs)

    def test_passes_environment_filter(self):
        # An environment selects ListDeploymentsForEnvironment, which does
        # take EnvironmentName as a required member.
        client, _ = _make_client()
        client._client.list_deployments_for_app = MagicMock(
            return_value={'Deployments': []}
        )
        client._client.list_deployments_for_environment = MagicMock(
            return_value={'Deployments': []}
        )
        client.list_deployments('p', environment='prod')
        client._client.list_deployments_for_environment.assert_called_once()
        client._client.list_deployments_for_app.assert_not_called()
        kwargs = (
            client._client.list_deployments_for_environment.call_args.kwargs
        )
        self.assertEqual(kwargs['AppName'], 'p')
        self.assertEqual(kwargs['EnvironmentName'], 'prod')

    def test_not_found_with_env_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.list_deployments_for_environment = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.list_deployments('p', environment='staging')

    def test_not_found_without_env_raises_app_not_found(self):
        client, _ = _make_client()
        client._client.list_deployments_for_app = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.list_deployments('p')


class TestListDeploymentsMaxResults(unittest.TestCase):
    """``max_results`` caps the list and stops the paging early."""

    @staticmethod
    def _pages(*pages):
        """A ``list_deployments_for_app`` returning each page in turn:
        ``(count, next_token)`` pairs, ids numbered across the pages."""
        counter = iter(range(1000))
        responses = []
        for count, token in pages:
            page = {
                'Deployments': [
                    {'DeploymentId': f'd{next(counter)}'} for _ in range(count)
                ]
            }
            if token:
                page['NextToken'] = token
            responses.append(page)
        return MagicMock(side_effect=responses)

    def _client_with(self, *pages):
        client, _ = _make_client()
        client._client.list_deployments_for_app = self._pages(*pages)
        return client

    def test_asks_for_no_more_than_it_needs_and_makes_one_call(self):
        client = self._client_with((10, 'more'))
        result = client.list_deployments('p', max_results=10)
        self.assertEqual(len(result), 10)
        operation = client._client.list_deployments_for_app
        operation.assert_called_once_with(AppName='p', MaxResults=10)

    def test_the_first_ids_are_kept_in_the_order_returned(self):
        client = self._client_with((5, 'more'))
        result = client.list_deployments('p', max_results=3)
        self.assertEqual(
            [d['DeploymentId'] for d in result], ['d0', 'd1', 'd2']
        )

    def test_the_page_size_is_the_service_limit_of_50(self):
        client = self._client_with((50, 'more'), (20, None))
        result = client.list_deployments('p', max_results=70)
        self.assertEqual(len(result), 70)
        calls = client._client.list_deployments_for_app.call_args_list
        self.assertEqual(
            [c.kwargs for c in calls],
            [
                {'AppName': 'p', 'MaxResults': 50},
                {'AppName': 'p', 'MaxResults': 20, 'NextToken': 'more'},
            ],
        )

    def test_a_short_page_with_a_token_is_followed_for_the_rest(self):
        client = self._client_with((4, 't1'), (4, 't2'), (4, None))
        result = client.list_deployments('p', max_results=10)
        self.assertEqual(len(result), 10)
        calls = client._client.list_deployments_for_app.call_args_list
        self.assertEqual([c.kwargs['MaxResults'] for c in calls], [10, 6, 2])

    def test_fewer_than_the_cap_returns_them_all_and_stops_at_the_end(self):
        client = self._client_with((3, None))
        result = client.list_deployments('p', max_results=10)
        self.assertEqual(len(result), 3)
        self.assertEqual(client._client.list_deployments_for_app.call_count, 1)

    def test_the_cap_applies_to_an_environment_list_too(self):
        client, _ = _make_client()
        # One page only: a second call (the cap ignored) raises instead of
        # looping on the same token.
        client._client.list_deployments_for_environment = MagicMock(
            side_effect=[
                {
                    'Deployments': [{'DeploymentId': 'd1'}],
                    'NextToken': 'more',
                }
            ]
        )
        result = client.list_deployments('p', 'prod', max_results=1)
        self.assertEqual(result, [{'DeploymentId': 'd1'}])
        client._client.list_deployments_for_environment.assert_called_once_with(
            AppName='p', EnvironmentName='prod', MaxResults=1
        )

    def test_without_a_cap_it_sends_no_max_results_and_follows_every_page(
        self,
    ):
        client = self._client_with((2, 't1'), (2, None))
        result = client.list_deployments('p')
        self.assertEqual(len(result), 4)
        for call in client._client.list_deployments_for_app.call_args_list:
            self.assertNotIn('MaxResults', call.kwargs)


class TestCreateDeployment(unittest.TestCase):
    def test_passes_args(self):
        client, _ = _make_client()
        client._client.create_deployment = MagicMock(
            return_value={'DeploymentId': 'd1'}
        )
        source = {'ManualUploadSource': {'SourceUploadId': 'u1'}}
        result = client.create_deployment('p', 'prod', source, 'description')
        self.assertEqual(result, {'DeploymentId': 'd1'})
        self.assertEqual(
            client._client.create_deployment.call_args.kwargs,
            {
                'AppName': 'p',
                'EnvironmentName': 'prod',
                'SourceConfig': source,
                'Description': 'description',
            },
        )

    def test_sends_the_branch_arn_when_given(self):
        client, _ = _make_client()
        client._client.create_deployment = MagicMock(
            return_value={'DeploymentId': 'd1'}
        )
        source = {'ManualUploadSource': {'SourceUploadId': 'u1'}}
        arn = (
            'arn:aws:amplifygen3:us-east-1:123456789012:app/p/'
            'environment/preview/branch/feature-x'
        )
        client.create_deployment(
            'p',
            'preview',
            source,
            'description',
            branch_arn=arn,
        )
        self.assertEqual(
            client._client.create_deployment.call_args.kwargs['BranchArn'],
            arn,
        )

    def test_omits_the_branch_arn_by_default(self):
        # Without BranchArn the service picks the branch, and creates it
        # if it does not exist yet.
        client, _ = _make_client()
        client._client.create_deployment = MagicMock(
            return_value={'DeploymentId': 'd1'}
        )
        client.create_deployment('p', 'preview', {}, 'description')
        self.assertNotIn(
            'BranchArn',
            client._client.create_deployment.call_args.kwargs,
        )

    def test_sends_the_publishable_key_action_when_given(self):
        client, _ = _make_client()
        client._client.create_deployment = MagicMock(
            return_value={'DeploymentId': 'd1'}
        )
        client.create_deployment(
            'p',
            'preview',
            {},
            'description',
            publishable_key_action='CREATE_NEW',
        )
        self.assertEqual(
            client._client.create_deployment.call_args.kwargs[
                'PublishableKeyAction'
            ],
            'CREATE_NEW',
        )

    def test_omits_the_publishable_key_action_by_default(self):
        # Omitted rather than sent as REUSE: the service's own default
        # decides, so a plain deploy cannot rotate a key by accident.
        client, _ = _make_client()
        client._client.create_deployment = MagicMock(
            return_value={'DeploymentId': 'd1'}
        )
        client.create_deployment('p', 'preview', {}, 'description')
        self.assertNotIn(
            'PublishableKeyAction',
            client._client.create_deployment.call_args.kwargs,
        )

    def test_publishable_key_action_validates_against_the_bundled_model(self):
        # The member and the enum value are both on the CreateDeployment
        # input the CLI ships, so the request cannot fail client-side.
        from awscli.botocore.loaders import create_loader
        from awscli.botocore.model import ServiceModel

        model = ServiceModel(
            create_loader().load_service_model('amplifygen3', 'service-2')
        )
        shape = model.operation_model('CreateDeployment').input_shape
        self.assertIn('PublishableKeyAction', shape.members)
        self.assertIn(
            'CREATE_NEW',
            shape.members['PublishableKeyAction'].enum,
        )

    def test_branch_arn_request_validates_against_the_bundled_model(self):
        # The member is on the CreateDeployment input the CLI ships.
        from awscli.botocore.loaders import create_loader
        from awscli.botocore.model import ServiceModel

        model = ServiceModel(
            create_loader().load_service_model(
                'amplifygen3', 'service-2', '2025-09-18'
            ),
            'amplifygen3',
        )
        members = model.operation_model('CreateDeployment').input_shape.members
        self.assertIn('BranchArn', members)

    def test_sends_no_promotion_control(self):
        """``CreateDeployment`` carries no per-deployment promotion field.

        The service removed ``EnableAutoPromoteURL``, and none
        of the members ``CreateDeployment`` accepts controls promotion.
        Whether the environment's leader alias follows a
        deployment is decided asynchronously from the environment's
        ``EnvironmentAliasConfig.RoutingMode``.

        The command tests mock this client, so asserting on the real wire
        kwargs here is what catches a parameter the client drops.
        """
        client, _ = _make_client()
        client._client.create_deployment = MagicMock(
            return_value={'DeploymentId': 'd1'}
        )
        client.create_deployment(
            'p',
            'prod',
            {'ManualUploadSource': {'SourceUploadId': 'u1'}},
            'description',
        )
        kwargs = client._client.create_deployment.call_args.kwargs
        for forbidden in ('EnableAutoPromoteURL', 'promote', 'Promote'):
            self.assertNotIn(forbidden, kwargs)

    def test_rejects_a_promote_keyword(self):
        # The wrapper must not quietly accept and drop a promotion
        # argument -- that silent drop was the original defect.
        client, _ = _make_client()
        with self.assertRaises(TypeError):
            client.create_deployment(
                'p',
                'prod',
                {},
                promote=False,
            )


class TestGetDeployment(unittest.TestCase):
    def test_returns_response(self):
        client, _ = _make_client()
        client._client.get_deployment = MagicMock(
            return_value={'DeploymentId': 'd1', 'State': 'COMPLETED'}
        )
        result = client.get_deployment('p', 'prod', 'd1')
        self.assertEqual(result['State'], 'COMPLETED')


_BACKEND_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp'
    '/environment/preview/backend-branch/br-abc123_main'
)
_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp'
    '/environment/preview/branch/main'
)


class TestDeleteDeployment(unittest.TestCase):
    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.delete_deployment = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.delete_deployment('p', 'prod', 'd1')


class TestAuthorizeForkPRDeployment(unittest.TestCase):
    def test_sends_app_env_and_commit(self):
        client, _ = _make_client()
        client._client.accept_fork_pull_request_deployment = MagicMock(
            return_value={'Outcome': 'ACCEPTED'}
        )
        result = client.authorize_fork_pr_deployment('p', 'preview', 'a' * 40)
        self.assertEqual(result['Outcome'], 'ACCEPTED')
        _, kwargs = (
            client._client.accept_fork_pull_request_deployment.call_args
        )
        self.assertEqual(kwargs['AppName'], 'p')
        self.assertEqual(kwargs['EnvironmentName'], 'preview')
        self.assertEqual(kwargs['CommitSha'], 'a' * 40)

    def test_pull_request_number_omitted_when_not_supplied(self):
        client, _ = _make_client()
        client._client.accept_fork_pull_request_deployment = MagicMock(
            return_value={'Outcome': 'ACCEPTED'}
        )
        client.authorize_fork_pr_deployment('p', 'preview', 'a' * 40)
        _, kwargs = (
            client._client.accept_fork_pull_request_deployment.call_args
        )
        self.assertNotIn('PullRequestNumber', kwargs)

    def test_pull_request_number_sent_when_supplied(self):
        client, _ = _make_client()
        client._client.accept_fork_pull_request_deployment = MagicMock(
            return_value={'Outcome': 'ACCEPTED'}
        )
        client.authorize_fork_pr_deployment(
            'p', 'preview', 'a' * 40, pull_request_number='42'
        )
        _, kwargs = (
            client._client.accept_fork_pull_request_deployment.call_args
        )
        self.assertEqual(kwargs['PullRequestNumber'], '42')

    def test_plain_not_found_passes_through(self):
        # A missing app, environment, or fork-PR event all surface as
        # a plain ResourceNotFoundException.
        client, _ = _make_client()
        client._client.accept_fork_pull_request_deployment = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'app missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.authorize_fork_pr_deployment('p', 'preview', 'a' * 40)
        self.assertEqual(str(ctx.exception), 'app missing')
        self.assertIsNone(ctx.exception.hint)
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)

    def test_bad_request_raises_validation_error_unmodified(self):
        client, _ = _make_client()
        client._client.accept_fork_pull_request_deployment = MagicMock(
            side_effect=_client_error(
                'BadRequestException', 'commit not on this PR', 400
            )
        )
        with self.assertRaises(ValidationError) as ctx:
            client.authorize_fork_pr_deployment('p', 'preview', 'a' * 40)
        self.assertEqual(str(ctx.exception), 'commit not on this PR')

    def test_other_error_is_reworded(self):
        client, _ = _make_client()
        client._client.accept_fork_pull_request_deployment = MagicMock(
            side_effect=_client_error('InternalFailureException', 'boom', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.authorize_fork_pr_deployment('p', 'preview', 'a' * 40)
        self.assertIn(
            'Failed to authorize fork pull-request deployment',
            str(ctx.exception),
        )


class TestAuthorizeForkPRDeploymentWireContract(unittest.TestCase):
    """The vendored amplify model must serialize the documented request."""

    def _serialize(self, params):
        loader = create_loader()
        service_model = ServiceModel(
            loader.load_service_model(SERVICE_NAME, 'service-2', '2025-09-18'),
            SERVICE_NAME,
        )
        operation = service_model.operation_model(
            'AcceptForkPullRequestDeployment'
        )
        serializer = create_serializer(service_model.metadata['protocol'])
        return serializer.serialize_to_request(params, operation)

    def test_url_path_and_method(self):
        request = self._serialize(
            {
                'AppName': 'my-app',
                'EnvironmentName': 'preview',
                'CommitSha': 'a' * 40,
            }
        )
        self.assertEqual(request['method'], 'POST')
        self.assertEqual(
            request['url_path'], '/apps/my-app/fork-pr-authorizations'
        )

    def test_env_and_commit_travel_in_the_body(self):
        request = self._serialize(
            {
                'AppName': 'my-app',
                'EnvironmentName': 'preview',
                'CommitSha': 'b' * 40,
            }
        )
        body = json.loads(request['body'])
        self.assertEqual(body['EnvironmentName'], 'preview')
        self.assertEqual(body['CommitSha'], 'b' * 40)
        self.assertNotIn('AppName', body)

    def test_abbreviated_commit_fails_model_validation(self):
        # Proves the local 40-character check in the authorize command is
        # not vacuous: the shape itself refuses a short hash, so without
        # it the user would pay a round trip for a typo.
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        shape = service_model.operation_model(
            'AcceptForkPullRequestDeployment'
        ).input_shape
        with self.assertRaises(ParamValidationError):
            validate_parameters(
                {
                    'AppName': 'my-app',
                    'EnvironmentName': 'preview',
                    'CommitSha': 'abc1234',
                },
                shape,
            )

    def test_full_commit_passes_model_validation(self):
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        shape = service_model.operation_model(
            'AcceptForkPullRequestDeployment'
        ).input_shape
        validate_parameters(
            {
                'AppName': 'my-app',
                'EnvironmentName': 'preview',
                'CommitSha': 'a' * 40,
            },
            shape,
        )


# ------------------------------------------------------------------
# Source Upload
# ------------------------------------------------------------------


class TestCreateSourceUpload(unittest.TestCase):
    def test_passes_digest(self):
        client, _ = _make_client()
        client._client.create_source_upload = MagicMock(
            return_value={
                'SourceUploadId': 'u1',
                'ZipUpload': {'UploadUrl': 'https://s3/'},
            }
        )
        result = client.create_source_upload('abc123==')
        self.assertEqual(result['SourceUploadId'], 'u1')
        kwargs = client._client.create_source_upload.call_args.kwargs
        self.assertEqual(kwargs['ZipUpload'], {'Digest': 'abc123=='})


# ------------------------------------------------------------------
# Integration Types
# ------------------------------------------------------------------


class TestListIntegrationTypes(unittest.TestCase):
    def test_returns_types(self):
        client, _ = _make_client()
        client._client.list_integration_types = MagicMock(
            return_value={'IntegrationTypes': [{'Id': 'aws:s3:bucket'}]}
        )
        result = client.list_integration_types()
        self.assertEqual(result, [{'Id': 'aws:s3:bucket'}])


# ------------------------------------------------------------------
# Environment Variables
# ------------------------------------------------------------------


class TestListEnvironmentVariables(unittest.TestCase):
    def test_returns_the_variables(self):
        client, _ = _make_client()
        client._client.list_environment_variables = MagicMock(
            return_value={'EnvironmentVariables': [{'Key': 'A'}]}
        )
        result = client.list_environment_variables('p', 'prod')
        self.assertEqual(result, [{'Key': 'A'}])

    def test_paginates(self):
        client, _ = _make_client()
        client._client.list_environment_variables = MagicMock(
            side_effect=[
                {'EnvironmentVariables': [{'Key': 'A'}], 'NextToken': 'tok'},
                {'EnvironmentVariables': [{'Key': 'B'}]},
            ]
        )
        result = client.list_environment_variables('p', 'prod')
        self.assertEqual(result, [{'Key': 'A'}, {'Key': 'B'}])
        second_call = client._client.list_environment_variables.call_args
        self.assertEqual(second_call.kwargs['NextToken'], 'tok')

    def test_a_page_without_variables_is_empty(self):
        for page in (
            {'AppName': 'p', 'EnvironmentName': 'prod'},
            {'EnvironmentVariables': None},
        ):
            with self.subTest(page=page):
                client, _ = _make_client()
                client._client.list_environment_variables = MagicMock(
                    return_value=page
                )
                self.assertEqual(
                    client.list_environment_variables('p', 'prod'),
                    [],
                )

    def test_not_found_raises(self):
        client, _ = _make_client()
        client._client.list_environment_variables = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.list_environment_variables('p', 'prod')


class TestListEnvironmentVariablesModelContract(unittest.TestCase):
    """Pins list_environment_variables to the shipped amplifygen3 model."""

    def setUp(self):
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        self.op = service_model.operation_model('ListEnvironmentVariables')

    def test_requests_the_cli_sends_validate(self):
        base = {'AppName': 'p', 'EnvironmentName': 'prod'}
        for extra in ({}, {'NextToken': 'tok-1'}):
            with self.subTest(extra=extra):
                validate_parameters({**base, **extra}, self.op.input_shape)

    def test_response_members_the_cli_reads_exist(self):
        out = self.op.output_shape
        self.assertIn('EnvironmentVariables', out.members)
        self.assertIn('NextToken', out.members)


class TestPutEnvironmentVariables(unittest.TestCase):
    def test_empty_variables_raises_locally(self):
        client, _ = _make_client()
        with self.assertRaises(AmplifyError) as ctx:
            client.put_environment_variables('p', 'prod', [])
        self.assertIn('At least one', str(ctx.exception))

    def test_conflict_raises(self):
        client, _ = _make_client()
        client._client.put_environment_variables = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'concurrent', 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.put_environment_variables(
                'p', 'prod', [{'Key': 'A', 'Value': '1', 'Type': 'PLAINTEXT'}]
            )

    def test_bad_request_preserves_message(self):
        # This handler was the odd one out, rendering "The Amplify service
        # rejected the request: <msg>" where every sibling said
        # "Invalid request: <msg>". Both are gone.
        client, _ = _make_client()
        client._client.put_environment_variables = MagicMock(
            side_effect=_client_error(
                'BadRequestException', 'key invalid', 400
            )
        )
        with self.assertRaises(ValidationError) as ctx:
            client.put_environment_variables(
                'p', 'prod', [{'Key': 'A', 'Value': '1', 'Type': 'PLAINTEXT'}]
            )
        self.assertEqual(str(ctx.exception), 'key invalid')


class TestDeleteEnvironmentVariables(unittest.TestCase):
    def test_empty_keys_raises_locally(self):
        client, _ = _make_client()
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_environment_variables('p', 'prod', [])
        self.assertIn('At least one key', str(ctx.exception))

    def test_not_found_raises(self):
        # The service lists the keys that are missing; the CLI adds only
        # the all-or-nothing guarantee the service does not state.
        client, _ = _make_client()
        client._client.delete_environment_variables = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException',
                "The following environment variables for environment "
                "'prod' do not exist: API_KEY, DB_HOST",
                404,
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_environment_variables('p', 'prod', ['K'])
        message = str(ctx.exception)
        self.assertIn('API_KEY, DB_HOST', message)
        self.assertIn('No changes made', message)
        self.assertNotIn('One or more variables', message)


# ------------------------------------------------------------------
# Aliases
# ------------------------------------------------------------------


class TestGetAlias(unittest.TestCase):
    def test_returns_response(self):
        client, _ = _make_client()
        client._client.get_alias = MagicMock(
            return_value={'AliasName': 'env', 'Url': 'https://a.com'}
        )
        result = client.get_alias('p', 'prod', 'env')
        self.assertEqual(result['Url'], 'https://a.com')

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.get_alias = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.get_alias('p', 'prod', 'env')
        # Passed through: the CLI adds no alias/app/environment
        # wording of its own.
        self.assertEqual(str(ctx.exception), 'missing')


class TestUpdateAliasRouting(unittest.TestCase):
    def test_sends_single_full_weight_routing_entry(self):
        client, _ = _make_client()
        client._client.update_alias_routing = MagicMock(
            return_value={'AliasName': 'prod', 'Url': 'https://a.com'}
        )
        result = client.update_alias_routing('p', 'prod', 'prod', 'd-abc')
        self.assertEqual(result['Url'], 'https://a.com')
        _, kwargs = client._client.update_alias_routing.call_args
        self.assertEqual(kwargs['AppName'], 'p')
        self.assertEqual(kwargs['EnvironmentName'], 'prod')
        self.assertEqual(kwargs['AliasName'], 'prod')
        self.assertEqual(
            kwargs['RoutingConfig'],
            [{'DeploymentId': 'd-abc', 'Weight': 100}],
        )

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.update_alias_routing = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'deployment missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.update_alias_routing('p', 'prod', 'prod', 'd-missing')

    def test_bad_request_raises_amplify_error_with_message(self):
        client, _ = _make_client()
        client._client.update_alias_routing = MagicMock(
            side_effect=_client_error(
                'BadRequestException',
                'Deployment d-abc has not succeeded.',
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_alias_routing('p', 'prod', 'prod', 'd-abc')
        self.assertIn('has not succeeded', str(ctx.exception))

    def test_conflict_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.update_alias_routing = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'conflict', 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.update_alias_routing('p', 'prod', 'prod', 'd-abc')


class TestDeleteAlias(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.delete_alias = MagicMock(return_value={})
        result = client.delete_alias('p', 'preview', 'feature-x')
        self.assertEqual(result, {})
        _, kwargs = client._client.delete_alias.call_args
        self.assertEqual(kwargs['AppName'], 'p')
        self.assertEqual(kwargs['EnvironmentName'], 'preview')
        self.assertEqual(kwargs['AliasName'], 'feature-x')

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.delete_alias = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.delete_alias('p', 'preview', 'feature-x')

    def test_conflict_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.delete_alias = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'in use', 409
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_alias('p', 'preview', 'feature-x')
        self.assertIn('in use', str(ctx.exception))


class TestListAliases(unittest.TestCase):
    def test_returns_all_aliases(self):
        client, _ = _make_client()
        client._client.list_aliases = MagicMock(
            return_value={'Aliases': [{'AliasName': 'env'}]}
        )
        result = client.list_aliases('p', 'prod')
        self.assertEqual(result, [{'AliasName': 'env'}])

    def test_paginates(self):
        client, _ = _make_client()
        client._client.list_aliases = MagicMock(
            side_effect=[
                {'Aliases': [{'AliasName': 'a'}], 'NextToken': 'tok'},
                {'Aliases': [{'AliasName': 'b'}]},
            ]
        )
        result = client.list_aliases('p', 'prod')
        self.assertEqual(len(result), 2)

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.list_aliases = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.list_aliases('p', 'prod')


class TestGetEnvironmentAlias(unittest.TestCase):
    def test_returns_environment_type_alias(self):
        client, _ = _make_client()
        client._client.list_aliases = MagicMock(
            return_value={
                'Aliases': [
                    {'AliasName': 'feature-x', 'Type': 'DEPLOYMENT'},
                    {'AliasName': 'env-staging', 'Type': 'ENVIRONMENT'},
                ]
            }
        )
        result = client.get_environment_alias('p', 'staging')
        self.assertEqual(result['AliasName'], 'env-staging')
        self.assertEqual(result['Type'], 'ENVIRONMENT')

    def test_ignores_non_environment_aliases(self):
        client, _ = _make_client()
        client._client.list_aliases = MagicMock(
            return_value={
                'Aliases': [
                    {'AliasName': 'feature-x', 'Type': 'DEPLOYMENT'},
                    {'AliasName': 'feature-y', 'Type': 'DEPLOYMENT'},
                ]
            }
        )
        self.assertIsNone(client.get_environment_alias('p', 'staging'))

    def test_returns_none_when_no_aliases(self):
        client, _ = _make_client()
        client._client.list_aliases = MagicMock(return_value={'Aliases': []})
        self.assertIsNone(client.get_environment_alias('p', 'preview'))

    def test_resolves_by_type_not_name(self):
        # The ENVIRONMENT alias is returned regardless of its name, so a
        # custom environment's 'env-<name>' alias resolves without the
        # caller knowing the naming convention.
        client, _ = _make_client()
        client._client.list_aliases = MagicMock(
            return_value={
                'Aliases': [
                    {'AliasName': 'env-my-custom', 'Type': 'ENVIRONMENT'}
                ]
            }
        )
        result = client.get_environment_alias('p', 'my-custom')
        self.assertEqual(result['AliasName'], 'env-my-custom')

    def test_paginates_before_filtering(self):
        client, _ = _make_client()
        client._client.list_aliases = MagicMock(
            side_effect=[
                {
                    'Aliases': [{'AliasName': 'd1', 'Type': 'DEPLOYMENT'}],
                    'NextToken': 'tok',
                },
                {'Aliases': [{'AliasName': 'preview', 'Type': 'ENVIRONMENT'}]},
            ]
        )
        result = client.get_environment_alias('p', 'preview')
        self.assertEqual(result['AliasName'], 'preview')

    def test_environment_missing_propagates_not_found(self):
        client, _ = _make_client()
        client._client.list_aliases = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.get_environment_alias('p', 'preview')


class TestStopGradualRollout(unittest.TestCase):
    def test_alias_keyed_labels_passed_through(self):
        client, _ = _make_client()
        client._client.cancel_gradual_rollout = MagicMock(return_value={})
        client.stop_gradual_rollout('p', 'Production', 'production')
        _, kwargs = client._client.cancel_gradual_rollout.call_args
        self.assertEqual(kwargs['AppName'], 'p')
        self.assertEqual(kwargs['EnvironmentName'], 'Production')
        self.assertEqual(kwargs['AliasName'], 'production')
        # No body members beyond the URI labels.
        self.assertEqual(
            set(kwargs),
            {
                'AppName',
                'EnvironmentName',
                'AliasName',
            },
        )

    def test_success_response_returned_verbatim(self):
        client, _ = _make_client()
        # The CancelGradualRollout response is empty on the wire and is
        # passed through as-is. Only an IN_PROGRESS rollout gets one: any
        # other is a ValidationException.
        response = {'ResponseMetadata': {'HTTPStatusCode': 200}}
        client._client.cancel_gradual_rollout = MagicMock(
            return_value=response
        )
        result = client.stop_gradual_rollout('p', 'prod', 'prod')
        self.assertIs(result, response)

    def test_not_found_raises_resource_not_found(self):
        # A 404 here means the app, environment, or alias does not
        # exist. "No active rollout" is a ValidationException, so the
        # message must not be relabelled as a missing rollout.
        client, _ = _make_client()
        client._client.cancel_gradual_rollout = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException',
                "Alias 'prodd' not found in environment 'Production' "
                "of app 'my-app'",
                404,
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.stop_gradual_rollout('my-app', 'Production', 'prodd')
        message = str(ctx.exception)
        self.assertEqual(
            message,
            "Alias 'prodd' not found in environment 'Production' "
            "of app 'my-app'",
        )
        self.assertNotIn('no gradual rollout', message.lower())

    def test_http_404_without_code_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.cancel_gradual_rollout = MagicMock(
            side_effect=_client_error('SomeOther', 'gone', 404)
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.stop_gradual_rollout('p', 'prod', 'prod')

    def test_other_service_error_raises_plain_amplify_error(self):
        client, _ = _make_client()
        client._client.cancel_gradual_rollout = MagicMock(
            side_effect=_client_error('InternalFailureException', 'oops', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.stop_gradual_rollout('p', 'prod', 'prod')
        # The service message reaches the caller verbatim: this layer
        # does not prepend the operation name (the leaf or the
        # invoked command already identifies it).
        self.assertEqual(str(ctx.exception), 'oops')
        self.assertNotIn('Failed to', str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, AmplifyResourceNotFoundError)


# ------------------------------------------------------------------
# Presigned URL upload (not botocore-backed)
# ------------------------------------------------------------------


class TestPresignedUploadTimeouts(unittest.TestCase):
    """The upload pool takes --cli-connect-timeout and --cli-read-timeout,
    and keeps its own defaults when they are not passed."""

    def _timeouts(self, parsed_globals):
        client = AmplifyApiClient(MagicMock(), parsed_globals=parsed_globals)
        with (
            patch(
                'awscli.customizations.amplifygen3.api.get_environ_proxies',
                return_value={},
            ),
            patch(
                'awscli.customizations.amplifygen3.api.urllib3.PoolManager',
            ) as pool_cls,
        ):
            client._get_presigned_pool('https://s3.example/upload')
        timeout = pool_cls.call_args.kwargs['timeout']
        return timeout.connect_timeout, timeout.read_timeout

    def _resolved(self, connect_timeout=None, read_timeout=None):
        """parsed_globals as the CLI leaves it once globalargs resolves the
        two flags from the command line."""
        session = MagicMock()
        session.get_default_client_config.return_value = None
        args = argparse.Namespace(
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
        )
        resolve_cli_connect_timeout(args, session)
        resolve_cli_read_timeout(args, session)
        return args

    def test_omitted_flags_keep_the_upload_defaults(self):
        self.assertEqual(self._timeouts(self._resolved()), (10, 300))

    def test_passed_flags_apply_to_the_upload(self):
        self.assertEqual(
            self._timeouts(
                self._resolved(connect_timeout=5, read_timeout=900),
            ),
            (5, 900),
        )

    def test_zero_means_no_timeout(self):
        self.assertEqual(
            self._timeouts(self._resolved(connect_timeout=0, read_timeout=0)),
            (None, None),
        )

    def test_each_flag_applies_on_its_own(self):
        self.assertEqual(
            self._timeouts(self._resolved(read_timeout=900)),
            (10, 900),
        )

    def test_no_parsed_globals_keeps_the_upload_defaults(self):
        self.assertEqual(self._timeouts(None), (10, 300))


class TestPutPresignedUrl(unittest.TestCase):
    def test_success(self):
        client, _ = _make_client()
        import urllib3

        mock_pool = MagicMock()
        mock_pool.request.return_value = MagicMock(status=200)
        with patch.object(
            client, '_get_presigned_pool', return_value=mock_pool
        ):
            client.put_presigned_url('https://s3/presigned', b'data')
        mock_pool.request.assert_called_once()
        call_kwargs = mock_pool.request.call_args
        self.assertEqual(call_kwargs.args[0], 'PUT')

    def test_includes_checksum_header(self):
        client, _ = _make_client()
        mock_pool = MagicMock()
        mock_pool.request.return_value = MagicMock(status=200)
        with patch.object(
            client, '_get_presigned_pool', return_value=mock_pool
        ):
            client.put_presigned_url(
                'https://s3/presigned', b'data', checksum='abc=='
            )
        headers = mock_pool.request.call_args.kwargs['headers']
        self.assertEqual(headers['x-amz-checksum-sha256'], 'abc==')

    def test_non_200_raises(self):
        client, _ = _make_client()
        mock_pool = MagicMock()
        mock_pool.request.return_value = MagicMock(status=403)
        with patch.object(
            client, '_get_presigned_pool', return_value=mock_pool
        ):
            with self.assertRaises(AmplifyError) as ctx:
                client.put_presigned_url('https://s3/presigned', b'data')
        self.assertIn('HTTP 403', str(ctx.exception))

    def _upload_returning_status(self, status, headers=None):
        client, _ = _make_client()
        mock_pool = MagicMock()
        mock_pool.request.return_value = MagicMock(
            status=status, headers=headers if headers is not None else {}
        )
        with patch.object(
            client, '_get_presigned_pool', return_value=mock_pool
        ):
            with self.assertRaises(AmplifyError) as ctx:
                client.put_presigned_url('https://s3/presigned', b'data')
        return ctx.exception

    def test_5xx_reports_service_failure(self):
        # The endpoint answered and the answer was its own failure, so
        # the caller is not at fault and a retry may work.
        err = self._upload_returning_status(503)
        self.assertIsInstance(err, AmplifyServiceError)
        self.assertEqual(err.exit_code, SERVICE_FAILURE_RC)
        self.assertTrue(err.retryable)

    def test_5xx_captures_request_id_for_telemetry(self):
        # AmplifyServiceError is documented as requiring a request id so an
        # internal failure can be correlated service-side.
        err = self._upload_returning_status(
            503, headers={'x-amz-request-id': 'REQ123'}
        )
        self.assertEqual(err.request_id, 'REQ123')
        self.assertEqual(err.status, 503)
        self.assertEqual(err.exit_code, SERVICE_FAILURE_RC)

    def test_5xx_without_request_id_header_still_classifies(self):
        # A missing header must not change the code or raise.
        err = self._upload_returning_status(500, headers={})
        self.assertIsNone(err.request_id)
        self.assertEqual(err.exit_code, SERVICE_FAILURE_RC)

    def test_4xx_stays_unclassified(self):
        # An expired or malformed presign is not a service failure, so it
        # deliberately keeps the unclassified code rather than claiming
        # the service broke.
        err = self._upload_returning_status(403)
        self.assertIs(type(err), UnexpectedResponseError)
        self.assertEqual(err.exit_code, GENERAL_ERROR_RC)

    _SIGNED = 'https://s3/presigned?X-Amz-Signature=deadbeefsecret'

    def _upload_failing_with(self, exc):
        client, _ = _make_client()
        mock_pool = MagicMock()
        mock_pool.request.side_effect = exc
        with patch.object(
            client, '_get_presigned_pool', return_value=mock_pool
        ):
            with self.assertRaises(AmplifyError) as ctx:
                client.put_presigned_url(self._SIGNED, b'data')
        return ctx.exception

    def test_read_timeout_reports_unknown_outcome(self):
        # The body was sent, so the object may already be stored. This is
        # the case the code exists for: a large non-idempotent PUT.
        err = self._upload_failing_with(
            urllib3.exceptions.ReadTimeoutError(None, self._SIGNED, 'timeout')
        )
        self.assertIsInstance(err, UnknownOutcomeError)
        self.assertEqual(err.exit_code, UNKNOWN_OUTCOME_RC)

    def test_connect_failure_reports_unreachable(self):
        err = self._upload_failing_with(
            urllib3.exceptions.ConnectTimeoutError(None, 'timeout')
        )
        self.assertIsInstance(err, NetworkError)
        self.assertEqual(err.exit_code, UNREACHABLE_RC)

    def test_retry_exhaustion_is_classified_by_its_cause(self):
        # urllib3 retries PUT by default and reports exhaustion as
        # MaxRetryError, so the real cause is only on .reason.
        read = urllib3.exceptions.MaxRetryError(
            None,
            self._SIGNED,
            reason=urllib3.exceptions.ReadTimeoutError(None, 'u', 'timeout'),
        )
        self.assertEqual(
            self._upload_failing_with(read).exit_code,
            UNKNOWN_OUTCOME_RC,
        )
        connect = urllib3.exceptions.MaxRetryError(
            None,
            self._SIGNED,
            reason=urllib3.exceptions.NewConnectionError(None, 'refused'),
        )
        self.assertEqual(
            self._upload_failing_with(connect).exit_code,
            UNREACHABLE_RC,
        )

    def test_an_unrecognised_failure_is_not_called_safe_to_retry(self):
        err = self._upload_failing_with(
            urllib3.exceptions.HTTPError('a shape we do not know')
        )
        self.assertEqual(err.exit_code, UNKNOWN_OUTCOME_RC)

    def test_the_presigned_url_never_reaches_the_message(self):
        # urllib3 renders the request URL into its own str(), and for a
        # presigned URL that URL carries the credentials.
        for exc in (
            urllib3.exceptions.ReadTimeoutError(None, self._SIGNED, 'timeout'),
            urllib3.exceptions.MaxRetryError(None, self._SIGNED, reason=None),
            urllib3.exceptions.ConnectTimeoutError(None, self._SIGNED),
        ):
            with self.subTest(exc=type(exc).__name__):
                err = self._upload_failing_with(exc)
                self.assertNotIn('X-Amz-Signature', str(err))
                self.assertNotIn('deadbeefsecret', str(err))


class TestListGitAccounts(unittest.TestCase):
    """Tests for list_git_accounts -- calls the service's ListGitConnections.

    Wire contract: GET /git-connections/connections
    Response: {"GitConnections": [{"Provider": "GITLAB", "Owner": "test-user"}, ...],
               "NextToken": "..."}
    The method pages through NextToken, filters by provider client-side
    (case-insensitive) and normalizes to {"Username": owner}.
    """

    def _page(self, connections, next_token=None):
        page = {'GitConnections': connections}
        if next_token is not None:
            page['NextToken'] = next_token
        return page

    def _client_with_pages(self, *pages):
        client, _ = _make_client()
        client._client.list_git_connections = MagicMock(
            side_effect=list(pages)
        )
        return client

    def _client_raising(self, code, message, status):
        client, _ = _make_client()
        # client._client is the real _TranslatingClient, so the
        # ClientError goes through the same translation as on the wire.
        client._client.list_git_connections = MagicMock(
            side_effect=ClientError(
                {
                    'Error': {'Code': code, 'Message': message},
                    'ResponseMetadata': {'HTTPStatusCode': status},
                },
                'ListGitConnections',
            )
        )
        return client

    def test_returns_normalized_accounts_on_success(self):
        client = self._client_with_pages(
            self._page([{'Provider': 'GITLAB', 'Owner': 'test-user'}])
        )
        result = client.list_git_accounts(provider='gitlab')
        self.assertEqual(result, [{'Username': 'test-user'}])

    def test_filters_by_provider_client_side(self):
        client = self._client_with_pages(
            self._page(
                [
                    {'Provider': 'GITHUB', 'Owner': 'gh-user'},
                    {'Provider': 'GITLAB', 'Owner': 'gl-user'},
                ]
            )
        )
        result = client.list_git_accounts(provider='gitlab')
        self.assertEqual(result, [{'Username': 'gl-user'}])

    def test_provider_filter_is_case_insensitive(self):
        # The wire enum is uppercase; git.resolve_gitlab_owner passes
        # 'gitlab'. Both spellings must select the same accounts.
        for provider in ('gitlab', 'GITLAB', 'GitLab'):
            with self.subTest(provider=provider):
                client = self._client_with_pages(
                    self._page(
                        [
                            {'Provider': 'GITHUB', 'Owner': 'gh-user'},
                            {'Provider': 'GITLAB', 'Owner': 'gl-user'},
                        ]
                    )
                )
                self.assertEqual(
                    client.list_git_accounts(provider=provider),
                    [{'Username': 'gl-user'}],
                )

    def test_no_provider_filter_returns_all(self):
        client = self._client_with_pages(
            self._page(
                [
                    {'Provider': 'GITHUB', 'Owner': 'test-user'},
                    {'Provider': 'GITLAB', 'Owner': 'test-user'},
                ]
            )
        )
        result = client.list_git_accounts()
        self.assertEqual(
            result, [{'Username': 'test-user'}, {'Username': 'test-user'}]
        )

    def test_returns_empty_list_when_no_connections(self):
        client = self._client_with_pages(self._page([]))
        self.assertEqual(client.list_git_accounts(), [])

    def test_returns_empty_list_when_key_missing(self):
        client = self._client_with_pages({})
        self.assertEqual(client.list_git_accounts(), [])

    def test_skips_entries_without_owner(self):
        client = self._client_with_pages(
            self._page(
                [
                    {'Provider': 'GITLAB'},
                    {'Provider': 'GITLAB', 'Owner': ''},
                    {'Provider': 'GITLAB', 'Owner': 'real'},
                ]
            )
        )
        self.assertEqual(
            client.list_git_accounts(provider='gitlab'), [{'Username': 'real'}]
        )

    def test_first_call_sends_no_arguments(self):
        client = self._client_with_pages(self._page([]))
        client.list_git_accounts()
        client._client.list_git_connections.assert_called_once_with()

    def test_follows_next_token_across_pages(self):
        client = self._client_with_pages(
            self._page([{'Provider': 'GITLAB', 'Owner': 'one'}], 'tok-1'),
            self._page([{'Provider': 'GITHUB', 'Owner': 'gh'}], 'tok-2'),
            self._page([{'Provider': 'GITLAB', 'Owner': 'two'}]),
        )
        result = client.list_git_accounts(provider='gitlab')
        self.assertEqual(result, [{'Username': 'one'}, {'Username': 'two'}])
        self.assertEqual(
            client._client.list_git_connections.call_args_list,
            [
                ((), {}),
                ((), {'NextToken': 'tok-1'}),
                ((), {'NextToken': 'tok-2'}),
            ],
        )

    def test_empty_next_token_stops_paging(self):
        client = self._client_with_pages(
            self._page([{'Provider': 'GITLAB', 'Owner': 'one'}], ''),
        )
        self.assertEqual(
            client.list_git_accounts(provider='gitlab'), [{'Username': 'one'}]
        )
        client._client.list_git_connections.assert_called_once_with()

    def test_multiple_gitlab_accounts(self):
        client = self._client_with_pages(
            self._page(
                [
                    {'Provider': 'GITLAB', 'Owner': 'account-one'},
                    {'Provider': 'GITLAB', 'Owner': 'account-two'},
                ]
            )
        )
        result = client.list_git_accounts(provider='gitlab')
        self.assertEqual(
            result, [{'Username': 'account-one'}, {'Username': 'account-two'}]
        )

    def test_access_denied_names_the_amplifygen3_iam_action(self):
        client = self._client_raising('AccessDeniedException', 'denied', 403)
        with self.assertRaises(AuthError) as ctx:
            client.list_git_accounts(provider='gitlab')
        msg = str(ctx.exception)
        self.assertIn('amplifygen3:ListGitConnections', msg)
        # The old console API's action is not what gates this call.
        self.assertNotIn('amplify:ListConnections', msg)

    def test_access_denied_does_not_point_at_the_github_connect_page(self):
        # Connecting an account does not grant a missing IAM permission,
        # and the old message linked the GitHub page for a GitLab lookup.
        client = self._client_raising('AccessDeniedException', 'denied', 403)
        with self.assertRaises(AuthError) as ctx:
            client.list_git_accounts(provider='gitlab')
        self.assertNotIn(
            git_connect_url('github', 'us-east-2'),
            str(ctx.exception),
        )

    def test_unauthorized_names_the_amplifygen3_iam_action(self):
        client = self._client_raising('UnauthorizedException', 'unauth', 401)
        with self.assertRaises(AuthError) as ctx:
            client.list_git_accounts(provider='gitlab')
        self.assertIn('amplifygen3:ListGitConnections', str(ctx.exception))

    def test_other_errors_raise_generic_amplify_error(self):
        client = self._client_raising('InternalServerException', 'oops', 500)
        with self.assertRaises(AmplifyError) as ctx:
            client.list_git_accounts()
        self.assertNotIsInstance(ctx.exception, AuthError)
        # The service message reaches the caller verbatim: this layer
        # does not prepend the operation name (the leaf or the
        # invoked command already identifies it).
        self.assertEqual(str(ctx.exception), 'oops')
        self.assertNotIn('Failed to', str(ctx.exception))

    def test_error_on_a_later_page_propagates(self):
        client, _ = _make_client()
        client._client.list_git_connections = MagicMock(
            side_effect=[
                self._page([{'Provider': 'GITLAB', 'Owner': 'one'}], 'tok-1'),
                ClientError(
                    {
                        'Error': {
                            'Code': 'ThrottlingException',
                            'Message': 'slow',
                        },
                        'ResponseMetadata': {'HTTPStatusCode': 429},
                    },
                    'ListGitConnections',
                ),
            ]
        )
        with self.assertRaises(AmplifyError):
            client.list_git_accounts(provider='gitlab')


class TestListGitConnectionsModelContract(unittest.TestCase):
    """Pins list_git_accounts to the shipped amplifygen3 service model."""

    def setUp(self):
        self.service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        self.op = self.service_model.operation_model('ListGitConnections')

    def test_requests_the_cli_sends_validate(self):
        for params in ({}, {'NextToken': 'tok-1'}):
            with self.subTest(params=params):
                validate_parameters(params, self.op.input_shape)

    def test_response_members_the_cli_reads_exist(self):
        out = self.op.output_shape
        self.assertIn('GitConnections', out.members)
        self.assertIn('NextToken', out.members)
        summary = out.members['GitConnections'].member
        self.assertIn('Provider', summary.members)
        self.assertIn('Owner', summary.members)

    def test_provider_enum_is_uppercase(self):
        provider = self.op.output_shape.members[
            'GitConnections'
        ].member.members['Provider']
        self.assertIn('GITLAB', provider.enum)
        for value in provider.enum:
            self.assertEqual(value, value.upper())

    def test_operation_is_signed_as_amplifygen3(self):
        self.assertEqual(self.service_model.signing_name, 'amplifygen3')


class TestCanAccessGitRepository(unittest.TestCase):
    """can_access_git_repository -- ListGitBranches as an access check."""

    def _client(self, **mock_kwargs):
        client, _ = _make_client()
        client._client.list_git_branches = MagicMock(**mock_kwargs)
        return client

    def _check(self, client):
        return client.can_access_git_repository(
            'github',
            'acme',
            'app',
            'acme/app',
        )

    def test_success_means_access(self):
        client = self._client(return_value={'Branches': [{'Name': 'main'}]})
        self.assertIs(self._check(client), True)

    def test_sends_uppercase_provider_and_one_result(self):
        client = self._client(return_value={'Branches': []})
        self._check(client)
        client._client.list_git_branches.assert_called_once_with(
            Provider='GITHUB',
            Owner='acme',
            RepositoryName='app',
            RepositoryPath='acme/app',
            MaxResults=1,
        )

    def test_disconnected_means_no_access(self):
        # Observed live (Oct 2026) for an owner with no connection, an
        # account without access, and a repository that does not exist.
        client = self._client(
            side_effect=_client_error(
                'GitConnectionDisconnectedException',
                'The connection to your GitHub account is disconnected.',
                409,
            )
        )
        self.assertIs(self._check(client), False)

    def test_access_denied_propagates(self):
        # Missing amplifygen3:ListGitBranches is "could not check", not "no".
        client = self._client(
            side_effect=_client_error(
                'AccessDeniedException',
                'denied',
                403,
            )
        )
        with self.assertRaises(AuthError):
            self._check(client)

    def test_other_conflict_propagates(self):
        client = self._client(
            side_effect=_client_error(
                'ConflictException',
                'conflict',
                409,
            )
        )
        with self.assertRaises(AmplifyResourceConflictError):
            self._check(client)

    def test_request_validates_against_the_model(self):
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        op = service_model.operation_model('ListGitBranches')
        validate_parameters(
            {
                'Provider': 'GITHUB',
                'Owner': 'acme',
                'RepositoryName': 'app',
                'RepositoryPath': 'acme/app',
                'MaxResults': 1,
            },
            op.input_shape,
        )
        self.assertIn(
            'GitConnectionDisconnectedException',
            [e.name for e in op.error_shapes],
        )


class TestFindGitRepository(unittest.TestCase):
    """find_git_repository looks for the repository in ListRepositories.

    For GitHub that list is what the AWS Amplify GitHub App installation
    covers, the list the console offers. The entry it returns carries the
    repository's default branch.
    """

    def _client(self, pages=None, error=None):
        client, _ = _make_client()
        if error is not None:
            code, status = error
            client._client.list_repositories = MagicMock(
                side_effect=_client_error(code, 'error', status),
            )
        else:
            client._client.list_repositories = MagicMock(side_effect=pages)
        return client

    @staticmethod
    def _page(paths, next_token=None):
        page = {'Repositories': [{'RepositoryPath': p} for p in paths]}
        if next_token:
            page['NextToken'] = next_token
        return page

    def test_listed_repository_returns_its_entry(self):
        client = self._client(
            [
                {
                    'Repositories': [
                        {'RepositoryPath': 'acme/other'},
                        {
                            'RepositoryPath': 'acme/app',
                            'DefaultBranch': 'develop',
                        },
                    ],
                }
            ]
        )
        entry = client.find_git_repository('github', 'acme', 'acme/app')
        self.assertEqual(entry['DefaultBranch'], 'develop')
        client._client.list_repositories.assert_called_once_with(
            Provider='GITHUB',
            Owner='acme',
            MaxResults=50,
        )

    def test_match_ignores_case(self):
        client = self._client([self._page(['Acme/App'])])
        entry = client.find_git_repository('github', 'acme', 'acme/app')
        self.assertEqual(entry['RepositoryPath'], 'Acme/App')

    def test_unlisted_repository_is_access_denied(self):
        # The live case: the installation covers only nextjs-sample.
        client = self._client([self._page(['example-org/nextjs-sample'])])
        with self.assertRaises(GitConnectionError) as ctx:
            client.find_git_repository(
                'github',
                'example-org',
                'example-org/test',
            )
        self.assertEqual(ctx.exception.code, GIT_REPOSITORY_ACCESS_DENIED)

    def test_reads_pages_until_found(self):
        client = self._client(
            [
                self._page(['acme/a'], next_token='t1'),
                self._page(['acme/b'], next_token='t2'),
                self._page(['acme/app']),
            ]
        )
        self.assertIsNotNone(
            client.find_git_repository('github', 'acme', 'acme/app'),
        )
        calls = client._client.list_repositories.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertNotIn('NextToken', calls[0].kwargs)
        self.assertEqual(calls[1].kwargs['NextToken'], 't1')
        self.assertEqual(calls[2].kwargs['NextToken'], 't2')

    def test_stops_at_the_first_match(self):
        client = self._client(
            [
                self._page(['acme/app'], next_token='t1'),
                self._page(['acme/never-read']),
            ]
        )
        self.assertIsNotNone(
            client.find_git_repository('github', 'acme', 'acme/app'),
        )
        self.assertEqual(client._client.list_repositories.call_count, 1)

    def test_unconnected_owner_is_not_connected(self):
        client = self._client(
            error=('GitConnectionDisconnectedException', 409),
        )
        with self.assertRaises(GitConnectionError) as ctx:
            client.find_git_repository('github', 'nobody', 'nobody/app')
        self.assertEqual(ctx.exception.code, GIT_ACCOUNT_NOT_CONNECTED)
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)

    def test_other_errors_propagate(self):
        for code, status in (
            ('AccessDeniedException', 403),
            ('ThrottlingException', 429),
            ('InternalServerException', 500),
        ):
            with self.subTest(code=code):
                with self.assertRaises(AmplifyError) as ctx:
                    self._client(error=(code, status)).find_git_repository(
                        'github',
                        'acme',
                        'acme/app',
                    )
                self.assertNotIsInstance(ctx.exception, GitConnectionError)
                self.assertEqual(ctx.exception.wire_code, code)

    def test_list_too_long_to_search_has_no_answer(self):
        client, _ = _make_client()
        client._MAX_REPOSITORY_PAGES = 3
        client._client.list_repositories = MagicMock(
            return_value=self._page(['acme/other'], next_token='more'),
        )
        self.assertIsNone(
            client.find_git_repository('github', 'acme', 'acme/app'),
        )
        self.assertEqual(client._client.list_repositories.call_count, 3)

    def test_request_matches_the_shipped_model(self):
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        op = service_model.operation_model('ListRepositories')
        validate_parameters(
            {
                'Provider': 'GITHUB',
                'Owner': 'acme',
                'MaxResults': 50,
                'NextToken': 't',
            },
            op.input_shape,
        )
        self.assertIn(
            'RepositoryPath',
            op.output_shape.members['Repositories'].member.members,
        )


class TestStartGitAuthorization(unittest.TestCase):
    def test_returns_the_provider_url(self):
        client, _ = _make_client()
        client._client.start_authorization_flow = MagicMock(
            return_value={
                'GitProviderAuthorizationUrl': 'https://gitlab.com/oauth/authorize?x=1',
            }
        )
        url = client.start_git_authorization('gitlab', 'https://r.example')
        self.assertEqual(url, 'https://gitlab.com/oauth/authorize?x=1')
        # The wire enum is uppercase; callers pass 'gitlab'.
        client._client.start_authorization_flow.assert_called_once_with(
            Provider='GITLAB',
            RedirectUrl='https://r.example',
        )

    def test_errors_propagate_translated(self):
        client, _ = _make_client()
        client._client.start_authorization_flow = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AuthError):
            client.start_git_authorization('gitlab', 'https://r.example')


class TestStartAuthorizationFlowModelContract(unittest.TestCase):
    """Pins start_git_authorization to the shipped model and the service's
    RedirectUrl rule."""

    def test_request_validates_and_response_has_the_url(self):
        redirect_url = git_authorization_redirect_url('us-east-2')
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        op = service_model.operation_model('StartAuthorizationFlow')
        validate_parameters(
            {'Provider': 'GITLAB', 'RedirectUrl': redirect_url},
            op.input_shape,
        )
        self.assertIn('GitProviderAuthorizationUrl', op.output_shape.members)

    def test_redirect_url_is_on_an_allowed_console_domain(self):
        # The service rejects any RedirectUrl that is not https on an AWS
        # console domain.
        from urllib.parse import urlparse

        from awscli.customizations.amplifygen3 import constants

        for region in ('us-east-1', 'us-east-2', 'eu-west-1'):
            with self.subTest(region=region):
                host_url = constants.CONSOLE_URL_HOST.format(region=region)
                parsed = urlparse(
                    f'{host_url}/{constants.CONSOLE_PATH_PREFIX}/home'
                )
                self.assertEqual(parsed.scheme, 'https')
                self.assertTrue(
                    parsed.hostname.endswith('.console.aws.amazon.com'),
                    parsed.hostname,
                )


# ------------------------------------------------------------------
# Domain Associations
# ------------------------------------------------------------------


_ALIAS_ROUTING = {'alias': {'AliasArn': 'arn:aws:amplifygen3:::alias/leader'}}
_REDIRECT_ROUTING = {
    'redirect': {'TargetUrl': 'https://www.acme.com', 'StatusCode': 'HTTP_301'}
}


class TestCreateDomainAssociation(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            return_value={
                'DomainName': 'www.acme.com',
                'DomainStatus': 'CREATING',
            }
        )
        result = client.create_domain_association(
            'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
        )
        self.assertEqual(result['DomainStatus'], 'CREATING')

    def test_passes_alias_routing_and_dns_type(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(return_value={})
        client.create_domain_association(
            'proj', 'www.acme.com', _ALIAS_ROUTING, 'MANUAL'
        )
        kwargs = client._client.create_domain_association.call_args.kwargs
        self.assertEqual(kwargs['AppName'], 'proj')
        self.assertEqual(kwargs['DomainName'], 'www.acme.com')
        self.assertEqual(kwargs['Routing'], _ALIAS_ROUTING)
        self.assertEqual(kwargs['DnsManagementType'], 'MANUAL')

    def test_passes_redirect_routing_union(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(return_value={})
        client.create_domain_association(
            'proj', 'acme.com', _REDIRECT_ROUTING, 'ROUTE_53'
        )
        kwargs = client._client.create_domain_association.call_args.kwargs
        self.assertEqual(kwargs['Routing'], _REDIRECT_ROUTING)

    def test_certificate_settings_is_not_a_wire_member(self):
        # CUSTOM certificate support was deferred past GA, so the model
        # dropped CertificateSettings from both domain-association
        # requests. Asserting on the shape rather than on the wrapper
        # keeps this honest if the member ever returns.
        service_model = ServiceModel(
            create_loader().load_service_model(
                SERVICE_NAME, 'service-2', '2025-09-18'
            ),
            SERVICE_NAME,
        )
        for operation in (
            'CreateDomainAssociation',
            'UpdateDomainAssociation',
        ):
            with self.subTest(operation=operation):
                members = service_model.operation_model(
                    operation
                ).input_shape.members
                self.assertNotIn('CertificateSettings', members)

    def test_omits_certificate_settings_when_not_provided(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(return_value={})
        client.create_domain_association(
            'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
        )
        kwargs = client._client.create_domain_association.call_args.kwargs
        self.assertNotIn('CertificateSettings', kwargs)

    def test_domain_already_exists_passes_service_wording_through(self):
        """The service says which app holds it, and how to fix it."""
        service_message = (
            "Domain 'www.acme.com' is already associated with app "
            "'proj'. Remove the existing association before creating a "
            'new one.'
        )
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error(
                'DomainAlreadyExistsException', service_message, 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.create_domain_association(
                'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )
        self.assertIn(service_message, str(ctx.exception))

    def test_domain_conflict_passes_service_wording_through(self):
        """A different condition: claimed by another app entirely."""
        service_message = (
            "Domain 'www.acme.com' is already associated with another "
            'app in this region. Remove the existing association, '
            'then retry.'
        )
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error(
                'DomainConflictException', service_message, 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.create_domain_association(
                'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )
        self.assertIn(service_message, str(ctx.exception))

    def test_limit_exceeded_maps_limit_message(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error('LimitExceededException', 'limit', 400)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_domain_association(
                'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )
        self.assertEqual(
            str(ctx.exception),
            "App 'proj' has reached the custom-domain limit: limit",
        )

    def test_service_quota_exceeded_maps_limit_message(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error(
                'ServiceQuotaExceededException', 'quota', 402
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_domain_association(
                'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )
        self.assertEqual(
            str(ctx.exception),
            "App 'proj' has reached the custom-domain limit: quota",
        )

    def test_limit_message_does_not_hardcode_the_quota_value(self):
        # The limit is account/region specific, so the number must come
        # from the service rather than being baked into the CLI.
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error(
                'ServiceQuotaExceededException',
                'cannot exceed 75 domains',
                402,
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_domain_association(
                'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )
        message = str(ctx.exception)
        self.assertIn('cannot exceed 75 domains', message)
        self.assertNotIn('(50)', message)

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error(
                'BadRequestException', 'wildcard not supported', 400
            )
        )
        with self.assertRaises(ValidationError) as ctx:
            client.create_domain_association(
                'proj', '*.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )
        self.assertEqual(str(ctx.exception), 'wildcard not supported')

    def test_app_not_found_maps_message(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.create_domain_association(
                'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )

    def test_too_many_requests_maps_throttle_message(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error(
                'TooManyRequestsException', 'slow down', 429
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_domain_association(
                'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )
        self.assertIsInstance(ctx.exception, AmplifyThrottledError)
        self.assertIn('slow down', str(ctx.exception))

    def test_access_denied_maps_auth_message(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_domain_association(
                'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_internal_failure_maps_internal_message(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error('InternalFailureException', 'boom', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_domain_association(
                'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )
        self.assertIsInstance(ctx.exception, AmplifyServiceError)
        self.assertTrue(ctx.exception.retryable)

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.create_domain_association = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_domain_association(
                'proj', 'www.acme.com', _ALIAS_ROUTING, 'ROUTE_53'
            )
        # The service message reaches the caller verbatim: this layer
        # does not prepend the operation name (the leaf or the
        # invoked command already identifies it).
        self.assertEqual(str(ctx.exception), 'huh')
        self.assertNotIn('Failed to', str(ctx.exception))


class TestGetDomainAssociation(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        response = {
            'DomainName': 'www.acme.com',
            'DomainStatus': 'ACTIVE',
            'Routing': _ALIAS_ROUTING,
            'DnsRecords': [{'Type': 'CNAME', 'Name': 'x', 'Value': 'y'}],
        }
        client._client.get_domain_association = MagicMock(
            return_value=response
        )
        result = client.get_domain_association('proj', 'www.acme.com')
        self.assertEqual(result, response)

    def test_passes_path_params(self):
        client, _ = _make_client()
        client._client.get_domain_association = MagicMock(return_value={})
        client.get_domain_association('proj', 'www.acme.com')
        client._client.get_domain_association.assert_called_once_with(
            AppName='proj', DomainName='www.acme.com'
        )

    def test_not_found_maps_message(self):
        client, _ = _make_client()
        client._client.get_domain_association = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.get_domain_association('proj', 'www.acme.com')

    def test_access_denied_maps_auth_message(self):
        client, _ = _make_client()
        client._client.get_domain_association = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_domain_association('proj', 'www.acme.com')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.get_domain_association = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.get_domain_association('proj', 'www.acme.com')
        self.assertEqual(str(ctx.exception), 'bad')

    def test_too_many_requests_maps_throttle_message(self):
        client, _ = _make_client()
        client._client.get_domain_association = MagicMock(
            side_effect=_client_error(
                'TooManyRequestsException', 'slow down', 429
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_domain_association('proj', 'www.acme.com')
        self.assertIsInstance(ctx.exception, AmplifyThrottledError)
        self.assertIn('slow down', str(ctx.exception))

    def test_internal_failure_maps_internal_message(self):
        client, _ = _make_client()
        client._client.get_domain_association = MagicMock(
            side_effect=_client_error('InternalFailureException', 'boom', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_domain_association('proj', 'www.acme.com')
        self.assertIsInstance(ctx.exception, AmplifyServiceError)
        self.assertTrue(ctx.exception.retryable)

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.get_domain_association = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_domain_association('proj', 'www.acme.com')
        self.assertIn('Failed to get domain association', str(ctx.exception))


class TestUpdateDomainAssociation(unittest.TestCase):
    def test_sends_only_routing_field(self):
        client, _ = _make_client()
        client._client.update_domain_association = MagicMock(return_value={})
        client.update_domain_association(
            'proj', 'www.acme.com', routing=_ALIAS_ROUTING
        )
        kwargs = client._client.update_domain_association.call_args.kwargs
        self.assertEqual(kwargs['Routing'], _ALIAS_ROUTING)
        self.assertNotIn('DnsManagementType', kwargs)
        self.assertNotIn('CertificateSettings', kwargs)

    def test_sends_all_fields(self):
        client, _ = _make_client()
        client._client.update_domain_association = MagicMock(return_value={})
        client.update_domain_association(
            'proj',
            'www.acme.com',
            routing=_REDIRECT_ROUTING,
            dns_management_type='MANUAL',
        )
        kwargs = client._client.update_domain_association.call_args.kwargs
        self.assertEqual(kwargs['Routing'], _REDIRECT_ROUTING)
        self.assertEqual(kwargs['DnsManagementType'], 'MANUAL')

    def test_no_fields_raises_locally_without_call(self):
        client, _ = _make_client()
        client._client.update_domain_association = MagicMock(return_value={})
        with self.assertRaises(AmplifyError) as ctx:
            client.update_domain_association('proj', 'www.acme.com')
        self.assertIn('no fields to update', str(ctx.exception))
        client._client.update_domain_association.assert_not_called()

    def test_not_found_maps_message(self):
        client, _ = _make_client()
        client._client.update_domain_association = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.update_domain_association(
                'proj', 'www.acme.com', dns_management_type='MANUAL'
            )

    def test_conflict_prefixes_service_message(self):
        client, _ = _make_client()
        client._client.update_domain_association = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'still creating', 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.update_domain_association(
                'proj', 'www.acme.com', dns_management_type='MANUAL'
            )

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.update_domain_association = MagicMock(
            side_effect=_client_error('ValidationException', 'nope', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.update_domain_association(
                'proj', 'www.acme.com', dns_management_type='MANUAL'
            )
        self.assertEqual(str(ctx.exception), 'nope')

    def test_access_denied_maps_auth_message(self):
        client, _ = _make_client()
        client._client.update_domain_association = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_domain_association(
                'proj', 'www.acme.com', dns_management_type='MANUAL'
            )
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_too_many_requests_maps_throttle_message(self):
        client, _ = _make_client()
        client._client.update_domain_association = MagicMock(
            side_effect=_client_error(
                'TooManyRequestsException', 'slow down', 429
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_domain_association(
                'proj', 'www.acme.com', dns_management_type='MANUAL'
            )
        self.assertIsInstance(ctx.exception, AmplifyThrottledError)
        self.assertIn('slow down', str(ctx.exception))

    def test_internal_failure_maps_internal_message(self):
        client, _ = _make_client()
        client._client.update_domain_association = MagicMock(
            side_effect=_client_error('InternalFailureException', 'boom', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_domain_association(
                'proj', 'www.acme.com', dns_management_type='MANUAL'
            )
        self.assertIsInstance(ctx.exception, AmplifyServiceError)
        self.assertTrue(ctx.exception.retryable)

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.update_domain_association = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_domain_association(
                'proj', 'www.acme.com', dns_management_type='MANUAL'
            )
        # The service message reaches the caller verbatim: this layer
        # does not prepend the operation name (the leaf or the
        # invoked command already identifies it).
        self.assertEqual(str(ctx.exception), 'huh')
        self.assertNotIn('Failed to', str(ctx.exception))


class TestDeleteDomainAssociation(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.delete_domain_association = MagicMock(
            return_value={'DomainStatus': 'DELETING'}
        )
        result = client.delete_domain_association('proj', 'www.acme.com')
        self.assertEqual(result, {'DomainStatus': 'DELETING'})

    def test_passes_path_params(self):
        client, _ = _make_client()
        client._client.delete_domain_association = MagicMock(return_value={})
        client.delete_domain_association('proj', 'www.acme.com')
        client._client.delete_domain_association.assert_called_once_with(
            AppName='proj', DomainName='www.acme.com'
        )

    def test_not_found_maps_message(self):
        client, _ = _make_client()
        client._client.delete_domain_association = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.delete_domain_association('proj', 'www.acme.com')

    def test_conflict_prefixes_service_message(self):
        client, _ = _make_client()
        client._client.delete_domain_association = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'in use', 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.delete_domain_association('proj', 'www.acme.com')

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.delete_domain_association = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.delete_domain_association('proj', 'www.acme.com')
        self.assertEqual(str(ctx.exception), 'bad')

    def test_access_denied_maps_auth_message(self):
        client, _ = _make_client()
        client._client.delete_domain_association = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_domain_association('proj', 'www.acme.com')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_too_many_requests_maps_throttle_message(self):
        client, _ = _make_client()
        client._client.delete_domain_association = MagicMock(
            side_effect=_client_error(
                'TooManyRequestsException', 'slow down', 429
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_domain_association('proj', 'www.acme.com')
        self.assertIsInstance(ctx.exception, AmplifyThrottledError)
        self.assertIn('slow down', str(ctx.exception))

    def test_internal_failure_maps_internal_message(self):
        client, _ = _make_client()
        client._client.delete_domain_association = MagicMock(
            side_effect=_client_error('InternalFailureException', 'boom', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_domain_association('proj', 'www.acme.com')
        self.assertIsInstance(ctx.exception, AmplifyServiceError)
        self.assertTrue(ctx.exception.retryable)

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.delete_domain_association = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_domain_association('proj', 'www.acme.com')
        self.assertIn(
            'Failed to delete domain association', str(ctx.exception)
        )


class TestListDomainAssociations(unittest.TestCase):
    def test_returns_all_on_single_page(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_app = MagicMock(
            return_value={
                'DomainAssociations': [
                    {'DomainName': 'www.acme.com'},
                    {'DomainName': 'acme.com'},
                ]
            }
        )
        result = client.list_domain_associations('proj')
        self.assertEqual(
            result,
            [{'DomainName': 'www.acme.com'}, {'DomainName': 'acme.com'}],
        )
        self.assertEqual(
            client._client.list_domain_associations_for_app.call_count, 1
        )

    def test_concatenates_multiple_pages_in_order(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_app = MagicMock(
            side_effect=[
                {
                    'DomainAssociations': [{'DomainName': 'a.acme.com'}],
                    'NextToken': 'tok',
                },
                {'DomainAssociations': [{'DomainName': 'b.acme.com'}]},
            ]
        )
        result = client.list_domain_associations('proj')
        self.assertEqual(
            result,
            [{'DomainName': 'a.acme.com'}, {'DomainName': 'b.acme.com'}],
        )
        self.assertEqual(
            client._client.list_domain_associations_for_app.call_count, 2
        )
        first_call, second_call = (
            client._client.list_domain_associations_for_app.call_args_list
        )
        self.assertEqual(first_call.kwargs['AppName'], 'proj')
        self.assertNotIn('NextToken', first_call.kwargs)
        self.assertEqual(second_call.kwargs['AppName'], 'proj')
        self.assertEqual(second_call.kwargs['NextToken'], 'tok')

    def test_empty_app_returns_empty_list(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_app = MagicMock(
            return_value={'DomainAssociations': []}
        )
        result = client.list_domain_associations('proj')
        self.assertEqual(result, [])

    def test_not_found_maps_app_message(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_app = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.list_domain_associations('proj')

    def test_too_many_requests_maps_throttle_message(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_app = MagicMock(
            side_effect=_client_error(
                'TooManyRequestsException', 'slow down', 429
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_domain_associations('proj')
        self.assertIsInstance(ctx.exception, AmplifyThrottledError)
        self.assertIn('slow down', str(ctx.exception))

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_app = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.list_domain_associations('proj')
        self.assertEqual(str(ctx.exception), 'bad')

    def test_access_denied_maps_auth_message(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_app = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_domain_associations('proj')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_internal_failure_maps_internal_message(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_app = MagicMock(
            side_effect=_client_error('InternalFailureException', 'boom', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_domain_associations('proj')
        self.assertIsInstance(ctx.exception, AmplifyServiceError)
        self.assertTrue(ctx.exception.retryable)

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_app = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_domain_associations('proj')
        self.assertIn('Failed to list domain associations', str(ctx.exception))


class TestListDomainAssociationsForAccount(unittest.TestCase):
    def test_returns_all_on_single_page(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_account = MagicMock(
            return_value={
                'DomainAssociations': [
                    {'DomainName': 'www.acme.com', 'AppName': 'proj-a'},
                    {'DomainName': 'shop.acme.com', 'AppName': 'proj-b'},
                ]
            }
        )
        result = client.list_domain_associations_for_account()
        self.assertEqual(
            result,
            [
                {'DomainName': 'www.acme.com', 'AppName': 'proj-a'},
                {'DomainName': 'shop.acme.com', 'AppName': 'proj-b'},
            ],
        )
        self.assertEqual(
            client._client.list_domain_associations_for_account.call_count, 1
        )
        first_call = (
            client._client.list_domain_associations_for_account.call_args_list[
                0
            ]
        )
        self.assertNotIn('NextToken', first_call.kwargs)

    def test_retains_app_name_attribution(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_account = MagicMock(
            return_value={
                'DomainAssociations': [
                    {'DomainName': 'www.acme.com', 'AppName': 'proj-a'},
                ]
            }
        )
        result = client.list_domain_associations_for_account()
        self.assertEqual(result[0]['AppName'], 'proj-a')

    def test_concatenates_multiple_pages_in_order(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_account = MagicMock(
            side_effect=[
                {
                    'DomainAssociations': [
                        {'DomainName': 'a.acme.com', 'AppName': 'p1'},
                    ],
                    'NextToken': 'tok',
                },
                {
                    'DomainAssociations': [
                        {'DomainName': 'b.acme.com', 'AppName': 'p2'},
                    ]
                },
            ]
        )
        result = client.list_domain_associations_for_account()
        self.assertEqual(
            result,
            [
                {'DomainName': 'a.acme.com', 'AppName': 'p1'},
                {'DomainName': 'b.acme.com', 'AppName': 'p2'},
            ],
        )
        self.assertEqual(
            client._client.list_domain_associations_for_account.call_count, 2
        )
        first_call, second_call = (
            client._client.list_domain_associations_for_account.call_args_list
        )
        self.assertNotIn('NextToken', first_call.kwargs)
        self.assertEqual(second_call.kwargs['NextToken'], 'tok')

    def test_empty_account_returns_empty_list(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_account = MagicMock(
            return_value={'DomainAssociations': []}
        )
        result = client.list_domain_associations_for_account()
        self.assertEqual(result, [])

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_account = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.list_domain_associations_for_account()
        self.assertEqual(str(ctx.exception), 'bad')

    def test_access_denied_maps_auth_message(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_account = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_domain_associations_for_account()
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_too_many_requests_maps_throttle_message(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_account = MagicMock(
            side_effect=_client_error(
                'TooManyRequestsException', 'slow down', 429
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_domain_associations_for_account()
        self.assertIsInstance(ctx.exception, AmplifyThrottledError)
        self.assertIn('slow down', str(ctx.exception))

    def test_internal_failure_maps_internal_message(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_account = MagicMock(
            side_effect=_client_error('InternalFailureException', 'boom', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_domain_associations_for_account()
        self.assertIsInstance(ctx.exception, AmplifyServiceError)
        self.assertTrue(ctx.exception.retryable)

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.list_domain_associations_for_account = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_domain_associations_for_account()
        self.assertIn(
            'Failed to list domain associations for account',
            str(ctx.exception),
        )


# ------------------------------------------------------------------
# PutIdentityProviderConfig
# ------------------------------------------------------------------


_OIDC_CONFIG = {
    'IssuerUrl': 'https://issuer.example.com',
    'ClientId': 'client-id',
    'ClientSecret': 'secret',
}


class TestPutIdentityProviderConfig(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.put_identity_provider_config = MagicMock(
            return_value={'Status': 'ACTIVE'}
        )
        result = client.put_identity_provider_config(
            'proj', 'my-idp', 'oidc', _OIDC_CONFIG
        )
        self.assertEqual(result, {'Status': 'ACTIVE'})

    def test_builds_oidc_union_variant(self):
        client, _ = _make_client()
        client._client.put_identity_provider_config = MagicMock(
            return_value={}
        )
        client.put_identity_provider_config(
            'proj', 'my-idp', 'oidc', _OIDC_CONFIG, client_token='tok'
        )
        client._client.put_identity_provider_config.assert_called_once_with(
            AppName='proj',
            IdentityProviderName='my-idp',
            IdentityProviderConfig={'Oidc': _OIDC_CONFIG},
            ClientToken='tok',
        )

    def test_builds_idc_union_variant(self):
        client, _ = _make_client()
        client._client.put_identity_provider_config = MagicMock(
            return_value={}
        )
        idc = {'InstanceArn': 'arn:idc', 'GroupId': 'g-1'}
        client.put_identity_provider_config('proj', 'my-idp', 'idc', idc)
        client._client.put_identity_provider_config.assert_called_once_with(
            AppName='proj',
            IdentityProviderName='my-idp',
            IdentityProviderConfig={'IamIdentityCenter': idc},
        )

    def test_normalizes_uppercase_type(self):
        client, _ = _make_client()
        client._client.put_identity_provider_config = MagicMock(
            return_value={}
        )
        client.put_identity_provider_config(
            'proj', 'my-idp', 'OIDC', _OIDC_CONFIG
        )
        client._client.put_identity_provider_config.assert_called_once_with(
            AppName='proj',
            IdentityProviderName='my-idp',
            IdentityProviderConfig={'Oidc': _OIDC_CONFIG},
        )

    def test_rejects_unsupported_type_without_calling_client(self):
        client, _ = _make_client()
        client._client.put_identity_provider_config = MagicMock()
        with self.assertRaises(AmplifyError) as ctx:
            client.put_identity_provider_config('proj', 'my-idp', 'saml', {})
        self.assertIn("Unsupported identity provider type", str(ctx.exception))
        client._client.put_identity_provider_config.assert_not_called()

    def test_conflict_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.put_identity_provider_config = MagicMock(
            side_effect=_client_error('ResourceConflictException', 'conf', 409)
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.put_identity_provider_config(
                'proj', 'my-idp', 'oidc', _OIDC_CONFIG
            )

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.put_identity_provider_config = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'no proj', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.put_identity_provider_config(
                'proj', 'my-idp', 'oidc', _OIDC_CONFIG
            )

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.put_identity_provider_config = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.put_identity_provider_config(
                'proj', 'my-idp', 'oidc', _OIDC_CONFIG
            )
        self.assertEqual(str(ctx.exception), 'bad')

    def test_auth_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.put_identity_provider_config = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.put_identity_provider_config(
                'proj', 'my-idp', 'oidc', _OIDC_CONFIG
            )
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.put_identity_provider_config = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.put_identity_provider_config(
                'proj', 'my-idp', 'oidc', _OIDC_CONFIG
            )
        self.assertIn(
            'Failed to set identity provider config', str(ctx.exception)
        )


# ------------------------------------------------------------------
# GetIdentityProviderConfig
# ------------------------------------------------------------------


class TestGetIdentityProviderConfig(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.get_identity_provider_config = MagicMock(
            return_value={'Status': 'ACTIVE'}
        )
        result = client.get_identity_provider_config('proj')
        self.assertEqual(result, {'Status': 'ACTIVE'})

    def test_passes_app_name(self):
        client, _ = _make_client()
        client._client.get_identity_provider_config = MagicMock(
            return_value={}
        )
        client.get_identity_provider_config('proj')
        client._client.get_identity_provider_config.assert_called_once_with(
            AppName='proj'
        )

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.get_identity_provider_config = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException',
                "No identity provider configured for app 'proj'. "
                'Call PutIdentityProviderConfig first.',
                404,
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.get_identity_provider_config('proj')
        # Passed through, so the service's next step is not dropped.
        self.assertIn('Call PutIdentityProviderConfig', str(ctx.exception))

    def test_auth_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.get_identity_provider_config = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_identity_provider_config('proj')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_internal_failure_maps_internal_message(self):
        client, _ = _make_client()
        client._client.get_identity_provider_config = MagicMock(
            side_effect=_client_error('InternalFailureException', 'boom', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_identity_provider_config('proj')
        self.assertIsInstance(ctx.exception, AmplifyServiceError)
        self.assertTrue(ctx.exception.retryable)

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.get_identity_provider_config = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_identity_provider_config('proj')
        self.assertIn(
            'Failed to get identity provider config', str(ctx.exception)
        )


# ------------------------------------------------------------------
# DeleteIdentityProviderConfig
# ------------------------------------------------------------------


class TestDeleteIdentityProviderConfig(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.delete_identity_provider_config = MagicMock(
            return_value={}
        )
        result = client.delete_identity_provider_config('proj')
        self.assertEqual(result, {})
        client._client.delete_identity_provider_config.assert_called_once_with(
            AppName='proj'
        )

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.delete_identity_provider_config = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException',
                "No identity provider configured for app 'proj'. "
                'Call PutIdentityProviderConfig first.',
                404,
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.delete_identity_provider_config('proj')
        self.assertIn('Call PutIdentityProviderConfig', str(ctx.exception))

    def test_conflict_explains_disable_first(self):
        client, _ = _make_client()
        client._client.delete_identity_provider_config = MagicMock(
            side_effect=_client_error('ResourceConflictException', 'c', 409)
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.delete_identity_provider_config('proj')

    def test_auth_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.delete_identity_provider_config = MagicMock(
            side_effect=_client_error('UnauthorizedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_identity_provider_config('proj')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.delete_identity_provider_config = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_identity_provider_config('proj')
        self.assertIn(
            'Failed to delete identity provider config', str(ctx.exception)
        )


# ------------------------------------------------------------------
# EnableAccessControl
# ------------------------------------------------------------------


class TestEnableAccessControl(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.enable_access_control = MagicMock(
            return_value={'Status': 'ENABLING'}
        )
        result = client.enable_access_control('proj', 'Preview')
        self.assertEqual(result, {'Status': 'ENABLING'})

    def test_only_required_params_sent_by_default(self):
        client, _ = _make_client()
        client._client.enable_access_control = MagicMock(return_value={})
        client.enable_access_control('proj', 'Preview')
        client._client.enable_access_control.assert_called_once_with(
            AppName='proj', EnvironmentName='Preview'
        )

    def test_optional_params_forwarded(self):
        client, _ = _make_client()
        client._client.enable_access_control = MagicMock(return_value={})
        conditions = [
            {'Key': 'email', 'Operator': 'CONTAINS', 'Value': '@amazon.com'}
        ]
        client.enable_access_control(
            'proj',
            'Preview',
            scope='ALL_DEPLOYMENTS',
            rule='USER_CLAIMS',
            rule_conditions=conditions,
            client_token='tok',
        )
        client._client.enable_access_control.assert_called_once_with(
            AppName='proj',
            EnvironmentName='Preview',
            Scope='ALL_DEPLOYMENTS',
            Rule={'UserClaims': conditions},
            ClientToken='tok',
        )

    def test_conflict_surfaces_the_service_reason(self):
        # EnableAccessControl returns a conflict for five distinct
        # reasons, so the reason must come from the service rather than
        # being flattened to "already enabled".
        client, _ = _make_client()
        client._client.enable_access_control = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException',
                'Cannot modify access control while an identity provider '
                "replacement is in progress for app 'proj'.",
                409,
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.enable_access_control('proj', 'Preview')
        message = str(ctx.exception)
        self.assertIn('identity provider replacement', message)
        self.assertNotIn('already enabled', message)

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.enable_access_control = MagicMock(
            side_effect=_client_error('ResourceNotFoundException', 'nope', 404)
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.enable_access_control('proj', 'Preview')

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.enable_access_control = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.enable_access_control('proj', 'Preview')
        self.assertEqual(str(ctx.exception), 'bad')

    def test_auth_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.enable_access_control = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.enable_access_control('proj', 'Preview')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.enable_access_control = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.enable_access_control('proj', 'Preview')
        self.assertIn('Failed to enable access control', str(ctx.exception))


# ------------------------------------------------------------------
# AccessControlRule union <-> flat (rule, conditions)
# ------------------------------------------------------------------


class TestAccessControlRuleUnion(unittest.TestCase):
    """``Rule`` is a tagged union on the wire; the CLI keeps a flat pair."""

    _COND = [{'Key': 'email', 'Operator': 'CONTAINS', 'Value': '@a.com'}]

    def test_build_neither_given_returns_none(self):
        self.assertIsNone(build_access_control_rule(None, None))

    def test_build_empty_conditions_no_rule_returns_none(self):
        # An empty list is treated the same as absent -- never an empty
        # UserClaims union.
        self.assertIsNone(build_access_control_rule(None, []))

    def test_build_any_authenticated_user(self):
        self.assertEqual(
            build_access_control_rule('ANY_AUTHENTICATED_USER', None),
            {'AnyAuthenticatedUser': {}},
        )

    def test_build_user_claims_with_conditions(self):
        self.assertEqual(
            build_access_control_rule('USER_CLAIMS', self._COND),
            {'UserClaims': self._COND},
        )

    def test_build_conditions_without_rule_selects_user_claims(self):
        self.assertEqual(
            build_access_control_rule(None, self._COND),
            {'UserClaims': self._COND},
        )

    def test_build_user_claims_without_conditions_raises(self):
        # UserClaims must carry at least one condition; refuse an empty
        # list rather than send a rule that admits no one.
        with self.assertRaises(ValidationError):
            build_access_control_rule('USER_CLAIMS', None)
        with self.assertRaises(ValidationError):
            build_access_control_rule('USER_CLAIMS', [])

    def test_build_unknown_rule_raises(self):
        with self.assertRaises(ValidationError):
            build_access_control_rule('BOGUS', None)

    def test_build_conditions_with_any_authenticated_user_raises(self):
        # AnyAuthenticatedUser cannot carry conditions; refuse rather than
        # silently drop them.
        with self.assertRaises(ValidationError) as ctx:
            build_access_control_rule('ANY_AUTHENTICATED_USER', self._COND)
        self.assertIn('USER_CLAIMS', str(ctx.exception))

    def test_split_any_authenticated_user(self):
        self.assertEqual(
            split_access_control_rule({'AnyAuthenticatedUser': {}}),
            ('ANY_AUTHENTICATED_USER', None),
        )

    def test_split_user_claims(self):
        self.assertEqual(
            split_access_control_rule({'UserClaims': self._COND}),
            ('USER_CLAIMS', self._COND),
        )

    def test_split_unknown_member_passes_through(self):
        self.assertEqual(
            split_access_control_rule({'FutureRule': {}}),
            ('FutureRule', None),
        )

    def test_split_absent_or_non_union(self):
        self.assertEqual(split_access_control_rule(None), (None, None))
        self.assertEqual(
            split_access_control_rule('ANY_AUTHENTICATED_USER'), (None, None)
        )


# ------------------------------------------------------------------
# GetAccessControl
# ------------------------------------------------------------------


class TestGetAccessControl(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.get_access_control = MagicMock(
            return_value={'Status': 'ENABLED'}
        )
        result = client.get_access_control('proj', 'Preview')
        self.assertEqual(result, {'Status': 'ENABLED'})
        client._client.get_access_control.assert_called_once_with(
            AppName='proj', EnvironmentName='Preview'
        )

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.get_access_control = MagicMock(
            side_effect=_client_error('ResourceNotFoundException', 'nope', 404)
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.get_access_control('proj', 'Preview')

    def test_auth_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.get_access_control = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_access_control('proj', 'Preview')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_internal_failure_maps_internal_message(self):
        client, _ = _make_client()
        client._client.get_access_control = MagicMock(
            side_effect=_client_error('InternalFailureException', 'boom', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_access_control('proj', 'Preview')
        self.assertIsInstance(ctx.exception, AmplifyServiceError)
        self.assertTrue(ctx.exception.retryable)

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.get_access_control = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_access_control('proj', 'Preview')
        self.assertIn('Failed to get access control', str(ctx.exception))


# ------------------------------------------------------------------
# UpdateAccessControl
# ------------------------------------------------------------------


class TestUpdateAccessControl(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.update_access_control = MagicMock(
            return_value={'Status': 'UPDATING'}
        )
        result = client.update_access_control(
            'proj', 'Preview', scope='ALL_DEPLOYMENTS'
        )
        self.assertEqual(result, {'Status': 'UPDATING'})

    def test_only_changed_fields_sent(self):
        client, _ = _make_client()
        client._client.update_access_control = MagicMock(return_value={})
        client.update_access_control(
            'proj', 'Preview', scope='NON_ACTIVE_DEPLOYMENTS'
        )
        client._client.update_access_control.assert_called_once_with(
            AppName='proj',
            EnvironmentName='Preview',
            Scope='NON_ACTIVE_DEPLOYMENTS',
        )

    def test_rule_conditions_alone_sent_as_user_claims_union(self):
        # `edit --rule-conditions` without `--rule`: conditions can only
        # travel inside the UserClaims variant; no RuleConditions field.
        conditions = [
            {'Key': 'email', 'Operator': 'CONTAINS', 'Value': '@a.com'}
        ]
        client, _ = _make_client()
        client._client.update_access_control = MagicMock(return_value={})
        client.update_access_control(
            'proj', 'Preview', rule_conditions=conditions
        )
        client._client.update_access_control.assert_called_once_with(
            AppName='proj',
            EnvironmentName='Preview',
            Rule={'UserClaims': conditions},
        )

    def test_no_update_fields_raises_without_calling_client(self):
        client, _ = _make_client()
        client._client.update_access_control = MagicMock()
        with self.assertRaises(AmplifyError) as ctx:
            client.update_access_control('proj', 'Preview')
        self.assertIn('no fields to update', str(ctx.exception))
        client._client.update_access_control.assert_not_called()

    def test_client_token_alone_is_not_an_update(self):
        client, _ = _make_client()
        client._client.update_access_control = MagicMock()
        with self.assertRaises(AmplifyError):
            client.update_access_control('proj', 'Preview', client_token='tok')
        client._client.update_access_control.assert_not_called()

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.update_access_control = MagicMock(
            side_effect=_client_error('ResourceNotFoundException', 'nope', 404)
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.update_access_control(
                'proj', 'Preview', scope='ALL_DEPLOYMENTS'
            )

    def test_conflict_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.update_access_control = MagicMock(
            side_effect=_client_error('ResourceConflictException', 'c', 409)
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.update_access_control(
                'proj', 'Preview', scope='ALL_DEPLOYMENTS'
            )

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.update_access_control = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.update_access_control('proj', 'Preview', scope='ALL')
        self.assertEqual(str(ctx.exception), 'bad')

    def test_auth_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.update_access_control = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_access_control('proj', 'Preview', scope='ALL')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.update_access_control = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_access_control('proj', 'Preview', scope='ALL')
        # The service message reaches the caller verbatim: this layer
        # does not prepend the operation name (the leaf or the
        # invoked command already identifies it).
        self.assertEqual(str(ctx.exception), 'huh')
        self.assertNotIn('Failed to', str(ctx.exception))


# ------------------------------------------------------------------
# DisableAccessControl
# ------------------------------------------------------------------


class TestDisableAccessControl(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.disable_access_control = MagicMock(return_value={})
        result = client.disable_access_control('proj', 'Preview')
        self.assertEqual(result, {})
        client._client.disable_access_control.assert_called_once_with(
            AppName='proj', EnvironmentName='Preview'
        )

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.disable_access_control = MagicMock(
            side_effect=_client_error('ResourceNotFoundException', 'nope', 404)
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.disable_access_control('proj', 'Preview')

    def test_conflict_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.disable_access_control = MagicMock(
            side_effect=_client_error('ResourceConflictException', 'busy', 409)
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.disable_access_control('proj', 'Preview')

    def test_auth_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.disable_access_control = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.disable_access_control('proj', 'Preview')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.disable_access_control = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.disable_access_control('proj', 'Preview')
        # The service message reaches the caller verbatim: this layer
        # does not prepend the operation name (the leaf or the
        # invoked command already identifies it).
        self.assertEqual(str(ctx.exception), 'huh')
        self.assertNotIn('Failed to', str(ctx.exception))


# ------------------------------------------------------------------
# ListAccessControls
# ------------------------------------------------------------------


class TestListAccessControls(unittest.TestCase):
    def test_returns_flat_list_single_page(self):
        client, _ = _make_client()
        client._client.list_access_controls = MagicMock(
            return_value={'AccessControls': [{'EnvironmentName': 'Preview'}]}
        )
        result = client.list_access_controls('proj')
        self.assertEqual(result, [{'EnvironmentName': 'Preview'}])

    def test_auto_paginates_across_pages(self):
        client, _ = _make_client()
        client._client.list_access_controls = MagicMock(
            side_effect=[
                {
                    'AccessControls': [{'EnvironmentName': 'a'}],
                    'NextToken': 'tok',
                },
                {'AccessControls': [{'EnvironmentName': 'b'}]},
            ]
        )
        result = client.list_access_controls('proj')
        self.assertEqual(
            result,
            [{'EnvironmentName': 'a'}, {'EnvironmentName': 'b'}],
        )
        self.assertEqual(client._client.list_access_controls.call_count, 2)
        second_call = client._client.list_access_controls.call_args_list[1]
        self.assertEqual(second_call.kwargs['NextToken'], 'tok')

    def test_max_results_forwarded(self):
        client, _ = _make_client()
        client._client.list_access_controls = MagicMock(
            return_value={'AccessControls': []}
        )
        client.list_access_controls('proj', max_results=25)
        client._client.list_access_controls.assert_called_once_with(
            AppName='proj', MaxResults=25
        )

    def test_empty_result(self):
        client, _ = _make_client()
        client._client.list_access_controls = MagicMock(
            return_value={'AccessControls': []}
        )
        self.assertEqual(client.list_access_controls('proj'), [])

    def test_not_found_raises_resource_not_found(self):
        client, _ = _make_client()
        client._client.list_access_controls = MagicMock(
            side_effect=_client_error('ResourceNotFoundException', 'nope', 404)
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.list_access_controls('proj')

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.list_access_controls = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.list_access_controls('proj')
        self.assertEqual(str(ctx.exception), 'bad')

    def test_auth_error_raises_amplify_error(self):
        client, _ = _make_client()
        client._client.list_access_controls = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_access_controls('proj')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.list_access_controls = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_access_controls('proj')
        self.assertIn('Failed to list access controls', str(ctx.exception))


class TestAssociateWebACL(unittest.TestCase):
    _ACL = 'arn:aws:wafv2:us-east-1:123456789012:regional/webacl/My/abc'
    _APP_ARN = 'arn:aws:amplifygen3:us-east-1:123456789012:app/p'

    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.associate_web_acl = MagicMock(return_value={})
        result = client.associate_web_acl(self._APP_ARN, self._ACL)
        self.assertEqual(result, {})

    def test_passes_web_acl_and_resource_arn(self):
        client, _ = _make_client()
        client._client.associate_web_acl = MagicMock(return_value={})
        client.associate_web_acl(self._APP_ARN, self._ACL)
        # WAF spells the member WebACLArn. Asserting the exact spelling
        # keeps the call matching the wafv2 model, which botocore checks
        # requests against.
        client._client.associate_web_acl.assert_called_once_with(
            WebACLArn=self._ACL,
            ResourceArn=self._APP_ARN,
        )

    def test_goes_to_wafv2_client_not_the_service(self):
        """The association must be sent to AWS WAF, not amplifygen3.

        ``_make_client`` hands ``AmplifyApiClient`` a ``MagicMock``
        session, whose ``create_client`` returns the same mock for every
        call -- so stubbing an operation on ``_client`` also stubs it on
        ``_waf_client`` and the call-forwarding assertions above cannot
        tell the two apart. This checks the client construction instead,
        which is where the two differ.
        """
        client, session = _make_client()
        client._client.associate_web_acl = MagicMock(return_value={})
        client.associate_web_acl(self._APP_ARN, self._ACL)
        waf_calls = [
            call
            for call in session.create_client.call_args_list
            if call.args and call.args[0] == 'wafv2'
        ]
        self.assertEqual(len(waf_calls), 1)
        self.assertEqual(waf_calls[0].kwargs['region_name'], WAF_REGION)

    def test_waf_client_is_built_once_and_reused(self):
        client, session = _make_client()
        client._client.associate_web_acl = MagicMock(return_value={})
        client.associate_web_acl(self._APP_ARN, self._ACL)
        client.associate_web_acl(self._APP_ARN, self._ACL)
        waf_calls = [
            call
            for call in session.create_client.call_args_list
            if call.args and call.args[0] == 'wafv2'
        ]
        self.assertEqual(len(waf_calls), 1)

    def test_waf_client_not_built_until_a_firewall_call(self):
        _, session = _make_client()
        self.assertEqual(
            [
                call
                for call in session.create_client.call_args_list
                if call.args and call.args[0] == 'wafv2'
            ],
            [],
        )

    def test_waf_region_is_us_east_1(self):
        # Global (CloudFront) scope is served only from us-east-1; the
        # app region is rejected.
        self.assertEqual(WAF_REGION, 'us-east-1')

    def test_waf_invalid_parameter_is_a_validation_error(self):
        client, _ = _make_client()
        client._client.associate_web_acl = MagicMock(
            side_effect=_client_error(
                'WAFInvalidParameterException', 'bad arn'
            )
        )
        with self.assertRaises(ValidationError) as ctx:
            client.associate_web_acl(self._APP_ARN, self._ACL)
        self.assertIn('bad arn', str(ctx.exception))

    def test_waf_nonexistent_item_is_not_found(self):
        client, _ = _make_client()
        client._client.associate_web_acl = MagicMock(
            side_effect=_client_error(
                'WAFNonexistentItemException', 'no such acl'
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.associate_web_acl(self._APP_ARN, self._ACL)

    def test_waf_limits_exceeded_is_quota_not_validation(self):
        # wafv2 returns HTTP 400 for this, so without an explicit
        # mapping the status fallback would call it a ValidationError
        # and tell the user to fix their input instead of raising a
        # limit.
        client, _ = _make_client()
        client._client.associate_web_acl = MagicMock(
            side_effect=_client_error('WAFLimitsExceededException', 'full')
        )
        with self.assertRaises(AmplifyQuotaExceededError):
            client.associate_web_acl(self._APP_ARN, self._ACL)

    def test_waf_unavailable_entity_is_retryable(self):
        client, _ = _make_client()
        client._client.associate_web_acl = MagicMock(
            side_effect=_client_error(
                'WAFUnavailableEntityException', 'propagating'
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.associate_web_acl(self._APP_ARN, self._ACL)
        self.assertTrue(ctx.exception.retryable)

    def test_bad_request_surfaces_message(self):
        client, _ = _make_client()
        client._client.associate_web_acl = MagicMock(
            side_effect=_client_error('BadRequestException', 'wrong region')
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.associate_web_acl(self._APP_ARN, self._ACL)
        self.assertIn('wrong region', str(ctx.exception))

    def test_not_found_raises(self):
        client, _ = _make_client()
        client._client.associate_web_acl = MagicMock(
            side_effect=_client_error('ResourceNotFoundException', 'nope', 404)
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.associate_web_acl(self._APP_ARN, self._ACL)
        self.assertEqual(str(ctx.exception), 'nope')

    def test_auth_error_raises(self):
        client, _ = _make_client()
        client._client.associate_web_acl = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.associate_web_acl(self._APP_ARN, self._ACL)
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.associate_web_acl = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.associate_web_acl(self._APP_ARN, self._ACL)
        # The service message reaches the caller verbatim: this layer
        # does not prepend the operation name (the leaf or the
        # invoked command already identifies it).
        self.assertEqual(str(ctx.exception), 'huh')
        self.assertNotIn('Failed to', str(ctx.exception))


class TestDisassociateWebACL(unittest.TestCase):
    _APP_ARN = 'arn:aws:amplifygen3:us-east-1:123456789012:app/p'

    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.disassociate_web_acl = MagicMock(
            return_value={'WebAclArn': 'arn:aws:wafv2:...'}
        )
        result = client.disassociate_web_acl(self._APP_ARN)
        self.assertEqual(result, {'WebAclArn': 'arn:aws:wafv2:...'})

    def test_passes_resource_arn(self):
        client, _ = _make_client()
        client._client.disassociate_web_acl = MagicMock(return_value={})
        client.disassociate_web_acl(self._APP_ARN)
        client._client.disassociate_web_acl.assert_called_once_with(
            ResourceArn=self._APP_ARN,
        )

    def test_not_found_raises(self):
        client, _ = _make_client()
        client._client.disassociate_web_acl = MagicMock(
            side_effect=_client_error('ResourceNotFoundException', 'nope', 404)
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.disassociate_web_acl(self._APP_ARN)
        self.assertEqual(str(ctx.exception), 'nope')

    def test_auth_error_raises(self):
        client, _ = _make_client()
        client._client.disassociate_web_acl = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.disassociate_web_acl(self._APP_ARN)
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_unknown_code_falls_back(self):
        client, _ = _make_client()
        client._client.disassociate_web_acl = MagicMock(
            side_effect=_client_error('WeirdException', 'huh', 418)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.disassociate_web_acl(self._APP_ARN)
        # The service message reaches the caller verbatim: this layer
        # does not prepend the operation name (the leaf or the
        # invoked command already identifies it).
        self.assertEqual(str(ctx.exception), 'huh')
        self.assertNotIn('Failed to', str(ctx.exception))


# ------------------------------------------------------------------
# normalize_role_permissions_mode
# ------------------------------------------------------------------


class TestNormalizeApplicationRolePermissionMode(unittest.TestCase):
    """The service enum is SCOPED | FULL."""

    _PINNED_ERROR = '--role-permissions-mode must be SCOPED or FULL.'

    def test_none_passes_through(self):
        self.assertIsNone(normalize_role_permissions_mode(None))

    def test_lowercase_is_uppercased(self):
        self.assertEqual(normalize_role_permissions_mode('full'), 'FULL')
        self.assertEqual(normalize_role_permissions_mode('scoped'), 'SCOPED')

    def test_mixed_case_and_surrounding_whitespace_normalized(self):
        self.assertEqual(
            normalize_role_permissions_mode('  ScOpEd '), 'SCOPED'
        )

    def test_uppercase_passes_through(self):
        self.assertEqual(normalize_role_permissions_mode('FULL'), 'FULL')

    def test_scope_singular_is_rejected(self):
        """'SCOPE' is NOT the enum value -- the model spells it SCOPED."""
        with self.assertRaises(AmplifyError) as ctx:
            normalize_role_permissions_mode('SCOPE')
        self.assertEqual(str(ctx.exception), self._PINNED_ERROR)

    def test_unknown_value_rejected_with_pinned_message(self):
        with self.assertRaises(AmplifyError) as ctx:
            normalize_role_permissions_mode('nope')
        self.assertEqual(str(ctx.exception), self._PINNED_ERROR)

    def test_empty_string_rejected(self):
        with self.assertRaises(AmplifyError) as ctx:
            normalize_role_permissions_mode('   ')
        self.assertEqual(str(ctx.exception), self._PINNED_ERROR)

    def test_rejection_exit_code_is_2(self):
        with self.assertRaises(AmplifyError) as ctx:
            normalize_role_permissions_mode('bogus')
        self.assertEqual(ctx.exception.exit_code, PARAM_VALIDATION_ERROR_RC)

    def test_accepted_modes_match_the_wire_enum(self):
        self.assertEqual(ROLE_PERMISSIONS_MODES, ('SCOPED', 'FULL'))


# ------------------------------------------------------------------
# Network connector operations
# ------------------------------------------------------------------


_SUBNETS = ['subnet-0123456789abcdef0', 'subnet-0123456789abcdef1']
_SGS = ['sg-0123456789abcdef0']
_ROLE_ARN = 'arn:aws:iam::123456789012:role/amplify-connector'
_CONNECTOR_REFERENCE = {
    'EnvironmentName': 'prod',
    'EnvironmentArn': 'arn:aws:amplifygen3:us-west-2:123456789012:environment/prod',
    'AppName': 'my-app',
    'AppArn': 'arn:aws:amplifygen3:us-west-2:123456789012:app/my-app',
    'ConnectionTypes': ['BUILD', 'COMPUTE'],
}


class TestCreateNetworkConnector(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.create_network_connector = MagicMock(
            return_value={
                'NetworkConnectorArn': 'arn:nc',
                'Status': 'CREATING',
                'CreatedAt': 't',
            }
        )
        result = client.create_network_connector(
            'conn',
            _SUBNETS,
            _SGS,
            _ROLE_ARN,
        )
        self.assertEqual(result['Status'], 'CREATING')

    def test_sends_expected_request_body(self):
        client, _ = _make_client()
        client._client.create_network_connector = MagicMock(return_value={})
        client.create_network_connector(
            'conn',
            _SUBNETS,
            _SGS,
            _ROLE_ARN,
        )
        # No VpcId: the subnets identify the VPC, and the field is being
        # removed from CreateNetworkConnector.
        client._client.create_network_connector.assert_called_once_with(
            NetworkConnectorName='conn',
            SubnetIds=_SUBNETS,
            SecurityGroupIds=_SGS,
            NetworkConnectorRoleArn=_ROLE_ARN,
        )

    def test_includes_tags_when_provided(self):
        client, _ = _make_client()
        client._client.create_network_connector = MagicMock(return_value={})
        client.create_network_connector(
            'conn',
            _SUBNETS,
            _SGS,
            _ROLE_ARN,
            tags={'team': 'net'},
        )
        call = client._client.create_network_connector.call_args
        self.assertEqual(call.kwargs['Tags'], {'team': 'net'})

    def test_omits_tags_when_absent(self):
        client, _ = _make_client()
        client._client.create_network_connector = MagicMock(return_value={})
        client.create_network_connector(
            'conn',
            _SUBNETS,
            _SGS,
            _ROLE_ARN,
        )
        call = client._client.create_network_connector.call_args
        self.assertNotIn('Tags', call.kwargs)

    def test_conflict_maps_to_already_exists(self):
        client, _ = _make_client()
        client._client.create_network_connector = MagicMock(
            side_effect=_client_error('ResourceConflictException', 'dup', 409)
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.create_network_connector(
                'conn',
                _SUBNETS,
                _SGS,
                _ROLE_ARN,
            )

    def test_quota_exceeded_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.create_network_connector = MagicMock(
            side_effect=_client_error(
                'ServiceQuotaExceededException', 'over quota', 402
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_network_connector(
                'conn',
                _SUBNETS,
                _SGS,
                _ROLE_ARN,
            )
        self.assertIn('quota', str(ctx.exception))

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.create_network_connector = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad role', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.create_network_connector(
                'conn',
                _SUBNETS,
                _SGS,
                _ROLE_ARN,
            )
        self.assertIn('bad role', str(ctx.exception))

    def test_access_denied_maps_to_auth_error(self):
        client, _ = _make_client()
        client._client.create_network_connector = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_network_connector(
                'conn',
                _SUBNETS,
                _SGS,
                _ROLE_ARN,
            )
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_throttling_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.create_network_connector = MagicMock(
            side_effect=_client_error(
                'TooManyRequestsException', 'slow down', 429
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_network_connector(
                'conn',
                _SUBNETS,
                _SGS,
                _ROLE_ARN,
            )
        self.assertIsInstance(ctx.exception, AmplifyThrottledError)

    def test_internal_failure_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.create_network_connector = MagicMock(
            side_effect=_client_error('InternalFailureException', 'oops', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.create_network_connector(
                'conn',
                _SUBNETS,
                _SGS,
                _ROLE_ARN,
            )
        self.assertIsInstance(ctx.exception, AmplifyServiceError)
        self.assertIn('oops', str(ctx.exception))


class TestGetNetworkConnector(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.get_network_connector = MagicMock(
            return_value={'NetworkConnectorName': 'conn', 'Status': 'ACTIVE'}
        )
        result = client.get_network_connector('conn')
        self.assertEqual(result['Status'], 'ACTIVE')

    def test_sends_name_in_uri(self):
        client, _ = _make_client()
        client._client.get_network_connector = MagicMock(return_value={})
        client.get_network_connector('conn')
        client._client.get_network_connector.assert_called_once_with(
            NetworkConnectorName='conn'
        )

    def test_not_found_maps_to_resource_not_found(self):
        client, _ = _make_client()
        client._client.get_network_connector = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.get_network_connector('conn')

    def test_auth_error_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.get_network_connector = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_network_connector('conn')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_internal_failure_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.get_network_connector = MagicMock(
            side_effect=_client_error('InternalFailureException', 'oops', 500)
        )
        with self.assertRaises(AmplifyError):
            client.get_network_connector('conn')


class TestListNetworkConnectors(unittest.TestCase):
    def test_returns_all_connectors(self):
        client, _ = _make_client()
        client._client.list_network_connectors = MagicMock(
            return_value={'NetworkConnectors': [{'NetworkConnectorName': 'a'}]}
        )
        result = client.list_network_connectors()
        self.assertEqual(result, [{'NetworkConnectorName': 'a'}])

    def test_empty_listing(self):
        client, _ = _make_client()
        client._client.list_network_connectors = MagicMock(
            return_value={'NetworkConnectors': []}
        )
        self.assertEqual(client.list_network_connectors(), [])

    def test_auto_paginates_across_pages(self):
        client, _ = _make_client()
        client._client.list_network_connectors = MagicMock(
            side_effect=[
                {
                    'NetworkConnectors': [{'NetworkConnectorName': 'a'}],
                    'NextToken': 'tok',
                },
                {'NetworkConnectors': [{'NetworkConnectorName': 'b'}]},
            ]
        )
        result = client.list_network_connectors()
        self.assertEqual(len(result), 2)
        calls = client._client.list_network_connectors.call_args_list
        self.assertNotIn('NextToken', calls[0].kwargs)
        self.assertEqual(calls[1].kwargs['NextToken'], 'tok')

    def test_status_filter_is_forwarded(self):
        client, _ = _make_client()
        client._client.list_network_connectors = MagicMock(
            return_value={'NetworkConnectors': []}
        )
        client.list_network_connectors(status_filter='ACTIVE')
        call = client._client.list_network_connectors.call_args
        self.assertEqual(call.kwargs['StatusFilter'], 'ACTIVE')

    def test_status_filter_omitted_when_none(self):
        client, _ = _make_client()
        client._client.list_network_connectors = MagicMock(
            return_value={'NetworkConnectors': []}
        )
        client.list_network_connectors()
        call = client._client.list_network_connectors.call_args
        self.assertNotIn('StatusFilter', call.kwargs)

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.list_network_connectors = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.list_network_connectors()
        self.assertEqual(str(ctx.exception), 'bad')

    def test_auth_error_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.list_network_connectors = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_network_connectors()
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))


class TestUpdateNetworkConnector(unittest.TestCase):
    def test_returns_response_on_success(self):
        client, _ = _make_client()
        client._client.update_network_connector = MagicMock(
            return_value={'Status': 'UPDATING'}
        )
        result = client.update_network_connector('conn', subnet_ids=_SUBNETS)
        self.assertEqual(result['Status'], 'UPDATING')

    def test_sends_only_subnets_when_sg_omitted(self):
        client, _ = _make_client()
        client._client.update_network_connector = MagicMock(return_value={})
        client.update_network_connector('conn', subnet_ids=_SUBNETS)
        client._client.update_network_connector.assert_called_once_with(
            NetworkConnectorName='conn',
            SubnetIds=_SUBNETS,
        )

    def test_sends_only_security_groups_when_subnets_omitted(self):
        client, _ = _make_client()
        client._client.update_network_connector = MagicMock(return_value={})
        client.update_network_connector('conn', security_group_ids=_SGS)
        client._client.update_network_connector.assert_called_once_with(
            NetworkConnectorName='conn',
            SecurityGroupIds=_SGS,
        )

    def test_sends_both_lists_when_provided(self):
        client, _ = _make_client()
        client._client.update_network_connector = MagicMock(return_value={})
        client.update_network_connector(
            'conn',
            subnet_ids=_SUBNETS,
            security_group_ids=_SGS,
        )
        client._client.update_network_connector.assert_called_once_with(
            NetworkConnectorName='conn',
            SubnetIds=_SUBNETS,
            SecurityGroupIds=_SGS,
        )

    def test_never_sends_role_field(self):
        client, _ = _make_client()
        client._client.update_network_connector = MagicMock(return_value={})
        client.update_network_connector(
            'conn',
            subnet_ids=_SUBNETS,
            security_group_ids=_SGS,
        )
        call = client._client.update_network_connector.call_args
        self.assertNotIn('NetworkConnectorRoleArn', call.kwargs)

    def test_not_found_maps_to_resource_not_found(self):
        client, _ = _make_client()
        client._client.update_network_connector = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.update_network_connector('conn', subnet_ids=_SUBNETS)

    def test_conflict_maps_to_not_updatable(self):
        client, _ = _make_client()
        client._client.update_network_connector = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'still creating', 409
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.update_network_connector('conn', subnet_ids=_SUBNETS)

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.update_network_connector = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.update_network_connector('conn', subnet_ids=_SUBNETS)
        self.assertEqual(str(ctx.exception), 'bad')

    def test_throttling_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.update_network_connector = MagicMock(
            side_effect=_client_error('TooManyRequestsException', 'slow', 429)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.update_network_connector('conn', subnet_ids=_SUBNETS)
        self.assertIsInstance(ctx.exception, AmplifyThrottledError)


class TestDeleteNetworkConnector(unittest.TestCase):
    def test_returns_status_on_success(self):
        client, _ = _make_client()
        client._client.delete_network_connector = MagicMock(
            return_value={'Status': 'DELETING'}
        )
        result = client.delete_network_connector('conn')
        self.assertEqual(result['Status'], 'DELETING')

    def test_sends_name_in_uri(self):
        client, _ = _make_client()
        client._client.delete_network_connector = MagicMock(return_value={})
        client.delete_network_connector('conn')
        client._client.delete_network_connector.assert_called_once_with(
            NetworkConnectorName='conn'
        )

    def test_not_found_maps_to_resource_not_found(self):
        client, _ = _make_client()
        client._client.delete_network_connector = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.delete_network_connector('conn')

    def test_conflict_maps_to_attached_message(self):
        client, _ = _make_client()
        client._client.delete_network_connector = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'still referenced', 409
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_network_connector('conn')
        self.assertIn('disconnect', str(ctx.exception))

    def test_conflict_rewording_keeps_the_envelope(self):
        """Rewording must not drop what telemetry and retry logic read."""
        client, _ = _make_client()
        client._client.delete_network_connector = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException', 'still referenced', 409
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_network_connector('conn')
        self.assertEqual(ctx.exception.wire_code, 'ResourceConflictException')
        self.assertEqual(ctx.exception.status, 409)

    def test_auth_error_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.delete_network_connector = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_network_connector('conn')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_internal_failure_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.delete_network_connector = MagicMock(
            side_effect=_client_error('InternalFailureException', 'oops', 500)
        )
        with self.assertRaises(AmplifyError):
            client.delete_network_connector('conn')


class TestGetEnvironmentsForNetworkConnector(unittest.TestCase):
    def test_returns_all_connector_references(self):
        client, _ = _make_client()
        client._client.get_environments_for_network_connector = MagicMock(
            return_value={'ConnectorReferences': [_CONNECTOR_REFERENCE]}
        )
        result = client.get_environments_for_network_connector('conn')
        self.assertEqual(result, [_CONNECTOR_REFERENCE])

    def test_empty_listing(self):
        client, _ = _make_client()
        client._client.get_environments_for_network_connector = MagicMock(
            return_value={'ConnectorReferences': []}
        )
        self.assertEqual(
            client.get_environments_for_network_connector('conn'), []
        )

    def test_sends_name_in_uri(self):
        client, _ = _make_client()
        client._client.get_environments_for_network_connector = MagicMock(
            return_value={'ConnectorReferences': []}
        )
        client.get_environments_for_network_connector('conn')
        client._client.get_environments_for_network_connector.assert_called_once_with(
            NetworkConnectorName='conn'
        )

    def test_auto_paginates_across_pages(self):
        client, _ = _make_client()
        client._client.get_environments_for_network_connector = MagicMock(
            side_effect=[
                {
                    'ConnectorReferences': [{'EnvironmentName': 'a'}],
                    'NextToken': 'tok1',
                },
                {
                    'ConnectorReferences': [{'EnvironmentName': 'b'}],
                    'NextToken': 'tok2',
                },
                {'ConnectorReferences': [{'EnvironmentName': 'c'}]},
            ]
        )
        result = client.get_environments_for_network_connector('conn')
        self.assertEqual(
            [ref['EnvironmentName'] for ref in result], ['a', 'b', 'c']
        )
        calls = client._client.get_environments_for_network_connector.call_args_list
        self.assertNotIn('NextToken', calls[0].kwargs)
        self.assertEqual(calls[1].kwargs['NextToken'], 'tok1')
        self.assertEqual(calls[2].kwargs['NextToken'], 'tok2')
        for call in calls:
            self.assertEqual(call.kwargs['NetworkConnectorName'], 'conn')

    def test_not_found_maps_to_resource_not_found(self):
        client, _ = _make_client()
        client._client.get_environments_for_network_connector = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', 'missing', 404
            )
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.get_environments_for_network_connector('conn')

    def test_bad_request_passes_through(self):
        client, _ = _make_client()
        client._client.get_environments_for_network_connector = MagicMock(
            side_effect=_client_error('BadRequestException', 'bad', 400)
        )
        with self.assertRaises(ValidationError) as ctx:
            client.get_environments_for_network_connector('conn')
        self.assertEqual(str(ctx.exception), 'bad')

    def test_access_denied_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.get_environments_for_network_connector = MagicMock(
            side_effect=_client_error('AccessDeniedException', 'denied', 403)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_environments_for_network_connector('conn')
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertIn('denied', str(ctx.exception))

    def test_throttling_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.get_environments_for_network_connector = MagicMock(
            side_effect=_client_error(
                'TooManyRequestsException', 'slow down', 429
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_environments_for_network_connector('conn')
        self.assertIsInstance(ctx.exception, AmplifyThrottledError)

    def test_internal_failure_maps_to_amplify_error(self):
        client, _ = _make_client()
        client._client.get_environments_for_network_connector = MagicMock(
            side_effect=_client_error('InternalFailureException', 'oops', 500)
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.get_environments_for_network_connector('conn')
        self.assertIsInstance(ctx.exception, AmplifyServiceError)
        self.assertIn('oops', str(ctx.exception))

    def test_pagination_stops_on_falsy_next_token(self):
        client, _ = _make_client()
        client._client.get_environments_for_network_connector = MagicMock(
            return_value={'ConnectorReferences': [], 'NextToken': ''}
        )
        client.get_environments_for_network_connector('conn')
        self.assertEqual(
            client._client.get_environments_for_network_connector.call_count, 1
        )


class TestGetEnvironmentsForNetworkConnectorWireContract(unittest.TestCase):
    """The vendored amplify model must serialize the documented HTTP request."""

    def _serialize(self, params):
        loader = create_loader()
        service_model = ServiceModel(
            loader.load_service_model(SERVICE_NAME, 'service-2', '2025-09-18'),
            SERVICE_NAME,
        )
        operation = service_model.operation_model(
            'GetEnvironmentsForNetworkConnector'
        )
        serializer = create_serializer(service_model.metadata['protocol'])
        return serializer.serialize_to_request(params, operation)

    def test_url_path_and_method(self):
        request = self._serialize({'NetworkConnectorName': 'conn'})
        self.assertEqual(request['method'], 'GET')
        self.assertEqual(
            request['url_path'], '/network-connectors/conn/environments'
        )
        self.assertEqual(request['query_string'], {})

    def test_optional_query_params(self):
        request = self._serialize(
            {
                'NetworkConnectorName': 'conn',
                'MaxResults': 25,
                'NextToken': 'tok',
            }
        )
        self.assertEqual(
            request['query_string'], {'maxResults': 25, 'nextToken': 'tok'}
        )


class TestTranslatingClient(unittest.TestCase):
    """The proxy that converts wire errors once, for every operation."""

    def _client_error(self, code='ResourceNotFoundException', status=404):
        return ClientError(
            {
                'Error': {'Code': code, 'Message': 'wire message'},
                'ResponseMetadata': {
                    'HTTPStatusCode': status,
                    'RequestId': 'req-42',
                },
            },
            'SomeOperation',
        )

    def test_translates_client_error_to_matching_subclass(self):
        inner = MagicMock()
        inner.some_operation.side_effect = self._client_error()
        client = _TranslatingClient(inner)

        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.some_operation()

        err = ctx.exception
        self.assertEqual(str(err), 'wire message')
        self.assertEqual(err.request_id, 'req-42')
        self.assertEqual(err.status, 404)

    def test_chains_the_original_exception(self):
        inner = MagicMock()
        original = self._client_error()
        inner.some_operation.side_effect = original
        client = _TranslatingClient(inner)

        with self.assertRaises(AmplifyError) as ctx:
            client.some_operation()

        self.assertIs(ctx.exception.__cause__, original)

    def test_successful_call_passes_through_arguments_and_result(self):
        inner = MagicMock()
        inner.some_operation.return_value = {'Ok': True}
        client = _TranslatingClient(inner)

        self.assertEqual(client.some_operation(Name='n'), {'Ok': True})
        inner.some_operation.assert_called_once_with(Name='n')

    def test_non_client_errors_are_not_swallowed(self):
        inner = MagicMock()
        inner.some_operation.side_effect = ValueError('boom')
        client = _TranslatingClient(inner)

        with self.assertRaises(ValueError):
            client.some_operation()

    def test_read_timeout_reports_unknown_outcome(self):
        inner = MagicMock()
        original = ReadTimeoutError(endpoint_url='https://amplify.example')
        inner.some_operation.side_effect = original
        client = _TranslatingClient(inner)

        with self.assertRaises(UnknownOutcomeError) as ctx:
            client.some_operation()

        err = ctx.exception
        self.assertEqual(err.exit_code, UNKNOWN_OUTCOME_RC)
        self.assertIs(err.__cause__, original)
        # The endpoint URL botocore renders into its own message is
        # internal detail and must not reach the customer.
        self.assertNotIn('amplify.example', str(err))

    def test_connection_closed_reports_unknown_outcome(self):
        inner = MagicMock()
        inner.some_operation.side_effect = ConnectionClosedError(
            endpoint_url='https://amplify.example',
        )
        client = _TranslatingClient(inner)

        with self.assertRaises(UnknownOutcomeError) as ctx:
            client.some_operation()

        self.assertEqual(ctx.exception.exit_code, UNKNOWN_OUTCOME_RC)

    def test_connect_timeout_reports_unreachable(self):
        inner = MagicMock()
        original = ConnectTimeoutError(endpoint_url='https://amplify.example')
        inner.some_operation.side_effect = original
        client = _TranslatingClient(inner)

        with self.assertRaises(NetworkError) as ctx:
            client.some_operation()

        err = ctx.exception
        self.assertEqual(err.exit_code, UNREACHABLE_RC)
        self.assertTrue(err.retryable)
        self.assertIs(err.__cause__, original)
        self.assertNotIn('amplify.example', str(err))

    def test_endpoint_connection_error_reports_unreachable(self):
        inner = MagicMock()
        inner.some_operation.side_effect = EndpointConnectionError(
            endpoint_url='https://amplify.example',
        )
        client = _TranslatingClient(inner)

        with self.assertRaises(NetworkError) as ctx:
            client.some_operation()

        self.assertEqual(ctx.exception.exit_code, UNREACHABLE_RC)

    def test_missing_amplify_hostname_names_the_region(self):
        # The Region has no Amplify endpoint, so the name never resolves.
        # urllib3 2 raises NameResolutionError; urllib3 1.26, which the CLI
        # also supports, has no such class and raises NewConnectionError.
        name_error = getattr(urllib3.exceptions, 'NameResolutionError', None)
        try:
            try:
                raise socket.gaierror(socket.EAI_NONAME, 'not known')
            except socket.gaierror as resolver:
                if name_error is not None:
                    failure = name_error(
                        'amplifygen3.us-west-1.api.aws', None, resolver
                    )
                else:
                    failure = urllib3.exceptions.NewConnectionError(
                        None,
                        f'Failed to establish a new connection: {resolver}',
                    )
                raise failure from resolver
        except urllib3.exceptions.HTTPError as dns:
            original = EndpointConnectionError(
                endpoint_url='https://amplifygen3.us-west-1.api.aws/apps',
                error=dns,
            )
        inner = MagicMock()
        inner.some_operation.side_effect = original
        client = _TranslatingClient(inner)

        with self.assertRaises(NetworkError) as ctx:
            client.some_operation()

        err = ctx.exception
        self.assertEqual(
            str(err), 'Amplify is not available in the us-west-1 Region.'
        )
        self.assertEqual(err.exit_code, UNREACHABLE_RC)
        self.assertIs(err.retryable, False)
        self.assertIs(err.__cause__, original)

    def test_tls_failure_is_unreachable(self):
        # SSLError is a ConnectionError, so it lands on the
        # not-delivered side by the base-class rule. Only the code is
        # asserted: whether a failed handshake should invite a retry is
        # an open question, and pinning it here would settle it by
        # accident.
        inner = MagicMock()
        inner.some_operation.side_effect = SSLError(
            endpoint_url='https://amplify.example',
            error='cert verify failed',
        )
        client = _TranslatingClient(inner)

        with self.assertRaises(NetworkError) as ctx:
            client.some_operation()

        self.assertEqual(ctx.exception.exit_code, UNREACHABLE_RC)

    def test_unrelated_botocore_error_is_re_raised_unchanged(self):
        # ParamValidationError is a BotoCoreError but not a transport
        # failure, so it must not be relabelled as a network problem.
        inner = MagicMock()
        original = ParamValidationError(report='bad shape')
        inner.some_operation.side_effect = original
        client = _TranslatingClient(inner)

        with self.assertRaises(ParamValidationError) as ctx:
            client.some_operation()

        self.assertIs(ctx.exception, original)

    def test_non_callable_attributes_pass_through(self):
        inner = MagicMock()
        inner.meta = 'meta-object'
        client = _TranslatingClient(inner)
        self.assertEqual(client.meta, 'meta-object')

    def test_assignment_is_forwarded_so_translation_cannot_be_bypassed(self):
        """Replacing an operation must not shadow the wrapper.

        Assigning on the proxy has to reach the wrapped client;
        otherwise the replacement would sit in the proxy's own __dict__
        and its errors would escape untranslated.
        """
        inner = MagicMock()
        client = _TranslatingClient(inner)

        replacement = MagicMock(side_effect=self._client_error())
        client.some_operation = replacement

        # Fails if the assignment shadowed the wrapper in the proxy's __dict__
        # instead of reaching the wrapped client.
        self.assertIs(inner.some_operation, replacement)
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.some_operation()

    def test_operation_attributes_forward_to_the_wrapped_callable(self):
        """Reads stay introspectable - mock assertions must still work."""
        inner = MagicMock()
        client = _TranslatingClient(inner)
        client.some_operation = MagicMock(return_value={})

        client.some_operation(Name='n')

        client.some_operation.assert_called_once_with(Name='n')

    def test_replaced_operation_is_picked_up_on_later_calls(self):
        """Wrappers are built per access, so nothing goes stale."""
        inner = MagicMock()
        inner.some_operation.return_value = {'first': True}
        client = _TranslatingClient(inner)

        self.assertEqual(client.some_operation(), {'first': True})

        client.some_operation = MagicMock(side_effect=self._client_error())
        with self.assertRaises(AmplifyResourceNotFoundError):
            client.some_operation()

    def test_api_client_wraps_its_client(self):
        client, _ = _make_client()
        self.assertIsInstance(client._client, _TranslatingClient)

    def test_not_found_is_not_prefixed_with_the_operation(self):
        """The service names the resource, so a prefix only adds noise."""
        service_message = "App with name 'my-app' not found"
        client, _ = _make_client()
        client._client.list_access_controls = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', service_message, 404
            )
        )

        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.list_access_controls('my-app')

        self.assertEqual(str(ctx.exception), service_message)
        self.assertNotIn('Failed to', str(ctx.exception))

    def test_service_not_found_wording_reaches_the_caller(self):
        """Operations pass the service's not-found wording through.

        The service names the parent scope and the fix, so its wording
        reaches the caller unchanged.
        """
        service_message = (
            "Deployment with id 'd-1' not found in app 'my-app'. "
            'Verify the deployment ID and app name are correct.'
        )
        client, _ = _make_client()
        client._client.get_deployment = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException', service_message, 404
            )
        )

        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            client.get_deployment('my-app', 'prod', 'd-1')

        self.assertIn(service_message, str(ctx.exception))


class TestOperationPrefixPolicy(unittest.TestCase):
    """Which operations still name themselves, per command family.

    After the dedup, an api wrapper prepends ``Failed to <operation>:``
    only where dropping it would leave a bare service message with
    nothing saying which step failed. That is true when the wrapper is
    reachable from a command issuing several wire calls; it is false when
    a leaf already adds context, or when the command issues exactly one
    call and so names the operation by being typed.

    Both directions are pinned. Losing a KEPT prefix makes a multi-call
    command ambiguous; adding a STRIPPED one repeats what the leaf
    already says.
    """

    _SERVICE_MESSAGE = 'You are not authorized to perform this operation.'

    # (wrapper method, botocore client operation, args, expected prefix or
    # None). The wrapper name and the wire operation are listed separately
    # because they can differ: ``delete_app`` calls
    # ``delete_app``, and ``list_deployments`` fans out to
    # ``list_deployments_for_app``. Deriving one from the other would make
    # this table stub an attribute nothing calls, which would leave the
    # real operation as a bare MagicMock and never raise.
    _CASES = [
        # app
        ('delete_app', 'delete_app', ('p',), None),
        ('list_apps', 'list_apps', (), None),
        ('get_app', 'get_app', ('p',), 'Failed to check app'),
        ('associate_web_acl', 'associate_web_acl', ('arn:p', 'arn:acl'), None),
        # environment
        (
            'create_environment',
            'create_environment',
            ('p', 'e', 'arn:role'),
            None,
        ),
        (
            'get_environment',
            'get_environment',
            ('p', 'e'),
            'Failed to get environment',
        ),
        # integration
        (
            'list_integration_configurations',
            'list_integration_configurations',
            (),
            None,
        ),
        (
            'get_integration_configuration',
            'get_integration_configuration',
            ('i',),
            'Failed to get integration',
        ),
        # network
        (
            'get_network_connector',
            'get_network_connector',
            ('n',),
            'Failed to get network connector',
        ),
        # domain
        (
            'get_domain_association',
            'get_domain_association',
            ('p', 'www.acme.com'),
            'Failed to get domain association',
        ),
        # access control
        ('disable_access_control', 'disable_access_control', ('p', 'e'), None),
        (
            'get_access_control',
            'get_access_control',
            ('p', 'e'),
            'Failed to get access control',
        ),
        # deployment
        (
            'stop_gradual_rollout',
            'cancel_gradual_rollout',
            ('p', 'e', 'a'),
            None,
        ),
        (
            'get_deployment',
            'get_deployment',
            ('p', 'e', 'd'),
            'Failed to get deployment',
        ),
        (
            'list_deployments',
            'list_deployments_for_app',
            ('p',),
            'Failed to list deployments',
        ),
    ]

    def test_prefix_present_only_where_it_carries_context(self):
        for method, operation, args, prefix in self._CASES:
            with self.subTest(method=method):
                client, _ = _make_client()
                setattr(
                    client._client,
                    operation,
                    MagicMock(
                        side_effect=_client_error(
                            'AccessDeniedException',
                            self._SERVICE_MESSAGE,
                            403,
                        )
                    ),
                )
                with self.assertRaises(AmplifyError) as ctx:
                    getattr(client, method)(*args)
                message = str(ctx.exception)
                if prefix is None:
                    # service message verbatim, no operation name added here.
                    self.assertEqual(message, self._SERVICE_MESSAGE)
                else:
                    self.assertEqual(
                        message, f'{prefix}: {self._SERVICE_MESSAGE}'
                    )
                # Never twice, whichever branch applies.
                self.assertEqual(
                    message.count('Failed to'), 0 if prefix is None else 1
                )


class TestResolveAccountId(unittest.TestCase):
    """Direct unit tests for the shared
    :func:`resolve_account_id` helper.

    Callers reuse this helper rather than redefining their own STS
    resolution. These tests pin its behavior at the helper boundary.
    """

    def test_happy_path_returns_account_id(self):
        sts = mock.MagicMock()
        sts.get_caller_identity.return_value = {
            'Account': '123456789012',
        }
        session = mock.MagicMock()
        # No region configured anywhere -- falls back to us-east-1 (STS's
        # own region) rather than triggering botocore's IMDS region lookup.
        session.get_config_variable.return_value = None
        session.create_client.return_value = sts
        self.assertEqual(
            resolve_account_id(session),
            '123456789012',
        )
        session.create_client.assert_called_once_with(
            'sts',
            region_name='us-east-1',
        )

    def test_honors_session_configured_region(self):
        """A region configured via --region / env / profile is used
        instead of the us-east-1 fallback."""
        sts = mock.MagicMock()
        sts.get_caller_identity.return_value = {
            'Account': '123456789012',
        }
        session = mock.MagicMock()
        session.get_config_variable.return_value = 'eu-west-1'
        session.create_client.return_value = sts
        self.assertEqual(
            resolve_account_id(session),
            '123456789012',
        )
        session.create_client.assert_called_once_with(
            'sts',
            region_name='eu-west-1',
        )

    def test_client_error_raises_amplify_error_with_clean_message(
        self,
    ):
        """STS failure → ``AmplifyError`` with no raw STS detail leaked.

        The message does not mention credentials: every caller validates
        them on the preceding line, so reaching here means they were
        already good. Note the ``InvalidClientTokenId`` driven below
        cannot actually reach this branch in production for the same
        reason -- it is used only to exercise the ``ClientError`` arm.
        Original exception preserved as ``__cause__``.
        """
        sts = mock.MagicMock()
        sts.get_caller_identity.side_effect = ClientError(
            error_response={
                'Error': {
                    'Code': 'InvalidClientTokenId',
                    'Message': 'The security token is invalid',
                }
            },
            operation_name='GetCallerIdentity',
        )
        session = mock.MagicMock()
        session.create_client.return_value = sts
        with self.assertRaises(AmplifyError) as cm:
            resolve_account_id(session)
        # Runtime error, not user-input.
        self.assertNotIsInstance(cm.exception, ValidationError)
        message = str(cm.exception)
        self.assertIn('Could not resolve AWS account ID', message)
        self.assertNotIn('AWS credentials', message)
        self.assertEqual(cm.exception.hint, 'Retry the command.')
        # Raw STS internals must NOT leak into the user message.
        self.assertNotIn('InvalidClientTokenId', message)
        self.assertNotIn('security token', message)
        # Original exception preserved via the cause chain.
        self.assertIsInstance(cm.exception.__cause__, ClientError)

    def test_botocore_error_raises_amplify_error(self):
        sts = mock.MagicMock()
        sts.get_caller_identity.side_effect = EndpointConnectionError(
            endpoint_url='https://sts/'
        )
        session = mock.MagicMock()
        session.create_client.return_value = sts
        with self.assertRaises(AmplifyError) as cm:
            resolve_account_id(session)
        self.assertIn(
            'Could not resolve AWS account ID',
            str(cm.exception),
        )

    def test_empty_account_raises_amplify_error(self):
        """STS succeeded but returned no ``Account`` field.

        Distinct from the credential-failure case: nothing is wrong
        with the credentials, so the message does not mention them.
        """
        sts = mock.MagicMock()
        sts.get_caller_identity.return_value = {}
        session = mock.MagicMock()
        session.create_client.return_value = sts
        with self.assertRaises(AmplifyError) as cm:
            resolve_account_id(session)
        self.assertNotIsInstance(cm.exception, ValidationError)
        self.assertIn(
            'Could not resolve AWS account ID',
            str(cm.exception),
        )
        self.assertNotIn('AWS credentials', str(cm.exception))

    def test_unexpected_exception_propagates(self):
        """Non-botocore exceptions propagate unchanged — only
        ``BotoCoreError`` / ``ClientError`` are wrapped."""
        sts = mock.MagicMock()
        sts.get_caller_identity.side_effect = RuntimeError('boom')
        session = mock.MagicMock()
        session.create_client.return_value = sts
        with self.assertRaises(RuntimeError):
            resolve_account_id(session)


class TestCreateCallsSendTags(unittest.TestCase):
    """Each create wrapper behind a ``--tags`` flag sends ``tags`` as
    ``Tags``, and sends no ``Tags`` member when it gets none.
    (``create_network_connector`` and
    ``create_integration_configuration`` have their own tests above.)
    """

    _SOURCE = {'ManualUploadSource': {'SourceUploadId': 'u1'}}

    def _calls(self):
        """``(client method, positional args)`` for each wrapper."""
        return [
            ('create_app', ('p', _ROLE_ARNS)),
            ('create_environment', ('p', 'staging', 'arn:r')),
            (
                'create_deployment',
                ('p', 'preview', self._SOURCE, 'description'),
            ),
            (
                'create_domain_association',
                ('p', 'www.acme.com', _ALIAS_ROUTING, 'MANUAL'),
            ),
        ]

    def _sent(self, method, args, **kwargs):
        client, _ = _make_client()
        setattr(client._client, method, MagicMock(return_value={}))
        getattr(client, method)(*args, **kwargs)
        return getattr(client._client, method).call_args.kwargs

    def test_tags_are_sent(self):
        for method, args in self._calls():
            with self.subTest(method=method):
                sent = self._sent(method, args, tags={'team': 'web'})
                self.assertEqual(sent['Tags'], {'team': 'web'})

    def test_no_tags_member_without_tags(self):
        for method, args in self._calls():
            with self.subTest(method=method):
                self.assertNotIn('Tags', self._sent(method, args))


if __name__ == '__main__':
    unittest.main()
