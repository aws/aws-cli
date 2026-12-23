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
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exit_codes import (
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.integration import (
    IntegrationConnectCommand,
    IntegrationDeleteCommand,
    IntegrationDisconnectCommand,
    IntegrationGetCommand,
    IntegrationListCommand,
    AmplifyIntegrationCommand,
)
from awscli.customizations.amplifygen3.integration.type_plugins import REGISTRY
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand


class TestScaffold(unittest.TestCase):
    """Structural tests for the integration subcommand group scaffold."""

    def setUp(self):
        self.session = MagicMock()
        self.cmd = AmplifyIntegrationCommand(self.session)

    def test_name_is_integration(self):
        self.assertEqual(AmplifyIntegrationCommand.NAME, 'integration')

    def test_description_uses_generic_wording(self):
        # The parent-namespace DESCRIPTION speaks about integrations
        # generically; type-specific flags live on each connect
        # subcommand's help page.
        description = AmplifyIntegrationCommand.DESCRIPTION
        self.assertIn('Manage integrations', description)
        self.assertIn('environment variables', description)
        self.assertIn('connect', description)
        # The `aws amplifygen3 integ` alias is discoverable from the
        # namespace help page.
        self.assertIn('aws amplifygen3 integ', description)

    def test_description_does_not_mention_create_or_type_config(self):
        description = AmplifyIntegrationCommand.DESCRIPTION
        self.assertNotIn('--type-config', description)
        self.assertNotIn('integration create', description)
        # ``--help`` is not accepted on a BasicCommand subcommand;
        # only the ``help`` token is.
        self.assertNotIn('--help', description)

    def test_description_has_no_s3_specific_literals(self):
        # Zero occurrences of S3-specific literals — those would
        # leak type-coupling into the parent namespace.
        description = AmplifyIntegrationCommand.DESCRIPTION
        self.assertNotIn('aws:s3:bucket', description)
        self.assertNotIn('BUCKET_NAME', description)
        self.assertNotIn('BUCKET_REGION', description)
        self.assertNotIn('UPLOADS_BUCKET_NAME', description)

    def test_subcommand_table_has_exactly_six_entries(self):
        subcommands = self.cmd._build_subcommand_table()
        self.assertEqual(
            set(subcommands.keys()),
            {'list', 'get', 'delete', 'edit', 'connect', 'disconnect'},
        )

    def test_create_is_not_a_subcommand(self):
        self.assertNotIn(
            'create',
            self.cmd._build_subcommand_table(),
        )
        self.assertNotIn(
            'create',
            [entry['name'] for entry in AmplifyIntegrationCommand.SUBCOMMANDS],
        )

    def test_connect_exposes_one_subcommand_per_registered_type(self):
        connect = self.cmd._build_subcommand_table()['connect']
        self.assertEqual(
            list(connect._build_subcommand_table()),
            list(REGISTRY.shorthands()),
        )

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
    # list stub
    # ------------------------------------------------------------------

    def test_list_run_main_happy_path_returns_rc_0(self):
        cmd = IntegrationListCommand(self.session)
        parsed_globals = MagicMock()
        parsed_globals.region = 'us-east-1'
        parsed_globals.endpoint_url = None
        parsed_globals.output = None
        # Real parsed_globals always carry these; a bare
        # MagicMock would make `query` a truthy Mock.
        parsed_globals.query = None
        parsed_globals.color = 'off'
        with patch(
            'awscli.customizations.amplifygen3.integration.list.AmplifyApiClient'
        ) as mock_client:
            mock_client.return_value.list_integration_configurations.return_value = []
            rc = cmd._run_main(MagicMock(), parsed_globals)
        self.assertEqual(rc, 0)

    # ------------------------------------------------------------------
    # get stub
    # ------------------------------------------------------------------

    def test_get_name(self):
        self.assertEqual(IntegrationGetCommand.NAME, 'get')

    def test_get_arg_table_has_required_name(self):
        entries = {
            entry['name']: entry for entry in IntegrationGetCommand.ARG_TABLE
        }
        self.assertIn('name', entries)
        self.assertTrue(entries['name']['required'])

    def test_get_run_main_returns_rc_1(self):
        cmd = IntegrationGetCommand(self.session)
        parsed_args = MagicMock()
        parsed_args.name = 'missing'
        parsed_globals = MagicMock()
        parsed_globals.region = 'us-east-1'
        parsed_globals.endpoint_url = None
        parsed_globals.output = None
        # Real parsed_globals always carry these; a bare
        # MagicMock would make `query` a truthy Mock.
        parsed_globals.query = None
        parsed_globals.color = 'off'
        with patch(
            'awscli.customizations.amplifygen3.integration.get.AmplifyApiClient'
        ) as mock_client:
            mock_client.return_value.get_integration_configuration.return_value = None
            rc = cmd._run_main(parsed_args, parsed_globals)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)

    # ------------------------------------------------------------------
    # delete stub
    # ------------------------------------------------------------------

    def test_delete_name(self):
        self.assertEqual(IntegrationDeleteCommand.NAME, 'delete')

    def test_delete_arg_table_has_required_name(self):
        entries = {
            entry['name']: entry
            for entry in IntegrationDeleteCommand.ARG_TABLE
        }
        self.assertIn('name', entries)
        self.assertTrue(entries['name']['required'])

    def test_delete_run_main_returns_rc_0(self):
        cmd = IntegrationDeleteCommand(self.session)
        parsed_args = MagicMock()
        parsed_args.name = 'uploads'
        # --yes skips the confirmation prompt, so the delete call is
        # reached without a prompt.
        parsed_args.yes = True
        parsed_globals = MagicMock()
        parsed_globals.region = 'us-east-1'
        parsed_globals.endpoint_url = None
        parsed_globals.output = None
        # Real parsed_globals always carry these; a bare
        # MagicMock would make `query` a truthy Mock.
        parsed_globals.query = None
        parsed_globals.color = 'off'
        with patch(
            'awscli.customizations.amplifygen3.integration.delete.AmplifyApiClient'
        ) as mock_client:
            mock_client.return_value.delete_integration_configuration.return_value = None
            rc = cmd._run_main(parsed_args, parsed_globals)
        self.assertEqual(rc, 0)

    # ------------------------------------------------------------------
    # -n / --name shorthand wiring
    # ------------------------------------------------------------------

    def _parse_args_via_arg_table(self, cmd):
        """Return argparse.Namespace after wiring cmd.arg_table into a
        fresh parser."""
        import argparse

        parser = argparse.ArgumentParser()
        for arg in cmd.arg_table.values():
            arg.add_to_parser(parser)
        return parser

    def test_get_accepts_long_name_flag(self):
        parser = self._parse_args_via_arg_table(
            IntegrationGetCommand(self.session)
        )
        ns = parser.parse_args(['--name', 'uploads'])
        self.assertEqual(ns.name, 'uploads')

    def test_get_accepts_short_name_flag(self):
        parser = self._parse_args_via_arg_table(
            IntegrationGetCommand(self.session)
        )
        ns = parser.parse_args(['-n', 'uploads'])
        self.assertEqual(ns.name, 'uploads')

    def test_delete_accepts_long_name_flag(self):
        parser = self._parse_args_via_arg_table(
            IntegrationDeleteCommand(self.session)
        )
        ns = parser.parse_args(['--name', 'uploads'])
        self.assertEqual(ns.name, 'uploads')

    def test_delete_accepts_short_name_flag(self):
        """-n is the documented shorthand for --name."""
        parser = self._parse_args_via_arg_table(
            IntegrationDeleteCommand(self.session)
        )
        ns = parser.parse_args(['-n', 'uploads'])
        self.assertEqual(ns.name, 'uploads')


class TestIntegrationSubcommandRouting(unittest.TestCase):
    """Routing tests — both `integration` and `integ` resolve to the same
    command class.
    """

    def test_both_keys_resolve_to_amplify_integration_command(self):
        session = MagicMock()
        amplify = AmplifyCommand(session)
        subcommand_table = amplify._build_subcommand_table()
        self.assertIn('integration', subcommand_table)
        self.assertIn('integ', subcommand_table)
        self.assertIsInstance(
            subcommand_table['integration'], AmplifyIntegrationCommand
        )
        self.assertIsInstance(
            subcommand_table['integ'], AmplifyIntegrationCommand
        )

    def test_connect_resolves_to_integration_connect_command(self):
        session = MagicMock()
        cmd = AmplifyIntegrationCommand(session)
        subcommand_table = cmd._build_subcommand_table()
        self.assertIn('connect', subcommand_table)
        self.assertIsInstance(
            subcommand_table['connect'],
            IntegrationConnectCommand,
        )

    def test_disconnect_resolves_to_integration_disconnect_command(self):
        session = MagicMock()
        cmd = AmplifyIntegrationCommand(session)
        subcommand_table = cmd._build_subcommand_table()
        self.assertIn('disconnect', subcommand_table)
        self.assertIsInstance(
            subcommand_table['disconnect'],
            IntegrationDisconnectCommand,
        )

    def test_disconnect_reachable_via_integ_alias(self):
        session = MagicMock()
        amplify = AmplifyCommand(session)
        integ = amplify._build_subcommand_table()['integ']
        sub = integ._build_subcommand_table()
        self.assertIsInstance(
            sub['disconnect'],
            IntegrationDisconnectCommand,
        )


if __name__ == '__main__':
    unittest.main()
