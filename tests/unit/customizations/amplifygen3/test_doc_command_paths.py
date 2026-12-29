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
"""Command paths match the Amplifygen3 Combined CLI doc.

The doc names the cloud database and migration groups at the top level
(``db token``, ``migration list``), pairs ``backend seed`` with
``local backend seed`` and puts sampling-rate edits at ``logs edit``. These pin each path to the class that
implements it; ``backend db`` / ``backend migration`` are gone.
"""

import unittest

from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand
from awscli.customizations.amplifygen3.backend.command import BackendCommand
from awscli.customizations.amplifygen3.backend.db.command import (
    BackendDbCommand,
)
from awscli.customizations.amplifygen3.backend.migration import (
    BackendMigrationCommand,
)
from awscli.customizations.amplifygen3.local.backend import (
    LocalBackendCommand,
)
from awscli.customizations.amplifygen3.local.command import LocalCommand
from awscli.customizations.amplifygen3.local.seed import LocalSeedCommand
from awscli.customizations.amplifygen3.logs.logs import (
    LogsCommand,
)
from awscli.customizations.amplifygen3.logs.logs import (
    _get_subcommands as logs_subcommands,
)
from awscli.customizations.amplifygen3.logs_config.edit import (
    LogsConfigEditCommand,
)


def _table(entries):
    return {e['name']: e['command_class'] for e in entries}


class TestDocCommandPaths(unittest.TestCase):
    def test_db_is_top_level(self):
        self.assertIs(
            _table(AmplifyCommand.SUBCOMMANDS)['db'], BackendDbCommand
        )
        self.assertNotIn('db', AmplifyCommand(None).subcommand_aliases)

    def test_migration_is_top_level(self):
        self.assertIs(
            _table(AmplifyCommand.SUBCOMMANDS)['migration'],
            BackendMigrationCommand,
        )

    def test_backend_db_and_migration_removed(self):
        table = _table(BackendCommand.SUBCOMMANDS)
        self.assertNotIn('db', table)
        self.assertNotIn('migration', table)

    def test_local_backend_seed(self):
        self.assertIs(
            _table(LocalCommand(None).SUBCOMMANDS)['backend'],
            LocalBackendCommand,
        )
        self.assertIs(
            _table(LocalBackendCommand.SUBCOMMANDS)['seed'], LocalSeedCommand
        )

    def test_local_seed_removed(self):
        self.assertNotIn('seed', _table(LocalCommand(None).SUBCOMMANDS))

    def test_logs_edit(self):
        self.assertIs(
            _table(logs_subcommands())['edit'], LogsConfigEditCommand
        )

    def test_logs_edit_is_not_routed_to_default_get(self):
        cmd = LogsCommand(None)
        self.assertFalse(
            cmd._should_use_default_subcommand(['edit', '-e', 'x'])
        )
        self.assertTrue(cmd._should_use_default_subcommand(['-e', 'x']))
