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
"""End-to-end tests for ``aws amplifygen3 cache`` (ISR cache operations).

``purge`` drops matching cache entries (cold-cache; the next request rebuilds
them) and ``revalidate`` marks them stale. Both take a repeatable ``--tag``
scope and target a deployment -- ``--deployment-id`` explicitly, otherwise the
active deployment of ``--env``.

No ISR setup is needed. The service accepts the request with a 202 and
the CLI confirms *submission*, not per-entry completion, so a tag matching
nothing is still a successful submission. That makes the whole group testable
against any deployed app.

These run against the shared DEPLOYED app: without ``--deployment-id`` the
commands resolve the environment's active deployment, and an app that has never
been deployed has none (the resolver raises naming the environment).

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials.
"""

import json
import re
import uuid

import pytest

from awscli.customizations.amplifygen3.exit_codes import SERVICE_NOT_FOUND_RC
from awscli.customizations.amplifygen3.multi_env import IN_PROGRESS_MARK
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    DEPLOYED_APP_ENV,
    service_env,
    shown,
)


def _absent_deployment_id():
    """A well-formed DeploymentId that does not exist.

    ``validate_deployment_id`` requires exactly 10 lowercase alphanumerics, so
    a malformed value would be refused locally (252) and never reach the
    lookup. This keeps the shape legal so the failure is a real not-found.
    """
    return f'zz{uuid.uuid4().hex[:8]}'


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_deployed_app')
class TestCacheOperations(unittest.TestCase):
    """purge / revalidate submission against a deployed app."""

    def setUp(self):
        self.app = self.deployed_app_name
        self.env_name = DEPLOYED_APP_ENV
        self.svc_env = service_env()

    def _base(self):
        return f'--app {self.app} --env {self.env_name}'

    def _assert_confirmation(
        self, stdout, action, tag_count, deployment_id=None
    ):
        """Assert the whole submission confirmation line.

        Both commands render one line (``cache/utils.py``)::

            <mark> <Action> submitted for deployment '<id>' (N tag[s]).

        Asserted as a unit: a test that only looks for ``(1 tag)`` passes when
        the verb or target id is wrong, and splitting it across tests costs a
        real submission per fragment.

        ``deployment_id`` defaults to any well-formed id -- which one is
        active comes from ListAliases routing, and guessing would make this
        about deployment ordering.
        """
        target = re.escape(deployment_id) if deployment_id else '[a-z0-9]{10}'
        tag_word = 'tag' if tag_count == 1 else 'tags'
        self.assertRegex(
            stdout,
            rf"{re.escape(shown(IN_PROGRESS_MARK, self.svc_env))} "
            rf"{action} submitted for "
            rf"deployment '{target}' \({tag_count} {tag_word}\)\.",
        )

    def _some_deployment_id(self):
        """Any real deployment id for this environment.

        Deliberately not described as *the active* one: active resolution goes
        through ListAliases' routing config, not list order, so the first
        listed deployment is not necessarily the active one. Tests that pass
        ``--deployment-id`` bypass active resolution entirely, so any real id
        serves.
        """
        p = aws(
            f'amplifygen3 deployment list --app {self.app} '
            f'--env {self.env_name} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        deployments = json.loads(p.stdout).get('deployments', [])
        self.assertTrue(deployments, 'expected at least one deployment')
        return deployments[0]['DeploymentId']

    def test_purge_submits(self):
        """purge confirms submission, naming the resolved deployment.

        With ``--deployment-id`` omitted the active deployment is resolved and
        named, which is how a caller knows what was targeted. The singular tag
        word is on the same line, so it needs no second submission.
        """
        p = aws(
            f'amplifygen3 cache purge --tag posts {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self._assert_confirmation(p.stdout, 'Purge', tag_count=1)

    def test_revalidate_submits(self):
        p = aws(
            f'amplifygen3 cache revalidate --tag posts {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self._assert_confirmation(p.stdout, 'Revalidate', tag_count=1)

    def test_purge_counts_several_tags_in_the_plural(self):
        p = aws(
            f'amplifygen3 cache purge --tag posts --tag authors '
            f'{self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self._assert_confirmation(p.stdout, 'Purge', tag_count=2)

    def test_explicit_deployment_id_is_targeted(self):
        # --deployment-id bypasses active resolution, so the confirmation
        # must name the id that was asked for and not a resolved one.
        deployment_id = self._some_deployment_id()
        p = aws(
            f'amplifygen3 cache purge --tag posts '
            f'--deployment-id {deployment_id} {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self._assert_confirmation(
            p.stdout, 'Purge', tag_count=1, deployment_id=deployment_id
        )

    def test_absent_deployment_id_reports_not_found(self):
        p = aws(
            f'amplifygen3 cache purge --tag posts '
            f'--deployment-id {_absent_deployment_id()} {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)

    def test_revalidate_accepts_an_expiration_period(self):
        """``--expiration-period`` is accepted on revalidate.

        Acceptance is all this can check: the flag is forwarded as
        ``ExpirationPeriodSeconds``, but the confirmation omits the period, so
        the forwarding is not observable through the CLI. (purge rejecting it
        is covered in test_argument_validation.py.)
        """
        p = aws(
            f'amplifygen3 cache revalidate --tag posts '
            f'--expiration-period 60 {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self._assert_confirmation(p.stdout, 'Revalidate', tag_count=1)
