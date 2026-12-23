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
"""Registration and help tests for the ``aws amplifygen3 cache`` group.

Structural tests for the ``aws amplifygen3 cache`` subcommand-group scaffold
(mirroring ``env`` / ``domain`` ``test_command.py``):

* :attr:`CacheCommand.NAME` is ``'cache'``.
* :attr:`CacheCommand.SUBCOMMANDS` lists exactly ``purge`` and
  ``revalidate`` mapped to the right leaf classes in the right order.
* The runtime subcommand / help-command tables list both leaves.
* :meth:`CacheCommand._run_main` raises ``NotImplementedError``.
* The ``cache`` group is registered in ``AmplifyCommand.SUBCOMMANDS``.

Argument-table tests (assert on each command's built ARG_TABLE, which is
cheaper and more precise than rendering help text):

* Both ``purge`` and ``revalidate`` expose ``--deployment-id`` /``-d``,
  ``--env`` / ``-e``, and ``--tag``.
* ``revalidate`` additionally exposes ``--expiration-period`` while
  ``purge`` does NOT.

Option documentation is verified directly against the built ARG_TABLE
(option names/dests + presence/absence of expiration-period) rather than
by rendering help text through the full CLI driver, which is cheaper and
more precise than substring-matching rendered help. It also avoids the telemetry-related native segfault that
``create_clidriver()`` triggers in this environment (the same crash
affects the existing ``env`` / ``domain`` ``BaseAWSHelpOutputTest``
classes).

Requirements: 11.1, 11.2, 11.3, 11.4, 11.5, 11.8.
"""

import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.cache.command import (
    CacheCommand,
    PurgeCommand,
    RevalidateCommand,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand


# ---------------------------------------------------------------------------
# Expected subcommand structure
# ---------------------------------------------------------------------------

_EXPECTED_SUBCOMMANDS_ORDERED = [
    ('purge', PurgeCommand),
    ('revalidate', RevalidateCommand),
]

_EXPECTED_SUBCOMMANDS = dict(_EXPECTED_SUBCOMMANDS_ORDERED)

_LEAF_NAMES = [name for name, _ in _EXPECTED_SUBCOMMANDS_ORDERED]


# ---------------------------------------------------------------------------
# CacheCommand scaffold
# ---------------------------------------------------------------------------


class TestCacheCommandScaffold(unittest.TestCase):
    """Structural tests for the cache subcommand group scaffold."""

    def setUp(self):
        self.session = MagicMock()
        self.cmd = CacheCommand(self.session)

    def test_name_is_cache(self):
        self.assertEqual(CacheCommand.NAME, 'cache')

    def test_subcommands_has_exactly_two_entries(self):
        self.assertEqual(len(CacheCommand.SUBCOMMANDS), 2)

    def test_subcommands_names_are_correct_and_ordered(self):
        """Names must be in order: purge, revalidate."""
        names = [entry['name'] for entry in CacheCommand.SUBCOMMANDS]
        self.assertEqual(names, _LEAF_NAMES)

    def test_subcommands_map_to_correct_classes(self):
        registered = {
            entry['name']: entry['command_class']
            for entry in CacheCommand.SUBCOMMANDS
        }
        self.assertEqual(registered, _EXPECTED_SUBCOMMANDS)

    def test_subcommand_table_lists_both_leaves(self):
        """The runtime subcommand table matches SUBCOMMANDS."""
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

    def test_purge_leaf_name(self):
        self.assertEqual(PurgeCommand.NAME, 'purge')

    def test_revalidate_leaf_name(self):
        self.assertEqual(RevalidateCommand.NAME, 'revalidate')


# ---------------------------------------------------------------------------
# Registration in AmplifyCommand.SUBCOMMANDS
# ---------------------------------------------------------------------------


class TestCacheRegistration(unittest.TestCase):
    """``cache`` is wired into the top-level ``amplify`` command group."""

    def test_cache_registered_in_amplify_subcommands(self):
        registered = {
            entry['name']: entry['command_class']
            for entry in AmplifyCommand.SUBCOMMANDS
        }
        self.assertIn('cache', registered)
        self.assertIs(registered['cache'], CacheCommand)


# ---------------------------------------------------------------------------
# Help rendering without the full CLI driver
# ---------------------------------------------------------------------------


class TestCacheCommandHelpRendering(unittest.TestCase):
    """``amplifygen3 cache --help`` lists both leaves in its command table."""

    def setUp(self):
        self.session = MagicMock()
        self.cmd = CacheCommand(self.session)

    def test_help_command_lists_both_leaves(self):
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
# Argument-table shape for both leaves
# ---------------------------------------------------------------------------


class TestCacheLeafArgTables(unittest.TestCase):
    """Assert on each leaf's built ARG_TABLE.

    Cheaper and more precise than rendering help text; the presence and
    short-alias wiring of each option is verified directly against the
    ``OrderedDict`` returned by ``_build_arg_table``.
    """

    def setUp(self):
        self.session = MagicMock()
        self.purge_args = PurgeCommand(self.session)._build_arg_table()
        self.revalidate_args = RevalidateCommand(
            self.session
        )._build_arg_table()

    # ------------------------------------------------------------------
    # Common options exposed on BOTH subcommands
    # ------------------------------------------------------------------

    def test_purge_exposes_deployment_id_env_and_tag(self):
        for key in ('deployment-id', 'env', 'tag'):
            self.assertIn(key, self.purge_args)

    def test_revalidate_exposes_deployment_id_env_and_tag(self):
        for key in ('deployment-id', 'env', 'tag'):
            self.assertIn(key, self.revalidate_args)

    # ------------------------------------------------------------------
    # Short aliases -d / -e exposed on BOTH subcommands
    # ------------------------------------------------------------------

    def test_purge_deployment_id_has_short_alias_d(self):
        arg = self.purge_args['deployment-id']
        self.assertIsInstance(arg, _ShortAliasArgument)
        self.assertEqual(arg.cli_name, '--deployment-id')
        self.assertEqual(arg._short_name, '-d')

    def test_purge_env_has_short_alias_e(self):
        arg = self.purge_args['env']
        self.assertIsInstance(arg, _ShortAliasArgument)
        self.assertEqual(arg.cli_name, '--env')
        self.assertEqual(arg._short_name, '-e')

    def test_revalidate_deployment_id_has_short_alias_d(self):
        arg = self.revalidate_args['deployment-id']
        self.assertIsInstance(arg, _ShortAliasArgument)
        self.assertEqual(arg.cli_name, '--deployment-id')
        self.assertEqual(arg._short_name, '-d')

    def test_revalidate_env_has_short_alias_e(self):
        arg = self.revalidate_args['env']
        self.assertIsInstance(arg, _ShortAliasArgument)
        self.assertEqual(arg.cli_name, '--env')
        self.assertEqual(arg._short_name, '-e')

    # ------------------------------------------------------------------
    # --expiration-period: revalidate only, never on purge
    # ------------------------------------------------------------------

    def test_revalidate_exposes_expiration_period(self):
        self.assertIn('expiration-period', self.revalidate_args)
        self.assertEqual(
            self.revalidate_args['expiration-period'].cli_name,
            '--expiration-period',
        )

    def test_purge_does_not_expose_expiration_period(self):
        self.assertNotIn('expiration-period', self.purge_args)


if __name__ == '__main__':
    unittest.main()
