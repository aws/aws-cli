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
"""``resource_tags``: the ``--tags`` option the create commands share and
the checks its values go through, and the ``--include-tags`` switch the
get commands share.

Each command's own tests check that the tags reach its Create call and
that a bad tag stops the command before it makes anything, or that its
get reads the tags only with ``--include-tags``.
"""

import argparse
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ParamValidationError

from awscli.argparser import ArgTableArgParser
from awscli.argprocess import ParamError, register_param_shorthand_parser
from awscli.botocore.session import Session
from awscli.customizations.amplifygen3.app.create import CreateCommand
from awscli.customizations.amplifygen3.app.get import GetCommand
from awscli.customizations.amplifygen3.branch.get import BranchGetCommand
from awscli.customizations.amplifygen3.deploy.command import DeployCommand
from awscli.customizations.amplifygen3.deploy.get import DeploymentGetCommand
from awscli.customizations.amplifygen3.domain.add import DomainAddCommand
from awscli.customizations.amplifygen3.domain.get import DomainGetCommand
from awscli.customizations.amplifygen3.env.create import EnvCreateCommand
from awscli.customizations.amplifygen3.env.get import EnvGetCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    UnexpectedResponseError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.connect import (
    TypedConnectCommand,
)
from awscli.customizations.amplifygen3.integration.get import (
    IntegrationGetCommand,
)
from awscli.customizations.amplifygen3.integration.type_plugins import (
    REGISTRY,
)
from awscli.customizations.amplifygen3.network.create import (
    NetworkCreateCommand,
)
from awscli.customizations.amplifygen3.network.get import NetworkGetCommand
from awscli.customizations.amplifygen3.resource_tags import (
    build_include_tags_argument,
    build_tags_argument,
    read_tags,
    tag_block,
    tag_lines,
    validate_tags,
    wants_tags,
)


class TestValidateTags(unittest.TestCase):
    def test_no_flag_sends_no_tags(self):
        self.assertIsNone(validate_tags(None))

    def test_the_tags_are_returned_in_order(self):
        self.assertEqual(
            list(validate_tags({'team': 'web', 'stage': 'qa'}).items()),
            [('team', 'web'), ('stage', 'qa')],
        )

    def test_an_empty_map_sends_an_empty_map(self):
        self.assertEqual(validate_tags({}), {})

    def test_an_empty_value_is_allowed(self):
        self.assertEqual(validate_tags({'owner': ''}), {'owner': ''})

    def test_the_value_is_not_stripped(self):
        self.assertEqual(
            validate_tags({'note': ' two words '}), {'note': ' two words '}
        )

    def test_limits_are_inclusive(self):
        key, value = 'k' * 128, 'v' * 256
        self.assertEqual(validate_tags({key: value}), {key: value})

    def test_fifty_tags_are_allowed(self):
        tags = {f'k{i}': 'v' for i in range(50)}
        self.assertEqual(validate_tags(tags), tags)

    def test_every_allowed_character_is_accepted(self):
        # The JSON syntax can give a key with '=', and the service takes it.
        allowed = 'aZ09 _.:/=+-@'
        key = f'k{allowed}k'
        self.assertEqual(validate_tags({key: allowed}), {key: allowed})

    def _refused(self, tags):
        with self.assertRaises(ValidationError) as caught:
            validate_tags(tags)
        return str(caught.exception)

    def test_more_than_fifty_tags_are_refused(self):
        self.assertEqual(
            self._refused({f'k{i}': 'v' for i in range(51)}),
            '--tags gives 51 tags. A resource can have up to 50 tags.',
        )

    def test_an_empty_key_is_refused(self):
        # The shorthand '=web' parses to this.
        self.assertEqual(
            self._refused({'': 'web'}),
            'A tag key is empty. Pass each tag as KEY=VALUE, for example '
            '--tags team=web,stage=qa.',
        )

    def test_a_key_with_surrounding_space_is_refused(self):
        self.assertIn(
            'starts or ends with a space', self._refused({' team': 'web'})
        )
        self.assertIn(
            'starts or ends with a space', self._refused({'team ': 'web'})
        )

    def test_a_long_key_is_refused(self):
        self.assertIn(
            'is 129 characters long. A key can be up to 128',
            self._refused({'k' * 129: 'v'}),
        )

    def test_a_long_value_is_refused(self):
        self.assertIn(
            "The value of tag 'k' is 257 characters long. A value can be "
            'up to 256',
            self._refused({'k': 'v' * 257}),
        )

    def test_the_aws_prefix_is_refused_in_any_case(self):
        for key in ('aws:team', 'AWS:team', 'Aws:team'):
            with self.subTest(key=key):
                self.assertIn('reserved for AWS', self._refused({key: 'x'}))

    def test_a_key_with_another_character_is_refused(self):
        for key in ('team,web', 'équipe', 'team#1'):
            with self.subTest(key=key):
                self.assertIn(
                    f"Tag key '{key}' has a character that tags cannot use",
                    self._refused({key: 'x'}),
                )

    def test_a_value_with_another_character_is_refused(self):
        self.assertIn(
            "The value of tag 'team' has a character that tags cannot use",
            self._refused({'team': 'a,b'}),
        )


class TestBuildTagsArgument(unittest.TestCase):
    def test_the_help_names_the_resource_and_an_example(self):
        help_text = build_tags_argument('network connector').documentation
        self.assertIn('Tags to add to the network connector', help_text)
        self.assertIn('--tags team=web,stage=qa', help_text)

    def test_the_help_gives_the_tag_limit(self):
        help_text = build_tags_argument('app').documentation
        self.assertIn('You can give up to 50 tags.', help_text)

    def test_a_note_follows_the_shared_text(self):
        help_text = build_tags_argument('app', note='Also more.').documentation
        self.assertTrue(help_text.endswith(' Also more.</p>'))

    def test_the_help_is_one_paragraph(self):
        # So the map's key/value lines in the help start on their own line.
        help_text = build_tags_argument('app').documentation
        self.assertTrue(help_text.startswith('<p>Tags to add to the app'))
        self.assertTrue(help_text.endswith('</p>'))

    def test_it_is_a_map_of_strings(self):
        argument = build_tags_argument('app')
        self.assertEqual(argument.cli_name, '--tags')
        self.assertEqual(argument.cli_type_name, 'map')
        self.assertEqual(argument.argument_model.key.type_name, 'string')
        self.assertEqual(argument.argument_model.value.type_name, 'string')


class TestTagsSyntax(unittest.TestCase):
    """``--tags`` takes the shorthand and JSON syntax of other AWS CLI
    map arguments. The values go through the CLI's own argument
    processing, which runs before the command does.
    """

    def _parsed_tags(self, *tags_args):
        session = Session()
        register_param_shorthand_parser(session)
        command = EnvCreateCommand(session)
        with patch.object(command, '_run_main', return_value=0) as run_main:
            command(
                ['--name', 'staging', *tags_args],
                argparse.Namespace(help=False),
            )
        return run_main.call_args.args[0].tags

    def test_shorthand_syntax(self):
        self.assertEqual(
            self._parsed_tags('--tags', 'team=web,stage=qa'),
            {'team': 'web', 'stage': 'qa'},
        )

    def test_json_syntax(self):
        self.assertEqual(
            dict(self._parsed_tags('--tags', '{"team": "web", "a=b": ""}')),
            {'team': 'web', 'a=b': ''},
        )

    def test_absent_flag_parses_to_none(self):
        self.assertIsNone(self._parsed_tags())

    def test_a_pair_without_equals_is_refused(self):
        with self.assertRaises(ParamError):
            self._parsed_tags('--tags', 'team')

    def test_a_repeated_shorthand_key_is_refused(self):
        with self.assertRaises(ParamError):
            self._parsed_tags('--tags', 'team=web,team=api')

    def test_a_value_that_is_not_a_string_is_refused(self):
        with self.assertRaises(ParamValidationError):
            self._parsed_tags('--tags', '{"team": 1}')


class TestEveryTaggableCreateCommandHasTheFlag(unittest.TestCase):
    """The commands whose Create API takes ``Tags`` all offer ``--tags``,
    and none of them offers a second tag flag.
    """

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

    def test_tags_is_the_shared_map_argument(self):
        for name, command in self._commands():
            with self.subTest(command=name):
                argument = command.arg_table['tags']
                self.assertEqual(argument.cli_type_name, 'map')
                self.assertIn('Tags to add to the', argument.documentation)
                self.assertNotIn('tag', command.arg_table)


class TestReadTags(unittest.TestCase):
    _ARN = 'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app'

    def test_returns_the_tags_for_the_arn(self):
        api = MagicMock()
        api.list_tags_for_resource.return_value = {'team': 'web'}
        self.assertEqual(
            read_tags(api, self._ARN, "app 'my-app'"), {'team': 'web'}
        )
        api.list_tags_for_resource.assert_called_once_with(self._ARN)

    def test_a_failed_call_names_the_resource_and_keeps_the_error_class(self):
        api = MagicMock()
        api.list_tags_for_resource.side_effect = AmplifyResourceNotFoundError(
            'Resource not found.'
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as caught:
            read_tags(api, self._ARN, "app 'my-app'")
        self.assertEqual(
            str(caught.exception),
            "Could not read the tags of app 'my-app': Resource not found.",
        )

    def test_a_response_without_an_arn_is_refused_before_any_call(self):
        api = MagicMock()
        with self.assertRaises(UnexpectedResponseError):
            read_tags(api, None, "app 'my-app'")
        api.list_tags_for_resource.assert_not_called()


class TestTagLines(unittest.TestCase):
    def test_tags_are_sorted_by_key_under_the_title(self):
        self.assertEqual(
            tag_lines({'team': 'web', 'cost': '1'}, 'Tags:'),
            ['Tags:', '  cost:  1', '  team:  web'],
        )

    def test_no_tags_says_none(self):
        self.assertEqual(tag_lines({}), ['Tags', '  None'])

    def test_the_block_ends_in_a_newline(self):
        self.assertEqual(tag_block({'a': ''}), 'Tags\n  a:  \n')


class TestIncludeTagsArgument(unittest.TestCase):
    def test_absent_parses_to_false_and_present_to_true(self):
        parser = ArgTableArgParser(
            {'include-tags': build_include_tags_argument('app')}
        )
        self.assertIs(parser.parse_known_args([])[0].include_tags, False)
        self.assertIs(
            parser.parse_known_args(['--include-tags'])[0].include_tags, True
        )

    def test_only_a_real_true_asks_for_tags(self):
        # A bare MagicMock standing in for parsed_args has a truthy
        # attribute for every name.
        self.assertFalse(wants_tags(MagicMock()))
        args = MagicMock()
        args.include_tags = True
        self.assertTrue(wants_tags(args))

    def test_the_help_names_the_call_and_the_json_member(self):
        help_text = build_include_tags_argument(
            'app', json_member='App.Tags'
        ).documentation
        self.assertIn('Also show the tags on the app.', help_text)
        self.assertIn('amplifygen3:ListTagsForResource', help_text)
        self.assertIn('the tags are in App.Tags', help_text)


class TestEveryTaggableGetCommandHasTheSwitch(unittest.TestCase):
    """The get command of every resource the service can tag offers
    ``--include-tags``."""

    def test_include_tags_is_an_off_by_default_switch(self):
        session = MagicMock()
        for command in (
            GetCommand(session),
            EnvGetCommand(session),
            DeploymentGetCommand(session),
            DomainGetCommand(session),
            NetworkGetCommand(session),
            IntegrationGetCommand(session),
            BranchGetCommand(session),
        ):
            with self.subTest(command=type(command).__name__):
                argument = command.arg_table['include-tags']
                self.assertEqual(argument._action, 'store_true')
                self.assertIs(argument._default, False)
