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
"""``aws amplifygen3 backend seed`` -- run seed (data) SQL against a cloud backend.

Seeds are data, not schema history: they are NOT recorded in the
applied-migrations ledger and are re-runnable. Reads ``seed.sql`` from the current directory by default (override
with ``--file``).

The SQL runs as the branch's admin role, through the branch's Postgres relay
with an AWS Sign-In token (see :mod:`amplifygen3.backend._db`
``open_login``): public schema, RLS enforced, not service_role. The whole
file runs in one transaction.

Shared with ``aws amplifygen3 local backend seed``: the seed file is located and read
by :mod:`amplifygen3.backend_core.seed_core`. Only the execution edge differs: local POSTs to the runtime's ``/mgmt/seed``; cloud runs psql over
that connection. The backend branch is resolved like the key commands
(:mod:`amplifygen3.backend.utils`).
"""

import sys

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.backend_core import (
    dbexec_core,
    seed_core,
)
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.backend import _db
from awscli.customizations.amplifygen3.backend.db._leaf import (
    AmplifyOutput,
    PSQL_ARG_HELP,
    PSQL_NOTE,
    aws_signin_argument,
)
from awscli.customizations.amplifygen3.backend.db.relay import ensure_signed_in
from awscli.customizations.amplifygen3.backend.utils import (
    build_target_arg_table,
    resolve_target_arn,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ConfigError,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.backend_core.pg_container import (
    RuntimeHelpMixin,
)
from awscli.customizations.amplifygen3.var.utils import resolve_target_env


__all__ = ['BackendSeedCommand']


def _read_seed_sql(file_arg):
    """Return ``(path, sql)`` for the seed file; raise ConfigError if unreadable."""
    seed_path = seed_core.resolve_seed_path(file_arg)
    try:
        return seed_path, seed_core.read_seed_file(seed_path)
    except FileNotFoundError:
        raise ConfigError(
            f'No seed file found at {seed_path.name}.',
            hint=(
                f'Create a {seed_core.DEFAULT_SEED_FILE} with INSERT '
                f'statements, or pass --file.'
            ),
        )
    except OSError as e:
        raise ConfigError(f'Failed to read seed file: {e}')


class BackendSeedCommand(RuntimeHelpMixin, AmplifyBaseCommand):
    NAME = 'seed'
    DESCRIPTION = (
        'Run seed (data) SQL against the backend database of a cloud '
        'environment. Seeds are data, not schema history: they are not '
        'recorded in the migration history and are re-runnable. Reads '
        'seed.sql from the current directory by default (override with '
        '--file) and runs '
        'the whole file in one transaction, connecting through the '
        'branch\'s Postgres relay with an AWS Sign-In token as the '
        'password.' + PSQL_NOTE + ' To seed '
        'the local stack, use ``aws amplifygen3 local backend seed``.'
    )

    def _build_arg_table(self):
        arg_table = build_target_arg_table(
            'Environment whose backend to seed. Defaults to preview. '
            'Shorthand: -e.'
        )
        arg_table['file'] = CustomArgument(
            name='file',
            required=False,
            help_text=(
                'Seed SQL file to apply, relative to the current '
                'directory. Defaults to seed.sql.'
            ),
        )
        arg_table['psql'] = CustomArgument(
            name='psql',
            required=False,
            help_text=PSQL_ARG_HELP,
        )
        arg_table['aws-signin'] = aws_signin_argument()
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        env_name = resolve_target_env(parsed_args)
        seed_path, sql = _read_seed_sql(parsed_args.file)
        structured = wants_structured_output(parsed_globals)
        data = {'file': seed_path.name}

        if not sql.strip():
            if structured:
                self._display_structured(
                    {**data, 'applied': False},
                    parsed_globals,
                )
            else:
                sys.stdout.write(
                    f'{seed_path.name} is empty; nothing to seed\n'
                )
            return 0

        out = AmplifyOutput(
            parsed_globals,
            lambda d: self._display_structured(d, parsed_globals),
        )
        # Every check that needs no image comes before psql, whose image may
        # need a pull (minutes on a cold machine) and which fails with Docker
        # down: a file command psql in the container cannot run, the target
        # and its relay connection. The token is minted last, so an image pull
        # ends before the token's lifetime starts.
        _db.refuse_host_file_command(parsed_args.psql, sql, out)
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
        )
        arn, app_name = resolve_target_arn(api, parsed_args, env_name)
        if app_name is None:
            target = arn
        else:
            target = f"environment '{env_name}' of app '{app_name}'"
            data.update({'app': app_name, 'environment': env_name})
        relay = _db.relay_target(api, arn)
        psql = _db.resolve_psql(
            parsed_args.psql, session=self._session, out=out
        )
        conn = _db.attach_token(
            relay,
            arn,
            lambda: ensure_signed_in(self._session, False, parsed_globals),
        )
        try:
            _db.run_sql(
                psql,
                conn,
                sql,
                psql_args=['--single-transaction'],
                user_sql=True,
            )
        except AmplifyError as e:
            if not dbexec_core.is_login_refusal(str(e)):
                raise
            raise AmplifyError(
                str(e),
                hint=_db.login_refused_hint(arn),
            ) from e

        if structured:
            self._display_structured(
                {**data, 'applied': True, 'branchArn': arn},
                parsed_globals,
            )
        else:
            sys.stdout.write(
                f"{CHECK_MARK} Applied {seed_path.name} to {target}\n"
            )
        return 0
