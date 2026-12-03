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
"""``resource_tags``: the ``--tag KEY=VALUE`` option the create commands
share, and the checks its values go through.

Each command's own tests check that the tags reach its Create call and
that a bad tag stops the command before it makes anything.
"""

import unittest
from unittest.mock import MagicMock

from awscli.argparser import ArgTableArgParser
from awscli.customizations.amplifygen3.app.create import CreateCommand
from awscli.customizations.amplifygen3.deploy.command import DeployCommand
from awscli.customizations.amplifygen3.domain.add import DomainAddCommand
from awscli.customizations.amplifygen3.env.create import EnvCreateCommand
from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.connect import (
    TypedConnectCommand,
)
from awscli.customizations.amplifygen3.integration.type_plugins import (
    REGISTRY,
)
from awscli.customizations.amplifygen3.network.create import (
    NetworkCreateCommand,
)
from awscli.customizations.amplifygen3.resource_tags import (
    build_tag_argument,
    parse_tag_args,
)


class TestParseTagArgs(unittest.TestCase):
    def test_no_flag_sends_no_tags(self):
        self.assertIsNone(parse_tag_args(None))

    def test_pairs_become_a_map_in_order(self):
        self.assertEqual(
            parse_tag_args(['team=web', 'stage=qa']),
            {'team': 'web', 'stage': 'qa'},
        )

    def test_the_value_keeps_every_equals_sign_after_the_first(self):
        self.assertEqual(parse_tag_args(['expr=a=b']), {'expr': 'a=b'})

    def test_an_empty_value_is_allowed(self):
        self.assertEqual(parse_tag_args(['owner=']), {'owner': ''})

    def test_the_value_is_not_stripped(self):
        self.assertEqual(
            parse_tag_args(['note= two words ']), {'note': ' two words '}
        )

    def test_limits_are_inclusive(self):
        key, value = 'k' * 128, 'v' * 256
        self.assertEqual(parse_tag_args([f'{key}={value}']), {key: value})

    def test_every_allowed_character_is_accepted(self):
        allowed = 'aZ09 _.:/=+-@'
        self.assertEqual(
            parse_tag_args([f'k{allowed.replace("=", "")}={allowed}']),
            {f'k{allowed.replace("=", "")}': allowed},
        )

    def _refused(self, values):
        with self.assertRaises(ValidationError) as caught:
            parse_tag_args(values)
        return str(caught.exception)

    def test_a_value_with_no_equals_sign_is_refused(self):
        self.assertEqual(
            self._refused(['team']),
            "--tag 'team' has no '='. Pass each tag as KEY=VALUE, for "
            'example --tag team=web.',
        )

    def test_an_empty_key_is_refused(self):
        self.assertIn("--tag '=web' has no key.", self._refused(['=web']))

    def test_a_repeated_key_is_refused(self):
        self.assertEqual(
            self._refused(['team=web', 'team=api']),
            "Tag key 'team' is given more than once. Pass each key once.",
        )

    def test_a_key_with_surrounding_space_is_refused(self):
        self.assertIn(
            'starts or ends with a space', self._refused([' team=web'])
        )
        self.assertIn(
            'starts or ends with a space', self._refused(['team =web'])
        )

    def test_a_long_key_is_refused(self):
        self.assertIn(
            'is 129 characters long. A key can be up to 128',
            self._refused(['k' * 129 + '=v']),
        )

    def test_a_long_value_is_refused(self):
        self.assertIn(
            "The value of tag 'k' is 257 characters long. A value can be "
            'up to 256',
            self._refused(['k=' + 'v' * 257]),
        )

    def test_the_aws_prefix_is_refused_in_any_case(self):
        for key in ('aws:team', 'AWS:team', 'Aws:team'):
            with self.subTest(key=key):
                self.assertIn('reserved for AWS', self._refused([f'{key}=x']))

    def test_a_key_with_another_character_is_refused(self):
        for key in ('team,web', 'équipe', 'team#1'):
            with self.subTest(key=key):
                self.assertIn(
                    f"Tag key '{key}' has a character that tags cannot use",
                    self._refused([f'{key}=x']),
                )

    def test_a_value_with_another_character_is_refused(self):
        self.assertIn(
            "The value of tag 'team' has a character that tags cannot use",
            self._refused(['team=a,b']),
        )


class TestBuildTagArgument(unittest.TestCase):
    def test_the_help_names_the_resource_and_the_format(self):
        help_text = build_tag_argument('network connector').documentation
        self.assertIn('Tag to add to the network connector', help_text)
        self.assertIn('KEY=VALUE', help_text)
        self.assertIn('Repeat the flag', help_text)

    def test_a_note_follows_the_shared_text(self):
        help_text = build_tag_argument('app', note='Also more.').documentation
        self.assertTrue(help_text.endswith(' Also more.'))

    def test_repeated_flags_parse_to_a_list(self):
        parser = ArgTableArgParser({'tag': build_tag_argument('app')})
        parsed, _ = parser.parse_known_args(
            ['--tag', 'team=web', '--tag', 'stage=qa']
        )
        self.assertEqual(parsed.tag, ['team=web', 'stage=qa'])

    def test_an_absent_flag_parses_to_none(self):
        parser = ArgTableArgParser({'tag': build_tag_argument('app')})
        parsed, _ = parser.parse_known_args([])
        self.assertIsNone(parsed.tag)


class TestEveryTaggableCreateCommandHasTheFlag(unittest.TestCase):
    """The commands whose Create API takes ``Tags`` all offer ``--tag``."""

    def _commands(self):
        session = MagicMock()
        yield 'app create', CreateCommand(session)
        yield 'env create', EnvCreateCommand(session)
        yield 'deploy', DeployCommand(session)
        yield 'domain add', DomainAddCommand(session)
        yield 'network create', NetworkCreateCommand(session)
        for plugin in REGISTRY:
            yield (
                f'integration connect {plugin.shorthand}',
                TypedConnectCommand(session, plugin),
            )

    def test_tag_is_repeatable_and_skips_the_scalar_schema_check(self):
        for name, command in self._commands():
            with self.subTest(command=name):
                argument = command.arg_table['tag']
                self.assertEqual(argument._action, 'append')
                # A scalar argument_model would make BasicCommand reject
                # the appended list before the command runs.
                self.assertIsNone(argument.argument_model)
