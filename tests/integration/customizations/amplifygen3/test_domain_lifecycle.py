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
"""End-to-end tests for ``aws amplifygen3 domain`` (custom domains).

Associates a throwaway custom domain with the shared DEPLOYED app, reads it
back via ``get`` and ``list``, then removes it. ``domain edit`` is covered by
its refusals of a domain that is not verified yet.

``domain add`` accepts an unowned domain, registering it in a pending
(unverified) state -- confirmed by running this suite, not assumed. That is
what makes ``verify`` partly testable here: a pending domain exercises the
state exit codes (10 / 11), which nothing else in the suite reaches. Only the
``active`` outcome (exit 0) needs real DNS control, so that one stays
uncovered.

The DEPLOYED app is used (not the plain shared app) because a domain
attaches to a deployed environment: ``domain add`` fails to resolve the
``preview`` alias on an app that has never been deployed.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials.
"""

import json
import uuid

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    DEPLOYED_APP_ENV,
    cleanup,
    service_env,
)

#: ``DomainStatus`` values a freshly added domain must NOT be in. Everything
#: else maps to the ``verifying`` word (``domain/utils.py``), so these are
#: named rather than guessing which pending value the service returns.
_TERMINAL_STATUSES = (
    'ACTIVE',
    'CREATE_FAILED',
    'UPDATE_FAILED',
    'DELETE_FAILED',
    'DELETING',
)


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_deployed_app')
class TestDomainLifecycle(unittest.TestCase):
    """add -> get -> list -> remove for a custom domain."""

    def setUp(self):
        self.app = self.deployed_app_name
        self.svc_env = service_env()
        self.domain = f'e2e-{uuid.uuid4().hex[:10]}.amplifygen3-integ.com'
        self.removed_in_body = False
        self.addCleanup(self._remove_domain)

    def _remove_domain(self):
        """Remove the domain unless the test already did it itself.

        Removal is asynchronous, so a second remove while the first is still
        running reports 248 ("is currently being deleted") -- every run, for a
        domain that does disappear. Skipping beats tolerating 248, which would
        also hide a genuine conflict. 249 stays tolerated for the tests that
        never added a domain.
        """
        if self.removed_in_body:
            return
        cleanup(
            self.svc_env,
            f'amplifygen3 domain remove {self.domain} --app {self.app} --yes',
            f"domain '{self.domain}'",
        )

    def _add_domain(self):
        """Associate the throwaway domain with the deployed environment."""
        p = aws(
            f'amplifygen3 domain add {self.domain} --app {self.app} '
            f'--env {DEPLOYED_APP_ENV}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return p

    def _get_domain(self):
        """``domain get``, parsed (the response is emitted unwrapped)."""
        p = aws(
            f'amplifygen3 domain get {self.domain} --app {self.app} '
            f'--output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return json.loads(p.stdout)

    def test_add_get_list_remove(self):
        # add -- associate the domain with the deployed environment
        self._add_domain()

        # The pending state is this suite's premise -- the verify tests all
        # depend on `add` of an unowned domain neither reaching ACTIVE nor
        # failing -- so it is asserted, not assumed. Only the terminal
        # statuses are named: everything else maps to `verifying`
        # (domain/utils.py), so the exact pending enum would be a guess.
        body = self._get_domain()
        self.assertEqual(body.get('DomainName'), self.domain)
        status = body.get('DomainStatus')
        self.assertTrue(status, json.dumps(body))
        self.assertNotIn(status, _TERMINAL_STATUSES, json.dumps(body))

        # Under `domains` specifically: alias-derived rows live in a separate
        # `defaultDomains` list, and a substring would accept either.
        p = aws(
            f'amplifygen3 domain list --app {self.app} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        listed = [d.get('DomainName') for d in json.loads(p.stdout)['domains']]
        self.assertIn(self.domain, listed)

        # remove -- disassociation succeeds. (Removal is eventual, so we do
        # not assert the domain is immediately gone via a follow-up get.)
        p = aws(
            f'amplifygen3 domain remove {self.domain} --app {self.app} --yes',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        # Tell the teardown not to remove it again: the service is still
        # working on this one, so a second remove would report a conflict.
        self.removed_in_body = True

    def test_duplicate_add_fails(self):
        add = (
            f'amplifygen3 domain add {self.domain} --app {self.app} '
            f'--env {DEPLOYED_APP_ENV}'
        )
        p = aws(add, env_vars=self.svc_env)
        self.assertEqual(p.rc, 0, p.stderr)

        # adding the same domain again is a conflict (248). DomainAlreadyExists
        # is one of the wire codes mapped to SERVICE_CONFLICT_RC.
        p = aws(add, env_vars=self.svc_env)
        self.assertEqual(p.rc, SERVICE_CONFLICT_RC, p.stderr)

    def test_verify_reports_a_pending_domain_as_in_progress(self):
        """A domain awaiting DNS verification exits 10, not a failure code.

        This is the only coverage anywhere of the 10-19 "state" block. The
        point of that block is that a domain still working toward ``active``
        has nothing wrong with it -- there is nothing to fix, only to wait --
        so it must not report a failure. It is still non-zero, so
        ``verify && deploy`` will not deploy against a domain that is not
        serving yet.

        Reaching ``active`` (exit 0) does need real DNS control, so only the
        pending side is testable here.
        """
        self._add_domain()

        p = aws(
            f'amplifygen3 domain verify {self.domain} --app {self.app}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, IN_PROGRESS_RC, p.stderr)
        # The word, not just the code: a caller that does not want exit-code
        # semantics reads the status instead.
        self.assertIn('verifying', (p.stdout + p.stderr).lower())

    def test_verify_watch_with_an_explicit_timeout_reports_failure(self):
        """An expired ``--timeout`` is a failure (255), not a state.

        The two ways a ``--watch`` can stop early are deliberately *not* the
        same outcome:

        * The caller passed ``--timeout N`` — they asserted it would be done
          within N. It was not, so that expectation failed: 255.
        * The CI cap stopped the wait on the caller's behalf (next test) —
          nobody claimed a deadline, so the domain is merely still in
          progress: 10.

        Both are non-zero, so neither lets ``verify --watch && deploy`` deploy
        against a domain that is not serving. A short timeout keeps this quick.
        """
        self._add_domain()

        p = aws(
            f'amplifygen3 domain verify {self.domain} --app {self.app} '
            f'--watch --timeout 10s',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, GENERAL_ERROR_RC, p.stderr)
        self.assertIn('Timed out', p.stderr)

    def test_verify_watch_capped_in_ci_reports_the_pending_state(self):
        """The CI cap reports the state (10), not a failure.

        With no ``--timeout``, a ``--watch`` in a CI or agent session is capped
        at 60 seconds and reports the in-progress state — the counterpart to
        the test above. This is the only coverage of the state block on the
        ``--watch`` path.

        SLOW: waits out the full 60-second cap by design, since shortening it
        would require an explicit ``--timeout``, which is the other branch.
        """
        self._add_domain()

        # service_env() already sets CI=true, which is what engages the cap.
        p = aws(
            f'amplifygen3 domain verify {self.domain} --app {self.app} '
            f'--watch',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, IN_PROGRESS_RC, p.stderr)
        # The cap announces itself on stderr before the wait starts. Asserted
        # so this test proves the cap engaged, rather than passing on a plain
        # pending result it would also have produced without --watch.
        self.assertIn('is capped at', p.stderr)

    def test_verify_of_a_domain_that_was_never_added_fails(self):
        """No association at all is not-found (249), not a state to wait on.

        The lookup's ``AmplifyResourceNotFoundError`` renders at
        ``SERVICE_NOT_FOUND_RC`` -- not ``removed``, which is a ``--watch``
        terminal only (``domain/verify.py``). Pinned exactly: that excludes
        the state block (10 / 11) and a failure that never reached the lookup.
        """
        p = aws(
            f'amplifygen3 domain verify never-added-{self.domain} '
            f'--app {self.app}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)

    def _routing(self):
        return self._get_domain().get('Routing') or {}

    def _edit(self, *flags):
        return aws(
            f'amplifygen3 domain edit {self.domain} --app {self.app} '
            + ' '.join(flags),
            env_vars=self.svc_env,
        )

    def test_edit_of_a_domain_still_being_created_is_refused(self):
        # A freshly added, unverified domain cannot be re-pointed until it
        # is ACTIVE, and the refusal leaves it as it was.
        self._add_domain()
        before = self._routing()

        p = self._edit(f'-e {DEPLOYED_APP_ENV}')
        self.assertEqual(p.rc, SERVICE_CONFLICT_RC, p.stderr)
        self.assertIn('still being created', p.stderr)
        self.assertEqual(self._routing(), before)

    def test_edit_without_a_change_fails_in_ci(self):
        # service_env sets CI=true, where edit cannot prompt for a change.
        self._add_domain()
        before = self._routing()

        p = self._edit()
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('requires at least one of', p.stderr)
        self.assertEqual(self._routing(), before)

    def test_edit_redirect_to_a_domain_not_in_the_app_is_refused(self):
        self._add_domain()
        before = self._routing()

        p = self._edit(f'--redirect-to never-added-{self.domain}')
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)
        self.assertIn('is not a domain in app', p.stderr)
        self.assertEqual(self._routing(), before)

    def test_edit_redirect_to_a_domain_that_is_not_active_is_refused(self):
        # A pending domain is no redirect target, itself included.
        self._add_domain()
        before = self._routing()

        p = self._edit(f'--redirect-to {self.domain}')
        self.assertEqual(p.rc, SERVICE_CONFLICT_RC, p.stderr)
        self.assertIn('is not active', p.stderr)
        self.assertEqual(self._routing(), before)

    def test_edit_status_code_of_a_domain_that_does_not_redirect_is_refused(
        self,
    ):
        self._add_domain()
        before = self._routing()

        p = self._edit('--status-code 302')
        self.assertEqual(p.rc, SERVICE_CONFLICT_RC, p.stderr)
        self.assertIn('does not redirect', p.stderr)
        self.assertEqual(self._routing(), before)

    # NOTE: a `domain edit` that succeeds is not covered: the service
    # changes only an ACTIVE (verified) domain, and a redirect's target must
    # be ACTIVE too. Both need real DNS control we don't have for throwaway
    # domains.
