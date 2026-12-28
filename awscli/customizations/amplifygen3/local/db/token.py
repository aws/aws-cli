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
"""``aws amplifygen3 local db token`` -- print the local DB connection string.

The cloud ``db token`` mints a short-lived AWS Sign-In token for a *cloud*
branch database's Postgres relay, over TLS ``verify-full``. The local dev stack has no cloud service and
no IAM: it is a throwaway single-user Postgres in a Docker container, reachable
on a loopback-published port with the STATIC password ``run`` generated in
``.secrets/db_password``. So this leaf prints a static local connection string
(a psql command on a terminal, the connection record under ``--output``/
``--query`` or a pipe) rather than minting a token -- there is nothing to mint
and nothing that expires.

The login is the one a deployed app connects as, ``amplify_admin``, as for every
local ``db`` leaf: the running stack's gateway hands it out
(``local/db/_leaf.py`` ``admin_connection``), so the stack must be running.
Unlike the other leaves it runs no client, so it needs no Docker.

The password is percent-encoded into the URI (it can contain URL-reserved
characters) and, in the ``psql`` next-step hint, forwarded via ``PGPASSWORD``
rather than placed on the argv. It never appears in an error.

The target-agnostic flow (shared with ``aws amplifygen3 db token``)
lives in :mod:`amplifygen3.backend_core.db_commands_core`; this module is the local edge.
"""

import shlex

from awscli.customizations.amplifygen3.backend_core import db_commands_core
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._config import load_config
from awscli.customizations.amplifygen3.local._runtime import RuntimeHelpMixin
from awscli.customizations.amplifygen3.local.db._leaf import admin_connection

__all__ = ['LocalDbTokenCommand']


def cmd_db_token(args, out):
    """Print amplify_admin's connection to the running stack."""
    parts, password = admin_connection(out, load_config())
    # psql (default): a copy-pasteable psql invocation with the password in
    # PGPASSWORD rather than on the argv. shlex.quote so a password with shell
    # metacharacters ("/$`\\ etc.) pastes back as the exact value.
    db_commands_core.render_connection(
        out,
        {
            **parts,
            "password": password,
            "uri": db_commands_core.connection_uri(parts, password),
        },
        title="Local database connection",
        env_prefix=f"PGPASSWORD={shlex.quote(password)} ",
    )


class LocalDbTokenCommand(RuntimeHelpMixin, LocalBaseCommand):
    NAME = 'token'
    DESCRIPTION = (
        'Print the connection string for the local development stack\'s '
        'Postgres database so you can connect with your own psql or GUI client. '
        'It logs in as amplify_admin, the login a deployed app uses, which the '
        'running stack hands out, so the stack must be running. Unlike a cloud '
        'backend, the local stack uses a static password (generated in '
        '.secrets/db_password), so there is no short-lived token to mint and '
        'nothing expires. On a terminal it prints a ready-to-run psql '
        'command; with --output or --query, or when the output is piped, the '
        'connection record (--output text --query data.uri prints the '
        'connection URL alone). It runs no client, so it does not need '
        '{runtime}.'
    )

    def _run(self, parsed_args, parsed_globals, out):
        cmd_db_token(parsed_args, out)
