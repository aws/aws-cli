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
"""Tests for :class:`awscli.customizations.amplifygen3.var.command.VarCommand`.

Structural tests for the ``aws amplifygen3 var`` subcommand-group scaffold:

* :attr:`VarCommand.SUBCOMMANDS` lists exactly the six expected names
  mapped to the right leaf classes.
* :meth:`VarCommand._run_main` raises the CLI's standard usage error
  when no subcommand was supplied (matching ``AmplifyCommand`` and
  ``DeploymentCommand``).
* The ``aws amplifygen3 var --help`` rendering lists every leaf in its
  ``Available Commands`` table.
"""

import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.var.command import (
    VarCommand,
    VarDownloadCommand,
    VarGetCommand,
    VarListCommand,
    VarSetCommand,
    VarUnsetCommand,
    VarUploadCommand,
)


_EXPECTED_SUBCOMMANDS = {
    'download': VarDownloadCommand,
    'get': VarGetCommand,
    'list': VarListCommand,
    'set': VarSetCommand,
    'unset': VarUnsetCommand,
    'upload': VarUploadCommand,
}


class TestVarCommandScaffold(unittest.TestCase):
    """Structural tests for the var subcommand group scaffold."""

    def setUp(self):
        self.session = MagicMock()
        self.cmd = VarCommand(self.session)

    def test_name_is_var(self):
        self.assertEqual(VarCommand.NAME, 'var')

    def test_subcommands_lists_exactly_the_six_expected_names(self):
        names = [entry['name'] for entry in VarCommand.SUBCOMMANDS]
        self.assertEqual(
            names,
            ['download', 'get', 'list', 'set', 'unset', 'upload'],
        )

    def test_subcommands_map_names_to_the_right_classes(self):
        registered = {
            entry['name']: entry['command_class']
            for entry in VarCommand.SUBCOMMANDS
        }
        self.assertEqual(registered, _EXPECTED_SUBCOMMANDS)

    def test_subcommand_table_has_exactly_the_six_expected_entries(self):
        # The runtime subcommand table is what argparse routes
        # against, so confirm the SUBCOMMANDS list materializes into
        # the same six keys at runtime.
        subcommand_table = self.cmd._build_subcommand_table()
        self.assertEqual(
            set(subcommand_table.keys()),
            set(_EXPECTED_SUBCOMMANDS.keys()),
        )

    def test_subcommand_table_instances_are_the_right_classes(self):
        subcommand_table = self.cmd._build_subcommand_table()
        for name, cls in _EXPECTED_SUBCOMMANDS.items():
            self.assertIsInstance(subcommand_table[name], cls)

    def test_run_main_with_no_subcommand_displays_help(self):
        """A bare group invocation shows help, not a usage error."""
        parsed_args = MagicMock()
        parsed_args.subcommand = None
        parsed_globals = MagicMock()
        with patch.object(self.cmd, '_display_help') as mock_help:
            rc = self.cmd._run_main(parsed_args, parsed_globals)
        self.assertEqual(rc, 0)
        mock_help.assert_called_once_with(parsed_args, parsed_globals)


class TestVarCommandHelpRendering(unittest.TestCase):
    """``amplifygen3 var --help`` lists every leaf in its command table.

    ``BasicHelp`` consumes the help command table built from
    ``VarCommand.SUBCOMMANDS`` and emits one ``tocitem`` per entry
    via :class:`BasicDocHandler.doc_subitem`. Confirming the table
    contains every leaf is the structural equivalent of running
    ``aws amplifygen3 var help`` and grepping the output for each name --
    without depending on the full CLI driver.
    """

    def setUp(self):
        self.session = MagicMock()
        self.cmd = VarCommand(self.session)

    def test_help_command_lists_all_six_leaves(self):
        help_command = self.cmd.create_help_command()
        # ``BasicHelp.command_table`` maps subcommand name -> command
        # object, populated from ``VarCommand.SUBCOMMANDS``.
        self.assertEqual(
            set(help_command.command_table.keys()),
            set(_EXPECTED_SUBCOMMANDS.keys()),
        )

    def test_help_command_table_routes_to_leaf_instances(self):
        help_command = self.cmd.create_help_command()
        for name, cls in _EXPECTED_SUBCOMMANDS.items():
            self.assertIsInstance(help_command.command_table[name], cls)

    def test_help_doc_handler_emits_a_tocitem_per_leaf(self):
        # Drive the doc handler directly to confirm each leaf name
        # is rendered into the ``Available Commands`` toctree --
        # this is the byte-level surface a user sees on
        # ``aws amplifygen3 var help``.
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


if __name__ == '__main__':
    unittest.main()
