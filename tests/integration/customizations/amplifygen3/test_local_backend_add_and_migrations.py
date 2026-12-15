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
"""``local backend add``, ``local migration create`` and ``list``, and
``local backend seed`` against a real stack.

One project that starts as a frontend-only app. ``local backend add`` gives
it a backend, ``local run`` starts that backend, and then the migration and
seed commands run against it in file order, each building on the state the
one before left:

1. ``local backend add`` refuses a directory with no app, then adds a
   backend to the app, and a second run keeps the backend it added.
2. ``local migration create`` scaffolds files that sort after every
   existing migration, and refuses a description with no letter or digit.
3. ``local migration list`` reports them pending, then applied once
   ``local migration apply`` ran them, and flags an applied file that
   changed since. The example that ``local migration create`` writes
   commented out applies once it is uncommented.
4. ``local backend seed`` runs ``seed.sql``, or the ``--file`` it is given,
   leaves no trace in the migration history, and can run again.

Docker required: see ``local_utils.py``; skipped unless
``AMPLIFYGEN3_LOCAL_TESTS=1``.
"""

import json
import shutil
import tempfile
from pathlib import Path

import pytest

from awscli.customizations.amplifygen3.config import AmplifyConfigWriter
from awscli.customizations.amplifygen3.local.migration.create import (
    EXAMPLE_SQL,
)
from tests.integration.customizations.amplifygen3.local_utils import (
    LocalProject,
    require_prerequisites,
    run_in,
)

pytestmark = pytest.mark.local_stack

TABLE = 'public.cli_local_tasks'
CREATE_TABLE = f"""
CREATE TABLE {TABLE} (
  id integer PRIMARY KEY,
  title text NOT NULL
);
"""
SEED_SQL = f"""
INSERT INTO {TABLE} (id, title) VALUES (1, 'from-seed')
  ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title;
"""
EXTRA_SEED_SQL = f"""
INSERT INTO {TABLE} (id, title) VALUES (2, 'from-extra-seed')
  ON CONFLICT (id) DO NOTHING;
"""


@pytest.fixture(scope='module')
def stack():
    require_prerequisites()
    project = LocalProject('backend-add')
    try:
        # A frontend-only app: no backend until `local backend add`.
        project.cli_ok('init', '--app', project.name)
        yield project
    finally:
        project.destroy()


@pytest.fixture(scope='module')
def created():
    """The migrations ``local migration create`` wrote, oldest first."""
    return []


def data(result):
    return result.last_json()['data']


def jsonc(project):
    """``amplify.jsonc`` as the CLI reads it, comments and all."""
    return AmplifyConfigWriter(str(project.dir / 'amplify.jsonc')).read()


def listed(project):
    """``local migration list``'s rows for this test's migrations, by id."""
    result = project.cli_ok('migration', 'list', '--output', 'json')
    rows = data(result)['migrations']
    return {
        row['id']: row
        for row in rows
        if (project.dir / 'migrations' / f"{row['id']}.sql").exists()
        or row['drift'] == 'missing_locally'
    }


def titles(project):
    return [
        row['title']
        for row in project.query(f'SELECT title FROM {TABLE} ORDER BY id')
    ]


def test_backend_add_refuses_a_directory_with_no_app():
    empty = Path(tempfile.mkdtemp(prefix='amplifygen3-local-'))
    try:
        result = run_in(empty, ['backend', 'add', '--skip-install'])
        assert result.rc != 0, result.describe()
        assert result.last_json()['error']['kind'] == 'not_initialized'
        # It points at `local init` and creates no app of its own.
        assert 'local init' in result.stdout + result.stderr
        assert not (empty / 'amplify.jsonc').exists()
    finally:
        shutil.rmtree(empty, ignore_errors=True)


def test_backend_add_gives_a_frontend_only_app_a_backend(stack):
    assert not jsonc(stack).get('backend'), jsonc(stack)
    assert not (stack.dir / 'migrations').exists()

    stack.cli_ok('backend', 'add', '--skip-install')

    assert jsonc(stack).get('backend'), jsonc(stack)
    assert (stack.dir / 'migrations').is_dir()
    assert stack.db_password()
    assert stack.config(), 'no amplify.local.json'
    gitignore = (stack.dir / '.gitignore').read_text()
    assert '.secrets' in gitignore, gitignore


def test_backend_add_twice_keeps_the_backend_it_added(stack):
    block = jsonc(stack)['backend']
    password = stack.db_password()

    stack.cli_ok('backend', 'add', '--skip-install')

    assert jsonc(stack)['backend'] == block
    assert stack.db_password() == password


def test_run_starts_the_added_backend(stack):
    stack.run_backend()
    assert (
        stack.wait_healthy()
    ), f'local gateway at {stack.endpoint} never became healthy'


def test_migration_create_scaffolds_files_that_sort_last(stack, created):
    for description in ('Create tasks table', 'Add task index'):
        result = stack.cli_ok(
            'migration',
            'create',
            '--description',
            description,
            '--output',
            'json',
        )
        filename = data(result)['filename']
        path = stack.dir / 'migrations' / filename
        assert path.is_file(), result.describe()
        assert path.read_text().startswith(f'-- {description}\n')
        created.append(path)

    first, second = (p.name for p in created)
    assert first.endswith('_create_tasks_table.sql'), first
    assert second.endswith('_add_task_index.sql'), second
    # Created in the same second, the second still sorts after the first.
    assert first < second
    assert sorted(p.name for p in (stack.dir / 'migrations').glob('*.sql'))[
        -2:
    ] == [first, second]

    created[0].write_text(created[0].read_text() + CREATE_TABLE)
    created[1].write_text(
        created[1].read_text()
        + f'CREATE INDEX cli_local_tasks_title ON {TABLE} (title);\n'
    )


def test_migration_create_refuses_a_description_with_no_letter_or_digit(
    stack,
):
    before = sorted((stack.dir / 'migrations').iterdir())
    # `=`: argparse reads a bare `---` as an option, not as the value.
    result = stack.cli(
        'migration', 'create', '--description=---', '--output', 'json'
    )
    assert result.rc != 0, result.describe()
    assert result.last_json()['error']['kind'] == 'invalid_name'
    assert sorted((stack.dir / 'migrations').iterdir()) == before


def test_migration_list_reports_the_new_files_pending(stack, created):
    rows = listed(stack)
    for path in created:
        row = rows[path.stem]
        assert row['applied'] == 'no', row
        assert row['drift'] is None, row
    result = stack.cli_ok('migration', 'list', '--output', 'json')
    assert {p.stem for p in created} <= set(data(result)['pending'])


def test_migration_list_reports_them_applied_after_apply(stack, created):
    stack.cli_ok('migration', 'apply')

    rows = listed(stack)
    for path in created:
        row = rows[path.stem]
        assert row['applied'] == 'yes', row
        assert row['applied_at'], row
        assert row['drift'] is None, row
    result = stack.cli_ok('migration', 'list', '--output', 'json')
    assert not {p.stem for p in created} & set(data(result)['pending'])
    assert titles(stack) == []


def test_migration_list_flags_an_applied_file_that_changed(stack, created):
    path = created[1]
    applied_sql = path.read_text()
    path.write_text(applied_sql + '-- edited after it was applied\n')
    try:
        row = listed(stack)[path.stem]
        assert row['applied'] == 'yes', row
        assert row['drift'] == 'checksum_mismatch', row
    finally:
        path.write_text(applied_sql)
    assert listed(stack)[path.stem]['drift'] is None


def test_migration_create_example_applies_once_uncommented(stack):
    # The example is commented out in every new file, so no other test runs
    # it: a typo in it would reach users unnoticed.
    result = stack.cli_ok(
        'migration',
        'create',
        '--description',
        'Create notes table',
        '--output',
        'json',
    )
    path = stack.dir / 'migrations' / data(result)['filename']
    path.write_text(path.read_text() + EXAMPLE_SQL)

    stack.cli_ok('migration', 'apply')

    assert listed(stack)[path.stem]['applied'] == 'yes'
    rls = stack.query(
        "SELECT relrowsecurity FROM pg_class WHERE oid = 'public.notes'::regclass"
    )
    # `local db query` prints each value as psql's text form.
    assert rls == [{'relrowsecurity': 't'}], rls
    policies = stack.query(
        "SELECT cmd FROM pg_policies WHERE schemaname = 'public' "
        "AND tablename = 'notes' ORDER BY cmd"
    )
    assert [row['cmd'] for row in policies] == [
        'DELETE',
        'INSERT',
        'SELECT',
        'UPDATE',
    ], policies


def test_backend_seed_runs_seed_sql_and_can_run_again(stack):
    ledger = stack.migration_ledger()
    stack.write('seed.sql', SEED_SQL)

    result = stack.cli_ok('backend', 'seed', '--output', 'json')
    assert data(result) == {'file': 'seed.sql', 'target': 'local'}
    assert titles(stack) == ['from-seed']

    # Seeds are data, not schema history: rerunnable, and never recorded.
    stack.cli_ok('backend', 'seed')
    assert titles(stack) == ['from-seed']
    assert stack.migration_ledger() == ledger


def test_backend_seed_runs_the_file_it_is_given(stack):
    stack.write('seeds/extra.sql', EXTRA_SEED_SQL)

    result = stack.cli_ok(
        'backend', 'seed', '--file', 'seeds/extra.sql', '--output', 'json'
    )
    assert data(result)['file'] == 'extra.sql'
    assert titles(stack) == ['from-seed', 'from-extra-seed']


def test_backend_seed_reports_a_missing_file(stack):
    result = stack.cli(
        'backend', 'seed', '--file', 'no-such-seed.sql', '--output', 'json'
    )
    assert result.rc != 0, result.describe()
    error = result.last_json()['error']
    assert error['kind'] == 'seed_not_found', error
    assert 'no-such-seed.sql' in error['message'], error
