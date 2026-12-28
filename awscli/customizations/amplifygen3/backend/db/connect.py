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
"""``aws amplifygen3 db connect`` -- cloud ``db connect``.

Connects through the branch's Postgres relay, signed in with an AWS Sign-In
token (:mod:`amplifygen3.backend.db.relay`). It takes its arguments from the
``backend db`` leaf base (:mod:`amplifygen3.backend.db._leaf`) but runs psql
itself rather than through the shared leaf flow, since the relay flow also
prints or saves the connection.
"""

from awscli.customizations.amplifygen3.backend import psql_signin
from awscli.customizations.amplifygen3.backend.db._leaf import (
    PSQL_NOTE,
    TARGET_NOTE,
    BackendDbLeaf,
)
from awscli.customizations.amplifygen3.backend.db.relay import (
    RelayConnectMixin,
    add_relay_args,
)
from awscli.customizations.amplifygen3.backend_core import db_commands_core
from awscli.customizations.amplifygen3.exceptions import ValidationError

__all__ = ['BackendDbConnectCommand']


class BackendDbConnectCommand(RelayConnectMixin, BackendDbLeaf):
    NAME = 'connect'
    DESCRIPTION = (
        'Open an interactive psql shell against the backend database. '
        + TARGET_NOTE
        + ' The relay checks amplifygen3:Connect on the branch. '
        'A missing or expired AWS sign-in fails when connect looks up the '
        'branch: run ``aws login`` (``aws sso login`` for a profile that '
        'signs in through IAM Identity Center), then retry.'
        + PSQL_NOTE
        + ' Nothing on this machine is mounted '
        'into the container, so file commands (\\\\i, \\\\o, \\\\copy with '
        'a file) '
        'and ~/.psqlrc act inside it; pass --psql to use a psql here for '
        'them. --print and --service NAME show or save the connection '
        'instead, and --print --format duckdb shows a DuckDB command that '
        'attaches the branch READ_ONLY on DuckDB\'s side. '
        'To run SQL from a script use ``aws amplifygen3 db query``, '
        'and for scriptable connection info ``aws amplifygen3 db token``.'
    )
    ARGS = db_commands_core.CONNECT_ARGS

    def _build_arg_table(self):
        return add_relay_args(super()._build_arg_table())

    def _execute(self, parsed_args, parsed_globals):
        # Only duckdb: connect itself runs psql, so --format psql changes
        # nothing.
        if parsed_args.format == 'duckdb' and not parsed_args.print:
            raise ValidationError(
                '--format duckdb applies only to --print.',
                hint='Add --print to show the duckdb command; connect itself '
                'runs psql.',
            )
        if parsed_args.print and parsed_args.service is not None:
            raise ValidationError(
                '--print and --service cannot be used together.',
                hint='Use --print to show the command, or --service NAME '
                'to save the connection.',
            )
        if parsed_args.service is not None:
            psql_signin.check_service_name(parsed_args.service)
        return self._relay_connect(parsed_args, parsed_globals)
