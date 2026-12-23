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
"""Tests for ``aws amplifygen3 access-control get`` (dual scope)."""

import json
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.access_control.get import GetCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)

_MOD = 'awscli.customizations.amplifygen3.access_control.get'

_RESPONSE = {
    'EnvironmentName': 'preview',
    'ProviderType': 'OIDC',
    'Rule': {
        'UserClaims': [
            {'Key': 'email', 'Operator': 'CONTAINS', 'Value': '@amazon.com'}
        ]
    },
    'Scope': 'ALL_DEPLOYMENTS',
    'Status': 'ENABLED',
}

_SECRET_VALUE = 'super-secret-value'

_IDP_RESPONSE = {
    'AppName': 'my-app',
    'IdentityProviderName': 'AmplifyAccessControl',
    'Status': 'ACTIVE',
    'IdentityProviderConfig': {
        'Oidc': {
            'IssuerUrl': 'https://login.example.com',
            'ClientId': '0oaabc123',
            'ClientSecret': _SECRET_VALUE,
        }
    },
}

_AC_SUMMARIES = [
    {
        'EnvironmentName': 'preview',
        'ProviderType': 'OIDC',
        'Scope': 'ALL_DEPLOYMENTS',
        'Rule': {'AnyAuthenticatedUser': {}},
        'Status': 'ACTIVE',
    },
    {
        'EnvironmentName': 'production',
        'ProviderType': 'OIDC',
        'Scope': 'NON_ACTIVE_DEPLOYMENTS',
        'Rule': {'AnyAuthenticatedUser': {}},
        'Status': 'ACTIVE',
    },
]


def _make_session():
    session = MagicMock()
    session.user_agent_extra = ''
    return session


def _make_parsed_globals(output=None):
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


def _make_parsed_args(app='my-app', env='preview'):
    args = MagicMock()
    args.app = app
    args.env = env
    return args


class TestGetEnvScope(unittest.TestCase):
    def _run(self, parsed_globals=None, api_mock=None):
        cmd = GetCommand(_make_session())
        if parsed_globals is None:
            parsed_globals = _make_parsed_globals()
        if api_mock is None:
            api_mock = MagicMock()
            api_mock.get_access_control.return_value = _RESPONSE
        stdout, stderr = StringIO(), StringIO()
        with (
            patch(f'{_MOD}.resolve_app_or_raise', return_value='my-app'),
            patch(f'{_MOD}.validate_aws_credentials'),
            patch(f'{_MOD}.AmplifyApiClient', return_value=api_mock),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(_make_parsed_args(), parsed_globals)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_happy_path(self):
        rc, stdout, stderr = self._run()
        self.assertEqual(rc, 0)
        self.assertIn('preview', stdout)
        # Rule/Scope render in CLI spellings, not wire enums (R16), so
        # get --env matches list / edit vocabulary.
        self.assertIn('user-claims', stdout)
        self.assertNotIn('USER_CLAIMS', stdout)
        self.assertIn('@amazon.com', stdout)
        self.assertEqual(stderr, '')

    def test_json_output(self):
        rc, stdout, _ = self._run(parsed_globals=_make_parsed_globals('json'))
        self.assertEqual(rc, 0)
        data = json.loads(stdout)
        self.assertEqual(data['EnvironmentName'], 'preview')

    def test_env_scope_calls_get_access_control(self):
        api = MagicMock()
        api.get_access_control.return_value = _RESPONSE
        self._run(api_mock=api)
        api.get_access_control.assert_called_once_with('my-app', 'preview')
        api.get_identity_provider_config.assert_not_called()
        api.list_access_controls.assert_not_called()

    def test_not_enabled_returns_rc1(self):
        api = MagicMock()
        api.get_access_control.side_effect = AmplifyResourceNotFoundError(
            "Access control is not enabled for environment 'preview' "
            "in app 'my-app'."
        )
        rc, stdout, stderr = self._run(api_mock=api)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('not enabled', stderr)
        self.assertEqual(stdout, '')

    def test_generic_error_returns_rc1(self):
        api = MagicMock()
        api.get_access_control.side_effect = AmplifyError('Throttled')
        rc, stdout, stderr = self._run(api_mock=api)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', stderr)


class TestGetAppScope(unittest.TestCase):
    def _run(self, parsed_globals=None, api_mock=None):
        cmd = GetCommand(_make_session())
        if parsed_globals is None:
            parsed_globals = _make_parsed_globals()
        if api_mock is None:
            api_mock = MagicMock()
            api_mock.get_identity_provider_config.return_value = dict(
                _IDP_RESPONSE
            )
            api_mock.list_access_controls.return_value = list(_AC_SUMMARIES)
        stdout, stderr = StringIO(), StringIO()
        with (
            patch(f'{_MOD}.resolve_app_or_raise', return_value='my-app'),
            patch(f'{_MOD}.validate_aws_credentials'),
            patch(f'{_MOD}.AmplifyApiClient', return_value=api_mock),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(_make_parsed_args(env=None), parsed_globals)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_combines_idp_and_enabled_envs(self):
        rc, stdout, stderr = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        # Identity provider detail.
        self.assertIn('https://login.example.com', stdout)
        self.assertIn('0oaabc123', stdout)
        # Enabled environments, in CLI spellings.
        self.assertIn('preview', stdout)
        self.assertIn('production', stdout)
        self.assertIn('all', stdout)
        self.assertIn('non-active', stdout)
        self.assertIn('any-authenticated-user', stdout)

    def test_app_scope_never_prints_secret(self):
        rc, stdout, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertNotIn(_SECRET_VALUE, stdout)

    def test_app_scope_json_scrubs_secret(self):
        rc, stdout, _ = self._run(parsed_globals=_make_parsed_globals('json'))
        self.assertEqual(rc, 0)
        self.assertNotIn(_SECRET_VALUE, stdout)
        data = json.loads(stdout)
        # The response carries no Type field; the union member
        # present is the discriminator.
        self.assertIn(
            'Oidc',
            data['IdentityProvider']['IdentityProviderConfig'],
        )
        self.assertEqual(len(data['AccessControls']), 2)
        oidc = data['IdentityProvider']['IdentityProviderConfig']['Oidc']
        self.assertNotIn('ClientSecret', oidc)

    def test_not_configured_guidance(self):
        api = MagicMock()
        api.get_identity_provider_config.side_effect = (
            AmplifyResourceNotFoundError('none configured')
        )
        api.list_access_controls.return_value = []
        rc, stdout, stderr = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertIn('No identity provider is configured', stdout)
        self.assertIn(
            'amplifygen3 access-control edit --type <oidc|team>', stdout
        )

    def test_app_scope_uses_app_apis(self):
        api = MagicMock()
        api.get_identity_provider_config.return_value = dict(_IDP_RESPONSE)
        api.list_access_controls.return_value = list(_AC_SUMMARIES)
        self._run(api_mock=api)
        api.get_identity_provider_config.assert_called_once_with('my-app')
        api.list_access_controls.assert_called_once_with('my-app')
        api.get_access_control.assert_not_called()


class TestAppResolutionFailureExitCode(unittest.TestCase):
    """A leaf surfaces the shared resolver's 252 to the shell.

    ``test_utils`` pins the exception ``resolve_app_or_raise``
    raises; the code a customer's shell actually sees is chosen by the
    command envelope, so it needs its own assertion driven through a
    real command. Six access-control leaves share the helper and
    ``get`` stands in for them.
    """

    def test_unresolvable_app_name_exits_param_validation_rc(self):
        cmd = GetCommand(_make_session())
        stderr = StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.access_control.utils.'
                'resolve_app_name',
                return_value='',
            ),
            patch(f'{_MOD}.AmplifyApiClient') as api_cls,
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('Could not resolve an app name', stderr.getvalue())
        # Resolution runs before the credential check and before the
        # client is built, so 252's "the CLI never called the service"
        # is true at this site.
        api_cls.assert_not_called()
