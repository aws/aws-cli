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
import contextlib
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from awscli.customizations.amplifygen3.backend_core import dbexec_core
from awscli.customizations.amplifygen3.local import _db, _runtime
from awscli.testutils import skip_if_windows
from tests.unit.customizations.amplifygen3.backend_core import fake_pg_client
from tests.unit.customizations.amplifygen3.local import runtime_stderr


@contextlib.contextmanager
def _chdir_tmp():
    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as d:
        os.chdir(d)
        try:
            yield Path(d)
        finally:
            os.chdir(cwd)


class TestConnectionResolution(unittest.TestCase):
    def test_there_is_no_superuser_url(self):
        # Every local db leaf logs in as amplify_admin (admin_connection).
        self.assertFalse(hasattr(_db, "get_local_db_url"))

    def test_no_local_block_is_not_running(self):
        for config in ({}, {"local": None}, []):
            with self.assertRaises(_db.LocalConnectionError) as raised:
                _db.admin_connection(config)
            self.assertEqual(raised.exception.kind, "not_running")

    def test_password_prefers_url_then_file(self):
        # Password embedded in the recorded URL wins, percent-decoded.
        self.assertEqual(
            _db.get_local_db_password(
                {
                    "local": {
                        "db_url": "postgresql://amplify_admin:p%2Fw@localhost/amplify"
                    }
                }
            ),
            "p/w",
        )

    def test_password_from_secrets_file(self):
        with _chdir_tmp() as d:
            (d / ".secrets").mkdir()
            (d / ".secrets" / "db_password").write_text("filepw\n")
            self.assertEqual(
                _db.get_local_db_password({"local": {}}), "filepw"
            )

    def test_password_none_when_absent(self):
        with _chdir_tmp():
            self.assertIsNone(_db.get_local_db_password({"local": {}}))


class TestPgPassword(unittest.TestCase):
    def test_pgpassword_forwarded_by_name_only(self):
        pw_args, env = _db._pgpassword_args("secret")
        # The value is placed in the env; only the NAME rides on the argv.
        self.assertEqual(pw_args, ["-e", "PGPASSWORD"])
        self.assertEqual(env["PGPASSWORD"], "secret")

    def test_pgpassword_none_adds_nothing(self):
        # Clear the environment so the assertion doesn't depend on the host
        # happening to export PGPASSWORD (env is dict(os.environ) verbatim).
        with patch.dict(os.environ, {}, clear=True):
            pw_args, env = _db._pgpassword_args(None)
        self.assertEqual(pw_args, [])
        self.assertNotIn("PGPASSWORD", env)


class TestStackConnection(unittest.TestCase):
    def test_names_the_projects_stack_container(self):
        with (
            patch.object(
                _db,
                "admin_connection",
                return_value=(
                    {
                        "host": "localhost",
                        "port": 55432,
                        "user": "amplify_admin",
                        "database": "amplify",
                    },
                    "pw",
                ),
            ),
        ):
            conn = _db.stack_connection({"project": {"name": "demo"}})
        self.assertEqual(
            conn,
            _db.StackConnection(
                "amplify_demo",
                "postgresql://amplify_admin@127.0.0.1:5432/amplify",
                "pw",
            ),
        )

    def test_a_config_with_no_project_name_is_not_initialized(self):
        for config in ({}, {"project": None}, {"project": {"name": ""}}, []):
            with (
                self.subTest(config=config),
                self.assertRaises(_db.LocalConnectionError) as raised,
            ):
                _db.stack_connection(config)
            self.assertEqual(raised.exception.kind, "not_initialized")


def override_read_at_import(module, attr, env):
    """``amplifygen3.<module>.<attr>`` as a fresh interpreter imports it under
    ``env`` (the overrides are read once, at import); ``module`` is dotted
    below ``amplifygen3``, e.g. ``local._shared``."""
    package, _, name = (
        f"awscli.customizations.amplifygen3.{module}".rpartition(".")
    )
    clean = {
        k: v for k, v in os.environ.items() if not k.startswith("AWS_AMPLIFY_")
    }
    return subprocess.run(
        [
            sys.executable,
            "-c",
            f"from {package} import {name}; print({name}.{attr})",
        ],
        env={**clean, **env},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


_CONN = _db.StackConnection(
    "amplify_demo", "postgresql://amplify_admin@127.0.0.1:5432/amplify", "pw"
)
# Each local client entry point, run once.
_CLIENT_CALLS = {
    "run_sql_csv": lambda: _db.run_sql_csv(_CONN, "select 1"),
    "run_sql_text": lambda: _db.run_sql_text(_CONN, "select 1"),
    "run_sql_results": lambda: _db.run_sql_results(_CONN, "select 1"),
    "run_pg_dump": lambda: _db.run_pg_dump(_CONN, ["--schema-only"]),
    "psql_interactive": lambda: _db.psql_interactive(_CONN),
}


def _stub_runtime(returncode=0, stdout="", stderr="", not_running=False):
    """Patch the runtime: ``docker`` on PATH, each client call answered with
    ``returncode``/``stdout``/``stderr`` (encoded: the clients run without
    text mode), the container state ``not_running``. Yields the list each
    client argv is appended to."""
    argvs = []

    def fake_run(argv, **kwargs):
        argvs.append(argv)
        return SimpleNamespace(
            returncode=returncode,
            stdout=stdout.encode(),
            stderr=stderr.encode(),
        )

    stack = contextlib.ExitStack()
    stack.enter_context(
        patch.object(_db, "_resolve_runtime", return_value="docker")
    )
    stack.enter_context(
        patch.object(_db, "container_not_running", return_value=not_running)
    )
    stack.enter_context(
        patch.object(_db.subprocess, "run", side_effect=fake_run)
    )
    return stack, argvs


class TestClientRunsInTheRunningStack(unittest.TestCase):
    """The local db commands run psql and pg_dump in the stack container `local
    run` started (`docker exec`), never in a new container per call."""

    def _argv(self, call):
        stack, argvs = _stub_runtime()
        with stack:
            call()
        [argv] = argvs
        return argv

    def test_every_client_runs_in_the_stack_container(self):
        for name, call in _CLIENT_CALLS.items():
            with self.subTest(name):
                argv = self._argv(call)
                self.assertEqual(
                    argv[:2],
                    ["docker", "exec"],
                    f"{name} starts a new container per call: {argv[:3]}",
                )
                self.assertNotIn("--rm", argv)
                self.assertIn("amplify_demo", argv)

    def test_every_client_runs_as_nobody(self):
        # Root, or the user that owns the database's files, would let a psql
        # file command (\o, \copy ... to) write into the live stack.
        for name, call in _CLIENT_CALLS.items():
            with self.subTest(name):
                argv = self._argv(call)
                i = argv.index("--user")
                self.assertEqual(argv[i + 1], "65534:65534")
                self.assertLess(i, argv.index("amplify_demo"))

    def test_client_logs_in_as_amplify_admin_over_the_containers_loopback(
        self,
    ):
        # No name lookup: a container name longer than a DNS label (63) does
        # not resolve, and project names have no such cap.
        conn = _CONN._replace(container="amplify_" + "a" * 70)
        stack, argvs = _stub_runtime()
        with stack:
            _db.run_sql_csv(conn, "select 1")
        [argv] = argvs
        i = argv.index(conn.container)
        self.assertEqual(argv[i + 1], "psql")
        self.assertRegex(
            argv[i + 2],
            r"^postgresql://amplify_admin@127\.0\.0\.1:5432/amplify"
            r"\?application_name=amplifygen3_[0-9a-f]{12}$",
        )
        # Forwarded by name for an image that asks for it; never on the argv.
        self.assertIn("PGPASSWORD", argv[:i])
        self.assertNotIn("pw", argv)

    def test_sql_runs_with_the_script_args(self):
        argv = self._argv(_CLIENT_CALLS["run_sql_csv"])
        i = argv.index("amplify_demo") + 2
        self.assertIn("-X", argv[i:])
        self.assertIn("ON_ERROR_STOP=1", argv[i:])
        self.assertIn("--csv", argv[i:])
        self.assertIn("select 1", argv[i:])

    def test_pg_dump_keeps_its_untranslated_messages(self):
        argv = self._argv(_CLIENT_CALLS["run_pg_dump"])
        i = argv.index("amplify_demo")
        self.assertEqual(argv[i + 1], "pg_dump")
        env = [argv[j + 1] for j, a in enumerate(argv[:i]) if a == "-e"]
        self.assertIn("LC_MESSAGES=C", env)
        self.assertIn("LC_ALL=", env)
        self.assertEqual(argv[-1], "--schema-only")

    def test_the_shell_gets_a_terminal_and_keeps_no_history(self):
        # nobody has no home to write psql's history to.
        argv = self._argv(_CLIENT_CALLS["psql_interactive"])
        i = argv.index("amplify_demo")
        self.assertIn("-it", argv[:i])
        env = [argv[j + 1] for j, a in enumerate(argv[:i]) if a == "-e"]
        self.assertIn("PSQL_HISTORY=/dev/null", env)

    def test_a_stack_that_stopped_is_reported_as_not_running(self):
        # The leaves check the stack runs first; one that stops before the
        # client starts fails the exec. The runtime's state says why, not its
        # wording, which each runtime words its own way.
        for runtime, stderr in runtime_stderr.STDERR.items():
            message = stderr["exec_stopped"].format(name="amplify_demo")
            for name in ("run_sql_csv", "run_pg_dump", "psql_interactive"):
                with self.subTest(runtime=runtime, call=name):
                    stack, _ = _stub_runtime(
                        returncode=1, stderr=message, not_running=True
                    )
                    with stack, self.assertRaises(_db.LocalDbError) as ctx:
                        _CLIENT_CALLS[name]()
                    self.assertIn(
                        "Local stack is not running", str(ctx.exception)
                    )

    def test_a_refused_sql_stays_psqls_and_asks_the_runtime_nothing(self):
        # A SQLSTATE the database sent means the stack answered. psql -c
        # exits 1 on it, as on a failure to run at all.
        message = "ERROR:  22012: division by zero"
        stack, _ = _stub_runtime(returncode=1, stderr=message)
        with (
            stack,
            patch.object(_db, "container_not_running") as asked,
            self.assertRaises(_db.LocalDbError) as ctx,
        ):
            _db.run_sql_csv(_CONN, "select 1/0")
        self.assertEqual(str(ctx.exception), message)
        asked.assert_not_called()

    def test_a_refused_sql_over_stdin_asks_the_runtime_nothing(self):
        # SQL too large for argv runs as a script on stdin, whose errors carry
        # a psql:<stdin>:N: prefix.
        sql = "select 1/0" + " " * dbexec_core.ARGV_SQL_MAX_BYTES
        stack, _ = _stub_runtime(
            returncode=3,
            stderr=dbexec_core.PSQL_STDIN_READ + "\n"
            "psql:<stdin>:2: ERROR:  22012: division by zero\n",
        )
        with (
            stack,
            patch.object(_db, "container_not_running") as asked,
            self.assertRaises(_db.LocalDbError) as ctx,
        ):
            _db.run_sql_csv(_CONN, sql)
        self.assertEqual(str(ctx.exception), "ERROR:  22012: division by zero")
        asked.assert_not_called()

    def test_a_target_sqlstate_still_asks_the_runtime(self):
        # 57P01: the server is shutting down, as when the stack stops.
        stack, _ = _stub_runtime(
            returncode=2,
            stderr="FATAL:  57P01: terminating connection due to administrator command",
            not_running=True,
        )
        with stack, self.assertRaises(_db.LocalDbError) as ctx:
            _db.run_sql_csv(_CONN, "select pg_sleep(9)")
        self.assertIn("Local stack is not running", str(ctx.exception))

    def test_a_failure_the_runtime_cannot_explain_stays_the_runtimes(self):
        # container_not_running is False when the runtime cannot say.
        stack, _ = _stub_runtime(
            returncode=1, stderr="Cannot connect to the Docker daemon"
        )
        with stack, self.assertRaises(_db.LocalDbError) as ctx:
            _db.run_sql_csv(_CONN, "select 1")
        self.assertIn(
            "Cannot connect to the Docker daemon", str(ctx.exception)
        )


class TestInterruptReachesTheClient(unittest.TestCase):
    """docker exec forwards no signal to the exec'd client, so stopping the
    CLI would leave psql running in the stack (an UPDATE would still commit).
    An interrupt or a timeout signals the tagged client in the container."""

    def _interrupted(self, first):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            if len(calls) == 1:
                raise first
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with (
            patch.object(_db, "_resolve_runtime", return_value="docker"),
            patch.object(_db.subprocess, "run", side_effect=fake_run),
        ):
            try:
                _db.run_sql_csv(_CONN, "update t set x = 1")
            except BaseException as e:  # noqa: BLE001 -- the test inspects it
                raised = e
        [client, killer] = calls
        return client, killer, raised

    def _assert_signals_the_client(self, client, killer):
        url = client[client.index("amplify_demo") + 2]
        tag = url.split("application_name=", 1)[1]
        self.assertEqual(
            killer[:5],
            ["docker", "exec", "--user", "65534:65534", "amplify_demo"],
        )
        self.assertEqual(killer[5:8], ["sh", "-c", _db._SIGNAL_SCRIPT])
        self.assertEqual(killer[-2], "INT")
        self.assertEqual(killer[-1], f"application_name={tag}")

    def test_ctrl_c_signals_the_client_and_still_stops_the_cli(self):
        client, killer, raised = self._interrupted(KeyboardInterrupt())
        self._assert_signals_the_client(client, killer)
        self.assertIsInstance(raised, KeyboardInterrupt)

    def test_a_timeout_signals_the_client(self):
        client, killer, raised = self._interrupted(
            _db.subprocess.TimeoutExpired("docker", 120)
        )
        self._assert_signals_the_client(client, killer)
        self.assertIsInstance(raised, _db.LocalDbError)

    def test_each_run_has_its_own_tag(self):
        stack, argvs = _stub_runtime()
        with stack:
            _db.run_sql_csv(_CONN, "select 1")
            _db.run_sql_csv(_CONN, "select 1")
        urls = [a[a.index("amplify_demo") + 2] for a in argvs]
        self.assertNotEqual(urls[0], urls[1])


class _Unhandled(Exception):
    """What a signal raises when nothing under test handles it, so a missing
    handler fails the test instead of ending the test process."""


@skip_if_windows("a SIGTERM or a hang-up reaches a process only on POSIX")
class TestEndingConnectEndsItsPsql(unittest.TestCase):
    """docker exec forwards no signal to the exec'd psql, so a `local db
    connect` ended by SIGTERM or a closed terminal would leave psql in the
    stack, holding its session and any open transaction, until the stack
    stops. Either signal ends psql in the stack first."""

    def _ended_by(self, sig, during_cleanup=None):
        calls = []
        self.cleanup_kwargs = None
        self.cleanup_finished = False

        def fake_run(argv, **kwargs):
            calls.append(argv)
            if len(calls) == 1:
                os.kill(os.getpid(), sig)
                time.sleep(1)  # the handler raises before this returns
            else:
                self.cleanup_kwargs = kwargs
                if during_cleanup:
                    os.kill(os.getpid(), during_cleanup)
                    time.sleep(0.2)
                self.cleanup_finished = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def unhandled(signum, frame):
            raise _Unhandled(signum)

        previous = signal.signal(sig, unhandled)
        try:
            with (
                patch.object(_db, "_resolve_runtime", return_value="docker"),
                patch.object(_db, "container_not_running", return_value=False),
                patch.object(_db.subprocess, "run", side_effect=fake_run),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    _db.psql_interactive(_CONN)
            self.assertIs(signal.getsignal(sig), unhandled)
        finally:
            signal.signal(sig, previous)
        [client, ender] = calls
        return client, ender

    def _assert_ends(self, client, ender):
        url = client[client.index("amplify_demo") + 2]
        tag = url.split("application_name=", 1)[1]
        self.assertEqual(
            ender,
            [
                "docker",
                "exec",
                "--user",
                "65534:65534",
                "amplify_demo",
                "sh",
                "-c",
                _db._SIGNAL_SCRIPT,
                "sh",
                "INT TERM",
                f"application_name={tag}",
            ],
        )

    def test_a_sigterm_ends_psql_in_the_stack(self):
        self._assert_ends(*self._ended_by(signal.SIGTERM))

    def test_a_hangup_ends_psql_in_the_stack(self):
        self._assert_ends(*self._ended_by(signal.SIGHUP))

    def test_a_second_hangup_does_not_cut_the_cleanup_short(self):
        # A closing terminal sends a shell's jobs two hang-ups, a fraction of
        # a millisecond apart: the second must not end the CLI mid-cleanup.
        self._assert_ends(
            *self._ended_by(signal.SIGHUP, during_cleanup=signal.SIGHUP)
        )
        self.assertTrue(self.cleanup_finished)

    def test_the_cleanup_runs_in_its_own_session(self):
        self._ended_by(signal.SIGTERM)
        self.assertIs(self.cleanup_kwargs.get("start_new_session"), True)

    def test_the_terminal_gets_its_settings_back(self):
        # The runtime's client is killed before it can undo its raw mode.
        with (
            patch.object(_db, "_terminal_settings", return_value="saved"),
            patch.object(_db, "_restore_terminal") as restore,
        ):
            self._ended_by(signal.SIGTERM)
        restore.assert_called_once_with(_db._stdin_fd(), "saved")

    def test_a_normal_exit_signals_nothing_and_puts_the_handlers_back(self):
        before = {
            s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)
        }
        stack, argvs = _stub_runtime(returncode=0)
        with stack, patch.object(_db, "_restore_terminal") as restore:
            self.assertEqual(_db.psql_interactive(_CONN), 0)
        self.assertEqual(len(argvs), 1)
        restore.assert_not_called()
        self.assertEqual({s: signal.getsignal(s) for s in before}, before)


@skip_if_windows("terminal settings exist only on POSIX")
class TestTerminalSettings(unittest.TestCase):
    @staticmethod
    def _comparable(settings):
        # macOS sets PENDIN when a terminal goes back to canonical mode, so
        # the next read reprints pending input: the kernel's, not a setting.
        lflag = settings[3] & ~getattr(_db.termios, "PENDIN", 0)
        return [*settings[:3], lflag, *settings[4:]]

    def test_settings_put_back_undo_raw_mode(self):
        import pty
        import tty

        leader, follower = pty.openpty()
        self.addCleanup(os.close, leader)
        self.addCleanup(os.close, follower)
        saved = _db._terminal_settings(follower)
        self.assertIsNotNone(saved)
        tty.setraw(follower)
        self.assertNotEqual(_db.termios.tcgetattr(follower), saved)
        _db._restore_terminal(follower, saved)
        self.assertEqual(
            self._comparable(_db.termios.tcgetattr(follower)),
            self._comparable(saved),
        )

    def test_no_settings_off_a_terminal(self):
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        self.assertIsNone(_db._terminal_settings(read))
        self.assertIsNone(_db._terminal_settings(None))
        _db._restore_terminal(read, None)  # nothing to put back

    def test_a_closed_terminal_takes_none_quietly(self):
        import pty

        leader, follower = pty.openpty()
        saved = _db._terminal_settings(follower)
        os.close(leader)
        os.close(follower)
        _db._restore_terminal(follower, saved)  # no exception


@unittest.skipUnless(
    os.path.isdir("/proc/self"),
    "the script reads /proc, as in the stack's Linux container",
)
class TestSignalScript(unittest.TestCase):
    """The script that signals a client in the stack container, run here on
    the host's sh against stand-in clients that record what they receive."""

    _CLIENT = (
        "import signal, sys, time\n"
        "log = open(sys.argv[1], 'a', buffering=1)\n"
        "signal.signal(signal.SIGINT, lambda *a: log.write('INT\\n'))\n"
        "def term(*a):\n"
        "    log.write('TERM\\n')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, term)\n"
        "log.write('ready\\n')\n"
        "time.sleep(60)\n"
    )

    def _start(self, log, tag):
        proc = subprocess.Popen([sys.executable, "-c", self._CLIENT, log, tag])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if os.path.exists(log) and "ready" in Path(log).read_text():
                return proc
            time.sleep(0.05)
        self.fail("the stand-in client never started")

    def test_signals_the_tagged_client_in_order_and_no_other(self):
        tag = f"application_name=amplifygen3_{secrets.token_hex(6)}"
        with tempfile.TemporaryDirectory() as d:
            tagged_log = os.path.join(d, "tagged")
            other_log = os.path.join(d, "other")
            tagged = self._start(tagged_log, tag)
            other = self._start(other_log, "application_name=amplifygen3_x")
            subprocess.run(
                ["sh", "-c", _db._SIGNAL_SCRIPT, "sh", "INT TERM", tag],
                check=True,
                timeout=30,
            )
            self.assertEqual(tagged.wait(timeout=30), 0)
            self.assertEqual(
                Path(tagged_log).read_text().split(), ["ready", "INT", "TERM"]
            )
            self.assertIsNone(other.poll())
            self.assertEqual(Path(other_log).read_text().split(), ["ready"])


class TestLocalGenTypesQuery(unittest.TestCase):
    """Local gen-types reads the catalog with psql -tAq through the target,
    and gen_types_catalog.target_query parses the JSON rows it prints."""

    def test_catalog_rows_parse_from_the_tuples_only_output(self):
        from awscli.customizations.amplifygen3.backend_core import (
            gen_types_catalog,
        )
        from awscli.customizations.amplifygen3.local.db import _leaf

        stack, argvs = _stub_runtime(stdout='[{"a": 1}]\n')
        with stack:
            rows = gen_types_catalog.target_query(_leaf.LocalDbTarget(_CONN))(
                "select 1 as a"
            )
        self.assertEqual(rows, [{"a": 1}])
        [argv] = argvs
        self.assertEqual(
            argv[-3:],
            ["-tAq", "-c", gen_types_catalog.wrap_json("select 1 as a")],
        )


class TestSqlExecution(unittest.TestCase):
    def test_sql_too_large_for_argv_rides_stdin(self):
        sql = "select 1 as a" + " " * dbexec_core.ARGV_SQL_MAX_BYTES
        stack, argvs = _stub_runtime(stderr=dbexec_core.PSQL_STDIN_READ + "\n")
        with (
            stack,
            patch.object(_db, "_run_client", wraps=_db._run_client) as client,
        ):
            _db.run_sql_csv(_CONN, sql)
        [argv] = argvs
        # exec -i hands the client this process's input.
        self.assertIn("-i", argv)
        self.assertEqual(argv[-3:], ["--csv", "-f", "-"])
        self.assertEqual(
            client.call_args.kwargs["stdin"],
            dbexec_core.psql_stdin_script(sql),
        )
        self.assertNotIn(sql, argv)

    def test_a_client_that_reads_no_stdin_is_an_error(self):
        sql = "select 1" + " " * dbexec_core.ARGV_SQL_MAX_BYTES
        stack, _ = _stub_runtime()
        with stack, self.assertRaises(_db.LocalDbError) as ctx:
            _db.run_sql_csv(_CONN, sql)
        self.assertEqual(str(ctx.exception), dbexec_core.STDIN_UNREAD_MESSAGE)

    @skip_if_windows("The stand-in client starts through a #! line.")
    def test_run_sql_csv_takes_sql_larger_than_one_argv_string(self):
        # The stand-in (fake_pg_client) plays the container runtime: it is
        # really exec'd with this argv and decodes the SQL docker exec -i would
        # hand to psql.
        with tempfile.TemporaryDirectory() as d:
            client = fake_pg_client.write_fake_pg_client(d, name="docker")
            for size in (
                fake_pg_client.OVER_ONE_ARGV_STRING,
                fake_pg_client.TWO_MIB,
            ):
                with (
                    self.subTest(size=size),
                    patch.object(_db, "_resolve_runtime", return_value=client),
                ):
                    out = _db.run_sql_csv(
                        _CONN, fake_pg_client.sql_of_size(size)
                    )
                [row] = dbexec_core.parse_csv(out)
                self.assertEqual(int(row["sql_bytes"]), size)
                self.assertLess(int(row["argv_bytes"]), 4096)

    def _leftover_after(self, call):
        """What ``call`` (code over ``_db`` and ``conn``) leaves unread of a
        child's standard input, with a stand-in runtime that reads its input
        as ``exec -i`` does."""
        with tempfile.TemporaryDirectory() as d:
            runtime = fake_pg_client.write_fake_pg_client(
                d, name="docker", forwards_stdin=True
            )
            code = (
                "from unittest import mock\n"
                "from awscli.customizations.amplifygen3.local import _db\n"
                f"conn = _db.StackConnection(*{tuple(_CONN)!r})\n"
                "with mock.patch.object(\n"
                f"    _db, '_resolve_runtime', return_value={runtime!r}\n"
                "):\n"
                f"    {call}\n"
            )
            return fake_pg_client.leftover_stdin(code)

    @skip_if_windows("The stand-in runtime starts through a #! line.")
    def test_sql_that_reads_no_stdin_leaves_the_callers_stdin_unread(self):
        self.assertEqual(
            self._leftover_after("_db.run_sql_results(conn, 'select 1')"),
            fake_pg_client.REST_OF_SCRIPT,
            "db query handed the client this process's standard input, so a "
            "script fed by a heredoc or a while-read loop loses every line "
            "after this command",
        )

    @skip_if_windows("The stand-in runtime starts through a #! line.")
    def test_db_query_copy_from_stdin_reads_the_callers_stdin(self):
        call = "_db.run_sql_results(conn, 'copy todos from stdin csv')"
        self.assertEqual(self._leftover_after(call), "")

    def test_only_user_sql_that_reads_stdin_gets_the_clis_stdin(self):
        calls = (
            (
                "db query",
                lambda: _db.run_sql_results(_CONN, "select 1"),
                False,
            ),
            (
                "db query COPY FROM STDIN",
                lambda: _db.run_sql_results(_CONN, "copy t from stdin csv"),
                True,
            ),
            (
                "db query, a meta-command",
                lambda: _db.run_sql_results(
                    _CONN, "\\copy t from '/dev/stdin' csv"
                ),
                True,
            ),
            (
                "the CLI's own COPY FROM STDIN",
                lambda: _db.run_sql_csv(_CONN, "copy t from stdin csv"),
                False,
            ),
            ("text", lambda: _db.run_sql_text(_CONN, "select 1"), False),
            ("pg_dump", lambda: _db.run_pg_dump(_CONN, []), False),
        )
        with (
            patch.object(_db, "_resolve_runtime", return_value="docker"),
            patch.object(
                _db.subprocess,
                "run",
                side_effect=lambda *args, **kwargs: SimpleNamespace(
                    returncode=0, stdout=b"", stderr=b""
                ),
            ) as run,
        ):
            for name, call, inherits in calls:
                with self.subTest(name):
                    call()
                    self.assertIs(
                        run.call_args.kwargs.get("stdin"),
                        None if inherits else subprocess.DEVNULL,
                        f"{name} hands psql this process's standard input"
                        if not inherits
                        else f"{name} cannot read this process's input",
                    )

    def test_stdin_sql_error_reads_as_psql_c_words_it(self):
        sql = "bad" + " " * dbexec_core.ARGV_SQL_MAX_BYTES
        stack, _ = _stub_runtime(
            returncode=3,
            stderr=dbexec_core.PSQL_STDIN_READ + "\n"
            "psql:<stdin>:2: ERROR:  syntax error\n",
        )
        with stack, self.assertRaises(_db.LocalDbError) as ctx:
            _db.run_sql_csv(_CONN, sql)
        self.assertEqual(str(ctx.exception), "ERROR:  syntax error")

    def test_run_pg_dump_returns_the_dump_and_raises_its_error(self):
        stack, _ = _stub_runtime(stdout="-- dump")
        with stack:
            self.assertEqual(_db.run_pg_dump(_CONN, []), "-- dump")
        stack, _ = _stub_runtime(
            returncode=1, stderr="pg_dump: error: permission denied"
        )
        with stack, self.assertRaises(_db.LocalDbError) as ctx:
            _db.run_pg_dump(_CONN, [])
        self.assertIn("permission denied", str(ctx.exception))

    def test_docker_missing_raises(self):
        with patch.object(_runtime.shutil, "which", return_value=None):
            with self.assertRaises(_db.LocalDbError):
                _db.run_sql_csv(_CONN, "select 1")

    def test_timeout_maps_to_localdberror(self):
        # A client that exceeds its timeout must surface as LocalDbError, not
        # escape as a raw TimeoutExpired the leaves don't catch.
        with (
            patch.object(_db, "_resolve_runtime", return_value="docker"),
            patch.object(
                _db.subprocess,
                "run",
                side_effect=_db.subprocess.TimeoutExpired("psql", 120),
            ),
        ):
            with self.assertRaises(_db.LocalDbError):
                _db.run_sql_csv(_CONN, "select 1")

    def test_oserror_launching_docker_maps_to_localdberror(self):
        for call in (
            _CLIENT_CALLS["run_pg_dump"],
            _CLIENT_CALLS["psql_interactive"],
        ):
            with (
                patch.object(_db, "_resolve_runtime", return_value="docker"),
                patch.object(
                    _db.subprocess, "run", side_effect=OSError("no docker")
                ),
            ):
                with self.assertRaises(_db.LocalDbError):
                    call()

    def test_psql_interactive_returns_exit_code(self):
        stack, _ = _stub_runtime(returncode=3)
        with stack:
            self.assertEqual(_db.psql_interactive(_CONN), 3)


# A dump and a value that hold a lone carriage return and one before a line
# feed. pg_dump writes a CR in a function body, a view or a default as is.
_CR_DUMP = (
    b"CREATE FUNCTION public.cr_fn() RETURNS text\n"
    b"    LANGUAGE sql\n    AS $$select 'a\rb'$$;\n"
    b"COMMENT ON FUNCTION public.cr_fn() IS 'one\r\ntwo';\n"
)
_CR_VALUE = b"a\rb\r\nc"


@skip_if_windows("The stand-in runtime starts through a #! line.")
class TestClientOutputKeepsCarriageReturns(unittest.TestCase):
    """A carriage return psql or pg_dump writes is data, so the local edge
    returns it as the client in the stack container wrote it. That client is
    Linux's on every host, Windows included."""

    def _assert_kept(self, output, run, expected, what):
        """``run()`` returns ``expected`` when the client prints ``output``,
        under this machine's line separator and under Windows'."""
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        runtime = fake_pg_client.write_fake_output_client(
            d.name, output, name="docker"
        )
        with patch.object(_db, "_resolve_runtime", return_value=runtime):
            for linesep in ("\n", "\r\n"):
                with (
                    self.subTest(linesep=linesep),
                    patch.object(_db.os, "linesep", linesep),
                ):
                    self.assertEqual(
                        run(),
                        expected,
                        f"{what}: a carriage return came back as a line feed",
                    )

    def test_dump_keeps_carriage_returns(self):
        self._assert_kept(
            _CR_DUMP,
            lambda: _db.run_pg_dump(_CONN, []),
            _CR_DUMP.decode(),
            "local db dump",
        )

    def test_query_result_keeps_carriage_returns(self):
        self._assert_kept(
            _CR_VALUE,
            lambda: _db.run_sql_results(_CONN, "select 1")[0]["rows"],
            [[_CR_VALUE.decode()]],
            "local db query",
        )

    def test_csv_value_keeps_carriage_returns(self):
        self._assert_kept(
            _CR_VALUE,
            lambda: dbexec_core.parse_csv(_db.run_sql_csv(_CONN, "select 1")),
            [{"value": _CR_VALUE.decode()}],
            "a local --csv run of psql",
        )

    def test_text_keeps_carriage_returns(self):
        self._assert_kept(
            _CR_VALUE,
            lambda: _db.run_sql_text(_CONN, "select 1"),
            _CR_VALUE.decode() + "\n",
            "a local -tAq run of psql",
        )


if __name__ == '__main__':
    unittest.main()
