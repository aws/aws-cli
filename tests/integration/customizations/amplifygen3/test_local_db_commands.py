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
"""``local db``, ``local backend user`` and ``local gen-types`` against a real stack.

The CLI's copy of the Amplify Gen 3 local CLI canary, plus the
``gen-types`` step of the local journey suite. One stack (``local init --type fullstack``, one migration, ``local
run``), then one test per command, each asserting what the customer sees:
the exit code, the output's shape, and what the command did to the database.
The migration makes a table with two seed rows, a policy and grants, and a
function that does not pin its ``search_path``, which ``db lint`` must report.

``db inspect calls`` and ``outliers`` read ``pg_stat_statements``, which a
deployed branch database is not given either, so they fail here as they do
deployed, and ``db report`` skips them.

The tests share the module's stack and run in file order; the dump restore
uses the connection ``db token`` printed. It also needs a ``psql`` on PATH
(or ``AWS_AMPLIFY_PSQL_BIN``) no older than the image's ``pg_dump``, and ``db
connect`` needs the ``script`` command for its terminal. Docker required:
see ``local_utils.py``; skipped unless ``AMPLIFYGEN3_LOCAL_TESTS=1``.
"""

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.request

import pytest

from tests.integration.customizations.amplifygen3.local_utils import (
    LOCAL_PUBLISHABLE_KEY,
    LocalProject,
    amplifygen3_command,
    in_terminal,
    local_env,
    require_prerequisites,
)

pytestmark = pytest.mark.local_stack

TABLE = 'public.cli_local_notes'
POLICY = 'cli_local_notes_read'
UNPINNED_FUNCTION = 'cli_local_unpinned'
MIGRATION_SQL = f"""
CREATE TABLE {TABLE} (
  id integer PRIMARY KEY,
  note text NOT NULL,
  done boolean NOT NULL DEFAULT false
);
GRANT SELECT, INSERT, UPDATE, DELETE ON {TABLE} TO authenticated;
CREATE POLICY {POLICY} ON {TABLE} FOR SELECT TO authenticated USING (true);
INSERT INTO {TABLE} (id, note) VALUES (1, 'first'), (2, 'second');
CREATE FUNCTION public.{UNPINNED_FUNCTION}() RETURNS integer
  LANGUAGE sql AS 'SELECT 1';
"""


@pytest.fixture(scope='module')
def stack():
    require_prerequisites()
    project = LocalProject('db-commands')
    try:
        project.init_backend()
        project.write('migrations/20261111000000_cli_local.sql', MIGRATION_SQL)
        project.run_backend()
        assert (
            project.wait_healthy()
        ), f'local gateway at {project.endpoint} never became healthy'
        yield project
    finally:
        # destroy also removes the project dir, which holds the database
        # password and the dumps.
        project.destroy()


@pytest.fixture(scope='module')
def connection():
    """What ``db token`` printed, for the dump restore to connect with."""
    return {}


def rows(result):
    """The rows a ``db`` leaf printed with ``--output json``."""
    return json.loads(result.stdout)


def notes(stack):
    return [
        [str(row['id']), row['note']]
        for row in stack.query(f'SELECT id, note FROM {TABLE} ORDER BY id')
    ]


def restore(connection, dump, *psql_args):
    """Restore ``dump`` as a customer does: their own psql, on the connection
    `db token` printed, stopping at the first error."""
    psql = os.environ.get('AWS_AMPLIFY_PSQL_BIN') or shutil.which('psql')
    if not psql:
        pytest.fail(
            'no psql to restore the dump with (set AWS_AMPLIFY_PSQL_BIN)'
        )
    assert connection, 'no connection to restore on: the db token test failed'
    restored = subprocess.run(
        [
            psql,
            '-X',
            '-q',
            '-v',
            'ON_ERROR_STOP=1',
            *psql_args,
            '-h',
            connection['host'],
            '-p',
            str(connection['port']),
            '-U',
            connection['user'],
            '-d',
            connection['database'],
            '-f',
            str(dump),
        ],
        env={**os.environ, 'PGPASSWORD': connection['password']},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert restored.returncode == 0, restored.stderr


def error_of(result):
    return result.last_json().get('error') or {}


def unique_user():
    # A fixed mixed-class suffix, so any password policy's character rules pass.
    return (
        f'cli-local-user-{int(time.time() * 1000)}@example.com',
        secrets.token_urlsafe(24) + 'Aa1!',
    )


def sign_in_status(stack, email, password):
    """The status of a password sign-in, as an app's server signs a user in."""
    request = urllib.request.Request(
        f'{stack.endpoint}/auth/sign-in/email',
        data=json.dumps({'email': email, 'password': password}).encode(),
        headers={
            'apikey': LOCAL_PUBLISHABLE_KEY,
            'content-type': 'application/json',
            'origin': stack.endpoint,
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code


def test_db_token_prints_amplify_admins_connection(stack, connection):
    printed = stack.cli_ok('db', 'token', '--output', 'json').last_json()[
        'data'
    ]
    # The password and the URI carrying it stay out of a failure message.
    shown = {k: v for k, v in printed.items() if k not in ('password', 'uri')}
    assert shown['host'] == 'localhost', shown
    assert shown['port'] == stack.local['db_port'], shown
    assert shown['user'] == 'amplify_admin', shown
    assert shown['database'], shown
    assert printed['password'] == stack.db_password()
    assert printed['uri'].startswith('postgresql://amplify_admin:')
    connection.update(printed)


def test_db_query_reads_writes_and_refuses_bad_sql(stack):
    assert notes(stack) == [['1', 'first'], ['2', 'second']]
    stack.cli_ok(
        'db',
        'query',
        f"INSERT INTO {TABLE} (id, note) VALUES (3, 'from db query')",
    )
    assert ['3', 'from db query'] in notes(stack)

    bad = stack.cli(
        'db',
        'query',
        'SELECT * FROM public.cli_local_missing',
        '--output',
        'json',
    )
    assert bad.rc == 255, bad.describe()
    error = error_of(bad)
    assert error.get('kind') == 'sql_error', error
    assert '42P01' in error.get('message', ''), error


def test_db_lint_fail_on_fails_and_a_fix_clears_the_finding(stack):
    def unpinned(findings):
        return [
            f
            for f in findings
            if f.get('schema') == 'public'
            and f.get('object') == UNPINNED_FUNCTION
        ]

    found = unpinned(rows(stack.cli_ok('db', 'lint', '--output', 'json')))
    assert any(
        f['level'] == 'warning' and f['lint'] == 'function_search_path_mutable'
        for f in found
    ), found

    failing = stack.cli(
        'db', 'lint', '--output', 'json', '--fail-on', 'warning'
    )
    assert failing.rc == 255, failing.describe()
    assert error_of(failing).get('kind') == 'lint_failed'

    stack.cli_ok(
        'db',
        'query',
        f"ALTER FUNCTION public.{UNPINNED_FUNCTION}() SET search_path = ''",
    )
    assert unpinned(rows(stack.cli_ok('db', 'lint', '--output', 'json'))) == []


def test_db_inspect_runs_and_the_pg_stat_statements_ones_fail(stack):
    stats = rows(
        stack.cli_ok('db', 'inspect', 'table-stats', '--output', 'json')
    )
    assert any(
        s.get('schema') == 'public' and s.get('table') == 'cli_local_notes'
        for s in stats
    ), stats

    calls = stack.cli('db', 'inspect', 'calls', '--output', 'json')
    assert calls.rc == 255, calls.describe()
    error = error_of(calls)
    assert error.get('kind') == 'inspect_error', error
    assert 'pg_stat_statements' in error.get('message', ''), error


def test_db_report_writes_one_csv_per_diagnostic(stack):
    out = stack.dir / 'report'
    data = stack.cli_ok(
        'db', 'report', '--output-dir', str(out), '--output', 'json'
    ).last_json()['data']
    assert data['skipped'] == ['calls', 'outliers'], data
    written = sorted(p.name for p in out.glob('*.csv'))
    assert written == sorted(os.path.basename(f) for f in data['files'])
    assert {'db-stats.csv', 'table-stats.csv'} <= set(written), written
    assert 'cli_local_notes' in (out / 'table-stats.csv').read_text()


def test_db_dump_keeps_a_tables_policy_and_restores(stack, connection):
    whole = stack.dir / 'whole.sql'
    stack.cli_ok('db', 'dump', '--output-file', str(whole))
    whole_dump = whole.read_text()
    assert f'CREATE TABLE {TABLE}' in whole_dump
    # The backend's own schemas (auth, amplify) stay out.
    assert 'CREATE TABLE auth.' not in whole_dump
    assert 'CREATE TABLE amplify.' not in whole_dump

    one = stack.dir / 'notes.sql'
    dumped = stack.cli_ok(
        'db',
        'dump',
        '--table',
        TABLE,
        '--output-file',
        str(one),
        '--output',
        'json',
    ).last_json()
    assert dumped['data']['path'] == str(one), dumped
    # Read from the dump, not the restored table: the stack turns row level
    # security on for every new public table, so a restore would show it
    # even from a dump that lost it.
    one_dump = one.read_text()
    assert f'ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY;' in one_dump
    assert f'CREATE POLICY {POLICY} ON {TABLE}' in one_dump
    assert f' ON TABLE {TABLE} TO authenticated;' in one_dump

    before = notes(stack)
    stack.cli_ok('db', 'query', f'DROP TABLE {TABLE}')
    restore(connection, one)
    assert notes(stack) == before
    policies = stack.query(
        f"SELECT polname FROM pg_policy WHERE polrelid = '{TABLE}'::regclass"
    )
    assert policies == [{'polname': POLICY}]


def test_db_dump_restores_as_amplify_admin_stopping_at_any_error(
    stack, connection
):
    # A restore as amplify_admin, the app's own login, refuses the backend's
    # event triggers, its roles' default privileges, comments on its
    # extensions and its extensions schema's owner, so the dump leaves them
    # out. With the app's objects gone, the whole dump then restores in one
    # transaction that stops at the first error.
    stack.cli_ok(
        'db',
        'query',
        'CREATE EXTENSION IF NOT EXISTS citext WITH SCHEMA extensions',
    )
    path = stack.dir / 'restorable.sql'
    stack.cli_ok('db', 'dump', '--output-file', str(path))
    dump = path.read_text()
    assert 'CREATE EVENT TRIGGER' not in dump
    roles = set(
        re.findall(r'^ALTER DEFAULT PRIVILEGES FOR ROLE (\S+) ', dump, re.M)
    )
    assert roles <= {'amplify_admin'}, roles
    assert 'CREATE EXTENSION IF NOT EXISTS citext' in dump
    assert 'COMMENT ON EXTENSION' not in dump
    assert 'ALTER SCHEMA extensions OWNER TO' not in dump
    assert '\nCREATE SCHEMA IF NOT EXISTS extensions;\n' in dump

    before = notes(stack)
    stack.cli_ok('db', 'query', f'DROP TABLE {TABLE}')
    stack.cli_ok('db', 'query', f'DROP FUNCTION public.{UNPINNED_FUNCTION}()')
    restore(connection, path, '--single-transaction')
    assert notes(stack) == before
    policies = stack.query(
        f"SELECT polname FROM pg_policy WHERE polrelid = '{TABLE}'::regclass"
    )
    assert policies == [{'polname': POLICY}]
    functions = stack.query(
        f"SELECT proname FROM pg_proc WHERE proname = '{UNPINNED_FUNCTION}'"
    )
    assert functions == [{'proname': UNPINNED_FUNCTION}]


def test_db_connect_opens_psql_as_amplify_admin_in_the_admin_role(stack):
    # Only on a terminal: a piped `local db connect` refuses. The login
    # starts in the backend's admin role, amplify_admin itself, on every
    # image `local run` starts. The terminal echoes the input, so
    # the marker joined in
    # SQL shows only in psql's answer; the pager is off because the terminal
    # has no height.
    shell = stack.cli_ok(
        'db',
        'connect',
        terminal=True,
        input=(
            '\\pset pager off\n'
            "SELECT 'cli-local-' || session_user || '/' || current_user AS who;\n"
            '\\q\n'
        ),
        timeout=60,
    )
    assert re.search(
        r'cli-local-amplify_admin/amplify_admin\b', shell.stdout
    ), shell.describe()


def _descendants(pid):
    """(pid, args) of each process under ``pid``, nearest first, from ``ps``."""
    listing = subprocess.run(
        # -ww: an exported COLUMNS would otherwise cut the arguments.
        ['ps', '-A', '-ww', '-o', 'pid=,ppid=,args='],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    children = {}
    for row in listing.splitlines():
        parts = row.split(None, 2)
        if len(parts) >= 2:
            children.setdefault(int(parts[1]), []).append(
                (int(parts[0]), parts[2] if len(parts) > 2 else '')
            )
    found, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(0), []):
            found.append(child)
            todo.append(child[0])
    return found


def _client_sessions(stack):
    """Sessions a CLI client opened in the stack, other than this query's."""
    [row] = stack.query(
        "SELECT count(*) AS n FROM pg_stat_activity "
        "WHERE application_name LIKE 'amplifygen3_%' "
        "AND pid <> pg_backend_pid()"
    )
    return int(row['n'])


def _wait_for(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(1)
    return predicate()


@pytest.mark.parametrize('ended_by', ['sigterm', 'terminal_closed'])
def test_an_ended_db_connect_leaves_no_session_in_the_stack(stack, ended_by):
    # The runtime forwards no signal to the psql `db connect` runs in the
    # stack, so a CLI ended by SIGTERM, or by its terminal closing, would
    # leave psql there, holding its session, until the stack stops.
    before = _client_sessions(stack)
    shell = subprocess.Popen(
        in_terminal(amplifygen3_command() + ['local', 'db', 'connect']),
        cwd=stack.dir,
        env=local_env(),
        stdin=subprocess.PIPE,  # open, so psql waits at its prompt
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _wait_for(
            lambda: _client_sessions(stack) > before, 60
        ), 'local db connect never opened its session'
        if ended_by == 'sigterm':
            # The deepest process running the command is the CLI itself:
            # script and its shell carry the command in their arguments too.
            [*_, (cli, _args)] = [
                (pid, args)
                for pid, args in _descendants(shell.pid)
                if 'local db connect' in args
            ]
            os.kill(cli, signal.SIGTERM)
        else:
            # Ending script closes the terminal, which hangs up the CLI.
            shell.kill()
        assert _wait_for(lambda: _client_sessions(stack) == before, 30), (
            f'after {ended_by}, {_client_sessions(stack) - before} psql '
            'session(s) of local db connect are still in the stack'
        )
    finally:
        shell.kill()
        shell.wait(timeout=30)


def test_gen_types_emits_the_tables_row_type(stack):
    out = stack.dir / 'database.types.ts'
    stack.cli_ok(
        'gen-types',
        '--schema',
        'public',
        '--output-file',
        str(out),
        timeout=300,
    )
    generated = out.read_text()
    assert 'export type Database' in generated
    assert 'cli_local_notes: {' in generated, generated[:2000]
    # Each column with its type, so output that typed everything `any`
    # (or dropped a column) fails.
    for column in ('id: number', 'note: string', 'done: boolean'):
        assert column in generated, (column, generated[:2000])


# `backend user` prints its record as indented JSON, not one line, so these
# parse stdout whole rather than take its last JSON line.
def test_backend_user_lifecycle(stack):
    email, password = unique_user()
    # The password goes on stdin, never argv.
    created = json.loads(
        stack.cli_ok(
            'backend',
            'user',
            'create',
            '--email',
            email,
            '--email-verified',
            '--output',
            'json',
            input=f'{password}\n',
        ).stdout
    )
    assert created['Email'] == email, created
    assert created['EmailVerified'] is True, created
    user_id = created['Id']
    assert user_id
    assert sign_in_status(stack, email, password) == 200

    listed = json.loads(
        stack.cli_ok(
            'backend', 'user', 'list', '--email', email, '--output', 'json'
        ).stdout
    )
    assert [u['Id'] for u in listed.get('Items') or []] == [user_id], listed
    got = json.loads(
        stack.cli_ok(
            'backend', 'user', 'get', '--id', user_id, '--output', 'json'
        ).stdout
    )
    assert (got['Id'], got['Email'], got['EmailVerified']) == (
        user_id,
        email,
        True,
    ), got

    new_password = unique_user()[1]
    edited = json.loads(
        stack.cli_ok(
            'backend',
            'user',
            'edit',
            '--id',
            user_id,
            '--name',
            'cli local edited',
            '--password',
            '--output',
            'json',
            input=f'{new_password}\n',
        ).stdout
    )
    assert edited['Name'] == 'cli local edited', edited
    assert sign_in_status(stack, email, new_password) == 200
    assert sign_in_status(stack, email, password) == 401

    deleted = json.loads(
        stack.cli_ok(
            'backend',
            'user',
            'delete',
            '--id',
            user_id,
            '--yes',
            '--output',
            'json',
        ).stdout
    )
    assert (deleted['Id'], deleted['deleted']) == (user_id, True), deleted
    gone = stack.cli(
        'backend', 'user', 'get', '--id', user_id, '--output', 'json'
    )
    assert gone.rc != 0, gone.describe()
    after = json.loads(
        stack.cli_ok(
            'backend', 'user', 'list', '--email', email, '--output', 'json'
        ).stdout
    )
    assert after.get('Items') == [], after
    assert sign_in_status(stack, email, new_password) == 401
