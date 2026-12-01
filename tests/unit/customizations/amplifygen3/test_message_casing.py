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
"""Message prefixes follow the CLI's casing: ``Warning:``, ``Note:``,
``Error:``, ``Hint:`` -- never ``warning:``, ``note:`` and so on."""

import pathlib
import re
import unittest

import awscli.customizations.amplifygen3 as amplifygen3
from awscli.customizations.amplifygen3.output import plural

#: A string literal (optionally an f-string) that opens with a lowercase prefix.
_LOWERCASE_PREFIX = re.compile(
    r"""\bf?(['"])(warning|note|error|hint|tip): """
)


class TestMessagePrefixCasing(unittest.TestCase):
    def test_no_message_opens_with_a_lowercase_prefix(self):
        root = pathlib.Path(amplifygen3.__file__).parent
        found = []
        for path in sorted(root.rglob('*.py')):
            for number, line in enumerate(
                path.read_text(encoding='utf-8').splitlines(), 1
            ):
                if line.lstrip().startswith('#'):
                    continue
                if _LOWERCASE_PREFIX.search(line):
                    found.append(
                        f'{path.relative_to(root)}:{number}: {line.strip()}'
                    )
        self.assertEqual(found, [], '\n'.join(found))


class TestPlural(unittest.TestCase):
    """Counts read as ``1 migration`` / ``2 migrations``, never ``migration(s)``."""

    def test_one_is_singular_and_every_other_count_plural(self):
        self.assertEqual(plural(1, 'migration'), '1 migration')
        self.assertEqual(plural(0, 'migration'), '0 migrations')
        self.assertEqual(
            plural(3, 'pending migration'), '3 pending migrations'
        )

    def test_a_word_without_an_s_plural_names_its_own(self):
        self.assertEqual(
            plural(2, 'directory', 'directories'), '2 directories'
        )
        self.assertEqual(plural(1, 'directory', 'directories'), '1 directory')

    def test_no_message_counts_with_an_s_in_parentheses(self):
        root = pathlib.Path(amplifygen3.__file__).parent
        found = [
            f'{path.relative_to(root)}:{number}: {line.strip()}'
            for path in sorted(root.rglob('*.py'))
            for number, line in enumerate(
                path.read_text(encoding='utf-8').splitlines(), 1
            )
            if not line.lstrip().startswith('#')
            and re.search(r"\bmigrations?\(s\)", line)
        ]
        self.assertEqual(found, [], '\n'.join(found))
