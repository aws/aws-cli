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
"""``aws amplifygen3 local db connect`` -- open an interactive psql shell.

Opens the shell with the ``psql`` in the running local stack's container
(the route every other local DB command uses -- no host psql required). The
interactive session lives in :func:`amplifygen3.local._db.psql_interactive`; this leaf is only the
preflight + exit-code plumbing.

Interactive-only: with the Output engine in json_mode (``--output`` / ``--query``)
or with stdout not a terminal there is no shell to attach, so it errors and
points at ``db query`` to run SQL and ``db token --output json`` for scriptable
connection info.

The target-agnostic flow (shared with ``aws amplifygen3 db connect``)
lives in :mod:`amplifygen3.db_commands_core`; this module is the local edge.
"""

from awscli.customizations.amplifygen3 import db_commands_core
from awscli.customizations.amplifygen3.local.db._leaf import connect_local
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._runtime import (
    RuntimeHelpMixin,
)

__all__ = ['LocalDbConnectCommand']


def cmd_db_connect(args, out):
    """Run the shared ``db connect`` flow against the local stack."""
    return db_commands_core.run_connect(args, out, connect_local)


class LocalDbConnectCommand(RuntimeHelpMixin, LocalBaseCommand):
    NAME = 'connect'
    DESCRIPTION = (
        'Open an interactive psql shell against the local development stack\'s '
        'Postgres database. Runs psql in the stack\'s {runtime} container '
        '({runtime} required; no host psql needed) and inherits your terminal, so '
        'you get a real psql prompt. Requires the stack running. Interactive '
        'only -- to run SQL from a script use '
        '``aws amplifygen3 local db query``, and for scriptable connection '
        'info ``aws amplifygen3 local db token``. '
        'It logs in as amplify_admin, the login a deployed backend\'s '
        'database uses, so what a deployed backend refuses is refused here too: '
        'creating a schema with a reserved name, creating an extension not on the '
        'allowed list, switching role, and reading the auth schema beyond the id, '
        'name, email, emailVerified and createdAt columns of auth."user". It can '
        'create schemas of its own and extensions on the allowed list.'
    )
    ARG_TABLE = db_commands_core.CONNECT_ARGS

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        # psql's own exit status becomes this command's exit status; a clean
        # interactive quit is 0, and anything else is the customer's session.
        return db_commands_core.psql_session_exit(
            cmd_db_connect(parsed_args, out) or 0
        )
