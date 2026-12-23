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
import sys
import unittest
from datetime import datetime
from io import StringIO
from unittest.mock import MagicMock

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.logs.deployment import (
    check_environment_mismatch,
    resolve_deployment_active,
    resolve_deployment_by_id,
    resolve_deployment_latest,
)


# ---------------------------------------------------------------------------
# resolve_deployment_by_id
# ---------------------------------------------------------------------------


class TestResolveDeploymentById(unittest.TestCase):
    def test_returns_list_with_deployment_when_found(self):
        api = MagicMock()
        dep = {'DeploymentId': 'd1', 'EnvironmentName': 'preview'}
        api.get_deployment.return_value = dep
        result = resolve_deployment_by_id(api, 'proj', 'd1', 'preview')
        self.assertEqual(result, [dep])

    def test_raises_when_not_found(self):
        api = MagicMock()
        api.get_deployment.return_value = None
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            resolve_deployment_by_id(api, 'proj', 'missing', 'preview')
        self.assertIn("Deployment 'missing' not found", str(ctx.exception))
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)

    def test_passes_app_env_and_id_to_api(self):
        api = MagicMock()
        api.get_deployment.return_value = {'DeploymentId': 'd1'}
        resolve_deployment_by_id(api, 'myapp', 'd1', 'production')
        api.get_deployment.assert_called_once_with('myapp', 'production', 'd1')


# ---------------------------------------------------------------------------
# resolve_deployment_latest
# ---------------------------------------------------------------------------


class TestResolveDeploymentLatest(unittest.TestCase):
    def test_returns_list_with_latest_deployment(self):
        api = MagicMock()
        api.list_deployments.return_value = [
            {'DeploymentId': 'd1', 'CreatedAt': '2026-01-01T00:00:00Z'},
            {'DeploymentId': 'd3', 'CreatedAt': '2026-03-01T00:00:00Z'},
            {'DeploymentId': 'd2', 'CreatedAt': '2026-02-01T00:00:00Z'},
        ]
        result = resolve_deployment_latest(api, 'proj', 'preview')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['DeploymentId'], 'd3')

    def test_picks_by_timestamp_not_by_api_order(self):
        # The old code read a 'created_at' key no response shape carries,
        # so every candidate scored equal and max() returned whichever the
        # service listed first. Asserted both orderings: a selection driven
        # by list order cannot satisfy both.
        wire = [
            {'DeploymentId': 'oldest', 'CreatedAt': '2026-01-01T00:00:00Z'},
            {'DeploymentId': 'middle', 'CreatedAt': '2026-06-01T00:00:00Z'},
            {'DeploymentId': 'newest', 'CreatedAt': '2026-08-31T00:00:00Z'},
        ]
        api = MagicMock()
        for ordering in (wire, list(reversed(wire))):
            api.list_deployments.return_value = ordering
            picked = resolve_deployment_latest(api, 'proj', 'preview')[0]
            self.assertEqual(picked['DeploymentId'], 'newest')

    def test_latest_ignores_status(self):
        # An in-progress or failed deployment is still the latest; that is
        # what lets `logs get --log-type build` show the build in flight.
        api = MagicMock()
        api.list_deployments.return_value = [
            {
                'DeploymentId': 'done',
                'Status': 'SUCCEEDED',
                'CreatedAt': '2026-01-01T00:00:00Z',
            },
            {
                'DeploymentId': 'running',
                'Status': 'IN_PROGRESS',
                'CreatedAt': '2026-08-31T00:00:00Z',
            },
        ]
        picked = resolve_deployment_latest(api, 'proj', 'preview')[0]
        self.assertEqual(picked['DeploymentId'], 'running')

    def test_datetime_timestamps_compare_without_error(self):
        # botocore parses Timestamp shapes into datetime, so the sort key
        # must never compare a value against a string default.
        api = MagicMock()
        api.list_deployments.return_value = [
            {'DeploymentId': 'd1', 'CreatedAt': datetime(2026, 1, 1)},
            {'DeploymentId': 'd2', 'CreatedAt': datetime(2026, 8, 31)},
        ]
        picked = resolve_deployment_latest(api, 'proj', 'preview')[0]
        self.assertEqual(picked['DeploymentId'], 'd2')

    def test_missing_timestamp_loses_to_a_dated_record(self):
        api = MagicMock()
        api.list_deployments.return_value = [
            {'DeploymentId': 'dated', 'CreatedAt': datetime(2026, 1, 1)},
            {'DeploymentId': 'undated'},
        ]
        picked = resolve_deployment_latest(api, 'proj', 'preview')[0]
        self.assertEqual(picked['DeploymentId'], 'dated')

    def test_all_timestamps_missing_does_not_raise(self):
        api = MagicMock()
        api.list_deployments.return_value = [
            {'DeploymentId': 'a'},
            {'DeploymentId': 'b'},
        ]
        picked = resolve_deployment_latest(api, 'proj', 'preview')[0]
        self.assertEqual(picked['DeploymentId'], 'a')

    def test_raises_when_no_deployments(self):
        api = MagicMock()
        api.list_deployments.return_value = []
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            resolve_deployment_latest(api, 'proj', 'preview')
        self.assertIn('No deployments found', str(ctx.exception))
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)

    def test_passes_env_to_list_deployments(self):
        api = MagicMock()
        api.list_deployments.return_value = [
            {'DeploymentId': 'd1', 'CreatedAt': '2026-01-01T00:00:00Z'},
        ]
        resolve_deployment_latest(api, 'proj', 'production')
        api.list_deployments.assert_called_once_with(
            'proj',
            environment='production',
        )


# ---------------------------------------------------------------------------
# resolve_deployment_active
# ---------------------------------------------------------------------------


class TestResolveDeploymentActive(unittest.TestCase):
    def _make_aliases(self, *deployment_ids, alias_type='ENVIRONMENT'):
        """Return a list with one alias of the given type."""
        return [
            {
                'AliasName': 'env-alias',
                'Type': alias_type,
                'RoutingConfig': [
                    {
                        'DeploymentId': dep_id,
                        'Weight': 100 // len(deployment_ids),
                    }
                    for dep_id in deployment_ids
                ],
            }
        ]

    def test_single_active_deployment_returned(self):
        api = MagicMock()
        api.list_aliases.return_value = self._make_aliases('dep-1')
        api.get_deployment.return_value = {'DeploymentId': 'dep-1'}
        result = resolve_deployment_active(api, 'proj', 'preview')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['DeploymentId'], 'dep-1')

    def test_multiple_active_deployments_all_returned(self):
        api = MagicMock()
        api.list_aliases.return_value = self._make_aliases('dep-1', 'dep-2')
        api.get_deployment.side_effect = [
            {'DeploymentId': 'dep-1'},
            {'DeploymentId': 'dep-2'},
        ]
        result = resolve_deployment_active(api, 'proj', 'preview')
        self.assertEqual(len(result), 2)

    def test_filters_for_environment_type_alias(self):
        api = MagicMock()
        # Two aliases: only the ENVIRONMENT one should be used.
        api.list_aliases.return_value = [
            {
                'AliasName': 'branch-alias',
                'Type': 'BRANCH',
                'RoutingConfig': [{'DeploymentId': 'dep-branch'}],
            },
            {
                'AliasName': 'env-alias',
                'Type': 'ENVIRONMENT',
                'RoutingConfig': [{'DeploymentId': 'dep-env'}],
            },
        ]
        api.get_deployment.return_value = {'DeploymentId': 'dep-env'}
        result = resolve_deployment_active(api, 'proj', 'preview')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['DeploymentId'], 'dep-env')
        api.get_deployment.assert_called_once_with(
            'proj', 'preview', 'dep-env'
        )

    def test_raises_when_no_environment_type_alias(self):
        api = MagicMock()
        # Only BRANCH aliases, no ENVIRONMENT alias.
        api.list_aliases.return_value = self._make_aliases(
            'dep-1', alias_type='BRANCH'
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            resolve_deployment_active(api, 'proj', 'preview')
        self.assertIn('No active environment alias found', str(ctx.exception))
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)

    def test_raises_when_alias_list_empty(self):
        api = MagicMock()
        api.list_aliases.return_value = []
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            resolve_deployment_active(api, 'proj', 'preview')
        self.assertIn('No active environment alias found', str(ctx.exception))

    def test_raises_when_list_aliases_raises_not_found(self):
        api = MagicMock()
        api.list_aliases.side_effect = AmplifyResourceNotFoundError(
            'not found'
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            resolve_deployment_active(api, 'proj', 'preview')
        self.assertIn("not found", str(ctx.exception).lower())
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)

    def test_raises_when_routing_config_empty(self):
        api = MagicMock()
        api.list_aliases.return_value = [
            {
                'AliasName': 'env-alias',
                'Type': 'ENVIRONMENT',
                'RoutingConfig': [],
            }
        ]
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            resolve_deployment_active(api, 'proj', 'preview')
        self.assertIn('no routing config', str(ctx.exception))
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)

    def test_raises_when_routing_config_missing(self):
        api = MagicMock()
        api.list_aliases.return_value = [
            {
                'AliasName': 'env-alias',
                'Type': 'ENVIRONMENT',
            }
        ]
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            resolve_deployment_active(api, 'proj', 'preview')
        self.assertIn('no routing config', str(ctx.exception))

    def test_skips_entries_with_no_deployment_id(self):
        api = MagicMock()
        api.list_aliases.return_value = [
            {
                'AliasName': 'env-alias',
                'Type': 'ENVIRONMENT',
                'RoutingConfig': [
                    {'Weight': 100},  # missing DeploymentId
                    {'DeploymentId': 'dep-1', 'Weight': 0},
                ],
            }
        ]
        api.get_deployment.return_value = {'DeploymentId': 'dep-1'}
        result = resolve_deployment_active(api, 'proj', 'preview')
        self.assertEqual(len(result), 1)

    def test_raises_when_all_deployment_fetches_return_none(self):
        api = MagicMock()
        api.list_aliases.return_value = self._make_aliases('dep-1')
        api.get_deployment.return_value = None
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            resolve_deployment_active(api, 'proj', 'preview')
        self.assertIn('Could not resolve', str(ctx.exception))
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)


# ---------------------------------------------------------------------------
# check_environment_mismatch
# ---------------------------------------------------------------------------


class TestCheckEnvironmentMismatch(unittest.TestCase):
    @staticmethod
    def _check(deployment, requested_env):
        """Run the check with stderr captured; return (actual, stderr)."""
        captured = StringIO()
        old_stderr, sys.stderr = sys.stderr, captured
        try:
            actual = check_environment_mismatch(deployment, requested_env)
        finally:
            sys.stderr = old_stderr
        return actual, captured.getvalue()

    def test_prints_warning_on_mismatch(self):
        # Wire spelling. Against the old 'environment' read this warning
        # could never fire, whatever the deployment actually said.
        actual, output = self._check(
            {'DeploymentId': 'd1', 'EnvironmentName': 'production'},
            'preview',
        )
        self.assertIn('Warning', output)
        self.assertIn('d1', output)
        self.assertIn('production', output)
        self.assertIn('preview', output)
        self.assertEqual(actual, 'production')

    def test_no_output_when_environments_match(self):
        actual, output = self._check(
            {'DeploymentId': 'd1', 'EnvironmentName': 'preview'},
            'preview',
        )
        self.assertEqual(output, '')
        self.assertEqual(actual, 'preview')

    def test_returns_actual_environment_for_log_group_resolution(self):
        # The return value picks the log group, so returning the requested
        # env on a mismatch meant silently reading the wrong group.
        actual, _ = self._check(
            {'DeploymentId': 'd1', 'EnvironmentName': 'production'},
            'preview',
        )
        self.assertEqual(actual, 'production')

    def test_defaults_to_requested_env_when_key_missing(self):
        actual, output = self._check({'DeploymentId': 'd1'}, 'preview')
        self.assertEqual(actual, 'preview')
        self.assertEqual(output, '')

    def test_empty_environment_name_is_not_reported_as_a_mismatch(self):
        actual, output = self._check(
            {'DeploymentId': 'd1', 'EnvironmentName': ''},
            'preview',
        )
        self.assertEqual(actual, 'preview')
        self.assertEqual(output, '')


if __name__ == '__main__':
    unittest.main()
