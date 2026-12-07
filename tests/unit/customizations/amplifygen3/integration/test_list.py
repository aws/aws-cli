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
import io
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
)
from awscli.customizations.amplifygen3.integration import (
    IntegrationListCommand,
)


# One integration, for the tests that need the table rather than the
# empty-state sentence.
_UPLOADS = {
    'IntegrationName': 'uploads',
    'IntegrationTypeId': 'aws:s3:bucket',
    'CreatedAt': '2026-04-27T12:34:56Z',
}


class TestIntegrationListCommand(unittest.TestCase):
    """End-to-end tests for IntegrationListCommand._run_main.

    Mocks AmplifyApiClient at the module import site and asserts on
    return codes, stdout/stderr content, and the arguments passed to
    the wrapper.
    """

    def _make_parsed_globals(self, output=None):
        g = MagicMock()
        g.region = 'us-east-1'
        g.endpoint_url = None
        # Default AWS CLI globals expose `output` (not `json`) — see
        # datapipeline/dynamodb/eks/lightsail. The design uses this form.
        g.output = output
        # Real parsed_globals always carry these; a bare
        # MagicMock would make `query` a truthy Mock.
        g.query = None
        g.color = 'off'
        return g

    def _run(
        self,
        integrations=None,
        side_effect=None,
        parsed_globals=None,
        connections=None,
        connections_side_effect=None,
    ):
        """Patch AmplifyApiClient, run _run_main, capture stdout/stderr.

        ``connections`` are the ``ListIntegrationConnections`` summaries
        the stub returns (default: none), which drive the APPS column.
        """
        cmd = IntegrationListCommand(MagicMock())
        parsed_args = MagicMock()
        parsed_globals = parsed_globals or self._make_parsed_globals()

        with patch(
            'awscli.customizations.amplifygen3.integration.list.AmplifyApiClient'
        ) as mock_client_cls:
            api = mock_client_cls.return_value
            if side_effect is not None:
                api.list_integration_configurations.side_effect = side_effect
            else:
                api.list_integration_configurations.return_value = (
                    integrations or []
                )
            if connections_side_effect is not None:
                api.list_integration_connections.side_effect = (
                    connections_side_effect
                )
            else:
                api.list_integration_connections.return_value = (
                    connections or []
                )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(parsed_args, parsed_globals)
            return rc, stdout.getvalue(), stderr.getvalue(), mock_client_cls

    # ------------------------------------------------------------------
    # Happy path
    # ------------------------------------------------------------------

    def test_happy_path_returns_rc_0(self):
        integrations = [
            {
                'IntegrationName': 'uploads',
                'IntegrationTypeId': 'aws:s3:bucket',
                'CreatedAt': '2026-04-27T12:34:56Z',
            },
            {
                'IntegrationName': 'analytics-db',
                'IntegrationTypeId': 'aws:s3:bucket',
                'CreatedAt': '2026-03-12T08:00:00Z',
            },
        ]
        rc, stdout, stderr, _ = self._run(integrations=integrations)
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_happy_path_output_contains_both_names(self):
        integrations = [
            {
                'IntegrationName': 'uploads',
                'IntegrationTypeId': 'aws:s3:bucket',
                'CreatedAt': '2026-04-27T12:34:56Z',
            },
            {
                'IntegrationName': 'analytics-db',
                'IntegrationTypeId': 'aws:s3:bucket',
                'CreatedAt': '2026-03-12T08:00:00Z',
            },
        ]
        _, stdout, _, _ = self._run(integrations=integrations)
        self.assertIn('uploads', stdout)
        self.assertIn('analytics-db', stdout)

    def test_happy_path_output_contains_headers(self):
        _, stdout, _, _ = self._run(integrations=[_UPLOADS])
        self.assertIn('NAME', stdout)
        self.assertIn('TYPE', stdout)
        self.assertIn('UPDATED AT', stdout)
        self.assertIn('APPS', stdout)

    def test_created_column_is_not_rendered(self):
        # The date column reports UpdatedAt now, not CreatedAt.
        _, stdout, _, _ = self._run(integrations=[_UPLOADS])
        self.assertNotIn('CREATED', stdout)

    def test_happy_path_output_contains_the_integration_type(self):
        integrations = [
            {
                'IntegrationName': 'uploads',
                'IntegrationTypeId': 'aws:s3:bucket',
                'CreatedAt': '2026-04-27T12:34:56Z',
            },
        ]
        _, stdout, _, _ = self._run(integrations=integrations)
        self.assertIn('aws:s3:bucket', stdout)

    def test_updated_is_formatted_as_every_other_list(self):
        integrations = [
            {
                'IntegrationName': 'uploads',
                'IntegrationTypeId': 'aws:s3:bucket',
                'CreatedAt': '2026-03-12T08:00:00Z',
                'UpdatedAt': '2026-04-27T12:34:56Z',
            },
        ]
        with patch(
            'awscli.customizations.amplifygen3.integration.list'
            '.format_timestamp',
            side_effect=lambda v: f'<{v}>',
        ):
            _, stdout, _, _ = self._run(integrations=integrations)
        self.assertIn('<2026-04-27T12:34:56Z>', stdout)

    def test_updated_falls_back_to_created(self):
        integrations = [
            {
                'IntegrationName': 'uploads',
                'IntegrationTypeId': 'aws:s3:bucket',
                'CreatedAt': '2026-03-12T08:00:00Z',
            },
        ]
        with patch(
            'awscli.customizations.amplifygen3.integration.list'
            '.format_timestamp',
            side_effect=lambda v: f'<{v}>',
        ):
            _, stdout, _, _ = self._run(integrations=integrations)
        self.assertIn('<2026-03-12T08:00:00Z>', stdout)

    def test_date_column_reports_updated_not_created(self):
        # Both timestamps present and different, so the assertion cannot
        # pass by coincidence.
        integrations = [
            {
                'IntegrationName': 'uploads',
                'IntegrationTypeId': 'aws:s3:bucket',
                'CreatedAt': '2020-01-01T00:00:00Z',
                'UpdatedAt': '2026-04-27T12:34:56Z',
            },
        ]
        _, stdout, _, _ = self._run(integrations=integrations)
        self.assertIn('2026-04-27', stdout)
        self.assertNotIn('2020-01-01', stdout)

    def test_happy_path_instantiates_client_with_session_and_globals(self):
        globals_ = self._make_parsed_globals()
        globals_.region = 'us-west-2'
        globals_.endpoint_url = 'https://example.invalid'
        _, _, _, mock_client_cls = self._run(parsed_globals=globals_)
        # The client is instantiated with session + region + endpoint.
        _, kwargs = mock_client_cls.call_args
        self.assertEqual(kwargs.get('region_name'), 'us-west-2')
        self.assertEqual(kwargs.get('endpoint_url'), 'https://example.invalid')

    # ------------------------------------------------------------------
    # Empty list
    # ------------------------------------------------------------------

    def test_empty_list_returns_rc_0(self):
        rc, _, stderr, _ = self._run(integrations=[])
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_empty_list_says_there_are_no_integrations(self):
        rc, stdout, _, _ = self._run(integrations=[])
        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout,
            'No integrations found in this account and region.\n'
            "Connect one with 'aws amplifygen3 integration connect TYPE'.\n",
        )
        self.assertNotIn('NAME', stdout)

    # ------------------------------------------------------------------
    # JSON output
    # ------------------------------------------------------------------

    def test_json_output_emits_integrations_wrapper(self):
        import json as _json

        integrations = [
            {
                'IntegrationName': 'uploads',
                'IntegrationTypeId': 'aws:s3:bucket',
                'IntegrationArn': (
                    'arn:aws:amplifygen3:us-east-1:123456789012:'
                    'integration-configuration/uploads'
                ),
                'ResourceConfiguration': {
                    'S3': {'BucketArn': 'arn:aws:s3:::my-bucket'}
                },
                'CreatedAt': '2026-04-27T12:34:56Z',
            },
        ]
        rc, stdout, _, _ = self._run(
            integrations=integrations,
            parsed_globals=self._make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = _json.loads(stdout)
        # Top-level shape: {"integrations": [...]} with the raw service object
        # preserved (no flattening) plus the derived Apps column.
        self.assertEqual(list(parsed.keys()), ['integrations'])
        self.assertEqual(len(parsed['integrations']), 1)
        self.assertEqual(
            parsed['integrations'][0],
            {**integrations[0], 'Apps': []},
        )

    def test_json_output_does_not_mutate_the_caller_summaries(self):
        # The command annotates copies; the objects the API client
        # returned must come back unchanged.
        integrations = [
            {
                'IntegrationName': 'uploads',
                'IntegrationTypeId': 'aws:s3:bucket',
                'UpdatedAt': '2026-04-27T12:34:56Z',
            },
        ]
        self._run(
            integrations=integrations,
            parsed_globals=self._make_parsed_globals(output='json'),
        )
        self.assertNotIn('Apps', integrations[0])

    def test_json_output_empty_list(self):
        import json as _json

        rc, stdout, _, _ = self._run(
            integrations=[],
            parsed_globals=self._make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(_json.loads(stdout), {'integrations': []})

    # ------------------------------------------------------------------
    # Error path
    # ------------------------------------------------------------------

    def test_amplify_error_returns_rc_1(self):
        rc, _, _, _ = self._run(
            side_effect=AmplifyError('Authentication failed: bad creds'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)

    def test_amplify_error_message_written_to_stderr(self):
        rc, stdout, stderr, _ = self._run(
            side_effect=AmplifyError('Authentication failed: bad creds'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed: bad creds', stderr)
        # Nothing goes to stdout on the error path.
        self.assertEqual(stdout, '')


def _connection(integration_name, app, env='preview'):
    """An ``IntegrationConnectionSummary`` wired to one app environment."""
    return {
        'ConnectionId': f'conn-{integration_name}-{app}-{env}',
        'IntegrationName': integration_name,
        'EnvironmentArn': (
            f'arn:aws:amplifygen3:us-east-1:123456789012:'
            f'app/{app}/environment/{env}'
        ),
    }


class TestConnectedAppsColumn(unittest.TestCase):
    """The APPS column lists the apps each integration is connected to,
    resolved from one account-scoped ``ListIntegrationConnections`` call.
    """

    _run = TestIntegrationListCommand._run
    _make_parsed_globals = TestIntegrationListCommand._make_parsed_globals

    _INTEGRATIONS = [
        {
            'IntegrationName': 'uploads',
            'IntegrationTypeId': 'aws:s3:bucket',
            'UpdatedAt': '2026-04-27T12:34:56Z',
        },
        {
            'IntegrationName': 'unused',
            'IntegrationTypeId': 'aws:s3:bucket',
            'UpdatedAt': '2026-04-27T12:34:56Z',
        },
    ]

    def test_connected_app_is_rendered(self):
        _, stdout, _, _ = self._run(
            integrations=self._INTEGRATIONS,
            connections=[_connection('uploads', 'my-app')],
        )
        row = [ln for ln in stdout.splitlines() if 'uploads' in ln][0]
        self.assertIn('my-app', row)

    def test_integration_with_no_connections_renders_a_dash(self):
        # A known "nothing connected" state, distinct from a blank cell
        # meaning "unknown".
        _, stdout, _, _ = self._run(
            integrations=self._INTEGRATIONS,
            connections=[_connection('uploads', 'my-app')],
        )
        row = [ln for ln in stdout.splitlines() if 'unused' in ln][0]
        self.assertTrue(row.rstrip().endswith('-'))

    def test_multiple_apps_are_comma_separated_and_sorted(self):
        _, stdout, _, _ = self._run(
            integrations=self._INTEGRATIONS,
            connections=[
                _connection('uploads', 'zeta'),
                _connection('uploads', 'alpha'),
            ],
        )
        row = [ln for ln in stdout.splitlines() if 'uploads' in ln][0]
        self.assertIn('alpha, zeta', row)

    def test_same_app_across_environments_is_listed_once(self):
        # The column answers "which apps use this?", not "how many
        # environments?".
        _, stdout, _, _ = self._run(
            integrations=self._INTEGRATIONS,
            connections=[
                _connection('uploads', 'my-app', 'preview'),
                _connection('uploads', 'my-app', 'production'),
            ],
        )
        row = [ln for ln in stdout.splitlines() if 'uploads' in ln][0]
        self.assertEqual(row.count('my-app'), 1)

    def test_apps_reach_structured_output(self):
        import json as _json

        _, stdout, _, _ = self._run(
            integrations=self._INTEGRATIONS,
            connections=[_connection('uploads', 'my-app')],
            parsed_globals=self._make_parsed_globals(output='json'),
        )
        by_name = {
            e['IntegrationName']: e
            for e in _json.loads(stdout)['integrations']
        }
        self.assertEqual(by_name['uploads']['Apps'], ['my-app'])
        self.assertEqual(by_name['unused']['Apps'], [])

    def test_listing_costs_one_connections_call_regardless_of_count(self):
        # Account-scoped, so the cost stays constant as integrations are
        # added -- the reason the column is unconditional.
        _, _, _, mock_client_cls = self._run(
            integrations=self._INTEGRATIONS * 5,
            connections=[_connection('uploads', 'my-app')],
        )
        api = mock_client_cls.return_value
        self.assertEqual(api.list_integration_connections.call_count, 1)

    def test_unparseable_environment_arn_falls_back_to_the_raw_arn(self):
        # A malformed payload is surfaced rather than silently dropped.
        _, stdout, _, _ = self._run(
            integrations=self._INTEGRATIONS,
            connections=[
                {
                    'ConnectionId': 'conn-1',
                    'IntegrationName': 'uploads',
                    'EnvironmentArn': 'not-an-arn',
                }
            ],
        )
        row = [ln for ln in stdout.splitlines() if 'uploads' in ln][0]
        self.assertIn('not-an-arn', row)

    def test_connections_failure_propagates(self):
        # A silently incomplete column would be worse than an error.
        rc, stdout, stderr, _ = self._run(
            integrations=self._INTEGRATIONS,
            connections_side_effect=AmplifyError('Throttled'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', stderr)
        self.assertEqual(stdout, '')
