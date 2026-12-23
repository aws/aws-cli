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
"""End-to-end tests for what ``app create`` writes to ``amplify.jsonc``.

The config file is the handoff between ``create`` and ``deploy``: ``deploy``
reads the app name and build settings back out of it. Nothing asserted its
contents, so a change to the written shape would have broken that handoff
silently.

Covered here: the shape of a freshly written file, updating an existing file in
place (including whether user-added keys survive), ``--config`` for a
non-default path, and ``--filter`` for a monorepo subdirectory.

**Cost note.** Every test runs a real ``app create``, provisioning two IAM
roles per app, and the known ``app delete`` role-cleanup bug leaves them
behind. A reason to keep this file small, not to work around it in fixtures.

Marked ``baseline`` and gated by the package conftest
(``AMPLIFYGEN3_BASELINE_TESTS=1``, which the release pipeline sets, or
``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials (including IAM).
"""

import json
import os
import shutil
import tempfile

import pytest

from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    delete_app_checked,
    dig,
    random_name,
    service_env,
)

DEFAULT_CONFIG_NAME = 'amplify.jsonc'


@pytest.mark.baseline
class TestCreateConfigFile(unittest.TestCase):
    """``app create`` and the ``amplify.jsonc`` it leaves behind."""

    def setUp(self):
        self.svc_env = service_env()
        self.app_name = random_name('amplifygen3-cfg')
        self.addCleanup(delete_app_checked, self.svc_env, self.app_name)

        # ``create`` resolves its source from the working directory and writes
        # the config there, so each test gets a throwaway directory.
        self.prev_cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp()
        os.chdir(self.tmp)
        self.addCleanup(self._restore_cwd)

    def _restore_cwd(self):
        os.chdir(self.prev_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _read_config(self, path=DEFAULT_CONFIG_NAME):
        with open(os.path.join(self.tmp, path)) as f:
            return json.loads(f.read())

    def test_create_writes_the_expected_shape(self):
        p = aws(
            f'amplifygen3 app create --name {self.app_name}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        config = self._read_config()
        # ``name`` is what ``deploy`` reads back to find the app.
        self.assertEqual(config['name'], self.app_name)
        # Compared whole because the emptiness is the point: a seeded
        # ``integrations`` array would imply the local file is the source of
        # truth for integrations, which it is not.
        self.assertEqual(config['env'], {'preview': {}, 'production': {}})

    def test_create_into_an_existing_config_preserves_unrelated_keys(self):
        """Re-writing an existing config updates it rather than replacing it.

        A user's own keys must survive, otherwise running ``create`` again in a
        checkout would quietly discard hand-written settings.
        """
        with open(os.path.join(self.tmp, DEFAULT_CONFIG_NAME), 'w') as f:
            json.dump({'name': 'placeholder', 'customKey': 'keep-me'}, f)

        p = aws(
            f'amplifygen3 app create --name {self.app_name}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        config = self._read_config()
        self.assertEqual(config['customKey'], 'keep-me')
        self.assertEqual(config['name'], self.app_name)
        # Reporting "created" here would imply the previous contents were
        # replaced. Matched with its label, not as a bare word.
        self.assertIn('Configuration file updated', p.stdout)

    def test_create_strips_comments_from_an_existing_config_and_says_so(self):
        """Comments and trailing commas are accepted, dropped, and announced.

        Comments are why the file is ``.jsonc``, and trailing commas come
        free with the formatters that produce these files. The CLI accepts
        both, cannot preserve them through a rewrite, and warns before
        dropping them. Written as raw text because strict JSON cannot express
        either.
        """
        path = os.path.join(self.tmp, DEFAULT_CONFIG_NAME)
        with open(path, 'w') as f:
            # A line comment, a block comment, and a trailing comma.
            f.write(
                '{\n'
                '  // the app this checkout deploys to\n'
                '  "name": "placeholder",\n'
                '  /* kept by hand */\n'
                '  "customKey": "keep-me",\n'
                '}\n'
            )

        p = aws(
            f'amplifygen3 app create --name {self.app_name}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # The file parsed despite the comments and the trailing comma, so the
        # user's key survived and the name was updated.
        config = self._read_config()
        self.assertEqual(config['customKey'], 'keep-me')
        self.assertEqual(config['name'], self.app_name)

        # The loss is announced rather than silent.
        self.assertIn('contains comments that will be removed', p.stdout)

    def test_create_honors_a_custom_config_path(self):
        p = aws(
            f'amplifygen3 app create --name {self.app_name} '
            f'--config custom-name.jsonc',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        config = self._read_config('custom-name.jsonc')
        self.assertEqual(config['name'], self.app_name)
        # The default path must not also be written.
        self.assertFalse(
            os.path.exists(os.path.join(self.tmp, DEFAULT_CONFIG_NAME)),
            'default amplify.jsonc should not be created alongside --config',
        )

    def test_create_with_filter_records_the_subdirectory_as_app_root(self):
        """``--filter`` targets a monorepo subdirectory.

        The subdirectory becomes the app's root, so later deploys build inside
        it while the package manager still walks up to the workspace root. The
        stored value is what proves it: ``RootDirectory`` lives under
        ``App.Web.BuildConfig`` in the ``app get`` response.
        """
        subdir = os.path.join('apps', 'www')
        os.makedirs(os.path.join(self.tmp, subdir))
        with open(os.path.join(self.tmp, subdir, 'package.json'), 'w') as f:
            json.dump({'name': 'www', 'version': '0.0.0'}, f)

        p = aws(
            f'amplifygen3 app create --name {self.app_name} --filter {subdir}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        got = aws(
            f'amplifygen3 app get --app {self.app_name} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(got.rc, 0, got.stderr)
        body = json.loads(got.stdout)
        # Stored with forward slashes, a path in the uploaded archive,
        # whatever separator --filter was given.
        self.assertEqual(
            dig(body, 'App', 'Web', 'BuildConfig', 'RootDirectory'),
            'apps/www',
            got.stdout,
        )

        # The config is written inside the filtered directory, not at the root.
        self.assertTrue(
            os.path.exists(
                os.path.join(self.tmp, subdir, DEFAULT_CONFIG_NAME)
            ),
            'expected amplify.jsonc inside the filtered subdirectory',
        )

        # The other half of the create -> deploy handoff, under `deploy`.
        # Here rather than the shape test: this case has a package.json for
        # framework detection to read.
        config = self._read_config(os.path.join(subdir, DEFAULT_CONFIG_NAME))
        self.assertEqual(config['name'], self.app_name)
        self.assertIsInstance(config.get('deploy'), dict, json.dumps(config))
