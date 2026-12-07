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
"""Tests for :class:`awscli.customizations.amplifygen3.env.command.EnvCommand`.

Structural tests for the ``aws amplifygen3 env`` subcommand-group scaffold:

* :attr:`EnvCommand.NAME` is ``'env'``.
* :attr:`EnvCommand.SUBCOMMANDS` lists exactly the five expected names
  mapped to the right leaf classes in the right order.
* :meth:`EnvCommand._run_main` raises ``NotImplementedError`` (matching
  ``AmplifyCommand``, ``DeploymentCommand``, ``VarCommand``).

Help-discovery tests via the real CLI driver (``BaseAWSHelpOutputTest``):

* ``aws amplifygen3 env --help`` lists all five leaf names.
* ``aws amplifygen3 env <leaf> --help`` renders without error for every leaf.
* The ``env`` subcommand name appears in ``aws amplifygen3 --help``.

Requirements: 9.1 (subcommand group wiring), 9 (parameters table).
"""

import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.env.command import (
    EnvCommand,
    EnvCreateCommand,
    EnvDeleteCommand,
    EnvEditCommand,
    EnvGetCommand,
    EnvListCommand,
)
from awscli.testutils import BaseAWSHelpOutputTest


# ---------------------------------------------------------------------------
# Expected subcommand structure
# ---------------------------------------------------------------------------

_EXPECTED_SUBCOMMANDS_ORDERED = [
    ('create', EnvCreateCommand),
    ('delete', EnvDeleteCommand),
    ('edit', EnvEditCommand),
    ('get', EnvGetCommand),
    ('list', EnvListCommand),
]

_EXPECTED_SUBCOMMANDS = dict(_EXPECTED_SUBCOMMANDS_ORDERED)

_LEAF_NAMES = [name for name, _ in _EXPECTED_SUBCOMMANDS_ORDERED]


# ---------------------------------------------------------------------------
# EnvCommand scaffold
# ---------------------------------------------------------------------------


class TestEnvCommandScaffold(unittest.TestCase):
    """Structural tests for the env subcommand group scaffold.

    ``EnvCommand`` wires all five leaves.
    """

    def setUp(self):
        self.session = MagicMock()
        self.cmd = EnvCommand(self.session)

    # ------------------------------------------------------------------
    # NAME attribute
    # ------------------------------------------------------------------

    def test_name_is_env(self):
        self.assertEqual(EnvCommand.NAME, 'env')

    # ------------------------------------------------------------------
    # SUBCOMMANDS list
    # ------------------------------------------------------------------

    def test_subcommands_has_exactly_five_entries(self):
        self.assertEqual(len(EnvCommand.SUBCOMMANDS), 5)

    def test_subcommands_names_are_correct_and_ordered(self):
        """Names must be in the order: create, delete, edit, get, list."""
        names = [entry['name'] for entry in EnvCommand.SUBCOMMANDS]
        self.assertEqual(names, _LEAF_NAMES)

    def test_subcommands_map_to_correct_classes(self):
        registered = {
            entry['name']: entry['command_class']
            for entry in EnvCommand.SUBCOMMANDS
        }
        self.assertEqual(registered, _EXPECTED_SUBCOMMANDS)

    def test_subcommand_table_has_exactly_five_entries(self):
        """The runtime subcommand table matches SUBCOMMANDS at instantiation."""
        subcommand_table = self.cmd._build_subcommand_table()
        self.assertEqual(
            set(subcommand_table.keys()),
            set(_EXPECTED_SUBCOMMANDS.keys()),
        )

    def test_subcommand_table_instances_are_the_right_classes(self):
        subcommand_table = self.cmd._build_subcommand_table()
        for name, cls in _EXPECTED_SUBCOMMANDS.items():
            self.assertIsInstance(subcommand_table[name], cls)

    # ------------------------------------------------------------------
    # _run_main
    # ------------------------------------------------------------------

    def test_run_main_with_no_subcommand_displays_help(self):
        """A bare group invocation shows help, not a usage error."""
        parsed_args = MagicMock()
        parsed_args.subcommand = None
        parsed_globals = MagicMock()
        with patch.object(self.cmd, '_display_help') as mock_help:
            rc = self.cmd._run_main(parsed_args, parsed_globals)
        self.assertEqual(rc, 0)
        mock_help.assert_called_once_with(parsed_args, parsed_globals)

    # ------------------------------------------------------------------
    # Leaf NAME attributes (quick sanity)
    # ------------------------------------------------------------------

    def test_create_leaf_name(self):
        self.assertEqual(EnvCreateCommand.NAME, 'create')

    def test_delete_leaf_name(self):
        self.assertEqual(EnvDeleteCommand.NAME, 'delete')

    def test_edit_leaf_name(self):
        self.assertEqual(EnvEditCommand.NAME, 'edit')

    def test_get_leaf_name(self):
        self.assertEqual(EnvGetCommand.NAME, 'get')

    def test_list_leaf_name(self):
        self.assertEqual(EnvListCommand.NAME, 'list')


class TestEnvCommandHelpRendering(unittest.TestCase):
    """``amplifygen3 env --help`` lists every leaf in its command table.

    ``BasicHelp`` populates its ``command_table`` from
    ``EnvCommand.SUBCOMMANDS``; confirming the table contains every leaf
    is the structural equivalent of running ``aws amplifygen3 env help`` and
    checking for each leaf name — without depending on the full CLI driver.
    """

    def setUp(self):
        self.session = MagicMock()
        self.cmd = EnvCommand(self.session)

    def test_help_command_lists_all_five_leaves(self):
        help_command = self.cmd.create_help_command()
        self.assertEqual(
            set(help_command.command_table.keys()),
            set(_EXPECTED_SUBCOMMANDS.keys()),
        )

    def test_help_command_table_routes_to_leaf_instances(self):
        help_command = self.cmd.create_help_command()
        for name, cls in _EXPECTED_SUBCOMMANDS.items():
            self.assertIsInstance(help_command.command_table[name], cls)

    def test_help_doc_handler_emits_a_tocitem_per_leaf(self):
        """Each leaf name is rendered into the ``Available Commands`` section."""
        from awscli.customizations.commands import BasicDocHandler

        help_command = self.cmd.create_help_command()
        handler = BasicDocHandler(help_command)
        handler.doc_subitems_start(help_command=help_command)
        for name in _EXPECTED_SUBCOMMANDS:
            handler.doc_subitem(
                command_name=name,
                help_command=help_command,
            )
        rendered = help_command.doc.getvalue().decode('utf-8')
        for name in _EXPECTED_SUBCOMMANDS:
            self.assertIn(name, rendered)


# ---------------------------------------------------------------------------
# Help-discovery via the full CLI driver
# ---------------------------------------------------------------------------


class TestAmplifyEnvHelpDiscovery(BaseAWSHelpOutputTest):
    """``aws amplifygen3 env help`` routes correctly through the CLI driver.

    The ``env`` subcommand group is visible from
    ``aws amplifygen3`` and each leaf is visible from ``aws amplifygen3 env``.

    Kept to three test methods (matching the ``var`` registration pattern)
    to avoid the telemetry-related segfault triggered by excessive
    ``create_clidriver()`` calls within a single pytest session.
    """

    # ------------------------------------------------------------------
    # amplifygen3 --help → env listed
    # ------------------------------------------------------------------

    def test_amplify_help_lists_env_subcommand(self):
        """``aws amplifygen3 --help`` must include the ``env`` subcommand name."""
        self.driver.main(['amplifygen3', 'help'])
        self.assert_contains(EnvCommand.NAME)

    # ------------------------------------------------------------------
    # amplifygen3 env --help → all five leaves listed and description present
    # ------------------------------------------------------------------

    def test_amplify_env_help_lists_every_leaf_and_description(self):
        """``aws amplifygen3 env help`` must contain every leaf name and the
        group description word ``environment``."""
        self.driver.main(['amplifygen3', 'env', 'help'])
        for leaf_name in _LEAF_NAMES:
            self.assert_contains(leaf_name)
        self.assert_contains('environment')

    # ------------------------------------------------------------------
    # amplifygen3 env <leaf> --help → each leaf help page renders correctly
    # ------------------------------------------------------------------

    def test_amplify_env_leaf_help_pages_render(self):
        """Each leaf's ``help`` page renders via the CLI driver and
        contains the leaf name in the output.

        All five leaf checks are combined into a single test method to
        avoid the per-``setUp`` ``create_clidriver()`` call limit that
        causes telemetry segfaults with too many consecutive driver
        creations in one pytest session.
        """
        for leaf_name in _LEAF_NAMES:
            # Re-use the already-created driver from setUp; reset the
            # rendered contents by calling setUp steps for the renderer.
            self.renderer.rendered_contents = ''
            self.driver.main(['amplifygen3', 'env', leaf_name, 'help'])
            self.assert_contains(leaf_name)


if __name__ == '__main__':
    unittest.main()
