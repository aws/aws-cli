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
import unittest

from awscli.customizations.amplifygen3.app.utils import (
    APP_NAME_MAX_LENGTH,
    app_name_error,
    stored_backend_status,
    suggest_app_name,
    validate_new_app_name,
)
from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)


class TestAppNameValidation(unittest.TestCase):
    """New app names follow (^[a-z0-9][a-z0-9._-]*$) and CreateApp's 40-character limit."""

    def test_valid_names(self):
        for name in (
            'myapp',
            'my-app',
            'my_app',
            'my.app',
            'test-amplifygen3',
            'a',
            '0app',
            'a--b',
            'app-',
            'x' * 40,
        ):
            with self.subTest(name=name):
                self.assertIsNone(app_name_error(name))
                validate_new_app_name(name)

    def test_invalid_characters(self):
        for name in (
            'MyApp',
            'TestAmplifyGen3',
            'My App',
            '-app',
            '.app',
            '_app',
            '@org/my-app',
            'my/app',
            'app!',
            'café',
        ):
            with self.subTest(name=name):
                self.assertIn('is invalid', app_name_error(name))

    def test_too_long(self):
        error = app_name_error('x' * (APP_NAME_MAX_LENGTH + 1))
        self.assertIn('41 characters', error)
        self.assertIn('maximum is 40', error)

    def test_empty(self):
        self.assertEqual(app_name_error(''), 'App name must not be empty.')
        self.assertIsNotNone(app_name_error(None))

    def test_raises_validation_error_with_suggestion(self):
        with self.assertRaises(ValidationError) as raised:
            validate_new_app_name('MyApp')
        error = raised.exception
        self.assertEqual(error.exit_code, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('"MyApp" is invalid', str(error))
        self.assertIn('Try "myapp"', error.hint)
        self.assertIn('--name', error.hint)
        self.assertIn('amplify.jsonc', error.hint)

    def test_hint_names_the_calling_commands_flag(self):
        with self.assertRaises(ValidationError) as raised:
            validate_new_app_name('MyApp', flag='--app')
        self.assertIn('--app', raised.exception.hint)
        self.assertNotIn('--name', raised.exception.hint)

    def test_hint_without_a_usable_suggestion(self):
        with self.assertRaises(ValidationError) as raised:
            validate_new_app_name('!!!')
        self.assertIn('Choose a valid name', raised.exception.hint)

    def test_suggestions_are_valid(self):
        cases = {
            'MyApp': 'myapp',
            'My App': 'my-app',
            'TestAmplifyGen3': 'testamplifygen3',
            '-app': 'app',
            '@org/my-app': 'org-my-app',
            'x' * 50: 'x' * 40,
            'a' * 39 + ' b': 'a' * 39,
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                suggestion = suggest_app_name(name)
                self.assertEqual(suggestion, expected)
                self.assertIsNone(app_name_error(suggestion))
        self.assertIsNone(suggest_app_name('!!!'))


class TestStoredBackendStatus(unittest.TestCase):
    """``stored_backend_status`` reads ``Backend.Status`` off a GetApp
    response, returning None for a frontend-only app (no backend)."""

    def test_reads_status_from_backend_config(self):
        app = {
            'AppName': 'p',
            'Backend': {'Status': 'CREATING'},
        }
        self.assertEqual(stored_backend_status(app), 'CREATING')

    def test_ready_status(self):
        app = {'Backend': {'Status': 'READY'}}
        self.assertEqual(stored_backend_status(app), 'READY')

    def test_no_backend_config_returns_none(self):
        # Frontend-only app: no Backend member at all.
        self.assertIsNone(stored_backend_status({'AppName': 'p'}))

    def test_backend_config_without_status_returns_none(self):
        self.assertIsNone(stored_backend_status({'Backend': {}}))

    def test_non_dict_app_returns_none(self):
        self.assertIsNone(stored_backend_status(None))
        self.assertIsNone(stored_backend_status('not-a-dict'))

    def test_non_dict_backend_config_returns_none(self):
        self.assertIsNone(stored_backend_status({'Backend': 'nope'}))


if __name__ == '__main__':
    unittest.main()
