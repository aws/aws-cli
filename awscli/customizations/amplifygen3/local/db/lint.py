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
"""``aws amplifygen3 local db lint`` -- type-check the local schema.

When the ``plpgsql_check`` extension is installed it lints every plpgsql function in the requested schemas;
otherwise it falls back to catalog "smell" checks (tables with no primary key,
foreign keys with no covering index). Row level security checks
(:func:`amplifygen3.backend_core.dbexec_core.security_lint_sql`) always run. ``--level`` sets the minimum severity to
report and ``--fail-on`` makes the command exit non-zero when a finding at or
above that severity is present. The lint SQL, severity ranking, and filtering
live in :mod:`amplifygen3.backend_core.dbexec_core`; the psql execution edge in
:mod:`amplifygen3.local._db`.

The target-agnostic flow (shared with ``aws amplifygen3 db lint``)
lives in :mod:`amplifygen3.backend_core.db_commands_core`; this module is the local edge.
"""

from awscli.customizations.amplifygen3.backend_core import db_commands_core
from awscli.customizations.amplifygen3.local.db._leaf import connect_local
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._runtime import (
    RuntimeHelpMixin,
)

__all__ = ['LocalDbLintCommand']


def cmd_db_lint(args, out):
    """Run the shared ``db lint`` flow against the local stack."""
    db_commands_core.run_lint(args, out, connect_local)


class LocalDbLintCommand(RuntimeHelpMixin, LocalBaseCommand):
    NAME = 'lint'
    DESCRIPTION = (
        'Type-check the local development stack\'s Postgres schema. Uses the '
        'plpgsql_check extension when installed to lint every plpgsql function; '
        'otherwise falls back to catalog smell checks (tables with no primary '
        'key, foreign keys with no covering index). Always runs row level '
        'security checks: RLS disabled on a table, policies on a table with '
        'RLS off, RLS on with no policy, tables and views anon and '
        'authenticated have no grant on, views that bypass RLS, '
        'functions with a mutable '
        'search_path, always-true write policies, and slow policy patterns. '
        'Runs psql in the running stack\'s '
        'container ({runtime} required). Use --level to '
        'set the minimum severity reported and --fail-on to exit non-zero when a '
        'finding at that severity is present (useful in CI).'
    )
    ARG_TABLE = db_commands_core.LINT_ARGS

    def _build_arg_table(self):
        return db_commands_core.allow_repeatable_args(
            super()._build_arg_table()
        )

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_db_lint(parsed_args, out)
