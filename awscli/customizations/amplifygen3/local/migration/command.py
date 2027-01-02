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
"""``aws amplifygen3 local migration`` -- author, apply, and inspect SQL migrations.

Wires the ``create``, ``apply``, and ``list`` leaves under a single
:class:`AmplifyGroupCommand` group nested in the ``local`` group, mirroring the other
Amplify groups. Leaf classes are imported lazily via the ``SUBCOMMANDS`` property
so the module stays cheap to import.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand

__all__ = ['LocalMigrationCommand']


class LocalMigrationCommand(AmplifyGroupCommand):
    NAME = 'migration'
    DESCRIPTION = (
        'Author, apply, and inspect SQL migrations for the local development '
        'stack. ``aws amplifygen3 local migration create`` scaffolds an empty '
        'timestamped migration file under migrations/. '
        '``aws amplifygen3 local migration apply`` runs pending migrations '
        'against the running local stack. '
        '``aws amplifygen3 local migration list`` shows applied vs. pending '
        'migrations. Replay migrations from scratch with '
        '``aws amplifygen3 local reset``.'
    )

    @property
    def SUBCOMMANDS(self):
        from awscli.customizations.amplifygen3.local.migration.apply import (
            LocalApplyCommand,
        )
        from awscli.customizations.amplifygen3.local.migration.create import (
            MigrationCreateCommand,
        )
        from awscli.customizations.amplifygen3.local.migration.list import (
            MigrationListCommand,
        )

        return [
            {
                'name': 'create',
                'command_class': MigrationCreateCommand,
                'summary': 'Create a timestamped migration file with a commented example.',
            },
            {
                'name': 'apply',
                'command_class': LocalApplyCommand,
                'summary': 'Apply pending migrations to the local stack.',
            },
            {
                'name': 'list',
                'command_class': MigrationListCommand,
                'summary': 'Show applied and pending migrations.',
            },
        ]

    def _run_main(self, parsed_args, parsed_globals):
        # Reached only when no subcommand was supplied (e.g. bare
        # ``aws amplifygen3 local migration``); emit a usage error rather than a
        # traceback, matching the other Amplify groups (see cache/command.py).
        if parsed_args.subcommand is None:
            self._raise_usage_error()
