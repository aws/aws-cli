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
"""The ``local`` development loop against a real stack, in order.

init -> run -> status -> migrations -> db query -> reset -> stop -> run ->
destroy, on one project. The tests share the module's stack and run in file
order, each building on the state the one before left. Docker (or Finch, with
``AWS_AMPLIFY_CONTAINER_RUNTIME=finch``) required: see ``local_utils.py``;
skipped unless ``AMPLIFYGEN3_LOCAL_TESTS=1``.
"""

import json

import pytest

from tests.integration.customizations.amplifygen3.local_utils import (
    STACK_TIMEOUT_SECS,
    LocalProject,
    container_state,
    http_get,
    require_prerequisites,
    stop_removes_the_container,
    volume_exists,
)

pytestmark = pytest.mark.local_stack

NOTES = 'notes'
MIGRATION_TITLE = 'from-migration'
SEED_TITLE = 'from-seed'
RUNTIME_TITLE = 'from-runtime'

NOTES_MIGRATION = f"""
CREATE TABLE public.{NOTES} (
  id BIGSERIAL PRIMARY KEY,
  title TEXT NOT NULL
);
ALTER TABLE public.{NOTES} ENABLE ROW LEVEL SECURITY;
CREATE POLICY {NOTES}_read ON public.{NOTES} FOR SELECT USING (true);
GRANT SELECT ON public.{NOTES} TO anon;
INSERT INTO public.{NOTES} (title) VALUES ('{MIGRATION_TITLE}');
"""
# The three exposures the security lint reports. gaps's REVOKE
# holds whatever default privileges the image grants.
LINT_PROBE_MIGRATION = """
CREATE TABLE public.open_t (id int PRIMARY KEY);
ALTER TABLE public.open_t DISABLE ROW LEVEL SECURITY;
GRANT SELECT, INSERT ON public.open_t TO anon;
CREATE TABLE public.partial_a (id int PRIMARY KEY);
ALTER TABLE public.partial_a ENABLE ROW LEVEL SECURITY;
GRANT SELECT ON public.partial_a TO anon, authenticated;
CREATE TABLE public.gaps (id int PRIMARY KEY);
ALTER TABLE public.gaps ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.gaps FROM anon, authenticated, PUBLIC;
"""
# The catalog lint's foreign-key check: an index serves a foreign key only
# when the key's columns lead it, in any order.
FK_INDEX_PROBE_MIGRATION = """
CREATE TABLE public.fk_parent (id int PRIMARY KEY);
CREATE TABLE public.fk_trailing (
  id int PRIMARY KEY,
  other int,
  parent_id int REFERENCES public.fk_parent (id)
);
CREATE INDEX ON public.fk_trailing (other, parent_id);
CREATE TABLE public.fk_leading (
  id int PRIMARY KEY,
  parent_id int REFERENCES public.fk_parent (id)
);
CREATE INDEX ON public.fk_leading (parent_id, id);
CREATE TABLE public.fk_pair_parent (a int, b int, PRIMARY KEY (a, b));
CREATE TABLE public.fk_pair (
  id int PRIMARY KEY,
  a int,
  b int,
  FOREIGN KEY (a, b) REFERENCES public.fk_pair_parent (a, b)
);
CREATE INDEX ON public.fk_pair (b, a);
CREATE TABLE public.fk_include (
  id int PRIMARY KEY,
  a int,
  b int,
  FOREIGN KEY (a, b) REFERENCES public.fk_pair_parent (a, b)
);
CREATE INDEX ON public.fk_include (a) INCLUDE (b);
"""
SEED_SQL = f"INSERT INTO public.{NOTES} (title) VALUES ('{SEED_TITLE}');\n"


@pytest.fixture(scope='module')
def stack():
    require_prerequisites()
    project = LocalProject('lifecycle')
    try:
        project.init_backend()
        # Authored before the stack is up, as a customer would: `local run`
        # applies pending migrations once the stack is healthy.
        project.write(
            f'migrations/20260101000000_{NOTES}.sql', NOTES_MIGRATION
        )
        project.write('seed.sql', SEED_SQL)
        project.run_result = project.run_backend()
        assert (
            project.wait_healthy()
        ), f'local gateway at {project.endpoint} never became healthy'
        yield project
    finally:
        project.destroy()


def titles(stack):
    return sorted(
        row['title']
        for row in stack.query(f'SELECT title FROM public.{NOTES}')
    )


def status_data(stack):
    return stack.cli_ok('status', '--output', 'json').last_json()['data']


def test_run_records_the_endpoint_it_serves_on(stack):
    local = stack.local
    assert local['endpoint'] == f'http://localhost:{local["port"]}'
    assert local['port'] >= 3000
    assert http_get(f'{stack.endpoint}/health')[0] == 200
    # The gateway answers /health before the auth server is up.
    assert http_get(f'{stack.endpoint}/auth/health')[0] == 200


def test_run_records_the_local_console_and_it_answers(stack):
    local = stack.local
    assert local['gui_url'] == f'http://localhost:{local["gui_port"]}'
    # `local run` publishes the console on loopback and hands the image the
    # address to listen on; without it the stack is healthy but this port is dead.
    status, body = http_get(f'{local["gui_url"]}/')
    assert status == 200
    # The console's page, not the gateway's: its own port, serving HTML.
    assert local['gui_port'] != local['port']
    assert '<html' in body.lower(), body[:200]


def test_run_reports_the_mail_catcher_and_it_answers(stack):
    data = stack.run_result.last_json()['data']
    mail = data.get('mailpit_ui')
    assert mail, f'no mailpit_ui in the run output: {data}'
    assert mail.startswith('http://localhost:'), mail
    assert http_get(f'{mail}/')[0] == 200
    status, body = http_get(f'{mail}/api/v1/messages')
    assert status == 200, body
    assert 'messages' in json.loads(body)


def test_status_reports_a_running_healthy_stack(stack):
    data = status_data(stack)
    assert data['local'] == 'running'
    assert data['endpoint'] == stack.endpoint
    assert isinstance(data['services'], dict)
    assert all(
        label == 'healthy' for label in data['services'].values()
    ), data['services']


def test_run_applied_the_pending_migration(stack):
    assert '20260101000000_notes' in stack.migration_ledger()
    assert stack.wait_for_table(NOTES)
    status, body = stack.rest(f'{NOTES}?select=title')
    assert status == 200, body
    assert [row['title'] for row in json.loads(body)] == [MIGRATION_TITLE]


def test_migration_apply_with_nothing_pending_is_a_no_op(stack):
    stack.cli_ok('migration', 'apply')
    assert titles(stack) == [MIGRATION_TITLE]


def test_migration_apply_warns_with_the_security_lint(stack):
    stack.write(
        'migrations/20260101000001_lint_probe.sql', LINT_PROBE_MIGRATION
    )
    result = stack.cli_ok('migration', 'apply', '--output', 'json').last_json()
    assert result['data']['applied'] == 1, result
    warnings = result.get('warnings', [])
    for prefix in (
        'error rls_disabled_in_public public.open_t: ',
        'warning rls_enabled_no_policy public.partial_a: ',
        'warning no_api_grant public.gaps: ',
    ):
        assert any(w.startswith(prefix) for w in warnings), (prefix, warnings)
    # The notes table has RLS, a read policy and a grant: nothing to report.
    assert not any('public.notes' in w for w in warnings), warnings


def test_db_lint_reports_no_policy_and_no_grant_tables(stack):
    rows = json.loads(stack.cli_ok('db', 'lint', '--output', 'json').stdout)
    found = {(row['object'], row['lint'], row['level']) for row in rows}
    assert ('partial_a', 'rls_enabled_no_policy', 'warning') in found, rows
    assert ('gaps', 'no_api_grant', 'warning') in found, rows


def test_db_lint_reports_a_foreign_key_its_indexes_do_not_lead_with(stack):
    stack.write(
        'migrations/20260101000002_fk_index_probe.sql',
        FK_INDEX_PROBE_MIGRATION,
    )
    stack.cli_ok('migration', 'apply')
    rows = json.loads(stack.cli_ok('db', 'lint', '--output', 'json').stdout)
    unindexed = {
        row['object']
        for row in rows
        if row['lint'] == 'unindexed_foreign_keys'
    }
    # Only in the second position of its index, or only an INCLUDE column of
    # it: no index serves the key.
    assert 'fk_trailing_parent_id_fkey' in unindexed, rows
    assert 'fk_include_a_b_fkey' in unindexed, rows
    # Leading an index, alone or as a pair in either order: served.
    assert 'fk_leading_parent_id_fkey' not in unindexed, rows
    assert 'fk_pair_a_b_fkey' not in unindexed, rows


def test_db_query_reads_and_writes_the_local_database(stack):
    stack.query(
        f"INSERT INTO public.{NOTES} (title) VALUES ('{RUNTIME_TITLE}')"
    )
    assert titles(stack) == sorted([MIGRATION_TITLE, RUNTIME_TITLE])


def test_reset_without_yes_refuses_and_keeps_the_data(stack):
    result = stack.cli('reset', '--output', 'json')
    # Off a terminal there is nobody to ask: a parameter error, exit 252.
    assert result.rc == 252, result.describe()
    body = result.last_json()
    assert body['ok'] is False
    assert body['error']['kind'] == 'confirmation_required'
    assert '--yes' in body['error']['resolution']
    assert RUNTIME_TITLE in titles(stack)


def test_reset_seed_replays_migrations_and_seed_only(stack):
    result = stack.cli_ok(
        'reset',
        '--yes',
        '--seed',
        '--output',
        'json',
        timeout=STACK_TIMEOUT_SECS,
    )
    assert result.last_json()['data']['seeded'] is True
    # The runtime row is gone and the migration's row was inserted once.
    assert titles(stack) == sorted([MIGRATION_TITLE, SEED_TITLE])
    assert stack.wait_for_table(NOTES)


def ports(stack):
    local = stack.local
    return local['port'], local['db_port'], local['gui_port']


def test_stop_keeps_the_data_and_run_brings_it_back(stack):
    endpoint = stack.endpoint
    container = stack.container
    before = ports(stack)
    stack.cli_ok('stop')
    assert container_state(container) == (
        None if stop_removes_the_container() else 'exited'
    )
    assert volume_exists(stack.data_volume)
    assert status_data(stack)['local'] == 'exited'
    assert stack.cli_ok('logs', '--tail', '5').stdout.strip()
    assert http_get(f'{endpoint}/health')[0] != 200

    # At once, as a script does: a frontend's .env.local names these ports.
    stack.run_backend()
    assert stack.wait_healthy()
    assert ports(stack) == before
    assert stack.endpoint == endpoint
    assert status_data(stack)['local'] == 'running'
    assert titles(stack) == sorted([MIGRATION_TITLE, SEED_TITLE])


def test_destroy_without_yes_lists_and_removes_nothing(stack):
    result = stack.cli('destroy', '--output', 'json')
    assert result.rc == 252, result.describe()
    body = result.last_json()
    assert body['ok'] is False
    assert body['error']['kind'] == 'confirmation_required'
    assert body['data']['changes'], body
    assert container_state(stack.container) == 'running'
    assert volume_exists(stack.data_volume)


def test_destroy_yes_removes_the_container_and_its_data(stack):
    container = stack.container
    volume = stack.data_volume
    endpoint = stack.endpoint
    stack.cli_ok('destroy', '--yes')
    assert container_state(container) is None
    assert not volume_exists(volume)
    assert status_data(stack)['local'] == 'not running'
    assert http_get(f'{endpoint}/health')[0] != 200
