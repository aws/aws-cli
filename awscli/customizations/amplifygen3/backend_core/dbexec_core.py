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
"""Endpoint-agnostic core for the ``db`` diagnostics commands (query/lint/dump).

Split like :mod:`amplifygen3.backend_core.seed_core` and :mod:`amplifygen3.backend_core.gen_types_core`:
everything here is target-agnostic -- it produces the SQL, the ``pg_dump``
argument list, and the row rendering that a ``db query``/``db lint``/``db dump``
command needs, with NO knowledge of how the database is reached. The
connection/exec edge lives outside this module: ``psql`` in the running
local stack's container (:mod:`amplifygen3.local._db`) or
the cloud branch's Postgres relay (:mod:`amplifygen3.backend._db`); the per-leaf
flows over those edges live in :mod:`amplifygen3.backend_core.db_commands_core`. Keeping
this half pure lets the ``local db`` and ``backend db`` leaves share the
identical lint SQL / dump args / rendering and lets the whole surface be
unit-tested with no live database.
"""

import base64
import csv as _csv
import io
import json
import os
import re
import secrets
import sys

from awscli.customizations.amplifygen3.display import strict_stdout

# --- psql input -------------------------------------------------------------

# Every non-interactive psql run starts with these. -X skips the user's
# ~/.psqlrc, whose settings (\x, \pset null, \timing) would change the output
# the CLI parses. ON_ERROR_STOP=1 makes any SQL error a non-zero exit.
# VERBOSITY=verbose puts the SQLSTATE in each error the server sends
# ("ERROR:  42P01: relation ... does not exist"), which error_resolution reads;
# psql_run_error drops the lines it adds beyond psql's default ones. Only
# ``db connect``'s interactive shell reads ~/.psqlrc: the host's with a host
# psql, the container's (none) with the local backend image.
PSQL_SCRIPT_ARGS = ("-X", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose")

# SQL up to this many UTF-8 bytes reaches psql as ``-c <sql>``; larger SQL goes
# on standard input (psql_stdin_script). One argv string is capped at 128 KiB on
# Linux, and Windows caps the whole command line at 32,767 characters, which
# argument quoting can double.
ARGV_SQL_MAX_BYTES = 8 * 1024

# A psql_stdin_script prints this to stderr as it starts. A psql wrapper that
# does not pass standard input through would otherwise run nothing and exit 0.
PSQL_STDIN_READ = "amplifygen3: psql is reading the SQL"
STDIN_UNREAD_MESSAGE = (
    "psql read no SQL on its standard input, so nothing ran. A psql wrapper "
    'must pass standard input through (for example "docker run -i").'
)
# A psql meta-command (a -c string that starts with a backslash), or SQL that
# names stdin.
_READS_STDIN = re.compile(r"\A\s*\\|\bstdin\b", re.IGNORECASE)
# psql names the program, the script and the line before each message it
# prints while running a script: none of that is SQL the caller wrote.
_STDIN_SCRIPT_PREFIX = re.compile(r"^[^:\n]+:<stdin>:\d+: ", re.MULTILINE)
# The fields VERBOSITY=verbose adds beyond the default ones: the server source
# line, and the schema/table/column/type/constraint names DETAIL already gives.
_VERBOSE_ONLY_LINE = re.compile(
    r"^(?:LOCATION|SCHEMA NAME|TABLE NAME|COLUMN NAME|DATATYPE NAME|"
    r"CONSTRAINT NAME):  [^\n]*(?:\n|$)",
    re.MULTILINE,
)


def psql_sql_args(sql):
    """Return ``(args, stdin)`` that make psql run ``sql`` as ``psql -c sql``.

    SQL up to :data:`ARGV_SQL_MAX_BYTES` is ``-c sql`` itself (``stdin`` is
    None), so it runs exactly as it always has. Larger SQL cannot ride argv:
    it is ``-f -``, with :func:`psql_stdin_script` as the standard input.
    """
    if len(sql.encode("utf-8")) <= ARGV_SQL_MAX_BYTES:
        return ["-c", sql], None
    return ["-f", "-"], psql_stdin_script(sql)


def sql_reads_stdin(sql):
    r"""Whether ``sql``, run as ``psql -c sql``, may read psql's standard
    input.

    ``psql -c`` runs a string that starts with a backslash as one
    meta-command, and a meta-command can read it in many ways (``\copy``
    from ``stdin``, ``pstdin``, ``/dev/stdin`` or a program, ``\i
    /dev/stdin``, ``\prompt``, ``\!``): every such string counts. Other SQL
    goes to the server, which reads psql's input only for ``COPY ... FROM
    STDIN``: SQL with the word ``stdin`` anywhere counts. The match is loose:
    a table, a string or a comment named ``stdin`` counts too.
    """
    return _READS_STDIN.search(sql) is not None


def psql_stdin_script(sql):
    r"""Return the psql input that runs ``sql`` the way ``psql -c sql`` does.

    Read as a plain script, the same text would change meaning: psql would
    split it into statements that each commit on their own (a ``SET LOCAL``
    would no longer reach the next statement, and a failed statement would
    leave the earlier ones applied), run backslash meta-commands (``\!`` runs
    a shell command) and substitute ``:name`` variables. So the script sends
    the text to the server base64-encoded, the server reads it in the client
    encoding as it would read ``-c`` text, and ``\gexec`` runs the result as
    one query, the way ``-c`` sends it. Two differences remain: the SQL makes
    one more round trip, and ``COPY ... FROM STDIN`` reads this script, not
    the caller's standard input, so it loads no rows.
    """
    encoded = base64.b64encode(sql.encode("utf-8")).decode("ascii")
    return (
        f"\\warn {PSQL_STDIN_READ}\n"
        f"SELECT convert_from(decode('{encoded}', 'base64'), "
        "pg_client_encoding()) \\gexec\n"
    )


def strip_stdin_prefix(errors):
    """``errors`` as ``psql -c`` words them: without the
    ``psql:<stdin>:N:`` prefix a script on standard input puts on each line,
    and the line that says the script was read."""
    return _STDIN_SCRIPT_PREFIX.sub(
        "", (errors or "").replace(PSQL_STDIN_READ + "\n", "")
    )


def psql_run_error(proc, stdin, name="psql"):
    """The error a finished psql (or pg_dump) run ``proc`` reports, or None.

    ``stdin`` is the run's standard input, from :func:`psql_sql_args` (None
    for ``-c`` and for pg_dump). A non-zero exit is an error: the client's
    stderr, else its stdout, else ``"<name> failed"``. After a
    :func:`psql_stdin_script` run, stderr first loses the script's start line
    and its line prefixes, so it reads as ``psql -c`` prints it. A clean
    :func:`psql_stdin_script` run whose stderr lacks :data:`PSQL_STDIN_READ`
    read no SQL: :data:`STDIN_UNREAD_MESSAGE`.
    """
    if proc.returncode != 0:
        errors = _VERBOSE_ONLY_LINE.sub("", proc.stderr or "")
        if stdin is not None:
            errors = strip_stdin_prefix(errors)
        return (
            errors.strip() or (proc.stdout or "").strip() or f"{name} failed"
        )
    if stdin is not None and PSQL_STDIN_READ not in (proc.stderr or ""):
        return STDIN_UNREAD_MESSAGE
    return None


def encode_client_input(text):
    """The bytes a psql or pg_dump run reads on its standard input for
    ``text``, such as a :func:`psql_stdin_script`; None for None.

    UTF-8, with each newline written as :data:`os.linesep`, the bytes a
    text-mode ``subprocess.run`` writes.
    """
    if text is None:
        return None
    return text.replace("\n", os.linesep).encode("utf-8")


def decode_client_output(proc, line_end="\n"):
    r"""Decode, in place, the output of ``proc``: a psql or pg_dump run
    whose stdout and stderr were captured as bytes.

    Both are UTF-8. stdout keeps every carriage return the client wrote:
    psql and pg_dump write a CR in a value, a function body or a view as is,
    and a text-mode ``subprocess.run`` would turn it into a newline.
    ``line_end`` is how the client ends a line. For a client whose C runtime
    writes in text mode (a program on Windows) it is ``"\r\n"``, and only
    that pair reads as ``"\n"``. stderr is read only for its messages, so
    there ``"\r\n"`` and ``"\r"`` read as ``"\n"``, as in text mode.
    """
    stdout = proc.stdout.decode("utf-8")
    if line_end != "\n":
        stdout = stdout.replace(line_end, "\n")
    proc.stdout = stdout
    stderr = proc.stderr.decode("utf-8")
    proc.stderr = stderr.replace("\r\n", "\n").replace("\r", "\n")


# The SQLSTATE Postgres sends when the session's role lacks a privilege or does
# not own the object it alters.
PRIVILEGE_SQLSTATE = "42501"

# The SQLSTATE of the first error the server sent, as psql prints it under
# VERBOSITY=verbose. An error psql, libpq or the container runtime raises
# itself carries none: that includes every failure to connect or log in,
# which libpq reports before psql applies VERBOSITY.
_SQLSTATE = re.compile(
    r"^(?:ERROR|FATAL|PANIC):  ([0-9A-Z]{5}): ", re.MULTILINE
)

# SQLSTATE prefixes that say the target, not the SQL, is the problem: the
# connection (08), the server shutting down or not yet accepting connections
# (57P; not 57014, a cancelled statement), out of resources such as disk or
# connections (53), a system error such as I/O (58), an internal error (XX).
_TARGET_SQLSTATE_PREFIXES = ("08", "57P", "53", "58", "XX")


def sqlstate(message):
    """The SQLSTATE in a psql error ``message``, or None."""
    match = _SQLSTATE.search(message or "")
    return match.group(1) if match else None


def is_privilege_error(message):
    """Whether a psql error ``message`` is a refusal of the session's role
    (SQLSTATE 42501).

    The database answered, so the target was reachable: the error is the
    role's privileges, not the connection.
    """
    return sqlstate(message) == PRIVILEGE_SQLSTATE


# pg_dump's refusal of a server of a newer major version: "pg_dump: error:
# aborting because of server version mismatch" and the line naming both
# versions, "pg_dump: detail: server version: 18.1; pg_dump version: 17.6"
# (an "error:" line, and first, before PostgreSQL 15). pg_dump names itself
# by its program name, which a renamed binary changes.
_PG_DUMP_SERVER_MISMATCH = "server version mismatch"
_PG_DUMP_VERSIONS = re.compile(r"server version: (\d+)[^\n]*; \S+ version: ")


def pg_dump_server_major(message):
    """The server's major version when pg_dump refused it as newer than
    itself (its ``message`` says so), or None."""
    if _PG_DUMP_SERVER_MISMATCH not in (message or ""):
        return None
    match = _PG_DUMP_VERSIONS.search(message)
    return int(match.group(1)) if match else None


# The Postgres relay's refusal of a login (SQLSTATE 28000), whatever IAM
# refused: the caller's grant, the account, or the AWS Sign-In token itself.
# libpq reports it before psql applies VERBOSITY, so the message carries no
# SQLSTATE and the text tells it apart.
LOGIN_REFUSED = "IAM authentication failed"


def is_login_refusal(message):
    """Whether a psql error ``message`` is the relay refusing the login."""
    return LOGIN_REFUSED in (message or "")


# OpenSSL's reason when libpq (sslmode=verify-full) cannot verify the server's
# certificate against the trust store it was given. The handshake fails before
# the server answers anything, so the message carries no SQLSTATE.
TLS_VERIFY_FAILED = "certificate verify failed"


def is_tls_verify_failure(message):
    """Whether a psql error ``message`` is libpq refusing the server's
    certificate. A message with a SQLSTATE came from the server, which only
    quoted the words."""
    return TLS_VERIFY_FAILED in (message or "") and sqlstate(message) is None


def ran_no_session(message):
    """Whether psql's error ``message`` says it never got a session: the relay
    refused the login, or the server's certificate failed the check. No SQL
    ran, so neither the SQL nor a missing extension is the cause."""
    return is_login_refusal(message) or is_tls_verify_failure(message)


def sql_refused(message):
    """Whether psql's error ``message`` is the database refusing the SQL it
    ran: a SQLSTATE outside :data:`_TARGET_SQLSTATE_PREFIXES`. The target
    answered, so it is up."""
    code = sqlstate(message)
    return code is not None and not code.startswith(_TARGET_SQLSTATE_PREFIXES)


def error_resolution(message, status_hint):
    """The resolution for a failed SQL run whose psql error is ``message``.

    The target's ``status_hint`` (is the stack running, is the backend
    deployed) only when the error says the target is the problem: no
    SQLSTATE (the database never answered) or one under
    :data:`_TARGET_SQLSTATE_PREFIXES`. Any other SQLSTATE means the
    database ran the SQL and refused it, so the hint is about the SQL. A
    refused login or a failed certificate check ran no SQL
    (:func:`ran_no_session`), so it gets ``status_hint`` alone.
    """
    if ran_no_session(message):
        return status_hint
    if not sql_refused(message):
        return f"Check your SQL. {status_hint}"
    code = sqlstate(message)
    if code == PRIVILEGE_SQLSTATE:
        return "Check your SQL."
    return f"The database ran the SQL and refused it (SQLSTATE {code}). Check your SQL."


# --- output format ----------------------------------------------------------


def split_csv(value, default=None):
    """Split a comma-separated flag value into a clean list.

    Accepts a raw string (``"public,personal"``), an already-split list (from an
    ``nargs``/``append`` argument), or None. Whitespace is trimmed and empty
    tokens dropped. Returns ``default`` (or ``[]``) when nothing is left.
    """
    if not value:
        return list(default) if default else []
    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            parts.extend(str(item).split(","))
    else:
        parts = str(value).split(",")
    cleaned = [p.strip() for p in parts if p.strip()]
    return cleaned or (list(default) if default else [])


def resolve_output_format(json_mode):
    """The result format of a ``db`` leaf: ``json`` in JSON mode (``--output``
    or ``--query``, or a local leaf's stdout that is not a terminal), else the
    human ``table``. The sink renders ``json`` rows in the ``--output`` format.
    """
    return "json" if json_mode else "table"


def parse_csv(text):
    """Parse psql ``--csv`` output (header + rows) into a list[dict]."""
    reader = _csv.DictReader(io.StringIO(text or ""))
    return [dict(row) for row in reader]


def render_rows(rows, fmt):
    """Render ``rows`` (list[dict]) to stdout as ``json`` | ``table``.

    Standalone (does not depend on the local ``Output`` engine, which has no
    table renderer) so the same rendering serves every db leaf.
    """
    if fmt == "json":
        _write(json.dumps(rows, default=str) + "\n")
        return
    _write(_format_table(rows))


def _write(text):
    """Write ``text`` to stdout as UTF-8.

    Encodes to UTF-8 and writes the bytes to ``sys.stdout.buffer`` rather than
    using ``print()``, which encodes via the stdout locale and can raise
    ``UnicodeEncodeError`` on non-ASCII data under a non-UTF-8 locale. Falls
    back to a plain text write for streams with no binary buffer (e.g. a
    captured ``StringIO`` in tests). Matches the UTF-8 stdout path in
    :mod:`amplifygen3.local.db.dump`.
    """
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8"))
    else:
        strict_stdout().write(text)


def _format_table(rows):
    if not rows:
        return "(0 rows)\n"
    columns = list(rows[0].keys())
    return _format_result_table(
        {
            "columns": columns,
            "rows": [[row.get(c, "") for c in columns] for row in rows],
            "rowCount": len(rows),
        }
    )


# --- result sets (db query) -------------------------------------------------

# psql prints every result of a multi-statement ``-c`` string, each with its
# own header, and the tags of statements that return no rows (BEGIN,
# INSERT 0 1) as bare lines between them. ``--csv`` marks no boundary between
# them and writes NULL and '' alike (a one-column NULL row as an empty line),
# so ``db query`` reads psql's unaligned format instead, delimited with a
# marker it draws per run. Postgres text cannot hold NUL, so NUL separates
# fields; the marker (128 random bits) separates records, titles each result
# set and stands for NULL. Each result set reads
#   T<marker> RS header (RS row)* RS (N rows)\n
# where RS is "\x1e<marker>", and tag lines sit between result sets.

# psql's footer, "(N rows)", in whatever language psql prints it ("(1 Zeile)").
_RESULT_FOOTER = re.compile(r"\((\d+)[^()\n]*\)")
# A command tag: BEGIN, CREATE TABLE, INSERT 0 1, SELECT 5.
_COMMAND_TAG = re.compile(r"[A-Z]+(?: [A-Z]+)*(?: \d+){0,2}")


class ResultParseError(Exception):
    """psql's output did not read as the result sets it should hold."""


class DuplicateColumnError(ValueError):
    """A result set names a column twice, so its rows cannot be JSON objects."""


def new_result_marker():
    """A fresh marker for one :func:`result_set_args` run."""
    return secrets.token_hex(16)


def _result_tokens(marker):
    """(record separator, title, null) for ``marker``.

    Every token holds the marker, which no value can, and the title ends with
    it: a ``<marker>T`` title would let a record that is just "T" followed by
    the record separator read as the next result set's title.
    """
    return "\x1e" + marker, "T" + marker, "N" + marker


def result_set_args(marker):
    """psql options that print every result set for :func:`parse_results`.

    They go after :data:`PSQL_SCRIPT_ARGS`, in place of ``--csv``. The SQL
    still runs as one ``-c`` string, so its statements share one session and
    one implicit transaction, as they always have.
    """
    record_sep, title, null = _result_tokens(marker)
    return [
        "-A",
        "--field-separator-zero",
        "-P",
        f"recordsep={record_sep}",
        "-P",
        f"title={title}",
        "-P",
        f"null={null}",
        "-P",
        "footer=on",
        "-P",
        "tuples_only=off",
        "-P",
        "expanded=off",
    ]


def _tag_results(text):
    results = []
    for line in text.split("\n"):
        if not line:
            continue
        if not _COMMAND_TAG.fullmatch(line):
            # COPY ... TO STDOUT prints its rows here, untitled.
            raise ResultParseError(
                f"psql printed a line that is not a result set or a command "
                f"tag: {line[:40]!r}"
            )
        results.append({"command": line})
    return results


def run_results(run, sql):
    """Run ``sql`` with ``run(sql, format_args)`` (which returns psql's stdout)
    under :func:`result_set_args` and return :func:`parse_results`'s results.
    Each edge's ``run_sql_results`` is this over its own psql runner."""
    marker = new_result_marker()
    return parse_results(run(sql, result_set_args(marker)), marker)


def parse_results(text, marker):
    """Parse the output of a :func:`result_set_args` run into its results.

    Returns one entry per result, in order: ``{"command": tag}`` for a
    statement that returned no rows (``BEGIN``, ``INSERT 0 1``), and
    ``{"columns": [...], "rows": [[value | None, ...]], "rowCount": n}`` for
    a result set (rows as lists, so duplicate column names survive). Raises
    :class:`ResultParseError` when a result set's row count or row widths do
    not match what psql said it printed: it never guesses.
    """
    record_sep, title, null = _result_tokens(marker)
    segments = (text or "").split(title + record_sep)
    results = _tag_results(segments[0])
    for segment in segments[1:]:
        records = segment.split(record_sep)
        if len(records) < 2:
            raise ResultParseError("a result set ended before its row count")
        header, body, last = records[0], records[1:-1], records[-1]
        # The footer, "(N rows)", holds no newline; tag lines follow it.
        footer, _, rest = last.partition("\n")
        count = _RESULT_FOOTER.fullmatch(footer)
        if count is None:
            raise ResultParseError(f"no row count in {footer[:40]!r}")
        count = int(count.group(1))
        columns = header.split("\0") if header else []
        if columns:
            rows = [
                [None if value == null else value for value in row.split("\0")]
                for row in body
            ]
        elif not body:
            # psql prints no record for a row with no columns (``select;``).
            rows = [[] for _ in range(count)]
        else:
            rows = None
        if (
            rows is None
            or len(rows) != count
            or any(len(row) != len(columns) for row in rows)
        ):
            raise ResultParseError(
                f"a result set of {count} row(s) did not read as "
                f"{len(columns)} column(s) per row"
            )
        results.append({"columns": columns, "rows": rows, "rowCount": count})
        results.extend(_tag_results(rest))
    return results


def result_sets(results):
    """The results of :func:`parse_results` that are result sets."""
    return [r for r in results if "columns" in r]


def result_rows(result_set):
    """A result set's rows as list[dict] keyed by column name (NULL is None).

    Raises :class:`DuplicateColumnError` when two columns share a name: an
    object would keep only one of their values.
    """
    columns = result_set["columns"]
    duplicates = sorted({c for c in columns if columns.count(c) > 1})
    if duplicates:
        raise DuplicateColumnError(
            "the result set names these columns more than once: "
            + ", ".join(duplicates)
        )
    return [dict(zip(columns, row)) for row in result_set["rows"]]


def _tag_row_count(tag):
    """The row count a command tag reports (``INSERT 0 3`` -> 3), or None."""
    parts = tag.split()
    if len(parts) > 1 and parts[-1].isdigit():
        return int(parts[-1])
    return None


def results_json(results):
    """The ``--all-results`` JSON: one entry per result, numbered from 1.

    A result set is ``{"result", "columns", "rows", "rowCount"}`` with rows
    keyed by column name; a statement that returned no rows is
    ``{"result", "command"}``, plus ``rowCount`` when its tag reports one.
    """
    entries = []
    for number, result in enumerate(results, start=1):
        if "columns" in result:
            entries.append(
                {
                    "result": number,
                    "columns": list(result["columns"]),
                    "rows": result_rows(result),
                    "rowCount": result["rowCount"],
                }
            )
            continue
        entry = {"result": number, "command": result["command"]}
        count = _tag_row_count(result["command"])
        if count is not None:
            entry["rowCount"] = count
        entries.append(entry)
    return entries


def render_results_table(results):
    """Render every result to stdout as a table, each with its own count.

    A statement that returned no rows prints its tag, as psql does. SQL that
    returned nothing at all prints ``(0 rows)``, as before.
    """
    if not results:
        _write(_format_table([]))
        return
    blocks = []
    for result in results:
        if "columns" in result:
            blocks.append(_format_result_table(result))
        else:
            blocks.append(result["command"] + "\n")
    _write("\n".join(blocks))


def _format_result_table(result):
    columns = result["columns"]
    cells = [
        ["" if v is None else str(v) for v in row] for row in result["rows"]
    ]
    widths = [len(str(c)) for c in columns]
    for row in cells:
        widths = [max(w, len(v)) for w, v in zip(widths, row)]
    lines = []
    if columns:
        lines.append(
            "  ".join(str(c).ljust(w) for c, w in zip(columns, widths))
        )
        lines.append("  ".join("-" * w for w in widths))
        lines.extend(
            "  ".join(v.ljust(w) for v, w in zip(row, widths)) for row in cells
        )
    count = result["rowCount"]
    lines.append(f"({count} row{'s' if count != 1 else ''})")
    return "\n".join(lines) + "\n"


# --- lint (schema type-check) -----------------------------------------------

# plpgsql_check reports findings with a severity; the catalog fallback checks
# tag their own. Rank them so --level (min to report) and --fail-on (exit
# non-zero at/above) compare consistently. Unknown levels sort as warning.
LEVEL_RANK = {
    "error": 3,
    "warning": 2,
    "performance": 1,
    "notice": 1,
    "info": 0,
}


def level_rank(level):
    return LEVEL_RANK.get((level or "").lower(), 2)


def _sql_str_array(values):
    """Build a Postgres ``text[]`` array literal, single-quotes escaped."""
    escaped = ["'" + v.replace("'", "''") + "'" for v in values]
    return "ARRAY[" + ", ".join(escaped) + "]::text[]"


PLPGSQL_CHECK_PRESENT_SQL = (
    "SELECT 1 AS present FROM pg_extension WHERE extname = 'plpgsql_check'"
)


def plpgsql_check_sql(schemas):
    """Lint every plpgsql function in ``schemas`` via plpgsql_check_function_tb."""
    return f"""
SELECT n.nspname AS schema,
       p.proname AS object,
       c.lineno AS line,
       c.level AS level,
       c.sqlstate AS sqlstate,
       c.message AS message
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
JOIN pg_language l ON l.oid = p.prolang AND l.lanname = 'plpgsql'
CROSS JOIN LATERAL plpgsql_check_function_tb(p.oid) c
WHERE n.nspname = ANY({_sql_str_array(schemas)})
ORDER BY schema, object, line
""".strip()


def catalog_lint_sql(schemas):
    """Fallback lint when plpgsql_check is absent: basic catalog smells.

    Currently: tables with no primary key, and foreign keys with no covering
    index, one whose leading columns are the key's (a common performance
    smell). Both are reported at 'warning'.
    """
    arr = _sql_str_array(schemas)
    return f"""
SELECT n.nspname AS schema,
       c.relname AS object,
       NULL::int AS line,
       'warning' AS level,
       'no_primary_key' AS lint,
       'table has no primary key' AS message
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r'
  AND n.nspname = ANY({arr})
  AND NOT EXISTS (
      SELECT 1 FROM pg_constraint k WHERE k.conrelid = c.oid AND k.contype = 'p'
  )
UNION ALL
SELECT n.nspname AS schema,
       con.conname AS object,
       NULL::int AS line,
       'warning' AS level,
       'unindexed_foreign_keys' AS lint,
       'foreign key has no covering index' AS message
FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE con.contype = 'f'
  AND n.nspname = ANY({arr})
  AND NOT EXISTS (
      SELECT 1 FROM pg_index i
      WHERE i.indrelid = con.conrelid
        -- The key's columns must lead the index's key columns, in any
        -- order: Postgres cannot seek on later columns alone, nor on INCLUDE
        -- columns (indkey lists them after the indnkeyatts key columns).
        -- indkey is 0-based; the text round trip makes it 1-based.
        AND cardinality(con.conkey) <= i.indnkeyatts
        AND (string_to_array(i.indkey::text, ' ')::smallint[])
            [1:cardinality(con.conkey)] @> con.conkey
  )
ORDER BY schema, object
""".strip()


# The roles the Data API runs customer requests as. A grant to PUBLIC
# reaches them too, so privilege checks go through has_*_privilege.
API_ROLES = ("anon", "authenticated")


def security_lint_sql(schemas):
    """Row level security and privilege checks, run on every ``db lint``.

    Runs whether or not plpgsql_check is installed, so installing it never hides
    a security finding. Lint names match the open-source splinter linter's, so
    they are familiar to Postgres developers. Objects owned by an extension are
    skipped. ``rls_disabled_in_public`` is an error when ``anon`` or
    ``authenticated`` (directly or through PUBLIC) can reach the table, and a
    warning otherwise: RLS-off is then one GRANT away from exposing every row.
    ``rls_enabled_no_policy`` is a warning when an API role can reach the table
    (its Data API reads return no rows and its writes fail) and info otherwise,
    or on a partition, which the Data API reads through its parent.
    ``no_api_grant`` (not a splinter lint) warns on a table or view no API role
    can reach, so every Data API request on it fails with 42501.
    """
    arr = _sql_str_array(schemas)
    roles = _sql_str_array(API_ROLES)
    return f"""
WITH api_role AS (
    SELECT rolname FROM pg_roles WHERE rolname = ANY({roles})
),
rel AS (
    SELECT c.oid, n.nspname, c.relname, c.relkind, c.relrowsecurity, c.reloptions,
           c.relispartition
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = ANY({arr})
      AND c.relkind IN ('r', 'p', 'v')
      AND NOT EXISTS (
          SELECT 1 FROM pg_depend d
          WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
      )
),
exposed AS (
    SELECT rel.oid, string_agg(r.rolname, ', ' ORDER BY r.rolname) AS roles
    FROM rel CROSS JOIN api_role r
    WHERE has_any_column_privilege(r.rolname, rel.oid, 'SELECT, INSERT, UPDATE')
       OR has_table_privilege(r.rolname, rel.oid, 'DELETE, TRUNCATE')
    GROUP BY rel.oid
),
pol AS (
    SELECT p.polrelid, p.polname, p.polpermissive, p.polcmd, p.polroles,
           pg_get_expr(p.polqual, p.polrelid) AS qual,
           pg_get_expr(p.polwithcheck, p.polrelid) AS with_check
    FROM pg_policy p
    WHERE p.polrelid IN (SELECT oid FROM rel)
),
pol_role AS (
    SELECT pol.*, CASE WHEN r = 0 THEN 'public' ELSE r::regrole::text END AS rolname
    FROM pol CROSS JOIN LATERAL unnest(pol.polroles) AS r
)
SELECT rel.nspname AS schema, rel.relname AS object, NULL::int AS line,
       'error' AS level, 'rls_disabled_in_public' AS lint,
       'row level security is disabled and ' || e.roles
         || ' can access the table, so every row is readable/writable through the Data API; '
         || 'run ALTER TABLE ' || quote_ident(rel.nspname) || '.' || quote_ident(rel.relname)
         || ' ENABLE ROW LEVEL SECURITY' AS message
FROM rel JOIN exposed e ON e.oid = rel.oid
WHERE rel.relkind IN ('r', 'p') AND NOT rel.relrowsecurity
UNION ALL
SELECT rel.nspname, rel.relname, NULL::int, 'warning', 'rls_disabled_in_public',
       'row level security is disabled; no Data API role has access today, but a later GRANT '
         || 'exposes every row. Run ALTER TABLE ' || quote_ident(rel.nspname) || '.'
         || quote_ident(rel.relname) || ' ENABLE ROW LEVEL SECURITY'
FROM rel
WHERE rel.relkind IN ('r', 'p') AND NOT rel.relrowsecurity
  AND NOT EXISTS (SELECT 1 FROM exposed e WHERE e.oid = rel.oid)
UNION ALL
SELECT rel.nspname, rel.relname, NULL::int, 'error', 'policy_exists_rls_disabled',
       'has policies (' || string_agg(pol.polname, ', ' ORDER BY pol.polname)
         || ') but row level security is disabled, so the policies are not enforced'
FROM rel JOIN pol ON pol.polrelid = rel.oid
WHERE NOT rel.relrowsecurity
GROUP BY rel.nspname, rel.relname
UNION ALL
SELECT rel.nspname, rel.relname, NULL::int,
       CASE WHEN e.oid IS NULL OR rel.relispartition THEN 'info' ELSE 'warning' END,
       'rls_enabled_no_policy',
       'row level security is enabled with no policy, so '
         || coalesce(e.roles || ' can reach the table but', 'anon/authenticated')
         || ' see no rows and cannot write any; add a policy with CREATE POLICY ... ON '
         || quote_ident(rel.nspname) || '.' || quote_ident(rel.relname)
FROM rel LEFT JOIN exposed e ON e.oid = rel.oid
WHERE rel.relkind IN ('r', 'p') AND rel.relrowsecurity
  AND NOT EXISTS (SELECT 1 FROM pol WHERE pol.polrelid = rel.oid)
UNION ALL
SELECT rel.nspname, rel.relname, NULL::int, 'warning', 'no_api_grant',
       'neither anon nor authenticated has a privilege on it, so every Data API request '
         || 'on it fails with permission denied (42501); GRANT SELECT, INSERT, UPDATE, DELETE ON '
         || quote_ident(rel.nspname) || '.' || quote_ident(rel.relname)
         || ' TO authenticated (with row level security policies), or ignore this if '
         || 'the Data API is not meant to reach it'
FROM rel
WHERE NOT rel.relispartition
  AND EXISTS (SELECT 1 FROM api_role)
  AND NOT EXISTS (SELECT 1 FROM exposed e WHERE e.oid = rel.oid)
UNION ALL
SELECT rel.nspname, rel.relname, NULL::int, 'error', 'security_definer_view',
       e.roles || ' can query this view, and it runs with its owner''s rights, bypassing the '
         || 'row level security of the tables it reads; recreate it WITH (security_invoker = true)'
FROM rel JOIN exposed e ON e.oid = rel.oid
WHERE rel.relkind = 'v'
  AND NOT EXISTS (
      SELECT 1 FROM pg_options_to_table(rel.reloptions) o
      WHERE o.option_name = 'security_invoker'
        AND lower(o.option_value) IN ('true', 'on', 'yes', '1', 't', 'y')
  )
UNION ALL
SELECT n.nspname, p.proname, NULL::int, 'warning', 'function_search_path_mutable',
       'function does not set search_path, so a caller can redirect the names it resolves; '
         || 'add SET search_path = '''' and schema-qualify the names it uses'
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = ANY({arr})
  AND p.prokind IN ('f', 'p')
  AND NOT EXISTS (
      SELECT 1 FROM unnest(coalesce(p.proconfig, '{{}}')) cfg WHERE cfg LIKE 'search_path=%'
  )
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
  )
UNION ALL
SELECT rel.nspname, rel.relname || '.' || pol.polname, NULL::int, 'warning', 'permissive_rls_policy',
       'policy allows every row for '
         || CASE pol.polcmd WHEN '*' THEN 'ALL' WHEN 'a' THEN 'INSERT' WHEN 'w' THEN 'UPDATE' ELSE 'DELETE' END
         || ' (USING/WITH CHECK is true), so any '
         || string_agg(pol.rolname, '/' ORDER BY pol.rolname) || ' caller can change any row'
FROM rel JOIN pol_role pol ON pol.polrelid = rel.oid
WHERE pol.polpermissive
  AND pol.polcmd IN ('*', 'a', 'w', 'd')
  AND pol.rolname IN ('public', 'anon', 'authenticated')
  AND (pol.qual = 'true' OR pol.with_check = 'true')
GROUP BY rel.nspname, rel.relname, pol.polname, pol.polcmd
UNION ALL
SELECT rel.nspname, rel.relname || '.' || pol.polname, NULL::int, 'performance', 'auth_rls_initplan',
       'policy calls auth.uid()/current_setting() per row; wrap it as (select auth.uid()) so it runs once per query'
FROM rel JOIN pol ON pol.polrelid = rel.oid
WHERE regexp_replace(coalesce(pol.qual, '') || ' ' || coalesce(pol.with_check, ''),
                     '\\( SELECT (auth\\.\\w+\\(\\)|current_setting\\([^)]*\\))', '', 'g')
      ~ '(auth\\.\\w+\\(\\)|current_setting\\()'
UNION ALL
SELECT rel.nspname, rel.relname, NULL::int, 'performance', 'multiple_permissive_policies',
       'role ' || cmd.rolname || ' has ' || count(*) || ' permissive ' || cmd.cmd || ' policies ('
         || string_agg(cmd.polname, ', ' ORDER BY cmd.polname)
         || '); each is evaluated per row, so merge them into one'
FROM rel
JOIN (
    SELECT pr.polrelid, pr.polname, pr.rolname, c.cmd
    FROM pol_role pr
    CROSS JOIN LATERAL unnest(CASE pr.polcmd
        WHEN '*' THEN ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']
        WHEN 'r' THEN ARRAY['SELECT'] WHEN 'a' THEN ARRAY['INSERT']
        WHEN 'w' THEN ARRAY['UPDATE'] ELSE ARRAY['DELETE'] END) AS c(cmd)
    WHERE pr.polpermissive
) cmd ON cmd.polrelid = rel.oid
GROUP BY rel.nspname, rel.relname, cmd.rolname, cmd.cmd
HAVING count(*) > 1
ORDER BY schema, object, lint
""".strip()


def filter_findings(findings, min_level):
    """Keep only findings at or above ``min_level`` (default 'warning')."""
    threshold = level_rank(min_level or "warning")
    return [f for f in findings if level_rank(f.get("level")) >= threshold]


def merge_findings(*finding_lists):
    """Concatenate finding lists under one column set.

    The table renderer takes its columns from the first row, so rows
    from different lint queries are padded to the union of their columns, in
    first-seen order.
    """
    rows = [row for findings in finding_lists for row in findings]
    columns = list(dict.fromkeys(c for row in rows for c in row))
    return [{c: row.get(c, "") for c in columns} for row in rows]


def worst_level_rank(findings):
    """Rank of the most severe finding, or -1 when there are none."""
    return max((level_rank(f.get("level")) for f in findings), default=-1)


# --- dump --------------------------------------------------------------------

# Schemas that are the backend's, not the user's: every schema name the
# backend reserves (no user role may create one or rename a schema to it)
# except ``extensions``, which holds the user's own extensions and is dumped.
# The backend creates ``amplify`` (the applied-migrations ledger) and ``auth``
# (sign-in users and sessions), owned by its privileged roles. A database may
# also hold a ``realtime`` or ``storage`` schema the backend reserves, which
# the user's role cannot read. When the user did not scope the dump with
# -s/--schema, exclude these so the dump captures the user's own data
# (public, ``extensions`` and any custom schemas).
BACKEND_INTERNAL_SCHEMAS = ("amplify", "auth", "realtime", "storage")


def build_dump_args(
    *, data_only=False, schemas=None, excludes=None, tables=None
):
    """Translate the ``db dump`` flags into a ``pg_dump`` argument list.

    Schema scoping:
      * With ``tables``: one ``--table=<name>`` each, with ``--strict-names``
        so a pattern that matches nothing fails the dump instead of leaving
        its rows out. pg_dump ignores ``--exclude-schema`` alongside
        ``--table``, so the internal schemas are kept out with
        ``--exclude-table=<schema>.*`` instead. (``run_dump`` refuses
        ``--schema`` with ``--table``: pg_dump ignores that one too.)
      * With ``schemas``: honor them verbatim (one ``--schema=<name>`` each),
        with NO auto-excludes -- the user said exactly what to dump.
      * Without ``schemas``: default to EXCLUDING the backend's internal
        schemas so an unrestricted dump of the user's own data succeeds even
        where the connecting role cannot read the backend's internal tables.
    """
    pg_args = []
    if data_only:
        pg_args.append("--data-only")
    schemas = list(schemas or [])
    if tables:
        pg_args.append("--strict-names")
        for table in tables:
            pg_args.append(f"--table={table}")
        for schema in BACKEND_INTERNAL_SCHEMAS:
            pg_args.append(f"--exclude-table={schema}.*")
    elif schemas:
        for schema in schemas:
            pg_args.append(f"--schema={schema}")
    else:
        for schema in BACKEND_INTERNAL_SCHEMAS:
            pg_args.append(f"--exclude-schema={schema}")
    for exclude in excludes or []:
        pg_args.append(f"--exclude-table={exclude}")
    return pg_args


# pg_dump's plain format writes each object as an entry: a comment block
#
#   --
#   -- Name: <name>; Type: <type>; Schema: <schema>; Owner: <owner>
#   --
#
# then the object's statements, up to the next comment block. Some entries hold
# what only the backend's own roles can run, so a dump that kept them would fail
# to restore as the app's login, and pg_dump has no flag to leave them out:
#
# - Event triggers. Creating one needs a superuser (rds_superuser on Aurora),
#   and no app login is one, so every event trigger is the backend's.
# - Another role's default privileges. Only that role, or a superuser, can
#   change them, and the app's login cannot create roles, so every other role
#   in the database is the backend's.
# - Comments on extensions. Only an extension's owner can comment on it, the
#   backend owns every extension, and CREATE EXTENSION sets its comment anyway.
# - The ``extensions`` schema. The backend creates it, owned by its superuser,
#   and reserves the name. Another server still needs it for the extensions the
#   dump creates in it, so it is created only when missing, and without an
#   owner.

# A character of an unquoted name (Postgres allows ``$`` after the first).
_NAME_CHAR = r"A-Za-z0-9_\x80-\U0010FFFF"
# What starts a token that can span lines or hide a semicolon: an escape string
# (E'...'), a string, a quoted name, a line comment, a dollar-quoted string
# ($tag$...$tag$, not $1 or a name's $), and the semicolon ending a statement.
# pg_dump writes no block comment.
_STATEMENT_TOKEN = re.compile(
    rf"(?<![{_NAME_CHAR}$])[Ee]'|'|\"|--"
    rf"|(?<![{_NAME_CHAR}$])\$(?:[A-Za-z_\x80-\U0010FFFF][{_NAME_CHAR}]*)?\$"
    r"|;"
)
# The rest of a string or quoted name, from just past its opening quote.
_QUOTED_REST = {
    "'": re.compile(r"[^']*(?:''[^']*)*'"),
    '"': re.compile(r'[^"]*(?:""[^"]*)*"'),
    "E'": re.compile(r"[^'\\]*(?:(?:\\.|'')[^'\\]*)*'", re.DOTALL),
}
# A name as pg_dump writes it: quoted, with "" for a quote, when it needs to be.
_SQL_NAME = r'(?:"(?:[^"]|"")*"|[^\s"]+)'
# The statements pg_dump writes for an event trigger, a comment on one and a
# security label on one.
_EVENT_TRIGGER_STATEMENT = re.compile(
    r"(?:CREATE|ALTER) EVENT TRIGGER |COMMENT ON EVENT TRIGGER "
    rf"|SECURITY LABEL FOR {_SQL_NAME} ON EVENT TRIGGER "
)
# A role's default privileges, naming the role.
_DEFAULT_ACL_STATEMENT = re.compile(
    rf"ALTER DEFAULT PRIVILEGES FOR ROLE ({_SQL_NAME}) "
)
_EXTENSION_COMMENT_STATEMENT = re.compile(r"COMMENT ON EXTENSION ")
_EXTENSIONS_SCHEMA_STATEMENT = "CREATE SCHEMA extensions;"
_EXTENSIONS_SCHEMA_OWNER_STATEMENT = re.compile(
    rf"ALTER SCHEMA extensions OWNER TO {_SQL_NAME};"
)
# The text that holds one of those statements. A dump without any is not read.
_BACKEND_STATEMENT_TEXT = re.compile(
    r"EVENT TRIGGER|ALTER DEFAULT PRIVILEGES|COMMENT ON EXTENSION"
    r"|CREATE SCHEMA extensions;"
)
_BLANK_LINE = re.compile(r"[ \t\r]*(?:\n|\Z)")
# The line ending COPY data, ``\.`` alone. pg_dump in text mode on Windows
# ends every line with \r\n.
_COPY_DATA_END = re.compile(r"\n\\\.\r?(?:\n|\Z)")


def _statement_end(dump, start):
    """The index just past the semicolon ending the statement at ``start``,
    or None when it never ends."""
    pos = start
    while True:
        token = _STATEMENT_TOKEN.search(dump, pos)
        if token is None:
            return None
        text = token.group()
        if text == ";":
            return token.end()
        if text == "--":
            newline = dump.find("\n", token.end())
            if newline < 0:
                return None
            pos = newline + 1
        elif text.startswith("$"):
            close = dump.find(text, token.end())
            if close < 0:
                return None
            pos = close + len(text)
        else:
            rest = _QUOTED_REST[text.upper()].match(dump, token.end())
            if rest is None:
                return None
            pos = rest.end()


def _copy_data_end(dump, start):
    """The end of the COPY data starting at ``start``: just past its ``\\.``
    line. In COPY's text format a row's backslash is doubled, so no row reads
    ``\\.``. None when the data never ends."""
    if dump[start - 1 : start] != "\n":
        return None
    end = _COPY_DATA_END.search(dump, start - 1)
    return None if end is None else end.end()


def _top_level_units(dump):
    """``dump`` as ``(start, end, kind)`` units, read as psql reads it.

    ``kind`` is ``"comment"`` (a line comment on a line of its own),
    ``"blank"``, ``"statement"`` (a statement alone on its last line, but COPY)
    or ``"other"`` (any other statement, COPY with its data, or a psql
    meta-command). A line of a string, a quoted name, a function body or COPY
    data is inside its unit, however it reads. None when the dump does not
    parse.
    """
    units = []
    pos, size = 0, len(dump)
    while pos < size:
        newline = dump.find("\n", pos)
        line_end = size if newline < 0 else newline + 1
        if dump.startswith("--", pos):
            units.append((pos, line_end, "comment"))
        elif _BLANK_LINE.match(dump, pos):
            units.append((pos, line_end, "blank"))
        elif dump.startswith("\\", pos):
            units.append((pos, line_end, "other"))
        else:
            semicolon = _statement_end(dump, pos)
            if semicolon is None:
                return None
            newline = dump.find("\n", semicolon)
            end = size if newline < 0 else newline + 1
            alone = not dump[semicolon:end].strip()
            if dump.startswith("COPY ", pos) and dump.endswith(
                " FROM stdin;", pos, semicolon
            ):
                end = _copy_data_end(dump, end) if alone else None
                if end is None:
                    return None
                kind = "other"
            else:
                kind = "statement" if alone else "other"
            units.append((pos, end, kind))
        pos = units[-1][1]
    return units


def _is_entry_header(dump, units, i):
    """Whether ``units[i:i + 3]`` is the comment block heading an entry."""
    if i + 3 > len(units) or any(u[2] != "comment" for u in units[i : i + 3]):
        return False
    first, name, last = (
        dump[u[0] : u[1]].rstrip("\r\n") for u in units[i : i + 3]
    )
    return first == last == "--" and name.startswith("-- Name: ")


def _sql_name(written):
    """The name pg_dump wrote as ``written``, unquoted."""
    if written.startswith('"'):
        return written[1:-1].replace('""', '"')
    return written


def _backend_entry(dump, statements, login):
    """What to do with an entry whose statement units are ``statements``:
    ``"drop"`` it, ``"schema"`` (the ``extensions`` schema's, rewritten) or
    None to keep it as written. ``login`` is the role the dump is restored as;
    None or empty keeps every role's default privileges."""
    if not statements or any(u[2] != "statement" for u in statements):
        return None
    starts = [u[0] for u in statements]
    if all(_EVENT_TRIGGER_STATEMENT.match(dump, s) for s in starts):
        return "drop"
    if all(_EXTENSION_COMMENT_STATEMENT.match(dump, s) for s in starts):
        return "drop"
    if login:
        roles = [_DEFAULT_ACL_STATEMENT.match(dump, s) for s in starts]
        if all(r and _sql_name(r.group(1)) != login for r in roles):
            return "drop"
    first, rest = statements[0], statements[1:]
    if dump.startswith(_EXTENSIONS_SCHEMA_STATEMENT, first[0]) and all(
        _EXTENSIONS_SCHEMA_OWNER_STATEMENT.match(dump, u[0]) for u in rest
    ):
        return "schema"
    return None


def drop_backend_entries(dump, login, unreadable=None):
    """``dump``, pg_dump's plain-format output, as ``login`` can restore it.

    Removes each entry that holds only an event trigger's statements (pg_dump
    writes those only in the event trigger's own entry and in a comment's or a
    security label's on it), only a comment on an extension, or only the
    default privileges of roles other than ``login``. Each goes from its header
    to the next comment block, so the rest reads as pg_dump would have written
    it without them. The ``extensions`` schema's entry is created only when the
    schema is missing, without its ``OWNER TO``. Any other entry is kept as
    written. A dump that does not parse is returned unchanged, after calling
    ``unreadable()`` when it is given. ``login`` None or empty keeps every
    role's default privileges.
    """
    if not _BACKEND_STATEMENT_TEXT.search(dump):
        return dump
    units = _top_level_units(dump)
    if units is None:
        if unreadable is not None:
            unreadable()
        return dump
    kept, kept_from, i = [], 0, 0
    while i < len(units):
        if not _is_entry_header(dump, units, i):
            i += 1
            continue
        j = i + 3
        while j < len(units) and units[j][2] != "comment":
            j += 1
        statements = [u for u in units[i + 3 : j] if u[2] != "blank"]
        action = _backend_entry(dump, statements, login)
        if action == "drop":
            kept.append(dump[kept_from : units[i][0]])
            kept_from = units[j][0] if j < len(units) else len(dump)
        elif action == "schema":
            create = statements[0]
            ending = dump[create[0] : create[1]].split(";", 1)[1]
            kept.append(dump[kept_from : create[0]])
            kept.append("CREATE SCHEMA IF NOT EXISTS extensions;" + ending)
            kept_from = create[1]
            for owner in statements[1:]:
                kept.append(dump[kept_from : owner[0]])
                kept_from = owner[1]
        i = j
    kept.append(dump[kept_from:])
    return "".join(kept)


# --- inspect (read-only diagnostics) ----------------------------------------

# The canonical read-only diagnostic queries. ``db inspect <name>`` runs one; ``db report``
# runs them all. They are adaptations of standard, well-known Postgres
# diagnostics (pg_stat_*, pg_locks, pg_class, ...). Some (``calls``, ``outliers``)
# require the pg_stat_statements extension; when it is absent the query errors
# clearly (surfaced as a LocalDbError) rather than silently returning nothing.

SQL_DB_STATS = """
SELECT numbackends AS connections,
       xact_commit AS commits,
       xact_rollback AS rollbacks,
       blks_read,
       blks_hit,
       tup_returned,
       tup_fetched,
       tup_inserted,
       tup_updated,
       tup_deleted,
       deadlocks,
       temp_files,
       temp_bytes
FROM pg_stat_database
WHERE datname = current_database()
""".strip()

SQL_BLOAT = """
SELECT schemaname AS schema,
       relname AS object,
       n_dead_tup AS dead_rows,
       n_live_tup AS live_rows,
       CASE WHEN n_live_tup > 0
            THEN ROUND(100.0 * n_dead_tup / (n_live_tup + n_dead_tup), 2)
            ELSE 0 END AS dead_pct,
       pg_size_pretty(pg_total_relation_size(relid)) AS total_size
FROM pg_stat_user_tables
WHERE n_dead_tup > 0
ORDER BY n_dead_tup DESC
LIMIT 50
""".strip()

SQL_BLOCKING = """
SELECT blocked.pid AS blocked_pid,
       blocked.usename AS blocked_user,
       blocked.query AS blocked_query,
       blocking.pid AS blocking_pid,
       blocking.usename AS blocking_user,
       blocking.query AS blocking_query
FROM pg_stat_activity blocked
JOIN pg_stat_activity blocking
  ON blocking.pid = ANY(pg_blocking_pids(blocked.pid))
ORDER BY blocked_pid
""".strip()

SQL_CALLS = """
SELECT query,
       calls,
       total_exec_time AS total_time,
       mean_exec_time AS mean_time,
       rows
FROM pg_stat_statements
ORDER BY calls DESC
LIMIT 25
""".strip()

SQL_INDEX_STATS = """
SELECT schemaname AS schema,
       relname AS table,
       indexrelname AS index,
       idx_scan AS scans,
       idx_tup_read,
       idx_tup_fetch,
       pg_size_pretty(pg_relation_size(indexrelid)) AS index_size
FROM pg_stat_user_indexes
ORDER BY idx_scan ASC, index_size DESC
LIMIT 50
""".strip()

SQL_LOCKS = """
SELECT l.pid,
       a.usename AS user,
       l.locktype,
       l.mode,
       l.granted,
       a.state,
       a.query
FROM pg_locks l
JOIN pg_stat_activity a ON a.pid = l.pid
WHERE a.datname = current_database()
ORDER BY l.granted, l.pid
""".strip()

SQL_LONG_RUNNING_QUERIES = """
SELECT pid,
       usename AS user,
       now() - query_start AS duration,
       state,
       query
FROM pg_stat_activity
WHERE state <> 'idle'
  AND query NOT ILIKE '%pg_stat_activity%'
  AND now() - query_start > interval '1 second'
ORDER BY duration DESC
""".strip()

SQL_OUTLIERS = """
SELECT query,
       calls,
       total_exec_time AS total_time,
       mean_exec_time AS mean_time,
       ROUND((100 * total_exec_time / NULLIF(SUM(total_exec_time) OVER (), 0))::numeric, 2) AS pct_total
FROM pg_stat_statements
ORDER BY total_exec_time DESC
LIMIT 25
""".strip()

SQL_REPLICATION_SLOTS = """
SELECT slot_name,
       slot_type,
       database,
       active,
       restart_lsn,
       confirmed_flush_lsn
FROM pg_replication_slots
ORDER BY slot_name
""".strip()

SQL_ROLE_STATS = """
SELECT usename AS role,
       count(*) AS connections,
       count(*) FILTER (WHERE state = 'active') AS active,
       count(*) FILTER (WHERE state = 'idle') AS idle,
       count(*) FILTER (WHERE state = 'idle in transaction') AS idle_in_txn
FROM pg_stat_activity
WHERE usename IS NOT NULL
GROUP BY usename
ORDER BY connections DESC
""".strip()

SQL_TABLE_STATS = """
SELECT schemaname AS schema,
       relname AS table,
       seq_scan,
       idx_scan,
       n_live_tup AS live_rows,
       n_dead_tup AS dead_rows,
       pg_size_pretty(pg_total_relation_size(relid)) AS total_size
FROM pg_stat_user_tables
ORDER BY n_live_tup DESC
LIMIT 50
""".strip()

SQL_VACUUM_STATS = """
SELECT schemaname AS schema,
       relname AS table,
       n_dead_tup AS dead_rows,
       last_vacuum,
       last_autovacuum,
       last_analyze,
       last_autoanalyze,
       vacuum_count,
       autovacuum_count
FROM pg_stat_user_tables
ORDER BY n_dead_tup DESC
LIMIT 50
""".strip()

SQL_TRAFFIC_PROFILE = """
SELECT tup_returned,
       tup_fetched,
       tup_inserted,
       tup_updated,
       tup_deleted,
       blks_read,
       blks_hit,
       ROUND(100.0 * blks_hit / NULLIF(blks_hit + blks_read, 0), 2) AS cache_hit_pct
FROM pg_stat_database
WHERE datname = current_database()
""".strip()

# Name -> SQL. ``db report`` iterates this in order; ``db inspect <name>`` looks
# one up. Insertion order defines the report output order.
INSPECT_SQL = {
    "db-stats": SQL_DB_STATS,
    "bloat": SQL_BLOAT,
    "blocking": SQL_BLOCKING,
    "calls": SQL_CALLS,
    "index-stats": SQL_INDEX_STATS,
    "locks": SQL_LOCKS,
    "long-running-queries": SQL_LONG_RUNNING_QUERIES,
    "outliers": SQL_OUTLIERS,
    "replication-slots": SQL_REPLICATION_SLOTS,
    "role-stats": SQL_ROLE_STATS,
    "table-stats": SQL_TABLE_STATS,
    "vacuum-stats": SQL_VACUUM_STATS,
    "traffic-profile": SQL_TRAFFIC_PROFILE,
}


def inspect_names():
    """Return the diagnostic names in report order (for ``--choices``/help)."""
    return list(INSPECT_SQL)
