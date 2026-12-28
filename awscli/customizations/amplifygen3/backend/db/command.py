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
"""``aws amplifygen3 db`` -- direct Postgres access to a cloud backend.

The cloud counterpart of ``aws amplifygen3 local db``, with the same leaves;
each reuses its local leaf's logic through the branch's Postgres relay (see
:mod:`amplifygen3.backend.db._leaf`).
"""

from awscli.customizations.amplifygen3.backend import _db
from awscli.customizations.amplifygen3.backend.db.connect import (
    BackendDbConnectCommand,
)
from awscli.customizations.amplifygen3.backend.db.dump import (
    BackendDbDumpCommand,
)
from awscli.customizations.amplifygen3.backend.db.inspect import (
    BackendDbInspectCommand,
)
from awscli.customizations.amplifygen3.backend.db.lint import (
    BackendDbLintCommand,
)
from awscli.customizations.amplifygen3.backend.db.query import (
    BackendDbQueryCommand,
)
from awscli.customizations.amplifygen3.backend.db.report import (
    BackendDbReportCommand,
)
from awscli.customizations.amplifygen3.backend.db.token import (
    BackendDbTokenCommand,
)
from awscli.customizations.amplifygen3.backend_core.pg_container import (
    RuntimeHelpMixin,
)
from awscli.customizations.amplifygen3.base import AmplifyGroupCommand

__all__ = ['BackendDbCommand']


class BackendDbCommand(RuntimeHelpMixin, AmplifyGroupCommand):
    NAME = 'db'
    DESCRIPTION = (
        "Connect to and inspect a cloud environment's backend database "
        "through the branch's Postgres relay, signed in with an AWS Sign-In "
        'token.\n'
        '\n'
        '- ``aws amplifygen3 db token`` prints the connection details.\n'
        '- ``aws amplifygen3 db connect`` opens an interactive psql shell.\n'
        '- ``aws amplifygen3 db query`` runs a SQL statement and renders '
        'the rows.\n'
        '- ``aws amplifygen3 db lint`` type-checks the schema.\n'
        '- ``aws amplifygen3 db dump`` runs pg_dump.\n'
        '- ``aws amplifygen3 db inspect`` runs one read-only diagnostic.\n'
        '- ``aws amplifygen3 db report`` runs every diagnostic to CSV '
        'files.\n'
        '\n'
        'All but ``aws amplifygen3 db token`` run psql (or pg_dump) in a '
        'container from the local backend image, as the '
        '``aws amplifygen3 local db`` commands do, so they need {runtime} '
        'running and no PostgreSQL client on this machine. To run one '
        'installed here instead, pass --psql (psql '
        f'{_db.MINIMUM_PSQL_VERSION}+) or --pg-dump (pg_dump '
        f'{_db.MINIMUM_PG_DUMP_VERSION}+). For the local stack, use '
        '``aws amplifygen3 local db``.'
    )
    SUBCOMMANDS = [
        {
            'name': 'token',
            'command_class': BackendDbTokenCommand,
            'summary': 'Print a short-lived database connection token.',
        },
        {
            'name': 'connect',
            'command_class': BackendDbConnectCommand,
            'summary': 'Open an interactive psql shell.',
        },
        {
            'name': 'query',
            'command_class': BackendDbQueryCommand,
            'summary': 'Run SQL and render the result set.',
        },
        {
            'name': 'lint',
            'command_class': BackendDbLintCommand,
            'summary': 'Type-check the database schema.',
        },
        {
            'name': 'dump',
            'command_class': BackendDbDumpCommand,
            'summary': 'Run pg_dump against the database.',
        },
        {
            'name': 'inspect',
            'command_class': BackendDbInspectCommand,
            'summary': 'Run one read-only diagnostic.',
        },
        {
            'name': 'report',
            'command_class': BackendDbReportCommand,
            'summary': 'Run every diagnostic to CSV files.',
        },
    ]
