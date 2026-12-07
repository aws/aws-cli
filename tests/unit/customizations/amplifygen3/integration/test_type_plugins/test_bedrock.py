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
:class:`awscli.customizations.amplifygen3.integration.type_plugins.bedrock.BedrockIntegrationPlugin`.
"""

import io
import unittest
from types import SimpleNamespace

from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.type_plugins.bedrock import (
    BedrockIntegrationPlugin,
    BedrockRawConfig,
    _parse_model_arn,
)


_MODEL_ID = 'anthropic.claude-sonnet-4-20250514-v1:0'
_MODEL_ARN_USW2 = f'arn:aws:bedrock:us-west-2::foundation-model/{_MODEL_ID}'
_MODEL_ARN_EUW1 = f'arn:aws:bedrock:eu-west-1::foundation-model/{_MODEL_ID}'
_MODEL_ARN_GOV = (
    f'arn:aws-us-gov:bedrock:us-gov-west-1::foundation-model/{_MODEL_ID}'
)
_MODEL_ARN_CN = f'arn:aws-cn:bedrock:cn-north-1::foundation-model/{_MODEL_ID}'

# Value column for the ``  Label:  <pad>`` reference line: two spaces of
# indent, then 'UpdatedAt:' (the longest label of the block) and two spaces.
_VALUE_COLUMN = 14


class TestIdentityFields(unittest.TestCase):
    def test_type_id(self):
        self.assertEqual(
            BedrockIntegrationPlugin().type_id,
            'aws:bedrock:model',
        )

    def test_shorthand(self):
        self.assertEqual(
            BedrockIntegrationPlugin().shorthand,
            'bedrock',
        )

    def test_accepted_config_keys(self):
        self.assertEqual(
            BedrockIntegrationPlugin().accepted_config_keys(),
            frozenset({'id', 'arn', 'region'}),
        )

    def test_accepted_config_keys_track_raw_config_type(self):
        # Drift guard: the keyset is derived from the TypedDict, so
        # the two must not diverge.
        self.assertEqual(
            BedrockIntegrationPlugin().accepted_config_keys(),
            frozenset(BedrockRawConfig.__annotations__.keys()),
        )


class TestParseModelArn(unittest.TestCase):
    def test_parses_region_and_model_id(self):
        model_id, region = _parse_model_arn(_MODEL_ARN_USW2)
        self.assertEqual(model_id, _MODEL_ID)
        self.assertEqual(region, 'us-west-2')

    def test_preserves_trailing_colon_segment_in_model_id(self):
        # The bounded split must keep ``...-v1:0`` intact.
        model_id, _ = _parse_model_arn(_MODEL_ARN_USW2)
        self.assertTrue(model_id.endswith(':0'))

    def test_accepts_non_commercial_partition(self):
        model_id, region = _parse_model_arn(_MODEL_ARN_GOV)
        self.assertEqual(model_id, _MODEL_ID)
        self.assertEqual(region, 'us-gov-west-1')

    def test_rejects_non_arn_string(self):
        with self.assertRaises(ValidationError):
            _parse_model_arn('not-an-arn')

    def test_rejects_wrong_service(self):
        with self.assertRaises(ValidationError):
            _parse_model_arn(
                'arn:aws:s3:us-west-2::foundation-model/x',
            )

    def test_rejects_missing_region(self):
        with self.assertRaises(ValidationError):
            _parse_model_arn(
                f'arn:aws:bedrock:::foundation-model/{_MODEL_ID}',
            )

    def test_rejects_wrong_resource_type(self):
        with self.assertRaises(ValidationError):
            _parse_model_arn(
                'arn:aws:bedrock:us-west-2::custom-model/x',
            )

    def test_rejects_empty_model_id(self):
        with self.assertRaises(ValidationError):
            _parse_model_arn(
                'arn:aws:bedrock:us-west-2::foundation-model/',
            )

    # The service resolves system-defined inference
    # profiles from ModelId, so the CLI must let a profile ARN through.

    def test_parses_system_inference_profile(self):
        model_id, region = _parse_model_arn(
            'arn:aws:bedrock:us-east-1:111122223333:'
            f'inference-profile/us.{_MODEL_ID}',
        )
        self.assertEqual(model_id, f'us.{_MODEL_ID}')
        self.assertEqual(region, 'us-east-1')

    def test_rejects_inference_profile_without_account(self):
        with self.assertRaises(ValidationError):
            _parse_model_arn(
                f'arn:aws:bedrock:us-east-1::inference-profile/us.{_MODEL_ID}',
            )

    def test_rejects_empty_profile_id(self):
        with self.assertRaises(ValidationError):
            _parse_model_arn(
                'arn:aws:bedrock:us-east-1:111122223333:inference-profile/',
            )

    def test_rejects_application_inference_profile_by_name(self):
        with self.assertRaises(ValidationError) as ctx:
            _parse_model_arn(
                'arn:aws:bedrock:us-east-1:111122223333:'
                'application-inference-profile/abc123',
            )
        self.assertIn(
            'Application inference profiles are not supported',
            str(ctx.exception),
        )

    def test_invalid_arn_message_names_both_shapes(self):
        with self.assertRaises(ValidationError) as ctx:
            _parse_model_arn('arn:aws:bedrock:us-west-2::custom-model/x')
        self.assertIn('foundation-model/MODEL_ID', str(ctx.exception))
        self.assertIn('inference-profile/PROFILE_ID', str(ctx.exception))


class TestBuildResourceConfigurationFromUserValues(unittest.TestCase):
    """``--arn`` pins one model; no identifier grants all of them."""

    def setUp(self):
        self.plugin = BedrockIntegrationPlugin()

    def _build(self, raw_config):
        return self.plugin.build_resource_configuration_from_user_values(
            raw_config,
        )

    def test_arn_produces_region_name_and_model_id(self):
        self.assertEqual(
            self._build({'arn': _MODEL_ARN_EUW1}),
            {
                'Bedrock': {
                    'RegionName': 'eu-west-1',
                    'ModelId': _MODEL_ID,
                }
            },
        )

    def test_arn_in_gov_partition(self):
        self.assertEqual(
            self._build({'arn': _MODEL_ARN_GOV}),
            {
                'Bedrock': {
                    'RegionName': 'us-gov-west-1',
                    'ModelId': _MODEL_ID,
                }
            },
        )

    def test_arn_in_china_partition(self):
        self.assertEqual(
            self._build({'arn': _MODEL_ARN_CN}),
            {
                'Bedrock': {
                    'RegionName': 'cn-north-1',
                    'ModelId': _MODEL_ID,
                }
            },
        )

    def test_invalid_arn_raises(self):
        with self.assertRaises(ValidationError):
            self._build({'arn': 'not-a-bedrock-arn'})

    def test_inference_profile_arn_sends_profile_id_as_model_id(self):
        """The service looks ModelId up as a system-defined inference
        profile when it is not a foundation model."""
        self.assertEqual(
            self._build(
                {
                    'arn': 'arn:aws:bedrock:us-east-1:111122223333:'
                    f'inference-profile/us.{_MODEL_ID}',
                }
            ),
            {
                'Bedrock': {
                    'RegionName': 'us-east-1',
                    'ModelId': f'us.{_MODEL_ID}',
                }
            },
        )

    def test_wrong_service_arn_raises(self):
        with self.assertRaises(ValidationError):
            self._build({'arn': 'arn:aws:s3:::my-bucket'})

    def test_arn_with_empty_model_id_raises(self):
        with self.assertRaises(ValidationError):
            self._build(
                {
                    'arn': 'arn:aws:bedrock:us-west-2::foundation-model/',
                }
            )

    def test_id_only_rejected_with_pinned_message(self):
        with self.assertRaises(ValidationError) as cm:
            self._build({'id': _MODEL_ID})
        self.assertEqual(
            str(cm.exception),
            'Referencing a Bedrock model by --id is not '
            'supported here because the model region cannot be '
            'resolved. Pass --arn with a full model or inference '
            'profile ARN ("arn:aws:bedrock:REGION::foundation-model/'
            'MODEL_ID" or "arn:aws:bedrock:REGION:ACCOUNT:'
            'inference-profile/PROFILE_ID"), which encodes the region.',
        )

    def test_no_identifier_with_frame_region_grants_all_models(self):
        result = self._build({'region': 'us-west-2'})
        self.assertEqual(
            result,
            {'Bedrock': {'RegionName': 'us-west-2'}},
        )
        # "All models" is expressed by the absence of ModelId, not by
        # an empty one.
        self.assertNotIn('ModelId', result['Bedrock'])

    def test_arn_wins_over_a_supplied_region(self):
        self.assertEqual(
            self._build(
                {
                    'arn': _MODEL_ARN_EUW1,
                    'region': 'us-west-2',
                }
            ),
            {
                'Bedrock': {
                    'RegionName': 'eu-west-1',
                    'ModelId': _MODEL_ID,
                }
            },
        )

    def test_no_identifier_falls_back_to_stored_region(self):
        result = self.plugin.build_resource_configuration_from_user_values(
            {},
            {'Bedrock': {'RegionName': 'eu-west-1'}},
        )
        self.assertEqual(
            result,
            {'Bedrock': {'RegionName': 'eu-west-1'}},
        )
        self.assertNotIn('ModelId', result['Bedrock'])

    def test_no_identifier_and_no_region_rejected_with_pinned_message(
        self,
    ):
        with self.assertRaises(ValidationError) as cm:
            self._build({})
        self.assertEqual(
            str(cm.exception),
            'Could not resolve a region for the Bedrock '
            'integration. Pass --arn with a full model or inference '
            'profile ARN ("arn:aws:bedrock:REGION::foundation-model/'
            'MODEL_ID" or "arn:aws:bedrock:REGION:ACCOUNT:'
            'inference-profile/PROFILE_ID"), or set --region.',
        )


class TestRenderResourceReference(unittest.TestCase):
    def setUp(self):
        self.plugin = BedrockIntegrationPlugin()

    def test_renders_model_id_when_present(self):
        stream = io.StringIO()
        self.plugin.render_resource_reference(
            {
                'ResourceConfiguration': {
                    'Bedrock': {'ModelId': _MODEL_ID},
                }
            },
            stream,
        )
        line = stream.getvalue()
        self.assertEqual(line, f'  Model:      {_MODEL_ID}\n')
        self.assertEqual(line.index(_MODEL_ID), _VALUE_COLUMN)

    def test_renders_all_models_when_no_model_id(self):
        # An all-models integration stores no ModelId, and so do
        # older records; both must render.
        stream = io.StringIO()
        self.plugin.render_resource_reference(
            {'ResourceConfiguration': {'Bedrock': {}}},
            stream,
        )
        line = stream.getvalue()
        self.assertEqual(
            line,
            '  Model:      all foundation models and inference profiles, '
            'in any Region\n',
        )
        self.assertEqual(
            line.index('all foundation models'),
            _VALUE_COLUMN,
        )

    def test_renders_all_models_when_response_has_no_config(self):
        stream = io.StringIO()
        self.plugin.render_resource_reference({}, stream)
        self.assertEqual(
            stream.getvalue(),
            '  Model:      all foundation models and inference profiles, '
            'in any Region\n',
        )


class TestConnectSurface(unittest.TestCase):
    def setUp(self):
        self.plugin = BedrockIntegrationPlugin()

    def test_no_id_flag(self):
        self.assertIsNone(self.plugin.id_flag_help)

    def test_connect_arg_table_is_empty(self):
        self.assertEqual(dict(self.plugin.connect_arg_table()), {})

    def test_raw_config_from_args_contributes_nothing(self):
        self.assertEqual(
            self.plugin.raw_config_from_args(SimpleNamespace()),
            {},
        )

    def test_connect_description_covers_both_scopes_and_access(self):
        description = self.plugin.connect_description()
        self.assertIn('single foundation model', description)
        self.assertIn('inference profile', description)
        self.assertIn('all foundation models', description)
        self.assertNotIn('--use-case', description)

    def test_connect_description_names_what_can_block_a_first_call(self):
        """Most models need no access request. But the app's own first call
        cannot subscribe the account to a Marketplace model, and an older
        Anthropic model also needs the use-case form."""
        description = ' '.join(self.plugin.connect_description().split())
        self.assertNotIn(
            'must already be granted',
            description,
            'help says model access must be granted first, but Bedrock '
            'turns on most models at their first call',
        )
        self.assertIn('first call', description)
        self.assertIn('aws-marketplace:Subscribe', description)
        self.assertIn('Claude Opus 4.7', description)
        self.assertIn('use-case form', description)
        self.assertIn('The CLI does not request model access', description)
        self.assertIn(
            '/bedrock/latest/userguide/model-access.html', description
        )

    def test_all_models_scope_is_described_as_any_region(self):
        """The service grants a region wildcard for an all-models
        integration, so the CLI must not tell the customer the grant is
        limited to the integration's region."""
        description = ' '.join(self.plugin.connect_description().split())
        self.assertIn('in any Region', description)
        self.assertNotIn("in the integration's region", description)
        self.assertNotIn('in the region', self.plugin.connect_examples())

    def test_connect_examples_cover_arn_and_all_models(self):
        examples = self.plugin.connect_examples()
        self.assertIn('connect bedrock --name chat-model', examples)
        self.assertIn('--arn arn:aws:bedrock:us-east-1::', examples)
        self.assertIn('connect bedrock --name models', examples)
        self.assertIn(':inference-profile/us.', examples)
        self.assertNotIn('--id ', examples)
        self.assertNotIn('--use-case', examples)


if __name__ == '__main__':
    unittest.main()
