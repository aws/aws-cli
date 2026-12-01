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
"""Tests for :class:`...amplifygen3.branch.command.BranchCommand`.

Structural tests for the ``aws amplifygen3 branch`` group scaffold:

* ``NAME`` is ``'branch'`` and ``SUBCOMMANDS`` lists exactly ``delete``,
  ``get`` and ``list``, in that order, mapped to the right leaf classes.
* The built subcommand table instantiates each leaf.
* A bare group shows its help and returns 0.
* There is deliberately no ``create``: Amplify names and creates
  branches, so the group description says so rather than leaving the
  omission to look like an oversight.
* The group is registered under ``AmplifyCommand`` with a summary, and
  is not hidden as an alias.

Help-discovery tests through the real CLI driver
(:class:`BaseAWSHelpOutputTest`) are kept to three methods, per the
warning in ``env/test_command.py``: many ``create_clidriver()`` calls in
one pytest session trigger a telemetry-related segfault, so the
per-leaf loop is one test that reuses ``self.driver``.
"""

import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand
from awscli.customizations.amplifygen3.branch.command import (
    BranchCommand,
    BranchDeleteCommand,
    BranchGetCommand,
    BranchListCommand,
)
from awscli.testutils import BaseAWSHelpOutputTest


_EXPECTED_SUBCOMMANDS_ORDERED = [
    ('delete', BranchDeleteCommand),
    ('get', BranchGetCommand),
    ('list', BranchListCommand),
]

_EXPECTED_SUBCOMMANDS = dict(_EXPECTED_SUBCOMMANDS_ORDERED)

_LEAF_NAMES = [name for name, _ in _EXPECTED_SUBCOMMANDS_ORDERED]


class TestBranchCommandScaffold(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        self.cmd = BranchCommand(self.session)

    def test_name_is_branch(self):
        self.assertEqual(BranchCommand.NAME, 'branch')

    def test_subcommands_has_exactly_three_entries(self):
        self.assertEqual(len(BranchCommand.SUBCOMMANDS), 3)

    def test_subcommand_names_are_correct_and_ordered(self):
        names = [entry['name'] for entry in BranchCommand.SUBCOMMANDS]
        self.assertEqual(names, _LEAF_NAMES)

    def test_subcommand_names_map_to_leaf_classes(self):
        table = {
            entry['name']: entry['command_class']
            for entry in BranchCommand.SUBCOMMANDS
        }
        self.assertEqual(table, _EXPECTED_SUBCOMMANDS)

    def test_built_subcommand_table_has_every_leaf(self):
        table = self.cmd._build_subcommand_table()
        for name in _LEAF_NAMES:
            self.assertIn(name, table)

    def test_built_subcommand_table_instantiates_leaves(self):
        table = self.cmd._build_subcommand_table()
        for name, cls in _EXPECTED_SUBCOMMANDS_ORDERED:
            self.assertIsInstance(table[name], cls)

    def test_each_leaf_declares_its_own_name(self):
        for name, cls in _EXPECTED_SUBCOMMANDS_ORDERED:
            self.assertEqual(cls.NAME, name)

    def test_has_no_create_subcommand(self):
        # Amplify creates and names branches; the service exposes
        # only read, list and delete.
        names = [entry['name'] for entry in BranchCommand.SUBCOMMANDS]
        self.assertNotIn('create', names)

    def test_description_explains_the_absent_create(self):
        self.assertIn('no ``create``', BranchCommand.DESCRIPTION)

    def test_description_names_the_branch_naming_rules(self):
        # A caller has to know what to pass to --name.
        for token in ('production', 'source-upload', 'git branch name'):
            self.assertIn(token, BranchCommand.DESCRIPTION)

    def test_bare_group_displays_help_and_returns_0(self):
        parsed_args = MagicMock()
        parsed_args.subcommand = None
        with patch.object(self.cmd, '_display_help') as mock_help:
            rc = self.cmd._run_main(parsed_args, MagicMock())
        self.assertEqual(rc, 0)
        mock_help.assert_called_once()


class TestBranchGroupRegistration(unittest.TestCase):
    """The group must be reachable from ``aws amplifygen3``."""

    def _entry(self):
        return next(
            entry
            for entry in AmplifyCommand.SUBCOMMANDS
            if entry['name'] == 'branch'
        )

    def test_registered_under_amplifygen3(self):
        self.assertIs(self._entry()['command_class'], BranchCommand)

    def test_carries_a_summary_for_the_help_listing(self):
        self.assertTrue(self._entry().get('summary'))

    def test_is_not_hidden_as_an_alias(self):
        self.assertNotIn('branch', AmplifyCommand(None).subcommand_aliases)

    def test_summary_is_exposed_to_the_help_renderer(self):
        summaries = AmplifyCommand(None).subcommand_summaries
        self.assertEqual(summaries['branch'], self._entry()['summary'])


class TestBranchHelpDiscovery(BaseAWSHelpOutputTest):
    """Help rendering through the real CLI driver.

    Three methods only -- see the module docstring.
    """

    def test_top_level_help_lists_branch_with_its_summary(self):
        self.driver.main(['amplifygen3', 'help'])
        self.assert_contains(BranchCommand.NAME)
        self.assert_contains(
            "Inspect and delete an environment's backend branches"
        )

    def test_group_help_lists_every_leaf(self):
        self.driver.main(['amplifygen3', 'branch', 'help'])
        for leaf_name in _LEAF_NAMES:
            self.assert_contains(leaf_name)

    def test_leaf_help_renders_flags_for_every_leaf(self):
        for leaf_name in _LEAF_NAMES:
            self.renderer.rendered_contents = ''
            self.driver.main(['amplifygen3', 'branch', leaf_name, 'help'])
            self.assert_contains('--env')
            self.assert_contains('--app')
            if leaf_name != 'list':
                self.assert_contains('--name')
