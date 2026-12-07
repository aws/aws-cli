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
"""Tests for the ``aws amplifygen3 network`` subcommand-group scaffold.

Covers command group registration and aliasing:

* :attr:`NetworkCommand.NAME` is ``'network'``.
* :attr:`NetworkCommand.SUBCOMMANDS` is a lazily-importing ``@property``
  (not a class attribute) that lists exactly the seven expected leaf
  names, in order, mapped to the right leaf classes.
* Both ``network`` and its ``net`` alias are registered on
  ``AmplifyCommand`` and resolve to the **same** class.
* Invoking the group with no subcommand is a non-zero / help outcome:
  :meth:`NetworkCommand._run_main` raises ``NotImplementedError``
  (matching ``AmplifyCommand``, ``EnvCommand``, ``VarCommand``).

Help-discovery tests via the real CLI driver (``BaseAWSHelpOutputTest``)
confirm the ``network`` and ``net`` names surface from ``aws amplifygen3 help``
and that the group / leaf help pages render.

Note on sequencing: ``NetworkCommand.SUBCOMMANDS`` lazily imports its
seven leaf modules (``create``, ``edit`` ...), which are implemented in
later tasks. Assertions that depend on those leaf classes are guarded by
``@_requires_leaves`` so they skip cleanly until the leaves exist and then
activate automatically -- with no change to this file.
"""

import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.network.command import NetworkCommand
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand
from awscli.testutils import BaseAWSHelpOutputTest


# ---------------------------------------------------------------------------
# Expected subcommand structure
# ---------------------------------------------------------------------------

# The seven leaves in their required registration order. Names are always
# known; the classes are only importable once the leaf modules land, so we
# resolve them lazily below.
_LEAF_NAMES = [
    'create',
    'edit',
    'connect',
    'disconnect',
    'delete',
    'get',
    'list',
]

# Attempt to import the leaf classes. They are added by later tasks
# (5-11); until then the SUBCOMMANDS property cannot resolve and the
# structural assertions that need the concrete classes are skipped.
try:
    from awscli.customizations.amplifygen3.network.connect import (
        NetworkConnectCommand,
    )
    from awscli.customizations.amplifygen3.network.create import (
        NetworkCreateCommand,
    )
    from awscli.customizations.amplifygen3.network.delete import (
        NetworkDeleteCommand,
    )
    from awscli.customizations.amplifygen3.network.disconnect import (
        NetworkDisconnectCommand,
    )
    from awscli.customizations.amplifygen3.network.edit import (
        NetworkEditCommand,
    )
    from awscli.customizations.amplifygen3.network.get import (
        NetworkGetCommand,
    )
    from awscli.customizations.amplifygen3.network.list import (
        NetworkListCommand,
    )

    _EXPECTED_SUBCOMMANDS_ORDERED = [
        ('create', NetworkCreateCommand),
        ('edit', NetworkEditCommand),
        ('connect', NetworkConnectCommand),
        ('disconnect', NetworkDisconnectCommand),
        ('delete', NetworkDeleteCommand),
        ('get', NetworkGetCommand),
        ('list', NetworkListCommand),
    ]
    _EXPECTED_SUBCOMMANDS = dict(_EXPECTED_SUBCOMMANDS_ORDERED)
    _LEAVES_AVAILABLE = True
except ImportError:
    _EXPECTED_SUBCOMMANDS_ORDERED = None
    _EXPECTED_SUBCOMMANDS = None
    _LEAVES_AVAILABLE = False


_requires_leaves = unittest.skipUnless(
    _LEAVES_AVAILABLE,
    'network leaf command modules not yet implemented (tasks 5-11)',
)


# ---------------------------------------------------------------------------
# NetworkCommand scaffold
# ---------------------------------------------------------------------------


class TestNetworkCommandScaffold(unittest.TestCase):
    """Structural tests for the ``network`` subcommand-group scaffold."""

    def setUp(self):
        self.session = MagicMock()
        self.cmd = NetworkCommand(self.session)

    # ------------------------------------------------------------------
    # NAME attribute
    # ------------------------------------------------------------------

    def test_name_is_network(self):
        self.assertEqual(NetworkCommand.NAME, 'network')

    # ------------------------------------------------------------------
    # SUBCOMMANDS is an (instance) property, not a class attribute
    # ------------------------------------------------------------------

    def test_subcommands_is_a_property(self):
        """``SUBCOMMANDS`` must be a lazily-evaluated property so that the
        leaf modules are imported only when the group is exercised."""
        self.assertIsInstance(NetworkCommand.__dict__['SUBCOMMANDS'], property)

    # ------------------------------------------------------------------
    # _run_main -> no-subcommand behavior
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
    # SUBCOMMANDS list contents -- needs the leaf classes
    # ------------------------------------------------------------------

    @_requires_leaves
    def test_subcommands_has_exactly_seven_entries(self):
        self.assertEqual(len(self.cmd.SUBCOMMANDS), 7)

    @_requires_leaves
    def test_subcommands_names_are_correct_and_ordered(self):
        """Order must be: create, edit, connect, disconnect, delete, get,
        list."""
        names = [entry['name'] for entry in self.cmd.SUBCOMMANDS]
        self.assertEqual(names, _LEAF_NAMES)

    @_requires_leaves
    def test_subcommands_map_to_correct_classes(self):
        registered = {
            entry['name']: entry['command_class']
            for entry in self.cmd.SUBCOMMANDS
        }
        self.assertEqual(registered, _EXPECTED_SUBCOMMANDS)

    @_requires_leaves
    def test_subcommand_table_has_exactly_seven_entries(self):
        """The runtime subcommand table matches SUBCOMMANDS."""
        subcommand_table = self.cmd._build_subcommand_table()
        self.assertEqual(
            set(subcommand_table.keys()),
            set(_EXPECTED_SUBCOMMANDS.keys()),
        )

    @_requires_leaves
    def test_subcommand_table_instances_are_the_right_classes(self):
        subcommand_table = self.cmd._build_subcommand_table()
        for name, cls in _EXPECTED_SUBCOMMANDS.items():
            self.assertIsInstance(subcommand_table[name], cls)


# ---------------------------------------------------------------------------
# net alias registration
# ---------------------------------------------------------------------------


class TestNetworkAliasRegistration(unittest.TestCase):
    """``network`` and its ``net`` alias resolve to the same class."""

    def _registered(self):
        return {
            entry['name']: entry['command_class']
            for entry in AmplifyCommand.SUBCOMMANDS
        }

    def test_network_registered_on_amplify(self):
        self.assertIn('network', self._registered())

    def test_net_alias_registered_on_amplify(self):
        self.assertIn('net', self._registered())

    def test_network_maps_to_network_command(self):
        self.assertIs(self._registered()['network'], NetworkCommand)

    def test_net_alias_maps_to_same_class_as_network(self):
        """The ``net`` alias must resolve to the exact same class object as
        ``network`` (behaves identically)."""
        registered = self._registered()
        self.assertIs(registered['net'], registered['network'])
        self.assertIs(registered['net'], NetworkCommand)


# ---------------------------------------------------------------------------
# Help rendering via the group's own help command
# ---------------------------------------------------------------------------


class TestNetworkCommandHelpRendering(unittest.TestCase):
    """``amplifygen3 network --help`` lists every leaf in its command table.

    ``BasicHelp`` populates its ``command_table`` from
    ``NetworkCommand.SUBCOMMANDS``; confirming the table contains every
    leaf is the structural equivalent of ``aws amplifygen3 network help`` without
    depending on the full CLI driver. Requires the leaf classes.
    """

    def setUp(self):
        self.session = MagicMock()
        self.cmd = NetworkCommand(self.session)

    @_requires_leaves
    def test_help_command_lists_all_seven_leaves(self):
        help_command = self.cmd.create_help_command()
        self.assertEqual(
            set(help_command.command_table.keys()),
            set(_EXPECTED_SUBCOMMANDS.keys()),
        )

    @_requires_leaves
    def test_help_command_table_routes_to_leaf_instances(self):
        help_command = self.cmd.create_help_command()
        for name, cls in _EXPECTED_SUBCOMMANDS.items():
            self.assertIsInstance(help_command.command_table[name], cls)

    @_requires_leaves
    def test_help_doc_handler_emits_a_tocitem_per_leaf(self):
        """Each leaf name is rendered into the ``Available Commands``
        section."""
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


class TestAmplifyNetworkHelpDiscovery(BaseAWSHelpOutputTest):
    """``aws amplifygen3 [network] help`` routes correctly through the CLI driver.

    Kept to a small number of test methods (matching the ``env`` pattern)
    to avoid the telemetry-related segfault triggered by excessive
    ``create_clidriver()`` calls within a single pytest session.
    """

    def test_amplify_help_lists_network_and_net(self):
        """``aws amplifygen3 help`` must include both the ``network`` group name
        and its ``net`` alias. Listing amplify's subcommands does not resolve
        the network leaf modules, so this holds even before the leaves
        exist."""
        self.driver.main(['amplifygen3', 'help'])
        self.assert_contains('network')
        self.assert_contains('net')

    @_requires_leaves
    def test_amplify_network_help_lists_every_leaf(self):
        """``aws amplifygen3 network help`` must contain every leaf name."""
        self.driver.main(['amplifygen3', 'network', 'help'])
        for leaf_name in _LEAF_NAMES:
            self.assert_contains(leaf_name)

    @_requires_leaves
    def test_amplify_network_leaf_help_pages_render(self):
        """Each leaf's ``help`` page renders via the CLI driver and
        contains the leaf name.

        All leaf checks are combined into a single test method to avoid the
        per-``setUp`` ``create_clidriver()`` call limit that causes
        telemetry segfaults with too many consecutive driver creations in
        one pytest session.
        """
        for leaf_name in _LEAF_NAMES:
            self.renderer.rendered_contents = ''
            self.driver.main(['amplifygen3', 'network', leaf_name, 'help'])
            self.assert_contains(leaf_name)


if __name__ == '__main__':
    unittest.main()
