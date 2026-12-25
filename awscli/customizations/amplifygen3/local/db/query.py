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
"""``aws amplifygen3 local db query [sql]`` -- run ad-hoc SQL against the local DB.

Runs SQL (one statement or several) with the ``psql`` in the running local stack's container and
renders its results as a table or, in JSON mode, as rows. Inline SQL
(positional) wins; otherwise ``--file`` is read. The pure result parsing +
rendering lives in :mod:`amplifygen3.backend_core.dbexec_core`; the psql execution edge in
:mod:`amplifygen3.local._db`.

The SQL (inline or ``--file``) is run as a single ``psql -c`` invocation runs
it, whatever its size (see :func:`amplifygen3.backend_core.dbexec_core.psql_sql_args`): its
statements share one session and one implicit transaction. psql prints every
result, which :func:`amplifygen3.backend_core.dbexec_core.parse_results` reads apart; the
table shows every result, and JSON mode the one result set's rows, or with
``--all-results`` every result.

The target-agnostic flow (shared with ``aws amplifygen3 db query``)
lives in :mod:`amplifygen3.backend_core.db_commands_core`; this module is the local edge.
"""

from awscli.customizations.amplifygen3.backend_core import db_commands_core
from awscli.customizations.amplifygen3.local.db._leaf import connect_local
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._runtime import (
    RuntimeHelpMixin,
)

__all__ = ['LocalDbQueryCommand']


def cmd_db_query(args, out):
    """Run the shared ``db query`` flow against the local stack."""
    db_commands_core.run_query(args, out, connect_local)


class LocalDbQueryCommand(RuntimeHelpMixin, LocalBaseCommand):
    NAME = 'query'
    DESCRIPTION = (
        'Run a SQL statement against the local development stack\'s Postgres '
        'database and render the result set. Provide the SQL as a positional '
        'argument or read it from a file with --file. Runs psql in the '
        'running stack\'s container ({runtime} required). Prints a table on '
        'a terminal; with --output or --query, or when the output is piped, '
        'prints the rows in the --output format (JSON by default), filtered '
        'by --query. It logs in as amplify_admin, the login a '
        'deployed backend\'s database uses, so what a deployed backend refuses is '
        'refused here too: creating a schema with a reserved name, creating an '
        'extension not on the allowed list, switching role, and reading the auth '
        'schema beyond the id, name, email, emailVerified and createdAt columns of '
        'auth."user". It can create schemas of its own and extensions on the allowed '
        'list.'
    )
    ARG_TABLE = db_commands_core.QUERY_ARGS

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_db_query(parsed_args, out)
