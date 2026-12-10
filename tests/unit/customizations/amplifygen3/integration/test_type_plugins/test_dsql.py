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
"""Tests for
:class:`awscli.customizations.amplifygen3.integration.type_plugins.dsql.DsqlIntegrationPlugin`.
"""

from __future__ import annotations

import io
import unittest
from types import SimpleNamespace

from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.type_plugins.dsql import (
    DsqlIntegrationPlugin,
)


# 26-char lowercase alphanumeric cluster id (server-assigned shape).
_VALID_CLUSTER_ID = 'abcdefghij0123456789klmnop'
_VALID_ARN = f'arn:aws:dsql:us-east-2:123456789012:cluster/{_VALID_CLUSTER_ID}'


class TestIdentityFields(unittest.TestCase):
    def test_type_id(self):
        self.assertEqual(
            DsqlIntegrationPlugin().type_id,
            'aws:dsql:cluster',
        )

    def test_shorthand(self):
        self.assertEqual(DsqlIntegrationPlugin().shorthand, 'dsql')

    def test_supports_resource_config_edit_is_false(self):
        # DSQL's ClusterArn/role are fixed at create time; it
        # inherits the base default so edit rejects --type-config.
        self.assertFalse(
            DsqlIntegrationPlugin().supports_resource_config_edit,
        )

    def test_accepted_config_keys(self):
        self.assertEqual(
            DsqlIntegrationPlugin().accepted_config_keys(),
            frozenset({'id', 'arn', 'database-user'}),
        )

    def test_accepted_config_keys_derives_from_raw_config_typeddict(
        self,
    ):
        """Drift check: ``accepted_config_keys`` is derived from
        :data:`DsqlRawConfig` so the TypedDict is the single source
        of truth."""
        from awscli.customizations.amplifygen3.integration.type_plugins.dsql import (  # noqa: E501
            DsqlRawConfig,
        )

        self.assertEqual(
            DsqlIntegrationPlugin().accepted_config_keys(),
            frozenset(DsqlRawConfig.__annotations__.keys()),
        )


class TestBuildResourceConfigurationFromUserValues(unittest.TestCase):
    def setUp(self):
        self.plugin = DsqlIntegrationPlugin()

    def test_arn_only_defaults_database_user_to_admin(self):
        self.assertEqual(
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': _VALID_ARN},
            ),
            {
                'Dsql': {
                    'ClusterArn': _VALID_ARN,
                    'DatabaseUser': 'admin',
                },
            },
        )

    def test_arn_with_database_user_override(self):
        self.assertEqual(
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': _VALID_ARN, 'database-user': 'reporting'},
            ),
            {
                'Dsql': {
                    'ClusterArn': _VALID_ARN,
                    'DatabaseUser': 'reporting',
                },
            },
        )

    def test_arn_govcloud_partition_accepted(self):
        arn = (
            f'arn:aws-us-gov:dsql:us-gov-west-1:123456789012:'
            f'cluster/{_VALID_CLUSTER_ID}'
        )
        self.assertEqual(
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': arn},
            ),
            {
                'Dsql': {
                    'ClusterArn': arn,
                    'DatabaseUser': 'admin',
                },
            },
        )

    def test_arn_china_partition_accepted(self):
        arn = (
            f'arn:aws-cn:dsql:cn-north-1:123456789012:'
            f'cluster/{_VALID_CLUSTER_ID}'
        )
        self.assertEqual(
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': arn},
            ),
            {
                'Dsql': {
                    'ClusterArn': arn,
                    'DatabaseUser': 'admin',
                },
            },
        )

    def test_id_only_rejected(self):
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'id': _VALID_CLUSTER_ID},
            )
        self.assertEqual(
            str(cm.exception),
            'dsql does not accept --id; pass --arn (the full DSQL '
            'cluster ARN) instead.',
        )

    def test_invalid_arn_wrong_service_raises_validation_error(self):
        bad = f'arn:aws:s3:us-east-1:123456789012:cluster/{_VALID_CLUSTER_ID}'
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': bad},
            )
        self.assertEqual(
            str(cm.exception),
            f"Invalid DSQL cluster ARN: '{bad}'. "
            f"Expected format: arn:<partition>:dsql:<region>:"
            f"<account>:cluster/<26-char-id>.",
        )

    def test_invalid_arn_short_account_raises_validation_error(self):
        # Account segment must be exactly 12 digits.
        bad = f'arn:aws:dsql:us-east-1:1234:cluster/{_VALID_CLUSTER_ID}'
        with self.assertRaises(ValidationError):
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': bad},
            )

    def test_invalid_arn_wrong_resource_kind_raises_validation_error(
        self,
    ):
        bad = (
            f'arn:aws:dsql:us-east-1:123456789012:database/{_VALID_CLUSTER_ID}'
        )
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': bad},
            )
        self.assertIn('Invalid DSQL cluster ARN', str(cm.exception))

    def test_invalid_arn_short_cluster_id_raises_validation_error(
        self,
    ):
        # Cluster ID must be exactly 26 lowercase alphanumeric chars.
        bad = 'arn:aws:dsql:us-east-1:123456789012:cluster/abc'
        with self.assertRaises(ValidationError):
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': bad},
            )

    def test_invalid_arn_uppercase_cluster_id_raises_validation_error(
        self,
    ):
        # Cluster ID is lowercase alphanumeric — uppercase should
        # fail.
        upper_id = 'ABCDEFGHIJ0123456789KLMNOP'
        bad = f'arn:aws:dsql:us-east-1:123456789012:cluster/{upper_id}'
        with self.assertRaises(ValidationError):
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': bad},
            )

    def test_id_and_arn_both_set_raises_mutual_exclusion(self):
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'id': _VALID_CLUSTER_ID, 'arn': _VALID_ARN},
            )
        self.assertEqual(
            str(cm.exception),
            '--id and --arn are mutually exclusive.',
        )

    def test_empty_dict_requires_an_existing_cluster(self):
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {},
            )
        self.assertEqual(
            str(cm.exception),
            'An existing DSQL cluster is required: pass --arn '
            '(arn:<partition>:dsql:<region>:<account>:'
            'cluster/<26-char-id>).',
        )

    def test_database_user_alone_in_edit_backfills_arn_from_current(
        self,
    ):
        """In edit mode the framework supplies the existing service
        ResourceConfiguration; the plugin uses it to backfill the
        ARN when the user changes only ``database-user``."""
        current = {
            'Dsql': {
                'ClusterArn': _VALID_ARN,
                'DatabaseUser': 'admin',
            },
        }
        self.assertEqual(
            self.plugin.build_resource_configuration_from_user_values(
                {'database-user': 'reporting'},
                current_resource_configuration=current,
            ),
            {
                'Dsql': {
                    'ClusterArn': _VALID_ARN,
                    'DatabaseUser': 'reporting',
                },
            },
        )

    def test_database_user_alone_without_current_raises(self):
        """Outside of edit mode (no ``current_resource_configuration``)
        a bare ``database-user`` cannot resolve to a ClusterArn — the
        plugin falls back to the canonical 'pass --arn' error."""
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'database-user': 'reporting'},
            )
        self.assertEqual(
            str(cm.exception),
            'An existing DSQL cluster is required: pass --arn '
            '(arn:<partition>:dsql:<region>:<account>:'
            'cluster/<26-char-id>).',
        )

    def test_arn_and_current_arn_uses_user_supplied_arn(self):
        """When the user supplies ``--arn`` AND the framework
        passes a current record, the user-supplied value wins
        (this is the cluster-replacement path)."""
        new_id = 'zzzzzzzzzz0123456789klmnop'
        new_arn = f'arn:aws:dsql:us-west-2:123456789012:cluster/{new_id}'
        current = {
            'Dsql': {
                'ClusterArn': _VALID_ARN,
                'DatabaseUser': 'reporting',
            },
        }
        result = self.plugin.build_resource_configuration_from_user_values(
            {'arn': new_arn},
            current_resource_configuration=current,
        )
        # New ARN replaces the current one; database-user is
        # backfilled from current (user didn't change it).
        self.assertEqual(
            result,
            {
                'Dsql': {
                    'ClusterArn': new_arn,
                    'DatabaseUser': 'reporting',
                },
            },
        )

    def test_arn_alone_without_current_defaults_database_user(self):
        """Registering a cluster with no current record: user
        supplies only ``--arn``; ``DatabaseUser`` defaults to
        'admin'."""
        self.assertEqual(
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': _VALID_ARN},
            ),
            {
                'Dsql': {
                    'ClusterArn': _VALID_ARN,
                    'DatabaseUser': 'admin',
                },
            },
        )

    def test_empty_database_user_raises_validation_error(self):
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': _VALID_ARN, 'database-user': ''},
            )
        self.assertIn(
            'Invalid DSQL database user',
            str(cm.exception),
        )

    def test_overlong_database_user_raises_validation_error(self):
        # Smithy contract caps DatabaseUser at 63 chars.
        too_long = 'a' * 64
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': _VALID_ARN, 'database-user': too_long},
            )
        self.assertIn(
            'Invalid DSQL database user',
            str(cm.exception),
        )


class TestRenderResourceReference(unittest.TestCase):
    def test_writes_exact_line(self):
        stream = io.StringIO()
        DsqlIntegrationPlugin().render_resource_reference(
            {
                'ResourceConfiguration': {
                    'Dsql': {
                        'ClusterArn': _VALID_ARN,
                        'DatabaseUser': 'admin',
                    },
                }
            },
            stream,
        )
        self.assertEqual(
            stream.getvalue(),
            f'  Cluster:    {_VALID_ARN}\n',
        )

    def test_missing_resource_configuration_emits_empty_arn(self):
        stream = io.StringIO()
        DsqlIntegrationPlugin().render_resource_reference({}, stream)
        # Placeholder renders; downstream code treats empty value as
        # a data bug rather than failing inside the plugin.
        self.assertEqual(stream.getvalue(), '  Cluster:    \n')

    def test_value_aligns_in_the_summary_column(self):
        stream = io.StringIO()
        DsqlIntegrationPlugin().render_resource_reference(
            {
                'ResourceConfiguration': {
                    'Dsql': {
                        'ClusterArn': _VALID_ARN,
                        'DatabaseUser': 'admin',
                    },
                }
            },
            stream,
        )
        line = stream.getvalue().splitlines()[0]
        colon_idx = line.index(':')
        value_start = colon_idx + 1
        while value_start < len(line) and line[value_start] == ' ':
            value_start += 1
        self.assertEqual(
            value_start,
            14,
            f'Value in {line!r} starts at index {value_start}; '
            f'expected index 14, the summary block value column.',
        )


class TestRegistryRegistration(unittest.TestCase):
    """The DSQL plugin must be discoverable through the live
    :data:`REGISTRY` after import."""

    def test_registered_under_type_id(self):
        from awscli.customizations.amplifygen3.integration.type_plugins import (  # noqa: E501
            REGISTRY,
        )

        plugin = REGISTRY.get('aws:dsql:cluster')
        self.assertIsInstance(plugin, DsqlIntegrationPlugin)

    def test_registered_under_shorthand(self):
        from awscli.customizations.amplifygen3.integration.type_plugins import (  # noqa: E501
            REGISTRY,
        )

        plugin = REGISTRY.get_by_shorthand('dsql')
        self.assertIsInstance(plugin, DsqlIntegrationPlugin)


class TestConnectSurface(unittest.TestCase):
    def setUp(self):
        self.plugin = DsqlIntegrationPlugin()
        self.arg_table = self.plugin.connect_arg_table()

    def test_arg_table_flag_names(self):
        self.assertEqual(list(self.arg_table), ['database-user'])

    def test_every_flag_has_help_text(self):
        for name, argument in self.arg_table.items():
            self.assertTrue(
                argument.documentation.strip(),
                f'{name} has empty help text',
            )

    def test_raw_config_database_user(self):
        parsed_args = SimpleNamespace(database_user='app_reader')
        self.assertEqual(
            self.plugin.raw_config_from_args(parsed_args),
            {'database-user': 'app_reader'},
        )

    def test_raw_config_omits_unsupplied_database_user(self):
        parsed_args = SimpleNamespace(database_user=None)
        self.assertEqual(
            self.plugin.raw_config_from_args(parsed_args),
            {},
        )

    def test_raw_config_keys_are_accepted_by_the_schema(self):
        parsed_args = SimpleNamespace(database_user='app_reader')
        raw_config = self.plugin.raw_config_from_args(parsed_args)
        self.assertTrue(
            set(raw_config) <= self.plugin.accepted_config_keys(),
        )

    def test_id_flag_help_is_none(self):
        self.assertIsNone(self.plugin.id_flag_help)

    def test_arn_help_names_every_usable_cluster_status(self):
        # The service accepts ACTIVE, IDLE and INACTIVE clusters; an idle or
        # inactive one resumes on the next connection.
        help_text = ' '.join(self.plugin.arn_flag_help.split())
        self.assertIn(
            'The cluster must be ACTIVE, IDLE, or INACTIVE '
            '(an idle or inactive cluster resumes on the next connection).',
            help_text,
        )
        self.assertNotIn('ACTIVE or IDLE', help_text)


if __name__ == '__main__':
    unittest.main()
