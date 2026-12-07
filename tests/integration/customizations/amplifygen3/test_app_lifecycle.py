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
"""End-to-end tests for ``aws amplifygen3 app`` (app CRUD).

Creates a uniquely named app using a local asset source (no ``--git``),
reads it back via ``get`` and ``list``, then deletes it. Marked
``baseline`` and gated by the package conftest
(``AMPLIFYGEN3_BASELINE_TESTS=1``, which the release pipeline sets, or
``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials (including IAM, since
create provisions roles). No git fixture is needed for the local path --
git-source create is tracked as a follow-up.

Unlike the other suites this does not use the shared app: exercising
``create``/``delete`` is the whole point, so it provisions and tears down
its own app via the shared ``create_app`` / ``delete_app`` helpers.
"""

import json

import pytest

from awscli.customizations.amplifygen3.exit_codes import SERVICE_NOT_FOUND_RC
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    create_app,
    delete_app,
    delete_app_checked,
    dig,
    random_name,
    service_env,
)


@pytest.mark.baseline
class TestAppLifecycle(unittest.TestCase):
    """Full create -> get -> list -> delete lifecycle for an app."""

    def setUp(self):
        self.env = service_env()
        self.app_name = random_name('amplifygen3-app')

    def _create_app(self):
        """Create the test app and register its teardown.

        Registered here rather than in ``setUp`` so tests that never create
        an app skip the delete -- but BEFORE the create, not after.
        ``app create`` registers the app and only then writes the config and
        installs the framework adapter, so a late failure exits non-zero with
        the app already live. Deleting an app that was never created exits 0.
        """
        self.addCleanup(delete_app_checked, self.env, self.app_name)
        p = create_app(self.env, self.app_name)
        self.assertEqual(p.rc, 0, p.stderr)

    def _get_app(self):
        """``app get`` for the test app, parsed."""
        p = aws(
            f'amplifygen3 app get --app {self.app_name} --output json',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return json.loads(p.stdout)

    def test_app_create_get_list_delete(self):
        # create -- local asset source, no git repo required
        self._create_app()

        # On the field, not a substring: a substring match cannot tell
        # which key carries the name.
        self.assertEqual(dig(self._get_app(), 'App', 'AppName'), self.app_name)

        # list -- the created app appears among all apps
        p = aws('amplifygen3 app list --output json', env_vars=self.env)
        self.assertEqual(p.rc, 0, p.stderr)
        listed = [a.get('AppName') for a in json.loads(p.stdout)['apps']]
        self.assertIn(self.app_name, listed)

        # delete -- succeeds with headless confirmation
        p = delete_app(self.env, self.app_name)
        self.assertEqual(p.rc, 0, p.stderr)

        # get after delete -- app is gone, reported as not-found (249) rather
        # than a generic failure, which is what a script branches on.
        p = aws(
            f'amplifygen3 app get --app {self.app_name} --output json',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)

    def test_delete_of_an_absent_app_is_idempotent(self):
        """Deleting an app that never existed succeeds and deletes nothing.

        Deliberate and documented (``app/delete.py``): the 404 surfaces as
        ``AmplifyResourceNotFoundError``, which the command catches to exit 0
        via its "nothing to do" path rather than reporting 249. Re-running a
        delete is the normal case this protects -- cleanup code should not have
        to distinguish "already gone" from a failure.

        Read from the output, not the exit code: 0 alone cannot tell a no-op
        from a real deletion, which reports ``deleted: True``. (``False`` is
        also what a declined confirmation reports, but ``--yes`` rules that
        out here.)
        """
        absent = random_name('amplifygen3-absent')
        p = aws(
            f'amplifygen3 app delete --app {absent} --yes --output json',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        body = json.loads(p.stdout)
        self.assertIs(body['deleted'], False)
        self.assertEqual(body['AppName'], absent)

    def test_edit_updates_a_build_setting(self):
        self._create_app()

        p = aws(
            f'amplifygen3 app edit --app {self.app_name} '
            # Single quotes: aws() turns them into double quotes on Windows.
            "--build-command 'npm run build:ci'",
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # get reflects the edit, so the write reached the service and
        # was not just echoed back by edit's own summary.
        body = self._get_app()
        self.assertEqual(
            dig(body, 'App', 'Web', 'BuildConfig', 'BuildCommand'),
            'npm run build:ci',
            json.dumps(body),
        )

    def test_edit_updates_the_root_directory(self):
        """``--root-dir`` lands on ``BuildConfig``, not on the git source.

        Its own case because the path is easy to get wrong:
        ``RootDirectory`` is declared by ``AppUpdateBuildConfigRequest``, not
        the git shapes (``api.update_app``). Sent under the git member it
        fails validation outright; read back from ``GitSource`` it rendered
        "(not set)". Both are silent, so only a write-then-read catches it.
        """
        self._create_app()

        p = aws(
            f'amplifygen3 app edit --app {self.app_name} '
            f'--root-dir packages/web',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        body = self._get_app()
        self.assertEqual(
            dig(body, 'App', 'Web', 'BuildConfig', 'RootDirectory'),
            'packages/web',
            json.dumps(body),
        )
