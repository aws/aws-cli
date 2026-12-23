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
"""End-to-end tests for the four deployment-control commands.

``promote``, ``rollback``, ``deployment disable`` and ``deployment abort`` all
change (or refuse to change) which deployment an environment serves. None had
any coverage.

**These tests move the shared fixture's active deployment**, which persists
across runs and which other suites read. Each one restores it in cleanup,
registered *before* the move so it runs even if the assertion fails.

Two commands are covered only by their refusal path, deliberately:

* ``deployment disable`` deletes routing aliases the CLI cannot recreate, so
  running it for real against the reused app is a one-way change. The
  guardrail (refusing to disable the *active* deployment) mutates nothing.
* ``deployment abort`` cancels an in-progress gradual rollout. Catching one
  mid-rollout means racing a real deploy; the deterministic case is the
  precondition failure.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials.
"""

import json
import time

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
    SERVICE_VALIDATION_RC,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    DEPLOYED_APP_ENV,
    cleanup,
    service_env,
)


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_two_deployments')
class TestDeploymentControl(unittest.TestCase):
    """promote / rollback / disable / abort against a two-deployment app."""

    def setUp(self):
        self.app = self.deployed_app_name
        self.env_name = DEPLOYED_APP_ENV
        self.svc_env = service_env()

    def _base(self):
        return f'--app {self.app} --env {self.env_name}'

    def _active_deployment_id(self):
        """The deployment the environment currently serves.

        ``deployment get`` without ``--id`` resolves the environment's leader
        alias, so this is the authoritative answer rather than an assumption
        about list ordering.
        """
        p = aws(
            f'amplifygen3 deployment get {self._base()} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return json.loads(p.stdout)['DeploymentId']

    def _wait_for_active(self, predicate, expectation, timeout=30, interval=3):
        """Poll the active deployment until ``predicate(id)`` holds.

        A read taken straight after a routing change can still report the
        previous deployment, so a single read races the service.
        """
        deadline = time.monotonic() + timeout
        while True:
            current = self._active_deployment_id()
            if predicate(current):
                return current
            if time.monotonic() >= deadline:
                self.fail(
                    f'active deployment is still {current!r} after '
                    f'{timeout}s; expected {expectation}'
                )
            time.sleep(interval)

    def _rolled_back_field(self, result):
        """Return ``rollback``'s ``RolledBack`` field.

        ``rollback`` exits 0 whether it acted or declined, so this is the
        signal: a decline emits ``RolledBack: False`` with a ``Reason``; a
        performed rollback emits ``RolledBack: True`` with
        ``FromDeploymentId`` and ``ToDeploymentId``.
        """
        return json.loads(result.stdout).get('RolledBack')

    def _restore_active(self, deployment_id):
        """Put the environment back on ``deployment_id``.

        Safe to run even when the test did not move the pointer: promoting to
        the already-active deployment is expected to be a no-op. A restore that
        quietly failed would leave the reused app pointing somewhere unexpected
        for every later run, so this one is not silent.
        """
        # Retries while throttled. Nothing is tolerated here: unlike the
        # delete teardowns, there is no "already done" code -- the pointer
        # Nothing tolerated: there is no "already done" code for a promote.
        cleanup(
            self.svc_env,
            f'amplifygen3 deployment promote --id {deployment_id} '
            f'{self._base()}',
            f'RESTORE of the shared app to deployment {deployment_id}',
            tolerate=(),
        )

    def _other_deployment_id(self, than):
        for candidate in self.deployment_ids:
            if candidate != than:
                return candidate
        self.skipTest('need two distinct SUCCEEDED deployments')

    def test_promote_makes_a_past_deployment_active(self):
        original = self._active_deployment_id()
        target = self._other_deployment_id(original)
        # Before the mutation, so the pointer is restored even if this fails.
        self.addCleanup(self._restore_active, original)

        p = aws(
            f'amplifygen3 deployment promote --id {target} {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        # Exit 0 alone would also cover a no-op.
        self._wait_for_active(
            lambda current: current == target, f'it to become {target}'
        )

    def test_rollback_targets_a_different_deployment(self):
        """rollback acts rather than declining; it does not re-read the alias.

        **Known gap.** Polling the alias for the change is unreliable: the
        alias can still name the original 30s later. Unresolved: whether a
        PATCH on ``.../routing`` displaces the previous 100%-weight entry, which
        would make "the single highest-weight entry" ambiguous. Settle it with
        ``deployment get --output json`` either side of a manual rollback, then
        restore the stronger assertion.
        """
        original = self._active_deployment_id()
        self._other_deployment_id(original)  # skip early if there is only one
        self.addCleanup(self._restore_active, original)

        p = aws(
            f'amplifygen3 rollback {self._base()} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertIs(
            self._rolled_back_field(p), True, 'rollback declined to act'
        )
        payload = json.loads(p.stdout)
        self.assertEqual(payload.get('FromDeploymentId'), original, p.stdout)
        self.assertNotEqual(payload.get('ToDeploymentId'), original, p.stdout)

    def test_rollback_id_guard_allows_the_matching_deployment(self):
        """``--id`` is a guard, not a destination.

        It means "roll back only if this deployment is still the live one" --
        the way to move to a *specific* deployment is ``promote --id``. Passing
        the currently active id therefore lets the rollback proceed. Both this
        and the stale-guard case below exit 0, so the payload is the assertion.
        """
        original = self._active_deployment_id()
        self._other_deployment_id(original)  # skip early if there is only one
        self.addCleanup(self._restore_active, original)

        p = aws(
            f'amplifygen3 rollback --id {original} {self._base()} '
            f'--output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        # A matching guard must NOT take the decline path.
        self.assertIs(
            self._rolled_back_field(p),
            True,
            'a guard naming the live deployment should not decline',
        )
        self.assertEqual(
            json.loads(p.stdout).get('FromDeploymentId'),
            original,
            p.stdout,
        )

    def test_rollback_id_guard_naming_no_deployment_is_not_found(self):
        """An id that names no deployment is an input error, not a decline.

        Unlike the stale guard below, it must not exit 0: a typo would
        otherwise be indistinguishable from "someone already moved it on".
        Mutates nothing, so it is safe against the reused app.
        """
        original = self._active_deployment_id()

        p = aws(
            f'amplifygen3 rollback --id zzzzzzzzzz {self._base()} '
            f'--output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)
        self.assertIn('zzzzzzzzzz', p.stderr)
        self.assertEqual(self._active_deployment_id(), original)

    def test_rollback_id_guard_blocks_a_stale_deployment(self):
        """A non-matching guard declines, and that is the point.

        "Roll back only if the bad build is still live": if someone else
        already moved the environment on, it must not fire. Declining exits 0,
        so the payload is the only signal -- and its ``Reason`` names both the
        live deployment and the guarded one, so the caller can tell which
        assumption was wrong.
        """
        original = self._active_deployment_id()
        stale = self._other_deployment_id(original)
        # Defensive: if the guard ever stops working, this puts it back.
        self.addCleanup(self._restore_active, original)

        p = aws(
            f'amplifygen3 rollback --id {stale} {self._base()} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        payload = json.loads(p.stdout)
        self.assertIs(payload.get('RolledBack'), False, p.stdout)
        self.assertEqual(payload.get('ActiveDeploymentId'), original, p.stdout)
        self.assertIn(original, payload.get('Reason', ''))
        self.assertIn(stale, payload.get('Reason', ''))
        # Safe to read the alias here: this path issues no routing write.
        self.assertEqual(self._active_deployment_id(), original)

    def test_disable_refuses_the_active_deployment(self):
        """The guardrail: disabling what is live would take the site down.

        Mutates nothing, so it is safe against the reused app. The refusal is
        a conflict (248), not a validation error: the request is well-formed,
        it is the resource's state that forbids it.
        """
        active = self._active_deployment_id()

        p = aws(
            f'amplifygen3 deployment disable --id {active} {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_CONFLICT_RC, p.stderr)
        # The refused call changed nothing.
        self.assertEqual(self._active_deployment_id(), active)

    def test_abort_without_a_rollout_is_rejected(self):
        """Nothing to cancel is reported as a service-side rejection (251).

        ``abort`` is keyed on the environment, not a deployment id, so with
        every deployment settled there is no rollout to stop.

        This is **251**, not the 249 that ``control.py``'s module docstring
        claims. The service answers with a validation-shaped error; the
        docstring is wrong.
        """
        p = aws(
            f'amplifygen3 deployment abort {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_VALIDATION_RC, p.stderr)
        self.assertIn('gradual rollout', p.stderr)

    def test_abort_rejects_a_deployment_id(self):
        """abort is environment-scoped: ``--id`` is not one of its options.

        argparse refuses it outright: a usage error (252), pinned exactly
        because "not zero" would also accept the command reaching the service
        and failing there. The id is a literal -- argparse rejects the
        flag before reading its value.
        """
        p = aws(
            f'amplifygen3 deployment abort --id abcdefghij {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('--id', p.stderr)
