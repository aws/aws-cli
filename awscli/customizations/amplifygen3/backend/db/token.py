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
"""``aws amplifygen3 db token`` -- cloud ``db token``.

Mints a token through the cloud edge in :mod:`amplifygen3.backend.db._leaf`
and prints it with the connection rendering shared with ``local db token``
(:mod:`amplifygen3.backend_core.db_commands_core`).
"""

import shlex

from awscli.customizations.amplifygen3.backend._db import TLS_ENV
from awscli.customizations.amplifygen3.backend.db._leaf import (
    TARGET_NOTE,
    BackendDbLeaf,
)
from awscli.customizations.amplifygen3.backend_core import db_commands_core

__all__ = ['BackendDbTokenCommand']


class BackendDbTokenCommand(BackendDbLeaf):
    NAME = 'token'
    DESCRIPTION = (
        "Generate a short-lived password for the backend database and print "
        "the connection details so you can connect with your own psql or GUI "
        "client: an AWS Sign-In token, the password the branch's Postgres "
        "relay takes. The token authenticates new connections until it "
        "expires; re-run for a fresh one. Prints "
        "a ready-to-run psql command, or with --output or --query the "
        "connection record (--output text --query uri prints the connection "
        "URL alone). The URL ends sslrootcert=system (the OS trust store), "
        "which needs libpq 16+; a client that reads sslrootcert as a file "
        "path, such as Node's pg, fails on it, so give that client the "
        "record's host, port, user, database and token, with TLS on. "
        + TARGET_NOTE
    )
    CLIENT = None

    def _run(self, parsed_args, out, connect):
        conn = connect(out).conn
        token = conn['token']
        parts = {
            'host': conn['endpoint'],
            'port': int(conn['port']),
            'user': conn['username'],
            'database': conn['database'],
        }
        # The relay needs TLS with full verification against the OS trust
        # store (TLS_ENV), which libpq also takes as URL parameters.
        sslmode, root_cert = TLS_ENV['PGSSLMODE'], TLS_ENV['PGSSLROOTCERT']
        uri = (
            f'{db_commands_core.connection_uri(parts, token)}'
            f'?sslmode={sslmode}&sslrootcert={root_cert}'
        )
        db_commands_core.render_connection(
            out,
            {
                **parts,
                'sslmode': sslmode,
                'token': token,
                'uri': uri,
                'expiresAt': conn['expires_at'],
            },
            title=f"Relay sign-in token generated (until {conn['expires_at']})",
            env_prefix=f'PGPASSWORD={shlex.quote(token)} '
            + ''.join(
                f'{name}={shlex.quote(value)} '
                for name, value in TLS_ENV.items()
            ),
        )
