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
"""Tests for access-control group wiring + registration."""

import importlib
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.access_control.command import (
    AccessControlCommand,
)
from awscli.customizations.amplifygen3.access_control.disable import (
    DisableCommand,
)
from awscli.customizations.amplifygen3.access_control.edit import EditCommand
from awscli.customizations.amplifygen3.access_control.enable import (
    EnableCommand,
)
from awscli.customizations.amplifygen3.access_control.get import GetCommand
from awscli.customizations.amplifygen3.access_control.list import ListCommand
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand


class TestGroupSubcommands(unittest.TestCase):
    def test_subcommand_order(self):
        names = [s['name'] for s in AccessControlCommand.SUBCOMMANDS]
        self.assertEqual(names, ['enable', 'disable', 'edit', 'get', 'list'])

    def test_exposes_edit_not_update(self):
        names = [s['name'] for s in AccessControlCommand.SUBCOMMANDS]
        self.assertIn('edit', names)
        self.assertNotIn('update', names)

    def test_subcommand_classes(self):
        mapping = {
            s['name']: s['command_class']
            for s in AccessControlCommand.SUBCOMMANDS
        }
        self.assertIs(mapping['enable'], EnableCommand)
        self.assertIs(mapping['disable'], DisableCommand)
        self.assertIs(mapping['edit'], EditCommand)
        self.assertIs(mapping['get'], GetCommand)
        self.assertIs(mapping['list'], ListCommand)

    def test_group_name(self):
        self.assertEqual(AccessControlCommand.NAME, 'access-control')

    def test_description_has_no_identity_provider_pointer(self):
        description = AccessControlCommand.DESCRIPTION
        self.assertNotIn('identity-provider', description)
        self.assertIn('edit', description)

    def test_run_main_with_no_subcommand_displays_help(self):
        """A bare group invocation shows help, not a usage error."""
        cmd = AccessControlCommand(None)
        parsed_args = MagicMock()
        parsed_args.subcommand = None
        parsed_globals = MagicMock()
        with patch.object(cmd, '_display_help') as mock_help:
            rc = cmd._run_main(parsed_args, parsed_globals)
        self.assertEqual(rc, 0)
        mock_help.assert_called_once_with(parsed_args, parsed_globals)


class TestAmplifyRegistration(unittest.TestCase):
    def test_access_control_and_ac_registered(self):
        mapping = {
            s['name']: s['command_class'] for s in AmplifyCommand.SUBCOMMANDS
        }
        self.assertIn('access-control', mapping)
        self.assertIn('ac', mapping)
        self.assertIs(mapping['access-control'], AccessControlCommand)
        self.assertIs(mapping['ac'], AccessControlCommand)


class TestIdentityProviderEntityRemoved(unittest.TestCase):
    """The standalone identity-provider entity is gone after the lift."""

    def test_no_identity_provider_or_idp_in_amplify_subcommands(self):
        names = [s['name'] for s in AmplifyCommand.SUBCOMMANDS]
        self.assertNotIn('identity-provider', names)
        self.assertNotIn('idp', names)

    def test_access_control_exposes_edit_not_update(self):
        names = [s['name'] for s in AccessControlCommand.SUBCOMMANDS]
        self.assertIn('edit', names)
        self.assertNotIn('update', names)

    def test_identity_provider_package_import_fails(self):
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module(
                'awscli.customizations.amplifygen3.identity_provider'
            )
