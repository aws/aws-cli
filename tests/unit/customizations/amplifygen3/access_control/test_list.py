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
"""Tests for ``aws amplifygen3 access-control list``."""

import json
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.access_control.list import ListCommand
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)

_MOD = 'awscli.customizations.amplifygen3.access_control.list'

_SUMMARIES = [
    {
        'EnvironmentName': 'preview',
        'ProviderType': 'OIDC',
        'Rule': {
            'UserClaims': [
                {
                    'Key': 'email',
                    'Operator': 'CONTAINS',
                    'Value': '@amazon.com',
                }
            ]
        },
        'Scope': 'ALL_DEPLOYMENTS',
        'Status': 'ENABLED',
        'EnabledAt': '2025-01-15',
    },
    {
        'EnvironmentName': 'production',
        'ProviderType': 'IDC',
        'Rule': {'AnyAuthenticatedUser': {}},
        'Scope': 'NON_ACTIVE_DEPLOYMENTS',
        'Status': 'ENABLING',
        'EnabledAt': '2025-02-01',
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


def _make_parsed_args(app='my-app', max_results=None):
    args = MagicMock()
    args.app = app
    args.max_results = max_results
    return args


class TestListCommand(unittest.TestCase):
    def _run(self, parsed_args=None, parsed_globals=None, api_mock=None):
        cmd = ListCommand(_make_session())
        if parsed_args is None:
            parsed_args = _make_parsed_args()
        if parsed_globals is None:
            parsed_globals = _make_parsed_globals()
        if api_mock is None:
            api_mock = MagicMock()
            api_mock.list_access_controls.return_value = _SUMMARIES
        stdout, stderr = StringIO(), StringIO()
        with (
            patch(f'{_MOD}.resolve_app_or_raise', return_value='my-app'),
            patch(f'{_MOD}.validate_aws_credentials'),
            patch(f'{_MOD}.AmplifyApiClient', return_value=api_mock),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._run_main(parsed_args, parsed_globals)
        return rc, stdout.getvalue(), stderr.getvalue(), api_mock

    def test_table_output(self):
        rc, stdout, stderr, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn('ENVIRONMENT', stdout)
        self.assertIn('preview', stdout)
        self.assertIn('production', stdout)

    def test_table_output_uses_cli_spellings(self):
        rc, stdout, stderr, _ = self._run()
        self.assertEqual(rc, 0)
        # CLI spellings for scope/rule, not the wire enums.
        self.assertIn('all', stdout)
        self.assertIn('non-active', stdout)
        self.assertIn('user-claims', stdout)
        self.assertIn('any-authenticated-user', stdout)
        self.assertNotIn('ONLY_PREVIEW', stdout)
        self.assertNotIn('ANY_AUTHENTICATED_USER', stdout)
        self.assertNotIn('USER_CLAIMS', stdout)

    def test_table_output_unknown_enum_renders_verbatim(self):
        api = MagicMock()
        api.list_access_controls.return_value = [
            {
                'EnvironmentName': 'preview',
                'ProviderType': 'OIDC',
                'Rule': {'FutureRule': {}},
                'Scope': 'FUTURE_SCOPE',
                'Status': 'ENABLED',
                'EnabledAt': '2025-01-15',
            },
        ]
        rc, stdout, stderr, _ = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        self.assertIn('FutureRule', stdout)
        self.assertIn('FUTURE_SCOPE', stdout)

    def test_empty_list_notice(self):
        api = MagicMock()
        api.list_access_controls.return_value = []
        rc, stdout, stderr, _ = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        self.assertIn('No environments', stdout)

    def test_json_output(self):
        rc, stdout, _, _ = self._run(
            parsed_globals=_make_parsed_globals('json')
        )
        self.assertEqual(rc, 0)
        data = json.loads(stdout)
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0]['EnvironmentName'], 'preview')

    def test_json_output_uses_cli_spellings(self):
        rc, stdout, _, _ = self._run(
            parsed_globals=_make_parsed_globals('json')
        )
        self.assertEqual(rc, 0)
        data = json.loads(stdout)
        self.assertEqual(data[0]['Scope'], 'all')
        self.assertEqual(data[0]['Rule'], 'user-claims')
        self.assertEqual(data[1]['Scope'], 'non-active')
        self.assertEqual(data[1]['Rule'], 'any-authenticated-user')
        # Other fields are preserved intact.
        self.assertEqual(data[0]['ProviderType'], 'OIDC')
        self.assertEqual(data[1]['Status'], 'ENABLING')

    def test_json_output_unknown_enum_renders_verbatim(self):
        api = MagicMock()
        api.list_access_controls.return_value = [
            {
                'EnvironmentName': 'preview',
                'ProviderType': 'OIDC',
                'Rule': {'FutureRule': {}},
                'Scope': 'FUTURE_SCOPE',
                'Status': 'ENABLED',
                'EnabledAt': '2025-01-15',
            },
        ]
        rc, stdout, _, _ = self._run(
            parsed_globals=_make_parsed_globals('json'), api_mock=api
        )
        self.assertEqual(rc, 0)
        data = json.loads(stdout)
        self.assertEqual(data[0]['Scope'], 'FUTURE_SCOPE')
        self.assertEqual(data[0]['Rule'], 'FutureRule')

    def test_max_results_passed_through(self):
        rc, stdout, stderr, api = self._run(
            parsed_args=_make_parsed_args(max_results=50)
        )
        self.assertEqual(rc, 0)
        api.list_access_controls.assert_called_once_with(
            'my-app', max_results=50
        )

    def test_max_results_out_of_range_rc1(self):
        rc, stdout, stderr, api = self._run(
            parsed_args=_make_parsed_args(max_results=200)
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('between 1 and 100', stderr)
        api.list_access_controls.assert_not_called()

    def test_api_error_rc1(self):
        api = MagicMock()
        api.list_access_controls.side_effect = AmplifyError(
            "App 'my-app' not found."
        )
        rc, stdout, stderr, _ = self._run(api_mock=api)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('not found', stderr)
