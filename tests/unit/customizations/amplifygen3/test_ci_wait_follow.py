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
"""CI/agent cap behavior on ``amplifygen3 logs get --follow``.

Complements ``test_ci_wait.py`` (the policy in isolation) by driving the
command itself, so a surface that forgets to apply the cap fails here even
when the helper is correct. The ``--watch`` surfaces are covered by
``test_ci_wait_watch.py``.
"""

import io
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.domain.verify import DomainVerifyCommand
from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.logs.get import GetLogsCommand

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


class TestLogsFollowCap(unittest.TestCase):
    """``logs get --follow`` is the only genuinely unbounded loop in the
    customization, so the deadline reaching the retriever is the assertion
    that matters here.
    """

    _PATCHES = {
        'resolve_app_name': 'resolve_app_name',
        'validate_creds': 'validate_aws_credentials',
        'api_class': 'AmplifyApiClient',
        'resolve_latest': 'resolve_deployment_latest',
        'resolve_active': 'resolve_deployment_active',
        'check_env': 'check_environment_mismatch',
        'check_sampling': 'check_sampling',
        'parse_time': 'parse_time_expression',
        'validate_range': 'validate_range',
        'resolver_class': 'LogGroupResolver',
        'retriever_class': 'CloudWatchLogRetriever',
        'printer_class': 'LogPrinter',
        'now_ms': '_now_ms',
    }

    def setUp(self):
        self.cmd = GetLogsCommand(MagicMock())
        self.mocks = {}
        for name, attr in self._PATCHES.items():
            p = patch(f'awscli.customizations.amplifygen3.logs.get.{attr}')
            self.mocks[name] = p.start()
            self.addCleanup(p.stop)
        self.mocks['resolve_app_name'].return_value = 'my-app'
        deployment = {
            'DeploymentId': 'dep-1',
            'deployment_id': 'dep-1',
            'environment': 'preview',
            'cloudwatch_sampling_rate': 100,
        }
        self.mocks['resolve_latest'].return_value = [dict(deployment)]
        self.mocks['resolve_active'].return_value = [dict(deployment)]
        self.mocks['check_env'].return_value = 'preview'
        self.mocks['parse_time'].side_effect = [1000, 2000]
        self.mocks['now_ms'].return_value = 5000

        self.retriever = MagicMock()
        self.retriever.iter_events.return_value = iter([])
        self.retriever.follow.return_value = iter([])
        self.mocks['retriever_class'].return_value = self.retriever

    def _args(self, timeout=None, log_type='runtime', follow=True):
        args = MagicMock()
        args.env = 'preview'
        args.app = None
        args.log_type = log_type
        args.start = None
        args.since = None
        args.end = 'now'
        args.filter = None
        args.branch_arn = None
        args.follow = follow
        args.timeout = timeout
        args.latest = True
        args.active = False
        args.deployment_id = None
        return args

    def _run(self, environ, timeout=None, **kwargs):
        pg = _make_globals()
        with patch.dict('os.environ', environ, clear=True):
            with _CapturedStderr() as err:
                rc = self.cmd._execute(self._args(timeout, **kwargs), pg)
        return rc, err.text

    def _cap_passed(self):
        """Seconds between the follow's start and the deadline it got."""
        return self._deadline_passed() - self._started

    def _deadline_passed(self):
        return self.retriever.follow.call_args.kwargs['deadline']

    def test_ci_caps_the_tail_and_still_returns_zero(self):
        # --follow keeps 0 where --watch reports a state: tailing logs
        # leaves no resource mid-transition, and everything up to the cap
        # was delivered, so nothing is pending for a caller to act on.
        rc, err = self._run({'CI': 'true'})
        self.assertEqual(rc, 0)
        self.assertIn('capped at 60s', err)
        self.assertIn('--follow', err)
        self.assertIsNotNone(self._deadline_passed(), 'CI must bound the tail')

    def test_outside_ci_the_tail_stays_unbounded(self):
        rc, err = self._run({})
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIsNone(
            self._deadline_passed(),
            'a human at a terminal keeps the endless tail',
        )

    def test_explicit_timeout_bounds_the_tail_outside_ci(self):
        rc, err = self._run({}, timeout='45s')
        self.assertEqual(rc, 0)
        self.assertIsNotNone(self._deadline_passed())
        # The caller's own deadline is reported plainly, not as a cap.
        self.assertIn('45s', err)
        self.assertNotIn('capped at', err)

    def test_explicit_timeout_overrides_the_cap_in_ci(self):
        before = time.monotonic()
        rc, _ = self._run({'CI': 'true'}, timeout='30m')
        self.assertEqual(rc, 0)
        # 30m out, not the 60s cap.
        self.assertGreater(self._deadline_passed() - before, 1000)

    # Soft SLA: a line shows within 1 minute, 2 for the database log, so a
    # capped tail lasts that long per log type.

    def _run_capped(self, log_type):
        self._started = time.monotonic()
        return self._run({'CI': 'true'}, log_type=log_type)

    def test_ci_caps_database_at_two_minutes(self):
        rc, err = self._run_capped('database')
        self.assertEqual(rc, 0)
        self.assertIn('--follow is capped at 120s', err)
        self.assertIn(
            'Stopped following logs after 120s (CI or agent cap).',
            err,
        )
        self.assertAlmostEqual(self._cap_passed(), 120, delta=5)

    def test_ci_caps_every_other_log_type_at_one_minute(self):
        for log_type in ('runtime', 'access', 'firewall'):
            with self.subTest(log_type=log_type):
                self.mocks['parse_time'].side_effect = [1000, 2000]
                rc, err = self._run_capped(log_type)
                self.assertEqual(rc, 0)
                self.assertIn('capped at 60s', err)
                self.assertIn('after 60s (CI or agent cap)', err)
                self.assertAlmostEqual(self._cap_passed(), 60, delta=5)

    def test_explicit_timeout_overrides_the_database_cap(self):
        before = time.monotonic()
        rc, err = self._run({'CI': 'true'}, timeout='30s', log_type='database')
        self.assertEqual(rc, 0)
        self.assertNotIn('capped at', err)
        self.assertAlmostEqual(self._deadline_passed() - before, 30, delta=5)

    def test_database_tail_stays_unbounded_outside_ci(self):
        rc, err = self._run({}, log_type='database')
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIsNone(self._deadline_passed())

    def test_one_shot_returns_without_following(self):
        # Without --follow nothing waits, in CI or at a terminal.
        for environ in ({'CI': 'true'}, {}):
            for log_type in ('runtime', 'database'):
                with self.subTest(environ=environ, log_type=log_type):
                    self.mocks['parse_time'].side_effect = [1000, 2000]
                    rc, err = self._run(
                        environ,
                        log_type=log_type,
                        follow=False,
                    )
                    self.assertEqual(rc, 0)
                    self.assertNotIn('capped at', err)
                    self.retriever.follow.assert_not_called()


class TestTimeoutValidatedWithoutTheConsumingFlag(unittest.TestCase):
    """``--timeout`` is validated by the envelope, not by the wait path.

    These drive ``_run_main`` rather than ``_execute`` on purpose: the check
    lives in the shared envelope so it cannot be forgotten by a surface, and
    the point of each case is that the value is rejected even though the
    ``--follow`` / ``--watch`` that would have consumed it was omitted.
    """

    def setUp(self):
        p = patch('awscli.customizations.amplifygen3.base.TelemetryRecorder')
        p.start()
        self.addCleanup(p.stop)

    def _run(self, cmd, args):
        with _CapturedStderr() as err:
            rc = cmd._run_main(args, _make_globals())
        return rc, err.text

    def _logs_args(self, timeout):
        # A real Namespace, not a MagicMock: argparse yields str or None and
        # the validator deliberately only acts on those.
        return SimpleNamespace(
            env='preview',
            app=None,
            log_type='runtime',
            start=None,
            since=None,
            end='now',
            filter=None,
            follow=False,
            timeout=timeout,
            latest=True,
            active=False,
            deployment_id=None,
        )

    def test_logs_get_rejects_bad_timeout_without_follow(self):
        rc, err = self._run(
            GetLogsCommand(_make_session()), self._logs_args('bogus')
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--timeout must be a duration', err)

    def test_logs_get_rejects_bare_number_without_follow(self):
        # `--timeout 30` without a unit is refused, so the caller never
        # loses the bound they believe they set.
        rc, err = self._run(
            GetLogsCommand(_make_session()), self._logs_args('30')
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--timeout must be a duration', err)

    def test_domain_verify_rejects_bad_timeout_without_watch(self):
        args = SimpleNamespace(
            domain='www.example.com',
            watch=False,
            timeout='soon',
            app='my-app',
            config=None,
        )
        rc, err = self._run(DomainVerifyCommand(_make_session()), args)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--timeout must be a duration', err)

    def test_rejection_precedes_any_service_call(self):
        # Locally rejectable means locally rejected: no client is built and
        # no request goes out for a value we can see is wrong.
        session = _make_session()
        with patch(
            'awscli.customizations.amplifygen3.logs.get.AmplifyApiClient'
        ) as api_cls:
            rc, _ = self._run(
                GetLogsCommand(session), self._logs_args('bogus')
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        api_cls.assert_not_called()

    def test_well_formed_but_inapplicable_value_is_still_ignored(self):
        # Only the syntax check is unconditional. A valid --timeout with no
        # --follow is discarded exactly as the help text says.
        cmd = GetLogsCommand(_make_session())
        with patch.object(
            GetLogsCommand, '_execute', return_value=0
        ) as execute:
            rc, err = self._run(cmd, self._logs_args('30s'))
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        execute.assert_called_once()


class TestBuildFollowCapAnnouncement(unittest.TestCase):
    """``--log-type build --follow`` announces the cap only if it waits.

    A build follow ends on its own once the deployment goes terminal, so it
    is the one capped surface that can finish without ever waiting. The cap
    notice is therefore emitted from inside the loop, after a poll has
    confirmed the build is still running, rather than up front.
    """

    def setUp(self):
        self.cmd = GetLogsCommand(_make_session())
        self.clock = _FakeClock()
        p = patch(
            'awscli.customizations.amplifygen3.logs.get.time', self.clock
        )
        p.start()
        self.addCleanup(p.stop)
        p2 = patch(
            'awscli.customizations.amplifygen3.logs.get._now_ms',
            return_value=0,
        )
        p2.start()
        self.addCleanup(p2.stop)
        p3 = patch.object(
            GetLogsCommand, '_drain_build_events', return_value=0
        )
        self.drain = p3.start()
        self.addCleanup(p3.stop)

    def _follow(
        self, terminal_after, capped=True, timeout_seconds=60, explicit=False
    ):
        """Run the loop with the build going terminal after N polls."""
        calls = {'n': 0}

        def reached_terminal(*_args, **_kwargs):
            calls['n'] += 1
            return calls['n'] > terminal_after

        with (
            patch.object(
                GetLogsCommand,
                '_build_reached_terminal',
                side_effect=reached_terminal,
            ),
            _CapturedStderr() as err,
        ):
            rc = self.cmd._follow_build(
                MagicMock(),
                MagicMock(),
                'my-app',
                'preview',
                'dep-1',
                None,
                MagicMock(),
                0,
                timeout_seconds=timeout_seconds,
                capped=capped,
                explicit=explicit,
                _now=self.clock.monotonic,
            )
        return rc, err.text

    def test_already_finished_build_announces_nothing(self):
        # A completed build's logs print no notice: no bound can cut them
        # short.
        rc, err = self._follow(terminal_after=0)
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')

    def test_running_build_announces_the_cap_once(self):
        rc, err = self._follow(terminal_after=3)
        self.assertEqual(rc, 0)
        self.assertIn('capped at 60s', err)
        self.assertEqual(
            err.count('capped at'),
            1,
            'the notice must not repeat once per poll',
        )

    def test_cap_firing_reports_and_still_returns_zero(self):
        # Never goes terminal, so the deadline is what ends the loop.
        rc, err = self._follow(terminal_after=10**6)
        self.assertEqual(rc, 0)
        self.assertIn('capped at 60s', err)
        self.assertIn('Stopped following the build', err)
        self.assertIn('still running', err)

    def test_uncapped_run_announces_nothing(self):
        rc, err = self._follow(
            terminal_after=3,
            capped=False,
            timeout_seconds=None,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')

    def test_explicit_timeout_elapsing_is_not_silent(self):
        # An explicit --timeout that elapses before the build finishes says
        # so on stderr, so it reads differently from a finished build. Both
        # paths go through _report_follow_stopped.
        rc, err = self._follow(
            terminal_after=10**6,
            capped=False,
            timeout_seconds=30,
            explicit=True,
        )
        self.assertEqual(rc, 0)
        self.assertIn('Stopped following the build after 30s', err)
        self.assertIn('(--timeout)', err)
        self.assertIn('still running', err)
        # The caller's own deadline is not framed as a cap.
        self.assertNotIn('CI or agent cap', err)
        self.assertNotIn('capped at', err)

    def test_default_ceiling_is_not_attributed_to_timeout(self):
        # A build follow carries a 30-minute interactive ceiling nobody
        # asked for. Reporting that as "(--timeout)" would name a flag the
        # caller never passed.
        rc, err = self._follow(
            terminal_after=10**6,
            capped=False,
            timeout_seconds=1800,
            explicit=False,
        )
        self.assertEqual(rc, 0)
        self.assertIn('Stopped following the build after 1800s', err)
        self.assertIn('maximum follow time', err)
        self.assertNotIn('(--timeout)', err)
        # Still actionable: says how to wait longer.
        self.assertIn('Pass --timeout to wait longer', err)

    def test_no_deadline_at_all_stays_silent(self):
        # An unbounded terminal tail that ends because the build finished
        # has nothing to report.
        rc, err = self._follow(
            terminal_after=2,
            capped=False,
            timeout_seconds=None,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')


class TestBuildFollowAnnouncementViaCommand(unittest.TestCase):
    """The same rule driven through ``_execute``.

    :class:`TestBuildFollowCapAnnouncement` calls ``_follow_build``
    directly, which cannot see a notice emitted by its caller. These go
    through the whole command path, so a finished build's logs print no
    cap notice from any layer.
    """

    _PATCHES = {
        'resolve_app_name': 'resolve_app_name',
        'validate_creds': 'validate_aws_credentials',
        'api_class': 'AmplifyApiClient',
        'resolve_latest': 'resolve_deployment_latest',
        'resolve_active': 'resolve_deployment_active',
        'check_env': 'check_environment_mismatch',
        'check_sampling': 'check_sampling',
        'parse_time': 'parse_time_expression',
        'validate_range': 'validate_range',
        'resolver_class': 'LogGroupResolver',
        'retriever_class': 'CloudWatchLogRetriever',
        'printer_class': 'LogPrinter',
        'now_ms': '_now_ms',
    }

    def setUp(self):
        self.cmd = GetLogsCommand(_make_session())
        self.mocks = {}
        for name, attr in self._PATCHES.items():
            p = patch(f'awscli.customizations.amplifygen3.logs.get.{attr}')
            self.mocks[name] = p.start()
            self.addCleanup(p.stop)
        self.mocks['resolve_app_name'].return_value = 'my-app'
        deployment = {
            'DeploymentId': 'dep-1',
            'deployment_id': 'dep-1',
            'environment': 'preview',
            'cloudwatch_sampling_rate': 100,
        }
        self.mocks['resolve_latest'].return_value = [dict(deployment)]
        self.mocks['resolve_active'].return_value = [dict(deployment)]
        self.mocks['check_env'].return_value = 'preview'
        self.mocks['parse_time'].side_effect = [1000, 2000]
        self.mocks['now_ms'].return_value = 0

        self.clock = _FakeClock()
        p = patch(
            'awscli.customizations.amplifygen3.logs.get.time', self.clock
        )
        p.start()
        self.addCleanup(p.stop)
        p2 = patch.object(
            GetLogsCommand, '_drain_build_events', return_value=0
        )
        p2.start()
        self.addCleanup(p2.stop)

    def _args(self):
        args = MagicMock()
        args.env = 'preview'
        args.app = None
        args.log_type = 'build'
        args.start = None
        args.since = None
        args.end = 'now'
        args.filter = None
        args.branch_arn = None
        args.follow = True
        args.timeout = None
        args.latest = True
        args.active = False
        args.deployment_id = None
        return args

    def _run(self, terminal_after):
        calls = {'n': 0}

        def reached_terminal(*_args, **_kwargs):
            calls['n'] += 1
            return calls['n'] > terminal_after

        with (
            patch.dict('os.environ', {'CI': 'true'}, clear=True),
            patch.object(
                GetLogsCommand,
                '_build_reached_terminal',
                side_effect=reached_terminal,
            ),
            _CapturedStderr() as err,
        ):
            rc = self.cmd._execute(self._args(), _make_globals())
        return rc, err.text

    def test_finished_build_is_silent_end_to_end(self):
        rc, err = self._run(terminal_after=0)
        self.assertEqual(rc, 0)
        self.assertNotIn(
            'capped at',
            err,
            'a build that had already finished never waited, so there was '
            'nothing to cap',
        )

    def test_running_build_still_gets_the_notice_end_to_end(self):
        rc, err = self._run(terminal_after=2)
        self.assertEqual(rc, 0)
        self.assertIn('capped at', err)


class TestRolloutFollowCapNotice(unittest.TestCase):
    """``--active --follow`` during a gradual rollout, in CI.

    The rollout's deployments share one log group, so it is one tail. The
    "stopped after" notice is for a tail that ran to the deadline: one whose
    ``follow()`` raised must not claim the cap fired.
    """

    _PATCHES = {
        'resolve_app_name': 'resolve_app_name',
        'validate_creds': 'validate_aws_credentials',
        'api_class': 'AmplifyApiClient',
        'resolve_latest': 'resolve_deployment_latest',
        'resolve_active': 'resolve_deployment_active',
        'check_env': 'check_environment_mismatch',
        'check_sampling': 'check_sampling',
        'parse_time': 'parse_time_expression',
        'validate_range': 'validate_range',
        'resolver_class': 'LogGroupResolver',
        'retriever_class': 'CloudWatchLogRetriever',
        'printer_class': 'LogPrinter',
        'now_ms': '_now_ms',
    }

    def setUp(self):
        self.cmd = GetLogsCommand(_make_session())
        self.mocks = {}
        for name, attr in self._PATCHES.items():
            p = patch(f'awscli.customizations.amplifygen3.logs.get.{attr}')
            self.mocks[name] = p.start()
            self.addCleanup(p.stop)
        self.mocks['resolve_app_name'].return_value = 'my-app'
        # Two active deployments, as during a gradual rollout.
        deployments = [
            {
                'DeploymentId': f'dep-{i}',
                'deployment_id': f'dep-{i}',
                'environment': 'preview',
                'cloudwatch_sampling_rate': 100,
            }
            for i in (1, 2)
        ]
        self.mocks['resolve_active'].return_value = deployments
        self.mocks['resolve_latest'].return_value = deployments
        self.mocks['check_env'].return_value = 'preview'
        self.mocks['parse_time'].side_effect = [1000, 2000]
        self.mocks['now_ms'].return_value = 5000

        self.retriever = MagicMock()
        self.retriever.iter_events.return_value = iter([])
        self.mocks['retriever_class'].return_value = self.retriever

    def _args(self):
        args = MagicMock()
        args.env = 'preview'
        args.app = None
        args.log_type = 'runtime'
        args.start = None
        args.since = None
        args.end = 'now'
        args.filter = None
        args.branch_arn = None
        args.follow = True
        args.timeout = None
        args.latest = False
        args.active = True
        args.deployment_id = None
        return args

    def test_failed_tail_does_not_announce_a_cap(self):
        def _boom(*_a, **_k):
            raise RuntimeError('CloudWatch is unhappy')

        self.retriever.follow.side_effect = _boom
        with (
            patch.dict('os.environ', {'CI': 'true'}, clear=True),
            _CapturedStderr() as err,
        ):
            with self.assertRaises(RuntimeError):
                self.cmd._execute(self._args(), _make_globals())
        self.retriever.follow.assert_called_once()
        self.assertIn(
            'capped at 60s',
            err.text,
            'the up-front notice still applies',
        )
        self.assertNotIn(
            'Stopped following logs after',
            err.text,
            'a tail that died on error must not claim the cap fired',
        )

    def test_real_expiry_still_announces_the_cap(self):
        # The tail ran to the deadline, so the notice is correct and must
        # still be emitted.
        self.retriever.follow.side_effect = lambda *a, **k: iter([])
        real = time.monotonic

        with (
            patch.dict('os.environ', {'CI': 'true'}, clear=True),
            _CapturedStderr() as err,
            patch('awscli.customizations.amplifygen3.logs.get.time') as fake,
        ):
            fake.monotonic.side_effect = [real(), real() + 10_000]
            rc = self.cmd._execute(self._args(), _make_globals())
        self.assertEqual(rc, 0)
        self.assertIn('Stopped following logs after', err.text)


if __name__ == '__main__':
    unittest.main()
