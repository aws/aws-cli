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
"""Tests for :class:`awscli.customizations.amplifygen3.domain.command.DomainCommand`.

Structural tests for the ``aws amplifygen3 domain`` subcommand-group scaffold:

* :attr:`DomainCommand.NAME` is ``'domain'``.
* :attr:`DomainCommand.SUBCOMMANDS` lists exactly the six expected names
  mapped to the right leaf classes in the right order.
* :meth:`DomainCommand._run_main` raises ``NotImplementedError`` (matching
  ``EnvCommand``, ``AmplifyCommand``, ``DeploymentCommand``, ``VarCommand``).
* The ``domain`` group is registered in ``AmplifyCommand.SUBCOMMANDS``.

The six leaves (``add`` / ``edit`` / ``get`` / ``list`` / ``remove`` /
``verify``) are implemented and covered by their own ``test_<leaf>.py``
modules; this module only covers the group's structure, registration, and
help discovery.

Help-discovery tests via the real CLI driver (``BaseAWSHelpOutputTest``):

* ``aws amplifygen3 domain --help`` lists all six leaf names.
* ``aws amplifygen3 domain <leaf> --help`` renders without error for every leaf.
* The ``domain`` subcommand name appears in ``aws amplifygen3 --help``.
"""

import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.domain.command import (
    DomainCommand,
    DomainAddCommand,
    DomainEditCommand,
    DomainGetCommand,
    DomainListCommand,
    DomainRemoveCommand,
    DomainVerifyCommand,
)
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand
from awscli.testutils import BaseAWSHelpOutputTest


# ---------------------------------------------------------------------------
# Expected subcommand structure
# ---------------------------------------------------------------------------

_EXPECTED_SUBCOMMANDS_ORDERED = [
    ('add', DomainAddCommand),
    ('edit', DomainEditCommand),
    ('get', DomainGetCommand),
    ('list', DomainListCommand),
    ('remove', DomainRemoveCommand),
    ('verify', DomainVerifyCommand),
]

_EXPECTED_SUBCOMMANDS = dict(_EXPECTED_SUBCOMMANDS_ORDERED)

_LEAF_NAMES = [name for name, _ in _EXPECTED_SUBCOMMANDS_ORDERED]


# ---------------------------------------------------------------------------
# DomainCommand scaffold
# ---------------------------------------------------------------------------


class TestDomainCommandScaffold(unittest.TestCase):
    """Structural tests for the domain subcommand group scaffold."""

    def setUp(self):
        self.session = MagicMock()
        self.cmd = DomainCommand(self.session)

    # ------------------------------------------------------------------
    # NAME attribute
    # ------------------------------------------------------------------

    def test_name_is_domain(self):
        self.assertEqual(DomainCommand.NAME, 'domain')

    # ------------------------------------------------------------------
    # SUBCOMMANDS list
    # ------------------------------------------------------------------

    def test_subcommands_has_exactly_six_entries(self):
        self.assertEqual(len(DomainCommand.SUBCOMMANDS), 6)

    def test_subcommands_names_are_correct_and_ordered(self):
        """Names must be in order: add, edit, get, list, remove, verify."""
        names = [entry['name'] for entry in DomainCommand.SUBCOMMANDS]
        self.assertEqual(names, _LEAF_NAMES)

    def test_subcommands_map_to_correct_classes(self):
        registered = {
            entry['name']: entry['command_class']
            for entry in DomainCommand.SUBCOMMANDS
        }
        self.assertEqual(registered, _EXPECTED_SUBCOMMANDS)

    def test_subcommand_table_has_exactly_six_entries(self):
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

    def test_add_leaf_name(self):
        self.assertEqual(DomainAddCommand.NAME, 'add')

    def test_edit_leaf_name(self):
        self.assertEqual(DomainEditCommand.NAME, 'edit')

    def test_get_leaf_name(self):
        self.assertEqual(DomainGetCommand.NAME, 'get')

    def test_list_leaf_name(self):
        self.assertEqual(DomainListCommand.NAME, 'list')

    def test_remove_leaf_name(self):
        self.assertEqual(DomainRemoveCommand.NAME, 'remove')

    def test_verify_leaf_name(self):
        self.assertEqual(DomainVerifyCommand.NAME, 'verify')


# ---------------------------------------------------------------------------
# Registration in AmplifyCommand.SUBCOMMANDS
# ---------------------------------------------------------------------------


class TestDomainRegistration(unittest.TestCase):
    """``domain`` is wired into the top-level ``amplify`` command group."""

    def test_domain_registered_in_amplify_subcommands(self):
        registered = {
            entry['name']: entry['command_class']
            for entry in AmplifyCommand.SUBCOMMANDS
        }
        self.assertIn('domain', registered)
        self.assertIs(registered['domain'], DomainCommand)


# ---------------------------------------------------------------------------
# Help rendering (without the full CLI driver)
# ---------------------------------------------------------------------------


class TestDomainCommandHelpRendering(unittest.TestCase):
    """``amplifygen3 domain --help`` lists every leaf in its command table."""

    def setUp(self):
        self.session = MagicMock()
        self.cmd = DomainCommand(self.session)

    def test_help_command_lists_all_six_leaves(self):
        help_command = self.cmd.create_help_command()
        self.assertEqual(
            set(help_command.command_table.keys()),
            set(_EXPECTED_SUBCOMMANDS.keys()),
        )

    def test_help_command_table_routes_to_leaf_instances(self):
        help_command = self.cmd.create_help_command()
        for name, cls in _EXPECTED_SUBCOMMANDS.items():
            self.assertIsInstance(help_command.command_table[name], cls)


# ---------------------------------------------------------------------------
# Help-discovery via the full CLI driver
# ---------------------------------------------------------------------------


class TestAmplifyDomainHelpDiscovery(BaseAWSHelpOutputTest):
    """``aws amplifygen3 domain help`` routes correctly through the CLI driver.

    The ``domain`` subcommand group is visible from ``aws amplifygen3`` and each
    leaf is visible from ``aws amplifygen3 domain``.

    Kept to three test methods (matching the ``env`` registration pattern)
    to avoid the telemetry-related segfault triggered by excessive
    ``create_clidriver()`` calls within a single pytest session.
    """

    def test_amplify_help_lists_domain_subcommand(self):
        """``aws amplifygen3 --help`` must include the ``domain`` subcommand name."""
        self.driver.main(['amplifygen3', 'help'])
        self.assert_contains(DomainCommand.NAME)

    def test_amplify_domain_help_lists_every_leaf_and_description(self):
        """``aws amplifygen3 domain help`` must contain every leaf name and the
        group description word ``domains``."""
        self.driver.main(['amplifygen3', 'domain', 'help'])
        for leaf_name in _LEAF_NAMES:
            self.assert_contains(leaf_name)
        self.assert_contains('domains')

    def test_amplify_domain_leaf_help_pages_render(self):
        """Each leaf's ``help`` page renders via the CLI driver and
        contains the leaf name in the output.

        All six leaf checks are combined into a single test method to
        avoid the per-``setUp`` ``create_clidriver()`` call limit that
        causes telemetry segfaults with too many consecutive driver
        creations in one pytest session.
        """
        for leaf_name in _LEAF_NAMES:
            self.renderer.rendered_contents = ''
            self.driver.main(['amplifygen3', 'domain', leaf_name, 'help'])
            self.assert_contains(leaf_name)


if __name__ == '__main__':
    unittest.main()
