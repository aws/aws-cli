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
"""``aws amplifygen3 local db dump`` -- pg_dump the local stack's database.

Runs ``pg_dump`` in the running local stack's container and writes the dump to
``--output-file`` (else stdout). Schema scoping: with ``--schema`` the named
schemas are honored verbatim; without it, the backend's own internal schemas
are excluded so an unrestricted dump captures the
user's own data. Every dump leaves out what only the backend's own roles can
restore (:func:`amplifygen3.backend_core.dbexec_core.drop_backend_entries`). The pg_dump
argument construction lives in
:mod:`amplifygen3.backend_core.dbexec_core`; the container execution edge in
:mod:`amplifygen3.local._db`.

The target-agnostic flow (shared with ``aws amplifygen3 db dump``)
lives in :mod:`amplifygen3.backend_core.db_commands_core`; this module is the local edge.
"""

from awscli.customizations.amplifygen3.backend_core import db_commands_core
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._runtime import (
    RuntimeHelpMixin,
)
from awscli.customizations.amplifygen3.local.db._leaf import connect_local

__all__ = ['LocalDbDumpCommand']


def cmd_db_dump(args, out):
    """Run the shared ``db dump`` flow against the local stack."""
    db_commands_core.run_dump(args, out, connect_local)


class LocalDbDumpCommand(RuntimeHelpMixin, LocalBaseCommand):
    NAME = 'dump'
    DESCRIPTION = (
        'Run pg_dump against the local development stack\'s Postgres database. '
        'Writes the dump to --output-file or prints it to stdout. With --schema the '
        'named schemas are dumped verbatim; without it, the schemas the backend '
        'manages itself (auth, the one recording applied migrations, and '
        'storage and realtime, which it reserves) are excluded so the dump '
        'captures your own data. So that your own login can restore it, the '
        'dump leaves out the backend\'s event triggers, its roles\' default '
        'privileges and the comments on its extensions, and creates the '
        'extensions schema only when it is missing. Runs '
        'pg_dump in the running stack\'s container '
        '({runtime} required).'
    )
    ARG_TABLE = db_commands_core.DUMP_ARGS

    def _build_arg_table(self):
        return db_commands_core.allow_repeatable_args(
            super()._build_arg_table()
        )

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_db_dump(parsed_args, out)
