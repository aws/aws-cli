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
"""End-to-end tests that require a deployed app.

These share one deployed app (the ``shared_deployed_app`` fixture, created
and torn down once per session) so the slow deploy happens once per run.
Grouping every deploy-dependent test here keeps that single deploy
amortized.

Covers what one deployment provides: a deployment record
(``deployment list`` / ``get``), ``deploy --no-wait`` and its
``deployment create`` spelling, and build logs.

Other deploy-dependent groups live in their own files rather than here:
``test_cache.py`` (purge / revalidate against the active deployment) and
``test_deployment_control.py`` (promote / rollback / disable / abort, which
needs two deployments via the ``use_two_deployments`` fixture). Runtime and
access logs remain uncovered -- they need driven traffic.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials.
"""

import json
import os
import shutil
import subprocess
import tempfile

import pytest

from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.local_utils import (
    amplifygen3_command,
    local_env,
)
from tests.integration.customizations.amplifygen3.service_utils import (
    DEPLOYED_APP_ENV,
    service_env,
    write_minimal_nextjs_app,
)


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_deployed_app')
class TestDeployDependent(unittest.TestCase):
    """Read-side checks against a single shared deployed app."""

    def setUp(self):
        self.app = self.deployed_app_name
        self.env_name = DEPLOYED_APP_ENV
        self.svc_env = service_env()

    def _deployment_ids(self):
        p = aws(
            f'amplifygen3 deployment list --app {self.app} '
            f'--env {self.env_name} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return {
            d['DeploymentId']
            for d in json.loads(p.stdout).get('deployments', [])
        }

    def test_deployment_list_shows_a_deployment(self):
        p = aws(
            f'amplifygen3 deployment list --app {self.app} '
            f'--env {self.env_name} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        # Parse rather than checking stdout is non-empty: the fixture
        # guarantees a SUCCEEDED deployment, so assert one is actually listed
        # and carries the id the other tests depend on.
        deployments = json.loads(p.stdout).get('deployments', [])
        self.assertTrue(deployments, p.stdout)
        # Usable, not merely present: an empty value satisfies a
        # key-existence check but breaks every test that passes the id back
        # in. Shape per `validate_deployment_id`.
        self.assertRegex(
            deployments[0].get('DeploymentId', ''), r'^[a-z0-9]{10}$'
        )

    def test_deployment_get_returns_a_deployment(self):
        p = aws(
            f'amplifygen3 deployment get --app {self.app} '
            f'--env {self.env_name} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        # Without a content check this passed on any zero-exit response.
        body = json.loads(p.stdout)
        self.assertIn('DeploymentId', body)

    def test_deployment_get_by_id(self):
        # Pull a deployment id from the list, then fetch it explicitly.
        p = aws(
            f'amplifygen3 deployment list --app {self.app} '
            f'--env {self.env_name} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        deployments = json.loads(p.stdout).get('deployments', [])
        self.assertTrue(deployments, 'expected at least one deployment')
        deployment_id = deployments[0]['DeploymentId']

        p = aws(
            f'amplifygen3 deployment get --app {self.app} '
            f'--env {self.env_name} --id {deployment_id} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        # The response is for the id asked for -- a substring would also
        # pass for a deployment that merely referenced it.
        self.assertEqual(json.loads(p.stdout)['DeploymentId'], deployment_id)

    def test_deploy_no_wait_returns_without_polling(self):
        """``--no-wait`` creates the deployment and exits 0 immediately.

        SLOWEST TEST IN THE SUITE. ``deploy`` builds locally before uploading,
        so this runs a real framework install and build in a temp directory --
        minutes, not seconds -- and adds one deployment to the shared app each
        time it runs. It is here rather than in its own suite so it shares the
        deployed-app fixture.

        What distinguishes ``--no-wait`` is the *absence* of the polling
        phase: it returns 0 without waiting for a terminal status. So the
        assertion is a new deployment exists, not that it succeeded -- the
        fixture already covers the waiting path.
        """
        self._assert_no_wait_creates_a_deployment('deploy')

    def test_deployment_create_is_deploy_under_its_group(self):
        """``deployment create`` is ``deploy`` under the ``deployment`` group:
        the same build, upload and new deployment. Run with ``--no-wait``, as
        above, so it costs one build and no polling.
        """
        self._assert_no_wait_creates_a_deployment('deployment create')

    def _assert_no_wait_creates_a_deployment(self, command):
        before = self._deployment_ids()

        prev_cwd = os.getcwd()
        tmp = tempfile.mkdtemp()
        write_minimal_nextjs_app(tmp)
        os.chdir(tmp)
        try:
            p = aws(
                f'amplifygen3 {command} --app {self.app} '
                f'--env {self.env_name} --no-wait',
                env_vars=self.svc_env,
            )
        finally:
            os.chdir(prev_cwd)
            shutil.rmtree(tmp, ignore_errors=True)

        # Skip only the one known transient: a fresh role the service
        # cannot assume yet, which `create_deployed_app` also retries on.
        # Anything else is a real failure of the command under test.
        if p.rc != 0 and 'cannot be assumed' in p.stderr:
            self.skipTest(f'role not yet assumable: {p.stderr}')
        self.assertEqual(p.rc, 0, p.stderr)

        # A new deployment exists that did not before, so the command really
        # created one rather than returning early without doing anything.
        self.assertTrue(
            self._deployment_ids() - before,
            f'expected {command} --no-wait to create a new deployment',
        )

    def test_build_logs_are_available(self):
        """Build logs for the latest deployment can be read.

        Availability only. ``logs get`` has no structured output, so nothing
        proves these are *build* logs rather than another stream -- if
        ``--log-type build`` were ignored this would still pass.

        The events are written as UTF-8 whatever the pipe's encoding, so the
        bytes are read here rather than through ``aws()``, which decodes
        them as this process's stdout encoding (cp1252 on Windows).
        """
        argv = amplifygen3_command() + [
            'logs',
            'get',
            '--app',
            self.app,
            '--env',
            self.env_name,
            '--log-type',
            'build',
            '--latest',
        ]
        env = dict(self.svc_env)
        env['PYTHONPATH'] = local_env().get('PYTHONPATH', '')
        proc = subprocess.run(argv, env=env, capture_output=True, timeout=300)
        stderr = proc.stderr.decode('utf-8', errors='replace')
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertTrue(
            proc.stdout.decode('utf-8').strip(),
            'expected non-empty build logs',
        )
