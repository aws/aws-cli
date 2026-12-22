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
"""Shared ``db`` command flows for ``local db`` and ``backend db``.

The target-agnostic half of every ``db`` leaf -- argument tables, SQL/file
resolution, lint severity handling, dump writing, the report's atomic CSV
staging, and connection-record rendering -- split out like
:mod:`amplifygen3.seed_core` and :mod:`amplifygen3.gen_types_core`. The SQL,
dump args and row rendering themselves live one layer lower in
:mod:`amplifygen3.dbexec_core`.

Each ``run_*`` flow takes:

* ``args`` -- the parsed arguments (the leaf's ``*_ARGS`` table below);
* ``out`` -- an ``Output``-like sink (``success``/``info``/``warn``/``error``,
  ``json_mode``). ``error`` must raise. The local leaves pass
  :class:`amplifygen3.local._output.Output`; the cloud leaves an adapter that
  reports through the Amplify error/structured-output path. A sink may also
  define ``render_rows(rows, fmt)`` to own row rendering;
* ``connect`` -- ``connect(out)`` returning a *target*: ``run_sql_csv(sql)``,
  ``run_sql_results(sql)`` (every result, :func:`dbexec_core.parse_results`),
  ``run_pg_dump(dump_args)``, ``interactive()``, the ``error`` class those
  raise, a ``status_hint`` for error resolutions (and, optionally, a
  ``login_refused_hint`` for a refused login and a ``tls_failure_hint`` for a
  certificate that failed the check, :func:`target_hint`),
  ``dump_error_hint(message)``
  for a failed ``run_pg_dump``, the ``db_command`` group its messages name
  (``aws amplifygen3 db`` or ``aws amplifygen3 local db``), and the
  ``token_command`` that prints scriptable connection info. Implemented by
  :class:`amplifygen3.local.db._leaf.LocalDbTarget` (Docker to the local
  stack) and :class:`amplifygen3.backend._db.CloudDbTarget` (the branch's
  Postgres relay). ``connect`` is called only after argument validation, so a bad
  invocation fails before any connection work.
"""

import errno
import os
import stat
import sys
from urllib.parse import quote

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3 import dbexec_core
from awscli.customizations.amplifygen3.base import safe_stderr_write
from awscli.customizations.amplifygen3.display import strict_stdout
from awscli.customizations.amplifygen3.error_category import CUSTOMER_ERROR
from awscli.customizations.amplifygen3.exceptions import ReportedFailure
from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.output import NextStep, json_only


def target_hint(target, message):
    """The hint for a target failure whose error is ``message``: the target's
    ``login_refused_hint`` when the login was refused
    (:func:`dbexec_core.is_login_refusal`), its ``tls_failure_hint`` when the
    server's certificate failed the check
    (:func:`dbexec_core.is_tls_verify_failure`), else its ``status_hint``.
    Neither says anything about whether the target is up."""
    hint = None
    if dbexec_core.is_login_refusal(message):
        hint = getattr(target, "login_refused_hint", None)
    elif dbexec_core.is_tls_verify_failure(message):
        hint = getattr(target, "tls_failure_hint", None)
    return hint or target.status_hint


def _diagnostic_resolution(target, message):
    """The resolution for a failed ``inspect``/``report`` diagnostic: one that
    never got a session ran none, so pg_stat_statements is not the cause."""
    if dbexec_core.ran_no_session(message):
        return target_hint(target, message)
    # A target known to lack the extension says so when the error names it.
    missing = getattr(target, "pg_stat_statements_hint", None)
    if missing and "pg_stat_statements" in message:
        return missing
    return (
        "Some diagnostics (calls, outliers) need the "
        f"pg_stat_statements extension. {target.status_hint}"
    )


def _render_rows(out, rows, fmt):
    """Render result rows through the sink's renderer when it has one."""
    render = getattr(out, "render_rows", None) or dbexec_core.render_rows
    render(rows, fmt)


def output_file_resolution(path):
    """The resolution of a ``write_failed`` error on output file ``path``."""
    return f"Ensure the parent directory of {path} exists and is writable"


def _output_file_refusal(path):
    """Why writing ``path`` as a file would fail, found without writing it,
    or None.

    Where a stat fails, its own error is the reason: the folder is missing,
    is a file, or cannot be searched. Otherwise ``path`` is a folder, or
    ``os.access`` says this user cannot write the file or its folder, which
    does not tell that apart from a read-only file system.
    """
    writes = path
    fs = _localfs.localfs()
    try:
        if stat.S_ISDIR(fs.stat(path).st_mode):
            return str(
                IsADirectoryError(
                    errno.EISDIR, os.strerror(errno.EISDIR), path
                )
            )
    except FileNotFoundError:
        # No file yet: the folder it goes in must exist. Windows reports a
        # path under a file as missing, not as "Not a directory", so the
        # folder is also checked to be one.
        writes = os.path.dirname(os.path.abspath(path))
        try:
            parent = fs.stat(writes)
        except OSError as e:
            return str(e)
        if not stat.S_ISDIR(parent.st_mode):
            return str(
                NotADirectoryError(
                    errno.ENOTDIR, os.strerror(errno.ENOTDIR), writes
                )
            )
    except OSError as e:
        return str(e)
    # LOCALFS-GAP: no access() query in LocalFS. Proposed:
    # LocalFS.is_writable(path) (os.access W_OK plus the read-only policy).
    if os.access(writes, os.W_OK):
        return None
    return (
        f"Cannot write {path}: {writes} is not writable by this user, or is "
        "on a read-only file system"
    )


def refuse_unwritable_output_file(path, out):
    """Stop with ``write_failed`` when a result could not be written to
    ``path`` as a file (:func:`_output_file_refusal`).

    It writes nothing, so a leaf calls it before ``connect``: the result is
    written last, after the connection and the query or dump (for a cloud
    leaf also the image pull and the token), and none of that should run for
    a result that cannot be kept. A write that fails anyway (a full disk)
    is still reported where it happens.
    """
    refusal = _output_file_refusal(path)
    if refusal is not None:
        out.error(
            "write_failed", refusal, resolution=output_file_resolution(path)
        )


# --- token ------------------------------------------------------------------


def connection_uri(parts, password):
    """Build a ``postgresql://`` DSN, percent-encoding user + password.

    No ``sslmode``/``sslrootcert`` (unlike the cloud DSN): the local
    stack's Postgres is a plaintext loopback container with no TLS.
    """
    user = quote(parts["user"], safe="")
    host_port = f"{parts['host']}:{parts['port']}"
    if password:
        return f"postgresql://{user}:{quote(password, safe='')}@{host_port}/{parts['database']}"
    return f"postgresql://{user}@{host_port}/{parts['database']}"


def render_connection(out, data, *, title, env_prefix=""):
    """Emit a connection record.

    Shared with ``aws amplifygen3 db token``. ``data`` is the full
    structured record (it must carry ``uri``; its secret field -- ``password``
    locally, ``token`` in the cloud -- is kept out of the human view).
    In JSON mode (``--output`` or ``--query``, or a local leaf's stdout that is
    not a terminal) the record is the command's result, so ``--output text
    --query`` picks one field bare. Otherwise a person gets the record without
    its secret and a ready-to-run psql command. ``env_prefix`` is that
    command's ``VAR=value `` prefix, so the secret travels in the environment
    rather than on psql's argv.
    """
    if out.json_mode:
        out.success(title, data=data)
        return
    out.success(
        title,
        data={k: v for k, v in data.items() if k not in ("password", "token")},
        next_steps=[
            NextStep(
                "Connect with psql",
                f'{env_prefix}psql -h {data["host"]} -p {data["port"]} '
                f'-U {data["user"]} -d {data["database"]}',
            )
        ],
    )


# --- query -------------------------------------------------------------------


# The SQL runs as one psql -c string: its statements share one session and
# one implicit transaction (so "begin; ...; rollback" rolls back). psql
# prints every result, and db query reads them apart
# (dbexec_core.parse_results).
ALL_RESULTS_HELP = (
    'Print every result of SQL that holds several statements. With --output '
    'or --query (and for a local command, when the output is piped), prints '
    'one entry per result in order: {"result", "columns", "rows", '
    '"rowCount"} for a result set, {"result", "command"} (plus "rowCount" '
    'when the command reports one) for a statement that returns no rows, '
    'such as BEGIN or INSERT. Without it, that output holds the rows of the '
    'one result set the SQL returned, and the command fails when it returned '
    'more than one. The table printed on a terminal always shows every '
    'result.'
)

QUERY_ARGS = [
    {
        'name': 'sql',
        'positional_arg': True,
        'nargs': '?',
        # The synopsis does not bracket a positional on its own.
        'synopsis': '[<sql>]',
        'cli_type_name': 'string',
        'help_text': (
            'The SQL statement to run. If omitted, provide the SQL with '
            '--file.'
        ),
    },
    {
        'name': 'file',
        'cli_type_name': 'string',
        'required': False,
        'help_text': (
            'Path to a .sql file to run when no inline SQL is given. It '
            'runs as inline SQL does.'
        ),
    },
    {
        'name': 'all-results',
        'action': 'store_true',
        'default': False,
        'required': False,
        'help_text': ALL_RESULTS_HELP,
    },
]


def _resolve_sql(args, out):
    """Return the SQL to run from the positional arg or --file, or error out."""
    sql = getattr(args, "sql", None)
    if sql and sql.strip():
        return sql
    file = getattr(args, "file", None)
    if file:
        try:
            # UTF-8, not the platform default: a .sql file may carry non-ASCII
            # literals/identifiers that a non-UTF-8 locale would mangle.
            return _localfs.read_text(
                _localfs.localfs(), file, encoding="utf-8"
            )
        except FileNotFoundError:
            out.error(
                "file_not_found",
                f"SQL file not found: {file}",
                resolution="Check the --file path",
            )
        except OSError as e:
            # The file the caller named with --file: a parameter (252), where
            # read_error is otherwise an unreadable project file (253).
            out.error(
                "read_error",
                f"Failed to read {file}: {e}",
                exit_code=PARAM_VALIDATION_ERROR_RC,
            )
    out.error(
        "no_sql",
        "No SQL provided",
        resolution="Pass SQL as an argument, or read it from a file with --file",
    )


def run_query(args, out, connect, refuse_sql=None):
    """Run SQL against the target database and render its results.

    ``refuse_sql(sql, out)``, when given, stops SQL the target could not run
    as written before ``connect`` (for the cloud leaf an image pull and a
    login) is paid for.

    Outside JSON mode the table prints every result
    (``dbexec_core.render_results_table``; it renders results, not rows, so a
    sink's ``render_rows`` does not own it). In JSON mode (``--output`` or
    ``--query``) the rows of the one result set the SQL returned are the result
    (a statement that returns no rows, such as BEGIN, is not one); more than one
    is an error unless ``--all-results`` asks for every result, so a script never
    reads one result set's rows as another's.
    """
    sql = _resolve_sql(args, out)
    all_results = bool(getattr(args, "all_results", False))
    if refuse_sql is not None:
        refuse_sql(sql, out)
    target = connect(out)
    try:
        results = target.run_sql_results(sql)
    except target.error as e:
        # An error the database sent means it was reachable, so the target's
        # status hint (is it running, is it deployed) would point at the wrong
        # cause; the SQLSTATE tells them apart.
        out.error(
            "sql_error",
            str(e),
            resolution=dbexec_core.error_resolution(
                str(e),
                target_hint(target, str(e)),
            ),
        )
    except dbexec_core.ResultParseError as e:
        out.error(
            "unreadable_result",
            f"Could not read the results psql printed: {e}",
            resolution=(
                f"Run the SQL through '{target.db_command} connect'. COPY "
                f"... TO STDOUT is not supported by '{target.db_command} "
                "query'."
            ),
        )
    if not out.json_mode:
        dbexec_core.render_results_table(results)
        return
    sets = dbexec_core.result_sets(results)
    if len(sets) > 1 and not all_results:
        out.error(
            "multiple_result_sets",
            f"The SQL returned {len(sets)} result sets; the output holds the "
            "rows of one.",
            resolution=(
                "Pass --all-results for one entry per result, or on a "
                "terminal leave out --output and --query for a table of every "
                "result."
            ),
        )
    try:
        if all_results:
            value = dbexec_core.results_json(results)
        else:
            value = dbexec_core.result_rows(sets[0]) if sets else []
    except dbexec_core.DuplicateColumnError as e:
        out.error(
            "duplicate_columns",
            f"JSON rows are objects keyed by column, and {e}.",
            resolution=(
                "Give each column its own name (select 1 as a, 2 as b), or "
                "on a terminal leave out --output and --query for a table."
            ),
        )
    _render_rows(out, value, "json")


def allow_repeatable_args(arg_table):
    """Let the ``action: append`` arguments in ``arg_table`` through as lists.

    argparse collects a repeatable option into a list, but a ``CustomArgument``
    without ``nargs`` gets a scalar-string ``argument_model``, so BasicCommand's
    schema check rejects ``--schema public`` with "Invalid type for parameter
    input ... valid types: str" before the command runs. Clearing the model
    skips that check, as ``network create --subnet`` and ``cache --tag`` do;
    each flow splits and validates the values itself.
    """
    for argument in arg_table.values():
        if getattr(argument, '_action', None) == 'append':
            argument.argument_model = None
    return arg_table


# --- lint --------------------------------------------------------------------


LINT_ARGS = [
    {
        'name': 'schema',
        'cli_type_name': 'string',
        'action': 'append',
        'required': False,
        'help_text': (
            'Schema to check. Repeatable, and accepts a comma-separated '
            'list. Defaults to "public".'
        ),
    },
    {
        'name': 'level',
        'cli_type_name': 'string',
        'choices': ['error', 'warning', 'performance', 'notice', 'info'],
        'required': False,
        'help_text': (
            'Minimum severity to report (error, warning, performance, '
            'notice, info). Defaults to "warning".'
        ),
    },
    {
        'name': 'fail-on',
        'cli_type_name': 'string',
        'choices': ['error', 'warning', 'performance', 'notice', 'info'],
        'required': False,
        'help_text': (
            'Exit non-zero when a reported finding is at or above this '
            'severity. Omitted by default (always exit 0 on a clean run).'
        ),
    },
]


def _plpgsql_check_present(target):
    """True when the plpgsql_check extension is installed in the target DB."""
    csv_text = target.run_sql_csv(dbexec_core.PLPGSQL_CHECK_PRESENT_SQL)
    return bool(dbexec_core.parse_csv(csv_text))


# What a bare `db lint` reports; the commands that apply migrations report the same.
LINT_DEFAULT_SCHEMAS = ["public"]
LINT_DEFAULT_LEVEL = "warning"


def run_lint(args, out, connect):
    """Lint the target schema and (optionally) fail on findings at a severity."""
    schemas = dbexec_core.split_csv(
        getattr(args, "schema", None), default=LINT_DEFAULT_SCHEMAS
    )
    level = getattr(args, "level", None) or LINT_DEFAULT_LEVEL
    fail_on = getattr(args, "fail_on", None)
    # The fallback warning prints only beside the human table: in JSON mode the
    # findings are the result, and a warning line would corrupt it.
    fmt = dbexec_core.resolve_output_format(out.json_mode)

    target = connect(out)

    try:
        if _plpgsql_check_present(target):
            sql = dbexec_core.plpgsql_check_sql(schemas)
        else:
            if fmt == "table":
                out.warn(
                    "plpgsql_check extension not installed; skipping plpgsql "
                    "function checks (catalog and security checks still run)"
                )
            sql = dbexec_core.catalog_lint_sql(schemas)
        csv_text = target.run_sql_csv(sql)
        security_csv = target.run_sql_csv(
            dbexec_core.security_lint_sql(schemas)
        )
    except target.error as e:
        out.error("lint_error", str(e), resolution=target_hint(target, str(e)))

    all_findings = dbexec_core.merge_findings(
        dbexec_core.parse_csv(csv_text), dbexec_core.parse_csv(security_csv)
    )
    findings = dbexec_core.filter_findings(all_findings, level)
    _render_rows(out, findings, fmt)

    # --fail-on turns a sufficiently-severe finding into a non-zero exit (for CI).
    # Evaluated over ALL findings, not the --level-filtered report set: --level and
    # --fail-on are independent, so e.g. `--level error --fail-on warning` must
    # still fail on a warning even though warnings aren't rendered. out.error
    # raises (lint_failed, exit 255).
    if fail_on and dbexec_core.worst_level_rank(
        all_findings
    ) >= dbexec_core.level_rank(fail_on):
        out.error(
            "lint_failed",
            f"Lint found finding(s) at or above severity '{fail_on}'",
            resolution="Fix the reported findings, or lower --fail-on",
        )


def security_lint_warnings(target):
    """The security lint ``db lint`` runs, as warning lines.

    For the commands that apply migrations (``local migration apply``,
    ``local run``, ``deploy``): the same SQL, schemas and minimum level as a
    bare ``db lint``, one line per finding.
    Raises ``target.error`` when the query fails.
    """
    findings = dbexec_core.filter_findings(
        dbexec_core.parse_csv(
            target.run_sql_csv(
                dbexec_core.security_lint_sql(LINT_DEFAULT_SCHEMAS)
            )
        ),
        LINT_DEFAULT_LEVEL,
    )
    return [
        f"{f['level']} {f['lint']} {f['schema']}.{f['object']}: {f['message']}"
        for f in findings
    ]


def security_lint_skipped(error, lint_command, hint=None):
    """The warning for a post-apply security lint that could not run, as a
    block: that the lint did NOT run, why (the error, then ``hint`` or the
    error's own ``hint``, e.g. how to install psql), and the command that
    runs it by hand. A deploy that succeeded prints it last, so one trailing
    line is easy to read as a lint that passed."""
    hint = hint or getattr(error, "hint", None)
    why = ". ".join(
        p.strip().rstrip(".") for p in (str(error), hint) if p and p.strip()
    )
    return (
        "Security lint NOT run: row level security on the migrated tables "
        "was not checked.\n"
        "  Why: " + why.replace("\n", "\n    ") + ".\n"
        f"  Run it: {lint_command}"
    )


# --- dump --------------------------------------------------------------------


DUMP_ARGS = [
    {
        'name': 'output-file',
        'cli_type_name': 'string',
        'required': False,
        'help_text': (
            'Path to write the dump to. When omitted, the dump is printed '
            'to stdout.'
        ),
    },
    {
        'name': 'data-only',
        'action': 'store_true',
        'default': False,
        'required': False,
        'help_text': 'Dump only the data, not the schema (pg_dump --data-only).',
    },
    {
        'name': 'schema',
        'cli_type_name': 'string',
        'action': 'append',
        'required': False,
        'help_text': (
            'Restrict the dump to this schema. Repeatable, and accepts a '
            'comma-separated list. When omitted, the backend\'s internal schemas '
            'are excluded. Not with --table: qualify the table instead '
            '(--table shop.orders).'
        ),
    },
    {
        'name': 'table',
        'cli_type_name': 'string',
        'action': 'append',
        'required': False,
        'help_text': (
            'Dump only this table (pg_dump --table), for example '
            'public.slots. Repeatable, and accepts a comma-separated list. '
            'Each one must match a table, or the dump fails. The backend\'s '
            'internal schemas stay excluded. With --data-only, the dump holds '
            'just those rows, ready to load into another environment with '
            'psql.'
        ),
    },
    {
        'name': 'exclude',
        'cli_type_name': 'string',
        'action': 'append',
        'required': False,
        'help_text': (
            'Exclude a table from the dump (pg_dump --exclude-table). '
            'Repeatable, and accepts a comma-separated list.'
        ),
    },
    # Accepted for compatibility with earlier ``db dump`` callers; both are
    # already pg_dump's behavior, so neither changes the pg_dump arguments.
    {
        'name': 'use-copy',
        'action': 'store_true',
        'default': False,
        'required': False,
        'help_text': (
            'Dump data as COPY statements. This is already the default, so '
            'the flag is accepted for compatibility and has no effect.'
        ),
    },
    {
        'name': 'keep-comments',
        'action': 'store_true',
        'default': False,
        'required': False,
        'help_text': (
            'Keep object comments (COMMENT ON) in the dump. This is already '
            'the default, so the flag is accepted for compatibility and has '
            'no effect.'
        ),
    },
]


DUMP_UNREAD_WARNING = (
    "Warning: the dump could not be read to leave out what only the "
    "backend's own roles can run, so it is written as pg_dump wrote it. A "
    "restore as your own login may refuse some of its statements.\n"
)


def run_dump(args, out, connect):
    """Run pg_dump against the target and write it to --output-file or stdout."""
    schemas = dbexec_core.split_csv(getattr(args, "schema", None))
    excludes = dbexec_core.split_csv(getattr(args, "exclude", None))
    tables = dbexec_core.split_csv(getattr(args, "table", None))
    if tables and schemas:
        out.error(
            "schema_with_table",
            "--schema and --table cannot be combined: pg_dump ignores "
            "--schema when --table is given.",
            resolution=(
                "Qualify each table with its schema: --table shop.orders"
            ),
        )
    dump_args = dbexec_core.build_dump_args(
        data_only=bool(getattr(args, "data_only", False)),
        schemas=schemas,
        excludes=excludes,
        tables=tables,
    )
    out_path = getattr(args, "output_file", None)
    if out_path:
        refuse_unwritable_output_file(out_path, out)

    target = connect(out)
    try:
        dump = target.run_pg_dump(dump_args)
    except target.error as e:
        message = str(e)
        if tables and "no matching tables were found" in message:
            # --strict-names: the database answered, so the target's
            # is-it-deployed hint would point at the wrong cause.
            resolution = (
                "Check each --table name, qualified with its schema "
                f"(public.slots). To list them, run '{target.db_command} "
                "query \"select schemaname, tablename from pg_tables where "
                "schemaname = 'public'\"'"
            )
        else:
            resolution = target.dump_error_hint(message)
        out.error("dump_error", message, resolution=resolution)
    # Every dump, scoped or not: a --schema dump holds the backend's default
    # privileges in the schemas it names. The warning goes to stderr, since
    # stdout may be the dump itself.
    dump = dbexec_core.drop_backend_entries(
        dump,
        target.login,
        unreadable=lambda: safe_stderr_write(DUMP_UNREAD_WARNING),
    )

    if out_path:
        # Map a write failure (missing parent dir, permission denied) to a
        # structured error rather than a raw OSError traceback, matching
        # gen-types. UTF-8 so non-ASCII data in the dump round-trips, and
        # newline="" so Windows does not turn each "\n" into "\r\n": the
        # file must be the dump pg_dump produced, byte for byte.
        try:
            with _localfs.open_write(
                _localfs.localfs(),
                out_path,
                binary=False,
                encoding="utf-8",
                newline="",
                atomic=False,
            ) as f:
                f.write(dump)
        except OSError as e:
            out.error(
                "write_failed",
                str(e),
                resolution=output_file_resolution(out_path),
            )
        out.success(
            f"Wrote database dump to {out_path}",
            # Count encoded bytes, not str characters: the file is written
            # UTF-8, so non-ASCII data would otherwise report the wrong size.
            data={"path": out_path, "bytes": len(dump.encode("utf-8"))},
        )
        return

    # The dump IS the output; write it verbatim so it can be redirected to a
    # file. In json_mode still emit a structured envelope carrying the dump.
    if out.json_mode:
        out.success("Generated database dump", data={"dump": dump})
        return
    # Write UTF-8 explicitly (not via print, which uses the console's default
    # encoding) so non-ASCII data survives a non-UTF-8 stdout locale.
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(dump.encode("utf-8"))
    else:
        strict_stdout().write(dump)


# --- inspect -----------------------------------------------------------------


INSPECT_ARGS = [
    {
        'name': 'name',
        'positional_arg': True,
        'cli_type_name': 'string',
        'choices': dbexec_core.inspect_names(),
        'help_text': 'The diagnostic to run.',
    },
]


def run_inspect(args, out, connect):
    """Run one named diagnostic against the target and render its rows."""
    name = getattr(args, "name", None)
    sql = dbexec_core.INSPECT_SQL.get(name) if name else None
    if sql is None:
        out.error(
            "unknown_diagnostic",
            f"Unknown inspect diagnostic: {name}",
            resolution="One of: " + ", ".join(dbexec_core.inspect_names()),
        )

    target = connect(out)
    try:
        csv_text = target.run_sql_csv(sql)
    except target.error as e:
        out.error(
            "inspect_error",
            str(e),
            resolution=_diagnostic_resolution(target, str(e)),
        )
    rows = dbexec_core.parse_csv(csv_text)
    _render_rows(out, rows, dbexec_core.resolve_output_format(out.json_mode))


# --- report ------------------------------------------------------------------


REPORT_ARGS = [
    {
        'name': 'output-dir',
        'cli_type_name': 'string',
        'required': False,
        'help_text': (
            'Directory to write the CSV files into. Created if missing. '
            'Defaults to the current directory.'
        ),
    },
]


# The diagnostics that read pg_stat_statements (see dbexec_core.INSPECT_SQL).
PG_STAT_STATEMENTS_DIAGNOSTICS = frozenset({"calls", "outliers"})
# What `report` writes, for both leaves' help: what run_report does.
REPORT_OUTCOME_HELP = (
    'On a database without the pg_stat_statements extension, '
    f'{" and ".join(sorted(PG_STAT_STATEMENTS_DIAGNOSTICS))} are skipped with a '
    'warning (listed under "skipped" in JSON) and the report still succeeds. '
    'Any other failed diagnostic fails the report before it writes a CSV.'
)


def run_report(args, out, connect):
    """Run every diagnostic and write one CSV per command to --output-dir."""
    output_dir = getattr(args, "output_dir", None) or "."
    # Filesystem failures (permission denied, disk full, a file where the
    # directory should be) map to a structured write_failed error, as in
    # run_dump, rather than a raw OSError traceback.
    resolution = f"Ensure {output_dir} is a writable directory with free space"
    fs = _localfs.localfs()
    try:
        fs.makedirs(output_dir)
        # Stage inside output_dir so the final os.replace stays on one
        # filesystem. Made before connect: a folder that already exists passes
        # makedirs, and only this finds that it cannot be written.
        tmp_dir = fs.mkdtemp(prefix=".amplify-db-report-", dir=output_dir)
    except OSError as e:
        out.error("write_failed", str(e), resolution=resolution)
    written = []
    skipped = []
    try:
        target = connect(out)
        staged = []
        for name, sql in dbexec_core.INSPECT_SQL.items():
            try:
                csv_text = target.run_sql_csv(sql)
            except target.error as e:
                # ``calls`` and ``outliers`` read pg_stat_statements, which a
                # database need not have installed; skip them so the other
                # diagnostics still land, as running each with `db inspect`
                # would show.
                if name in PG_STAT_STATEMENTS_DIAGNOSTICS and (
                    "pg_stat_statements" in str(e)
                ):
                    out.warn(
                        f"Skipped '{name}': the pg_stat_statements extension "
                        "is not installed."
                    )
                    skipped.append(name)
                    continue
                # Write nothing to output_dir -- the finally cleans up the
                # staging dir, so a failing diagnostic leaves no partial set.
                out.error(
                    "report_error",
                    f"Diagnostic '{name}' failed: {e}",
                    resolution=_diagnostic_resolution(target, str(e)),
                )
            tmp_path = os.path.join(tmp_dir, f"{name}.csv")
            try:
                with _localfs.open_write(
                    fs,
                    tmp_path,
                    binary=False,
                    encoding="utf-8",
                    newline="",
                    atomic=False,
                ) as f:
                    f.write(csv_text)
            except OSError as e:
                out.error("write_failed", str(e), resolution=resolution)
            staged.append((tmp_path, os.path.join(output_dir, f"{name}.csv")))

        # Every diagnostic succeeded -- publish the whole set into output_dir.
        for tmp_path, final_path in staged:
            try:
                _localfs.replace(fs, tmp_path, final_path)
            except OSError as e:
                out.error("write_failed", str(e), resolution=resolution)
            written.append(final_path)
    finally:
        fs.remove_tree(tmp_dir, ignore_errors=True)

    out.success(
        f"Wrote {len(written)} report file(s) to {output_dir}",
        data={"output_dir": output_dir, "files": written, "skipped": skipped},
        # No step in a terminal: the heading names the folder, and `open` is
        # macOS only. JSON keeps it.
        next_steps=[json_only(f"open {output_dir}   # review the CSVs")],
    )


# --- connect -----------------------------------------------------------------


CONNECT_ARGS = []

# psql's exit status when it could not connect.
PSQL_CONNECTION_FAILED = 2


def psql_session_exit(code):
    """End ``db connect`` with the exit code of the psql session it ran.

    The command exits with psql's own code, as a shell would. psql has
    already said what went wrong, so a non-zero code raises
    :class:`ReportedFailure` with nothing more to print. The session is
    the customer's, the SQL they ran and the connection their identity
    was allowed, so a failure in it is theirs too. Both the local and the
    cloud ``db connect`` end here.
    """
    if code == 0:
        return 0
    reason = (
        'PsqlConnectionFailed'
        if code == PSQL_CONNECTION_FAILED
        else 'PsqlExited'
    )
    raise ReportedFailure(code, reason=reason, category=CUSTOMER_ERROR)


def run_connect(args, out, connect):
    """Open an interactive psql shell against the target; return its exit code.

    Only the local ``db connect`` runs this flow: the cloud one runs psql through
    the relay (:mod:`amplifygen3.backend.db.relay`), so the interactive-only error
    names the local scriptable alternatives.
    """
    if out.json_mode:
        out.error(
            "interactive_only",
            "'aws amplifygen3 local db connect' launches an interactive psql "
            "session and has no JSON output",
            resolution=(
                "Use 'aws amplifygen3 local db query \"<sql>\"' to run SQL, or "
                "'aws amplifygen3 local db token' for scriptable connection info"
            ),
        )

    target = connect(out)
    try:
        return target.interactive()
    except target.error as e:
        out.error(
            "connect_failed", str(e), resolution=target_hint(target, str(e))
        )
