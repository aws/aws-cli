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
:class:`awscli.customizations.amplifygen3.integration.type_plugins.s3.S3IntegrationPlugin`.
"""

import io
import unittest
from types import SimpleNamespace

from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.type_plugins.s3 import (
    S3IntegrationPlugin,
)


class TestIdentityFields(unittest.TestCase):
    def test_type_id(self):
        self.assertEqual(
            S3IntegrationPlugin().type_id,
            'aws:s3:bucket',
        )

    def test_shorthand(self):
        self.assertEqual(S3IntegrationPlugin().shorthand, 's3')

    def test_supports_resource_config_edit_default_false(self):
        # S3 has no editable resource-config field, so it inherits
        # the base default: edit rejects --type-config.
        self.assertFalse(
            S3IntegrationPlugin().supports_resource_config_edit,
        )

    def test_accepted_config_keys(self):
        self.assertEqual(
            S3IntegrationPlugin().accepted_config_keys(),
            frozenset({'id', 'arn'}),
        )


class TestParseConfig(unittest.TestCase):
    def setUp(self):
        self.plugin = S3IntegrationPlugin()

    def test_id_only_returns_constructed_arn(self):
        self.assertEqual(
            self.plugin.build_resource_configuration_from_user_values(
                {'id': 'my-bucket'}
            ),
            {'S3': {'BucketArn': 'arn:aws:s3:::my-bucket'}},
        )

    def test_arn_only_passes_through_verbatim(self):
        self.assertEqual(
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': 'arn:aws:s3:::my-bucket'},
            ),
            {'S3': {'BucketArn': 'arn:aws:s3:::my-bucket'}},
        )

    def test_invalid_bucket_name_via_id_raises_validation_error(self):
        """``--id`` path still validates the bucket-name shape."""
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'id': 'INVALID'}
            )
        self.assertEqual(
            str(cm.exception),
            "Invalid S3 bucket name: 'INVALID'.",
        )

    def test_invalid_arn_prefix_raises_validation_error(self):
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': 'arn:aws:s4:::x'},
            )
        self.assertEqual(
            str(cm.exception),
            "Invalid S3 bucket ARN: 'arn:aws:s4:::x'. "
            "Expected format: arn:<partition>:s3:::<bucket-name>.",
        )

    def test_arn_govcloud_partition_accepted(self):
        self.assertEqual(
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': 'arn:aws-us-gov:s3:::my-bucket'},
            ),
            {'S3': {'BucketArn': 'arn:aws-us-gov:s3:::my-bucket'}},
        )

    def test_arn_china_partition_accepted(self):
        self.assertEqual(
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': 'arn:aws-cn:s3:::my-bucket'},
            ),
            {'S3': {'BucketArn': 'arn:aws-cn:s3:::my-bucket'}},
        )

    def test_invalid_arn_extra_colons_raises_validation_error(self):
        # Starts with the correct prefix but has an extra colon —
        # hits the extra-colons branch, not the prefix branch.
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'arn': 'arn:aws:s3:::my-bucket:extra'},
            )
        self.assertEqual(
            str(cm.exception),
            "Invalid S3 bucket ARN: 'arn:aws:s3:::my-bucket:extra'. "
            "S3 bucket ARNs do not contain region or account "
            "segments.",
        )

    def test_id_and_arn_both_set_raises_mutual_exclusion(self):
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values(
                {'id': 'a', 'arn': 'arn:aws:s3:::b'},
            )
        self.assertEqual(
            str(cm.exception),
            '--id and --arn are mutually exclusive.',
        )

    def test_empty_dict_requires_an_existing_bucket(self):
        with self.assertRaises(ValidationError) as cm:
            self.plugin.build_resource_configuration_from_user_values({})
        self.assertEqual(
            str(cm.exception),
            'An existing S3 bucket is required: pass --id (bucket '
            'name) or --arn (arn:<partition>:s3:::<bucket-name>).',
        )


class TestRenderResourceReference(unittest.TestCase):
    def test_writes_exact_line(self):
        stream = io.StringIO()
        S3IntegrationPlugin().render_resource_reference(
            {'ResourceConfiguration': {'S3': {'BucketArn': 'arn:aws:s3:::x'}}},
            stream,
        )
        self.assertEqual(stream.getvalue(), '  Bucket:     arn:aws:s3:::x\n')

    def test_missing_resource_configuration_emits_empty_arn(self):
        stream = io.StringIO()
        S3IntegrationPlugin().render_resource_reference({}, stream)
        # Placeholder renders; downstream code treats empty value as
        # a data bug rather than failing inside the plugin.
        self.assertEqual(stream.getvalue(), '  Bucket:     \n')

    def test_value_aligns_in_the_summary_column(self):
        stream = io.StringIO()
        S3IntegrationPlugin().render_resource_reference(
            {'ResourceConfiguration': {'S3': {'BucketArn': 'arn:aws:s3:::x'}}},
            stream,
        )
        line = stream.getvalue().splitlines()[0]
        # The "  Label:  <padding>" prefix is 14 chars ('UpdatedAt:', the
        # block's longest label, plus two spaces), so the value starts there.
        value_start = line.index(':') + 1
        while value_start < len(line) and line[value_start] == ' ':
            value_start += 1
        self.assertEqual(
            value_start,
            14,
            f'Value in {line!r} starts at index {value_start}; '
            f'expected index 14, the summary block value column.',
        )


class TestAcceptedConfigKeysDefault(unittest.TestCase):
    """Default ``accepted_config_keys`` derives from
    :attr:`RAW_CONFIG_TYPE` so the TypedDict is the single source of
    truth."""

    def test_derives_keyset_from_raw_config_typeddict(self):
        """Catches drift between :data:`S3RawConfig` and
        :meth:`accepted_config_keys`."""
        from awscli.customizations.amplifygen3.integration.type_plugins.s3 import (
            S3RawConfig,
        )

        self.assertEqual(
            S3IntegrationPlugin().accepted_config_keys(),
            frozenset(S3RawConfig.__annotations__.keys()),
        )

    def test_typed_plugin_without_override_still_works(self):
        """A plugin with RAW_CONFIG_TYPE and no override gets the
        default keyset for free."""
        from typing import TypedDict
        from awscli.customizations.amplifygen3.integration.type_plugins import (
            IntegrationTypePlugin,
        )

        FakeRawConfig = TypedDict(
            'FakeRawConfig',
            {'id': str, 'arn': str, 'tier': str},
            total=False,
        )

        class TypedPlugin(IntegrationTypePlugin):
            type_id = 'aws:typed:thing'
            shorthand = 'typed'
            RAW_CONFIG_TYPE = FakeRawConfig

            def build_resource_configuration_from_user_values(
                self, raw_config, current_resource_configuration=None
            ):
                return {'typed': dict(raw_config)}

            def render_resource_reference(self, service_response, stream):
                pass

        self.assertEqual(
            TypedPlugin().accepted_config_keys(),
            frozenset({'id', 'arn', 'tier'}),
        )

    def test_plugin_without_raw_config_type_raises_not_implemented(
        self,
    ):
        """A plugin missing both RAW_CONFIG_TYPE and an override
        gets a NotImplementedError pointing at both options."""
        from awscli.customizations.amplifygen3.integration.type_plugins import (
            IntegrationTypePlugin,
        )

        class BareBonesPlugin(IntegrationTypePlugin):
            type_id = 'aws:barebones:thing'
            shorthand = 'barebones'

            def build_resource_configuration_from_user_values(
                self, raw_config, current_resource_configuration=None
            ):
                return {'barebones': {}}

            def render_resource_reference(self, service_response, stream):
                pass

        with self.assertRaises(NotImplementedError) as cm:
            BareBonesPlugin().accepted_config_keys()
        message = str(cm.exception)
        self.assertIn('BareBonesPlugin', message)
        self.assertIn('RAW_CONFIG_TYPE', message)
        self.assertIn('accepted_config_keys', message)


class TestConnectSurface(unittest.TestCase):
    def setUp(self):
        self.plugin = S3IntegrationPlugin()

    def test_connect_arg_table_is_empty(self):
        # S3 takes no type-specific configuration: the bucket is
        # identified with --id / --arn.
        self.assertEqual(self.plugin.connect_arg_table(), {})

    def test_raw_config_from_args_is_empty(self):
        self.assertEqual(
            self.plugin.raw_config_from_args(
                SimpleNamespace(name='assets'),
            ),
            {},
        )

    def test_id_flag_help_describes_bucket_name(self):
        help_text = self.plugin.id_flag_help
        self.assertIsNotNone(help_text)
        self.assertIn('bucket', help_text)
        self.assertIn('arn:aws:s3:::', help_text)

    def test_connect_description_is_non_empty(self):
        self.assertTrue(self.plugin.connect_description().strip())

    def test_connect_examples_show_both_identifier_flags(self):
        examples = self.plugin.connect_examples()
        self.assertIn(
            'aws amplifygen3 integ connect s3 --name assets', examples
        )
        self.assertIn('--id my-existing-bucket', examples)
        self.assertIn('--arn arn:aws:s3:::my-existing-bucket', examples)


if __name__ == '__main__':
    unittest.main()
