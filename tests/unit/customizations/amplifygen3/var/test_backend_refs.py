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
"""Which variables the backend settings in amplify.jsonc reference, and the warning about them."""

import os
import tempfile
import unittest

from awscli.customizations.amplifygen3.var.backend_refs import (
    backend_only_warning,
    backend_references,
    read_config,
)

_SMTP = {
    'username': '${env:SMTP_USERNAME}',
    'password': '${env:SMTP_PASSWORD}',
    'host': 'smtp.example.com',
}


class TestBackendReferences(unittest.TestCase):
    def test_every_reference_under_the_root_backend_counts(self):
        config = {
            'backend': {'auth': {'platform': {'customEmail': {'smtp': _SMTP}}}}
        }
        self.assertEqual(
            backend_references(config, 'preview'),
            {'SMTP_USERNAME', 'SMTP_PASSWORD'},
        )

    def test_references_in_lists_and_inside_longer_strings_count(self):
        config = {
            'backend': {
                'auth': {
                    'trustedOrigins': ['x', 'https://${env:HOST_NAME}/a'],
                    'k': [{'v': '${env:ONE}'}],
                }
            }
        }
        self.assertEqual(
            backend_references(config, 'preview'), {'HOST_NAME', 'ONE'}
        )

    def test_an_environment_block_adds_to_the_root_for_that_environment_only(
        self,
    ):
        config = {
            'backend': {'auth': {'a': '${env:ROOT_KEY}'}},
            'env': {
                'preview': {'backend': {'auth': {'b': '${env:PREVIEW_KEY}'}}},
                'production': {},
            },
        }
        self.assertEqual(
            backend_references(config, 'preview'), {'ROOT_KEY', 'PREVIEW_KEY'}
        )
        self.assertEqual(
            backend_references(config, 'production'), {'ROOT_KEY'}
        )
        self.assertEqual(backend_references(config, 'unlisted'), {'ROOT_KEY'})

    def test_references_outside_backend_do_not_count(self):
        config = {
            'deploy': {'build': 'echo ${env:NOT_BACKEND}'},
            'routes': {'/a': {'to': '${env:X}'}},
        }
        self.assertEqual(backend_references(config, 'preview'), set())

    def test_only_the_env_form_is_a_reference(self):
        config = {
            'backend': {
                'auth': {
                    'a': '${secrets:NAME}',
                    'b': '$NAME',
                    'c': '${env:}',
                    'd': '${env:1BAD}',
                }
            }
        }
        self.assertEqual(backend_references(config, 'preview'), set())

    def test_odd_shapes_are_empty_not_errors(self):
        for config in (
            None,
            [],
            'x',
            {},
            {'backend': None},
            {'env': None},
            {'env': []},
            {'env': {'preview': None}},
            {'env': {'preview': 'x'}},
            {'env': {'preview': {'backend': 3}}},
        ):
            self.assertEqual(
                backend_references(config, 'preview'), set(), config
            )


class TestReadConfig(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, 'amplify.jsonc')

    def test_a_jsonc_file_is_parsed(self):
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write('// c\n{"backend": {"auth": {"a": "${env:K}"}}, }')
        self.assertEqual(
            backend_references(read_config(self.path), 'preview'), {'K'}
        )

    def test_a_missing_file_has_no_references(self):
        self.assertEqual(
            backend_references(read_config(self.path), 'preview'), set()
        )

    def test_an_unreadable_file_is_none_not_an_error(self):
        for raw in (b'{not json', b'\xff\xfe not utf-8', b'[1]'):
            with open(self.path, 'wb') as f:
                f.write(raw)
            self.assertIsNone(read_config(self.path), raw)


class TestBackendOnlyWarning(unittest.TestCase):
    def test_the_text_names_the_key_the_environments_and_the_fix(self):
        text = backend_only_warning(
            'SMTP_PASSWORD', ['preview', 'staging', 'production'], True
        )
        self.assertTrue(
            text.startswith(
                'Warning: SMTP_PASSWORD is referenced by the backend settings'
            )
        )
        self.assertIn('scope ALL in preview, staging and production,', text)
        self.assertIn(
            'aws amplifygen3 var set SMTP_PASSWORD --scope BACKEND --secret '
            '--env preview --env staging --env production',
            text,
        )
        self.assertTrue(text.endswith('\n'))

    def test_a_plain_variable_gets_no_secret_flag_and_a_value_placeholder(
        self,
    ):
        text = backend_only_warning('SMTP_USERNAME', ['preview'], False)
        self.assertNotIn('--secret', text)
        self.assertIn(
            'var set SMTP_USERNAME <value> --scope BACKEND --env preview', text
        )

    def test_a_secret_has_no_value_placeholder_because_it_is_prompted_for(
        self,
    ):
        text = backend_only_warning('SMTP_PASSWORD', ['preview'], True)
        self.assertNotIn('<value>', text)

    def test_it_says_the_cli_cannot_see_the_app_code(self):
        self.assertIn(
            'If your app code does not read it',
            backend_only_warning('K', ['preview'], False),
        )


if __name__ == '__main__':
    unittest.main()
