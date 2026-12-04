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
"""Which names a framework exposes to browser code, and the warning about a secret with one."""

import unittest

from awscli.customizations.amplifygen3.var.public_prefix import (
    PUBLIC_PREFIXES,
    public_prefix,
    public_secret_warning,
)


class TestPublicPrefix(unittest.TestCase):
    def test_each_framework_prefix_is_found(self):
        for prefix in ('VITE_', 'NEXT_PUBLIC_', 'NUXT_PUBLIC_', 'PUBLIC_'):
            with self.subTest(prefix):
                self.assertEqual(public_prefix(prefix + 'API_KEY'), prefix)

    def test_the_prefixes_are_the_four_the_frameworks_use(self):
        self.assertEqual(
            set(PUBLIC_PREFIXES),
            {'VITE_', 'NEXT_PUBLIC_', 'NUXT_PUBLIC_', 'PUBLIC_'},
        )

    def test_other_names_are_not_public(self):
        for key in (
            'API_KEY',
            'SMTP_PASSWORD',
            'MY_VITE_KEY',  # the prefix must start the name
            'vite_key',  # names are case-sensitive, as the frameworks match them
            'PUBLICKEY',  # no underscore, so not the PUBLIC_ prefix
            'NEXT_PUBLIC',  # no trailing underscore
            'NEXT_SECRET_KEY',
        ):
            with self.subTest(key):
                self.assertIsNone(public_prefix(key))

    def test_the_longest_match_is_not_needed_the_first_listed_one_names_it(
        self,
    ):
        # NEXT_PUBLIC_ and NUXT_PUBLIC_ both contain PUBLIC_, but only at the
        # end of the prefix, never at the start of the name.
        self.assertEqual(public_prefix('NEXT_PUBLIC_X'), 'NEXT_PUBLIC_')
        self.assertEqual(public_prefix('PUBLIC_X'), 'PUBLIC_')


class TestPublicSecretWarning(unittest.TestCase):
    def test_it_names_the_variable_the_prefix_and_both_ways_out(self):
        text = public_secret_warning('VITE_FAKE_SECRET')
        self.assertTrue(
            text.startswith('Warning: VITE_FAKE_SECRET is stored as a secret')
        )
        self.assertIn('starting with VITE_', text)
        self.assertIn('store it under a name without that prefix', text)
        self.assertIn('set it without --secret', text)
        self.assertTrue(text.endswith('\n'))
        self.assertEqual(text.count('\n'), 1)


if __name__ == '__main__':
    unittest.main()
