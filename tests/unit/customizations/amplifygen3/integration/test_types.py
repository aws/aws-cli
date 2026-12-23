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
"""Pure-function tests for the integration_types policy helpers.

No service mocking, no filesystem access — the module under test is
deliberately I/O-free. Fixtures are plain list-of-dict shapes that
mirror the output of ``AmplifyApiClient.list_integration_types()``.
"""

import unittest

from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.types import (
    _ENV_VAR_KEY_MAX_LEN,
    compute_env_overrides,
)


# Minimal catalog fixture matching the GA shape (one entry, s3).
_S3_ONLY = [
    {
        'Id': 'aws:s3:bucket',
        'Name': 's3',
        'EnvironmentVariables': [
            {'Key': 'BUCKET_NAME', 'IsSecret': False},
            {'Key': 'BUCKET_REGION', 'IsSecret': False},
        ],
    },
]


class TestComputeEnvOverrides(unittest.TestCase):
    """Tests for ``compute_env_overrides``."""

    _S3_DESCRIPTORS = _S3_ONLY[0]['EnvironmentVariables']

    def test_happy_path_returns_overrides_in_input_order(self):
        overrides = compute_env_overrides(
            'UPLOADS',
            self._S3_DESCRIPTORS,
        )
        self.assertEqual(
            overrides,
            [
                {'Key': 'BUCKET_NAME', 'KeyOverride': 'UPLOADS_BUCKET_NAME'},
                {
                    'Key': 'BUCKET_REGION',
                    'KeyOverride': 'UPLOADS_BUCKET_REGION',
                },
            ],
        )

    def test_key_remains_canonical_only_keyoverride_is_prefixed(self):
        """``Key`` must remain the
        catalog-declared default; only ``KeyOverride`` carries the
        rename. The service's validator rejects unknown ``Key``
        values."""
        overrides = compute_env_overrides(
            'UPLOADS',
            self._S3_DESCRIPTORS,
        )
        self.assertEqual(overrides[0]['Key'], 'BUCKET_NAME')
        self.assertEqual(overrides[1]['Key'], 'BUCKET_REGION')

    def test_leading_underscore_prefix_rejected(self):
        """A prefix starting with ``_`` produces a deployed key the
        service rejects (its pattern requires a leading letter), so it
        fails client-side before the request is sent.
        """
        for prefix in ('_', '___', '_UPLOADS'):
            with self.assertRaises(ValidationError) as ctx:
                compute_env_overrides(prefix, self._S3_DESCRIPTORS)
            self.assertEqual(
                str(ctx.exception),
                "--prefix must be uppercase snake_case starting with a "
                f"letter (got '{prefix}').",
            )

    def test_inner_underscore_prefix_accepted(self):
        overrides = compute_env_overrides('MY_APP', self._S3_DESCRIPTORS)
        self.assertEqual(overrides[0]['KeyOverride'], 'MY_APP_BUCKET_NAME')

    def test_lowercase_prefix_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            compute_env_overrides('uploads', self._S3_DESCRIPTORS)
        self.assertEqual(
            str(ctx.exception),
            "--prefix must be uppercase snake_case starting with a letter "
            "(got 'uploads').",
        )

    def test_mixed_case_prefix_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            compute_env_overrides('Uploads', self._S3_DESCRIPTORS)
        self.assertIn('uppercase snake_case', str(ctx.exception))
        self.assertIn("'Uploads'", str(ctx.exception))

    def test_prefix_starting_with_digit_rejected(self):
        """``^[A-Z][A-Z0-9_]*$`` rejects a leading digit even though
        digits are permitted in the middle."""
        with self.assertRaises(ValidationError) as ctx:
            compute_env_overrides('1BAD', self._S3_DESCRIPTORS)
        self.assertIn('uppercase snake_case', str(ctx.exception))

    def test_prefix_with_hyphen_rejected(self):
        """Hyphens are not in the prefix charset — they would produce
        an env var name that violates the post-concat key pattern
        too, but the prefix regex rejects first."""
        with self.assertRaises(ValidationError) as ctx:
            compute_env_overrides('UP-LOADS', self._S3_DESCRIPTORS)
        self.assertIn('uppercase snake_case', str(ctx.exception))

    def test_empty_prefix_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            compute_env_overrides('', self._S3_DESCRIPTORS)
        self.assertIn('uppercase snake_case', str(ctx.exception))

    def test_overlong_effective_name_rejected(self):
        """Combined prefix + longest descriptor key > 128 chars →
        length violation message with the exact computed effective
        name and the ``max length 128`` suffix."""
        # Longest catalog key is BUCKET_REGION (13 chars), separator
        # underscore is 1 char, so the overhead is 14 chars. Choose a
        # prefix length of (128 - 14 + 1) = 115 so the effective name
        # is exactly 129 characters — one past the inclusive limit.
        prefix = 'A' * (_ENV_VAR_KEY_MAX_LEN - len('_BUCKET_REGION') + 1)
        with self.assertRaises(ValidationError) as ctx:
            compute_env_overrides(prefix, self._S3_DESCRIPTORS)
        msg = str(ctx.exception)
        self.assertIn('violates max length 128', msg)
        self.assertIn(f'{prefix}_BUCKET_REGION', msg)

    def test_exactly_at_max_length_is_accepted(self):
        """Length 128 is the inclusive upper bound — boundary test."""
        # ``<prefix>_BUCKET_NAME`` = 128 chars. BUCKET_NAME is 11 chars,
        # ``_`` is 1 char → prefix length = 128 - 12 = 116.
        prefix = 'A' * (_ENV_VAR_KEY_MAX_LEN - len('_BUCKET_NAME'))
        overrides = compute_env_overrides(
            prefix,
            [{'Key': 'BUCKET_NAME', 'IsSecret': False}],
        )
        self.assertEqual(
            len(overrides[0]['KeyOverride']),
            _ENV_VAR_KEY_MAX_LEN,
        )

    def test_name_pattern_violation_produces_pattern_message(self):
        """A descriptor with an unusual key like ``BAD-KEY`` produces
        an effective name that violates the post-concat pattern; the
        helper surfaces the computed name in the error message.

        This is defensive — real service catalogs never emit hyphenated
        keys — but the code path is part of the contract, so it is
        tested explicitly.
        """
        with self.assertRaises(ValidationError) as ctx:
            compute_env_overrides(
                'UPLOADS',
                [{'Key': 'BAD-KEY', 'IsSecret': False}],
            )
        msg = str(ctx.exception)
        self.assertIn("Invalid env-var prefix 'UPLOADS'", msg)
        self.assertIn("'UPLOADS_BAD-KEY'", msg)
        self.assertIn('^[a-zA-Z][a-zA-Z0-9_]*$', msg)

    def test_empty_descriptors_returns_empty_list(self):
        """A type that legitimately declares no env vars yields no
        overrides and does not raise (the prefix is still validated
        first — see the separate test for that)."""
        self.assertEqual(compute_env_overrides('UPLOADS', []), [])

    def test_empty_descriptors_with_bad_prefix_still_rejects_prefix(self):
        """Prefix validation runs before the descriptor loop, so a
        bad prefix fails fast regardless of the descriptor shape."""
        with self.assertRaises(ValidationError):
            compute_env_overrides('lowercase', [])


class TestKeyPatternMatchesServiceModel(unittest.TestCase):
    """The client-side key guard exists to fail before a request is sent,
    which only holds if it is exactly as strict as the service. Pin it
    to the bundled model so the two cannot drift again.
    """

    def test_pattern_matches_bundled_model(self):
        import json
        import os
        import re

        import awscli
        from awscli.customizations.amplifygen3.integration.types import (
            ENV_VAR_KEY_PATTERN,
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
            shape = json.load(f)['shapes']['EnvironmentVariableKey']
        # Same language, different spelling, so compare behavior on
        # the edge cases rather than the pattern text. The model
        # pattern is unanchored and applies to the whole key.
        service_re = re.compile(rf"^(?:{shape['pattern'].strip('^$')})$")
        client_re = re.compile(ENV_VAR_KEY_PATTERN)
        for key in (
            'A',
            'a',
            'A_B',
            'a1_',
            '_A',
            '__',
            '1A',
            'A-B',
            'A B',
            'Ä',
            '',
        ):
            self.assertEqual(
                bool(client_re.match(key)),
                bool(service_re.match(key)),
                f'client and service disagree on {key!r}',
            )


if __name__ == '__main__':
    unittest.main()
