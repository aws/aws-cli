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
"""End-to-end tests for ``aws amplifygen3 deployment authorize``.

Authorizing a commit records it for the environment whether or not a fork
pull request for it has arrived yet: the build starts when its event does.
So a fresh random commit hash on the session-shared app exercises the real
call and both of its outcomes, accepted and already accepted, with no
repository or pull request. A build that an authorization releases needs a
fork pull request on a connected repository, so it stays uncovered.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials.
"""

import json
import os
import secrets

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    service_env,
)


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_app')
class TestDeploymentAuthorize(unittest.TestCase):
    def setUp(self):
        self.app = self.shared_app_name
        self.env_name = os.environ.get('AMPLIFYGEN3_TEST_ENV', 'preview')
        self.svc_env = service_env()
        # A commit no earlier run authorized, so the first call is the
        # first authorization of it.
        self.commit = secrets.token_hex(20)

    def authorize(self, commit, *flags, env_name=None):
        return aws(
            f'amplifygen3 deployment authorize {commit} --app {self.app} '
            f'--env {env_name or self.env_name} ' + ' '.join(flags),
            env_vars=self.svc_env,
        )

    def test_a_new_commit_is_accepted_then_already_accepted(self):
        p = self.authorize(self.commit, '--output json')
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout).get('Outcome'), 'ACCEPTED')

        p = self.authorize(self.commit, '--output json')
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual(
            json.loads(p.stdout).get('Outcome'), 'ALREADY_ACCEPTED'
        )

    def test_the_text_output_names_the_outcome_and_the_next_step(self):
        p = self.authorize(self.commit)
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertIn(f'Authorized commit {self.commit[:7]}', p.stdout)
        self.assertIn(f'deployment list -e {self.env_name}', p.stdout)

        p = self.authorize(self.commit)
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertIn(f'Commit {self.commit[:7]} was already', p.stdout)

    def test_an_uppercase_hash_is_the_same_commit(self):
        p = self.authorize(self.commit, '--output json')
        self.assertEqual(p.rc, 0, p.stderr)

        p = self.authorize(self.commit.upper(), '--output json')
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual(
            json.loads(p.stdout).get('Outcome'), 'ALREADY_ACCEPTED'
        )

    def test_an_abbreviated_hash_is_refused(self):
        p = self.authorize(self.commit[:7])
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('not a valid commit hash', p.stderr)

    def test_an_environment_the_app_lacks_is_not_found(self):
        p = self.authorize(self.commit, env_name='no-such-env')
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)
        self.assertIn("'no-such-env' not found", p.stderr)
