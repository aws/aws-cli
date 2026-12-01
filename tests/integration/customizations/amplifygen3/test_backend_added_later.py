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
"""End-to-end tests for adding a backend to a serving frontend app, and for
a prebuilt deploy on an app with a backend.

One static site per module, created and deleted with it. The module's
fixture walks the whole flow once, recording each step, and the tests
check what it recorded, so they pass in any order:

1. ``deploy`` builds the frontend-only site in Amplify, creating the app.
2. ``app edit --backend add`` gives the serving app a backend.
3. ``local init --type fullstack`` adds the backend block to
   ``amplify.jsonc``, and a migration is added.
4. ``deploy`` builds the site again; the deployment runs against the new
   backend and applies the migration.
5. ``deploy --prebuilt`` uploads output built locally, with a second
   migration next to the config, which the deployment applies.

The table the migrations make is readable by the publishable key on
purpose: its rows are test markers.

Marked ``end_to_end`` and ``pro_plan`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1`` and ``AMPLIFYGEN3_PRO_TESTS=1``); requires
credentials (including IAM, since the first deploy creates the app and its
roles).
"""

import os
import re
import shutil
import tempfile

import pytest

from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    BACKEND_READY,
    backend_status,
    delete_app_checked,
    deploy_backend_app,
    dig,
    http_request,
    in_directory,
    json_or_none,
    poll_until,
    random_name,
    service_env,
    wait_for_backend_status,
    write_file,
)

ENVIRONMENT = 'preview'
SOURCE_UPLOAD_BRANCH = 'source-upload'
TABLE = 'e2e_grow'
FIRST_MIGRATION = '20261119000001_first'
SECOND_MIGRATION = '20261119000002_second'
FIRST_SQL = f"""CREATE TABLE public.{TABLE} (
  id BIGSERIAL PRIMARY KEY,
  note TEXT NOT NULL
);
ALTER TABLE public.{TABLE} ENABLE ROW LEVEL SECURITY;
CREATE POLICY {TABLE}_read ON public.{TABLE} FOR SELECT USING (true);
GRANT SELECT ON public.{TABLE} TO anon;
INSERT INTO public.{TABLE} (note) VALUES ('first');
"""
SECOND_SQL = f"INSERT INTO public.{TABLE} (note) VALUES ('second');\n"
# A static site Amplify builds by copying index.html into dist/, the output
# directory ``local init`` records.
PACKAGE_JSON = (
    '{"name": "amplifygen3-e2e-site", "version": "0.0.0", "private": true,'
    ' "scripts": {"build": "mkdir -p dist && cp index.html dist/"}}\n'
)
PREBUILT_DIR = 'dist'
PAGE_WAIT_SECS = 120


def page(version):
    return f'<h1 id="version">{version}</h1>\n'


def site_url(deploy):
    return dig(json_or_none(deploy), 'Readiness', 'Site', 'Url')


def run_in(root, env, command):
    with in_directory(root):
        return aws(f'amplifygen3 {command}', env_vars=env)


@pytest.fixture(scope='module')
def grown_app():
    """Run the flow in the module docstring once; return what each step
    reported, keyed by step."""
    env = service_env()
    name = random_name('amplifygen3-e2e-grow')
    root = tempfile.mkdtemp(prefix=f'{name}-')
    steps = {'name': name}
    try:
        write_file(root, 'package.json', PACKAGE_JSON)
        write_file(root, 'index.html', page('site-v1'))
        steps['init'] = run_in(root, env, f'local init --app {name}')
        steps['frontend_deploy'] = deploy_backend_app(
            env,
            root,
            name,
            environment=ENVIRONMENT,
        )
        if steps['frontend_deploy'].rc != 0:
            pytest.skip(
                'could not deploy the frontend app: '
                f"{steps['frontend_deploy'].stderr}"
            )
        steps['backend_before'] = backend_status(env, name)

        steps['add_backend'] = run_in(
            root,
            env,
            f'app edit --app {name} --backend add',
        )
        steps['backend_after'] = wait_for_backend_status(
            env,
            (BACKEND_READY,),
            name,
        )
        steps['fullstack_init'] = run_in(
            root,
            env,
            f'local init --type fullstack --app {name} --skip-install',
        )
        with open(os.path.join(root, 'amplify.jsonc')) as f:
            steps['config'] = f.read()
        write_file(root, f'migrations/{FIRST_MIGRATION}.sql', FIRST_SQL)
        write_file(root, 'index.html', page('site-v2'))
        steps['backend_deploy'] = deploy_backend_app(
            env,
            root,
            name,
            environment=ENVIRONMENT,
        )
        steps['applied_after_backend_deploy'] = applied_migrations(env, name)

        write_file(root, f'migrations/{SECOND_MIGRATION}.sql', SECOND_SQL)
        write_file(root, f'{PREBUILT_DIR}/index.html', page('site-v3'))
        steps['prebuilt_deploy'] = deploy_backend_app(
            env,
            root,
            name,
            environment=ENVIRONMENT,
            extra=f'--prebuilt {PREBUILT_DIR}',
        )
        yield steps
    finally:
        # Deletes every environment's backend with the app.
        delete_app_checked(env, name)
        shutil.rmtree(root, ignore_errors=True)


def applied_migrations(env, name):
    p = aws(
        f'amplifygen3 migration list --app {name} --env {ENVIRONMENT} '
        '--output json',
        env_vars=env,
    )
    return (json_or_none(p) or {}) if p.rc == 0 else {'error': p.stderr}


@pytest.fixture(scope='class')
def use_grown_app(request, grown_app):
    request.cls.steps = grown_app


@pytest.mark.end_to_end
@pytest.mark.pro_plan
@pytest.mark.usefixtures('use_grown_app')
class TestAddABackendToAServingApp(unittest.TestCase):
    """A frontend-only app that is already serving gets a backend."""

    def test_the_app_starts_frontend_only_and_serving(self):
        deploy = self.steps['frontend_deploy']
        self.assertEqual(deploy.rc, 0, deploy.stderr)
        self.assertEqual(
            dig(json_or_none(deploy), 'Readiness', 'Site', 'Status'),
            'SERVING',
        )
        self.assertIsNone(self.steps['backend_before'])

    def test_app_edit_adds_a_backend(self):
        edit = self.steps['add_backend']
        self.assertEqual(edit.rc, 0, edit.stderr)
        self.assertIn('backend: added', edit.stdout)
        self.assertEqual(self.steps['backend_after'], BACKEND_READY)

    def test_local_init_adds_the_backend_block(self):
        init = self.steps['fullstack_init']
        self.assertEqual(init.rc, 0, init.stderr)
        # Uncommented: frontend-only init leaves the block commented out.
        self.assertRegex(self.steps['config'], r'(?m)^\s*"backend"\s*:')

    def test_the_next_deploy_runs_against_the_new_backend(self):
        deploy = self.steps['backend_deploy']
        self.assertEqual(deploy.rc, 0, deploy.stderr)
        deployment = json_or_none(deploy) or {}
        self.assertEqual(
            dig(deployment, 'Branch', 'BranchName'),
            SOURCE_UPLOAD_BRANCH,
        )
        self.assertEqual(
            dig(deployment, 'Readiness', 'Backend', 'Status'),
            BACKEND_READY,
        )
        self.assertEqual(
            dig(deployment, 'Readiness', 'Site', 'Status'),
            'SERVING',
        )
        self.assertEqual(
            self.steps['applied_after_backend_deploy'].get('applied'),
            [FIRST_MIGRATION],
        )


@pytest.mark.end_to_end
@pytest.mark.pro_plan
@pytest.mark.usefixtures('use_grown_app')
class TestPrebuiltDeployOnABackendApp(unittest.TestCase):
    """``deploy --prebuilt`` on an app with a backend applies the
    migrations next to the config and serves the uploaded output."""

    def setUp(self):
        self.env = service_env()
        self.name = self.steps['name']
        self.deploy = self.steps['prebuilt_deploy']
        self.assertEqual(self.deploy.rc, 0, self.deploy.stderr)
        self.deployment = json_or_none(self.deploy) or {}

    def test_the_deployment_is_a_prebuilt_artifact(self):
        self.assertEqual(
            dig(
                self.deployment,
                'SourceConfig',
                'ManualUploadSource',
                'SourceType',
            ),
            'PREBUILT_ARTIFACT',
        )
        self.assertEqual(
            dig(self.deployment, 'Branch', 'BranchName'),
            SOURCE_UPLOAD_BRANCH,
        )

    def test_it_applies_the_migrations_next_to_the_config(self):
        listing = applied_migrations(self.env, self.name)
        self.assertEqual(
            listing.get('applied'),
            [FIRST_MIGRATION, SECOND_MIGRATION],
            listing,
        )
        self.assertEqual(listing.get('pending'), [])

    def test_the_site_serves_the_uploaded_output(self):
        site = site_url(self.deploy)
        status, _, body = poll_until(
            lambda: http_request(site),
            lambda response: 'site-v3' in response[2],
            PAGE_WAIT_SECS,
        )
        self.assertEqual(status, 200)
        self.assertIn('site-v3', body)

    def test_the_backend_holds_both_migrations_rows(self):
        p = aws(
            f'amplifygen3 backend info --app {self.name} '
            f'--env {ENVIRONMENT} --output json',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        info = json_or_none(p) or {}
        status, _, body = http_request(
            f"{info.get('BackendUrl')}/rest/{TABLE}?select=note",
            headers={'apikey': info.get('PublishableKey', '')},
        )
        self.assertEqual(status, 200, body)
        notes = sorted(re.findall(r'"note"\s*:\s*"([^"]*)"', body))
        self.assertEqual(notes, ['first', 'second'])


if __name__ == '__main__':
    unittest.main()
