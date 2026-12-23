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
:class:`awscli.customizations.amplifygen3.integration.type_plugins.custom.CustomIntegrationPlugin`.
"""

import io
import unittest
from types import SimpleNamespace

from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.type_plugins.custom import (
    CustomIntegrationPlugin,
    CustomRawConfig,
    _service_from_arn,
    _validate_resource_arn,
)


_SQS_ARN = 'arn:aws:sqs:us-east-1:123456789012:my-app-queue'
_S3_ARN = 'arn:aws:s3:::my-bucket'
_IAM_ARN = 'arn:aws:iam::123456789012:role/my-role'


def _value_start(line):
    """Return the 0-based index at which ``line``'s value starts."""
    colon_idx = line.index(':')
    value_start = colon_idx + 1
    while value_start < len(line) and line[value_start] == ' ':
        value_start += 1
    return value_start


class TestIdentityFields(unittest.TestCase):
    def test_type_id(self):
        # The service registers this type as the bare string 'custom',
        # not the aws:<service>:<resource> form the 1P types use.
        self.assertEqual(
            CustomIntegrationPlugin().type_id,
            'custom',
        )

    def test_shorthand_is_declared_explicitly(self):
        # type_id has no middle segment, so the base property's
        # derivation does not apply — the plugin declares it.
        self.assertEqual(
            CustomIntegrationPlugin().shorthand,
            'custom',
        )

    def test_accepted_config_keys(self):
        self.assertEqual(
            CustomIntegrationPlugin().accepted_config_keys(),
            frozenset({'id', 'arn'}),
        )

    def test_accepted_config_keys_do_not_drift_from_typed_dict(self):
        self.assertEqual(
            CustomIntegrationPlugin().accepted_config_keys(),
            frozenset(CustomRawConfig.__annotations__.keys()),
        )

    def test_supports_customer_env_vars(self):
        # The whole point of the type: the customer supplies the env
        # vars, so the create/edit frames must unlock the flags.
        self.assertTrue(
            CustomIntegrationPlugin().supports_customer_env_vars,
        )

    def test_does_not_support_resource_config_edit(self):
        self.assertFalse(
            CustomIntegrationPlugin().supports_resource_config_edit,
        )


class TestValidateResourceArn(unittest.TestCase):
    def test_accepts_standard_regional_arn(self):
        _validate_resource_arn(_SQS_ARN)

    def test_accepts_govcloud_partition(self):
        _validate_resource_arn(
            'arn:aws-us-gov:sqs:us-gov-west-1:123456789012:queue',
        )

    def test_accepts_china_partition(self):
        _validate_resource_arn(
            'arn:aws-cn:sqs:cn-north-1:123456789012:queue',
        )

    def test_accepts_s3_style_empty_region_and_account(self):
        _validate_resource_arn(_S3_ARN)

    def test_accepts_iam_style_empty_region(self):
        _validate_resource_arn(_IAM_ARN)

    def test_accepts_resource_with_colons_and_slashes(self):
        _validate_resource_arn(
            'arn:aws:states:us-east-1:123456789012:'
            'execution:my-machine:abc/def',
        )

    def test_rejects_non_arn_string(self):
        with self.assertRaises(ValidationError):
            _validate_resource_arn('not-an-arn')

    def test_rejects_missing_resource_segment(self):
        with self.assertRaises(ValidationError):
            _validate_resource_arn('arn:aws:sqs:us-east-1:123456789012:')

    def test_rejects_too_few_segments(self):
        with self.assertRaises(ValidationError):
            _validate_resource_arn('arn:aws:sqs:us-east-1:123456789012')

    def test_rejects_non_numeric_account(self):
        with self.assertRaises(ValidationError):
            _validate_resource_arn('arn:aws:sqs:us-east-1:acct:queue')

    def test_rejects_uppercase_service(self):
        with self.assertRaises(ValidationError):
            _validate_resource_arn(
                'arn:aws:SQS:us-east-1:123456789012:queue',
            )

    def test_error_message_pins_human_format(self):
        with self.assertRaises(ValidationError) as cm:
            _validate_resource_arn('nope')
        self.assertEqual(
            str(cm.exception),
            "Invalid AWS resource ARN: 'nope'. Expected format: "
            "arn:<partition>:<service>:<region>:<account>:<resource>.",
        )


class TestServiceFromArn(unittest.TestCase):
    def test_returns_service_segment(self):
        self.assertEqual(_service_from_arn(_SQS_ARN), 'sqs')

    def test_returns_service_for_empty_region_arn(self):
        self.assertEqual(_service_from_arn(_S3_ARN), 's3')

    def test_returns_empty_for_non_arn(self):
        self.assertEqual(_service_from_arn('not-an-arn'), '')

    def test_returns_empty_for_empty_string(self):
        self.assertEqual(_service_from_arn(''), '')


class TestBuildResourceConfigurationFromUserValues(unittest.TestCase):
    def setUp(self):
        self.plugin = CustomIntegrationPlugin()

    def _build(self, raw_config, current=None):
        return self.plugin.build_resource_configuration_from_user_values(
            raw_config,
            current,
        )

    def test_arn_produces_custom_union_member(self):
        self.assertEqual(
            self._build({'arn': _SQS_ARN}),
            {'Custom': {'ResourceArn': _SQS_ARN}},
        )

    def test_s3_style_arn_accepted(self):
        self.assertEqual(
            self._build({'arn': _S3_ARN}),
            {'Custom': {'ResourceArn': _S3_ARN}},
        )

    def test_iam_style_arn_accepted(self):
        self.assertEqual(
            self._build({'arn': _IAM_ARN}),
            {'Custom': {'ResourceArn': _IAM_ARN}},
        )

    def test_govcloud_arn_accepted(self):
        arn = 'arn:aws-us-gov:sqs:us-gov-west-1:123456789012:q'
        self.assertEqual(
            self._build({'arn': arn}),
            {'Custom': {'ResourceArn': arn}},
        )

    def test_invalid_arn_raises(self):
        with self.assertRaises(ValidationError):
            self._build({'arn': 'not-an-arn'})

    def test_id_rejected_with_actionable_message(self):
        with self.assertRaises(ValidationError) as cm:
            self._build({'id': 'my-queue'})
        self.assertEqual(
            str(cm.exception),
            'custom does not accept --id: there is no service '
            'context to build an ARN from. Pass --arn with the full '
            'ARN of the resource instead.',
        )

    def test_id_and_arn_mutually_exclusive(self):
        with self.assertRaises(ValidationError) as cm:
            self._build({'id': 'x', 'arn': _SQS_ARN})
        self.assertEqual(
            str(cm.exception),
            '--id and --arn are mutually exclusive.',
        )

    def test_empty_config_creates_env_var_only_integration(self):
        # No --arn: an env-var-only custom integration. ResourceArn is
        # optional on the wire, so it is omitted rather than empty.
        self.assertEqual(self._build({}), {'Custom': {}})

    def test_current_resource_configuration_is_ignored(self):
        # Single-field reference config: an omitted --arn is not
        # backfilled from the existing record.
        current = {'Custom': {'ResourceArn': _SQS_ARN}}
        self.assertEqual(self._build({}, current), {'Custom': {}})


class TestRenderResourceReference(unittest.TestCase):
    def setUp(self):
        self.plugin = CustomIntegrationPlugin()

    def _render(self, arn):
        stream = io.StringIO()
        self.plugin.render_resource_reference(
            {
                'ResourceConfiguration': {
                    'Custom': {'ResourceArn': arn},
                }
            },
            stream,
        )
        return stream.getvalue()

    def test_renders_arn_and_service_lines(self):
        self.assertEqual(
            self._render(_SQS_ARN),
            f'  ARN:        {_SQS_ARN}\n  Service:    sqs\n',
        )

    def test_renders_service_for_empty_region_arn(self):
        self.assertEqual(
            self._render(_S3_ARN),
            f'  ARN:        {_S3_ARN}\n  Service:    s3\n',
        )

    def test_missing_resource_configuration_renders_nothing(self):
        stream = io.StringIO()
        self.plugin.render_resource_reference({}, stream)
        self.assertEqual(stream.getvalue(), '')

    def test_env_var_only_config_renders_nothing(self):
        stream = io.StringIO()
        self.plugin.render_resource_reference(
            {'ResourceConfiguration': {'Custom': {}}},
            stream,
        )
        self.assertEqual(stream.getvalue(), '')

    def test_unparseable_arn_omits_service_line(self):
        self.assertEqual(
            self._render('garbage'),
            '  ARN:        garbage\n',
        )

    def test_both_values_align_in_the_summary_column(self):
        lines = self._render(_SQS_ARN).splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            value_start = _value_start(line)
            self.assertEqual(
                value_start,
                14,
                f'Value in {line!r} starts at index {value_start}; '
                f'expected index 14, the summary block value column.',
            )


class TestConnectSurface(unittest.TestCase):
    def setUp(self):
        self.plugin = CustomIntegrationPlugin()
        self.arg_table = self.plugin.connect_arg_table()

    def test_arg_table_flag_names(self):
        self.assertEqual(
            list(self.arg_table),
            [
                'integ-env-var',
                'integ-secret-env-var',
                'integ-secret-env-file',
            ],
        )

    def test_repeatable_flags_use_append_action(self):
        for name in ('integ-env-var', 'integ-secret-env-var'):
            self.assertEqual(
                vars(self.arg_table[name]).get('_action'),
                'append',
                f'{name} is not an append flag',
            )

    def test_append_flags_clear_argument_model(self):
        # Required by BasicCommand's schema validation: a scalar
        # string model rejects the list an append flag collects.
        for name in ('integ-env-var', 'integ-secret-env-var'):
            self.assertIsNone(
                self.arg_table[name].argument_model,
                f'{name} keeps a non-None argument_model',
            )

    def test_secret_env_file_is_a_scalar_flag(self):
        argument = self.arg_table['integ-secret-env-file']
        self.assertIsNone(vars(argument).get('_action'))

    def test_every_flag_has_help_text(self):
        for name, argument in self.arg_table.items():
            self.assertTrue(
                argument.documentation.strip(),
                f'{name} has empty help text',
            )

    def test_secret_flag_help_names_the_file_flag(self):
        self.assertIn(
            '--integ-secret-env-file',
            self.arg_table['integ-secret-env-var'].documentation,
        )

    def test_raw_config_from_args_is_empty(self):
        # Env vars are resolved by the command frame, not the
        # resource config, so this type contributes no raw_config
        # keys of its own.
        parsed_args = SimpleNamespace(
            integ_env_var=['QUEUE_URL=https://example.com'],
            integ_secret_env_var=['API_KEY'],
            integ_secret_env_file='secrets.env',
        )
        self.assertEqual(
            self.plugin.raw_config_from_args(parsed_args),
            {},
        )

    def test_raw_config_keys_are_accepted_by_the_schema(self):
        parsed_args = SimpleNamespace(
            integ_env_var=['A=1'],
            integ_secret_env_var=['B'],
            integ_secret_env_file='f',
        )
        raw_config = self.plugin.raw_config_from_args(parsed_args)
        self.assertTrue(
            set(raw_config) <= self.plugin.accepted_config_keys(),
        )

    def test_id_flag_help_is_none(self):
        self.assertIsNone(self.plugin.id_flag_help)

    def test_connect_description_says_arn_is_optional(self):
        description = self.plugin.connect_description()
        self.assertIn('--arn', description)
        self.assertIn('omit it', description)
        self.assertNotIn('reference-only', description)
        self.assertNotIn('required', description)

    def test_connect_examples_cover_env_var_flags(self):
        examples = self.plugin.connect_examples()
        self.assertIn('connect custom --name orders-queue', examples)
        self.assertIn('--integ-env-var', examples)
        self.assertIn('--integ-secret-env-var API_KEY', examples)
        self.assertIn('--integ-secret-env-file secrets.env', examples)

    def test_connect_examples_cover_the_arn_less_form(self):
        examples = self.plugin.connect_examples()
        self.assertIn('connect custom --name payments-api', examples)


if __name__ == '__main__':
    unittest.main()
