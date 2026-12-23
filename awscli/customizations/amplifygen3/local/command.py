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
"""``aws amplifygen3 local`` -- local development stack subcommand group.

Wires the local (no-endpoint) leaf commands (``init``, ``run``, ``migration``,
``backend seed``, ``reset``, ``gen-types``, ``stop``, ``status``, ``logs``, ``destroy``)
under a single :class:`AmplifyGroupCommand` group, mirroring the other Amplify groups.
Leaf classes are imported lazily via the ``SUBCOMMANDS`` property so the module
stays cheap to import. Project scaffolding lives in the ``aws amplifygen3 local
init`` command; for an app that has ``amplify.jsonc``, ``run`` also recreates a
missing ``amplify.local.json``.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.local._runtime import RuntimeHelpMixin

__all__ = ['LocalCommand']


class LocalCommand(RuntimeHelpMixin, AmplifyGroupCommand):
    NAME = 'local'
    DESCRIPTION = (
        'Run and manage an Amplify app on a local development stack -- a single '
        'all-in-one {runtime} container (gateway, Postgres, auth) plus a Mailpit '
        'mail-catcher, requiring no cloud endpoint.\n'
        '\n'
        '- ``aws amplifygen3 local init`` sets up an app.\n'
        '- ``aws amplifygen3 local run`` boots the stack.\n'
        '- ``aws amplifygen3 local migration`` creates, applies and lists '
        'migrations.\n'
        '- ``aws amplifygen3 local backend`` adds a backend, seeds it and '
        'manages its users.\n'
        '- ``aws amplifygen3 local db`` and ``aws amplifygen3 local gen-types`` '
        'work with the database.\n'
        '- ``aws amplifygen3 local reset`` drops all local data and replays '
        'the migrations.\n'
        '- ``aws amplifygen3 local status`` and ``aws amplifygen3 local logs`` '
        'observe the stack.\n'
        '- ``aws amplifygen3 local stop`` and '
        '``aws amplifygen3 local destroy`` shut it down.'
    )

    @property
    def SUBCOMMANDS(self):
        from awscli.customizations.amplifygen3.local.backend import (
            LocalBackendCommand,
        )
        from awscli.customizations.amplifygen3.local.db.command import (
            LocalDbCommand,
        )
        from awscli.customizations.amplifygen3.local.destroy import (
            LocalDestroyCommand,
        )
        from awscli.customizations.amplifygen3.local.gen_types import (
            LocalGenTypesCommand,
        )
        from awscli.customizations.amplifygen3.local.init import (
            LocalInitCommand,
        )
        from awscli.customizations.amplifygen3.local.logs import (
            LocalLogsCommand,
        )
        from awscli.customizations.amplifygen3.local.migration.command import (
            LocalMigrationCommand,
        )
        from awscli.customizations.amplifygen3.local.reset import (
            LocalResetCommand,
        )
        from awscli.customizations.amplifygen3.local.run import LocalRunCommand
        from awscli.customizations.amplifygen3.local.status import (
            LocalStatusCommand,
        )
        from awscli.customizations.amplifygen3.local.stop import (
            LocalStopCommand,
        )

        return [
            {
                'name': 'init',
                'command_class': LocalInitCommand,
                'summary': 'Set up a new app in this directory, with no cloud '
                'calls.',
            },
            {
                'name': 'run',
                'command_class': LocalRunCommand,
                'summary': 'Start the app and its local backend.',
            },
            {
                'name': 'migration',
                'command_class': LocalMigrationCommand,
                'summary': 'Create, apply and list SQL migrations.',
            },
            {
                'name': 'backend',
                'command_class': LocalBackendCommand,
                'summary': 'Add a backend, seed it, and manage its sign-in '
                'users.',
            },
            {
                'name': 'reset',
                'command_class': LocalResetCommand,
                'summary': 'Drop all local data and replay the migrations.',
            },
            {
                'name': 'gen-types',
                'command_class': LocalGenTypesCommand,
                'summary': 'Emit TypeScript types from the local schema.',
            },
            {
                'name': 'db',
                'command_class': LocalDbCommand,
                'summary': 'Connect to and inspect the local database.',
            },
            {
                'name': 'stop',
                'command_class': LocalStopCommand,
                'summary': 'Stop the local stack and keep its data.',
            },
            {
                'name': 'status',
                'command_class': LocalStatusCommand,
                'summary': 'Show the local app and stack state.',
            },
            {
                'name': 'logs',
                'command_class': LocalLogsCommand,
                'summary': "Show the local backend's logs.",
            },
            {
                'name': 'destroy',
                'command_class': LocalDestroyCommand,
                'summary': 'Stop the stack and delete all local data.',
            },
        ]

    def _run_main(self, parsed_args, parsed_globals):
        # Reached only when no subcommand was supplied (e.g. bare
        # ``aws amplifygen3 local``); emit a usage error rather than a
        # traceback, matching the other Amplify groups (see migration/command.py).
        if parsed_args.subcommand is None:
            self._raise_usage_error()
