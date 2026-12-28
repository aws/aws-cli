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
"""Shared preflight for the ``aws amplifygen3 local db`` leaves.

Every ``local db`` leaf (``query``/``lint``/``dump``/``connect``/``inspect``/
``report``) needs the same gate before it can touch Postgres: a scaffolded
project, a running local stack, Docker on PATH (the psql/pg_dump client runs in
the stack's container), and amplify_admin's connection, which the running
stack's gateway hands out (:func:`admin_connection`). Factored here so the
leaves stay thin and cannot drift in how they guard or resolve the connection --
the same reason :mod:`amplifygen3.local._config` centralises the endpoint
resolution the ``apply``/``seed`` leaves share.

``token`` needs no Docker, so it skips :func:`resolve_running_db` and asks the
gateway alone (:func:`admin_connection`): a stopped stack fails there.

The leaves reach the database only through a *target* (:class:`LocalDbTarget`
here; ``amplifygen3.backend.db._leaf.CloudDbTarget`` for the cloud
``backend db`` leaves). Each leaf's ``cmd_*`` takes an optional ``connect(out)``
factory returning a target, defaulting to :func:`connect_local`, so the cloud
leaves reuse the identical preflight-free logic, rendering and error mapping
with only the connection edge swapped.
"""

from awscli.customizations.amplifygen3.backend_core import dbexec_core
from awscli.customizations.amplifygen3.local import _db
from awscli.customizations.amplifygen3.local._config import (
    LOCAL_STATUS_HINT,
    load_config,
    not_initialized_error,
    project_name,
)
from awscli.customizations.amplifygen3.local._runtime import (
    require_runtime_answers,
)
from awscli.customizations.amplifygen3.local._shared import (
    container_running,
    stack_container_name,
)


def admin_connection(out, config):
    """amplify_admin's ``(parts, password)`` (:func:`_db.admin_connection`),
    or its failure as the leaf's error."""
    try:
        return _db.admin_connection(config)
    except _db.LocalConnectionError as e:
        out.error(e.kind, e.message, resolution=e.resolution)


def resolve_running_db(out):
    """Guard the preconditions for live DB access and return amplify_admin's
    :class:`_db.StackConnection`.

    The project must be scaffolded (amplify.local.json with ``project.name``),
    its stack container must be running (the clients run in it), so the container
    runtime must be installed and answer. ``out.error`` raises :class:`LocalCommandExit`, so this
    returns only once every precondition holds.
    """
    config = load_config()
    project = project_name(config)
    if project is None:
        not_initialized_error(out)

    container = stack_container_name(project)
    if not container_running(container):
        # container_running() is also False when the runtime is not installed or
        # does not answer (no daemon means no container): say so rather than call
        # the stack stopped. Asked only here, so a running stack pays no probe.
        require_runtime_answers(out, for_stack=True, down_kind="not_running")
        out.error(
            "not_running",
            "Local stack is not running.",
            resolution="Run 'aws amplifygen3 local run' first",
        )

    try:
        return _db.stack_connection(config, container)
    except _db.LocalConnectionError as e:
        out.error(e.kind, e.message, resolution=e.resolution)


# What a privilege error means here, appended to its message.
PRIVILEGE_NOTE = (
    "The local db commands log in as amplify_admin, the login a deployed backend's "
    "database uses, so they are refused what a deployed backend refuses: creating a "
    "schema with a reserved name, creating an extension not on the allowed list, "
    "and reading the auth schema, which holds the sign-in users, beyond the id, "
    "name, email, emailVerified and createdAt columns of auth.\"user\" (manage the "
    "users with 'aws amplifygen3 local backend user': create, list, get, edit or "
    "delete). They can create schemas of their own and extensions on the allowed "
    "list. They cannot switch to another role, such as authenticated or "
    "anon (SET ROLE is refused), so SQL cannot act as a signed-in user: to test row "
    "level security policies, call the Data API as the owner, as a second signed-in "
    "user and signed out."
)


class LocalDbTarget:
    """The running local stack's Postgres, as amplify_admin, reached with the
    clients in the stack's container (:func:`_db._client`).

    The target interface the ``db`` leaves and gen-types program against:
    ``run_sql_csv``, ``run_sql_results``, ``run_sql_text``, ``run_pg_dump``
    and ``interactive``, the ``error`` class
    those raise, the ``status_hint`` / ``db_command`` / ``token_command`` /
    ``pg_stat_statements_hint`` the leaves put in their error resolutions,
    ``dump_error_hint`` for a failed dump, and the ``login`` a dump keeps the
    default privileges of. The cloud target
    implements the same surface.
    """

    error = _db.LocalDbError
    status_hint = LOCAL_STATUS_HINT
    db_command = "aws amplifygen3 local db"
    token_command = "aws amplifygen3 local db token"
    # The role every `local db` client signs in as, the app's own login.
    login = _db.STACK_ADMIN_LOGIN
    # A stack that is up still fails the diagnostics that read pg_stat_statements
    # (the local image does not preload it), so the status hint would mislead.
    pg_stat_statements_hint = (
        "The local backend does not enable the pg_stat_statements extension that "
        "'calls' and 'outliers' read: the local image does not preload it, and a "
        "deployed backend does not offer it either. The other 'aws amplifygen3 local "
        "db inspect' diagnostics run."
    )

    def __init__(self, conn):
        self.conn = conn

    def run_sql_csv(self, sql):
        return self._explain_privilege_error(_db.run_sql_csv, sql)

    def run_sql_results(self, sql):
        return self._explain_privilege_error(_db.run_sql_results, sql)

    def run_sql_text(self, sql):
        return self._explain_privilege_error(_db.run_sql_text, sql)

    def _explain_privilege_error(self, run, *args):
        try:
            return run(self.conn, *args)
        except _db.LocalDbError as e:
            if dbexec_core.is_privilege_error(str(e)):
                raise _db.LocalDbError(f"{e}\n{PRIVILEGE_NOTE}") from e
            raise

    def run_pg_dump(self, dump_args):
        return _db.run_pg_dump(self.conn, dump_args)

    def dump_error_hint(self, message):
        # pg_dump runs in the stack's own container, so it is never older than
        # the server, and prints no SQLSTATE: its refusal is read from the text.
        return (
            PRIVILEGE_NOTE
            if "permission denied" in message
            else self.status_hint
        )

    def interactive(self):
        return _db.psql_interactive(self.conn)


def connect_local(out):
    """Default ``connect`` factory: preflight the local stack, return its target."""
    return LocalDbTarget(resolve_running_db(out))
