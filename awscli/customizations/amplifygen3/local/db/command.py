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
"""``aws amplifygen3 local db`` -- direct Postgres access & diagnostics group.

Wires the ``token``, ``connect``, ``query``, ``lint``, ``dump``, ``inspect``,
and ``report`` leaves under a single :class:`AmplifyGroupCommand` group nested in the
``local`` group, mirroring ``local migration``. Leaf classes are imported lazily
via the ``SUBCOMMANDS`` property so the module stays cheap to import.

These are diagnostics against the running LOCAL stack's Postgres: all but
``token`` run ``psql``/``pg_dump`` in the running stack's container (the
local edge lives in :mod:`amplifygen3.local._db`; the endpoint-agnostic SQL/dump/
render half in :mod:`amplifygen3.backend_core.dbexec_core`).
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.local._runtime import RuntimeHelpMixin

__all__ = ['LocalDbCommand']


class LocalDbCommand(RuntimeHelpMixin, AmplifyGroupCommand):
    NAME = 'db'
    DESCRIPTION = (
        'Connect to and inspect the local development stack\'s Postgres '
        'database.\n'
        '\n'
        '- ``aws amplifygen3 local db token`` prints the connection string '
        '(with password) for your own psql/GUI client.\n'
        '- ``aws amplifygen3 local db connect`` opens an interactive psql '
        'shell.\n'
        '- ``aws amplifygen3 local db query`` runs a SQL statement and renders '
        'the rows.\n'
        '- ``aws amplifygen3 local db lint`` type-checks the schema\'s plpgsql '
        'functions (falling back to catalog smell checks).\n'
        '- ``aws amplifygen3 local db dump`` runs pg_dump.\n'
        '- ``aws amplifygen3 local db inspect`` runs one read-only diagnostic, '
        'such as pg_stat_*, locks or bloat.\n'
        '- ``aws amplifygen3 local db report`` runs every diagnostic and '
        'writes one CSV per command.\n'
        '\n'
        'All but ``aws amplifygen3 local db token`` require the stack running '
        'and '
        '{runtime} installed (the psql/pg_dump client runs in the stack\'s '
        'container). These commands are local-only.'
    )

    @property
    def SUBCOMMANDS(self):
        from awscli.customizations.amplifygen3.local.db.connect import (
            LocalDbConnectCommand,
        )
        from awscli.customizations.amplifygen3.local.db.dump import (
            LocalDbDumpCommand,
        )
        from awscli.customizations.amplifygen3.local.db.inspect import (
            LocalDbInspectCommand,
        )
        from awscli.customizations.amplifygen3.local.db.lint import (
            LocalDbLintCommand,
        )
        from awscli.customizations.amplifygen3.local.db.query import (
            LocalDbQueryCommand,
        )
        from awscli.customizations.amplifygen3.local.db.report import (
            LocalDbReportCommand,
        )
        from awscli.customizations.amplifygen3.local.db.token import (
            LocalDbTokenCommand,
        )

        return [
            {
                'name': 'token',
                'command_class': LocalDbTokenCommand,
                'summary': 'Print the connection string for the local '
                'database.',
            },
            {
                'name': 'connect',
                'command_class': LocalDbConnectCommand,
                'summary': 'Open psql on the local database.',
            },
            {
                'name': 'query',
                'command_class': LocalDbQueryCommand,
                'summary': 'Run a SQL statement and show the result.',
            },
            {
                'name': 'lint',
                'command_class': LocalDbLintCommand,
                'summary': 'Type-check the schema and run security checks.',
            },
            {
                'name': 'dump',
                'command_class': LocalDbDumpCommand,
                'summary': 'Run pg_dump against the local database.',
            },
            {
                'name': 'inspect',
                'command_class': LocalDbInspectCommand,
                'summary': 'Run one read-only diagnostic.',
            },
            {
                'name': 'report',
                'command_class': LocalDbReportCommand,
                'summary': 'Run every diagnostic and write one CSV file each.',
            },
        ]

    def _run_main(self, parsed_args, parsed_globals):
        # Reached only when no subcommand was supplied (e.g. bare
        # ``aws amplifygen3 local db``); emit a usage error rather than a
        # traceback, matching the other Amplify groups (see migration/command.py).
        if parsed_args.subcommand is None:
            self._raise_usage_error()
