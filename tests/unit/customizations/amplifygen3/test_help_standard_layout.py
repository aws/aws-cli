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
"""Every amplifygen3 help page follows the standard AWS CLI layout.

The synopsis is generated (one option per line, then the global options),
and an option with a fixed set of values lists them under its description.
"""

import unittest

from awscli.customizations.amplifygen3.local.init import (
    PROJECT_TYPES,
    LocalInitCommand,
)
from awscli.testutils import BaseAWSHelpOutputTest


def _commands(command, path=('amplifygen3',)):
    yield path, command
    for name, sub in (
        getattr(command, 'subcommand_table', None) or {}
    ).items():
        if name != 'help':
            yield from _commands(sub, path + (name,))


class TestGeneratedSynopsis(BaseAWSHelpOutputTest):
    def test_no_command_hard_codes_its_synopsis(self):
        root = self.driver._get_command_table()['amplifygen3']
        hard_coded = [
            ' '.join(path)
            for path, command in _commands(root)
            if getattr(command, 'SYNOPSIS', '')
        ]
        self.assertEqual(hard_coded, [])

    def test_local_init_synopsis_lists_options_and_global_options(self):
        self.driver.main(['amplifygen3', 'local', 'init', 'help'])
        self.assert_contains('[--app <value>]\n')
        self.assert_contains('[--type <value>]\n')
        self.assert_contains('[--debug]\n')
        self.assert_not_contains('aws amplifygen3 local init [--app')

    def test_local_backend_add_synopsis_lists_global_options(self):
        self.driver.main(['amplifygen3', 'local', 'backend', 'add', 'help'])
        self.assert_contains('[--skip-install]\n')
        self.assert_contains('[--debug]\n')
        self.assert_not_contains('aws amplifygen3 local backend add [--config')


class TestPossibleValuesAreListed(BaseAWSHelpOutputTest):
    def test_option_with_choices_lists_them(self):
        self.driver.main(['amplifygen3', 'local', 'db', 'lint', 'help'])
        for value in ('error', 'warning', 'performance', 'notice', 'info'):
            self.assert_contains(f'*   ``{value}``')

    def test_option_validated_by_the_command_lists_its_values(self):
        self.driver.main(['amplifygen3', 'local', 'init', 'help'])
        for value in PROJECT_TYPES:
            self.assert_contains(f'*   ``{value}``')

    def test_init_type_help_reads_the_list_the_command_validates_against(self):
        # The same list object, not a copy, so the two cannot drift apart.
        self.assertIs(LocalInitCommand.DOC_CHOICES['type'], PROJECT_TYPES)


if __name__ == '__main__':
    unittest.main()
