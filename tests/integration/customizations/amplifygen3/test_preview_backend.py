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
"""End-to-end tests for a backend deployed to preview from a source upload.

One app per module, with a backend, created by its first ``deploy`` to
preview and deleted afterwards. Its Next.js site has two pages that read a
table through the backend's data API with the publishable key: one at
build time (``getStaticProps``) and one per request
(``getServerSideProps``). The tests check that:

* the build and the server-side render both reach the backend and show
  the table's rows;
* a browser on the site's origin may call the backend: a CORS preflight
  and a request from that origin are both allowed;
* a second deploy that adds a migration applies it on the
  ``source-upload`` branch, and the pages then show the new row.

The classes share the app, and the migration class's redeploy adds a row,
so the reachability checks look for the first row among whatever the page
shows rather than for it alone. Either class passes run on its own or in
either order.

The table is readable by the publishable key on purpose: its rows are test
markers, and the pages that show them are public.

Marked ``end_to_end`` and ``pro_plan`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1`` and ``AMPLIFYGEN3_PRO_TESTS=1``); requires
credentials (including IAM, since the first deploy creates the app and its
roles).
"""

import shutil
import tempfile
from collections import namedtuple

import pytest

from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    delete_app_checked,
    deploy_backend_app,
    dig,
    http_request,
    json_or_none,
    poll_until,
    random_name,
    service_env,
    write_file,
    write_fullstack_project,
)

ENVIRONMENT = 'preview'
# A source-upload deploy to an environment other than production runs
# against this branch.
SOURCE_UPLOAD_BRANCH = 'source-upload'
TABLE = 'e2e_net'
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

# Reads the table through the data API with the variables Amplify injects
# into the build and the runtime alike, and reduces the result to a short
# marker: the notes, sorted and joined, or why there are none.
NOTES_JS = """export async function readNotes() {
  const url = process.env.AMPLIFY_BACKEND_URL
  const key = process.env.AMPLIFY_BACKEND_PUBLISHABLE_KEY
  if (!url || !key) return 'missing-env'
  try {
    const res = await fetch(`${url}/rest/__TABLE__?select=note`, {
      headers: { apikey: key },
    })
    if (!res.ok) return `http-${res.status}`
    const rows = await res.json()
    return rows.map((row) => row.note).sort().join(',')
  } catch (e) {
    return `error-${e.name}`
  }
}
""".replace('__TABLE__', TABLE)
PAGE_JS = """import { readNotes } from '../lib/notes'

export async function __FETCHER__() {
  return { props: { result: await readNotes() } }
}

export default function Check({ result }) {
  return <p id="result">{`__LABEL__:${result}`}</p>
}
"""
BUILD_PAGE = 'build-check'
SSR_PAGE = 'ssr-check'
BUILD_LABEL = 'build-to-backend'
SSR_LABEL = 'ssr-to-backend'
# A new site can take up to a minute to reach every edge location.
PAGE_WAIT_SECS = 120

PreviewApp = namedtuple('PreviewApp', 'name root deploy')


def page_js(fetcher, label):
    return PAGE_JS.replace('__FETCHER__', fetcher).replace('__LABEL__', label)


def page_marker(site, page, label):
    """The ``<label>:<notes>`` marker the page renders, or ``None``."""
    status, _, body = http_request(f'{site}/{page}')
    if status != 200:
        return None
    start = body.find(f'{label}:')
    if start < 0:
        return None
    return body[start : body.find('<', start)]


def notes_in(marker, label):
    """The set of notes a ``<label>:<notes>`` marker names; empty for a
    missing marker. A failure marker such as ``http-500`` comes back as a
    single entry, so it never contains a note."""
    if not marker:
        return set()
    return set(marker[len(label) + 1 :].split(','))


def wait_for_notes(site, page, label, accept):
    """Poll the page until ``accept(notes)``; return ``(notes, marker)``
    from the last read, so a failure can show what the page said."""
    marker = poll_until(
        lambda: page_marker(site, page, label),
        lambda found: accept(notes_in(found, label)),
        PAGE_WAIT_SECS,
    )
    return notes_in(marker, label), marker


def site_url(deploy):
    return dig(json_or_none(deploy), 'Readiness', 'Site', 'Url')


@pytest.fixture(scope='module')
def preview_app():
    """The module's app, created by its first deploy to preview."""
    env = service_env()
    name = random_name('amplifygen3-e2e-pv')
    root = tempfile.mkdtemp(prefix=f'{name}-')
    try:
        write_fullstack_project(env, root, name)
        write_file(root, 'lib/notes.js', NOTES_JS)
        write_file(
            root,
            f'pages/{BUILD_PAGE}.js',
            page_js('getStaticProps', BUILD_LABEL),
        )
        write_file(
            root,
            f'pages/{SSR_PAGE}.js',
            page_js('getServerSideProps', SSR_LABEL),
        )
        write_file(root, f'migrations/{FIRST_MIGRATION}.sql', FIRST_SQL)
        deploy = deploy_backend_app(env, root, name, environment=ENVIRONMENT)
        if deploy.rc != 0:
            pytest.skip(f'could not deploy the preview app: {deploy.stderr}')
        yield PreviewApp(name, root, deploy)
    finally:
        # Deletes every environment's backend with the app.
        delete_app_checked(env, name)
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope='class')
def use_preview_app(request, preview_app):
    request.cls.app = preview_app


@pytest.mark.end_to_end
@pytest.mark.pro_plan
@pytest.mark.usefixtures('use_preview_app')
class TestBackendReachability(unittest.TestCase):
    """The build, the server-side render and a browser reach the backend."""

    def setUp(self):
        self.env = service_env()
        self.site = site_url(self.app.deploy)
        self.assertTrue(self.site, 'the deploy reported no site URL')

    def test_the_first_deploy_runs_on_the_source_upload_branch(self):
        deployment = json_or_none(self.app.deploy) or {}
        self.assertEqual(dig(deployment, 'Status'), 'SUCCEEDED')
        self.assertEqual(
            dig(deployment, 'Branch', 'BranchName'),
            SOURCE_UPLOAD_BRANCH,
        )

    # Membership, not equality: whether TestMigrationChangeOnSourceUpload
    # has already added 'second' to the shared table depends on test order.
    def test_the_build_reads_the_backend(self):
        notes, marker = wait_for_notes(
            self.site,
            BUILD_PAGE,
            BUILD_LABEL,
            lambda n: 'first' in n,
        )
        self.assertIn('first', notes, marker)

    def test_server_side_rendering_reads_the_backend(self):
        notes, marker = wait_for_notes(
            self.site,
            SSR_PAGE,
            SSR_LABEL,
            lambda n: 'first' in n,
        )
        self.assertIn('first', notes, marker)

    def test_a_browser_on_the_site_may_call_the_backend(self):
        p = aws(
            f'amplifygen3 backend info --app {self.app.name} '
            f'--env {ENVIRONMENT} --output json',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        info = json_or_none(p) or {}
        url = f"{info.get('BackendUrl')}/rest/{TABLE}?select=note"
        status, headers, _ = http_request(
            url,
            method='OPTIONS',
            headers={
                'Origin': self.site,
                'Access-Control-Request-Method': 'GET',
                'Access-Control-Request-Headers': 'apikey',
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get('access-control-allow-origin'), self.site)
        self.assertIn('GET', headers.get('access-control-allow-methods', ''))
        self.assertIn(
            'apikey',
            headers.get('access-control-allow-headers', '').lower(),
        )
        status, headers, body = http_request(
            url,
            headers={
                'Origin': self.site,
                'apikey': info.get('PublishableKey', ''),
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(headers.get('access-control-allow-origin'), self.site)
        self.assertIn('"first"', body)


@pytest.fixture(scope='class')
def second_deploy(request, preview_app):
    """Add a migration and deploy again; store the Result as
    ``self.redeploy``."""
    write_file(
        preview_app.root,
        f'migrations/{SECOND_MIGRATION}.sql',
        SECOND_SQL,
    )
    request.cls.redeploy = deploy_backend_app(
        service_env(),
        preview_app.root,
        preview_app.name,
        environment=ENVIRONMENT,
    )


@pytest.mark.end_to_end
@pytest.mark.pro_plan
@pytest.mark.usefixtures('use_preview_app', 'second_deploy')
class TestMigrationChangeOnSourceUpload(unittest.TestCase):
    """A redeploy with a new migration applies it on ``source-upload``."""

    def setUp(self):
        self.env = service_env()
        self.assertEqual(self.redeploy.rc, 0, self.redeploy.stderr)

    def test_the_redeploy_runs_on_the_source_upload_branch(self):
        self.assertEqual(
            dig(json_or_none(self.redeploy), 'Branch', 'BranchName'),
            SOURCE_UPLOAD_BRANCH,
        )

    def test_migration_list_shows_both_applied_and_none_pending(self):
        p = aws(
            f'amplifygen3 migration list --app {self.app.name} '
            f'--env {ENVIRONMENT} --output json',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        listing = json_or_none(p) or {}
        self.assertEqual(
            listing.get('applied'),
            [FIRST_MIGRATION, SECOND_MIGRATION],
        )
        self.assertEqual(listing.get('pending'), [])

    def test_both_pages_show_the_new_row(self):
        site = site_url(self.redeploy)
        for page, label in ((BUILD_PAGE, BUILD_LABEL), (SSR_PAGE, SSR_LABEL)):
            with self.subTest(page=page):
                # Exact: this class's own redeploy is what added 'second',
                # so whatever ran before, the table now holds both rows.
                notes, marker = wait_for_notes(
                    site,
                    page,
                    label,
                    lambda n: n == {'first', 'second'},
                )
                self.assertEqual(notes, {'first', 'second'}, marker)


if __name__ == '__main__':
    unittest.main()
