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
"""CI/agent cap behavior on the ``--watch`` commands.

Complements ``test_ci_wait.py`` (the policy in isolation) by driving the
commands themselves, so a surface that forgets to apply the cap fails here
even when the helper is correct. ``amplifygen3 logs get --follow`` is covered by
``test_ci_wait_follow.py``.
"""

import io
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.ci_wait import CI_WAIT_CAP_SECONDS
from awscli.customizations.amplifygen3.domain.verify import DomainVerifyCommand
from awscli.customizations.amplifygen3.error_category import (
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exceptions import ReportedFailure
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.network.create import (
    NetworkCreateCommand,
)
from awscli.customizations.amplifygen3.waiter import WaitTimeout

_ROLE_ARN = 'arn:aws:iam::123456789012:role/MyOperatorRole'
# network create prechecks that --operator-role-arn names a role in the
# caller's own account, so the stub identity has to match _ROLE_ARN.
_ACCOUNT_ID = '123456789012'


def _make_session():
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': _ACCOUNT_ID}
    session.create_client.return_value = sts
    return session


def _make_globals():
    pg = MagicMock()
    pg.region = 'us-west-2'
    pg.endpoint_url = None
    pg.output = None
    pg.query = None
    pg.color = 'off'
    return pg


class _CapturedStderr:
    """Capture the stderr the cap notices are written to."""

    def __enter__(self):
        self._patcher = patch(
            'awscli.customizations.amplifygen3.base.sys.stderr',
            new=io.StringIO(),
        )
        self.buffer = self._patcher.start()
        return self

    def __exit__(self, *exc):
        self._patcher.stop()
        return False

    @property
    def text(self):
        return self.buffer.getvalue()


class _FakeClock:
    """Monotonic clock that only advances when the code sleeps.

    ``DomainVerifyCommand._watch`` reads ``time.monotonic()`` directly, so
    mocking ``sleep`` to a no-op would leave the loop spinning against a
    real clock until the real deadline elapsed: 60 wall-clock seconds for a
    capped watch, 600 for the interactive default. Driving both calls from
    one fake makes the deadline arrive immediately.
    """

    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class TestDomainVerifyWatchCap(unittest.TestCase):
    """``domain verify --watch`` already had a ``--timeout``, so it is the
    surface where the cap and an explicit deadline must stay distinguishable.
    """

    def setUp(self):
        self.cmd = DomainVerifyCommand(_make_session())
        cred_patch = patch(
            'awscli.customizations.amplifygen3.domain.verify'
            '.validate_aws_credentials'
        )
        cred_patch.start()
        self.addCleanup(cred_patch.stop)
        api_patch = patch(
            'awscli.customizations.amplifygen3.domain.verify.AmplifyApiClient'
        )
        self.api_class = api_patch.start()
        self.addCleanup(api_patch.stop)
        self.api = self.api_class.return_value
        # Never reaches a terminal status, so only a deadline ends the watch.
        self.api.get_domain_association.return_value = {
            'DomainName': 'www.acme.com',
            'DomainStatus': 'PENDING_DNS_VALIDATION',
        }
        proj_patch = patch(
            'awscli.customizations.amplifygen3.domain.verify'
            '._resolve_app_or_exit',
            return_value='my-app',
        )
        proj_patch.start()
        self.addCleanup(proj_patch.stop)

        self.clock = _FakeClock()
        for attr, impl in (
            ('sleep', self.clock.sleep),
            ('monotonic', self.clock.monotonic),
        ):
            p = patch(
                f'awscli.customizations.amplifygen3.domain.verify.time.{attr}',
                side_effect=impl,
            )
            p.start()
            self.addCleanup(p.stop)

        stdout_patch = patch(
            'awscli.customizations.amplifygen3.domain.verify.sys.stdout',
            new=io.StringIO(),
        )
        self.stdout = stdout_patch.start()
        self.addCleanup(stdout_patch.stop)

    def _args(self, timeout=None):
        args = MagicMock()
        args.domain = 'www.acme.com'
        args.watch = True
        args.timeout = timeout
        args.app = None
        args.config = None
        return args

    def _run(self, environ, timeout=None):
        """Run the watch; return its exit code and stderr.

        A failed watch ends in :class:`ReportedFailure`, which
        ``_run_main`` turns into the exit code; ``self.failure`` keeps it.
        """
        self.failure = None
        with patch.dict('os.environ', environ, clear=True):
            with _CapturedStderr() as err:
                try:
                    rc = self.cmd._execute(
                        self._args(timeout),
                        _make_globals(),
                    )
                except ReportedFailure as e:
                    self.failure = e
                    rc = e.exit_code
        return rc, err.text

    def test_ci_cap_reports_the_in_progress_state(self):
        rc, err = self._run({'CI': 'true'})
        # Neither a failure (we chose to stop) nor success (the domain is
        # not serving yet), so it is the state code.
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertIn('capped at 60s', err)
        self.assertIn('Stopped waiting', err)
        # The status word still reaches stdout, so a caller reading it does
        # not have to care why the watch ended.
        self.assertIn('verifying', self.stdout.getvalue())

    def test_ci_cap_is_never_zero(self):
        # This module's own example is ``verify --watch && deploy``. A
        # capped watch returning 0 would deploy against a domain that is
        # not serving, which is the whole reason ``verifying`` is non-zero.
        rc, _ = self._run({'CI': 'true'})
        self.assertNotEqual(rc, 0)

    def test_ci_cap_is_distinguishable_from_a_real_timeout(self):
        capped, _ = self._run({'CI': 'true'})
        timed_out, _ = self._run({'CI': 'true'}, timeout='30s')
        self.assertNotEqual(
            capped,
            timed_out,
            'a cap we imposed must not look like the deadline the caller set',
        )

    def test_explicit_timeout_still_fails_hard_in_ci(self):
        # The caller set a deadline and wanted it enforced, so the wait
        # failed rather than merely stopping.
        rc, err = self._run({'CI': 'true'}, timeout='30s')
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertNotEqual(rc, IN_PROGRESS_RC)
        self.assertIn('Timed out', err)
        self.assertNotIn('capped at', err)

    def test_outside_ci_keeps_the_ten_minute_default(self):
        rc, err = self._run({})
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Timed out', err)
        self.assertNotIn('capped at', err)

    def test_ci_cap_is_not_reported_as_a_failure(self):
        self._run({'CI': 'true'})
        self.assertIsNone(self.failure)

    def test_a_timeout_on_the_callers_deadline_is_the_customers(self):
        # Whatever the domain was waiting on: the customer chose to stop.
        for status in ('PENDING_DNS_VALIDATION', 'PROVISIONING'):
            with self.subTest(status=status):
                self.api.get_domain_association.return_value = {
                    'DomainName': 'www.acme.com',
                    'DomainStatus': status,
                }
                self._run({}, timeout='30s')
                self.assertEqual(
                    self.failure.reason,
                    'DomainVerificationTimedOut',
                )
                self.assertEqual(self.failure.category, CUSTOMER_ERROR)

    def test_a_timeout_on_the_default_deadline_is_the_services(self):
        self._run({})
        self.assertEqual(self.failure.reason, 'DomainVerificationTimedOut')
        self.assertEqual(self.failure.category, SERVICE_ERROR)

    def test_cap_does_not_overshoot_the_announced_bound(self):
        # The poll interval backs off to 10s, so an unclamped sleep would
        # carry a 60s cap out to 70s and make the announced bound a lie.
        self._run({'CI': 'true'})
        self.assertLessEqual(
            self.clock.monotonic(),
            CI_WAIT_CAP_SECONDS,
            'the watch slept past the deadline it announced',
        )

    def test_explicit_timeout_does_not_overshoot_either(self):
        self._run({'CI': 'true'}, timeout='45s')
        self.assertLessEqual(self.clock.monotonic(), 45)


class TestNetworkCreateWatchCap(unittest.TestCase):
    """A capped ``network create --watch`` must degrade to the CREATING
    report rather than rendering nothing or failing.
    """

    def setUp(self):
        self.cmd = NetworkCreateCommand(_make_session())
        cred_patch = patch(
            'awscli.customizations.amplifygen3.network.create'
            '.validate_aws_credentials'
        )
        cred_patch.start()
        self.addCleanup(cred_patch.stop)
        api_patch = patch(
            'awscli.customizations.amplifygen3.network.create.AmplifyApiClient'
        )
        self.api_class = api_patch.start()
        self.addCleanup(api_patch.stop)
        self.api = self.api_class.return_value
        self.api.create_network_connector.return_value = {
            'Name': 'my-connector',
            'Status': 'CREATING',
        }
        wait_patch = patch(
            'awscli.customizations.amplifygen3.network.create'
            '.wait_for_network_connector_create',
            side_effect=WaitTimeout('timed out', last_status='CREATING'),
        )
        self.wait = wait_patch.start()
        self.addCleanup(wait_patch.stop)

    def _args(self, timeout=None):
        args = MagicMock()
        args.name = 'my-connector'
        del args.vpc  # The command has no --vpc; a stray read must raise.
        args.subnet = ['subnet-0abc1234']
        args.security_group = ['sg-0abc1234']
        args.operator_role_arn = _ROLE_ARN
        args.watch = True
        args.timeout = timeout
        return args

    def test_capped_watch_reports_creating_and_the_state_code(self):
        pg = _make_globals()
        with patch.dict('os.environ', {'CI': 'true'}, clear=True):
            with _CapturedStderr() as err:
                with patch(
                    'awscli.customizations.amplifygen3.network.create.sys.stdout',
                    new=io.StringIO(),
                ) as out:
                    rc = self.cmd._execute(self._args(), pg)
        # Still CREATING, so the state code rather than 0: a
        # `create --watch && ...` chain must not treat it as ready.
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertIn('capped at 60s', err.text)
        self.assertIn('Stopped waiting', err.text)
        # Falls back to the same report a --watch-less create prints.
        self.assertIn('creating', out.getvalue().lower())

    def test_capped_watch_passes_the_cap_to_the_waiter(self):
        with patch.dict('os.environ', {'CI': 'true'}, clear=True):
            with _CapturedStderr():
                with patch(
                    'awscli.customizations.amplifygen3.network.create.sys.stdout',
                    new=io.StringIO(),
                ):
                    self.cmd._execute(self._args(), _make_globals())
        self.assertEqual(self.wait.call_args.kwargs['timeout'], 60)

    def test_explicit_timeout_overrides_the_cap(self):
        with patch.dict('os.environ', {'CI': 'true'}, clear=True):
            with _CapturedStderr():
                with self.assertRaises(WaitTimeout):
                    self.cmd._execute(
                        self._args(timeout='30m'), _make_globals()
                    )
        self.assertEqual(self.wait.call_args.kwargs['timeout'], 1800)


class TestTimeoutValidatedWithoutWatch(unittest.TestCase):
    """``--timeout`` is rejected on these surfaces even without ``--watch``.

    These drive ``_run_main`` rather than ``_execute`` on purpose. The check
    lives in the shared envelope (``base._run_main`` calls
    ``ci_wait.validate_timeout_argument``) precisely so a surface cannot
    forget it, and the point of each case is that a malformed value fails at
    ``PARAM_VALIDATION_ERROR_RC`` even though the ``--watch`` that would have
    consumed it was omitted.

    Worth having per surface rather than trusting the one envelope test:
    a command that read the value only inside its own
    ``if parsed_args.watch`` block would ignore a bad value and exit 0.
    """

    def setUp(self):
        p = patch('awscli.customizations.amplifygen3.base.TelemetryRecorder')
        p.start()
        self.addCleanup(p.stop)

    def _run(self, cmd, args):
        with _CapturedStderr() as err:
            rc = cmd._run_main(args, _make_globals())
        return rc, err.text

    def _assert_rejected(self, cmd, args):
        rc, err = self._run(cmd, args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--timeout must be a duration', err)
        return err

    # A real Namespace, not a MagicMock: argparse yields str or None and the
    # validator deliberately only acts on those.
    def test_access_control_enable_rejects_bad_timeout_without_watch(self):
        from awscli.customizations.amplifygen3.access_control.enable import (
            EnableCommand,
        )

        self._assert_rejected(
            EnableCommand(_make_session()),
            SimpleNamespace(
                app='my-app',
                env=['preview'],
                watch=False,
                timeout='30',
                rule=None,
                scope=None,
                rule_conditions=None,
                client_token=None,
            ),
        )

    def test_access_control_edit_rejects_bad_timeout_without_watch(self):
        from awscli.customizations.amplifygen3.access_control.edit import (
            EditCommand,
        )

        self._assert_rejected(
            EditCommand(_make_session()),
            SimpleNamespace(
                app='my-app',
                env=None,
                watch=False,
                timeout='5d',
                type=None,
                clear=False,
                issuer=None,
                client_id=None,
                client_secret=False,
                client_secret_arn=None,
                scope=None,
                rule=None,
                rule_conditions=None,
                client_token=None,
            ),
        )

    def test_network_create_rejects_bad_timeout_without_watch(self):
        self._assert_rejected(
            NetworkCreateCommand(_make_session()),
            SimpleNamespace(
                name='my-connector',
                subnet=['subnet-1'],
                security_group=['sg-1'],
                operator_role_arn=_ROLE_ARN,
                watch=False,
                timeout='2weeks',
            ),
        )

    def test_network_edit_rejects_bad_timeout_without_watch(self):
        from awscli.customizations.amplifygen3.network.edit import (
            NetworkEditCommand,
        )

        self._assert_rejected(
            NetworkEditCommand(_make_session()),
            SimpleNamespace(
                name='my-connector',
                subnet=['subnet-1'],
                security_group=None,
                watch=False,
                timeout='30',
            ),
        )

    def test_domain_verify_rejects_bad_timeout_without_watch(self):
        # A malformed value is refused even when --watch is absent.
        self._assert_rejected(
            DomainVerifyCommand(_make_session()),
            SimpleNamespace(
                domain='www.example.com',
                watch=False,
                timeout='soon',
                app='my-app',
                config=None,
            ),
        )

    def test_rejection_precedes_any_service_call(self):
        # Locally rejectable means locally rejected: no client is built and no
        # request goes out for a value we can see is wrong.
        with patch(
            'awscli.customizations.amplifygen3.network.create.AmplifyApiClient'
        ) as api_cls:
            self._assert_rejected(
                NetworkCreateCommand(_make_session()),
                SimpleNamespace(
                    name='my-connector',
                    subnet=['subnet-1'],
                    security_group=['sg-1'],
                    operator_role_arn=_ROLE_ARN,
                    watch=False,
                    timeout='30',
                ),
            )
        api_cls.assert_not_called()

    def test_well_formed_value_without_watch_is_ignored(self):
        # Only the syntax check is unconditional. A valid but inapplicable
        # value is still discarded, which is what the help text describes.
        with patch.object(
            DomainVerifyCommand, '_execute', return_value=0
        ) as execute:
            rc, err = self._run(
                DomainVerifyCommand(_make_session()),
                SimpleNamespace(
                    domain='www.example.com',
                    watch=False,
                    timeout='30s',
                    app='my-app',
                    config=None,
                ),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        execute.assert_called_once()


if __name__ == '__main__':
    unittest.main()
