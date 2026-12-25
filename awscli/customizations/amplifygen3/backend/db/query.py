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
"""``aws amplifygen3 db query`` -- cloud ``db query``.

Runs the shared ``db query`` flow (:mod:`amplifygen3.backend_core.db_commands_core`) over
the cloud edges in :mod:`amplifygen3.backend.db._leaf`; only the description,
the prompt for SQL left out on a terminal, and the refusal of a file command
psql in the container cannot run
(:func:`amplifygen3.backend._db.refuse_host_file_command`, checked before the
image pull and the login) are leaf-specific.
"""

import functools
import sys

from awscli.customizations.amplifygen3.backend import _db
from awscli.customizations.amplifygen3.backend.db._leaf import (
    PSQL_NOTE,
    TARGET_NOTE,
    BackendDbLeaf,
)
from awscli.customizations.amplifygen3.backend_core import db_commands_core
from awscli.customizations.amplifygen3.prompts import (
    is_headless,
    prompt_for_required_option,
)

__all__ = ['BackendDbQueryCommand']


class BackendDbQueryCommand(BackendDbLeaf):
    NAME = 'query'
    DESCRIPTION = (
        'Run a SQL statement against the backend database and render the '
        'result set. Provide the SQL as a positional argument or read it '
        'from a file with --file. Prints a table; with --output or --query, '
        'prints the rows in the --output format (JSON by default), filtered '
        'by --query. '
        + TARGET_NOTE
        + PSQL_NOTE
        + ' Nothing on this machine is mounted '
        'into the container, so a \\\\copy, \\\\i, \\\\o or \\\\g naming a '
        'file is '
        'refused: read a file through COPY table_name FROM STDIN (or \\\\copy '
        'table_name from stdin) and a redirect, or pass --psql. Standard '
        'input reaches psql only for SQL that can read it: SQL that names '
        'stdin (COPY ... FROM STDIN) or a psql meta-command such as '
        '\\\\copy. Other SQL leaves it unread, so a script fed by a heredoc '
        'or a shell loop keeps its remaining lines. '
        'With neither SQL nor --file, the command prompts for '
        'the SQL when standard input is a terminal and CI is not set.'
    )
    ARGS = db_commands_core.QUERY_ARGS

    def _run(self, parsed_args, out, connect):
        if _no_sql_given(parsed_args) and _can_prompt_for_sql():
            parsed_args.sql = prompt_for_required_option(
                'SQL',
                'the SQL to run',
                example='select now()',
            )
        db_commands_core.run_query(
            parsed_args,
            out,
            connect,
            refuse_sql=functools.partial(
                _db.refuse_host_file_command,
                parsed_args.psql,
            ),
        )


def _no_sql_given(parsed_args):
    sql = getattr(parsed_args, 'sql', None)
    return not (sql and sql.strip()) and not getattr(parsed_args, 'file', None)


def _can_prompt_for_sql():
    """Whether a left-out SQL is asked for: on a terminal, outside CI.

    Unlike the other prompts, never on piped standard input: the prompt
    reads one line, and SQL piped in (``db query < file.sql``) would run
    only its first. Without the prompt the flow refuses the missing SQL,
    naming --file.
    """
    return not is_headless() and sys.stdin.isatty()
