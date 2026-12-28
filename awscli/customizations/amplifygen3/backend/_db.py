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
"""Cloud database edge for ``aws amplifygen3 backend`` and ``db`` commands.

The cloud counterpart of :mod:`amplifygen3.local._db`:

  1. resolve the branch ARN (the caller does this with
     :func:`amplifygen3.backend.utils.resolve_branch_arn`, shared
     with the key commands);
  2. log in (:func:`open_login`) through the branch's Postgres relay: the
     host/port/user/database ``GetBranch`` returns as
     ``Backend.DatabaseConnection`` (:func:`relay_target`), with an AWS
     Sign-In access token as the password (:func:`attach_token`). A branch
     without a relay connection cannot be reached, and the error says what
     to do next. A command whose client may need the local backend image
     looks the relay up before it resolves the client and mints the token
     after, so a branch it cannot reach fails before any image pull, and a
     pull never uses up the token's lifetime;
  3. run SQL through ``psql`` with ``PGPASSWORD=<token>``,
     ``sslmode=verify-full``, ``-X`` and ``-v ON_ERROR_STOP=1`` (SQL too large for
     argv goes on psql's standard input:
     :func:`amplifygen3.dbexec_core.psql_sql_args`).

As the local edge does, the client runs in a container from the local backend
image (:mod:`amplifygen3.pg_container`), so the host needs Docker or Finch and
no PostgreSQL client. The image's trust store verifies the server certificate
(``PGSSLROOTCERT=system``), and its clients match the server's major. A host
client runs instead only when one is named: ``--psql`` or
``AWS_AMPLIFY_PSQL_BIN`` (``--pg-dump`` / ``AWS_AMPLIFY_PG_DUMP_BIN``). It
must be psql 16+, since ``system`` needs libpq 16, and pg_dump
:data:`MINIMUM_PG_DUMP_VERSION`+.

:class:`CloudDbTarget` wraps a minted connection in the target interface of
:class:`amplifygen3.local.db._leaf.LocalDbTarget`, so the ``backend db`` leaves
run the local ``db`` leaves' logic unchanged over the relay connection.

The token is a bearer credential: it is passed to psql through the
environment only, never in argv, and never logged or printed.
"""

import os
import re
import subprocess
import sys
import types

from awscli.customizations.amplifygen3 import dbexec_core, pg_container
from awscli.customizations.amplifygen3.arn_utils import parse_branch_arn
from awscli.customizations.amplifygen3.backend import psql_signin
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ConfigError,
    ValidationError,
)
from awscli.customizations.amplifygen3.path_lookup import find_on_path

__all__ = [
    'CLOUD_PRIVILEGE_NOTE',
    'CloudDbTarget',
    'MINIMUM_PG_DUMP_VERSION',
    'MINIMUM_PSQL_VERSION',
    'TLS_ENV',
    'attach_token',
    'branch_arn_parts',
    'open_login',
    'relay_target',
    'resolve_pg_dump',
    'client_argv',
    'client_label',
    'named_psql',
    'resolve_psql',
    'run_sql',
]

# The TLS every connection uses: full verification against the OS trust
# store. libpq reads both from the environment.
TLS_ENV = types.MappingProxyType(
    {'PGSSLMODE': 'verify-full', 'PGSSLROOTCERT': 'system'}
)

# verify-full with PGSSLROOTCERT=system (the OS trust store) is only supported
# from libpq 16; on 14/15 ``system`` is read as a literal file name and the TLS
# handshake fails.
MINIMUM_PSQL_VERSION = 16

# pg_dump refuses a server of a newer major version (psql only warns), so it
# needs at least the cloud backends' major: they run PostgreSQL 17. When they
# move to a newer major, a dump with an older pg_dump fails with pg_dump's
# mismatch error, which gets its own hint (CloudDbTarget.dump_error_hint).
MINIMUM_PG_DUMP_VERSION = 17

PSQL_ENV_VAR = 'AWS_AMPLIFY_PSQL_BIN'
PG_DUMP_ENV_VAR = 'AWS_AMPLIFY_PG_DUMP_BIN'

# How a host client is named, and the version it needs, per client.
_HOST_CLIENT_ARGS = {
    'psql': ('--psql', PSQL_ENV_VAR, MINIMUM_PSQL_VERSION),
    'pg_dump': ('--pg-dump', PG_DUMP_ENV_VAR, MINIMUM_PG_DUMP_VERSION),
}


def branch_arn_parts(branch_arn):
    """``(region, app, environment, name)`` of ``branch_arn``; raises
    :class:`ValidationError` when it is not a branch ARN. Needs no call."""
    parsed = parse_branch_arn(branch_arn)
    if parsed is None:
        raise ValidationError(f'{branch_arn} is not a branch ARN.')
    return parsed


def relay_target(api, branch_arn):
    """The branch's relay connection, from ``GetBranch``'s
    ``Backend.DatabaseConnection``: a connection dict (``endpoint``,
    ``port`` as a str, ``username``, ``database``) without a token.

    Raises :class:`ConfigError` when the branch has none, naming what to do
    next from the backend's status (:func:`_no_relay_error`). A failed
    ``GetBranch`` propagates.
    """
    _, app, environment, name = branch_arn_parts(branch_arn)
    branch = api.get_branch(app, environment, name) or {}
    backend = branch.get('Backend') or {}
    relay = backend.get('DatabaseConnection')
    if not relay:
        raise _no_relay_error(
            branch_arn,
            app,
            environment,
            name,
            backend.get('Status'),
        )
    return {
        'endpoint': relay['Host'],
        'port': str(relay['Port']),
        'username': relay['Username'],
        'database': relay['DatabaseName'],
    }


def _no_relay_error(branch_arn, app, environment, name, status):
    """The error for a branch whose ``GetBranch`` has no relay connection.

    The service leaves the connection out before the branch has a database
    and where the branch's part of the service runs no relay, so the status
    decides the next step: resume a paused backend, wait for one still
    coming up, or, for a READY backend with no relay, report it.
    """
    status_command = (
        f'aws amplifygen3 branch get --app {app} --env {environment} '
        f'--name {name}'
    )
    if status in ('PAUSED', 'PAUSING'):
        return ConfigError(
            f'Cannot connect to the database of {branch_arn}: its backend '
            f'is {status}.',
            hint=f"Run 'aws amplifygen3 backend resume --app {app}', wait "
            f"until '{status_command}' shows READY, then retry.",
        )
    if status in ('CREATING', 'RESUMING'):
        return ConfigError(
            f'Cannot connect to the database of {branch_arn} yet: its '
            f'backend is {status}.',
            hint=f"Retry once '{status_command}' shows READY.",
        )
    if status == 'READY':
        return ConfigError(
            f'Cannot connect to the database of {branch_arn}: the branch '
            'has no Postgres relay connection.',
            hint='Database commands connect through the Postgres relay, '
            'which is not available for this branch yet. Contact AWS '
            'Support with the branch ARN.',
        )
    described = (
        f'its backend is {status}'
        if status
        else ('it has no backend database')
    )
    return ConfigError(
        f'Cannot connect to the database of {branch_arn}: {described}.',
        hint=f"Run '{status_command}' to see the backend's status. "
        'Database commands need it READY.',
    )


def open_login(api, branch_arn, mint_password):
    """Log in to a branch through its Postgres relay; return the relay
    connection (:func:`relay_target`) with ``token``, ``expires_at`` and
    ``branch_arn``.

    ``mint_password()`` returns an AWS Sign-In access token
    (:func:`amplifygen3.backend.psql_signin.mint_access_token`'s dict), the
    password the relay takes. It runs only once the branch is known to have
    a relay, so a branch without one fails on that and mints nothing.
    """
    return attach_token(
        relay_target(api, branch_arn),
        branch_arn,
        mint_password,
    )


def attach_token(relay, branch_arn, mint_password):
    """``relay`` (:func:`relay_target`'s connection to ``branch_arn``) with
    the token ``mint_password()`` mints, as :func:`open_login` returns it.

    For a caller that resolves its client between the relay lookup and the
    mint, so the token's lifetime starts after any image pull.
    """
    minted = mint_password()
    return {
        **relay,
        'token': minted['token'],
        'expires_at': minted.get('expiresAt'),
        'branch_arn': branch_arn,
    }


# How long a Postgres client gets to print its ``--version`` banner. A
# wrapper that starts psql in a container can take a few seconds.
VERSION_PROBE_TIMEOUT_SECS = 5


def _last_line(text):
    """The last non-blank line of ``text``, stripped; '' when there is none."""
    lines = (text or '').strip().splitlines()
    return lines[-1].strip() if lines else ''


def _pg_client_version(name, path, install_hint):
    """Return the major version of the Postgres client ``name`` at ``path``.

    Requires the ``--version`` banner to identify as PostgreSQL so a
    mis-pointed path (e.g. ``node``) is rejected rather than accepted.
    Raises :class:`ConfigError` naming why there is no version. Only a
    binary that cannot be started or is not PostgreSQL's gets
    ``install_hint``: a client that started but timed out or failed (a
    wrapper that runs psql in a container, say) is there, and installing
    another would not help.
    """
    check = f'Check that "{path} --version" works, then retry.'
    try:
        # No standard input: a wrapper that runs the client with
        # ``docker run -i`` would drain this process's.
        banner = subprocess.check_output(
            [path, '--version'],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=VERSION_PROBE_TIMEOUT_SECS,
        )
    except OSError as e:
        raise ConfigError(
            f'Could not run {name} at {path}: {e.strerror or e}.',
            hint=install_hint,
        ) from e
    except subprocess.TimeoutExpired as e:
        raise ConfigError(
            f'{name} at {path} did not print its version within '
            f'{VERSION_PROBE_TIMEOUT_SECS} seconds.',
            hint=check,
        ) from e
    except subprocess.CalledProcessError as e:
        failed = (
            f'{name} at {path} exited {e.returncode} when asked for its '
            'version'
        )
        detail = _last_line(e.stderr) or _last_line(e.output)
        raise ConfigError(
            f'{failed}: {detail}' if detail else f'{failed}.',
            hint=check,
        ) from e
    # e.g. "psql (PostgreSQL) 16.1" / "pg_dump (PostgreSQL) 16.1"
    match = re.search(r'\(PostgreSQL\)\s+(\d+)', banner)
    if not match:
        raise ConfigError(
            f'{path} is not a PostgreSQL client: "{path} --version" printed '
            f'"{_last_line(banner)}".',
            hint=install_hint,
        )
    return int(match.group(1))


def _install_hint(name, flag, env_var, minimum):
    return (
        f'Point {flag} (or {env_var}) at a PostgreSQL {minimum}+ {name}, '
        f'or drop it to run {name} in the local backend image.'
    )


def _named_client(env_var, explicit):
    """The host client path ``explicit`` (its flag) or ``$<env_var>`` names,
    unchecked, or None: psql or pg_dump then runs in the local backend image
    (:func:`resolve_psql`)."""
    return explicit or os.environ.get(env_var)


def _host_client(name, flag, env_var, explicit, minimum):
    """The host client ``--<flag>`` or ``$<env_var>`` names, or None.

    Enforces the ``minimum`` major version. Raises :class:`ConfigError` when
    the named binary is unrunnable or too old.
    """
    candidate = _named_client(env_var, explicit)
    if not candidate:
        return None
    hint = _install_hint(name, flag, env_var, minimum)
    # A bare name comes from PATH; Windows would try the current folder first.
    if not os.path.dirname(candidate):
        resolved = find_on_path(candidate)
        if resolved is None:
            raise ConfigError(
                f'Could not run {name} at {candidate}: it is not on PATH.',
                hint=hint,
            )
        candidate = resolved
    major = _pg_client_version(name, candidate, hint)
    if major < minimum:
        raise ConfigError(
            f'{name} at {candidate} is version {major}; need >= {minimum}.',
            hint=hint,
        )
    return candidate


def _resolve_client(name, explicit, session, out, pull, has_flag=True):
    flag, env_var, minimum = _HOST_CLIENT_ARGS[name]
    host = _host_client(name, flag, env_var, explicit, minimum)
    if host is not None:
        return host
    return pg_container.container_client(
        name,
        flag if has_flag else None,
        minimum,
        session,
        out=out,
        pull=pull,
        env_var=env_var,
    )


def named_psql(explicit=None):
    """The host psql ``--psql`` or $AWS_AMPLIFY_PSQL_BIN names, or None.

    For a command printed to run elsewhere: it never resolves the image.
    """
    flag, env_var, minimum = _HOST_CLIENT_ARGS['psql']
    return _host_client('psql', flag, env_var, explicit, minimum)


def resolve_psql(
    explicit=None, session=None, out=None, pull=True, has_flag=True
):
    """The psql to run: the host psql ``--psql`` or $AWS_AMPLIFY_PSQL_BIN
    names (a path), else psql in the local backend image (a
    :class:`amplifygen3.pg_container.ContainerClient`; None without ``pull``
    when no image is recorded). ``out`` and ``session`` are for the image
    pull (:func:`amplifygen3.pg_container.container_client`). ``has_flag``
    False is a command with no ``--psql`` (``deploy``): its hints name the
    variable alone."""
    return _resolve_client('psql', explicit, session, out, pull, has_flag)


def resolve_pg_dump(explicit=None, session=None, out=None, pull=True):
    """The pg_dump to run, as :func:`resolve_psql` resolves psql
    (``--pg-dump`` -> $AWS_AMPLIFY_PG_DUMP_BIN -> the local backend image)."""
    return _resolve_client('pg_dump', explicit, session, out, pull)


# What a client run in a container needs from this process's environment,
# forwarded by name (:meth:`amplifygen3.pg_container.ContainerClient.argv`).
_CLIENT_ENV = ('PGPASSWORD', 'PGSSLMODE', 'PGSSLROOTCERT', 'PGCONNECT_TIMEOUT')


def client_argv(client, env_names=_CLIENT_ENV, tty=False):
    """The argv prefix that starts ``client``: a host path, or a container."""
    if isinstance(client, pg_container.ContainerClient):
        return client.argv(env_names, tty=tty)
    return [client]


def client_label(client, name):
    if isinstance(client, pg_container.ContainerClient):
        return f'{name} in {client.image} with {client.cli}'
    return f'{name} at {client}'


def _pg_env(token):
    """Environment for the psql subprocess: token as PGPASSWORD + TLS."""
    env = os.environ.copy()
    env['PGPASSWORD'] = token
    env.update(TLS_ENV)
    # As the local edge: an unreachable endpoint fails in seconds, not at the OS TCP timeout.
    env.setdefault('PGCONNECT_TIMEOUT', '15')
    return env


def _conn_args(conn):
    return [
        '-h',
        conn['endpoint'],
        '-p',
        conn['port'],
        '-U',
        conn['username'],
        '-d',
        conn['database'],
        '-w',
    ]


def _line_end(client):
    """How ``client`` ends a line of output. A client in a container is a
    Linux program, and the runtime passes its bytes through, so ``\\n``. A
    program on this machine writes its standard output in text mode, so
    :data:`os.linesep`: ``\\r\\n`` on Windows."""
    if isinstance(client, pg_container.ContainerClient):
        return '\n'
    return os.linesep


def _run_client(
    argv,
    token,
    name,
    stdin=None,
    env=None,
    label=None,
    inherit_stdin=False,
    line_end='\n',
):
    """Run a psql/pg_dump subprocess; return stdout or raise AmplifyError.

    ``stdin`` (text, a :func:`amplifygen3.dbexec_core.psql_stdin_script`)
    is written to the client's standard input. Without it the client gets
    this process's standard input only with ``inherit_stdin`` (user SQL that
    reads it, :func:`amplifygen3.dbexec_core.sql_reads_stdin`); otherwise
    none, so a container's ``-i`` does not drain an inherited pipe or
    terminal. ``env`` defaults to :func:`_pg_env`. stdout comes back as the
    client wrote it, with only ``line_end`` (:func:`_line_end`) read as a
    newline (:func:`amplifygen3.dbexec_core.decode_client_output`). The
    error is :func:`amplifygen3.dbexec_core.psql_run_error`'s.
    """
    try:
        result = subprocess.run(
            argv,
            input=dbexec_core.encode_client_input(stdin),
            capture_output=True,
            env=env or _pg_env(token),
            stdin=(
                subprocess.DEVNULL
                if stdin is None and not inherit_stdin
                else None
            ),
        )
    except OSError as e:
        raise AmplifyError(
            f'Failed to run {label or f"{name} at {argv[0]}"}: {e}',
        ) from e
    # UTF-8, not the platform locale, matching the local edge.
    dbexec_core.decode_client_output(result, line_end)
    error = dbexec_core.psql_run_error(result, stdin, name)
    if error is None:
        return result.stdout
    if result.returncode != 0:
        hint = f'{name} exited {result.returncode}.'
    else:
        hint = f'Check that {argv[0]} passes its standard input to psql.'
    raise AmplifyError(error, hint=hint)


def _use_host_client(name):
    """The advice to run ``name`` (``psql`` or ``pg_dump``) from this machine
    instead of the local backend image, for a hint to finish."""
    flag, env_var, minimum = _HOST_CLIENT_ARGS[name]
    return (
        f'pass {flag} (or {env_var}) with a {name} {minimum}+ installed on '
        'this machine'
    )


def _host_file_refusal(sql):
    """``(message, hint)`` refusing a psql file command (``\\copy`` to a file,
    ``\\i``, ...) that ``sql`` would run in the container, where it would act
    on the container's filesystem, not this machine's; None to run it. For a
    psql in the container only. Only the ``-c`` path runs a meta-command: the
    stdin script runs none."""
    if dbexec_core.psql_sql_args(sql)[1] is not None:
        return None
    command = pg_container.host_file_command(sql)
    if command is None:
        return None
    host = f"{_use_host_client('psql')}, which reads and writes its files"
    if command == '\\copy ... from':
        hint = (
            'Read the file from standard input instead: '
            '"\\copy <table> from stdin ..." (or COPY ... FROM STDIN) '
            f'< <file>. Or {host}.'
        )
    else:
        hint = f'To use a file on this machine, {host}.'
    return (
        f'psql runs in a container from the local backend image, so {command} '
        'would use a file inside the container, not on this machine.',
        hint,
    )


def refuse_host_file_command(explicit_psql, sql, out):
    """Stop ``db query`` or ``backend seed`` on SQL whose file command psql in
    the container would run on the container's filesystem
    (:func:`_host_file_refusal`). Where psql runs follows from ``--psql``
    (``explicit_psql``) and the environment alone (:func:`_named_client`), so
    this needs no image pull and no login."""
    if _named_client(PSQL_ENV_VAR, explicit_psql):
        return
    refusal = _host_file_refusal(sql)
    if refusal is not None:
        out.error('host_file_command', refusal[0], resolution=refusal[1])


def tls_failure_hint(client, name):
    """What to check when ``client``, the resolved ``name`` (``psql`` or
    ``pg_dump``, :func:`resolve_psql`), could not verify the server's
    certificate (:func:`amplifygen3.dbexec_core.is_tls_verify_failure`): the
    trust store it checked against. In a container that is the image's; for a
    host client it is the TLS library's default store, which ``SSL_CERT_FILE``
    or ``SSL_CERT_DIR`` replaces when set."""
    if isinstance(client, pg_container.ContainerClient):
        image = (
            f'the image {pg_container.IMAGE_OVERRIDE_ENV} names'
            if client.image == pg_container.IMAGE_OVERRIDE
            else 'the local backend image'
        )
        return (
            f'{name} runs in a container from {image}, so it checked the '
            "database server's certificate against that image's trust store, "
            "not this machine's. If this network re-signs TLS with its own CA, "
            f"{_use_host_client(name)}, which uses this machine's trust store."
        )
    for variable in ('SSL_CERT_FILE', 'SSL_CERT_DIR'):
        if os.environ.get(variable):
            return (
                f"{name} could not verify the database server's certificate "
                f'against {variable} ({os.environ[variable]}): the '
                "connection's sslrootcert=system reads it in place of the "
                f'default trust store. Point {variable} at the public root '
                'CAs, or unset it.'
            )
    return (
        f"{name} could not verify the database server's certificate against "
        f"this machine's default trust store for {name} (the connection's "
        'sslrootcert=system). Point SSL_CERT_FILE at a CA bundle with the '
        "public root CAs, such as the operating system's."
    )


def run_sql(psql, conn, sql, psql_args=None, user_sql=False):
    """Run ``sql`` via psql over ``conn``; return stdout.

    ``sql`` runs as ``psql -c sql`` runs it, whatever its size
    (:func:`amplifygen3.dbexec_core.psql_sql_args`), with
    :data:`amplifygen3.dbexec_core.PSQL_SCRIPT_ARGS`: ``-X`` keeps the user's
    ``~/.psqlrc`` out of the output, and ``-v ON_ERROR_STOP=1`` turns any SQL
    error into a non-zero exit, raised as :class:`AmplifyError` carrying
    psql's stderr. ``user_sql`` (``db query``, ``backend seed``): SQL that
    reads standard input (:func:`amplifygen3.dbexec_core.sql_reads_stdin`,
    ``COPY ... FROM STDIN``) reads this process's; other SQL, and the CLI's
    own queries, get none.
    """
    refusal = (
        _host_file_refusal(sql)
        if isinstance(psql, pg_container.ContainerClient)
        else None
    )
    if refusal is not None:
        raise ValidationError(
            refusal[0], hint=refusal[1], code='HOST_FILE_COMMAND'
        )
    sql_args, stdin = dbexec_core.psql_sql_args(sql)
    argv = [
        *client_argv(psql),
        *_conn_args(conn),
        *dbexec_core.PSQL_SCRIPT_ARGS,
        *(psql_args or []),
        *sql_args,
    ]
    return _run_client(
        argv,
        conn['token'],
        'psql',
        stdin=stdin,
        label=client_label(psql, 'psql'),
        inherit_stdin=(
            user_sql and stdin is None and dbexec_core.sql_reads_stdin(sql)
        ),
        line_end=_line_end(psql),
    )


def run_pg_dump(pg_dump, conn, dump_args):
    """Run pg_dump over ``conn`` with ``dump_args``; return the dump text."""
    env = _pg_env(conn['token'])
    # Untranslated messages, so a version mismatch is recognized
    # (dbexec_core.pg_dump_server_major). They change nothing in the dump.
    env.pop('LC_ALL', None)
    env['LC_MESSAGES'] = 'C'
    return _run_client(
        [
            *client_argv(pg_dump, (*_CLIENT_ENV, 'LC_MESSAGES')),
            *_conn_args(conn),
            *dump_args,
        ],
        conn['token'],
        'pg_dump',
        env=env,
        label=client_label(pg_dump, 'pg_dump'),
        line_end=_line_end(pg_dump),
    )


def psql_interactive(psql, conn):
    """Open an interactive psql shell over ``conn``; return its exit code.

    Inherits this process's stdio; the token rides in PGPASSWORD only.
    """
    try:
        # A container gets a terminal only when there is one: a runtime
        # refuses -t on a piped stdin, which psql reads as a script.
        return subprocess.run(
            [*client_argv(psql, tty=sys.stdin.isatty()), *_conn_args(conn)],
            env=_pg_env(conn['token']),
        ).returncode
    except OSError as e:
        raise AmplifyError(
            f'Failed to run {client_label(psql, "psql")}: {e}',
        ) from e


# What a privilege error from the cloud connection means, appended to its message.
CLOUD_PRIVILEGE_NOTE = (
    "This command runs as your backend's database role. It has full access to the public "
    "schema and to schemas it creates (not with a reserved name, such as auth or "
    "storage), and can create extensions on the allowed list. It has no access to the "
    "auth schema, which holds the sign-in users, beyond the id, name, email, "
    "emailVerified and createdAt columns of auth.\"user\". It cannot switch to another "
    "role, such as authenticated or anon (SET ROLE is refused), so SQL cannot act as a "
    "signed-in user: to test row level security policies, call the Data API as the owner, "
    "as a second signed-in user and signed out. To manage sign-in users, run 'aws "
    "amplifygen3 backend user' with create, list, get, edit or delete. From server code, "
    "use createServerAdmin from '@aws-amplifygen3/auth-js/server'."
)


def login_refused_hint(branch_arn, caller_arn=None):
    """What to check when the relay refused ``caller_arn``'s login to
    ``branch_arn``: that it signed in to the branch's account, then the
    ``amplifygen3:Connect`` grant, as ``db connect`` says
    (:func:`amplifygen3.backend.psql_signin.connect_failure_hint`)."""
    mismatch = psql_signin.account_mismatch(caller_arn, branch_arn)
    return mismatch or psql_signin.connect_failure_hint(
        caller_arn,
        branch_arn or 'the branch',
    )


class CloudDbTarget:
    """A backend branch database reached through its Postgres relay.

    Implements the target interface of
    :class:`amplifygen3.local.db._leaf.LocalDbTarget` (``run_sql_csv``,
    ``run_pg_dump``, ``interactive``, ``error``, ``status_hint``,
    ``dump_error_hint``, ``db_command``, ``token_command``, ``login``).
    ``psql`` /
    ``pg_dump`` are the resolved clients (:func:`resolve_psql`: a host path
    or a container); a leaf resolves only the one it needs.
    """

    error = AmplifyError
    status_hint = (
        "Check the environment's backend is deployed: "
        "'aws amplifygen3 env get'"
    )
    db_command = 'aws amplifygen3 db'
    token_command = 'aws amplifygen3 db token'

    def __init__(self, conn, psql=None, pg_dump=None, caller_arn=None):
        self.conn = conn
        self.psql = psql
        self.pg_dump = pg_dump
        # Asked only once the relay refused the login, so a session that
        # opens costs no STS call.
        self._caller_arn = caller_arn
        self._caller = None

    def _caller_of(self):
        """The caller's ARN from the ``caller_arn`` callable, asked once;
        None when there is none or STS could not say."""
        if self._caller_arn is not None:
            self._caller = self._caller_arn()
            self._caller_arn = None
        return self._caller

    @property
    def login(self):
        """The role the relay signs in as, the app's own login, whose default
        privileges a dump keeps
        (:func:`amplifygen3.dbexec_core.drop_backend_entries`)."""
        return self.conn.get('username')

    @property
    def login_refused_hint(self):
        """The hint for the relay refusing the login
        (:func:`amplifygen3.db_commands_core.target_hint`): who signed in, and
        the grant the relay checks on which branch."""
        return login_refused_hint(
            self.conn.get('branch_arn'), self._caller_of()
        )

    @property
    def tls_failure_hint(self):
        """The hint for psql failing the server's certificate check
        (:func:`amplifygen3.db_commands_core.target_hint`)."""
        return tls_failure_hint(self.psql, 'psql')

    def _run_app_sql(self, sql, psql_args, user_sql=False):
        try:
            return run_sql(
                self.psql,
                self.conn,
                sql,
                psql_args=psql_args,
                user_sql=user_sql,
            )
        except AmplifyError as e:
            if dbexec_core.is_privilege_error(str(e)):
                raise AmplifyError(
                    f'{e}\n{CLOUD_PRIVILEGE_NOTE}',
                    hint=e.hint,
                ) from e
            raise

    def run_sql_csv(self, sql):
        return self._run_app_sql(sql, ['--csv'])

    def run_sql_results(self, sql):
        """Run ``sql``; return every result it produced
        (:func:`amplifygen3.dbexec_core.parse_results`)."""
        # ``db query``'s SQL: it may read standard input (COPY ... FROM STDIN).
        return dbexec_core.run_results(
            lambda q, args: self._run_app_sql(q, args, user_sql=True),
            sql,
        )

    def run_sql_text(self, sql):
        """Run ``sql``; return psql's tuples-only, unaligned stdout."""
        return run_sql(self.psql, self.conn, sql, psql_args=['-tAq'])

    def run_pg_dump(self, dump_args):
        return run_pg_dump(self.pg_dump, self.conn, dump_args)

    def dump_error_hint(self, message):
        """The hint for a failed dump whose pg_dump error is ``message``."""
        if dbexec_core.is_login_refusal(message):
            return self.login_refused_hint
        if dbexec_core.is_tls_verify_failure(message):
            return tls_failure_hint(self.pg_dump, 'pg_dump')
        server_major = dbexec_core.pg_dump_server_major(message)
        if server_major is None:
            return self.status_hint
        if isinstance(self.pg_dump, pg_container.ContainerClient):
            # The image ships its own server major's pg_dump, so only a newer
            # server, or an AWS_AMPLIFY_PSQL_IMAGE override, gets here.
            return (
                f"The local backend image's pg_dump is older than the database "
                f'(PostgreSQL {server_major}). Pass --pg-dump (or '
                f'{PG_DUMP_ENV_VAR}) with a pg_dump {server_major}+ on this '
                f'machine, or set {pg_container.IMAGE_OVERRIDE_ENV} to an '
                f'image with one.'
            )
        return _install_hint(
            'pg_dump',
            '--pg-dump',
            PG_DUMP_ENV_VAR,
            server_major,
        )

    def interactive(self):
        return psql_interactive(self.psql, self.conn)
