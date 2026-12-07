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
"""Tests for the customer env-var flag parsing/mapping module.

No service mocking: the module under test only touches the filesystem to
read ``--integ-secret-env-file``, so the tests write real dotenv files into a
temporary directory and otherwise exercise pure functions. Error
strings are pinned verbatim — they are part of the CX contract.
"""

import os
import shutil
import tempfile
import unittest
from argparse import Namespace

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.env_vars import (
    DEPLOYED_KEY_FIELD,
    ENV_VAR_VALUE_MAX_LEN,
    MAX_ENV_VARS,
    PLAINTEXT,
    SENSITIVE,
    EnvVar,
    EnvVarSpec,
    build_env_var_inputs,
    build_prefix_rename_inputs,
    env_var_flags_present,
    parse_customer_env_vars,
    parse_env_var_flags,
    parse_remove_env_var_flags,
    unsupported_env_var_flags_message,
    validate_no_upsert_remove_overlap,
)
from awscli.customizations.amplifygen3.integration.types import (
    ENV_VAR_KEY_MAX_LEN,
)


def args(
    integ_env_var=None,
    integ_secret_env_var=None,
    integ_secret_env_file=None,
    integ_env_var_unset=None,
):
    """Build a ``parsed_args`` stand-in for the env-var flags."""
    return Namespace(
        integ_env_var=integ_env_var,
        integ_secret_env_var=integ_secret_env_var,
        integ_secret_env_file=integ_secret_env_file,
        integ_env_var_unset=integ_env_var_unset,
    )


class DotenvTempDirTestCase(unittest.TestCase):
    """Base class providing a scratch dir for dotenv fixtures."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir, True)

    def write_env_file(self, contents, name='app.env'):
        path = os.path.join(self.tmpdir, name)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(contents)
        return path


class TestParseEnvVarFlagsPlaintext(unittest.TestCase):
    """``--integ-env-var`` grammar and validation."""

    def test_no_flags_yields_empty_spec(self):
        spec = parse_env_var_flags(args())
        self.assertEqual(spec, EnvVarSpec())
        self.assertTrue(spec.is_empty())
        self.assertEqual(spec.keys(), [])
        self.assertEqual(spec.secret_keys(), [])

    def test_missing_attributes_are_tolerated(self):
        """The frames share this module; a command that has not
        declared every flag must not blow up."""
        spec = parse_env_var_flags(Namespace())
        self.assertTrue(spec.is_empty())

    def test_single_key_value(self):
        spec = parse_env_var_flags(args(integ_env_var=['QUEUE_URL=https://q']))
        self.assertEqual(
            spec.variables,
            (EnvVar('QUEUE_URL', 'https://q', PLAINTEXT),),
        )

    def test_flag_order_is_preserved(self):
        spec = parse_env_var_flags(
            args(integ_env_var=['B=2', 'A=1', 'C=3']),
        )
        self.assertEqual(spec.keys(), ['B', 'A', 'C'])

    def test_value_may_contain_equals_signs(self):
        """Split on the *first* ``=`` only."""
        spec = parse_env_var_flags(args(integ_env_var=['DSN=a=b=c']))
        self.assertEqual(spec.variables[0].value, 'a=b=c')

    def test_empty_value_rejected(self):
        """The service's EnvironmentVariableValue has min length 1, so
        ``KEY=`` must fail here with a clear message rather than as
        botocore's generic ParamValidation error."""
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_env_var=['EMPTY=']))
        self.assertEqual(
            str(ctx.exception),
            "Value for environment variable 'EMPTY' cannot be empty. "
            'Give it a value, or leave the variable out. To remove an '
            "existing variable, use 'aws amplifygen3 integration edit "
            "--integ-env-var-unset EMPTY'.",
        )

    def test_bare_key_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_env_var=['QUEUE_URL']))
        self.assertEqual(
            str(ctx.exception),
            "--integ-env-var must be KEY=VALUE (got 'QUEUE_URL').",
        )

    def test_value_min_length_matches_bundled_model(self):
        import json
        import os

        import awscli
        from awscli.customizations.amplifygen3.integration.env_vars import (
            ENV_VAR_VALUE_MAX_LEN,
            ENV_VAR_VALUE_MIN_LEN,
        )

        model_path = os.path.join(
            os.path.dirname(awscli.__file__),
            'botocore',
            'data',
            'amplifygen3',
            '2025-09-18',
            'service-2.json',
        )
        with open(model_path) as f:
            shape = json.load(f)['shapes']['EnvironmentVariableValue']
        self.assertEqual(ENV_VAR_VALUE_MIN_LEN, shape['min'])
        self.assertEqual(ENV_VAR_VALUE_MAX_LEN, shape['max'])

    def test_type_is_plaintext(self):
        spec = parse_env_var_flags(args(integ_env_var=['A=1']))
        self.assertEqual(spec.variables[0].type, 'PLAINTEXT')

    def test_leading_digit_key_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_env_var=['1BAD=x']))
        self.assertEqual(
            str(ctx.exception),
            "Invalid environment variable key '1BAD': must match "
            'pattern ^[a-zA-Z][a-zA-Z0-9_]*$.',
        )

    def test_hyphenated_key_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_env_var=['BAD-KEY=x']))
        self.assertIn("'BAD-KEY'", str(ctx.exception))
        self.assertIn('^[a-zA-Z][a-zA-Z0-9_]*$', str(ctx.exception))

    def test_empty_key_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_env_var=['=value']))
        self.assertIn("key ''", str(ctx.exception))

    def test_lowercase_and_inner_underscore_keys_accepted(self):
        """The Smithy pattern is case-insensitive; only ``--prefix``
        is uppercase-only."""
        spec = parse_env_var_flags(
            args(integ_env_var=['lower_case9=2', 'a_b=3']),
        )
        self.assertEqual(spec.keys(), ['lower_case9', 'a_b'])

    def test_leading_underscore_key_rejected(self):
        """The service's EnvironmentVariableKey pattern requires a
        leading letter, so the client check must reject ``_`` first
        rather than let the request fail server-side.
        """
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_env_var=['_private=1']))
        self.assertIn("'_private'", str(ctx.exception))

    def test_key_at_max_length_accepted(self):
        key = 'K' * ENV_VAR_KEY_MAX_LEN
        spec = parse_env_var_flags(args(integ_env_var=[f'{key}=v']))
        self.assertEqual(spec.keys(), [key])

    def test_key_over_max_length_rejected(self):
        key = 'K' * (ENV_VAR_KEY_MAX_LEN + 1)
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_env_var=[f'{key}=v']))
        self.assertEqual(
            str(ctx.exception),
            f"Invalid environment variable key '{key}': violates "
            'max length 128.',
        )

    def test_value_at_max_length_accepted(self):
        value = 'v' * ENV_VAR_VALUE_MAX_LEN
        spec = parse_env_var_flags(args(integ_env_var=[f'BIG={value}']))
        self.assertEqual(len(spec.variables[0].value), 4096)

    def test_value_over_max_length_rejected(self):
        value = 'v' * (ENV_VAR_VALUE_MAX_LEN + 1)
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_env_var=[f'BIG={value}']))
        self.assertEqual(
            str(ctx.exception),
            "Value for environment variable 'BIG' violates max "
            'length 4096 (got 4097).',
        )

    def test_duplicate_env_var_keys_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_env_var=['A=1', 'A=2']))
        self.assertEqual(
            str(ctx.exception),
            "Duplicate environment variable key 'A' (given twice "
            'via --integ-env-var).',
        )

    def test_string_value_treated_as_single_occurrence(self):
        """Defensive: a non-list value must not iterate characters."""
        spec = parse_env_var_flags(args(integ_env_var='A=1'))
        self.assertEqual(spec.keys(), ['A'])


class TestParseSecretEnvVarFlags(DotenvTempDirTestCase):
    """``--integ-secret-env-var`` + ``--integ-secret-env-file`` interplay."""

    def test_secret_value_from_file(self):
        path = self.write_env_file('TOKEN=s3cret\n')
        spec = parse_env_var_flags(
            args(integ_secret_env_var=['TOKEN'], integ_secret_env_file=path),
        )
        self.assertEqual(
            spec.variables,
            (EnvVar('TOKEN', 's3cret', SENSITIVE),),
        )
        self.assertEqual(spec.secret_keys(), ['TOKEN'])

    def test_secret_key_is_consumed_not_duplicated_as_plaintext(self):
        path = self.write_env_file('TOKEN=s3cret\nPLAIN=1\n')
        spec = parse_env_var_flags(
            args(integ_secret_env_var=['TOKEN'], integ_secret_env_file=path),
        )
        # PLAIN is not named as a secret, so it is ignored — the
        # file is a secrets-only value source.
        self.assertEqual(spec.keys(), ['TOKEN'])
        self.assertEqual(spec.secret_keys(), ['TOKEN'])

    def test_secret_with_value_on_command_line_rejected(self):
        path = self.write_env_file('TOKEN=s3cret\n')
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(
                args(
                    integ_secret_env_var=['TOKEN=s3cret'],
                    integ_secret_env_file=path,
                ),
            )
        self.assertEqual(
            str(ctx.exception),
            'Secret values are not accepted on the command line. '
            'Put TOKEN in a dotenv file and pass it via --integ-secret-env-file.',
        )

    def test_secret_with_value_never_echoes_the_value(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(
                args(integ_secret_env_var=['TOKEN=hunter2']),
            )
        self.assertNotIn('hunter2', str(ctx.exception))

    def test_secret_without_env_file_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_secret_env_var=['TOKEN']))
        self.assertEqual(
            str(ctx.exception),
            '--integ-secret-env-var requires --integ-secret-env-file to supply the '
            'value.',
        )

    def test_secret_missing_from_file_rejected(self):
        path = self.write_env_file('OTHER=1\n')
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(
                args(
                    integ_secret_env_var=['TOKEN'], integ_secret_env_file=path
                ),
            )
        self.assertEqual(
            str(ctx.exception),
            "Secret env var 'TOKEN' has no value. Add it to the "
            'file passed via --integ-secret-env-file.',
        )

    def test_secret_with_empty_value_in_file_rejected(self):
        """``amplifygen3 var download`` writes SENSITIVE entries as
        ``KEY=``; that placeholder must not ship as an empty
        secret."""
        path = self.write_env_file('TOKEN=\n')
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(
                args(
                    integ_secret_env_var=['TOKEN'], integ_secret_env_file=path
                ),
            )
        self.assertIn(
            "Secret env var 'TOKEN' has no value.", str(ctx.exception)
        )

    def test_bad_secret_key_shape_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_secret_env_var=['bad-key']))
        self.assertIn(
            "Invalid environment variable key 'bad-key'", str(ctx.exception)
        )

    def test_duplicate_secret_keys_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(
                args(integ_secret_env_var=['TOKEN', 'TOKEN']),
            )
        self.assertEqual(
            str(ctx.exception),
            "Duplicate environment variable key 'TOKEN' (given "
            'twice via --integ-secret-env-var).',
        )

    def test_key_given_as_both_plaintext_and_secret_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(
                args(
                    integ_env_var=['TOKEN=1'], integ_secret_env_var=['TOKEN']
                ),
            )
        self.assertEqual(
            str(ctx.exception),
            "Duplicate environment variable key 'TOKEN' (given "
            'both via --integ-env-var and --integ-secret-env-var).',
        )

    def test_multiple_secrets_keep_flag_order(self):
        path = self.write_env_file('B=2\nA=1\n')
        spec = parse_env_var_flags(
            args(integ_secret_env_var=['A', 'B'], integ_secret_env_file=path),
        )
        self.assertEqual(spec.keys(), ['A', 'B'])


class TestParseEnvFile(DotenvTempDirTestCase):
    """``--integ-secret-env-file`` is a secrets-only value source:
    read exclusively for keys named via ``--integ-secret-env-var``."""

    def test_unnamed_file_keys_are_ignored(self):
        """Extra keys (an app .env) never become variables."""
        path = self.write_env_file('TOKEN=s3cret\nA=1\nB=2\n')
        spec = parse_env_var_flags(
            args(
                integ_secret_env_var=['TOKEN'],
                integ_secret_env_file=path,
            )
        )
        self.assertEqual(
            spec.variables, (EnvVar('TOKEN', 's3cret', SENSITIVE),)
        )

    def test_file_without_secret_keys_rejected(self):
        path = self.write_env_file('A=1\n')
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_secret_env_file=path))
        self.assertEqual(
            str(ctx.exception),
            '--integ-secret-env-file is read only for the keys '
            'named via --integ-secret-env-var. Name the secret '
            'keys, and pass plaintext variables with '
            '--integ-env-var.',
        )

    def test_file_key_colliding_with_env_var_ignored(self):
        """An unnamed file key does not collide with a plaintext
        flag — it is simply not read."""
        path = self.write_env_file('A=fromfile\nTOKEN=s3cret\n')
        spec = parse_env_var_flags(
            args(
                integ_env_var=['A=1'],
                integ_secret_env_var=['TOKEN'],
                integ_secret_env_file=path,
            )
        )
        self.assertEqual(
            spec.variables,
            (
                EnvVar('A', '1', PLAINTEXT),
                EnvVar('TOKEN', 's3cret', SENSITIVE),
            ),
        )

    def test_overlong_secret_value_rejected(self):
        path = self.write_env_file(
            f"BIG={'v' * (ENV_VAR_VALUE_MAX_LEN + 1)}\n",
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(
                args(
                    integ_secret_env_var=['BIG'],
                    integ_secret_env_file=path,
                )
            )
        self.assertIn(
            "Value for environment variable 'BIG'", str(ctx.exception)
        )

    def test_missing_file_raises_amplify_error(self):
        """The dotenv parser owns file-not-found / parse errors."""
        path = os.path.join(self.tmpdir, 'nope.env')
        with self.assertRaises(AmplifyError) as ctx:
            parse_env_var_flags(
                args(
                    integ_secret_env_var=['TOKEN'],
                    integ_secret_env_file=path,
                )
            )
        self.assertIn('Dotenv file not found', str(ctx.exception))

    def test_malformed_file_raises_amplify_error(self):
        path = self.write_env_file('not an assignment\n')
        with self.assertRaises(AmplifyError) as ctx:
            parse_env_var_flags(
                args(
                    integ_secret_env_var=['TOKEN'],
                    integ_secret_env_file=path,
                )
            )
        self.assertIn('Failed to parse', str(ctx.exception))


class TestOrderingAndLimits(DotenvTempDirTestCase):
    """Deterministic ordering and the 50-var bound."""

    def test_order_is_env_var_then_secrets(self):
        path = self.write_env_file(
            'IGNORED=1\nTOKEN=s3cret\n',
        )
        spec = parse_env_var_flags(
            args(
                integ_env_var=['FLAG_TWO=b', 'FLAG_ONE=a'],
                integ_secret_env_var=['TOKEN'],
                integ_secret_env_file=path,
            )
        )
        self.assertEqual(
            spec.keys(),
            [
                'FLAG_TWO',
                'FLAG_ONE',
                'TOKEN',
            ],
        )
        self.assertEqual(
            [v.type for v in spec.variables],
            [PLAINTEXT, PLAINTEXT, SENSITIVE],
        )

    def test_exactly_fifty_vars_accepted(self):
        flags = [f'K{i}=v' for i in range(MAX_ENV_VARS)]
        spec = parse_env_var_flags(args(integ_env_var=flags))
        self.assertEqual(len(spec.variables), 50)

    def test_fifty_one_vars_rejected(self):
        flags = [f'K{i}=v' for i in range(MAX_ENV_VARS + 1)]
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(args(integ_env_var=flags))
        self.assertEqual(
            str(ctx.exception),
            'Too many environment variables (51); the limit is 50 '
            'per integration.',
        )

    def test_limit_counts_all_sources_together(self):
        path = self.write_env_file(
            ''.join(f'F{i}=v\n' for i in range(26)),
        )
        flags = [f'K{i}=v' for i in range(25)]
        secrets = [f'F{i}' for i in range(26)]
        with self.assertRaises(ValidationError) as ctx:
            parse_env_var_flags(
                args(
                    integ_env_var=flags,
                    integ_secret_env_var=secrets,
                    integ_secret_env_file=path,
                )
            )
        self.assertIn('(51)', str(ctx.exception))


class TestBuildEnvVarInputs(unittest.TestCase):
    """Mapping onto ``EnvironmentVariableInput`` dicts."""

    _SPEC = EnvVarSpec(
        (
            EnvVar('QUEUE_URL', 'https://q', PLAINTEXT),
            EnvVar('TOKEN', 's3cret', SENSITIVE),
        )
    )

    def test_deployed_key_field_constant(self):
        self.assertEqual(DEPLOYED_KEY_FIELD, 'KeyOverride')

    def test_empty_spec_yields_empty_list(self):
        self.assertEqual(build_env_var_inputs(EnvVarSpec()), [])

    def test_without_prefix_omits_deployed_key(self):
        self.assertEqual(
            build_env_var_inputs(self._SPEC),
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://q',
                    'Type': 'PLAINTEXT',
                },
                {'Key': 'TOKEN', 'Value': 's3cret', 'Type': 'SENSITIVE'},
            ],
        )

    def test_with_prefix_stamps_deployed_key(self):
        self.assertEqual(
            build_env_var_inputs(self._SPEC, 'BACKEND'),
            [
                {
                    'Key': 'QUEUE_URL',
                    'Value': 'https://q',
                    'Type': 'PLAINTEXT',
                    'KeyOverride': 'BACKEND_QUEUE_URL',
                },
                {
                    'Key': 'TOKEN',
                    'Value': 's3cret',
                    'Type': 'SENSITIVE',
                    'KeyOverride': 'BACKEND_TOKEN',
                },
            ],
        )

    def test_key_stays_unprefixed(self):
        inputs = build_env_var_inputs(self._SPEC, 'BACKEND')
        self.assertEqual(inputs[0]['Key'], 'QUEUE_URL')

    def test_order_matches_spec(self):
        inputs = build_env_var_inputs(self._SPEC, 'BACKEND')
        self.assertEqual([i['Key'] for i in inputs], ['QUEUE_URL', 'TOKEN'])

    def test_bad_prefix_shape_rejected(self):
        """Reuses ``types.validate_prefix_shape`` — same message as
        the 1P prefix path."""
        with self.assertRaises(ValidationError) as ctx:
            build_env_var_inputs(self._SPEC, 'backend')
        self.assertEqual(
            str(ctx.exception),
            "--prefix must be uppercase snake_case starting with a letter "
            "(got 'backend').",
        )

    def test_overlong_deployed_key_rejected(self):
        key = 'K' * ENV_VAR_KEY_MAX_LEN
        spec = EnvVarSpec((EnvVar(key, 'v', PLAINTEXT),))
        with self.assertRaises(ValidationError) as ctx:
            build_env_var_inputs(spec, 'PFX')
        msg = str(ctx.exception)
        self.assertIn("Invalid env-var prefix 'PFX'", msg)
        self.assertIn('violates max length 128', msg)

    def test_deployed_key_at_max_length_accepted(self):
        key = 'K' * (ENV_VAR_KEY_MAX_LEN - len('PFX_'))
        spec = EnvVarSpec((EnvVar(key, 'v', PLAINTEXT),))
        inputs = build_env_var_inputs(spec, 'PFX')
        self.assertEqual(
            len(inputs[0][DEPLOYED_KEY_FIELD]),
            ENV_VAR_KEY_MAX_LEN,
        )

    def test_empty_prefix_treated_as_unset(self):
        """An absent ``--prefix`` may arrive as ``''`` depending on
        the frame; it must not stamp a leading-underscore key."""
        inputs = build_env_var_inputs(self._SPEC, '')
        self.assertNotIn(DEPLOYED_KEY_FIELD, inputs[0])


class TestParseRemoveEnvVarFlags(unittest.TestCase):
    """``--integ-env-var-unset`` (edit only)."""

    def test_no_flag_yields_empty_list(self):
        self.assertEqual(parse_remove_env_var_flags(args()), [])

    def test_keys_in_flag_order(self):
        self.assertEqual(
            parse_remove_env_var_flags(
                args(integ_env_var_unset=['B', 'A']),
            ),
            ['B', 'A'],
        )

    def test_repeated_key_collapsed(self):
        self.assertEqual(
            parse_remove_env_var_flags(
                args(integ_env_var_unset=['A', 'B', 'A']),
            ),
            ['A', 'B'],
        )

    def test_key_value_form_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_remove_env_var_flags(args(integ_env_var_unset=['A=1']))
        self.assertEqual(
            str(ctx.exception),
            "--integ-env-var-unset takes a key only, without a value "
            "(got 'A=1').",
        )

    def test_bad_key_shape_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_remove_env_var_flags(args(integ_env_var_unset=['1BAD']))
        self.assertIn(
            "Invalid environment variable key '1BAD'", str(ctx.exception)
        )


class TestValidateNoUpsertRemoveOverlap(unittest.TestCase):
    """Edit-time upsert ∩ remove guard."""

    _SPEC = EnvVarSpec(
        (
            EnvVar('A', '1', PLAINTEXT),
            EnvVar('TOKEN', 's', SENSITIVE),
        )
    )

    def test_disjoint_sets_pass(self):
        validate_no_upsert_remove_overlap(self._SPEC, ['B', 'C'])

    def test_empty_inputs_pass(self):
        validate_no_upsert_remove_overlap(EnvVarSpec(), [])

    def test_plaintext_overlap_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_no_upsert_remove_overlap(self._SPEC, ['A'])
        self.assertEqual(
            str(ctx.exception),
            "'A' cannot be both set and removed in the same edit.",
        )

    def test_secret_overlap_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_no_upsert_remove_overlap(self._SPEC, ['TOKEN'])
        self.assertIn(
            "'TOKEN' cannot be both set and removed", str(ctx.exception)
        )

    def test_first_overlapping_key_reported(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_no_upsert_remove_overlap(
                self._SPEC,
                ['B', 'TOKEN', 'A'],
            )
        self.assertIn("'TOKEN'", str(ctx.exception))


class TestEnvVarFlagsPresent(unittest.TestCase):
    """Predicate used by the frames' capability gate / no-op guard."""

    def test_absent_for_no_flags(self):
        self.assertFalse(env_var_flags_present(args()))

    def test_absent_for_missing_attributes(self):
        self.assertFalse(env_var_flags_present(Namespace()))

    def test_present_for_env_var(self):
        self.assertTrue(env_var_flags_present(args(integ_env_var=['A=1'])))

    def test_present_for_secret_env_var(self):
        self.assertTrue(
            env_var_flags_present(args(integ_secret_env_var=['T'])),
        )

    def test_present_for_env_file(self):
        self.assertTrue(
            env_var_flags_present(args(integ_secret_env_file='a.env'))
        )

    def test_present_for_remove_env_var(self):
        self.assertTrue(
            env_var_flags_present(args(integ_env_var_unset=['A'])),
        )

    def test_remove_ignored_when_excluded(self):
        """``create`` has no ``--integ-env-var-unset``, so the gate can
        exclude it."""
        self.assertFalse(
            env_var_flags_present(
                args(integ_env_var_unset=['A']),
                include_remove=False,
            )
        )


class TestBuildPrefixRenameInputs(unittest.TestCase):
    """Whole-set rename entries for stored vars: metadata-only
    ``{Key, KeyOverride}`` dicts relying on the service's field-level
    PATCH merge (verified against the live service: an omitted
    ``Value`` keeps the stored one, SENSITIVE included)."""

    _STORED = [
        {'Key': 'QUEUE_URL', 'Value': 'https://sqs', 'Type': 'PLAINTEXT'},
        # GET omits Value for SENSITIVE entries.
        {'Key': 'TOKEN', 'Type': 'SENSITIVE'},
    ]

    def test_prefix_maps_every_key(self):
        result = build_prefix_rename_inputs(
            self._STORED,
            set(),
            prefix='BACKEND',
        )
        self.assertEqual(
            result,
            [
                {'Key': 'QUEUE_URL', DEPLOYED_KEY_FIELD: 'BACKEND_QUEUE_URL'},
                {'Key': 'TOKEN', DEPLOYED_KEY_FIELD: 'BACKEND_TOKEN'},
            ],
        )

    def test_entries_are_metadata_only(self):
        """No Value/Type on any entry — re-sending either would
        overwrite stored state."""
        result = build_prefix_rename_inputs(
            self._STORED,
            set(),
            prefix='BACKEND',
        )
        for entry in result:
            self.assertEqual(
                set(entry),
                {'Key', DEPLOYED_KEY_FIELD},
            )

    def test_clear_pins_deployed_key_to_bare_key(self):
        result = build_prefix_rename_inputs(
            self._STORED,
            set(),
            clear=True,
        )
        self.assertEqual(
            result,
            [
                {'Key': 'QUEUE_URL', DEPLOYED_KEY_FIELD: 'QUEUE_URL'},
                {'Key': 'TOKEN', DEPLOYED_KEY_FIELD: 'TOKEN'},
            ],
        )

    def test_skip_keys_excluded(self):
        result = build_prefix_rename_inputs(
            self._STORED,
            {'TOKEN'},
            prefix='BACKEND',
        )
        self.assertEqual(
            [entry['Key'] for entry in result],
            ['QUEUE_URL'],
        )

    def test_empty_and_none_current_return_empty(self):
        self.assertEqual(
            build_prefix_rename_inputs([], set(), prefix='P'),
            [],
        )
        self.assertEqual(
            build_prefix_rename_inputs(None, set(), prefix='P'),
            [],
        )

    def test_invalid_prefix_shape_raises(self):
        with self.assertRaises(ValidationError):
            build_prefix_rename_inputs(
                self._STORED,
                set(),
                prefix='lower-case',
            )

    def test_prefixed_key_over_max_length_raises(self):
        stored = [{'Key': 'K' * 120, 'Type': 'PLAINTEXT'}]
        with self.assertRaises(ValidationError):
            build_prefix_rename_inputs(
                stored,
                set(),
                prefix='LONGPREFIX',
            )

    def test_entry_without_key_is_ignored(self):
        stored = [{'Type': 'PLAINTEXT'}, {'Key': 'A', 'Value': '1'}]
        result = build_prefix_rename_inputs(
            stored,
            set(),
            prefix='P',
        )
        self.assertEqual(
            [entry['Key'] for entry in result],
            ['A'],
        )


class TestParseCustomerEnvVars(DotenvTempDirTestCase):
    """``parse_customer_env_vars`` — the command-frame entry point."""

    def test_no_flags_yields_empty_spec(self):
        self.assertEqual(parse_customer_env_vars(args()), EnvVarSpec())

    def test_delegates_to_parse_env_var_flags(self):
        spec = parse_customer_env_vars(args(integ_env_var=['A=1']))
        self.assertEqual(spec.variables, (EnvVar('A', '1', PLAINTEXT),))

    def test_missing_secret_env_file_is_a_validation_error(self):
        missing = os.path.join(self.tmpdir, 'nope.env')
        with self.assertRaises(ValidationError) as cm:
            parse_customer_env_vars(
                args(
                    integ_secret_env_var=['API_KEY'],
                    integ_secret_env_file=missing,
                ),
            )
        self.assertEqual(
            str(cm.exception),
            f'--integ-secret-env-file not found: {missing}.',
        )

    def test_directory_path_is_a_validation_error(self):
        with self.assertRaises(ValidationError):
            parse_customer_env_vars(
                args(
                    integ_secret_env_var=['API_KEY'],
                    integ_secret_env_file=self.tmpdir,
                ),
            )

    def test_existing_file_reaches_the_dotenv_path(self):
        path = self.write_env_file('API_KEY=s3cret\n')
        spec = parse_customer_env_vars(
            args(
                integ_secret_env_var=['API_KEY'],
                integ_secret_env_file=path,
            ),
        )
        self.assertEqual(
            spec.variables,
            (EnvVar('API_KEY', 's3cret', SENSITIVE),),
        )

    def test_malformed_file_content_stays_on_the_runtime_path(self):
        path = self.write_env_file('not a dotenv line\n')
        with self.assertRaises(AmplifyError):
            parse_customer_env_vars(
                args(
                    integ_secret_env_var=['API_KEY'],
                    integ_secret_env_file=path,
                ),
            )


class TestUnsupportedEnvVarFlagsMessage(unittest.TestCase):
    def test_message_is_pinned(self):
        self.assertEqual(
            unsupported_env_var_flags_message('aws:s3:bucket'),
            "Environment variable flags are not supported for "
            "'aws:s3:bucket' integrations. Env vars for this type "
            'are computed by Amplify; use --prefix to rename them.',
        )


if __name__ == '__main__':
    unittest.main()
