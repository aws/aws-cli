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
import ast
import base64
import contextlib
import io
import json
import os
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from awscli.customizations import amplifygen3
from awscli.customizations.amplifygen3.backend_core import dbexec_core
from tests.unit.customizations.amplifygen3.backend_core import (
    pg_dump_output,
    psql_output,
)


def _stdout(fn, *args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(*args)
    return buf.getvalue()


class TestPsqlSqlArgs(unittest.TestCase):
    _SCRIPT = re.compile(
        r"^\\warn (?P<marker>[^\n]*)\n"
        r"SELECT convert_from\(decode\('(?P<b64>[A-Za-z0-9+/=]*)', 'base64'\), "
        r"pg_client_encoding\(\)\) \\gexec\n$"
    )

    def _decoded(self, script):
        match = self._SCRIPT.match(script)
        self.assertIsNotNone(match, script[:200])
        self.assertEqual(match.group("marker"), dbexec_core.PSQL_STDIN_READ)
        return base64.b64decode(match.group("b64")).decode("utf-8")

    def test_sql_that_fits_is_psql_c_itself(self):
        sql = "x" * dbexec_core.ARGV_SQL_MAX_BYTES
        self.assertEqual(dbexec_core.psql_sql_args(sql), (["-c", sql], None))

    def test_larger_sql_goes_on_stdin(self):
        sql = "x" * (dbexec_core.ARGV_SQL_MAX_BYTES + 1)
        args, stdin = dbexec_core.psql_sql_args(sql)
        self.assertEqual(args, ["-f", "-"])
        self.assertEqual(stdin, dbexec_core.psql_stdin_script(sql))

    def test_the_limit_counts_utf8_bytes(self):
        # Two bytes per character: half the limit in characters is the limit.
        fits = "\u00e9" * (dbexec_core.ARGV_SQL_MAX_BYTES // 2)
        self.assertEqual(dbexec_core.psql_sql_args(fits)[0][0], "-c")
        self.assertEqual(dbexec_core.psql_sql_args(fits + "x")[0][0], "-f")

    def test_script_carries_any_sql_unchanged_in_ascii(self):
        # Quotes, dollar quotes, backslashes, psql variables and meta-command
        # look-alikes, non-ASCII text, and more than one argv string holds.
        sql = (
            "SELECT 'it''s', $$x$$, E'\\n', ':USER', :'DBNAME';\n"
            "\\! echo not-run\nSELECT 'caf\u00e9 \u2713' \\gexec\n"
            + "-- "
            + "x" * (128 * 1024)
            + "\n"
        )
        script = dbexec_core.psql_stdin_script(sql)
        self.assertTrue(script.isascii())
        self.assertEqual(script.count("\n"), 2)
        self.assertEqual(self._decoded(script), sql)


class TestSqlReadsStdin(unittest.TestCase):
    def test_copy_from_stdin_reads_it(self):
        for sql in (
            "COPY todos FROM STDIN",
            "copy todos (id, title) from stdin with (format csv)",
            "copy todos from\n  stdin csv",
            "copy todos from /* rows */ stdin csv",
            "copy todos from -- rows\n stdin csv",
            "insert into t values (1); copy t from stdin;",
        ):
            with self.subTest(sql):
                self.assertTrue(dbexec_core.sql_reads_stdin(sql))

    def test_a_meta_command_reads_it(self):
        # psql -c runs a string that starts with a backslash as one
        # meta-command, which reads psql's input in more ways than COPY.
        for sql in (
            "\\copy todos from stdin csv",
            "\\copy todos from pstdin csv",
            "\\copy todos from '/dev/stdin' csv",
            "\\copy todos from program 'cat' csv",
            "\\i /dev/stdin",
            "  \\prompt 'name? ' name",
        ):
            with self.subTest(sql):
                self.assertTrue(dbexec_core.sql_reads_stdin(sql))

    def test_other_sql_does_not(self):
        for sql in (
            "select 1",
            "insert into todos values (1)",
            "copy todos to stdout csv",
            "select * from stdin_log",
            "select * from my_stdin",
            "select '\\copy t from pstdin'",
            "",
        ):
            with self.subTest(sql):
                self.assertFalse(dbexec_core.sql_reads_stdin(sql))


class TestPsqlRunError(unittest.TestCase):
    _STDIN = dbexec_core.psql_stdin_script("select 1")
    _MARKER = dbexec_core.PSQL_STDIN_READ + "\n"

    def _error(self, returncode, stdout="", stderr="", stdin=None, **kwargs):
        proc = SimpleNamespace(
            returncode=returncode, stdout=stdout, stderr=stderr
        )
        return dbexec_core.psql_run_error(proc, stdin, **kwargs)

    def test_a_clean_run_is_no_error(self):
        self.assertIsNone(self._error(0, stdout="a\n1\n"))
        self.assertIsNone(
            self._error(
                0, stderr="NOTICE:  x\n" + self._MARKER, stdin=self._STDIN
            )
        )

    def test_a_stdin_run_without_the_marker_read_no_sql(self):
        for stderr in ("", None, "NOTICE:  x\n"):
            with self.subTest(stderr=stderr):
                self.assertEqual(
                    self._error(0, stderr=stderr, stdin=self._STDIN),
                    dbexec_core.STDIN_UNREAD_MESSAGE,
                )
        # psql -c reads no standard input, so it prints no marker.
        self.assertIsNone(self._error(0, stderr=""))

    def test_stdin_errors_read_as_psql_c_prints_them(self):
        stderr = (
            self._MARKER + "psql:<stdin>:2: NOTICE:  n\n"
            'psql-16:<stdin>:2: ERROR:  column "nope" does not exist\n'
            "LINE 3:   nope;\n"
        )
        self.assertEqual(
            self._error(3, stderr=stderr, stdin=self._STDIN),
            'NOTICE:  n\nERROR:  column "nope" does not exist\n'
            "LINE 3:   nope;",
        )

    def test_psql_c_errors_pass_through_unchanged(self):
        stderr = "ERROR:  x\nLINE 1: a: b\nnote:<stdin>:1: kept\n"
        self.assertEqual(self._error(1, stderr=stderr), stderr.strip())

    def test_an_empty_error_falls_back_to_stdout_then_the_client(self):
        # A client killed after reading the script (OOM, say) leaves only the
        # marker on stderr: the error is its stdout, as under -c.
        self.assertEqual(
            self._error(
                137,
                stdout="partial out\n",
                stderr=self._MARKER,
                stdin=self._STDIN,
            ),
            "partial out",
        )
        self.assertEqual(
            self._error(-9, stderr=self._MARKER, stdin=self._STDIN),
            "psql failed",
        )
        self.assertEqual(self._error(1, stdout="out\n"), "out")
        self.assertEqual(
            self._error(1, stdout=None, stderr=None, name="pg_dump"),
            "pg_dump failed",
        )


class TestClientInputAndOutput(unittest.TestCase):
    """The db edges run psql and pg_dump without text mode: these encode
    what the client reads and decode what it writes."""

    def _decoded(self, stdout=b"", stderr=b"", line_end="\n"):
        proc = SimpleNamespace(returncode=0, stdout=stdout, stderr=stderr)
        dbexec_core.decode_client_output(proc, line_end)
        return proc

    def test_stdout_keeps_every_carriage_return(self):
        self.assertEqual(
            self._decoded(b"caf\xc3\xa9 a\rb\r\nc\n").stdout,
            "caf\u00e9 a\rb\r\nc\n",
        )

    def test_only_a_text_mode_line_end_reads_as_a_newline(self):
        # A C runtime in text mode (Windows) writes each newline as \r\n and a
        # lone \r as is, so a \r before a newline comes out as \r\r\n.
        self.assertEqual(
            self._decoded(b"a\rb\r\r\nc\r\n", line_end="\r\n").stdout,
            "a\rb\r\nc\n",
        )

    def test_stderr_reads_as_text_mode_read_it(self):
        self.assertEqual(
            self._decoded(stderr=b"one\r\ntwo\rthree\n").stderr,
            "one\ntwo\nthree\n",
        )

    def test_input_is_utf8_with_each_newline_as_the_line_separator(self):
        self.assertEqual(
            dbexec_core.encode_client_input("\u00e9\nb\n"),
            f"\u00e9{os.linesep}b{os.linesep}".encode(),
        )
        self.assertIsNone(dbexec_core.encode_client_input(None))


class TestIsPrivilegeError(unittest.TestCase):
    def test_role_refusals(self):
        for message in (
            "ERROR:  42501: permission denied for table user",
            "ERROR:  42501: permission denied for schema auth",
            "ERROR:  42501: must be owner of table orders",
        ):
            with self.subTest(message=message):
                self.assertTrue(dbexec_core.is_privilege_error(message))

    def test_other_errors(self):
        for message in (
            'ERROR:  syntax error at or near "selec"',
            "psql: error: connection to server failed: timeout expired",
            'ERROR:  relation "orders" does not exist',
            # Wording alone is not a refusal of the role: a container runtime
            # that cannot reach its socket says "permission denied" too.
            "ERROR:  permission denied for table user",
            "docker: Got permission denied while trying to connect to the "
            "Docker daemon socket",
        ):
            with self.subTest(message=message):
                self.assertFalse(dbexec_core.is_privilege_error(message))


# What psql 16 prints on stderr under VERBOSITY=verbose (captured).
_MISSING_TABLE = (
    'ERROR:  42P01: relation "no_such_t" does not exist\n'
    "LINE 1: select * from no_such_t\n"
    "                      ^\n"
    "LOCATION:  parserOpenTable, parse_relation.c:1449\n"
)
_DUPLICATE_KEY = (
    'ERROR:  23505: duplicate key value violates unique constraint "u_pkey"\n'
    "DETAIL:  Key (i)=(1) already exists.\n"
    "SCHEMA NAME:  pg_temp_3\n"
    "TABLE NAME:  u\n"
    "CONSTRAINT NAME:  u_pkey\n"
    "LOCATION:  _bt_check_unique, nbtinsert.c:666\n"
)
_TIMED_OUT = (
    "ERROR:  57014: canceling statement due to statement timeout\n"
    "LOCATION:  ProcessInterrupts, postgres.c:3394\n"
)
# libpq's connect and login failures, which carry no SQLSTATE.
_NO_CONNECTION = (
    'psql: error: connection to server on socket "/x/.s.PGSQL.5432" '
    "failed: No such file or directory\n"
)
_BAD_LOGIN = (
    'psql: error: connection to server at "h" (10.0.0.1), port 5432 failed: '
    'FATAL:  password authentication failed for user "u"\n'
)
# libpq's message when sslmode=verify-full rejects the server's certificate.
_TLS_VERIFY_FAILED = (
    'psql: error: connection to server at "h" (10.0.0.1), port 5432 failed: '
    'SSL error: certificate verify failed\n'
)


class TestSqlstate(unittest.TestCase):
    _STATUS = "Check the backend is deployed."

    def test_reads_the_first_sqlstate(self):
        self.assertEqual(dbexec_core.sqlstate(_MISSING_TABLE), "42P01")
        self.assertEqual(
            dbexec_core.sqlstate(
                "FATAL:  57P03: the database system is starting up"
            ),
            "57P03",
        )
        self.assertIsNone(dbexec_core.sqlstate(_NO_CONNECTION))
        self.assertIsNone(dbexec_core.sqlstate("ERROR:  syntax error"))

    def test_pg_dump_server_major_reads_a_version_mismatch(self):
        # pg_dump 15 and later, then pg_dump 14 and earlier.
        for message, major in (
            (
                "pg_dump: error: aborting because of server version mismatch\n"
                "pg_dump: detail: server version: 18.1; pg_dump version: 17.6\n",
                18,
            ),
            (
                "pg_dump: error: server version: 15.4; pg_dump version: 14.9\n"
                "pg_dump: error: aborting because of server version mismatch\n",
                15,
            ),
            # A renamed binary names itself so.
            (
                "pg_dump17: error: aborting because of server version mismatch\n"
                "pg_dump17: detail: server version: 18.1; pg_dump17 version: 17.6\n",
                18,
            ),
        ):
            with self.subTest(major=major):
                self.assertEqual(
                    dbexec_core.pg_dump_server_major(message), major
                )
        self.assertIsNone(dbexec_core.pg_dump_server_major(_NO_CONNECTION))
        self.assertIsNone(
            dbexec_core.pg_dump_server_major("-- server version: 17.9\n")
        )
        # Both phrases, but not on pg_dump's line naming both versions.
        self.assertIsNone(
            dbexec_core.pg_dump_server_major(
                "wrapper: server version: 9\n"
                "pg_dump: error: aborting because of server version mismatch\n"
            )
        )

    def test_psql_args_ask_for_the_sqlstate(self):
        args = list(dbexec_core.PSQL_SCRIPT_ARGS)
        self.assertIn("VERBOSITY=verbose", args)
        self.assertEqual(args[args.index("VERBOSITY=verbose") - 1], "-v")

    def test_run_error_drops_the_lines_verbose_adds(self):
        proc = SimpleNamespace(returncode=1, stdout="", stderr=_DUPLICATE_KEY)
        self.assertEqual(
            dbexec_core.psql_run_error(proc, None),
            'ERROR:  23505: duplicate key value violates unique constraint "u_pkey"\n'
            "DETAIL:  Key (i)=(1) already exists.",
        )

    def test_run_error_drops_the_server_source_line(self):
        proc = SimpleNamespace(returncode=1, stdout="", stderr=_MISSING_TABLE)
        self.assertEqual(
            dbexec_core.psql_run_error(proc, None),
            'ERROR:  42P01: relation "no_such_t" does not exist\n'
            "LINE 1: select * from no_such_t\n"
            "                      ^",
        )

    def test_an_error_the_database_sent_does_not_blame_the_target(self):
        for message in (
            _MISSING_TABLE,
            _DUPLICATE_KEY,
            _TIMED_OUT,
            "ERROR:  42601: syntax error at or near \"selec\"",
            "ERROR:  23505: duplicate key value violates unique constraint",
            "ERROR:  25P02: current transaction is aborted",
        ):
            with self.subTest(message=message):
                resolution = dbexec_core.error_resolution(
                    message, self._STATUS
                )
                self.assertNotIn(self._STATUS, resolution)
                self.assertIn(dbexec_core.sqlstate(message), resolution)

    def test_a_privilege_error_points_at_the_sql(self):
        for message in (
            "ERROR:  42501: permission denied for table user",
            "ERROR:  42501: must be owner of table orders",
        ):
            with self.subTest(message=message):
                self.assertEqual(
                    dbexec_core.error_resolution(message, self._STATUS),
                    "Check your SQL.",
                )

    def test_a_target_problem_keeps_the_status_hint(self):
        for message in (
            _NO_CONNECTION,
            _BAD_LOGIN,
            "docker: Cannot connect to the Docker daemon",
            "FATAL:  57P01: terminating connection due to administrator command",
            "FATAL:  57P03: the database system is starting up",
            "FATAL:  53300: sorry, too many clients already",
            "ERROR:  53100: could not extend file: No space left on device",
            "ERROR:  58030: could not write to file",
            "ERROR:  XX001: invalid page in block 7",
            "ERROR:  08006: connection failure",
        ):
            with self.subTest(message=message):
                self.assertEqual(
                    dbexec_core.error_resolution(message, self._STATUS),
                    f"Check your SQL. {self._STATUS}",
                )

    def test_a_refused_login_ran_no_sql(self):
        # The relay's 28000, as libpq prints it: no SQLSTATE, and no SQL ran.
        message = (
            'psql: error: connection to server at "br-1.example" (10.0.0.1), '
            'port 5432 failed: FATAL:  IAM authentication failed'
        )
        self.assertTrue(dbexec_core.is_login_refusal(message))
        self.assertEqual(
            dbexec_core.error_resolution(message, self._STATUS),
            self._STATUS,
        )

    def test_a_failed_certificate_check_ran_no_sql(self):
        # The TLS handshake failed, so neither the SQL nor the
        # deployment is the cause.
        self.assertTrue(dbexec_core.is_tls_verify_failure(_TLS_VERIFY_FAILED))
        self.assertEqual(
            dbexec_core.error_resolution(_TLS_VERIFY_FAILED, self._STATUS),
            self._STATUS,
        )

    def test_other_errors_are_not_a_failed_certificate_check(self):
        for message in (
            _NO_CONNECTION,
            _BAD_LOGIN,
            _MISSING_TABLE,
            "",
            None,
            # The server answered: the phrase is the SQL's own value.
            'ERROR:  22P02: invalid input syntax for type integer: '
            '"certificate verify failed"',
        ):
            with self.subTest(message=message):
                self.assertFalse(dbexec_core.is_tls_verify_failure(message))

    def test_other_errors_are_not_a_refused_login(self):
        for message in (_NO_CONNECTION, _BAD_LOGIN, _MISSING_TABLE, "", None):
            with self.subTest(message=message):
                self.assertFalse(dbexec_core.is_login_refusal(message))

    def test_privilege_by_sqlstate_not_by_wording(self):
        # A message that quotes "permission denied" in a value is not 42501.
        self.assertFalse(
            dbexec_core.is_privilege_error(
                'ERROR:  23514: new row violates check constraint "permission denied"'
            )
        )
        self.assertTrue(
            dbexec_core.is_privilege_error(
                "ERROR:  42501: must be owner of table t"
            )
        )


class TestSplitCsv(unittest.TestCase):
    def test_string_is_split_and_trimmed(self):
        self.assertEqual(
            dbexec_core.split_csv(" public , personal ,,"),
            ["public", "personal"],
        )

    def test_list_values_are_flattened(self):
        # action='append' + comma tokens in a single flag: both are expanded.
        self.assertEqual(
            dbexec_core.split_csv(["public", "a,b"]), ["public", "a", "b"]
        )

    def test_empty_returns_default(self):
        self.assertEqual(
            dbexec_core.split_csv(None, default=["public"]), ["public"]
        )
        self.assertEqual(
            dbexec_core.split_csv("", default=["public"]), ["public"]
        )
        self.assertEqual(dbexec_core.split_csv(None), [])


class TestResolveOutputFormat(unittest.TestCase):
    def test_follows_json_mode(self):
        self.assertEqual(dbexec_core.resolve_output_format(True), "json")
        self.assertEqual(dbexec_core.resolve_output_format(False), "table")


class TestParseAndRender(unittest.TestCase):
    def test_parse_csv_roundtrip(self):
        rows = dbexec_core.parse_csv("a,b\n1,2\n3,4\n")
        self.assertEqual(rows, [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}])

    def test_parse_empty(self):
        self.assertEqual(dbexec_core.parse_csv(""), [])

    def test_render_json(self):
        out = _stdout(dbexec_core.render_rows, [{"a": 1}], "json")
        self.assertEqual(json.loads(out), [{"a": 1}])

    def test_render_table_counts_rows(self):
        out = _stdout(
            dbexec_core.render_rows, [{"a": "1"}, {"a": "2"}], "table"
        )
        self.assertIn("(2 rows)", out)

    def test_render_table_empty(self):
        self.assertIn(
            "(0 rows)", _stdout(dbexec_core.render_rows, [], "table")
        )

    def test_render_non_ascii_json(self):
        # Non-ASCII data must render without raising (UTF-8), not blow up on a
        # non-UTF-8 stdout locale as print() could.
        out = _stdout(dbexec_core.render_rows, [{"name": "café"}], "json")
        self.assertEqual(json.loads(out), [{"name": "café"}])


class TestPsqlScriptArgs(unittest.TestCase):
    def test_skips_psqlrc_and_stops_on_the_first_error(self):
        args = list(dbexec_core.PSQL_SCRIPT_ARGS)
        # -X: a user's ~/.psqlrc (\x, \pset null, \timing) would change
        # the output the CLI parses.
        self.assertIn("-X", args)
        self.assertEqual(args[args.index("-v") + 1], "ON_ERROR_STOP=1")

    # The psql argv lists allowed to read ~/.psqlrc: the interactive shells
    # (the host's ~/.psqlrc with a host psql; in a container, the image's: none).
    _INTERACTIVE = {"psql_interactive", "_relay_connect"}

    def _argv_lists(self, tree):
        """(function, list) for each list literal that runs psql: one holding
        the name ``psql``, the string "psql" (a container entrypoint),
        ``*f(psql)`` (the cloud edge's host-or-container client argv), or
        ``*argv`` where ``argv, ... = f("psql", ...)`` in an enclosing function,
        or a list passed beside such a name (the local edge's
        ``_run_client(client, [...])``). A list in a nested function is
        reported once, under the innermost."""
        seen = set()
        functions = [
            n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
        ]

        def psql_argv_names(fn):
            names = set()
            for node in ast.walk(fn):
                if not (
                    isinstance(node, ast.Assign)
                    and isinstance(node.value, ast.Call)
                ):
                    continue
                call = node.value
                if not (
                    call.args
                    and isinstance(call.args[0], ast.Constant)
                    and call.args[0].value == "psql"
                ):
                    continue
                for target in node.targets:
                    first = (
                        target.elts[0]
                        if isinstance(target, ast.Tuple)
                        else target
                    )
                    if isinstance(first, ast.Name):
                        names.add(first.id)
            return names

        def names_psql(e, argv_names):
            return (
                (isinstance(e, ast.Name) and e.id == "psql")
                or (isinstance(e, ast.Constant) and e.value == "psql")
                or (
                    isinstance(e, ast.Starred)
                    and isinstance(e.value, ast.Call)
                    and any(
                        isinstance(a, ast.Name) and a.id == "psql"
                        for a in e.value.args
                    )
                )
                or (
                    isinstance(e, ast.Starred)
                    and isinstance(e.value, ast.Name)
                    and e.value.id in argv_names
                )
            )

        def runs_psql(node, argv_names):
            # A list holding psql, or the args passed beside a psql client
            # (``_run_client(client, [...])``).
            if isinstance(node, ast.List):
                return any(names_psql(e, argv_names) for e in node.elts)
            return False

        for fn in reversed(functions):
            argv_names = set().union(
                *(
                    psql_argv_names(outer)
                    for outer in functions
                    if any(inner is fn for inner in ast.walk(outer))
                )
            )
            lists = [n for n in ast.walk(fn) if runs_psql(n, argv_names)]
            for call in ast.walk(fn):
                if isinstance(call, ast.Call) and any(
                    isinstance(a, ast.Name) and a.id in argv_names
                    for a in call.args
                ):
                    lists += [a for a in call.args if isinstance(a, ast.List)]
            for node in lists:
                if id(node) not in seen:
                    seen.add(id(node))
                    yield fn.name, node

    @staticmethod
    def _takes_script_args(argv):
        return any(
            isinstance(e, ast.Starred)
            and isinstance(e.value, ast.Attribute)
            and e.value.attr == "PSQL_SCRIPT_ARGS"
            for e in argv.elts
        )

    def test_every_psql_runner_uses_them(self):
        # Each non-interactive psql argv takes PSQL_SCRIPT_ARGS rather than
        # spelling out its own flags, so none can drop -X.
        package = Path(amplifygen3.__file__).parent
        core = Path(dbexec_core.__file__).resolve()
        offenders, runners = [], 0
        for path in sorted(package.rglob("*.py")):
            if path.resolve() == core:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            where = path.relative_to(package)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and node.value == "ON_ERROR_STOP=1"
                ):
                    offenders.append(
                        f"{where}:{node.lineno} spells ON_ERROR_STOP=1"
                    )
            for fn, argv in self._argv_lists(tree):
                if fn in self._INTERACTIVE:
                    continue
                runners += 1
                if not self._takes_script_args(argv):
                    offenders.append(
                        f"{where}:{argv.lineno} ({fn}) lacks PSQL_SCRIPT_ARGS"
                    )
        self.assertEqual(offenders, [], "use dbexec_core.PSQL_SCRIPT_ARGS")
        # The scan sees the runners it guards (backend run_sql, local _run_sql).
        self.assertGreaterEqual(runners, 2)


# Real psql output for one multi-statement -c string under
# result_set_args(FIXTURE_MARKER), captured from psql 16 and psql 18 (the two
# printed the same bytes) against Postgres 16. The SQL:
#   begin; select 1 as a; select 2 as b, E'x\ny,z' as c; select null::text as x;
#   select ''::text as e, null::text as n; create temp table t(i int);
#   insert into t values (1),(2); select * from t where false; select 'T' as t;
#   select; select 1 as a, 2 as a; rollback
FIXTURE_MARKER = "0123456789abcdef0123456789abcdef"
FIXTURE_PSQL_16_18 = (
    'BEGIN\n'
    'T0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdefa\x1e'
    '0123456789abcdef0123456789abcdef1\x1e'
    '0123456789abcdef0123456789abcdef(1 row)\n'
    'T0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdefb\x00c\x1e'
    '0123456789abcdef0123456789abcdef2\x00x\n'
    'y,z\x1e'
    '0123456789abcdef0123456789abcdef(1 row)\n'
    'T0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdefx\x1e'
    '0123456789abcdef0123456789abcdefN0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdef(1 row)\n'
    'T0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdefe\x00n\x1e'
    '0123456789abcdef0123456789abcdef\x00N0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdef(1 row)\n'
    'CREATE TABLE\n'
    'INSERT 0 2\n'
    'T0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdefi\x1e'
    '0123456789abcdef0123456789abcdef(0 rows)\n'
    'T0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdeft\x1e'
    '0123456789abcdef0123456789abcdefT\x1e'
    '0123456789abcdef0123456789abcdef(1 row)\n'
    'T0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdef(1 row)\n'
    'T0123456789abcdef0123456789abcdef\x1e'
    '0123456789abcdef0123456789abcdefa\x00a\x1e'
    '0123456789abcdef0123456789abcdef1\x002\x1e'
    '0123456789abcdef0123456789abcdef(1 row)\n'
    'ROLLBACK\n'
)


class TestResultSets(unittest.TestCase):
    def test_parses_every_result_of_real_psql_output(self):
        results = dbexec_core.parse_results(FIXTURE_PSQL_16_18, FIXTURE_MARKER)
        self.assertEqual(
            results,
            [
                {"command": "BEGIN"},
                {"columns": ["a"], "rows": [["1"]], "rowCount": 1},
                {
                    "columns": ["b", "c"],
                    "rows": [["2", "x\ny,z"]],
                    "rowCount": 1,
                },
                # A one-column NULL row is a row, and NULL is not ''.
                {"columns": ["x"], "rows": [[None]], "rowCount": 1},
                {"columns": ["e", "n"], "rows": [["", None]], "rowCount": 1},
                {"command": "CREATE TABLE"},
                {"command": "INSERT 0 2"},
                {"columns": ["i"], "rows": [], "rowCount": 0},
                {"columns": ["t"], "rows": [["T"]], "rowCount": 1},
                {"columns": [], "rows": [[]], "rowCount": 1},
                {"columns": ["a", "a"], "rows": [["1", "2"]], "rowCount": 1},
                {"command": "ROLLBACK"},
            ],
        )

    def test_args_carry_the_marker_and_replace_csv(self):
        args = dbexec_core.result_set_args("m")
        self.assertNotIn("--csv", args)
        self.assertIn("--field-separator-zero", args)
        for option in (
            "recordsep=\x1em",
            "title=Tm",
            "null=Nm",
            "footer=on",
            "expanded=off",
            "tuples_only=off",
        ):
            self.assertEqual(args[args.index(option) - 1], "-P")

    def test_markers_differ_per_run(self):
        self.assertNotEqual(
            dbexec_core.new_result_marker(), dbexec_core.new_result_marker()
        )
        self.assertEqual(len(dbexec_core.new_result_marker()), 32)

    def test_values_that_look_like_psql_framing_stay_values(self):
        args = dbexec_core.result_set_args("m1")
        tricky = [
            "T",
            "(1 row)",
            "BEGIN",
            "a\nINSERT 0 1",
            "\x1e",
            "Tm2",
            "\x1em2",
            "N",
            "",
            " lead",
            "trail\n",
            "Nm2",
        ]
        rows = [[v] for v in tricky]
        text = psql_output.unaligned(
            args,
            "BEGIN",
            (["v"], rows),
            (["v", "w"], [["T", None]]),
            "COMMIT",
        )
        self.assertEqual(
            dbexec_core.parse_results(text, "m1"),
            [
                {"command": "BEGIN"},
                {"columns": ["v"], "rows": rows, "rowCount": len(rows)},
                {"columns": ["v", "w"], "rows": [["T", None]], "rowCount": 1},
                {"command": "COMMIT"},
            ],
        )

    def test_no_output_is_no_results(self):
        self.assertEqual(dbexec_core.parse_results("", "m"), [])
        self.assertEqual(
            dbexec_core.parse_results("INSERT 0 1\n", "m"),
            [{"command": "INSERT 0 1"}],
        )

    def test_a_count_that_does_not_match_fails_closed(self):
        args = dbexec_core.result_set_args("m")
        text = psql_output.unaligned(args, (["a"], [["1"], ["2"]]))
        with self.assertRaises(dbexec_core.ResultParseError):
            dbexec_core.parse_results(
                text.replace("(2 rows)", "(3 rows)"), "m"
            )

    def test_a_row_of_the_wrong_width_fails_closed(self):
        args = dbexec_core.result_set_args("m")
        text = psql_output.unaligned(args, (["a", "b"], [["1", "2"]]))
        with self.assertRaises(dbexec_core.ResultParseError):
            dbexec_core.parse_results(text.replace("1\x002", "1"), "m")

    def test_a_truncated_result_set_fails_closed(self):
        with self.assertRaises(dbexec_core.ResultParseError):
            dbexec_core.parse_results("Tm\x1em", "m")

    def test_results_json_numbers_every_result(self):
        results = dbexec_core.parse_results(FIXTURE_PSQL_16_18, FIXTURE_MARKER)
        # Leave out "select 1 as a, 2 as a" (see the duplicate-column test).
        results = [r for r in results if r.get("columns") != ["a", "a"]]
        entries = dbexec_core.results_json(results)
        self.assertEqual(
            [e["result"] for e in entries], list(range(1, len(results) + 1))
        )
        self.assertEqual(entries[0], {"result": 1, "command": "BEGIN"})
        self.assertEqual(
            entries[3],
            {
                "result": 4,
                "columns": ["x"],
                "rows": [{"x": None}],
                "rowCount": 1,
            },
        )
        self.assertEqual(
            entries[6], {"result": 7, "command": "INSERT 0 2", "rowCount": 2}
        )

    def test_duplicate_column_names_cannot_be_json_objects(self):
        result = {
            "columns": ["a", "b", "a"],
            "rows": [["first", "2", "third"]],
            "rowCount": 1,
        }
        with self.assertRaisesRegex(dbexec_core.DuplicateColumnError, "a$"):
            dbexec_core.result_rows(result)
        with self.assertRaises(dbexec_core.DuplicateColumnError):
            dbexec_core.results_json([result])
        # The table keeps both values.
        table = _stdout(dbexec_core.render_results_table, [result])
        self.assertIn("first", table)
        self.assertIn("third", table)

    def test_copy_to_stdout_rows_are_not_read_as_tags(self):
        with self.assertRaisesRegex(
            dbexec_core.ResultParseError, "not a result set or a command tag"
        ):
            dbexec_core.parse_results("1\tfoo\n2\tbar\nCOPY 2\n", "m")

    def test_command_tags_of_every_shape_read_as_tags(self):
        tags = [
            "BEGIN",
            "DO",
            "CREATE TABLE",
            "INSERT 0 1",
            "UPDATE 12",
            "SELECT 5",
            "ALTER DEFAULT PRIVILEGES",
            "COPY 2",
        ]
        self.assertEqual(
            dbexec_core.parse_results("\n".join(tags) + "\n", "m"),
            [{"command": t} for t in tags],
        )

    def test_a_translated_footer_still_counts(self):
        args = dbexec_core.result_set_args("m")
        text = psql_output.unaligned(args, (["a"], [["1"]]))
        self.assertEqual(
            dbexec_core.parse_results(
                text.replace("(1 row)", "(1 Zeile)"), "m"
            ),
            [{"columns": ["a"], "rows": [["1"]], "rowCount": 1}],
        )

    def test_a_footer_that_is_not_one_fails_closed(self):
        args = dbexec_core.result_set_args("m")
        text = psql_output.unaligned(args, (["a"], [["1"]]))
        with self.assertRaises(dbexec_core.ResultParseError):
            dbexec_core.parse_results(text.replace("(1 row)", "1 row"), "m")

    def test_run_results_runs_once_with_a_fresh_marker(self):
        calls = []

        def run(sql, format_args):
            calls.append((sql, format_args))
            return psql_output.unaligned(format_args, "BEGIN")

        self.assertEqual(
            dbexec_core.run_results(run, "begin"), [{"command": "BEGIN"}]
        )
        dbexec_core.run_results(run, "begin")
        self.assertEqual([sql for sql, _ in calls], ["begin", "begin"])
        self.assertNotEqual(calls[0][1], calls[1][1])

    def test_table_prints_each_result_with_its_own_count(self):
        out = _stdout(
            dbexec_core.render_results_table,
            dbexec_core.parse_results(FIXTURE_PSQL_16_18, FIXTURE_MARKER),
        )
        self.assertEqual(out.count("(1 row)"), 7)
        # Both "a" columns keep their values in the table.
        self.assertIn("a  a\n-  -\n1  2\n", out)
        self.assertEqual(out.count("(0 rows)"), 1)
        self.assertIn("BEGIN\n", out)
        self.assertIn("INSERT 0 2\n", out)
        self.assertNotIn("(3 rows)", out)

    def test_table_counts_a_null_row(self):
        out = _stdout(
            dbexec_core.render_results_table,
            [{"columns": ["x"], "rows": [[None]], "rowCount": 1}],
        )
        self.assertEqual(out, "x\n-\n \n(1 row)\n")

    def test_table_of_nothing_says_zero_rows(self):
        self.assertEqual(
            _stdout(dbexec_core.render_results_table, []), "(0 rows)\n"
        )


class TestLintHelpers(unittest.TestCase):
    def test_level_rank_ordering(self):
        self.assertGreater(
            dbexec_core.level_rank("error"), dbexec_core.level_rank("warning")
        )
        self.assertGreater(
            dbexec_core.level_rank("warning"), dbexec_core.level_rank("info")
        )
        # Unknown levels sort as warning.
        self.assertEqual(
            dbexec_core.level_rank("bogus"), dbexec_core.level_rank("warning")
        )

    def test_filter_findings_by_min_level(self):
        findings = [
            {"level": "info"},
            {"level": "warning"},
            {"level": "error"},
        ]
        kept = dbexec_core.filter_findings(findings, "warning")
        self.assertEqual([f["level"] for f in kept], ["warning", "error"])

    def test_worst_level_rank(self):
        self.assertEqual(
            dbexec_core.worst_level_rank(
                [{"level": "warning"}, {"level": "error"}]
            ),
            dbexec_core.level_rank("error"),
        )
        self.assertEqual(dbexec_core.worst_level_rank([]), -1)

    def test_plpgsql_check_sql_quotes_schemas(self):
        sql = dbexec_core.plpgsql_check_sql(["public", "o'brien"])
        # Schema names are single-quote escaped into a text[] literal.
        self.assertIn("'public'", sql)
        self.assertIn("'o''brien'", sql)
        self.assertIn("plpgsql_check_function_tb", sql)

    def test_catalog_lint_sql_covers_pk_and_fk(self):
        sql = dbexec_core.catalog_lint_sql(["public"])
        self.assertIn("no primary key", sql)
        self.assertIn("no covering index", sql)

    def test_security_lint_sql_covers_every_lint(self):
        sql = dbexec_core.security_lint_sql(["public"])
        for lint in (
            "rls_disabled_in_public",
            "policy_exists_rls_disabled",
            "rls_enabled_no_policy",
            "security_definer_view",
            "function_search_path_mutable",
            "permissive_rls_policy",
            "auth_rls_initplan",
            "multiple_permissive_policies",
            "no_api_grant",
        ):
            self.assertIn(f"'{lint}'", sql)
        self.assertIn("'anon', 'authenticated'", sql)

    def test_security_lint_sql_flags_no_policy_and_no_grant_tables(self):
        sql = dbexec_core.security_lint_sql(["public"])
        # RLS on with no policy is a warning when an API role can reach the
        # table (its reads come back empty), info otherwise.
        self.assertIn(
            "THEN 'info' ELSE 'warning' END,\n       'rls_enabled_no_policy'",
            sql,
        )
        self.assertIn(
            "CASE WHEN e.oid IS NULL OR rel.relispartition THEN 'info'", sql
        )
        self.assertIn("FROM rel LEFT JOIN exposed e ON e.oid = rel.oid", sql)
        # No grant to anon/authenticated: a warning, skipped for partitions
        # (reached through their parent) and when the API roles do not exist.
        no_grant = sql.split("'no_api_grant'")[1].split("UNION ALL")[0]
        self.assertIn(
            "'warning'", sql.split("'no_api_grant'")[0].rsplit("SELECT", 1)[1]
        )
        self.assertIn("NOT rel.relispartition", no_grant)
        self.assertIn("EXISTS (SELECT 1 FROM api_role)", no_grant)
        self.assertIn(
            "NOT EXISTS (SELECT 1 FROM exposed e WHERE e.oid = rel.oid)",
            no_grant,
        )

    def test_security_lint_sql_quotes_schemas(self):
        sql = dbexec_core.security_lint_sql(["public", "o'brien"])
        self.assertIn("'o''brien'", sql)

    def test_merge_findings_pads_to_union_of_columns(self):
        merged = dbexec_core.merge_findings(
            [{"schema": "public", "level": "warning", "sqlstate": "42P01"}],
            [{"schema": "public", "level": "error", "lint": "rls"}],
        )
        self.assertEqual(
            merged,
            [
                {
                    "schema": "public",
                    "level": "warning",
                    "sqlstate": "42P01",
                    "lint": "",
                },
                {
                    "schema": "public",
                    "level": "error",
                    "sqlstate": "",
                    "lint": "rls",
                },
            ],
        )
        self.assertEqual(dbexec_core.merge_findings([], []), [])


class TestBuildDumpArgs(unittest.TestCase):
    def test_no_schema_excludes_internal_schemas(self):
        args = dbexec_core.build_dump_args()
        for schema in dbexec_core.BACKEND_INTERNAL_SCHEMAS:
            self.assertIn(f"--exclude-schema={schema}", args)

    def test_excludes_every_reserved_schema_but_extensions(self):
        # A copy of the backend's reserved schema names a database can hold,
        # the ones no user role may create or rename a schema to. Update it
        # with the backend's list. The internal schema's retired name is still
        # reserved but no database the CLI reaches holds it.
        backend_reserved_schemas = (
            "amplify",
            "auth",
            "extensions",
            "realtime",
            "storage",
        )
        excluded = [
            a
            for a in dbexec_core.build_dump_args()
            if a.startswith("--exclude-schema=")
        ]
        self.assertEqual(
            excluded,
            [
                "--exclude-schema=amplify",
                "--exclude-schema=auth",
                "--exclude-schema=realtime",
                "--exclude-schema=storage",
            ],
        )
        # extensions holds the user's own extensions, so it is dumped.
        self.assertEqual(
            set(dbexec_core.BACKEND_INTERNAL_SCHEMAS),
            set(backend_reserved_schemas) - {"extensions"},
        )

    def test_explicit_schema_is_verbatim_no_excludes(self):
        args = dbexec_core.build_dump_args(schemas=["public", "shop"])
        self.assertIn("--schema=public", args)
        self.assertIn("--schema=shop", args)
        self.assertFalse(any(a.startswith("--exclude-schema=") for a in args))

    def test_data_only_and_excludes(self):
        args = dbexec_core.build_dump_args(
            data_only=True, excludes=["t1", "t2"]
        )
        self.assertIn("--data-only", args)
        self.assertIn("--exclude-table=t1", args)
        self.assertIn("--exclude-table=t2", args)

    def test_table_dumps_only_the_named_tables(self):
        # Copying chosen tables between environments dumps just those tables.
        args = dbexec_core.build_dump_args(
            data_only=True, tables=["public.slots", "public.teachers"]
        )
        self.assertEqual(
            args,
            [
                "--data-only",
                # A misspelled table fails the dump rather than going missing.
                "--strict-names",
                "--table=public.slots",
                "--table=public.teachers",
            ]
            # pg_dump ignores --exclude-schema with --table; these still apply.
            + [
                f"--exclude-table={schema}.*"
                for schema in dbexec_core.BACKEND_INTERNAL_SCHEMAS
            ],
        )


def _entry(name, kind, body, schema="-", owner="postgres"):
    """An entry as pg_dump's plain format writes it."""
    return (
        f"--\n-- Name: {name}; Type: {kind}; Schema: {schema}; "
        f"Owner: {owner}\n--\n\n{body}\n\n"
    )


def _default_acl(role, statement_role=None, schema="public"):
    """A ``DEFAULT ACL`` entry: ``role``'s default privileges on tables."""
    in_schema = "" if schema == "-" else f" IN SCHEMA {schema}"
    return _entry(
        "DEFAULT PRIVILEGES FOR TABLES",
        "DEFAULT ACL",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {statement_role or role}"
        f"{in_schema} GRANT SELECT ON TABLES TO anon;",
        schema=schema,
        owner=role,
    )


_TRIGGER = _entry(
    "t",
    "EVENT TRIGGER",
    "CREATE EVENT TRIGGER t ON ddl_command_end\n"
    "   EXECUTE FUNCTION amplify.f();\n\n\n"
    "ALTER EVENT TRIGGER t OWNER TO postgres;",
)
_TABLE = _entry(
    "notes",
    "TABLE",
    "CREATE TABLE public.notes (\n    body text\n);",
    schema="public",
)
_EXTENSIONS_SCHEMA = _entry(
    "extensions",
    "SCHEMA",
    "CREATE SCHEMA extensions;\n\n\nALTER SCHEMA extensions OWNER TO postgres;",
)
_EXTENSION = _entry(
    "citext",
    "EXTENSION",
    "CREATE EXTENSION IF NOT EXISTS citext WITH SCHEMA extensions;",
    owner="-",
)
_EXTENSION_COMMENT = _entry(
    "EXTENSION citext",
    "COMMENT",
    "COMMENT ON EXTENSION citext IS 'data type for case-insensitive "
    "character strings';",
    owner="",
)
_FOOTER = "--\n-- PostgreSQL database dump complete\n--\n\n"
_LOGIN = pg_dump_output.LOGIN


def _restorable(dump, login=_LOGIN):
    return dbexec_core.drop_backend_entries(dump, login)


class TestDropBackendEntries(unittest.TestCase):
    def test_matches_pg_restores_output_cut_as_the_login_restores_it(self):
        self.assertEqual(
            _restorable(pg_dump_output.WITH_EVENT_TRIGGERS),
            pg_dump_output.RESTORABLE,
        )

    def test_drops_the_event_trigger_entries_pg_restore_leaves_out(self):
        # pg_restore cut the same dump at its own entry boundaries, so the
        # dump cut with and without the event triggers reads the same.
        self.assertEqual(
            _restorable(pg_dump_output.WITHOUT_EVENT_TRIGGERS),
            pg_dump_output.RESTORABLE,
        )

    def test_reads_windows_line_endings(self):
        # pg_dump in text mode on Windows ends every line with \r\n.
        self.assertEqual(
            _restorable(
                pg_dump_output.WITH_EVENT_TRIGGERS.replace("\n", "\r\n")
            ),
            pg_dump_output.RESTORABLE.replace("\n", "\r\n"),
        )

    def test_keeps_a_carriage_return_inside_a_statement(self):
        # A function body or a string may hold a bare \r of its own.
        function = _entry(
            "f()",
            "FUNCTION",
            "CREATE FUNCTION public.f() RETURNS text\n    LANGUAGE sql\n"
            "    AS $$select 'a\rb'$$;",
            schema="public",
        )
        dump = _TABLE + function + _TRIGGER + _default_acl("amplify") + _FOOTER
        self.assertEqual(_restorable(dump), _TABLE + function + _FOOTER)

    def test_drops_an_event_trigger_and_its_comment_and_label(self):
        comment = _entry(
            "EVENT TRIGGER t",
            "COMMENT",
            "COMMENT ON EVENT TRIGGER t IS 'it''s\n--\n-- Name: x';",
        )
        label = _entry(
            "EVENT TRIGGER t",
            "SECURITY LABEL",
            "SECURITY LABEL FOR \"my provider\" ON EVENT TRIGGER t IS 'x';",
        )
        dump = _TABLE + _TRIGGER + comment + label + _FOOTER
        self.assertEqual(_restorable(dump), _TABLE + _FOOTER)

    def test_drops_an_event_trigger_at_the_end_of_the_dump(self):
        self.assertEqual(_restorable(_TABLE + _TRIGGER), _TABLE)

    def test_drops_the_default_privileges_of_every_other_role(self):
        # Only a role itself, or a superuser, can change its default
        # privileges, and every role but the login is the backend's.
        others = (
            _default_acl("amplify")
            + _default_acl("service_role", schema="-")
            + _default_acl("My Role", '"My Role"')
            + _default_acl("amplify_admin2")
        )
        own = _default_acl(_LOGIN) + _default_acl(_LOGIN, schema="-")
        dump = _TABLE + others + own + _FOOTER
        self.assertEqual(_restorable(dump), _TABLE + own + _FOOTER)

    def test_keeps_the_default_privileges_of_the_login_it_is_given(self):
        for login, statement_role in (
            ("u", "u"),
            ("My Role", '"My Role"'),
            ('say "hi"', '"say ""hi"""'),
        ):
            with self.subTest(login=login):
                own = _default_acl(login, statement_role)
                dump = _TABLE + own + _default_acl(_LOGIN) + _FOOTER
                self.assertEqual(
                    _restorable(dump, login), _TABLE + own + _FOOTER
                )

    def test_keeps_every_default_privilege_when_the_login_is_unknown(self):
        dump = _TABLE + _default_acl("amplify") + _default_acl(_LOGIN)
        for login in (None, ""):
            with self.subTest(login=login):
                self.assertEqual(
                    _restorable(dump + _FOOTER, login), dump + _FOOTER
                )

    def test_drops_comments_on_extensions_and_keeps_the_extension(self):
        # Only an extension's owner can comment on it, and the backend owns
        # every extension; CREATE EXTENSION sets its comment anyway.
        dump = _TABLE + _EXTENSION + _EXTENSION_COMMENT + _FOOTER
        self.assertEqual(_restorable(dump), _TABLE + _EXTENSION + _FOOTER)

    def test_creates_the_extensions_schema_only_when_it_is_missing(self):
        # A backend has the schema, owned by its superuser, and reserves the
        # name; another server needs it for the extensions the dump creates.
        dump = _EXTENSIONS_SCHEMA + _EXTENSION + _TABLE + _FOOTER
        # The OWNER TO line goes, and the blank lines around it stay.
        schema = _entry(
            "extensions",
            "SCHEMA",
            "CREATE SCHEMA IF NOT EXISTS extensions;\n\n",
        )
        for ending in ("\n", "\r\n"):
            with self.subTest(ending=repr(ending)):
                self.assertEqual(
                    _restorable(dump.replace("\n", ending)),
                    (schema + _EXTENSION + _TABLE + _FOOTER).replace(
                        "\n", ending
                    ),
                )

    def test_drops_every_owner_line_of_the_extensions_schema(self):
        dump = _EXTENSIONS_SCHEMA.replace(
            "OWNER TO postgres;",
            "OWNER TO postgres;\nALTER SCHEMA extensions OWNER TO \"a b\";",
        )
        schema = _entry(
            "extensions",
            "SCHEMA",
            "CREATE SCHEMA IF NOT EXISTS extensions;\n\n",
        )
        self.assertEqual(_restorable(dump + _FOOTER), schema + _FOOTER)

    def test_keeps_an_extensions_schema_entry_holding_anything_else(self):
        for body in (
            "CREATE SCHEMA extensions;\n\n\nSELECT 1;",
            "CREATE SCHEMA extensions; SELECT 1;",
            "CREATE SCHEMA extensions AUTHORIZATION amplify;",
        ):
            with self.subTest(body=body):
                dump = _TABLE + _entry("extensions", "SCHEMA", body) + _FOOTER
                self.assertEqual(_restorable(dump), dump)

    def test_keeps_a_customer_schema_and_its_owner(self):
        schema = _entry(
            "private",
            "SCHEMA",
            f"CREATE SCHEMA private;\n\n\nALTER SCHEMA private OWNER TO {_LOGIN};",
            owner=_LOGIN,
        )
        dump = schema + _TABLE + _FOOTER
        self.assertEqual(_restorable(dump), dump)

    def test_keeps_lookalikes_inside_strings_names_and_bodies(self):
        # Each lookalike follows a semicolon and ends on a comment line, so a
        # reader that missed its quoting would see an entry of its own there.
        for entry in (
            _TRIGGER,
            _default_acl("amplify"),
            _EXTENSION_COMMENT,
            _EXTENSIONS_SCHEMA,
        ):
            lookalike = entry.rstrip("\n")
            for body in (
                f"COMMENT ON TABLE public.notes IS 'it''s;\n{lookalike}\n-- x';",
                # In an escape string \' does not end it.
                f"COMMENT ON TABLE public.notes IS E'\\';\n{lookalike}\n-- \\'';",
                f'CREATE TABLE public."x;\n{lookalike}\n-- x" (id integer);',
                "CREATE FUNCTION public.f() RETURNS text\n    LANGUAGE sql\n"
                f"    AS $_$select 1;\n{lookalike}\n-- $_$;",
            ):
                with self.subTest(body=body[:60]):
                    dump = (
                        _TABLE + _entry("x", "TABLE", body, "public") + _FOOTER
                    )
                    self.assertEqual(_restorable(dump), dump)

    def test_keeps_lookalikes_inside_copy_data(self):
        # The -- row would end a lookalike entry, and the \\. row is a row.
        lookalikes = (
            _TRIGGER + _default_acl("amplify") + _EXTENSION_COMMENT
        ).rstrip("\n")
        copy = (
            "--\n-- Data for Name: lines; Type: TABLE DATA; Schema: public;"
            " Owner: o\n--\n\nCOPY public.lines (line) FROM stdin;\n"
            + lookalikes
            + "\n--\n\\\\.\n\\.\n\n\n"
        )
        dump = _TABLE + copy + _TRIGGER + _default_acl("amplify") + _FOOTER
        self.assertEqual(_restorable(dump), _TABLE + copy + _FOOTER)

    def test_a_name_ending_in_e_before_a_quote_opens_no_escape_string(self):
        # time'...' is a typed literal, not E'...', so its backslash escapes
        # nothing and the quote after it ends the string.
        view = _entry(
            "v",
            "VIEW",
            "CREATE VIEW public.v AS\n SELECT time'C:\\' AS t;",
            schema="public",
        )
        self.assertEqual(
            _restorable(_TABLE + view + _TRIGGER + _FOOTER),
            _TABLE + view + _FOOTER,
        )

    def test_an_escape_string_may_hold_a_backslash_before_a_newline(self):
        comment = _entry(
            "TABLE notes",
            "COMMENT",
            "COMMENT ON TABLE public.notes IS E'a\\\nb';",
            schema="public",
        )
        self.assertEqual(
            _restorable(_TABLE + comment + _TRIGGER + _FOOTER),
            _TABLE + comment + _FOOTER,
        )

    def test_a_dollar_sign_in_a_name_or_string_opens_no_dollar_quote(self):
        view = _entry(
            "v",
            "VIEW",
            "CREATE VIEW public.v AS\n SELECT a$b$ AS \"x$\", '$q$' AS d;",
            schema="public",
        )
        self.assertEqual(
            _restorable(_TABLE + view + _TRIGGER + _FOOTER),
            _TABLE + view + _FOOTER,
        )

    def test_keeps_an_entry_holding_anything_but_what_it_drops(self):
        for entry in (_TRIGGER, _default_acl("amplify"), _EXTENSION_COMMENT):
            statement = entry.rstrip("\n").rsplit("\n", 1)[1]
            mixed = entry.replace(
                f"\n\n{statement}",
                f"\n\nSET default_tablespace = '';\n\n{statement}",
            )
            two_on_a_line = entry.replace(statement, f"{statement} SELECT 1;")
            for kept in (mixed, two_on_a_line):
                with self.subTest(entry=kept):
                    dump = _TABLE + kept + _FOOTER
                    self.assertEqual(_restorable(dump), dump)

    def test_removes_only_what_an_entry_header_starts(self):
        # The dump's title block heads no entry, and nor does a three-line
        # comment that is not -- / -- Name: ... / --, so nothing after it goes.
        lookalike_header = (
            "-- x\n-- Name: t; Type: EVENT TRIGGER; Schema: -; Owner: postgres"
            "\n-- y\n\n" + _TRIGGER.split("--\n\n", 1)[1]
        )
        dump = _TABLE + lookalike_header + _FOOTER
        self.assertEqual(_restorable(dump), dump)
        for statement in (
            "ALTER EVENT TRIGGER t OWNER TO postgres;",
            "ALTER DEFAULT PRIVILEGES FOR ROLE amplify GRANT SELECT ON TABLES"
            " TO anon;",
            "COMMENT ON EXTENSION citext IS 'x';",
            "CREATE SCHEMA extensions;",
        ):
            with self.subTest(statement=statement):
                dump = (
                    "--\n-- PostgreSQL database dump\n--\n\n"
                    f"{statement}\n\n" + _FOOTER
                )
                self.assertEqual(_restorable(dump), dump)

    def test_a_dump_it_cannot_read_is_returned_unchanged(self):
        for broken in (
            _TABLE + _TRIGGER + "COMMENT ON TABLE public.notes IS 'open\n",
            _TABLE + _TRIGGER + "CREATE FUNCTION f() AS $x$ never closed\n",
            _TABLE + _TRIGGER + "COPY public.notes (body) FROM stdin;\nrow\n",
            _TABLE + _default_acl("amplify") + "SELECT 1",
        ):
            with self.subTest(broken=broken[-30:]):
                unreadable = mock.Mock()
                self.assertEqual(
                    dbexec_core.drop_backend_entries(
                        broken, _LOGIN, unreadable=unreadable
                    ),
                    broken,
                )
                unreadable.assert_called_once_with()

    def test_a_dump_it_reads_calls_no_unreadable(self):
        for dump in (_TABLE + _TRIGGER + _FOOTER, _TABLE + _FOOTER):
            with self.subTest(dump=dump[-40:]):
                unreadable = mock.Mock()
                dbexec_core.drop_backend_entries(
                    dump, _LOGIN, unreadable=unreadable
                )
                unreadable.assert_not_called()

    def test_a_dump_without_anything_to_drop_is_returned_as_is(self):
        # Without one, the dump is not read at all.
        dump = _TABLE + _EXTENSION + _FOOTER
        with mock.patch.object(
            dbexec_core,
            "_top_level_units",
            wraps=dbexec_core._top_level_units,
        ) as read:
            self.assertEqual(_restorable(dump), dump)
        read.assert_not_called()


class TestInspectCatalog(unittest.TestCase):
    def test_inspect_names_match_sql_keys_in_order(self):
        self.assertEqual(
            dbexec_core.inspect_names(), list(dbexec_core.INSPECT_SQL)
        )

    def test_expected_diagnostics_present(self):
        # A representative sample of the ported diagnostics.
        for name in ("db-stats", "locks", "bloat", "calls", "table-stats"):
            self.assertIn(name, dbexec_core.INSPECT_SQL)

    def test_every_diagnostic_is_a_nonempty_select(self):
        for name, sql in dbexec_core.INSPECT_SQL.items():
            self.assertTrue(sql.strip(), f"{name} SQL is empty")
            self.assertIn("SELECT", sql.upper(), f"{name} is not a SELECT")


if __name__ == '__main__':
    unittest.main()
