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
"""``aws amplifygen3 local db inspect <name>`` -- one read-only diagnostic.

Runs one of the
fixed, read-only diagnostic queries (pg_stat_*, pg_locks, pg_class, ...) against
the running local stack with ``psql --csv`` in its container and renders
the rows as a table or, in JSON mode, as rows. The diagnostic catalog (the SQL and its
ordering) lives in :mod:`amplifygen3.backend_core.dbexec_core` so a future cloud leaf can
reuse it verbatim; the psql execution edge is :mod:`amplifygen3.local._db`.

The target-agnostic flow (shared with ``aws amplifygen3 db inspect``)
lives in :mod:`amplifygen3.backend_core.db_commands_core`; this module is the local edge.
"""

from awscli.customizations.amplifygen3.backend_core import db_commands_core
from awscli.customizations.amplifygen3.local.db._leaf import connect_local
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._runtime import (
    RuntimeHelpMixin,
)

__all__ = ['LocalDbInspectCommand']


def cmd_db_inspect(args, out):
    """Run the shared ``db inspect`` flow against the local stack."""
    db_commands_core.run_inspect(args, out, connect_local)


class LocalDbInspectCommand(RuntimeHelpMixin, LocalBaseCommand):
    NAME = 'inspect'
    DESCRIPTION = (
        'Run one read-only Postgres diagnostic against the local development '
        'stack and render its rows. Choose the diagnostic with the positional '
        'name (db-stats, bloat, blocking, calls, index-stats, locks, '
        'long-running-queries, outliers, replication-slots, role-stats, '
        'table-stats, vacuum-stats, traffic-profile). Runs psql in the '
        'running stack\'s container ({runtime} required). Some '
        'diagnostics (calls, outliers) require the pg_stat_statements '
        'extension. Use ``aws amplifygen3 local db report`` to run every '
        'diagnostic at once.'
    )
    ARG_TABLE = db_commands_core.INSPECT_ARGS

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        # ``name`` is a required positional, but argparse rejects
        # ``required`` on a positional, so flag it for the docs to show
        # [required] like other commands' required arguments.
        arg_table['name']._DOCUMENT_AS_REQUIRED = True
        return arg_table

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_db_inspect(parsed_args, out)
