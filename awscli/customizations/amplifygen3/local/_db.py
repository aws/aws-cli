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
"""Local Postgres connection + exec edge for ``aws amplifygen3 local db`` / ``gen-types``.

This is the LOCAL edge shared by every command that talks directly to the
running local stack's Postgres: ``gen-types`` (catalog introspection), the
``local db`` diagnostics (``query``/``lint``/``dump``/``connect``) and the lint
after a migration. It resolves amplify_admin's connection from the running
stack and runs SQL / pg_dump in the stack's own container (``docker exec``),
whose image ships both clients, so no host ``psql`` is required
(:func:`_client`).

It is deliberately separate from :mod:`amplifygen3.dbexec_core` (the
endpoint-agnostic SQL/dump/render half): the connection strategy here is
local-specific and is NOT used by the ``backend db`` cloud leaves, which connect
through the branch's Postgres relay (:mod:`amplifygen3.backend._db`) instead.

Every one of them logs in as ``amplify_admin``, the login a deployed backend's
relay connection names, which the running stack's gateway hands out
(:func:`admin_connection`, ``GET /mgmt/database-connection``). Its own settings
start the session as the backend's admin role with the deployed search_path, so SQL a
developer tries locally has exactly the privileges it gets on a deployed
backend, as the cloud ``db`` leaves do (``backend/_db.py`` ``open_login``). No
local leaf uses the ``postgres`` superuser: the cloud has none to offer.
The password is never spliced into the connection URL or the process argv -- it
is forwarded to the client by env-var NAME only (``-e PGPASSWORD`` pulls the
value from this process's environment), so it appears in neither the host argv nor
the container argv (``ps`` / ``docker inspect``).
"""

import http.client
import json
import os
import secrets
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import List, NamedTuple, Optional
from urllib.parse import unquote, urlparse

try:
    import termios
except ImportError:  # Windows
    termios = None

from awscli.customizations.amplifygen3 import db_commands_core, dbexec_core
from awscli.customizations.amplifygen3.local._dev_server import (
    forwards_termination,
)
from awscli.customizations.amplifygen3.local._config import (
    LOCAL_STATUS_HINT,
    STACK_DB_PORT,
    load_config,
    project_name,
)
from awscli.customizations.amplifygen3.local._runtime import (
    UnsupportedRuntimeError,
    runtime_cli,
    runtime_missing_message,
    runtime_path,
)
from awscli.customizations.amplifygen3.local._shared import (
    container_not_running,
    stack_container_name,
)


def recorded_project_image() -> Optional[str]:
    """The image `local run` recorded for this project in amplify.local.json
    (a reference by digest), else None. The file is committed, so the record
    alone does not show this machine verified it."""
    local = (load_config() or {}).get("local")
    image = local.get("image") if isinstance(local, dict) else None
    return image if isinstance(image, str) and "@sha256:" in image else None


class LocalDbError(RuntimeError):
    """A local DB access failure (docker missing, psql/pg_dump non-zero exit).

    Carries the human message; leaf commands map it to a structured ``Output``
    error rather than letting a raw traceback escape.
    """


# --- connection resolution (from amplify.local.json) -------------------------


def get_local_db_password(config: dict) -> Optional[str]:
    """Resolve the local Postgres password, or None.

    Prefers a password embedded in the recorded ``local.db_url`` (percent-
    decoded); otherwise reads ``.secrets/db_password``. Kept out of the connection
    URL and argv (see module docstring) and forwarded to the container via
    ``PGPASSWORD`` instead.
    """
    local = config.get("local") if isinstance(config, dict) else None
    if isinstance(local, dict):
        db_url = local.get("db_url")
        if db_url:
            pw = urlparse(db_url).password
            if pw:
                return unquote(pw)
    secret_path = Path.cwd() / ".secrets" / "db_password"
    if secret_path.exists():
        return secret_path.read_text().strip()
    return None


# --- amplify_admin's connection, from the running stack's gateway ------------

DATABASE_CONNECTION_PATH = "/mgmt/database-connection"
# The host a client on this machine reaches the published Postgres at. Also the
# Host the route's guard accepts (it refuses names that are not this machine).
LOCAL_DB_HOST = "localhost"
# A stopped stack refuses at once; this bounds a gateway that does not answer.
GATEWAY_TIMEOUT_SECONDS = 5
# The login every image `run` starts hands out at DATABASE_CONNECTION_PATH, and the
# one the database URL names when the stack does not say.
STACK_ADMIN_LOGIN = "amplify_admin"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx is an answer that is not the route's, not a place to follow."""

    def redirect_request(self, *args, **kwargs):
        return None


# The answer carries the stack's password, so it never goes through a proxy
# the environment names (urlopen would honor http_proxy for 127.0.0.1), and a
# redirect is never followed to another server.
_GATEWAY_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirect()
)
_START_THE_STACK = "Run 'aws amplifygen3 local run' first"
_NOT_THIS_STACK_RESOLUTION = (
    "Check the stack with 'aws amplifygen3 local status'. If this app's stack is "
    "running, 'aws amplifygen3 local run --rebuild' pulls the current release"
)


class LocalConnectionError(Exception):
    """:func:`admin_connection` could not get amplify_admin's connection: a
    ``kind``, a ``message`` that never carries the password, and a
    ``resolution``, for a leaf's ``out.error``."""

    def __init__(self, kind, message, resolution):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.resolution = resolution


def _get_database_connection(gateway_port):
    """GET the route on the IPv4 loopback, as ``local status`` probes the stack
    (``_health.check_local_health``), addressed to ``localhost``."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{gateway_port}{DATABASE_CONNECTION_PATH}",
        headers={"Host": f"{LOCAL_DB_HOST}:{gateway_port}"},
    )
    with _GATEWAY_OPENER.open(req, timeout=GATEWAY_TIMEOUT_SECONDS) as r:
        return json.loads(r.read())


def _error_body(error):
    """An error answer's JSON object, or ``{}`` (not JSON, or unreadable,
    such as a body cut short)."""
    try:
        body = json.loads(error.read())
    except (OSError, ValueError, http.client.HTTPException):
        return {}
    return body if isinstance(body, dict) else {}


def _connection_from(body):
    """``(parts, password)`` from a 200 answer, or ``None`` when it is not a
    database connection."""
    if not isinstance(body, dict):
        return None
    port, user, database, password = (
        body.get(k) for k in ("port", "user", "database", "password")
    )
    if not (
        type(port) is int  # noqa: E721 - exact int check rejects bool
        and 0 < port < 65536
        and all(isinstance(v, str) and v for v in (user, database, password))
    ):
        return None
    parts = {
        "host": LOCAL_DB_HOST,
        "port": port,
        "user": user,
        "database": database,
    }
    return parts, password


def stack_db_url(gateway_port, db_port, password, database):
    """The database URL `local run` prints and records: the login and database the
    stack's gateway hands out (amplify_admin, the login the `local db` commands and a
    deployed backend's database use) on the published ``db_port``. When the gateway does
    not say (no answer, or an answer that is not the route's) or answers with another
    app's ``password``, STACK_ADMIN_LOGIN on ``database``, the one `run` started the
    stack with."""
    try:
        connection = _connection_from(_get_database_connection(gateway_port))
    except (OSError, http.client.HTTPException, ValueError):
        connection = None
    if connection is None or connection[1] != password:
        return f"postgresql://{STACK_ADMIN_LOGIN}@{LOCAL_DB_HOST}:{db_port}/{database}"
    parts = connection[0]
    return f"postgresql://{parts['user']}@{LOCAL_DB_HOST}:{db_port}/{parts['database']}"


def _recorded_gateway_port(local):
    """The gateway port `local run` recorded: the one in ``local.endpoint``,
    which the other local leaves call (``_config.local_endpoint``), else
    ``local.port``; None when neither names one."""
    if not isinstance(local, dict):
        return None
    endpoint = local.get("endpoint")
    try:
        port = urlparse(endpoint).port if isinstance(endpoint, str) else None
    except ValueError:  # a port that is not a number
        port = None
    port = port or local.get("port")
    return (
        port
        if type(port) is int  # noqa: E721 - exact int check rejects bool
        and 0 < port < 65536
        else None
    )


def admin_connection(config: dict):
    """amplify_admin's connection to the running local stack, as
    ``(parts, password)``: ``parts`` is the host (``localhost``, where Postgres
    is published beside the gateway), port, user and database the stack's
    gateway answers. Raises :class:`LocalConnectionError` when it cannot be had:
    no stack recorded, a stack that does not answer (stopped), the gateway's
    refusal, an answer that is not the
    route's, or a password that is not this project's (another project's stack
    holds the recorded port and would hand out its own login).
    """
    local = config.get("local") if isinstance(config, dict) else None
    gateway_port = _recorded_gateway_port(local)
    if gateway_port is None:
        raise LocalConnectionError(
            "not_running",
            "No local stack found in amplify.local.json",
            "Run 'aws amplifygen3 local run' to start the local stack, then retry",
        )
    # Without the project's password the answering stack cannot be told from
    # another project's, whose login it would hand out.
    project_password = get_local_db_password(config)
    if not project_password:
        raise LocalConnectionError(
            "not_running",
            "This app has no local database password (.secrets/db_password), "
            f"so the stack on port {gateway_port} cannot be told from another app's",
            "Run the command from the app's directory, or start its stack with "
            "'aws amplifygen3 local run'",
        )
    not_this_stack = (
        f"The server on port {gateway_port} did not answer as this app's "
        "local stack"
    )
    try:
        body = _get_database_connection(gateway_port)
    except urllib.error.HTTPError as e:
        error = _error_body(e)
        # 403's text is its `message`; every other /mgmt refusal's, `error`.
        message = error.get("message") or error.get("error")
        if e.code in (403, 503) and isinstance(message, str) and message:
            raise LocalConnectionError(
                f"http_{e.code}", message, LOCAL_STATUS_HINT
            )
        raise LocalConnectionError(
            "not_running",
            f"{not_this_stack} (HTTP {e.code})",
            _NOT_THIS_STACK_RESOLUTION,
        )
    except (OSError, http.client.HTTPException) as e:
        raise LocalConnectionError(
            "not_running",
            f"Local stack is not running: nothing answered on port {gateway_port} "
            f"({getattr(e, 'reason', e)})",
            _START_THE_STACK,
        )
    except ValueError:  # not JSON
        body = None
    # Never echo the body: a valid one carries the password.
    connection = _connection_from(body)
    if connection is None:
        raise LocalConnectionError(
            "not_running", not_this_stack, _NOT_THIS_STACK_RESOLUTION
        )
    if connection[1] != project_password:
        raise LocalConnectionError(
            "not_running",
            f"The local stack on port {gateway_port} is another app's "
            "(its password is not this app's)",
            "Start this app's stack with 'aws amplifygen3 local run'",
        )
    return connection


# --- the clients, in the running stack's container ---------------------------

# The user the clients run as in the stack container: neither root nor the
# stack's own users, so a psql file command (\o, \copy ... to) cannot write
# into the database's files or the stack's.
CLIENT_USER = "65534:65534"  # nobody


class StackConnection(NamedTuple):
    """amplify_admin's connection to the running local stack: the stack
    ``container`` the clients run in, the ``db_url`` a client in it connects
    to (no password) and the ``password``."""

    container: str
    db_url: str
    password: Optional[str]


def stack_connection(
    config: dict, container: Optional[str] = None
) -> StackConnection:
    """amplify_admin's :class:`StackConnection` to the running stack of the
    project ``config`` names (:func:`admin_connection`): in ``container``, the
    stack container the caller resolved, or else the app's (`stack_container_name`).
    Raises :class:`LocalConnectionError`.

    The client connects over the container's loopback, which needs no name
    lookup (a container name longer than a DNS label does not resolve), to
    the port Postgres listens on there. Postgres trusts loopback logins: the
    login, and so the privileges, stay amplify_admin's, and the password
    still goes along for an image that asks for it. Who can exec in the
    container owns the stack anyway, and :func:`admin_connection` has
    matched this project's password.
    """
    project = project_name(config)
    if project is None:
        raise LocalConnectionError(
            "not_initialized",
            "amplify.local.json names no app",
            "Run 'aws amplifygen3 local init --type fullstack', or 'aws amplifygen3 local run' "
            "for an app that already has amplify.jsonc",
        )
    parts, password = admin_connection(config)
    in_stack = {**parts, "host": "127.0.0.1", "port": STACK_DB_PORT}
    return StackConnection(
        container or stack_container_name(project),
        db_commands_core.connection_uri(in_stack, None),
        password,
    )


def _resolve_runtime():
    try:
        cli = runtime_path()
    except UnsupportedRuntimeError as e:
        raise LocalDbError(str(e)) from e
    if not cli:
        raise LocalDbError(runtime_missing_message())
    return cli


def _pgpassword_args(password: Optional[str]):
    """``-e`` args + env forwarding PGPASSWORD by NAME only (value stays in
    this process's env, never on any argv)."""
    if not password:
        return [], dict(os.environ)
    env = dict(os.environ)
    env["PGPASSWORD"] = password
    return ["-e", "PGPASSWORD"], env


class _Client(NamedTuple):
    """A client run: its ``argv`` up to the connection URL, the ``env`` to run
    it with, the stack ``container`` it runs in, and the ``tag`` in its argv
    that :func:`_interrupt` finds it by."""

    cli: str
    argv: List[str]
    env: dict
    container: str
    tag: str


def _client(program, conn: StackConnection, env_args=(), tty=False) -> _Client:
    """``program`` (psql or pg_dump) in the running stack's container, as
    :data:`CLIENT_USER`, against ``conn``. ``env_args`` are more ``-e`` args.

    ``exec`` in the stack's own container: a new container per call cost 1-3 s
    on a Mac, where every runtime call crosses into a VM, and the stack's image
    ships its own Postgres's clients. The run is tagged with a fresh
    ``application_name`` in its URL.
    """
    cli = _resolve_runtime()
    pw_args, env = _pgpassword_args(conn.password)
    tag = f"amplifygen3_{secrets.token_hex(6)}"
    return _Client(
        cli,
        [
            cli,
            "exec",
            "-it" if tty else "-i",
            "--user",
            CLIENT_USER,
            "-e",
            "PGCONNECT_TIMEOUT=15",
            *env_args,
            *pw_args,
            conn.container,
            program,
            f"{conn.db_url}?application_name={tag}",
        ],
        env,
        conn.container,
        tag,
    )


# Sends each signal in $1 (space-separated, a second apart) to the client
# that carries the tag ($2) in its command line, skipping this shell itself,
# whose command line carries it too, as does the subshell that lists them,
# gone by the time it is signalled. The image has no pkill.
_SIGNAL_SCRIPT = (
    'first=1; for s in $1; do [ "$first" ] || sleep 1; first=; '
    'for f in $(grep -lsF "$2" /proc/[0-9]*/cmdline); do p=${f%/cmdline}; '
    '[ "$p" = "/proc/$$" ] || kill -"$s" "${p#/proc/}" 2>/dev/null; '
    'done; done; true'
)


def _signal_client(client: _Client, signals):
    """Send ``signals`` (names, in order) to ``client`` in the stack
    container. Stopping the local ``exec`` process does not reach it: the
    runtime forwards no signal to an exec'd process, which would run on (an
    UPDATE would still commit). Best effort: the stack may be gone. Its own
    session, so a signal still on its way to this process's group (a second
    hang-up, a second Ctrl-C) does not end it too."""
    try:
        subprocess.run(
            [
                client.cli,
                "exec",
                "--user",
                CLIENT_USER,
                client.container,
                "sh",
                "-c",
                _SIGNAL_SCRIPT,
                "sh",
                " ".join(signals),
                f"application_name={client.tag}",
            ],
            capture_output=True,
            timeout=15,
            start_new_session=os.name == "posix",
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _terminal_settings(fd):
    """The settings of the terminal on ``fd``, else None (not a terminal,
    or Windows)."""
    if termios is None or fd is None:
        return None
    try:
        return termios.tcgetattr(fd) if os.isatty(fd) else None
    except (termios.error, OSError, ValueError):
        return None


def _restore_terminal(fd, settings):
    """Put back ``settings`` (:func:`_terminal_settings`) on ``fd``. Best
    effort: a terminal that closed takes none."""
    if settings is None:
        return
    try:
        termios.tcsetattr(fd, termios.TCSANOW, settings)
    except (termios.error, OSError, ValueError):
        pass


def _interrupt(client: _Client):
    """SIGINT ``client`` in the stack container, so psql or pg_dump cancels
    its statement (:func:`_signal_client`)."""
    _signal_client(client, ["INT"])


def _fail_if_stack_stopped(returncode, stderr, container):
    """Raise :class:`LocalDbError` when a client failed because the stack
    container stopped after the caller checked it. Asks the runtime for the
    state, not its error, which each runtime words its own way
    (:func:`_shared.container_not_running`), unless the database refused the
    SQL (:func:`dbexec_core.sql_refused`): then it answered."""
    if returncode == 0 or dbexec_core.sql_refused(stderr):
        return
    if container_not_running(container):
        raise LocalDbError(f"Local stack is not running ({container} stopped)")


def _run_client(
    client: _Client, args, timeout, stdin=None, inherit_stdin=False
):
    """Run ``client`` with ``args`` after its URL, mapping launch and timeout
    failures, and a stack that stopped, to :class:`LocalDbError`. An
    interrupt or a timeout also interrupts the client in the container
    (:func:`_interrupt`).

    ``stdin`` (text) is written to the client's standard input; the client
    runs with ``-i`` so it reaches it. Without it the client gets this
    process's standard input only with ``inherit_stdin`` (SQL that reads it,
    :func:`amplifygen3.dbexec_core.sql_reads_stdin`); otherwise none, so the
    runtime's ``-i`` does not drain an inherited pipe or terminal.

    Callers still inspect the returned process's ``returncode`` for a SQL/dump
    error; this only ensures a Docker that cannot launch (:class:`OSError`) or a
    client that exceeds ``timeout`` (:class:`subprocess.TimeoutExpired`) surface
    as a structured LocalDbError rather than escaping as a raw traceback -- the
    leaf commands catch only LocalDbError.
    """
    try:
        proc = subprocess.run(
            [*client.argv, *args],
            input=dbexec_core.encode_client_input(stdin),
            capture_output=True,
            timeout=timeout,
            env=client.env,
            stdin=(
                subprocess.DEVNULL
                if stdin is None and not inherit_stdin
                else None
            ),
        )
    except KeyboardInterrupt:
        _interrupt(client)
        raise
    except subprocess.TimeoutExpired as e:
        _interrupt(client)
        raise LocalDbError("database client timed out") from e
    except OSError as e:
        raise LocalDbError(f"Failed to launch {runtime_cli()}: {e}") from e
    # Decode as UTF-8, not the platform locale: psql/pg_dump output is UTF-8,
    # and the leaves re-encode it UTF-8 downstream. The client in the stack
    # container is Linux's, so its stdout comes back with every carriage
    # return it wrote.
    dbexec_core.decode_client_output(proc)
    stderr = proc.stderr
    if stdin is not None:
        # SQL over stdin reports as psql:<stdin>:N: ERROR: ...
        stderr = dbexec_core.strip_stdin_prefix(stderr)
    _fail_if_stack_stopped(proc.returncode, stderr, client.container)
    return proc


# --- SQL execution -------------------------------------------------------------


def _run_sql(
    conn: StackConnection, sql: str, format_args, user_sql=False
) -> str:
    """Run ``sql`` with psql and ``format_args``; return psql's stdout.

    ``sql`` runs as ``psql -c sql`` runs it, whatever its size
    (:func:`amplifygen3.dbexec_core.psql_sql_args`), with
    :data:`amplifygen3.dbexec_core.PSQL_SCRIPT_ARGS`: ``-X`` keeps any psqlrc
    out of the output, and ``-v ON_ERROR_STOP=1`` makes any SQL error a non-zero
    exit, surfaced as a :class:`LocalDbError` carrying psql's stderr.
    ``user_sql`` (``db query``): SQL that reads standard input
    (:func:`amplifygen3.dbexec_core.sql_reads_stdin`, ``COPY ... FROM
    STDIN``) reads this process's; other SQL, and the CLI's own queries, get
    none.
    """
    client = _client("psql", conn)
    sql_args, stdin = dbexec_core.psql_sql_args(sql)
    proc = _run_client(
        client,
        [*dbexec_core.PSQL_SCRIPT_ARGS, *format_args, *sql_args],
        120,
        stdin=stdin,
        inherit_stdin=(
            user_sql and stdin is None and dbexec_core.sql_reads_stdin(sql)
        ),
    )
    error = dbexec_core.psql_run_error(proc, stdin)
    if error is not None:
        raise LocalDbError(error)
    return proc.stdout


def run_sql_csv(conn: StackConnection, sql: str) -> str:
    """Run ``sql`` (:func:`_run_sql`) and return psql's ``--csv`` stdout:
    header row + rows, for :func:`amplifygen3.dbexec_core.parse_csv`."""
    return _run_sql(conn, sql, ["--csv"])


def run_sql_text(conn: StackConnection, sql: str) -> str:
    """Run ``sql`` (:func:`_run_sql`); return psql's tuples-only, unaligned
    stdout."""
    return _run_sql(conn, sql, ["-tAq"])


def run_sql_results(conn: StackConnection, sql: str) -> list:
    """Run ``sql`` (:func:`_run_sql`) and return every result it produced
    (:func:`amplifygen3.dbexec_core.parse_results`)."""
    return dbexec_core.run_results(
        lambda sql, format_args: _run_sql(
            conn, sql, format_args, user_sql=True
        ),
        sql,
    )


# --- pg_dump (db dump) -------------------------------------------------------


def run_pg_dump(conn: StackConnection, dump_args: List[str]) -> str:
    """Run ``pg_dump`` (:func:`_client`) and return the dump text.

    The dump is captured and returned as a string; the leaf decides whether to
    write it to a file or stdout. Raises :class:`LocalDbError` on a non-zero
    pg_dump exit (carrying its stderr).
    """
    # Untranslated messages, whatever the image sets, so a pg_dump error reads
    # as dbexec_core expects. An empty LC_ALL is ignored.
    client = _client(
        "pg_dump", conn, env_args=["-e", "LC_ALL=", "-e", "LC_MESSAGES=C"]
    )
    proc = _run_client(client, dump_args, 300)
    if proc.returncode != 0:
        raise LocalDbError(proc.stderr.strip() or "pg_dump failed")
    return proc.stdout


# --- interactive shell (db connect) ------------------------------------------


def _stdin_fd():
    """This process's standard input's descriptor, else None (closed)."""
    try:
        return sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return None


def psql_interactive(conn: StackConnection) -> int:
    """Open an interactive ``psql`` shell against the local DB; return its exit code.

    Runs the client with ``-it`` and inherits this process's stdio so the user
    gets a real psql prompt. :data:`CLIENT_USER` has no home to keep a history
    in, so none is kept, as in the one-shot container this replaced. Raises
    :class:`LocalDbError` only when Docker itself could not be launched, or the
    stack stopped (:func:`_fail_if_stack_stopped`).

    A SIGTERM or a hang-up (the terminal closing) reaches only this process,
    and the runtime forwards neither to the exec'd psql, which would keep its
    session, and any transaction it holds open, until the stack stops. Both
    raise KeyboardInterrupt here (:func:`forwards_termination`), which first
    ends psql in the stack: SIGINT cancels a running statement, as Ctrl-C
    does, then SIGTERM ends psql and its session. The runtime's client was
    killed before it could put the terminal's settings back, so this does.
    A SIGKILL cannot be caught, so it still leaves psql until the stack stops.
    """
    client = _client(
        "psql", conn, env_args=["-e", "PSQL_HISTORY=/dev/null"], tty=True
    )
    stdin = _stdin_fd()
    settings = _terminal_settings(stdin)
    try:
        with forwards_termination(ignore_repeats=True):
            try:
                # The terminal hands ^C to psql itself, which cancels the
                # statement.
                returncode = subprocess.run(
                    client.argv, env=client.env
                ).returncode
            except KeyboardInterrupt:
                _signal_client(client, ["INT", "TERM"])
                _restore_terminal(stdin, settings)
                raise
    except OSError as e:
        raise LocalDbError(f"Failed to launch {runtime_cli()}: {e}")
    # The shell's stderr went to the terminal: nothing tells a refused SQL.
    _fail_if_stack_stopped(returncode, "", client.container)
    return returncode
