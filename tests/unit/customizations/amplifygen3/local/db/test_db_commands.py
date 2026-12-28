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
import argparse
import contextlib
import io
import json
import os
import shlex
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3 import db_commands_core, dbexec_core
from awscli.customizations.amplifygen3.error_kinds import exit_code_for_kind
from awscli.customizations.amplifygen3.local import _base, _db, _runtime
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.local.db import _leaf
from awscli.customizations.amplifygen3.local.db import (
    connect as connect_mod,
)
from awscli.customizations.amplifygen3.local.db import (
    dump as dump_mod,
)
from awscli.customizations.amplifygen3.local.db import (
    inspect as inspect_mod,
)
from awscli.customizations.amplifygen3.local.db import (
    lint as lint_mod,
)
from awscli.customizations.amplifygen3.local.db import (
    query as query_mod,
)
from awscli.customizations.amplifygen3.local.db import (
    report as report_mod,
)
from awscli.customizations.amplifygen3.local.db import (
    token as token_mod,
)
from tests.unit.customizations.amplifygen3 import pg_dump_output, psql_output
from tests.unit.customizations.amplifygen3.loopback_http import (
    LoopbackServer,
    QuietHandler,
)


class Args:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _capture(fn, out):
    """Run ``fn``, returning (stdout, stderr_error_dict_or_None, exit_code)."""
    stdout, stderr = io.StringIO(), io.StringIO()
    code = 0
    with (
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(stderr),
    ):
        try:
            fn()
        except LocalCommandExit as e:
            code = e.code
    err = None
    if stderr.getvalue().strip():
        try:
            err = json.loads(stderr.getvalue())["error"]
        except (ValueError, KeyError):
            err = {"raw": stderr.getvalue()}
    return stdout.getvalue(), err, code


class TestResolveRunningDb(unittest.TestCase):
    def setUp(self):
        self.out = Output(json_mode=True)

    def _run_err(self, config, running=True, docker=True):
        with (
            patch.object(_leaf, "load_config", return_value=config),
            patch.object(_leaf, "container_running", return_value=running),
            patch.object(
                _runtime.shutil,
                "which",
                return_value="docker" if docker else None,
            ),
            # An installed runtime answers `info`.
            patch.object(
                _runtime.subprocess,
                "run",
                return_value=MagicMock(returncode=0),
            ),
        ):
            return _capture(
                lambda: _leaf.resolve_running_db(self.out), self.out
            )

    def test_not_initialized(self):
        _, err, code = self._run_err({})
        self.assertEqual(err["kind"], "not_initialized")
        self.assertEqual(code, 253)

    def test_not_running(self):
        _, err, _ = self._run_err({"project": {"name": "demo"}}, running=False)
        self.assertEqual(err["kind"], "not_running")

    def test_docker_missing(self):
        # Docker missing must be reported as container_runtime_not_found even when the
        # container also appears down -- container_running() itself returns
        # False when docker is absent, so the runtime is asked before the stack is
        # called stopped.
        _, err, _ = self._run_err(
            {"project": {"name": "demo"}}, running=False, docker=False
        )
        self.assertEqual(err["kind"], "container_runtime_not_found")

    def _resolve(self, admin_connection):
        cfg = {"project": {"name": "demo"}, "local": {"db_port": 5544}}
        with (
            patch.object(_leaf, "load_config", return_value=cfg),
            patch.object(_leaf, "container_running", return_value=True),
            patch.object(_runtime.shutil, "which", return_value="docker"),
            patch.object(
                _db, "admin_connection", side_effect=admin_connection
            ),
        ):
            return _capture(
                lambda: _leaf.resolve_running_db(self.out), self.out
            )

    def test_resolves_amplify_admins_url_and_password(self):
        parts = {
            "host": "localhost",
            "port": 55432,
            "user": "amplify_admin",
            "database": "amplify",
        }
        with (
            patch.object(
                _leaf,
                "load_config",
                return_value={"project": {"name": "demo"}},
            ),
            patch.object(_leaf, "container_running", return_value=True),
            patch.object(_runtime.shutil, "which", return_value="docker"),
            patch.object(_db, "admin_connection", return_value=(parts, "pw")),
        ):
            conn = _leaf.resolve_running_db(self.out)
        self.assertEqual(
            conn,
            _db.StackConnection(
                "amplify_demo",
                "postgresql://amplify_admin@127.0.0.1:5432/amplify",
                "pw",
            ),
        )

    def test_the_gateways_failure_is_the_leafs_error(self):
        def refuse(config):
            raise _db.LocalConnectionError(
                "image_too_old", "older", "local run --rebuild"
            )

        _, err, code = self._resolve(refuse)
        self.assertEqual(
            (err["kind"], err["resolution"], code),
            ("image_too_old", "local run --rebuild", 255),
        )


class _GatewayServer(LoopbackServer):
    """A loopback stand-in for the local gateway's GET /mgmt/database-connection:
    answers every GET with ``status`` and ``body`` (JSON, or raw bytes), and
    records each request's (method, path, Host). ``declared_length`` sends a
    longer Content-Length than the body, as a server that dies mid-answer
    does. With ``status`` None it writes ``body`` alone, which is not HTTP."""

    def __init__(self, status, body, *, declared_length=None, headers=None):
        requests = self.requests = []
        payload = (
            body if isinstance(body, bytes) else json.dumps(body).encode()
        )

        class Handler(QuietHandler):
            def do_GET(self):
                requests.append(("GET", self.path, self.headers.get("Host")))
                if status is not None:
                    self.send_response(status)
                    for name, value in (headers or {}).items():
                        self.send_header(name, value)
                    self.send_header("Content-Type", "application/json")
                    self.send_header(
                        "Content-Length", str(declared_length or len(payload))
                    )
                    self.end_headers()
                self.wfile.write(payload)

        super().__init__(Handler)


# What a current image's gateway answers: the deployed app's login, on the
# host-published port `local run` passed in, with the stack's password.
_CONN = _db.StackConnection("amplify_demo", "url", "pw")

_ADMIN = {
    "port": 55432,
    "user": "amplify_admin",
    "database": "amplify",
    "password": "pw/1 x",
}
_ADMIN_URI = "postgresql://amplify_admin:pw%2F1%20x@localhost:55432/amplify"
_GATEWAY_NOT_FOUND = {
    "code": "NOT_FOUND",
    "details": None,
    "hint": None,
    "message": "no such route; the data API is under /rest and auth under /auth",
}


class TestToken(unittest.TestCase):
    """``local db token`` prints amplify_admin's connection, read from the
    running stack's gateway, and fails when the gateway cannot give it."""

    def _run(
        self,
        gateway_port,
        *,
        output="text",
        query="data.uri",
        json_mode=None,
        password=_ADMIN["password"],
        recorded_port=None,
    ):
        """Run token; by default as a script asks for the bare URL
        (--output text --query data.uri)."""
        config = {
            "local": {
                "endpoint": f"http://localhost:{gateway_port}",
                "port": recorded_port or gateway_port,
                "db_url": "postgresql://amplify_admin@localhost:5544/amplify",
                "db_port": 5544,
            }
        }
        parsed_globals = argparse.Namespace(
            output=output,
            query=jmespath.compile(query) if query else None,
            color="auto",
        )
        out = Output(json_mode=json_mode, parsed_globals=parsed_globals)
        stdout, stderr = io.StringIO(), io.StringIO()
        code = 0
        with (
            patch.object(token_mod, "load_config", return_value=config),
            patch.object(_db, "get_local_db_password", return_value=password),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                token_mod.cmd_db_token(Args(), out)
            except LocalCommandExit as e:
                code = e.code
        return stdout.getvalue(), stderr.getvalue(), code

    def _error(self, stdout, stderr, code):
        """The structured error, after checking nothing reached stdout and the
        exit code is its kind's."""
        error = json.loads(stderr)["error"]
        self.assertEqual(
            (stdout, code), ("", exit_code_for_kind(error["kind"]))
        )
        return error

    def test_every_view_prints_the_gateways_amplify_admin_login(self):
        with _GatewayServer(200, _ADMIN) as gw:
            uri, uri_err, _ = self._run(gw.port)
            raw, json_err, _ = self._run(gw.port, output="json", query=None)
            piped, piped_err, _ = self._run(gw.port, output=None, query=None)
            psql, psql_err, _ = self._run(
                gw.port, output=None, query=None, json_mode=False
            )
        self.assertEqual(uri, _ADMIN_URI + "\n")
        record = {**_ADMIN, "host": "localhost", "uri": _ADMIN_URI}
        self.assertEqual(json.loads(raw), {"ok": True, "data": record})
        # A pipe gets what a terminal does: the psql command, not the record
        # (whose password the psql view keeps out of the text). --output json
        # is how a script asks for the record.
        self.assertEqual(piped, psql)
        # psql: the password travels shell-quoted in PGPASSWORD, never on the argv.
        self.assertIn(
            f"PGPASSWORD={shlex.quote(_ADMIN['password'])} psql -h localhost "
            "-p 55432 -U amplify_admin -d amplify",
            psql,
        )
        self.assertNotIn(
            _ADMIN["password"],
            psql.replace(f"PGPASSWORD={shlex.quote(_ADMIN['password'])}", ""),
        )
        self.assertEqual((uri_err, json_err, piped_err, psql_err), ("",) * 4)
        # Asked on the IPv4 loopback, as `local status` probes, addressed to
        # localhost, which the route's Host guard accepts.
        self.assertEqual(
            gw.requests,
            [("GET", "/mgmt/database-connection", f"localhost:{gw.port}")] * 4,
        )

    def test_query_picks_fields_of_the_record(self):
        with _GatewayServer(200, _ADMIN) as gw:
            picked, stderr, code = self._run(
                gw.port, output="json", query="data.{user: user, port: port}"
            )
        self.assertEqual((stderr, code), ("", 0))
        self.assertEqual(
            json.loads(picked), {"user": "amplify_admin", "port": 55432}
        )

    def test_output_yaml_renders_the_record(self):
        with _GatewayServer(200, _ADMIN) as gw:
            stdout, _, code = self._run(
                gw.port, output="yaml", query="data.port"
            )
        self.assertEqual((stdout, code), ("55432\n", 0))

    def test_the_password_never_goes_through_a_proxy(self):
        # The answer carries the stack's password; an http_proxy without a
        # no_proxy for 127.0.0.1 must not see it.
        with (
            _GatewayServer(200, _ADMIN) as gw,
            patch.dict(
                os.environ,
                {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""},
            ),
        ):
            stdout, stderr, code = self._run(gw.port)
        self.assertEqual((stdout, stderr, code), (_ADMIN_URI + "\n", "", 0))

    def test_a_gateway_without_the_route_is_not_this_stack(self):
        # Every image `run` starts serves the route, so a 404 is another server's.
        with _GatewayServer(404, _GATEWAY_NOT_FOUND) as gw:
            error = self._error(*self._run(gw.port))
        self.assertEqual(error["kind"], "not_running")
        self.assertIn("HTTP 404", error["message"])
        self.assertIn(
            "aws amplifygen3 local run --rebuild", error["resolution"]
        )

    def test_a_stopped_stack_fails_not_running(self):
        # Nothing listens on port 1, as for a stopped stack.
        error = self._error(*self._run(1))
        self.assertEqual(error["kind"], "not_running")
        self.assertIn("not running", error["message"])
        self.assertIn("aws amplifygen3 local run", error["resolution"])

    def test_another_projects_stack_on_the_port_is_refused(self):
        # A stopped project's recorded port can be held by another project's
        # stack, whose gateway hands out ITS login; the password tells them apart.
        with _GatewayServer(200, _ADMIN) as gw:
            stdout, stderr, code = self._run(gw.port, password="mine")
        error = self._error(stdout, stderr, code)
        self.assertIn("another app", error["message"])
        self.assertNotIn(_ADMIN["password"], stderr)

    def test_a_refusal_shows_the_gateways_message(self):
        for status, body, message in (
            (
                403,
                {"error": "forbidden_host", "message": "only localhost"},
                "only localhost",
            ),
            (503, {"error": "run local run again"}, "run local run again"),
        ):
            with _GatewayServer(status, body) as gw:
                error = self._error(*self._run(gw.port))
            self.assertEqual(
                (error["kind"], error["message"]), (f"http_{status}", message)
            )
            self.assertIn("local status", error["resolution"])

    def test_a_server_that_is_not_the_stack_fails_without_echoing_it(self):
        # A dev server that took a stopped stack's port, or an answer that is
        # not the route's.
        password = _ADMIN["password"].encode()
        for status, body in (
            (404, b"<html>Not Found</html>"),
            (500, {"error": "boom"}),
            (503, b"<html>unavailable " + password + b"</html>"),
            (200, b"<html>" + password + b"</html>"),
            (200, [_ADMIN]),
            (200, {**_ADMIN, "port": "55432"}),
            (200, {**_ADMIN, "port": True}),
            (200, {**_ADMIN, "user": ""}),
            (200, {k: v for k, v in _ADMIN.items() if k != "database"}),
        ):
            with _GatewayServer(status, body) as gw:
                stdout, stderr, code = self._run(gw.port)
            error = self._error(stdout, stderr, code)
            self.assertIn(
                "did not answer as this app's local stack",
                error["message"],
                body,
            )
            self.assertIn("local status", error["resolution"])
            self.assertNotIn(_ADMIN["password"], stderr)

    def test_a_cut_short_answer_fails_not_running(self):
        # A server that dies mid-answer: http.client raises IncompleteRead,
        # which is not an OSError, reading the 200's body or the error's.
        for status, body in ((200, _ADMIN), (503, {"error": "run local run"})):
            with _GatewayServer(status, body, declared_length=500) as gw:
                stdout, stderr, code = self._run(gw.port)
            self.assertEqual(
                self._error(stdout, stderr, code)["kind"],
                "not_running",
                status,
            )
            self.assertNotIn(_ADMIN["password"], stderr)

    def test_a_server_that_does_not_speak_http_fails_not_running(self):
        # A line that is not an HTTP status line: http.client raises
        # BadStatusLine, which is not an OSError.
        with _GatewayServer(None, b"garbage\r\n") as gw:
            error = self._error(*self._run(gw.port))
        self.assertEqual(error["kind"], "not_running")

    def test_the_gateway_is_the_one_the_endpoint_names(self):
        # The local leaves that call the gateway (apply, seed, user) use
        # local.endpoint; a stale local.port does not send this one elsewhere.
        with _GatewayServer(200, _ADMIN) as gw:
            stdout, stderr, code = self._run(gw.port, recorded_port=1)
        self.assertEqual((stdout, stderr, code), (_ADMIN_URI + "\n", "", 0))

    def test_a_project_without_its_password_is_refused(self):
        # Without it the answering stack cannot be told from another project's.
        with _GatewayServer(200, _ADMIN) as gw:
            error = self._error(*self._run(gw.port, password=None))
        self.assertIn("no local database password", error["message"])
        self.assertEqual(gw.requests, [])

    def test_a_redirect_is_not_followed(self):
        with (
            _GatewayServer(200, _ADMIN) as elsewhere,
            _GatewayServer(
                302,
                b"",
                headers={"Location": f"http://127.0.0.1:{elsewhere.port}/"},
            ) as gw,
        ):
            error = self._error(*self._run(gw.port))
        self.assertIn("(HTTP 302)", error["message"])
        self.assertEqual(elsewhere.requests, [])

    def test_an_unreadable_error_body_is_an_empty_one(self):
        class Unreadable:
            def read(self):
                raise ConnectionResetError("reset mid-body")

        self.assertEqual(_db._error_body(Unreadable()), {})

    def test_no_recorded_stack_fails_not_running(self):
        out = Output(json_mode=True)
        with patch.object(token_mod, "load_config", return_value={}):
            _, err, code = _capture(
                lambda: token_mod.cmd_db_token(Args(), out), out
            )
        self.assertEqual((err["kind"], code), ("not_running", 253))

    def test_there_is_no_superuser_or_format_flag(self):
        # The cloud has no superuser login to hand out, so neither does local;
        # --output and --query choose what is printed.
        self.assertEqual(token_mod.LocalDbTokenCommand.ARG_TABLE, [])


class TestConnect(unittest.TestCase):
    def test_json_mode_is_interactive_only(self):
        out = Output(json_mode=True)
        _, err, code = _capture(
            lambda: connect_mod.cmd_db_connect(Args(), out), out
        )
        self.assertEqual(err["kind"], "interactive_only")
        self.assertEqual(code, 252)

    def test_interactive_only_names_db_query_to_run_sql(self):
        # A script that wanted one statement
        # needs `db query`; `db token` alone points it at a host psql.
        out = Output(json_mode=True)
        _, err, code = _capture(
            lambda: connect_mod.cmd_db_connect(Args(), out), out
        )
        self.assertEqual((err["kind"], code), ("interactive_only", 252))
        resolution = err.get("resolution", "")
        self.assertIn("'aws amplifygen3 local db query", resolution)
        self.assertIn(
            "'aws amplifygen3 local db token --output json'", resolution
        )

    def test_help_names_db_query_to_run_sql(self):
        with patch.object(_runtime, "load_config", return_value={}):
            text = connect_mod.LocalDbConnectCommand(None).DESCRIPTION
        self.assertIn('``aws amplifygen3 local db query``', text)
        self.assertIn('``aws amplifygen3 local db token``', text)

    def test_output_on_a_terminal_is_interactive_only(self):
        # Asking for machine-readable output asks for something a psql shell
        # cannot give, on a terminal too, as the cloud `db connect` answers
        # (backend test_db.py TestConnect). Without --output, a terminal
        # still gets the shell (test_returns_psql_exit_code).
        stdout, stderr = _Terminal(), io.StringIO()
        parsed_globals = argparse.Namespace(
            output="json", query=None, color="auto"
        )
        with (
            patch.object(_base, "require_runtime"),
            patch.object(_db, "psql_interactive") as shell,
            patch("sys.stdout", stdout),
            patch("sys.stderr", stderr),
        ):
            rc = connect_mod.LocalDbConnectCommand(MagicMock())._run_main(
                Args(), parsed_globals
            )
        self.assertEqual((rc, stdout.getvalue()), (252, ""))
        self.assertEqual(
            json.loads(stderr.getvalue())["error"]["kind"], "interactive_only"
        )
        shell.assert_not_called()

    def test_without_a_terminal_it_is_interactive_only(self):
        # A pipe or a redirect has no shell to attach, with or without
        # --output: the shell is not started and the error says why.
        out = Output(json_mode=False)
        with patch.object(_db, "psql_interactive") as shell:
            _, err, code = _capture(
                lambda: connect_mod.cmd_db_connect(Args(), out), out
            )
        self.assertEqual(code, 252)
        shell.assert_not_called()
        self.assertIn("needs a terminal", err["raw"])
        self.assertIn("local db token --output json", err["raw"])

    def test_returns_psql_exit_code(self):
        out = Output(json_mode=False)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "psql_interactive", return_value=7),
            patch("sys.stdout", _Terminal()),
        ):
            self.assertEqual(connect_mod.cmd_db_connect(Args(), out), 7)

    def test_the_shell_is_amplify_admins_with_no_session_options(self):
        # amplify_admin's own settings start it in its own role, as deployed.
        out = Output(json_mode=False)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "psql_interactive", return_value=0) as shell,
            patch("sys.stdout", _Terminal()),
        ):
            connect_mod.cmd_db_connect(Args(), out)
        self.assertEqual(shell.call_args, ((_CONN,), {}))


def _prints(*results):
    """A ``_db._run_sql`` stand-in printing ``results`` (psql_output.unaligned)."""

    def run(conn, sql, format_args, user_sql=False):
        return psql_output.unaligned(format_args, *results)

    return run


def _answers(csv_text):
    """A ``_db._run_sql`` stand-in that answers ``csv_text`` as psql prints it."""

    def run(conn, sql, format_args, user_sql=False):
        return psql_output.from_csv(format_args, csv_text)

    return run


class TestQuery(unittest.TestCase):
    def test_no_sql_errors(self):
        out = Output(json_mode=True)
        _, err, _ = _capture(
            lambda: query_mod.cmd_db_query(Args(sql=None, file=None), out), out
        )
        self.assertEqual(err["kind"], "no_sql")

    def test_runs_sql_and_renders_json(self):
        out = Output(json_mode=True)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "_run_sql", side_effect=_answers("a,b\n1,2\n")),
        ):
            stdout, _, _ = _capture(
                lambda: query_mod.cmd_db_query(
                    Args(sql="select 1", file=None), out
                ),
                out,
            )
        self.assertEqual(json.loads(stdout), [{"a": "1", "b": "2"}])

    def test_runs_with_no_session_options(self):
        # amplify_admin's own settings start the session in its own role, so
        # nothing switches the role.
        out = Output(json_mode=True)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                _db, "_run_sql", side_effect=_answers("a\n1\n")
            ) as run,
        ):
            _capture(
                lambda: query_mod.cmd_db_query(
                    Args(sql="create schema private", file=None), out
                ),
                out,
            )
        self.assertNotIn("pgoptions", run.call_args.kwargs)

    def test_runs_the_sql_as_user_sql(self):
        # User SQL may read standard input (COPY ... FROM STDIN).
        out = Output(json_mode=True)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                _db, "_run_sql", side_effect=_answers("a\n1\n")
            ) as run,
        ):
            _capture(
                lambda: query_mod.cmd_db_query(
                    Args(sql="select 1 as a", file=None), out
                ),
                out,
            )
        self.assertTrue(run.call_args.kwargs["user_sql"])

    def test_reads_from_file(self):
        out = Output(json_mode=True)
        seen = {}

        def fake_run(conn, sql, format_args, user_sql=False):
            # Record the SQL and answer as psql would, so the round-trip
            # (parse_results + render_rows) is actually exercised.
            seen["sql"] = sql
            return psql_output.from_csv(format_args, "x\n1\n")

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "q.sql")
            with open(p, "w") as f:
                f.write("select 42")
            with (
                patch.object(_leaf, "resolve_running_db", return_value=_CONN),
                patch.object(_db, "_run_sql", side_effect=fake_run),
            ):
                stdout, _, _ = _capture(
                    lambda: query_mod.cmd_db_query(
                        Args(sql=None, file=p), out
                    ),
                    out,
                )
        self.assertEqual(seen["sql"], "select 42")
        self.assertEqual(json.loads(stdout), [{"x": "1"}])

    def test_missing_file_errors(self):
        out = Output(json_mode=True)
        _, err, _ = _capture(
            lambda: query_mod.cmd_db_query(
                Args(sql=None, file="/no/such.sql"), out
            ),
            out,
        )
        self.assertEqual(err["kind"], "file_not_found")

    def test_sql_error_surfaces(self):
        out = Output(json_mode=True)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                _db,
                "_run_sql",
                side_effect=_db.LocalDbError("boom"),
            ),
        ):
            _, err, _ = _capture(
                lambda: query_mod.cmd_db_query(Args(sql="x", file=None), out),
                out,
            )
        self.assertEqual(err["kind"], "sql_error")
        self.assertIn("local status", err["resolution"])

    def test_sql_the_database_refused_does_not_blame_the_stack(self):
        out = Output(json_mode=True)
        refused = _db.LocalDbError(
            'ERROR:  42P01: relation "no_such_table_repro" does not exist'
        )
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "_run_sql", side_effect=refused),
        ):
            _, err, _ = _capture(
                lambda: query_mod.cmd_db_query(
                    Args(sql="select * from no_such_table_repro", file=None),
                    out,
                ),
                out,
            )
        self.assertEqual(err["kind"], "sql_error")
        self.assertNotIn("local status", err["resolution"])
        self.assertIn("SQLSTATE 42P01", err["resolution"])

    def test_privilege_error_hint_does_not_blame_the_stack(self):
        out = Output(json_mode=True)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                _db,
                "_run_sql",
                side_effect=_db.LocalDbError(
                    "ERROR:  42501: permission denied for table user"
                ),
            ),
        ):
            _, err, _ = _capture(
                lambda: query_mod.cmd_db_query(
                    Args(sql='select email from auth."user"', file=None),
                    out,
                ),
                out,
            )
        self.assertEqual(err["kind"], "sql_error")
        self.assertIn(_leaf.PRIVILEGE_NOTE, err["message"])
        self.assertEqual(err["resolution"], "Check your SQL.")

    def test_a_refused_role_switch_points_at_the_data_api(self):
        # amplify_admin cannot SET ROLE authenticated, locally as deployed,
        # so a policy is tested through the Data API, as its users.
        out = Output(json_mode=True)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                _db,
                "_run_sql",
                side_effect=_db.LocalDbError(
                    'ERROR:  42501: permission denied to set role "authenticated"'
                ),
            ),
        ):
            _, err, _ = _capture(
                lambda: query_mod.cmd_db_query(
                    Args(
                        sql="begin; set local role authenticated; select 1; "
                        "rollback;",
                        file=None,
                    ),
                    out,
                ),
                out,
            )
        self.assertEqual(err["kind"], "sql_error")
        self.assertIn("permission denied to set role", err["message"])
        self.assertIn(
            "cannot switch to another role, such as authenticated or anon",
            err["message"],
        )
        self.assertIn(
            "call the Data API as the owner, as a second signed-in user and "
            "signed out",
            err["message"],
        )


class TestBothPrivilegeNotesSayHowToTestPolicies(unittest.TestCase):
    """The local and the cloud db commands log in as the same role, so a
    refused role switch tells the user the same way to test a policy."""

    def test_both_notes_point_at_the_data_api(self):
        from awscli.customizations.amplifygen3.backend import _db as cloud_db

        for name, note in (
            ("local", _leaf.PRIVILEGE_NOTE),
            ("cloud", cloud_db.CLOUD_PRIVILEGE_NOTE),
        ):
            with self.subTest(target=name):
                self.assertIn(
                    "so SQL cannot act as a signed-in user: to test row level "
                    "security policies, call the Data API as the owner, as a "
                    "second signed-in user and signed out",
                    note,
                )


class TestQueryResultSets(unittest.TestCase):
    """db query reads every result of multi-statement SQL apart."""

    _PRIVACY_CHECK = (
        "BEGIN",
        "SET",
        (["id", "is_taken"], [["901", "t"], ["902", "f"]]),
        (["parent_email"], []),
        "RESET",
        (["parent_id", "parent_email"], [["p1", "p1@x.com"]]),
        "ROLLBACK",
    )

    def _query(self, results, json_mode=True, **args):
        out = Output(json_mode=json_mode)
        args = {"sql": "select 1", "file": None, **args}
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                _db, "_run_sql", side_effect=_prints(*results)
            ) as run,
        ):
            stdout, err, code = _capture(
                lambda: query_mod.cmd_db_query(Args(**args), out), out
            )
        self.run_args = run.call_args
        return stdout, err, code

    def test_several_result_sets_fail_closed_without_all_results(self):
        stdout, err, code = self._query(self._PRIVACY_CHECK)
        self.assertEqual(stdout, "")
        self.assertNotEqual(code, 0)
        self.assertEqual(err["kind"], "multiple_result_sets")
        self.assertIn("3 result sets", err["message"])
        self.assertIn("--all-results", err["resolution"])
        self.assertNotIn("--format", err["resolution"])

    def test_all_results_gives_each_its_own_columns_and_rows(self):
        stdout, _, _ = self._query(self._PRIVACY_CHECK, all_results=True)
        self.assertEqual(
            json.loads(stdout),
            [
                {"result": 1, "command": "BEGIN"},
                {"result": 2, "command": "SET"},
                {
                    "result": 3,
                    "columns": ["id", "is_taken"],
                    "rows": [
                        {"id": "901", "is_taken": "t"},
                        {"id": "902", "is_taken": "f"},
                    ],
                    "rowCount": 2,
                },
                # The empty result set the privacy check turns on is its own entry.
                {
                    "result": 4,
                    "columns": ["parent_email"],
                    "rows": [],
                    "rowCount": 0,
                },
                {"result": 5, "command": "RESET"},
                {
                    "result": 6,
                    "columns": ["parent_id", "parent_email"],
                    "rows": [{"parent_id": "p1", "parent_email": "p1@x.com"}],
                    "rowCount": 1,
                },
                {"result": 7, "command": "ROLLBACK"},
            ],
        )

    def test_command_tags_around_one_result_set_keep_the_flat_rows(self):
        stdout, _, _ = self._query(
            ("BEGIN", (["a"], [["1"]]), "ROLLBACK"),
        )
        self.assertEqual(json.loads(stdout), [{"a": "1"}])

    def test_duplicate_column_names_are_an_error_in_json_only(self):
        dup = ((["a", "a"], [["first", "second"]]),)
        _, err, _ = self._query(dup)
        self.assertEqual(err["kind"], "duplicate_columns")
        self.assertNotIn("--format", err["resolution"])
        table, _, code = self._query(dup, json_mode=False)
        self.assertEqual(code, 0)
        self.assertIn("first", table)
        self.assertIn("second", table)

    def test_table_prints_every_result_set_with_its_own_count(self):
        stdout, _, _ = self._query(
            ((["a"], [["1"]]), (["b"], [["2"]])),
            json_mode=False,
        )
        self.assertEqual(stdout, "a\n-\n1\n(1 row)\n\nb\n-\n2\n(1 row)\n")

    def test_an_all_null_row_is_a_row(self):
        stdout, _, _ = self._query(((["x"], [[None]]),))
        self.assertEqual(json.loads(stdout), [{"x": None}])
        table, _, _ = self._query(((["x"], [[None]]),), json_mode=False)
        self.assertIn("(1 row)", table)

    def test_null_is_null_and_empty_text_is_empty(self):
        stdout, _, _ = self._query(((["e", "n"], [["", None]]),))
        self.assertEqual(json.loads(stdout), [{"e": "", "n": None}])

    def test_runs_as_one_psql_call_in_the_result_set_format(self):
        self._query(self._PRIVACY_CHECK, all_results=True)
        _, sql, format_args = self.run_args.args
        self.assertEqual(sql, "select 1")
        self.assertIn("--field-separator-zero", format_args)

    def test_output_it_cannot_read_is_an_error_not_a_guess(self):
        out = Output(json_mode=True)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                dbexec_core,
                "parse_results",
                side_effect=dbexec_core.ResultParseError("bad"),
            ),
            patch.object(_db, "_run_sql", return_value=""),
        ):
            stdout, err, _ = _capture(
                lambda: query_mod.cmd_db_query(
                    Args(sql="copy t to stdout", file=None), out
                ),
                out,
            )
        self.assertEqual(stdout, "")
        self.assertEqual(err["kind"], "unreadable_result")


class _Terminal(io.StringIO):
    """A captured stdout that reports itself as a terminal."""

    def isatty(self):
        return True


class TestQueryGlobalOutput(unittest.TestCase):
    """``local db query`` follows the global ``--output`` and ``--query``,
    on a terminal too, as the cloud ``db query`` does."""

    _CSV = "a,b\n1,2\n3,4\n"
    _ROWS = [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}]

    def _run(self, output=None, query=None, terminal=True, **args):
        """Run the command; return (rc, stdout, stderr). stdout is a terminal
        unless ``terminal`` is False, which is a pipe or a redirect."""
        stdout, stderr = (
            (_Terminal() if terminal else io.StringIO()),
            io.StringIO(),
        )
        session = MagicMock()
        session.get_config_variable.return_value = None
        parsed_globals = argparse.Namespace(
            output=output, query=query, color="auto"
        )
        parsed_args = Args(
            **{"sql": "select 1", "file": None, "all_results": False, **args}
        )
        with (
            patch.object(_base, "require_runtime"),
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "_run_sql", side_effect=_answers(self._CSV)),
            patch("sys.stdout", stdout),
            patch("sys.stderr", stderr),
        ):
            rc = query_mod.LocalDbQueryCommand(session)._run_main(
                parsed_args, parsed_globals
            )
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_a_pipe_gets_the_table_the_terminal_gets(self):
        # The cloud ``db query`` prints the table whatever stdout is. A piped
        # ``local db query`` used to print JSON, so the two differed.
        _, on_terminal, _ = self._run()
        rc, piped, stderr = self._run(terminal=False)
        self.assertEqual(rc, 0)
        self.assertEqual(piped, on_terminal)
        self.assertEqual(stderr, "")
        with self.assertRaises(ValueError):
            json.loads(piped)
        self.assertIn("(2 rows)", piped)

    def test_a_pipe_with_output_json_gets_the_rows_as_json(self):
        rc, stdout, _ = self._run(output="json", terminal=False)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), self._ROWS)

    def test_a_pipe_with_query_gets_the_filtered_rows(self):
        rc, stdout, _ = self._run(
            query=jmespath.compile("[].a"), terminal=False
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), ["1", "3"])

    def test_a_pipe_with_output_text_prints_tab_separated_rows(self):
        rc, stdout, _ = self._run(output="text", terminal=False)
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "1\t2\n3\t4\n")

    def test_output_json_prints_the_rows_as_json_on_a_terminal(self):
        rc, stdout, stderr = self._run(output="json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), self._ROWS)
        self.assertEqual(stderr, "")

    def test_query_filters_the_rows(self):
        rc, stdout, _ = self._run(query=jmespath.compile("[].a"))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), ["1", "3"])

    def test_query_with_output_json_filters_the_rows(self):
        rc, stdout, _ = self._run(
            output="json", query=jmespath.compile("length(@)")
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), 2)

    def test_all_results_json_follows_query(self):
        rc, stdout, _ = self._run(
            output="json",
            all_results=True,
            query=jmespath.compile("length(@)"),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout), 1)

    def test_without_output_or_query_a_terminal_still_gets_the_table(self):
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "_run_sql", side_effect=_answers(self._CSV)),
        ):
            table, _, _ = _capture(
                lambda: query_mod.cmd_db_query(
                    Args(sql="select 1", file=None),
                    Output(json_mode=False),
                ),
                None,
            )
        rc, stdout, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, table)

    def test_output_yaml_renders_the_rows_as_yaml(self):
        rc, stdout, _ = self._run(output="yaml")
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "- a: '1'\n  b: '2'\n- a: '3'\n  b: '4'\n")

    def test_output_text_prints_tab_separated_rows(self):
        rc, stdout, _ = self._run(output="text")
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "1\t2\n3\t4\n")

    def test_there_is_no_format_flag(self):
        self.assertNotIn(
            "format",
            [a["name"] for a in query_mod.LocalDbQueryCommand.ARG_TABLE],
        )

    def test_an_error_goes_to_stderr_and_leaves_stdout_empty(self):
        rc, stdout, stderr = self._run(output="json", sql=None)
        self.assertEqual(rc, 252)
        self.assertEqual(stdout, "")
        self.assertEqual(json.loads(stderr)["error"]["kind"], "no_sql")


class TestAPipeGetsWhatATerminalGets(unittest.TestCase):
    """No ``local db`` command prints JSON because stdout is a pipe.

    As the cloud ``db`` commands do, they print for a person unless
    ``--output`` or ``--query`` asks for a document, so the same command
    piped or not gives the same text.
    """

    _COMMANDS = (
        query_mod.LocalDbQueryCommand,
        inspect_mod.LocalDbInspectCommand,
        lint_mod.LocalDbLintCommand,
        token_mod.LocalDbTokenCommand,
        dump_mod.LocalDbDumpCommand,
        connect_mod.LocalDbConnectCommand,
        report_mod.LocalDbReportCommand,
    )

    @staticmethod
    def _out(output=None, query=None, **options):
        """An Output as ``LocalBaseCommand`` builds it for a leaf."""
        session = MagicMock()
        session.get_config_variable.return_value = None
        parsed_globals = argparse.Namespace(
            output=output, query=query, color="auto"
        )
        return Output(
            parsed_globals=parsed_globals, session=session, **options
        )

    def test_a_pipe_alone_does_not_ask_for_json(self):
        for command in self._COMMANDS:
            with self.subTest(command.__name__):
                with patch("sys.stdout", io.StringIO()):
                    out = self._out(**command.OUTPUT_OPTIONS)
                self.assertFalse(out.json_mode)

    def test_output_and_query_ask_for_json_on_a_pipe(self):
        with patch("sys.stdout", io.StringIO()):
            self.assertTrue(self._out(output="json").json_mode)
            self.assertTrue(self._out(query=jmespath.compile("[]")).json_mode)

    def test_inspect_prints_the_table(self):
        out = self._out()
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                _db, "run_sql_csv", return_value="pid,state\n42,active\n"
            ),
        ):
            stdout, err, code = _capture(
                lambda: inspect_mod.cmd_db_inspect(Args(name="locks"), out),
                out,
            )
        self.assertEqual((err, code), (None, 0))
        self.assertIn("pid", stdout)
        self.assertIn("(1 row)", stdout)
        with self.assertRaises(ValueError):
            json.loads(stdout)

    def test_lint_prints_the_table(self):
        out = self._out()
        csv = {
            "pg_extension": "present\n1\n",
            "plpgsql_check_function_tb": (
                "schema,object,line,level,message\npublic,f,1,warning,bad\n"
            ),
        }

        def fake_run(conn, sql):
            return next((c for needle, c in csv.items() if needle in sql), "")

        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "run_sql_csv", side_effect=fake_run),
        ):
            stdout, err, code = _capture(
                lambda: lint_mod.cmd_db_lint(
                    Args(schema=None, level="warning", fail_on=None), out
                ),
                out,
            )
        self.assertEqual((err, code), (None, 0))
        self.assertIn("bad", stdout)
        with self.assertRaises(ValueError):
            json.loads(stdout)

    def test_dump_writes_the_dump_itself_not_a_json_envelope(self):
        # `local db dump > dump.sql` is a redirect: the file must be the SQL.
        args = Args(
            output_file=None, data_only=False, schema=None, exclude=None
        )
        for output, expected in (
            (None, "-- DUMP\n"),
            ("json", None),
        ):
            with self.subTest(output=output):
                out = self._out(output=output)
                with (
                    patch.object(
                        _leaf, "resolve_running_db", return_value=_CONN
                    ),
                    patch.object(_db, "run_pg_dump", return_value="-- DUMP\n"),
                ):
                    stdout, _, _ = _capture(
                        lambda: dump_mod.cmd_db_dump(args, out), out
                    )
                if expected is not None:
                    self.assertEqual(stdout, expected)
                else:
                    self.assertEqual(
                        json.loads(stdout),
                        {"ok": True, "data": {"dump": "-- DUMP\n"}},
                    )

    def test_the_help_does_not_say_a_pipe_gets_json(self):
        for command in self._COMMANDS:
            with self.subTest(command.__name__):
                text = " ".join(command.DESCRIPTION.split())
                self.assertNotIn("piped", text)

    def test_the_query_help_says_what_the_cloud_help_says(self):
        text = " ".join(query_mod.LocalDbQueryCommand.DESCRIPTION.split())
        self.assertIn(
            "Prints a table; with --output or --query, prints the rows in the "
            "--output format (JSON by default), filtered by --query.",
            text,
        )


class TestLint(unittest.TestCase):
    def _run(self, out, csv_by_sql, args):
        """Patch resolve + run_sql_csv, dispatching CSV per SQL substring."""

        def fake_run(conn, sql):
            for needle, csv in csv_by_sql.items():
                if needle in sql:
                    return csv
            return ""

        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "run_sql_csv", side_effect=fake_run),
        ):
            return _capture(lambda: lint_mod.cmd_db_lint(args, out), out)

    def test_plpgsql_check_path(self):
        out = Output(json_mode=True)
        csv = {
            "pg_extension": "present\n1\n",  # extension present
            "plpgsql_check_function_tb": "schema,object,line,level,message\npublic,f,1,warning,bad\n",
        }
        stdout, err, code = self._run(
            out,
            csv,
            Args(schema=None, level="warning", fail_on=None),
        )
        self.assertEqual(json.loads(stdout)[0]["message"], "bad")
        self.assertEqual(code, 0)

    def test_catalog_fallback_when_extension_absent(self):
        out = Output(json_mode=True)
        # pg_extension query returns no rows -> fallback to catalog lint.
        csv = {
            "pg_extension": "",
            "no primary key": "schema,object,line,level,message\npublic,t,,warning,table has no primary key\n",
        }
        stdout, _, _ = self._run(
            out,
            csv,
            Args(schema=None, level="warning", fail_on=None),
        )
        self.assertIn("no primary key", stdout)

    def test_output_json_suppresses_fallback_warning_on_tty(self):
        # --output json on a terminal: the plpgsql_check-absent warning must
        # NOT be emitted to stdout there, or it would corrupt the JSON.
        with patch("sys.stdout", _Terminal()):
            out = Output(
                parsed_globals=argparse.Namespace(
                    output="json", query=None, color="auto"
                )
            )
        csv = {
            "pg_extension": "",
            "no primary key": "schema,object,line,level,message\npublic,t,,warning,table has no primary key\n",
        }
        stdout, _, _ = self._run(
            out,
            csv,
            Args(schema=None, level="warning", fail_on=None),
        )
        # Pure JSON, no leading warning text.
        self.assertEqual(
            json.loads(stdout)[0]["message"], "table has no primary key"
        )

    def test_fail_on_triggers_nonzero_exit(self):
        out = Output(json_mode=True)
        csv = {
            "pg_extension": "present\n1\n",
            "plpgsql_check_function_tb": "schema,object,line,level,message\npublic,f,1,error,broken\n",
        }
        _, err, code = self._run(
            out,
            csv,
            Args(schema=None, level="warning", fail_on="error"),
        )
        self.assertEqual(code, 255)
        self.assertEqual(err["kind"], "lint_failed")

    def test_security_findings_run_alongside_plpgsql_check(self):
        out = Output(json_mode=True)
        csv = {
            "pg_extension": "present\n1\n",
            "plpgsql_check_function_tb": "schema,object,line,level,sqlstate,message\npublic,f,1,warning,42P01,bad\n",
            "rls_disabled_in_public": "schema,object,line,level,lint,message\npublic,t,,error,rls_disabled_in_public,rls off\n",
        }
        stdout, err, code = self._run(
            out,
            csv,
            Args(schema=None, level="warning", fail_on="error"),
        )
        rows = json.loads(stdout)
        self.assertEqual([r["message"] for r in rows], ["bad", "rls off"])
        # Every row carries the same columns, so table/CSV output lines up.
        self.assertEqual(set(rows[0]), set(rows[1]))
        self.assertEqual(rows[1]["lint"], "rls_disabled_in_public")
        # A security error alone trips --fail-on error.
        self.assertEqual(code, 255)
        self.assertEqual(err["kind"], "lint_failed")

    def test_fail_on_independent_of_report_level(self):
        # --level and --fail-on are independent: a warning below the report
        # threshold (--level error) must still trip --fail-on warning.
        out = Output(json_mode=True)
        csv = {
            "pg_extension": "present\n1\n",
            "plpgsql_check_function_tb": "schema,object,line,level,message\npublic,f,1,warning,smell\n",
        }
        stdout, err, code = self._run(
            out,
            csv,
            Args(schema=None, level="error", fail_on="warning"),
        )
        # warning is filtered out of the rendered report ...
        self.assertEqual(json.loads(stdout), [])
        # ... but still fails the run.
        self.assertEqual(code, 255)
        self.assertEqual(err["kind"], "lint_failed")


class TestDump(unittest.TestCase):
    def test_stdout_dump(self):
        out = Output(json_mode=False)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "run_pg_dump", return_value="-- DUMP") as pg,
        ):
            stdout, _, _ = _capture(
                lambda: dump_mod.cmd_db_dump(
                    Args(
                        output_file=None,
                        data_only=False,
                        schema=None,
                        exclude=None,
                    ),
                    out,
                ),
                out,
            )
        self.assertIn("-- DUMP", stdout)
        # No --schema => internal schemas excluded.
        dump_args = pg.call_args[0][1]
        self.assertIn("--exclude-schema=auth", dump_args)

    def _dump_to_file(self, pg_dump_stdout, **args):
        out = Output(json_mode=True)
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "dump.sql")
            args = {
                "data_only": False,
                "schema": None,
                "exclude": None,
                **args,
                "output_file": target,
            }
            with (
                patch.object(_leaf, "resolve_running_db", return_value=_CONN),
                patch.object(_db, "run_pg_dump", return_value=pg_dump_stdout),
            ):
                self.captured = _capture(
                    lambda: dump_mod.cmd_db_dump(Args(**args), out), out
                )
            with open(target, encoding="utf-8") as f:
                return f.read()

    def test_a_dump_leaves_out_what_only_the_backend_can_restore(self):
        # The backend's event triggers, its roles' default privileges and its
        # extensions schema's owner: a restore as amplify_admin, the stack's
        # login and the app's own, would refuse each one.
        written = self._dump_to_file(pg_dump_output.WITH_EVENT_TRIGGERS)
        self.assertNotIn(
            "\nCREATE EVENT TRIGGER amplify_",
            written,
            "the dump holds the backend's event triggers, which only a "
            "superuser can restore",
        )
        self.assertEqual(written, pg_dump_output.RESTORABLE)

    def test_a_scoped_dump_leaves_them_out_too(self):
        # A --schema dump holds the backend's default privileges in the
        # schemas it names. --table and --data-only dumps hold none of these
        # lines, and are read the same way.
        for scope in (
            {"schema": ["public"]},
            {"table": ["public.notes"]},
            {"exclude": ["public.notes"]},
            {"data_only": True},
        ):
            with self.subTest(scope=scope):
                self.assertEqual(
                    self._dump_to_file(
                        pg_dump_output.WITH_EVENT_TRIGGERS, **scope
                    ),
                    pg_dump_output.RESTORABLE,
                )

    def test_a_dump_it_cannot_read_is_written_unchanged_with_a_warning(self):
        # The warning goes to stderr: without --output-file, stdout is the
        # dump itself.
        broken = (
            "--\n-- Name: t; Type: EVENT TRIGGER; Schema: -; Owner: postgres"
            "\n--\n\nCREATE EVENT TRIGGER t ON ddl_command_end\n"
            "   EXECUTE FUNCTION f();\nCOMMENT ON TABLE t IS 'never closed\n"
        )
        written = self._dump_to_file(broken)
        self.assertEqual(written, broken)
        _, err, code = self.captured
        self.assertEqual(code, 0)
        self.assertEqual(err, {"raw": db_commands_core.DUMP_UNREAD_WARNING})

    def test_keeps_amplify_admins_default_privileges(self):
        # The stack's login is amplify_admin: its own default privileges are
        # the app's, and restore as it.
        self.assertEqual(_leaf.LocalDbTarget(_CONN).login, "amplify_admin")
        written = self._dump_to_file(pg_dump_output.WITH_EVENT_TRIGGERS)
        self.assertIn(
            "ALTER DEFAULT PRIVILEGES FOR ROLE amplify_admin IN SCHEMA public "
            "GRANT SELECT ON TABLES TO anon;",
            written,
        )

    def test_dump_help_describes_the_excluded_schemas_without_internal_names(
        self,
    ):
        from awscli.customizations.amplifygen3.backend.db.dump import (
            BackendDbDumpCommand,
        )

        for description in (
            dump_mod.LocalDbDumpCommand.DESCRIPTION,
            BackendDbDumpCommand.DESCRIPTION,
        ):
            self.assertIn(
                "auth, the one recording applied migrations, and "
                "storage and realtime, which it reserves",
                " ".join(description.split()),
            )

    def test_writes_to_out_file(self):
        self.assertEqual(
            self._dump_to_file("-- DUMP\n", schema=["public"]), "-- DUMP\n"
        )

    def test_dump_error_surfaces(self):
        out = Output(json_mode=True)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                _db,
                "run_pg_dump",
                side_effect=_db.LocalDbError("nope"),
            ),
        ):
            _, err, _ = _capture(
                lambda: dump_mod.cmd_db_dump(
                    Args(
                        output_file=None,
                        data_only=False,
                        schema=None,
                        exclude=None,
                    ),
                    out,
                ),
                out,
            )
        self.assertEqual(err["kind"], "dump_error")

    def test_a_write_that_fails_after_the_dump_is_structured(self):
        # The folder passes the check before the connection, so only the
        # write of the finished dump fails, as on a full disk.
        out = Output(json_mode=True)
        with tempfile.TemporaryDirectory() as d:
            with (
                patch.object(_leaf, "resolve_running_db", return_value=_CONN),
                patch.object(_db, "run_pg_dump", return_value="-- DUMP\n"),
                patch(
                    "awscli.customizations.amplifygen3.db_commands_core.open",
                    side_effect=OSError("disk full"),
                    create=True,
                ),
            ):
                _, err, code = _capture(
                    lambda: dump_mod.cmd_db_dump(
                        Args(
                            output_file=os.path.join(d, "dump.sql"),
                            data_only=False,
                            schema=None,
                            exclude=None,
                        ),
                        out,
                    ),
                    out,
                )
        self.assertEqual(code, 255)
        self.assertEqual(err["kind"], "write_failed")
        self.assertIn("disk full", err["message"])

    def test_out_file_reports_encoded_byte_count(self):
        # Non-ASCII dump: the reported "bytes" must be the UTF-8 byte length
        # (what was written), not the shorter str character count.
        dump = "-- café\n"  # 8 chars, 9 UTF-8 bytes
        out = Output(json_mode=True)
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "dump.sql")
            with (
                patch.object(_leaf, "resolve_running_db", return_value=_CONN),
                patch.object(_db, "run_pg_dump", return_value=dump),
            ):
                stdout, _, _ = _capture(
                    lambda: dump_mod.cmd_db_dump(
                        Args(
                            output_file=target,
                            data_only=False,
                            schema=None,
                            exclude=None,
                        ),
                        out,
                    ),
                    out,
                )
            with open(target, "rb") as f:
                on_disk = f.read()
        # Byte for byte, so Windows cannot turn "\n" into "\r\n".
        self.assertEqual(on_disk, dump.encode("utf-8"))
        self.assertEqual(json.loads(stdout)["data"]["bytes"], len(on_disk))
        self.assertEqual(json.loads(stdout)["data"]["bytes"], 9)


class TestInspect(unittest.TestCase):
    def test_unknown_diagnostic_errors(self):
        out = Output(json_mode=True)
        _, err, code = _capture(
            lambda: inspect_mod.cmd_db_inspect(Args(name="nope"), out),
            out,
        )
        self.assertEqual(err["kind"], "unknown_diagnostic")
        self.assertEqual(code, 252)

    def test_runs_named_diagnostic_and_renders_json(self):
        out = Output(json_mode=True)
        seen = {}

        def fake_run(conn, sql):
            seen["sql"] = sql
            return "pid,state\n42,active\n"

        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "run_sql_csv", side_effect=fake_run),
        ):
            stdout, _, _ = _capture(
                lambda: inspect_mod.cmd_db_inspect(Args(name="locks"), out),
                out,
            )
        # The SQL actually run is the catalog entry for the named diagnostic.
        self.assertEqual(seen["sql"], dbexec_core.INSPECT_SQL["locks"])
        self.assertEqual(
            json.loads(stdout), [{"pid": "42", "state": "active"}]
        )

    def test_sql_error_surfaces(self):
        out = Output(json_mode=True)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                _db,
                "run_sql_csv",
                side_effect=_db.LocalDbError("no pg_stat_statements"),
            ),
        ):
            _, err, _ = _capture(
                lambda: inspect_mod.cmd_db_inspect(Args(name="calls"), out),
                out,
            )
        self.assertEqual(err["kind"], "inspect_error")

    def test_missing_pg_stat_statements_says_the_local_backend_lacks_it(self):
        # The stack is up, so the local status
        # check the generic resolution names cannot fix it.
        out = Output(json_mode=True)
        refused = _db.LocalDbError(
            'ERROR:  42P01: relation "pg_stat_statements" does not exist'
        )
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(_db, "run_sql_csv", side_effect=refused),
        ):
            _, err, code = _capture(
                lambda: inspect_mod.cmd_db_inspect(Args(name="calls"), out),
                out,
            )
        self.assertEqual((err["kind"], code), ("inspect_error", 255))
        self.assertIn("pg_stat_statements", err["message"])
        resolution = err.get("resolution", "")
        self.assertIn(
            "The local backend does not enable the pg_stat_statements extension",
            resolution,
        )
        self.assertIn("the local image does not preload it", resolution)
        self.assertNotIn("local status", resolution)

    def test_another_failed_diagnostic_still_names_the_status_check(self):
        out = Output(json_mode=True)
        with (
            patch.object(_leaf, "resolve_running_db", return_value=_CONN),
            patch.object(
                _db,
                "run_sql_csv",
                side_effect=_db.LocalDbError("server closed the connection"),
            ),
        ):
            _, err, _ = _capture(
                lambda: inspect_mod.cmd_db_inspect(Args(name="locks"), out),
                out,
            )
        self.assertIn("local status", err.get("resolution", ""))


class TestReport(unittest.TestCase):
    def test_help_says_which_diagnostics_are_skipped(self):
        # `report` skips the pg_stat_statements
        # diagnostics and still writes the rest
        # (test_missing_pg_stat_statements_skips_only_those_diagnostics), so its
        # help must not promise no partial set.
        with patch.object(_runtime, "load_config", return_value={}):
            text = " ".join(
                report_mod.LocalDbReportCommand(None).DESCRIPTION.split()
            )
        self.assertIn("calls and outliers are skipped with a warning", text)
        self.assertNotIn("leaves no partial output", text)

    def test_writes_one_csv_per_diagnostic(self):
        out = Output(json_mode=True)
        with tempfile.TemporaryDirectory() as d:
            with (
                patch.object(_leaf, "resolve_running_db", return_value=_CONN),
                patch.object(_db, "run_sql_csv", return_value="a\n1\n"),
            ):
                stdout, _, code = _capture(
                    lambda: report_mod.cmd_db_report(Args(output_dir=d), out),
                    out,
                )
            files = sorted(f for f in os.listdir(d) if f.endswith(".csv"))
        self.assertEqual(code, 0)
        expected = sorted(f"{name}.csv" for name in dbexec_core.INSPECT_SQL)
        self.assertEqual(files, expected)
        self.assertEqual(json.loads(stdout)["data"]["output_dir"], d)

    def test_missing_pg_stat_statements_skips_only_those_diagnostics(self):
        # calls/outliers read pg_stat_statements; a database without the
        # extension still gets every other report file.
        out = Output(json_mode=True)

        def fake_run(conn, sql):
            if "pg_stat_statements" in sql:
                raise _db.LocalDbError(
                    'relation "pg_stat_statements" does not exist'
                )
            return "a\n1\n"

        with tempfile.TemporaryDirectory() as d:
            with (
                patch.object(_leaf, "resolve_running_db", return_value=_CONN),
                patch.object(_db, "run_sql_csv", side_effect=fake_run),
            ):
                stdout, _, code = _capture(
                    lambda: report_mod.cmd_db_report(Args(output_dir=d), out),
                    out,
                )
            files = sorted(f for f in os.listdir(d) if f.endswith(".csv"))
        self.assertEqual(code, 0)
        expected = sorted(
            f"{name}.csv"
            for name in dbexec_core.INSPECT_SQL
            if name not in ("calls", "outliers")
        )
        self.assertEqual(files, expected)
        # The skip warnings come first; the result envelope is the last line.
        result = json.loads(stdout.strip().splitlines()[-1])
        self.assertEqual(
            sorted(result["data"]["skipped"]), ["calls", "outliers"]
        )

    def test_failure_leaves_no_partial_output(self):
        out = Output(json_mode=True)
        calls = {"n": 0}

        def fake_run(conn, sql):
            calls["n"] += 1
            # Fail on the 3rd diagnostic, after some have "succeeded".
            if calls["n"] == 3:
                raise _db.LocalDbError("boom")
            return "a\n1\n"

        with tempfile.TemporaryDirectory() as d:
            with (
                patch.object(_leaf, "resolve_running_db", return_value=_CONN),
                patch.object(_db, "run_sql_csv", side_effect=fake_run),
            ):
                _, err, code = _capture(
                    lambda: report_mod.cmd_db_report(Args(output_dir=d), out),
                    out,
                )
            # No CSVs published, and the staging dir was cleaned up.
            leftovers = os.listdir(d)
        self.assertEqual(err["kind"], "report_error")
        self.assertEqual(code, 255)
        self.assertEqual(leftovers, [])

    def test_output_dir_that_is_a_file_is_structured(self):
        out = Output(json_mode=True)
        with tempfile.NamedTemporaryFile() as f:
            _, err, code = _capture(
                lambda: report_mod.cmd_db_report(Args(output_dir=f.name), out),
                out,
            )
        self.assertEqual(code, 255)
        self.assertEqual(err["kind"], "write_failed")

    def test_staging_write_failure_is_structured(self):
        out = Output(json_mode=True)
        with tempfile.TemporaryDirectory() as d:
            with (
                patch.object(_leaf, "resolve_running_db", return_value=_CONN),
                patch.object(_db, "run_sql_csv", return_value="a\n1\n"),
                patch("builtins.open", side_effect=OSError("disk full")),
            ):
                _, err, code = _capture(
                    lambda: report_mod.cmd_db_report(Args(output_dir=d), out),
                    out,
                )
            leftovers = os.listdir(d)
        self.assertEqual(code, 255)
        self.assertEqual(err["kind"], "write_failed")
        self.assertIn("disk full", err["message"])
        self.assertEqual(leftovers, [])


class TestTheOneLogin(unittest.TestCase):
    """Every local db leaf reaches Postgres the same way: as amplify_admin,
    through one target, with no session options."""

    def test_no_session_options_reach_psql(self):
        with (
            patch.object(_db, "_resolve_runtime", return_value="docker"),
            patch.object(_db, "_run_client") as client,
        ):
            client.return_value.returncode = 0
            client.return_value.stdout = ""
            _db.run_sql_csv(_CONN, "select 1")
        launched, args = client.call_args.args[:2]
        self.assertNotIn("PGOPTIONS", " ".join([*launched.argv, *args]))

    def test_every_leaf_connects_through_the_one_target(self):
        from awscli.customizations.amplifygen3.local.db import dump as dump_mod
        from awscli.customizations.amplifygen3.local.db import (
            inspect as inspect_mod,
        )
        from awscli.customizations.amplifygen3.local.db import lint as lint_mod
        from awscli.customizations.amplifygen3.local.db import (
            report as report_mod,
        )

        for mod in (
            query_mod,
            connect_mod,
            lint_mod,
            inspect_mod,
            report_mod,
            dump_mod,
        ):
            self.assertIs(mod.connect_local, _leaf.connect_local, mod.__name__)
        self.assertFalse(hasattr(_leaf, "connect_local_as_app"))
        self.assertFalse(hasattr(_db, "app_session_options"))

    def test_a_privilege_error_explains_the_login(self):
        target = _leaf.LocalDbTarget(_CONN)
        for run in ("run_sql_csv", "run_sql_results", "run_sql_text"):
            with patch.object(
                _db,
                run,
                side_effect=_db.LocalDbError(
                    "ERROR:  42501: permission denied for database amplify"
                ),
            ):
                with self.assertRaises(_db.LocalDbError) as raised:
                    getattr(target, run)("create schema private")
            self.assertIn(
                "permission denied for database amplify", str(raised.exception)
            )
            self.assertIn(_leaf.PRIVILEGE_NOTE, str(raised.exception))

    def test_a_dump_refusal_explains_the_login(self):
        # pg_dump prints no SQLSTATE, so the refusal is read from its text.
        target = _leaf.LocalDbTarget(_CONN)
        self.assertEqual(
            target.dump_error_hint(
                "pg_dump: error: query failed: ERROR:  permission denied for table user"
            ),
            _leaf.PRIVILEGE_NOTE,
        )
        self.assertEqual(
            target.dump_error_hint("pg_dump: error: connection refused"),
            target.status_hint,
        )

    def test_other_errors_are_unchanged(self):
        target = _leaf.LocalDbTarget(_CONN)
        with patch.object(
            _db,
            "run_sql_csv",
            side_effect=_db.LocalDbError(
                'ERROR:  syntax error at or near "selec"'
            ),
        ):
            with self.assertRaises(_db.LocalDbError) as raised:
                target.run_sql_csv("selec 1")
        self.assertEqual(
            str(raised.exception), 'ERROR:  syntax error at or near "selec"'
        )


if __name__ == '__main__':
    unittest.main()
