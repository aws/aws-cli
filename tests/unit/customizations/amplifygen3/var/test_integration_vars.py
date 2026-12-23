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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.integration_vars`.

Covers:

* No connections -> empty map.
* Single connection without ``KeyOverride`` -> keyed by ``Key``.
* Single connection with ``KeyOverride`` -> keyed by override (NOT by
  the underlying ``Key``).
* Multiple connections -> union of effective keys.
* Mixed ``KeyOverride`` presence within one connection -> each entry
  uses its own effective key.

Both ``AmplifyApiClient.list_integration_connections`` and
``AmplifyApiClient.get_integration_configuration`` are mocked.
``AmplifyError`` from either call is allowed to propagate to the
caller, which is verified by an additional case.
"""

import unittest
from unittest.mock import MagicMock

from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.var.integration_vars import (
    compute_integration_variables,
)


_APP_NAME = 'my-app'
_ENVIRONMENT_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/preview'
)


def _make_api_client(connections, configurations):
    """Return a MagicMock with the two methods primed.

    ``connections`` is the list returned by
    ``list_integration_connections`` and ``configurations`` is a
    ``{IntegrationName -> configuration}`` map dispatched by
    ``get_integration_configuration``.
    """
    api = MagicMock()
    api.list_integration_connections.return_value = connections

    def _lookup(integration_name):
        return configurations.get(integration_name)

    api.get_integration_configuration.side_effect = _lookup
    return api


class TestComputeIntegrationVariables(unittest.TestCase):
    def test_no_connections_returns_empty_map(self):
        api = _make_api_client(connections=[], configurations={})
        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )
        self.assertEqual(result, {})
        api.list_integration_connections.assert_called_once_with(
            environment_arn=_ENVIRONMENT_ARN,
        )
        api.get_integration_configuration.assert_not_called()

    def test_single_connection_without_key_override_keyed_by_key(self):
        connections = [{'IntegrationName': 'uploads'}]
        configurations = {
            'uploads': {
                'IntegrationName': 'uploads',
                'IntegrationId': 'int-uploads-1',
                'EnvironmentVariables': [
                    {'Key': 'BUCKET_NAME'},
                ],
            },
        }
        api = _make_api_client(connections, configurations)

        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )

        self.assertEqual(
            result,
            {
                'BUCKET_NAME': {
                    'Key': 'BUCKET_NAME',
                    'Value': None,
                    'Type': None,
                    'IntegrationName': 'uploads',
                    'IntegrationId': 'int-uploads-1',
                },
            },
        )
        api.get_integration_configuration.assert_called_once_with(
            'uploads',
        )

    def test_single_connection_with_key_override_keyed_by_override(self):
        # When --prefix=ANALYTICS is used at integration-create time,
        # each entry gets a KeyOverride (e.g. ANALYTICS_BUCKET_NAME)
        # and that's the name that lands in the env. The result must
        # be keyed by the override -- NOT the underlying Key.
        connections = [{'IntegrationName': 'analytics'}]
        configurations = {
            'analytics': {
                'IntegrationName': 'analytics',
                'IntegrationId': 'int-analytics-1',
                'EnvironmentVariables': [
                    {
                        'Key': 'BUCKET_NAME',
                        'KeyOverride': 'ANALYTICS_BUCKET_NAME',
                    },
                ],
            },
        }
        api = _make_api_client(connections, configurations)

        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )

        # The override is the key.
        self.assertIn('ANALYTICS_BUCKET_NAME', result)
        # The underlying Key is NOT a key in the result map.
        self.assertNotIn('BUCKET_NAME', result)
        self.assertEqual(
            result['ANALYTICS_BUCKET_NAME'],
            {
                'Key': 'ANALYTICS_BUCKET_NAME',
                'Value': None,
                'Type': None,
                'IntegrationName': 'analytics',
                'IntegrationId': 'int-analytics-1',
            },
        )

    def test_multiple_connections_union_of_effective_keys(self):
        connections = [
            {'IntegrationName': 'uploads'},
            {'IntegrationName': 'database'},
        ]
        configurations = {
            'uploads': {
                'IntegrationName': 'uploads',
                'IntegrationId': 'int-uploads-1',
                'EnvironmentVariables': [
                    {'Key': 'BUCKET_NAME'},
                    {'Key': 'BUCKET_REGION'},
                ],
            },
            'database': {
                'IntegrationName': 'database',
                'IntegrationId': 'int-database-1',
                'EnvironmentVariables': [
                    {'Key': 'DATABASE_HOST'},
                    {
                        'Key': 'DATABASE_PORT',
                        'KeyOverride': 'PRIMARY_DB_PORT',
                    },
                ],
            },
        }
        api = _make_api_client(connections, configurations)

        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )

        self.assertEqual(
            set(result.keys()),
            {
                'BUCKET_NAME',
                'BUCKET_REGION',
                'DATABASE_HOST',
                'PRIMARY_DB_PORT',
            },
        )
        self.assertEqual(result['BUCKET_NAME']['IntegrationName'], 'uploads')
        self.assertEqual(result['BUCKET_REGION']['IntegrationName'], 'uploads')
        self.assertEqual(
            result['DATABASE_HOST']['IntegrationName'], 'database'
        )
        self.assertEqual(
            result['PRIMARY_DB_PORT']['IntegrationName'], 'database'
        )
        self.assertEqual(
            result['PRIMARY_DB_PORT']['IntegrationId'],
            'int-database-1',
        )
        # The underlying Key for the overridden entry is NOT a key.
        self.assertNotIn('DATABASE_PORT', result)
        self.assertEqual(
            api.get_integration_configuration.call_count,
            2,
        )

    def test_mixed_key_override_within_one_connection(self):
        # Within a single integration, some entries have KeyOverride
        # and some do not. Each entry independently picks its
        # effective key.
        connections = [{'IntegrationName': 'mixed'}]
        configurations = {
            'mixed': {
                'IntegrationName': 'mixed',
                'IntegrationId': 'int-mixed-1',
                'EnvironmentVariables': [
                    {'Key': 'PLAIN_KEY'},
                    {
                        'Key': 'OVERRIDDEN_KEY',
                        'KeyOverride': 'PREFIX_OVERRIDDEN_KEY',
                    },
                    # Empty-string KeyOverride: ``or`` short-circuits to
                    # the underlying Key, matching the documented
                    # ``KeyOverride or Key`` rule.
                    {'Key': 'EMPTY_OVERRIDE', 'KeyOverride': ''},
                ],
            },
        }
        api = _make_api_client(connections, configurations)

        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )

        self.assertEqual(
            set(result.keys()),
            {'PLAIN_KEY', 'PREFIX_OVERRIDDEN_KEY', 'EMPTY_OVERRIDE'},
        )
        self.assertNotIn('OVERRIDDEN_KEY', result)
        self.assertEqual(
            result['PLAIN_KEY'],
            {
                'Key': 'PLAIN_KEY',
                'Value': None,
                'Type': None,
                'IntegrationName': 'mixed',
                'IntegrationId': 'int-mixed-1',
            },
        )
        self.assertEqual(
            result['PREFIX_OVERRIDDEN_KEY'],
            {
                'Key': 'PREFIX_OVERRIDDEN_KEY',
                'Value': None,
                'Type': None,
                'IntegrationName': 'mixed',
                'IntegrationId': 'int-mixed-1',
            },
        )
        self.assertEqual(
            result['EMPTY_OVERRIDE'],
            {
                'Key': 'EMPTY_OVERRIDE',
                'Value': None,
                'Type': None,
                'IntegrationName': 'mixed',
                'IntegrationId': 'int-mixed-1',
            },
        )

    def test_entry_type_is_carried(self):
        # A custom integration can contribute a SENSITIVE variable. Its
        # Type is carried so var list masks it like a user secret.
        connections = [{'IntegrationName': 'payments'}]
        configurations = {
            'payments': {
                'IntegrationName': 'payments',
                'IntegrationId': 'int-payments-1',
                'EnvironmentVariables': [
                    {'Key': 'API_KEY', 'Type': 'SENSITIVE'},
                    {
                        'Key': 'API_URL',
                        'Value': 'https://x',
                        'Type': 'PLAINTEXT',
                    },
                ],
            },
        }
        api = _make_api_client(connections, configurations)

        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )

        self.assertEqual(result['API_KEY']['Type'], 'SENSITIVE')
        self.assertIsNone(result['API_KEY']['Value'])
        self.assertEqual(result['API_URL']['Type'], 'PLAINTEXT')

    def test_amplify_error_from_list_propagates(self):
        api = MagicMock()
        api.list_integration_connections.side_effect = AmplifyError(
            'Failed to list integration connections: boom'
        )
        with self.assertRaises(AmplifyError) as ctx:
            compute_integration_variables(
                api,
                _APP_NAME,
                _ENVIRONMENT_ARN,
            )
        self.assertIn('Failed to list', str(ctx.exception))
        api.get_integration_configuration.assert_not_called()

    def test_amplify_error_from_get_configuration_propagates(self):
        connections = [{'IntegrationName': 'uploads'}]
        api = MagicMock()
        api.list_integration_connections.return_value = connections
        api.get_integration_configuration.side_effect = AmplifyError(
            'Authentication failed: bad token'
        )
        with self.assertRaises(AmplifyError) as ctx:
            compute_integration_variables(
                api,
                _APP_NAME,
                _ENVIRONMENT_ARN,
            )
        self.assertIn('Authentication failed', str(ctx.exception))

    def test_missing_configuration_is_skipped(self):
        # Race condition documented in the helper's docstring: an
        # integration is deleted between the connection listing and
        # the configuration fetch, so ``get_integration_configuration``
        # returns ``None``. The skip-and-continue branch must not
        # raise and must not contribute keys for that integration --
        # the env will lose those rows on the next deploy anyway.
        connections = [
            {'IntegrationName': 'gone'},
            {'IntegrationName': 'still-here'},
        ]
        configurations = {
            # 'gone' is intentionally absent -> dispatch returns None.
            'still-here': {
                'IntegrationName': 'still-here',
                'IntegrationId': 'int-still-here-1',
                'EnvironmentVariables': [{'Key': 'KEEP_ME'}],
            },
        }
        api = _make_api_client(connections, configurations)

        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )

        # Only the surviving integration's keys land in the result.
        self.assertEqual(set(result.keys()), {'KEEP_ME'})
        self.assertEqual(
            result['KEEP_ME']['IntegrationName'],
            'still-here',
        )

    def test_configuration_without_integration_id_falls_back_to_empty_string(
        self,
    ):
        # A stored integration record may have no ``IntegrationId``.
        # ``compute_integration_variables`` must treat
        # the field as optional rather than crashing with a
        # ``KeyError`` after a 200 response.
        connections = [{'IntegrationName': 'buckett'}]
        configurations = {
            'buckett': {
                'IntegrationName': 'buckett',
                # NOTE: 'IntegrationId' is intentionally absent.
                'EnvironmentVariables': [{'Key': 'BUCKET_NAME'}],
            },
        }
        api = _make_api_client(connections, configurations)

        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )

        self.assertEqual(set(result.keys()), {'BUCKET_NAME'})
        self.assertEqual(
            result['BUCKET_NAME']['IntegrationName'],
            'buckett',
        )
        self.assertEqual(result['BUCKET_NAME']['IntegrationId'], '')


class TestValuePropagation(unittest.TestCase):
    """Pin: ``compute_integration_variables`` carries the resolved
    ``Value`` from each ``EnvironmentVariable`` entry through to the
    aggregator's output, so consumers (e.g. ``amplifygen3 var download``)
    can write the value into a dotenv file without re-fetching the
    configuration.

    The Smithy ``EnvironmentVariableList`` output shape declares
    ``Value`` as ``@required``; older records produced before the
    field's introduction may omit it, so the helper falls back to
    ``None`` rather than raising. The fall-back behavior is also
    pinned here so a future schema change does not silently surface
    a ``KeyError``.
    """

    def test_resolved_value_is_carried_through(self):
        connections = [{'IntegrationName': 'uploads'}]
        configurations = {
            'uploads': {
                'IntegrationName': 'uploads',
                'IntegrationId': 'int-uploads-1',
                'EnvironmentVariables': [
                    {
                        'Key': 'BUCKET_NAME',
                        'Value': 'amplify-buckett-1234567890',
                    },
                ],
            },
        }
        api = _make_api_client(connections, configurations)

        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )

        self.assertEqual(
            result['BUCKET_NAME']['Value'],
            'amplify-buckett-1234567890',
        )

    def test_missing_value_defaults_to_none(self):
        connections = [{'IntegrationName': 'uploads'}]
        configurations = {
            'uploads': {
                'IntegrationName': 'uploads',
                'IntegrationId': 'int-uploads-1',
                # No ``Value`` field on the entry.
                'EnvironmentVariables': [{'Key': 'BUCKET_NAME'}],
            },
        }
        api = _make_api_client(connections, configurations)

        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )

        self.assertIsNone(result['BUCKET_NAME']['Value'])

    def test_value_uses_effective_key_when_overridden(self):
        # When KeyOverride renames the entry, the resolved Value
        # still attaches to the override-keyed result entry --
        # the override only affects the dict key, never the Value.
        connections = [{'IntegrationName': 'analytics'}]
        configurations = {
            'analytics': {
                'IntegrationName': 'analytics',
                'IntegrationId': 'int-analytics-1',
                'EnvironmentVariables': [
                    {
                        'Key': 'BUCKET_NAME',
                        'KeyOverride': 'ANALYTICS_BUCKET_NAME',
                        'Value': 'analytics-bucket-7777',
                    },
                ],
            },
        }
        api = _make_api_client(connections, configurations)

        result = compute_integration_variables(
            api,
            _APP_NAME,
            _ENVIRONMENT_ARN,
        )

        self.assertEqual(
            result['ANALYTICS_BUCKET_NAME']['Value'],
            'analytics-bucket-7777',
        )


if __name__ == '__main__':
    unittest.main()
