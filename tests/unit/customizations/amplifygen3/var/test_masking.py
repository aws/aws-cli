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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.masking`.

Covers four cases:
SENSITIVE returns ``'******'``, PLAINTEXT returns the literal value,
``Value=None`` PLAINTEXT returns ``''``, missing ``Type`` is treated
as non-sensitive. Also asserts the no-bypass invariant by
checking the function's signature.
"""

import inspect
import unittest

from awscli.customizations.amplifygen3.var.masking import (
    MASK_TOKEN,
    mask_value,
    masked_entry,
)


class TestMaskTokenConstant(unittest.TestCase):
    def test_mask_token_is_six_asterisks(self):
        # The exact literal is part of the user-visible contract.
        self.assertEqual(MASK_TOKEN, '*' * 6)


class TestMaskValue(unittest.TestCase):
    def test_sensitive_variable_returns_mask_token(self):
        variable = {
            'Key': 'API_KEY',
            'Value': 'super-secret',
            'Type': 'SENSITIVE',
        }
        self.assertEqual(mask_value(variable), MASK_TOKEN)

    def test_sensitive_variable_with_value_none_returns_mask_token(self):
        # The wire omits Value for SENSITIVE entries; the backend
        # adapter normalizes the missing field to None. Masking
        # must not leak the absence-of-value either -- it returns
        # the mask regardless of whether Value is present.
        variable = {
            'Key': 'API_KEY',
            'Value': None,
            'Type': 'SENSITIVE',
        }
        self.assertEqual(mask_value(variable), MASK_TOKEN)

    def test_plaintext_variable_returns_literal_value(self):
        variable = {
            'Key': 'NODE_ENV',
            'Value': 'production',
            'Type': 'PLAINTEXT',
        }
        self.assertEqual(mask_value(variable), 'production')

    def test_plaintext_variable_with_value_none_returns_empty_string(self):
        variable = {
            'Key': 'OPTIONAL_FLAG',
            'Value': None,
            'Type': 'PLAINTEXT',
        }
        self.assertEqual(mask_value(variable), '')

    def test_missing_type_treated_as_non_sensitive(self):
        # Defensive default per the design's Wire-Shape Adapter
        # section: a malformed or partial wire response falls back
        # to rendering the literal value. The failure mode is loud
        # (the user sees the value) rather than silent.
        variable = {'Key': 'NODE_ENV', 'Value': 'production'}
        self.assertEqual(mask_value(variable), 'production')

    def test_missing_type_with_value_none_returns_empty_string(self):
        variable = {'Key': 'OPTIONAL_FLAG', 'Value': None}
        self.assertEqual(mask_value(variable), '')

    def test_empty_string_value_passes_through(self):
        # An empty-string Value for a non-sensitive entry is
        # preserved as-is. This matters for the upload pre-flight:
        # downloads emit secret entries with an empty
        # Value, and masking does not alter that signal on the way
        # back through display paths.
        variable = {
            'Key': 'OPTIONAL_FLAG',
            'Value': '',
            'Type': 'PLAINTEXT',
        }
        self.assertEqual(mask_value(variable), '')


class TestMaskValueSignature(unittest.TestCase):
    def test_mask_value_accepts_only_one_argument(self):
        # Structural enforcement of no-bypass masking: there is no "disable
        # masking" parameter, so display paths cannot pass a flag
        # to bypass masking. Asserted on the signature so a future
        # addition of a kwarg (with or without a default) will trip
        # this test before the no-bypass invariant is silently
        # weakened.
        signature = inspect.signature(mask_value)
        self.assertEqual(
            list(signature.parameters.keys()),
            ['variable'],
        )


class TestMaskedEntryComment(unittest.TestCase):
    """A comment set with ``var set --comment`` is part of the structured entry."""

    def _entry(self, **fields):
        return masked_entry(dict(
            {'Key': 'K', 'Value': 'v', 'Type': 'PLAINTEXT', 'Comment': None, 'Scope': 'ALL'},
            **fields,
        ))

    def test_a_comment_is_carried_in_the_services_field_order(self):
        entry = self._entry(Comment='the comment')
        self.assertEqual(entry['Comment'], 'the comment')
        self.assertEqual(list(entry), ['Key', 'Value', 'Type', 'Comment', 'Scope'])

    def test_no_comment_leaves_no_key(self):
        for comment in (None, ''):
            with self.subTest(comment=comment):
                entry = self._entry(Comment=comment)
                self.assertNotIn('Comment', entry)
                self.assertEqual(list(entry), ['Key', 'Value', 'Type', 'Scope'])

    def test_the_comment_is_as_stored(self):
        text = 'line one\nline two  \u2014  \u00e9'
        self.assertEqual(self._entry(Comment=text)['Comment'], text)

    def test_a_secret_stays_masked_beside_its_comment(self):
        entry = self._entry(Type='SENSITIVE', Value=None, Comment='rotate in March')
        self.assertEqual(entry['Value'], MASK_TOKEN)
        self.assertEqual(entry['Comment'], 'rotate in March')

    def test_a_key_missing_from_the_entry_is_no_comment(self):
        self.assertNotIn('Comment', masked_entry({'Key': 'K', 'Value': 'v', 'Type': 'PLAINTEXT'}))


if __name__ == '__main__':
    unittest.main()
