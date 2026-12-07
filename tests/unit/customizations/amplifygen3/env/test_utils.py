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
"""Tests for helpers in :mod:`awscli.customizations.amplifygen3.env.utils`."""

import unittest
from collections import OrderedDict
from types import SimpleNamespace
from unittest import mock

from awscli.customizations.amplifygen3.env.utils import (
    BUILT_IN_ENVIRONMENTS,
    SERVICE_TO_ROLLOUT_PRESET,
    INSTANT_ROLLOUT,
    PREVIEW_ENV,
    PREVIEW_ENV_ALIAS_PREFIX,
    RESERVED_ENVIRONMENT_NAMES,
    ROLLOUT_PRESET_TO_SERVICE,
    ROLLOUT_PRESETS,
    _build_name_arg_table,
    _build_app_config_args,
    _is_preview_env,
    _resolve_app_or_exit,
    render_settings_summary,
    validate_custom_environment_name,
    validate_environment_name,
    validate_role_arn,
    validate_rollout_target,
)
from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)


class TestBuiltInEnvironmentsConstant(unittest.TestCase):
    def test_contents_are_exactly_preview_and_production(self):
        self.assertEqual(
            BUILT_IN_ENVIRONMENTS,
            frozenset({'preview', 'production'}),
        )

    def test_is_a_frozenset(self):
        self.assertIsInstance(BUILT_IN_ENVIRONMENTS, frozenset)

    def test_preview_env_constant_matches_default(self):
        self.assertEqual(PREVIEW_ENV, 'preview')

    def test_reserved_environment_names_alias_points_to_same_set(self):
        # RESERVED_ENVIRONMENT_NAMES is the create-side alias for
        # BUILT_IN_ENVIRONMENTS. Both constants must refer to the
        # exact same frozenset so future edits stay in sync.
        self.assertIs(RESERVED_ENVIRONMENT_NAMES, BUILT_IN_ENVIRONMENTS)


class TestValidateEnvironmentName(unittest.TestCase):
    def test_happy_path_returns_stripped_value(self):
        self.assertEqual(validate_environment_name('staging'), 'staging')

    def test_hyphenated_name_is_accepted(self):
        self.assertEqual(
            validate_environment_name('qa-eu-west-1'),
            'qa-eu-west-1',
        )

    def test_digits_after_first_char_are_accepted(self):
        self.assertEqual(
            validate_environment_name('preview-2'),
            'preview-2',
        )

    def test_single_letter_is_accepted(self):
        self.assertEqual(validate_environment_name('a'), 'a')

    def test_single_digit_is_accepted(self):
        # The service's rule (a-z, A-Z, 0-9, no leading/trailing hyphen) admits
        # single-digit names. ``validate_custom_environment_name``
        # (used by ``amplifygen3 env create``) rejects reserved names on
        # top of this; the underlying validator only enforces the
        # syntactic shape.
        self.assertEqual(validate_environment_name('1'), '1')

    def test_uppercase_name_is_accepted(self):
        # Per the service's validation the regex is
        # case-insensitive (a-z AND A-Z). The CLI mirrors that.
        self.assertEqual(validate_environment_name('Staging'), 'Staging')

    def test_mixed_case_with_hyphen_is_accepted(self):
        self.assertEqual(
            validate_environment_name('Pre-Prod'),
            'Pre-Prod',
        )

    def test_leading_digit_is_accepted(self):
        # The service's regex permits a leading digit; the CLI mirrors that
        # rather than imposing the older lowercase-letter-prefix
        # rule.
        self.assertEqual(validate_environment_name('1stage'), '1stage')

    def test_max_length_63_chars_is_accepted(self):
        value = 'a' * 63
        self.assertEqual(validate_environment_name(value), value)

    def test_leading_and_trailing_whitespace_is_stripped(self):
        self.assertEqual(
            validate_environment_name('  staging  '),
            'staging',
        )

    def test_none_is_treated_as_empty(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name(None)
        self.assertEqual(
            str(cm.exception),
            '--name must be a non-empty string.',
        )

    def test_empty_string_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('')
        self.assertEqual(
            str(cm.exception),
            '--name must be a non-empty string.',
        )

    def test_whitespace_only_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('   ')
        self.assertEqual(
            str(cm.exception),
            '--name must be a non-empty string.',
        )

    def test_64_chars_is_rejected_with_length_message(self):
        value = 'a' * 64
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name(value)
        self.assertEqual(
            str(cm.exception),
            '--name exceeds the 63-character limit (got 64 chars).',
        )

    def test_leading_hyphen_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('-stage')
        self.assertEqual(
            str(cm.exception),
            "--name must not start or end with a hyphen (got '-stage').",
        )

    def test_trailing_hyphen_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('stage-')
        self.assertEqual(
            str(cm.exception),
            "--name must not start or end with a hyphen (got 'stage-').",
        )

    def test_single_hyphen_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('-')
        # A single hyphen both starts and ends with a hyphen; the
        # earlier-running leading/trailing check fires first.
        self.assertEqual(
            str(cm.exception),
            "--name must not start or end with a hyphen (got '-').",
        )

    def test_leading_underscore_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('_stage')
        self.assertEqual(
            str(cm.exception),
            "--name must contain only letters, digits, and hyphens "
            "(got '_stage').",
        )

    def test_underscore_in_middle_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('staging_1')
        self.assertEqual(
            str(cm.exception),
            "--name must contain only letters, digits, and hyphens "
            "(got 'staging_1').",
        )

    def test_dot_in_middle_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('my.env')
        self.assertEqual(
            str(cm.exception),
            "--name must contain only letters, digits, and hyphens "
            "(got 'my.env').",
        )

    def test_slash_in_middle_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('my/env')
        self.assertEqual(
            str(cm.exception),
            "--name must contain only letters, digits, and hyphens "
            "(got 'my/env').",
        )

    def test_internal_whitespace_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('my env')
        self.assertEqual(
            str(cm.exception),
            "--name must contain only letters, digits, and hyphens "
            "(got 'my env').",
        )

    def test_length_check_runs_before_hyphen_check(self):
        # A 70-char value with a trailing hyphen fails BOTH the
        # length and trailing-hyphen checks. The design's order
        # invariant says the length error wins because it points at
        # the more specific failing constraint.
        value = 'a' * 69 + '-'
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name(value)
        self.assertIn('exceeds the 63-character limit', str(cm.exception))
        self.assertNotIn('hyphen', str(cm.exception).split('limit')[0])

    def test_hyphen_check_runs_before_pattern_check(self):
        # A short value with a trailing hyphen and an
        # otherwise-invalid character (underscore). The hyphen
        # error wins over the character-class error.
        with self.assertRaises(AmplifyError) as cm:
            validate_environment_name('stag_-')
        self.assertIn('start or end with a hyphen', str(cm.exception))
        self.assertNotIn(
            'only letters, digits, and hyphens',
            str(cm.exception),
        )


class TestValidateCustomEnvironmentName(unittest.TestCase):
    """``validate_custom_environment_name`` adds a reserved-name
    rejection on top of ``validate_environment_name``.

    The service rejects ``preview`` and ``production`` (and any case
    variant) at create time. The CLI
    mirrors the rule locally so the user sees the same wording the
    service would emit, with no round-trip.
    """

    def test_custom_name_passes_through(self):
        self.assertEqual(
            validate_custom_environment_name('staging'),
            'staging',
        )

    def test_uppercase_custom_name_passes_through(self):
        self.assertEqual(
            validate_custom_environment_name('Staging'),
            'Staging',
        )

    def test_strips_whitespace(self):
        self.assertEqual(
            validate_custom_environment_name('  qa  '),
            'qa',
        )

    def test_underlying_validator_failures_propagate(self):
        # An empty-after-strip value still fails through the
        # underlying validator with its specific message.
        with self.assertRaises(AmplifyError) as cm:
            validate_custom_environment_name('')
        self.assertEqual(
            str(cm.exception),
            '--name must be a non-empty string.',
        )

    def test_underlying_pattern_violations_propagate(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_custom_environment_name('my_env')
        self.assertIn(
            'only letters, digits, and hyphens',
            str(cm.exception),
        )

    def test_preview_lowercase_is_rejected_with_service_verbatim_message(
        self,
    ):
        with self.assertRaises(AmplifyError) as cm:
            validate_custom_environment_name('preview')
        self.assertEqual(
            str(cm.exception),
            "'Production' and 'Preview' are reserved environment names.",
        )

    def test_production_lowercase_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_custom_environment_name('production')
        self.assertEqual(
            str(cm.exception),
            "'Production' and 'Preview' are reserved environment names.",
        )

    def test_reserved_name_check_is_case_insensitive(self):
        # The service check uses ignoreCase=true; the CLI mirrors that.
        for variant in (
            'Preview',
            'PREVIEW',
            'PrEvIeW',
            'Production',
            'PRODUCTION',
            'pRoDuCtIoN',
        ):
            with self.subTest(variant=variant):
                with self.assertRaises(AmplifyError) as cm:
                    validate_custom_environment_name(variant)
                self.assertEqual(
                    str(cm.exception),
                    "'Production' and 'Preview' are reserved "
                    "environment names.",
                )

    def test_reserved_name_check_runs_after_pattern_validation(self):
        # A clearly-malformed value (with underscore) hits the
        # underlying syntactic validator first; the reserved-name
        # check only runs after the input is otherwise valid.
        with self.assertRaises(AmplifyError) as cm:
            validate_custom_environment_name('preview_1')
        self.assertIn(
            'only letters, digits, and hyphens',
            str(cm.exception),
        )


class TestValidateRoleArn(unittest.TestCase):
    def test_happy_path_returns_stripped_value(self):
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        self.assertEqual(validate_role_arn(arn), arn)

    def test_role_with_path_is_accepted(self):
        arn = 'arn:aws:iam::123456789012:role/path/MyRole'
        self.assertEqual(validate_role_arn(arn), arn)

    def test_role_with_special_chars_is_accepted(self):
        arn = 'arn:aws:iam::123456789012:role/My-Role_With.Chars+=,@'
        self.assertEqual(validate_role_arn(arn), arn)

    def test_leading_and_trailing_whitespace_is_stripped(self):
        arn = 'arn:aws:iam::123456789012:role/MyRole'
        self.assertEqual(validate_role_arn(f'  {arn}  '), arn)

    def test_none_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_role_arn(None)
        self.assertIn('valid IAM role ARN', str(cm.exception))

    def test_empty_string_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_role_arn('')
        self.assertIn('valid IAM role ARN', str(cm.exception))

    def test_wrong_service_is_rejected(self):
        with self.assertRaises(AmplifyError) as cm:
            validate_role_arn('arn:aws:s3::123456789012:role/MyRole')
        self.assertEqual(
            str(cm.exception),
            "--role-arn must be a valid IAM role ARN "
            "(got 'arn:aws:s3::123456789012:role/MyRole').",
        )

    def test_account_too_short_is_rejected(self):
        with self.assertRaises(AmplifyError):
            validate_role_arn('arn:aws:iam::12345:role/MyRole')

    def test_account_too_long_is_rejected(self):
        with self.assertRaises(AmplifyError):
            validate_role_arn(
                'arn:aws:iam::1234567890123:role/MyRole',
            )

    def test_account_with_letters_is_rejected(self):
        with self.assertRaises(AmplifyError):
            validate_role_arn('arn:aws:iam::abcdefghijkl:role/MyRole')

    def test_missing_role_infix_is_rejected(self):
        with self.assertRaises(AmplifyError):
            validate_role_arn('arn:aws:iam::123456789012:user/MyRole')

    def test_empty_role_name_is_rejected(self):
        with self.assertRaises(AmplifyError):
            validate_role_arn('arn:aws:iam::123456789012:role/')

    def test_role_name_with_disallowed_char_is_rejected(self):
        # `*` is outside the allowed character class.
        with self.assertRaises(AmplifyError):
            validate_role_arn(
                'arn:aws:iam::123456789012:role/Role*Name',
            )

    def test_arn_with_embedded_whitespace_is_rejected(self):
        with self.assertRaises(AmplifyError):
            validate_role_arn(
                'arn:aws:iam::123456789012:role/My Role',
            )

    def test_random_string_is_rejected(self):
        with self.assertRaises(AmplifyError):
            validate_role_arn('not-an-arn')


class TestResolveAppOrExit(unittest.TestCase):
    def _args(self, app=None, config=None):
        return SimpleNamespace(app=app, config=config)

    @mock.patch('awscli.customizations.amplifygen3.env.utils.resolve_app_name')
    def test_returns_resolved_app_name(self, mock_resolve):
        mock_resolve.return_value = 'my_app'
        self.assertEqual(
            _resolve_app_or_exit(self._args(app='my_app')),
            'my_app',
        )
        mock_resolve.assert_called_once_with('my_app', 'amplify.jsonc')

    @mock.patch('awscli.customizations.amplifygen3.env.utils.resolve_app_name')
    def test_forwards_config_path(self, mock_resolve):
        mock_resolve.return_value = 'my_app'
        _resolve_app_or_exit(
            self._args(app=None, config='/tmp/x.jsonc'),
        )
        mock_resolve.assert_called_once_with(None, '/tmp/x.jsonc')

    @mock.patch('awscli.customizations.amplifygen3.env.utils.resolve_app_name')
    def test_defaults_config_to_amplify_jsonc(self, mock_resolve):
        mock_resolve.return_value = 'my_app'
        _resolve_app_or_exit(self._args())
        mock_resolve.assert_called_once_with(None, 'amplify.jsonc')

    @mock.patch('awscli.customizations.amplifygen3.env.utils.resolve_app_name')
    def test_re_raises_with_req64_message_on_underlying_error(
        self,
        mock_resolve,
    ):
        mock_resolve.side_effect = AmplifyError('config malformed')
        with self.assertRaises(AmplifyError) as cm:
            _resolve_app_or_exit(self._args())
        self.assertEqual(
            str(cm.exception),
            "Could not resolve app name. Pass --app, run "
            "from a directory with amplify.jsonc, or run 'aws amplifygen3 "
            "create' first.",
        )

    @mock.patch('awscli.customizations.amplifygen3.env.utils.resolve_app_name')
    def test_raises_with_req64_message_on_empty_resolution(
        self,
        mock_resolve,
    ):
        mock_resolve.return_value = ''
        with self.assertRaises(AmplifyError) as cm:
            _resolve_app_or_exit(self._args())
        self.assertEqual(
            str(cm.exception),
            "Could not resolve app name. Pass --app, run "
            "from a directory with amplify.jsonc, or run 'aws amplifygen3 "
            "create' first.",
        )

    @mock.patch('awscli.customizations.amplifygen3.env.utils.resolve_app_name')
    def test_raises_with_req64_message_on_none_resolution(
        self,
        mock_resolve,
    ):
        mock_resolve.return_value = None
        with self.assertRaises(AmplifyError) as cm:
            _resolve_app_or_exit(self._args())
        self.assertEqual(
            str(cm.exception),
            "Could not resolve app name. Pass --app, run "
            "from a directory with amplify.jsonc, or run 'aws amplifygen3 "
            "create' first.",
        )


class TestBuildNameArgTable(unittest.TestCase):
    def test_returns_ordered_dict_with_single_entry(self):
        table = _build_name_arg_table(
            required=True,
            help_text='Environment name.',
        )
        self.assertIsInstance(table, OrderedDict)
        self.assertEqual(list(table.keys()), ['name'])

    def test_entry_is_short_alias_argument(self):
        table = _build_name_arg_table(
            required=True,
            help_text='Environment name.',
        )
        self.assertIsInstance(table['name'], _ShortAliasArgument)

    def test_required_flag_is_threaded_through(self):
        table_required = _build_name_arg_table(
            required=True,
            help_text='x',
        )
        table_optional = _build_name_arg_table(
            required=False,
            help_text='x',
        )
        self.assertTrue(table_required['name'].required)
        self.assertFalse(table_optional['name'].required)


class TestBuildAppConfigArgs(unittest.TestCase):
    def test_returns_ordered_dict_with_app_then_config(self):
        table = _build_app_config_args()
        self.assertIsInstance(table, OrderedDict)
        self.assertEqual(list(table.keys()), ['app', 'config'])

    def test_both_entries_are_short_alias_arguments(self):
        table = _build_app_config_args()
        self.assertIsInstance(table['app'], _ShortAliasArgument)
        self.assertIsInstance(table['config'], _ShortAliasArgument)

    def test_both_entries_are_optional(self):
        table = _build_app_config_args()
        self.assertFalse(table['app'].required)
        self.assertFalse(table['config'].required)


class TestRenderSettingsSummary(unittest.TestCase):
    def test_single_flag_emits_header_and_one_bullet(self):
        applied = OrderedDict([('role_arn', 'arn:...:role/MyRole')])
        out = render_settings_summary('production', 'my_app', applied)
        self.assertIn(
            "\u2713 Updated environment 'production' in app 'my_app'",
            out,
        )
        self.assertIn('\u2022 role-arn:', out)
        self.assertIn('arn:...:role/MyRole', out)
        self.assertTrue(out.endswith('\n'))

    def test_multi_flag_preserves_input_order(self):
        applied = OrderedDict(
            [
                ('auto_promote', 'disable'),
                ('role_arn', 'arn:...:role/X'),
                ('access_control', 'all'),
            ]
        )
        out = render_settings_summary('production', 'my_app', applied)
        ap_pos = out.index('auto-promote')
        ra_pos = out.index('role-arn')
        ac_pos = out.index('access-control')
        self.assertLess(ap_pos, ra_pos)
        self.assertLess(ra_pos, ac_pos)

    def test_setting_labels_are_mapped_to_display_keys(self):
        applied = OrderedDict(
            [
                ('role_arn', 'a'),
                ('skew_protection', 'enable'),
                ('auto_promote', 'disable'),
                ('access_control', 'none'),
                ('name', 'qa'),
            ]
        )
        out = render_settings_summary('staging', 'my_app', applied)
        for display_key in (
            'role-arn',
            'skew-protection',
            'auto-promote',
            'access-control',
            'name',
        ):
            self.assertIn(display_key, out)
        # The python identifier form must NOT leak into the output.
        self.assertNotIn('role_arn', out)
        self.assertNotIn('skew_protection', out)
        self.assertNotIn('auto_promote', out)
        self.assertNotIn('access_control', out)

    def test_empty_changes_emits_only_header(self):
        out = render_settings_summary(
            'production',
            'my_app',
            OrderedDict(),
        )
        self.assertEqual(
            out,
            "\u2713 Updated environment 'production' in app 'my_app'\n",
        )

    def test_returns_str_type(self):
        out = render_settings_summary(
            'staging',
            'my_app',
            OrderedDict([('name', 'qa')]),
        )
        self.assertIsInstance(out, str)


class TestRolloutPresetCatalog(unittest.TestCase):
    """The rollout catalog constants are the single source of truth
    for the friendly->enum mapping and the preview-only guard."""

    def test_instant_rollout_sentinel_value(self):
        self.assertEqual(INSTANT_ROLLOUT, 'instant')

    def test_rollout_presets_exact_values_and_order(self):
        self.assertEqual(
            ROLLOUT_PRESETS,
            (
                'instant',
                'canary-10pct-5m',
                'canary-10pct-15m',
                'canary-10pct-30m',
                'linear-10pct-1m',
                'linear-10pct-3m',
                'linear-10pct-10m',
            ),
        )

    def test_rollout_presets_is_a_tuple(self):
        self.assertIsInstance(ROLLOUT_PRESETS, tuple)

    def test_instant_is_the_first_preset(self):
        self.assertEqual(ROLLOUT_PRESETS[0], INSTANT_ROLLOUT)

    def test_preset_to_service_exact_mapping(self):
        self.assertEqual(
            ROLLOUT_PRESET_TO_SERVICE,
            {
                'instant': 'ALL_AT_ONCE',
                'canary-10pct-5m': 'CANARY_10_PERCENT_5_MINUTES',
                'canary-10pct-15m': 'CANARY_10_PERCENT_15_MINUTES',
                'canary-10pct-30m': 'CANARY_10_PERCENT_30_MINUTES',
                'linear-10pct-1m': 'LINEAR_10_PERCENT_EVERY_1_MINUTE',
                'linear-10pct-3m': 'LINEAR_10_PERCENT_EVERY_3_MINUTES',
                'linear-10pct-10m': 'LINEAR_10_PERCENT_EVERY_10_MINUTES',
            },
        )

    def test_preset_to_service_is_total_over_rollout_presets(self):
        # Every friendly preset has exactly one service enum entry.
        self.assertEqual(
            set(ROLLOUT_PRESET_TO_SERVICE.keys()),
            set(ROLLOUT_PRESETS),
        )
        for preset in ROLLOUT_PRESETS:
            self.assertIn(preset, ROLLOUT_PRESET_TO_SERVICE)

    def test_service_to_rollout_preset_round_trips(self):
        # SERVICE_TO_ROLLOUT_PRESET[ROLLOUT_PRESET_TO_SERVICE[p]] == p for every p.
        for preset in ROLLOUT_PRESETS:
            with self.subTest(preset=preset):
                self.assertEqual(
                    SERVICE_TO_ROLLOUT_PRESET[
                        ROLLOUT_PRESET_TO_SERVICE[preset]
                    ],
                    preset,
                )

    def test_reverse_map_is_total_over_forward_map(self):
        # The reverse map has exactly one entry per forward enum value.
        self.assertEqual(
            len(SERVICE_TO_ROLLOUT_PRESET),
            len(ROLLOUT_PRESET_TO_SERVICE),
        )
        self.assertEqual(
            set(SERVICE_TO_ROLLOUT_PRESET.keys()),
            set(ROLLOUT_PRESET_TO_SERVICE.values()),
        )


class TestIsPreviewEnv(unittest.TestCase):
    def test_preview_alias_prefix_constant(self):
        self.assertEqual(PREVIEW_ENV_ALIAS_PREFIX, 'preview-')

    def test_builtin_preview_is_preview_env(self):
        self.assertTrue(_is_preview_env('preview'))

    def test_ephemeral_preview_alias_is_preview_env(self):
        self.assertTrue(_is_preview_env('preview-pr-123'))

    def test_production_is_not_preview_env(self):
        self.assertFalse(_is_preview_env('production'))

    def test_custom_name_preview2_is_not_preview_env(self):
        # 'preview2' does not equal 'preview' and lacks the 'preview-'
        # prefix, so it is a plain custom env.
        self.assertFalse(_is_preview_env('preview2'))

    def test_custom_name_prod_preview_is_not_preview_env(self):
        self.assertFalse(_is_preview_env('prod-preview'))

    def test_custom_env_is_not_preview_env(self):
        self.assertFalse(_is_preview_env('staging'))


class TestValidateRolloutTarget(unittest.TestCase):
    _NON_INSTANT_PRESETS = tuple(
        p for p in ROLLOUT_PRESETS if p != INSTANT_ROLLOUT
    )
    _PREVIEW_TARGETS = ('preview', 'preview-pr-123')
    _NON_PREVIEW_TARGETS = ('production', 'staging')

    def test_rejects_every_non_instant_preset_on_preview_targets(self):
        for env_name in self._PREVIEW_TARGETS:
            for preset in self._NON_INSTANT_PRESETS:
                with self.subTest(env=env_name, preset=preset):
                    with self.assertRaises(AmplifyError) as cm:
                        validate_rollout_target(preset, env_name)
                    self.assertEqual(
                        str(cm.exception),
                        f"Gradual rollouts are not supported on the "
                        f"preview environment; '{env_name}' cannot "
                        f"set --rollout {preset}.",
                    )

    def test_accepts_every_non_instant_preset_on_non_preview_targets(
        self,
    ):
        for env_name in self._NON_PREVIEW_TARGETS:
            for preset in self._NON_INSTANT_PRESETS:
                with self.subTest(env=env_name, preset=preset):
                    self.assertEqual(
                        validate_rollout_target(preset, env_name),
                        preset,
                    )

    def test_accepts_instant_on_every_env_and_returns_unchanged(self):
        for env_name in (
            'preview',
            'preview-pr-123',
            'production',
            'staging',
        ):
            with self.subTest(env=env_name):
                self.assertEqual(
                    validate_rollout_target(INSTANT_ROLLOUT, env_name),
                    INSTANT_ROLLOUT,
                )

    def test_returns_preset_unchanged_on_success(self):
        self.assertEqual(
            validate_rollout_target('canary-10pct-15m', 'production'),
            'canary-10pct-15m',
        )


class TestRenderSettingsSummaryRollout(unittest.TestCase):
    def test_single_rollout_flag_renders_bullet_verbatim(self):
        applied = OrderedDict([('rollout', 'canary-10pct-15m')])
        out = render_settings_summary('production', 'my_app', applied)
        self.assertIn('\u2022 rollout:', out)
        self.assertIn('canary-10pct-15m', out)
        self.assertTrue(out.endswith('\n'))

    def test_instant_rollout_renders_verbatim(self):
        applied = OrderedDict([('rollout', 'instant')])
        out = render_settings_summary('production', 'my_app', applied)
        self.assertIn('\u2022 rollout:', out)
        self.assertIn('instant', out)

    def test_multi_flag_with_rollout_preserves_input_order(self):
        applied = OrderedDict(
            [
                ('auto_promote', 'disable'),
                ('rollout', 'canary-10pct-15m'),
                ('role_arn', 'arn:...:role/X'),
            ]
        )
        out = render_settings_summary('production', 'my_app', applied)
        ap_pos = out.index('auto-promote')
        ro_pos = out.index('rollout')
        ra_pos = out.index('role-arn')
        self.assertLess(ap_pos, ro_pos)
        self.assertLess(ro_pos, ra_pos)


class TestValidatorErrorClassification(unittest.TestCase):
    """Pin the exit code each local validator reports.

    Asserting the class alone is not enough: every class here derives
    from ``AmplifyError``, so an ``assertRaises(ValidationError)`` would
    still pass if the code regressed. The code is what a caller
    branches on, so it is asserted directly.
    """

    def _rejects_with(self, cls, rc, fn, *args):
        with self.assertRaises(cls) as ctx:
            fn(*args)
        self.assertEqual(ctx.exception.exit_code, rc)

    def test_environment_name_rejections_are_param_validation(self):
        for value in ('', '   ', 'a' * 64, '-stage', 'stage-', 'sta ge'):
            with self.subTest(value=value):
                self._rejects_with(
                    ValidationError,
                    PARAM_VALIDATION_ERROR_RC,
                    validate_environment_name,
                    value,
                )

    def test_reserved_custom_environment_name_is_param_validation(self):
        for value in ('preview', 'Production'):
            with self.subTest(value=value):
                self._rejects_with(
                    ValidationError,
                    PARAM_VALIDATION_ERROR_RC,
                    validate_custom_environment_name,
                    value,
                )

    def test_role_arn_rejection_is_param_validation(self):
        self._rejects_with(
            ValidationError,
            PARAM_VALIDATION_ERROR_RC,
            validate_role_arn,
            'not-an-arn',
        )

    def test_rollout_target_rejection_is_param_validation(self):
        for env_name in (PREVIEW_ENV, f'{PREVIEW_ENV_ALIAS_PREFIX}pr-1'):
            with self.subTest(env_name=env_name):
                self._rejects_with(
                    ValidationError,
                    PARAM_VALIDATION_ERROR_RC,
                    validate_rollout_target,
                    'canary-10pct-5m',
                    env_name,
                )

    @mock.patch('awscli.customizations.amplifygen3.env.utils.resolve_app_name')
    def test_malformed_config_is_configuration_error(self, mock_resolve):
        mock_resolve.side_effect = AmplifyError('amplify.jsonc is malformed')
        with self.assertRaises(ConfigError) as ctx:
            _resolve_app_or_exit(
                SimpleNamespace(app=None, config=None),
            )
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)

    @mock.patch('awscli.customizations.amplifygen3.env.utils.resolve_app_name')
    def test_unresolved_app_is_configuration_error(self, mock_resolve):
        mock_resolve.return_value = ''
        with self.assertRaises(ConfigError) as ctx:
            _resolve_app_or_exit(
                SimpleNamespace(app=None, config=None),
            )
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)


class TestCheckBranchPatternSyntax(unittest.TestCase):
    """The local pattern check env create runs before creating the role.

    It mirrors the service's CreateEnvironment rules for a custom
    environment: letters, digits, '-', '_', '.', '/', a trailing '*', a
    leading '!'.
    """

    def _check(self, patterns):
        from awscli.customizations.amplifygen3.env.utils import (
            check_branch_pattern_syntax,
        )

        return check_branch_pattern_syntax(patterns)

    def test_patterns_the_service_accepts_pass(self):
        self.assertIsNone(
            self._check(
                [
                    'main',
                    'release/1.2',
                    'feature_x-y.z',
                    'release/*',
                    'release-*',
                    '*',
                    '!main',
                    '!release/*',
                    '!*',
                ]
            )
        )

    def test_patterns_the_service_refuses_are_rejected(self):
        from awscli.customizations.amplifygen3.exceptions import (
            ValidationError,
        )

        for pattern in (
            'feat+x',
            'a b',
            'rel*ease',
            '**',
            '*/x',
            '!',
            '!!main',
            'main!',
            'ü',
        ):
            with self.subTest(pattern=pattern):
                with self.assertRaises(ValidationError) as ctx:
                    self._check(['main', pattern])
                self.assertIn(
                    f"--git-branch '{pattern}' is not a valid branch pattern.",
                    str(ctx.exception),
                )
