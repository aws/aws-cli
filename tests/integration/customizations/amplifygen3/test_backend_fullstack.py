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
"""The fullstack path against a deployed backend: deploy, then the
migration, ``db``, ``backend`` and ``branch`` commands on its branch.

The CLI's copy of the Amplify Gen 3 hourly CLI canary, which keeps running
on the published CLI; these run the CLI under test. ``promote`` and
``rollback``, which the canary also drives, are covered by
``test_deployment_control.py``.

One long-lived app with a backend (``FULLSTACK_APP``, create-if-needed,
never deleted here) so the slow first backend provision happens once. Each
session scaffolds the project with ``local init --type fullstack`` and
deploys it: ``deploy`` creates the app the first time, and on later runs
redeploys the same frozen migration, which is a no-op for the database.
The tests then share that deployment and run in file order; the
``db``/``backend`` commands name the branch it ran against with
``--branch-arn``, since the env can hold more than one branch.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials and a ``psql`` on
PATH for ``db connect``.
"""

import json
import os
import secrets
import shutil
import tempfile
import time

import pytest

from tests.integration.customizations.amplifygen3.local_utils import (
    run_amplifygen3,
)
from tests.integration.customizations.amplifygen3.service_utils import (
    write_minimal_nextjs_app,
)

pytestmark = pytest.mark.end_to_end

FULLSTACK_APP = 'amplifygen3-e2e-fullstack'
FULLSTACK_ENV = 'preview'
# `deploy` waits for the backend, the build and the deployment; a first
# deploy provisions the backend (~20 min).
DEPLOY_TIMEOUT_SECS = 45 * 60

# Frozen: the reused backend's ledger pins each applied migration's
# checksum, so editing this SQL wedges every later deploy. Evolve the schema
# by ADDING a migration.
MIGRATION_ID = '20261116000000_e2e_fullstack'
MIGRATION_SQL = """create table if not exists e2e_t (
  id integer primary key,
  note text not null
);
"""
# Idempotent, so the table stays at SEED_ROWS however often it runs.
SEED_SQL = """insert into e2e_t (id, note) values (1, 'e2e'), (2, 'e2e')
  on conflict (id) do nothing;
"""
SEED_ROWS = 2
USER_EMAIL_PREFIX = 'amplifygen3-e2e-user+'


class Deployed:
    """The session's deployment and the project it was deployed from."""

    def __init__(self, project_dir, deploy_output, deployment, branch_arn):
        self.dir = project_dir
        self.deploy_output = deploy_output
        self.deployment = deployment
        self.deployment_id = deployment.get('DeploymentId')
        self.branch_arn = branch_arn
        self.branch_name = (deployment.get('Branch') or {}).get(
            'BranchName'
        ) or branch_arn.rsplit('/', 1)[-1]

    def cli(self, *args, branch=False, cwd=None, **kwargs):
        """``aws amplifygen3 <args> --app --env [--branch-arn]``."""
        target = ['--app', FULLSTACK_APP, '--env', FULLSTACK_ENV]
        if branch:
            target += ['--branch-arn', self.branch_arn]
        return run_amplifygen3(cwd or self.dir, list(args) + target, **kwargs)

    def cli_ok(self, *args, **kwargs):
        result = self.cli(*args, **kwargs)
        assert result.rc == 0, f'{" ".join(args)} failed\n{result.describe()}'
        return result

    def json(self, *args, **kwargs):
        """The JSON document a command printed with ``--output json``."""
        return document(self.cli_ok(*args, '--output', 'json', **kwargs))


def document(result):
    """The JSON a command printed: its whole stdout (an indented document),
    else its last one-line JSON object (after progress lines)."""
    try:
        return json.loads(result.stdout)
    except ValueError:
        return result.last_json()


def scaffold(project_dir):
    write_minimal_nextjs_app(project_dir)
    # No client SDK install: the app imports none of it.
    result = run_amplifygen3(
        project_dir,
        [
            'local',
            'init',
            '--type',
            'fullstack',
            '--app',
            FULLSTACK_APP,
            '--skip-install',
        ],
    )
    assert result.rc == 0, f'local init failed\n{result.describe()}'
    for required in ('amplify.jsonc', 'migrations'):
        assert os.path.exists(
            os.path.join(project_dir, required)
        ), f'local init --type fullstack did not create {required}'
    with open(
        os.path.join(project_dir, 'migrations', f'{MIGRATION_ID}.sql'), 'w'
    ) as f:
        f.write(MIGRATION_SQL)
    with open(os.path.join(project_dir, 'seed.sql'), 'w') as f:
        f.write(SEED_SQL)


@pytest.fixture(scope='module')
def deployed():
    project_dir = tempfile.mkdtemp(prefix='amplifygen3-e2e-fullstack-')
    try:
        scaffold(project_dir)
        target = ['--app', FULLSTACK_APP, '--env', FULLSTACK_ENV]
        deploy = run_amplifygen3(
            project_dir,
            ['deploy'] + target + ['--output', 'json'],
            timeout=DEPLOY_TIMEOUT_SECS,
        )
        assert deploy.rc == 0, f'deploy failed\n{deploy.describe()}'
        got = run_amplifygen3(
            project_dir, ['deployment', 'get'] + target + ['--output', 'json']
        )
        assert got.rc == 0, f'deployment get failed\n{got.describe()}'
        deployment = document(got)
        branch_arn = (deployment.get('Branch') or {}).get('BranchArn')
        assert (
            branch_arn
        ), f'deployment get reports no Branch.BranchArn: {deployment}'
        yield Deployed(project_dir, document(deploy), deployment, branch_arn)
    finally:
        shutil.rmtree(project_dir, ignore_errors=True)


def json_rows(result):
    return json.loads(result.stdout)


def test_deploy_serves_the_site_and_the_backend(deployed):
    # deploy exits 0 whatever its readiness probes saw, so a deployment that
    # does not serve is only visible here.
    readiness = deployed.deploy_output.get('Readiness')
    assert readiness, f'deploy reported no Readiness: {deployed.deploy_output}'
    health = (readiness.get('Backend') or {}).get('Health') or {}
    assert health.get('Status') == 'SERVING', readiness
    assert (readiness.get('Site') or {}).get('Status') == 'SERVING', readiness


def test_deployment_get_reports_the_deployment_succeeded(deployed):
    assert deployed.deployment_id, deployed.deployment
    assert 'SUCCEEDED' in json.dumps(deployed.deployment), deployed.deployment
    assert (
        f'app/{FULLSTACK_APP}/environment/{FULLSTACK_ENV}/'
        in deployed.branch_arn
    )


def test_migration_list_applied_the_migration_and_none_pending(deployed):
    listed = deployed.json('migration', 'list')
    assert MIGRATION_ID in listed['applied'], listed
    assert listed['pending'] == [], listed


def test_db_token_mints_a_connection_token(deployed):
    conn = deployed.json('db', 'token', branch=True)
    for field in ('host', 'port', 'user', 'database', 'token'):
        assert conn.get(field), (field, sorted(conn))


def test_publishable_key_list_and_get(deployed):
    keys = deployed.json('backend', 'publishable-key', 'list', branch=True)[
        'ApiKeys'
    ]
    assert keys, 'the branch lists no publishable keys'
    # The CLI marks the key the live deployment injects; it cannot when the
    # deployment masks the value (Deployed null). A definite no-match fails.
    assert not all(k.get('Deployed') is False for k in keys), keys
    key = next((k for k in keys if k.get('Deployed') is True), None) or next(
        (k for k in keys if k.get('Status') == 'ACTIVE'), None
    )
    assert key and key.get('Status') == 'ACTIVE', keys
    got = deployed.json(
        'backend',
        'publishable-key',
        'get',
        '--id',
        key['ApiKeyId'],
        branch=True,
    )
    assert got['ApiKeyId'] == key['ApiKeyId']
    assert got['Status'] == 'ACTIVE'
    # A live credential: assert it is there, never print it.
    assert isinstance(got.get('ApiKey'), str) and got['ApiKey']


def test_backend_seed_applies_and_db_query_reads_it_back(deployed):
    seeded = deployed.json('backend', 'seed', branch=True)
    assert seeded['applied'] is True, seeded
    rows = json_rows(
        deployed.cli_ok(
            'db',
            'query',
            'select count(*)::int as n from e2e_t',
            '--output',
            'json',
            branch=True,
        )
    )
    assert int(rows[0]['n']) == SEED_ROWS, rows


def test_templates_scaffold_and_validate(deployed):
    # Local file operations, no --app: the CLI's copy of the server's email
    # template flow rules still accepts the templates it ships.
    scaffolded = run_amplifygen3(deployed.dir, ['templates', 'scaffold'])
    assert scaffolded.rc == 0, scaffolded.describe()
    validated = run_amplifygen3(
        deployed.dir, ['templates', 'validate', '--output', 'json']
    )
    assert validated.rc == 0, validated.describe()
    assert document(validated).get('Validated'), validated.stdout


def test_db_report_writes_every_diagnostic_as_csv(deployed):
    out = os.path.join(deployed.dir, 'report')
    deployed.cli_ok('db', 'report', '--output-dir', out, branch=True)
    files = {f for f in os.listdir(out) if f.endswith('.csv')}
    assert {'table-stats.csv', 'db-stats.csv'} <= files, files
    with open(os.path.join(out, 'table-stats.csv')) as f:
        assert 'e2e_t' in f.read()


def test_backend_gen_types_emits_the_tables_type(deployed):
    out = os.path.join(deployed.dir, 'database.types.ts')
    deployed.cli_ok('backend', 'gen-types', '--output-file', out, branch=True)
    with open(out) as f:
        assert 'e2e_t' in f.read()


def test_db_lint_finds_no_errors(deployed):
    deployed.cli_ok(
        'db', 'lint', '--fail-on', 'error', '--output', 'json', branch=True
    )


def test_db_connect_runs_a_piped_script(deployed):
    # `db connect` hands psql this process's stdio; a piped script makes it
    # run and exit.
    result = deployed.cli_ok(
        'db',
        'connect',
        branch=True,
        input="select 'e2e-' || 'connect' as marker;\n\\q\n",
    )
    assert 'e2e-connect' in result.stdout, result.describe()


def test_db_inspect_runs_a_diagnostic(deployed):
    rows = json_rows(
        deployed.cli_ok(
            'db', 'inspect', 'table-stats', '--output', 'json', branch=True
        )
    )
    assert isinstance(rows, list)


def test_branch_list_and_get_name_the_deployed_branch(deployed):
    branches = deployed.json('branch', 'list')['branches']
    names = [b.get('BranchName') for b in branches]
    assert deployed.branch_name in names, names
    got = deployed.json('branch', 'get', '--name', deployed.branch_name)
    assert got['BranchName'] == deployed.branch_name
    assert got['BranchArn'] == deployed.branch_arn
    assert (got.get('Backend') or {}).get(
        'Url'
    ), f'branch get {deployed.branch_name} has no Backend.Url'


def test_db_dump_writes_the_schema(deployed):
    out = os.path.join(deployed.dir, 'dump.sql')
    deployed.cli_ok('db', 'dump', '--output-file', out, branch=True)
    with open(out) as f:
        assert 'e2e_t' in f.read()


def test_backend_user_lifecycle(deployed):
    # A killed run leaves its user behind; delete those first.
    existing = deployed.json(
        'backend', 'user', 'list', '--email', USER_EMAIL_PREFIX, branch=True
    )['Items']
    for leftover in existing:
        if (leftover.get('Email') or '').startswith(USER_EMAIL_PREFIX):
            deployed.cli_ok(
                'backend',
                'user',
                'delete',
                '--id',
                leftover['Id'],
                '--yes',
                branch=True,
            )
    email = f'{USER_EMAIL_PREFIX}{int(time.time() * 1000)}@example.com'
    password = secrets.token_urlsafe(24) + 'Aa1!'
    # The password goes on stdin, never argv.
    created = deployed.json(
        'backend',
        'user',
        'create',
        '--email',
        email,
        '--email-verified',
        branch=True,
        input=f'{password}\n',
    )
    assert created['Email'] == email, created
    user_id = created['Id']
    assert user_id
    try:
        listed = deployed.json(
            'backend', 'user', 'list', '--email', email, branch=True
        )['Items']
        assert user_id in [u['Id'] for u in listed], listed
        got = deployed.json(
            'backend', 'user', 'get', '--id', user_id, branch=True
        )
        assert got['Email'] == email, got
        assert got['EmailVerified'] is True, got
        edited = deployed.json(
            'backend',
            'user',
            'edit',
            '--id',
            user_id,
            '--name',
            'e2e edited',
            branch=True,
        )
        assert edited['Name'] == 'e2e edited', edited
    finally:
        # Delete even when a check above failed.
        deleted = deployed.json(
            'backend', 'user', 'delete', '--id', user_id, '--yes', branch=True
        )
        assert deleted['deleted'] is True, deleted
    gone = deployed.cli(
        'backend',
        'user',
        'get',
        '--id',
        user_id,
        '--output',
        'json',
        branch=True,
    )
    assert gone.rc != 0, gone.describe()
