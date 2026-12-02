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
"""Tests for the CI/agent cap on ``--follow`` / ``--watch``."""

import unittest
from types import SimpleNamespace

from awscli.customizations.amplifygen3 import ci_wait
from awscli.customizations.amplifygen3.ci_wait import (
    CI_WAIT_CAP_SECONDS,
    announce_cap,
    bounded_watch,
    explicit_timeout_seconds,
    parse_duration,
    report_cap_reached,
    resolve_wait_timeout,
    validate_timeout_argument,
    watch_budget,
)
from awscli.customizations.amplifygen3.error_category import (
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.waiter import WaitTimeout

_CI = {'CI': 'true'}
_NOT_CI = {}


class FakeClock:
    """Deterministic monotonic clock."""

    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class _Recorder:
    """Collects what would have gone to stderr."""

    def __init__(self):
        self.lines = []

    def __call__(self, text):
        self.lines.append(text)

    @property
    def text(self):
        return ''.join(self.lines)


class TestParseDuration(unittest.TestCase):
    def test_units(self):
        self.assertEqual(parse_duration('45s'), 45)
        self.assertEqual(parse_duration('5m'), 300)
        self.assertEqual(parse_duration('1h'), 3600)

    def test_surrounding_whitespace_tolerated(self):
        self.assertEqual(parse_duration('  30s '), 30)

    def test_rejects_unparseable(self):
        # A malformed --timeout is rejected locally, so it reports the
        # parameter-validation code rather than a generic failure.
        for bad in ('', None, '30', 'abc', '5d', '-1s', '1.5m'):
            with self.subTest(value=bad):
                with self.assertRaises(ValidationError) as ctx:
                    parse_duration(bad)
                self.assertEqual(
                    ctx.exception.exit_code, PARAM_VALIDATION_ERROR_RC
                )

    def test_domain_utils_rejects_unparseable_the_same_way(self):
        from awscli.customizations.amplifygen3.domain import utils

        with self.assertRaises(ValidationError):
            utils.parse_duration('5d')

    def test_domain_utils_delegates_here(self):
        # domain was the first surface with a --timeout and its callers
        # import the name from there; the grammar must stay one grammar.
        from awscli.customizations.amplifygen3.domain import utils

        self.assertEqual(utils.parse_duration('2m'), 120)
        with self.assertRaises(AmplifyError):
            utils.parse_duration('2d')


class TestWaitTimeoutStaysUnclassified(unittest.TestCase):
    """A poll deadline must not be reclassified by the exception envelope.

    ``AmplifyError.__init__`` switches ``exit_code`` to ``service_exit_code``
    when handed ``status`` or ``wire_code``, meaning "the service answered
    with an error". Every poll behind a WaitTimeout succeeded, so carrying
    the resource's status through that kwarg would both lie and silently
    move the code off the unclassified pin. It goes in ``last_status``.
    """

    def test_declares_no_exit_code_of_its_own(self):
        self.assertNotIn('exit_code', WaitTimeout.__dict__)

    def test_carrying_last_status_does_not_reclassify(self):
        e = WaitTimeout('timed out', last_status='ENABLING')
        self.assertEqual(e.last_status, 'ENABLING')
        self.assertEqual(e.exit_code, GENERAL_ERROR_RC)
        self.assertNotEqual(e.exit_code, AmplifyError.service_exit_code)

    def test_bare_construction_is_unclassified(self):
        self.assertEqual(WaitTimeout('x').exit_code, GENERAL_ERROR_RC)

    def test_last_status_is_not_the_http_status_field(self):
        # The base's ``status`` is the service's HTTP status and stays unset:
        # nothing about a poll deadline came off the wire.
        e = WaitTimeout('timed out', last_status='CREATING')
        self.assertIsNone(e.status)


class TestResolveWaitTimeout(unittest.TestCase):
    def test_not_ci_keeps_default_unbounded(self):
        self.assertEqual(
            resolve_wait_timeout(default=None, environ=_NOT_CI), (None, False)
        )

    def test_not_ci_keeps_default_timeout(self):
        self.assertEqual(
            resolve_wait_timeout(default=600, environ=_NOT_CI), (600, False)
        )

    def test_ci_caps_an_unbounded_wait(self):
        self.assertEqual(
            resolve_wait_timeout(default=None, environ=_CI),
            (CI_WAIT_CAP_SECONDS, True),
        )

    def test_ci_caps_a_long_default(self):
        self.assertEqual(
            resolve_wait_timeout(default=600, environ=_CI),
            (CI_WAIT_CAP_SECONDS, True),
        )

    def test_ci_never_lengthens_a_shorter_default(self):
        # A surface tighter than the cap keeps its own default: the cap is
        # a ceiling, not a floor.
        self.assertEqual(
            resolve_wait_timeout(default=15, environ=_CI), (15, False)
        )

    def test_ci_uses_a_surface_cap(self):
        # logs get --log-type database: its lines arrive later, so its
        # surface passes a longer cap.
        self.assertEqual(
            resolve_wait_timeout(default=None, environ=_CI, cap=120),
            (120, True),
        )

    def test_surface_cap_still_bounds_a_long_default(self):
        self.assertEqual(
            resolve_wait_timeout(default=1800, environ=_CI, cap=120),
            (120, True),
        )

    def test_surface_cap_does_not_apply_outside_ci(self):
        self.assertEqual(
            resolve_wait_timeout(default=None, environ=_NOT_CI, cap=120),
            (None, False),
        )

    def test_explicit_wins_over_a_surface_cap(self):
        self.assertEqual(
            resolve_wait_timeout(explicit=30, environ=_CI, cap=120),
            (30, False),
        )

    def test_explicit_wins_in_ci(self):
        self.assertEqual(
            resolve_wait_timeout(explicit=1800, default=600, environ=_CI),
            (1800, False),
        )

    def test_explicit_wins_outside_ci(self):
        self.assertEqual(
            resolve_wait_timeout(explicit=5, default=600, environ=_NOT_CI),
            (5, False),
        )

    def test_ci_requires_literal_true(self):
        # Same contract as every interactive prompt in the customization.
        for value in ('1', 'yes', 'on', 'false', '0', ''):
            self.assertEqual(
                resolve_wait_timeout(default=None, environ={'CI': value}),
                (None, False),
                f'CI={value!r} should not be treated as CI',
            )

    def test_ci_is_case_insensitive(self):
        for value in ('TRUE', 'True', 'tRuE'):
            self.assertEqual(
                resolve_wait_timeout(default=None, environ={'CI': value}),
                (CI_WAIT_CAP_SECONDS, True),
            )


class TestExplicitTimeoutSeconds(unittest.TestCase):
    def test_absent_flag_is_none(self):
        self.assertIsNone(explicit_timeout_seconds(SimpleNamespace()))
        self.assertIsNone(
            explicit_timeout_seconds(SimpleNamespace(timeout=None))
        )

    def test_parses_supplied_value(self):
        self.assertEqual(
            explicit_timeout_seconds(SimpleNamespace(timeout='90s')), 90
        )

    def test_propagates_parse_error(self):
        with self.assertRaises(AmplifyError):
            explicit_timeout_seconds(SimpleNamespace(timeout='nope'))


class TestValidateTimeoutArgument(unittest.TestCase):
    """The eager check the shared envelope runs for every command."""

    def test_absent_or_none_is_a_noop(self):
        validate_timeout_argument(SimpleNamespace())
        validate_timeout_argument(SimpleNamespace(timeout=None))

    def test_well_formed_value_passes(self):
        validate_timeout_argument(SimpleNamespace(timeout='30s'))

    def test_malformed_value_is_rejected(self):
        # Rejected here rather than on the wait path, so it fails even when
        # the --follow / --watch that would consume it was never passed.
        with self.assertRaises(ValidationError):
            validate_timeout_argument(SimpleNamespace(timeout='5d'))

    def test_missing_unit_is_rejected(self):
        # A bare number is refused, so the caller never loses the bound
        # they think they set.
        with self.assertRaises(ValidationError):
            validate_timeout_argument(SimpleNamespace(timeout='30'))

    def test_non_string_value_is_left_to_the_wait_path(self):
        # argparse only ever yields str or None. Anything else is a test
        # double, and must not turn every command into a 252.
        validate_timeout_argument(SimpleNamespace(timeout=object()))


class TestNotices(unittest.TestCase):
    def test_announce_names_flag_and_cap_and_override(self):
        out = _Recorder()
        announce_cap('--follow', 60, stream_write=out)
        self.assertIn('--follow', out.text)
        self.assertIn('60s', out.text)
        self.assertIn('--timeout', out.text)

    def test_report_includes_detail_and_rerun_hint(self):
        out = _Recorder()
        report_cap_reached(
            'Stopped waiting',
            60,
            detail='Still ENABLING.',
            stream_write=out,
        )
        self.assertIn('Stopped waiting after 60s', out.text)
        self.assertIn('Still ENABLING.', out.text)
        self.assertIn('Re-run', out.text)


class TestWatchBudget(unittest.TestCase):
    def _budget(self, environ, **kwargs):
        self.out = _Recorder()
        self.clock = FakeClock()
        kwargs.setdefault('default', 600)
        # resolve_wait_timeout reads the real environment, so the CI signal
        # is injected by patching the module-level detector.
        self._environ = environ
        return watch_budget(
            stream_write=self.out, _now=self.clock.now, **kwargs
        )

    def setUp(self):
        self._real = ci_wait.resolve_wait_timeout

    def tearDown(self):
        ci_wait.resolve_wait_timeout = self._real

    def _force(self, timeout, capped):
        ci_wait.resolve_wait_timeout = lambda *a, **k: (timeout, capped)

    def test_uncapped_passes_resolved_timeout_through(self):
        self._force(600, False)
        watch = self._budget(_NOT_CI)
        seen = []
        watch(lambda t: seen.append(t) or {'Status': 'ENABLED'})
        self.assertEqual(seen, [600])
        self.assertEqual(self.out.text, '')

    def test_uncapped_propagates_wait_timeout(self):
        # An explicit --timeout elapsing is the caller's own deadline and
        # keeps its hard-error behavior.
        self._force(30, False)
        watch = self._budget(_NOT_CI)
        with self.assertRaises(WaitTimeout):
            watch(lambda t: (_ for _ in ()).throw(WaitTimeout('nope')))

    def test_a_timeout_on_an_explicit_deadline_is_marked_the_callers(self):
        # The customer chose the deadline, so telemetry blames them.
        self._force(30, False)
        watch = self._budget(_NOT_CI, explicit=30)
        with self.assertRaises(WaitTimeout) as ctx:
            watch(
                lambda t: (_ for _ in ()).throw(
                    WaitTimeout('nope', last_status='ENABLING'),
                )
            )
        self.assertTrue(ctx.exception.caller_deadline)
        self.assertEqual(ctx.exception.category, CUSTOMER_ERROR)
        self.assertEqual(ctx.exception.last_status, 'ENABLING')
        self.assertEqual(str(ctx.exception), 'nope')

    def test_a_timeout_on_the_default_deadline_stays_the_services(self):
        self._force(600, False)
        watch = self._budget(_NOT_CI)
        with self.assertRaises(WaitTimeout) as ctx:
            watch(lambda t: (_ for _ in ()).throw(WaitTimeout('nope')))
        self.assertFalse(ctx.exception.caller_deadline)
        self.assertEqual(ctx.exception.category, SERVICE_ERROR)

    def test_capped_announces_once_up_front(self):
        self._force(60, True)
        watch = self._budget(_CI)
        self.assertIn('capped at 60s', self.out.text)
        before = len(self.out.lines)
        watch(lambda t: {'Status': 'ENABLED'})
        watch(lambda t: {'Status': 'ENABLED'})
        # Two successful waits add no further notices.
        self.assertEqual(len(self.out.lines), before)

    def test_capped_swallows_wait_timeout_and_reports(self):
        self._force(60, True)
        watch = self._budget(_CI)
        result = watch(
            lambda t: (_ for _ in ()).throw(
                WaitTimeout('timed out', last_status='ENABLING')
            ),
            label="Access control on 'preview'",
        )
        self.assertIsNone(result)
        self.assertIn('Stopped waiting after 60s', self.out.text)
        self.assertIn("Access control on 'preview'", self.out.text)
        self.assertIn('ENABLING', self.out.text)

    def test_capped_still_raises_a_real_failure(self):
        # A failure status is a plain AmplifyError, not a WaitTimeout, so the
        # cap must not hide an ENABLE_FAILED.
        self._force(60, True)
        watch = self._budget(_CI)
        with self.assertRaises(AmplifyError) as ctx:
            watch(
                lambda t: (_ for _ in ()).throw(
                    AmplifyError(
                        'access control failed (status ENABLE_FAILED)'
                    )
                )
            )
        self.assertNotIsInstance(ctx.exception, WaitTimeout)

    def test_one_deadline_is_shared_across_calls(self):
        # The whole point for a repeatable --env: N environments must not
        # get N caps.
        self._force(60, True)
        watch = self._budget(_CI)
        seen = []

        def wait(t):
            seen.append(t)
            self.clock.advance(t)
            raise WaitTimeout('timed out', last_status='ENABLING')

        watch(wait, label='env one')
        watch(wait, label='env two')
        # First call gets the full budget; the second finds it spent and
        # never polls, so only one timeout was ever requested.
        self.assertEqual(seen, [60])
        self.assertEqual(self.out.text.count('Stopped waiting'), 2)

    def test_capped_out_starts_false_and_latches_on_a_cap(self):
        # Multi-env commands aggregate through run_multi_env, which only
        # knows success from failure, so they read this flag to report the
        # in-progress state instead of 0.
        self._force(60, True)
        watch = self._budget(_CI)
        self.assertFalse(watch.capped_out)
        watch(lambda t: {'Status': 'ENABLED'})
        self.assertFalse(
            watch.capped_out, 'a wait that reached a terminal status'
        )
        watch(
            lambda t: (_ for _ in ()).throw(WaitTimeout('x', last_status='E'))
        )
        self.assertTrue(watch.capped_out)
        # Latches: a later success must not clear it, or the command would
        # report success while an earlier environment is still settling.
        watch(lambda t: {'Status': 'ENABLED'})
        self.assertTrue(watch.capped_out)

    def test_capped_out_stays_false_when_not_capped(self):
        self._force(600, False)
        watch = self._budget(_NOT_CI)
        watch(lambda t: {'Status': 'ENABLED'})
        self.assertFalse(watch.capped_out)

    def test_capped_out_set_when_budget_already_spent(self):
        self._force(60, True)
        watch = self._budget(_CI)

        def burn(t):
            self.clock.advance(t)
            raise WaitTimeout('timed out', last_status='ENABLING')

        watch(burn, label='env one')
        watch(
            lambda t: self.fail('must not poll on a spent budget'),
            label='env two',
        )
        self.assertTrue(watch.capped_out)

    def test_later_call_gets_only_remaining_budget(self):
        self._force(60, True)
        watch = self._budget(_CI)
        seen = []

        def wait(t):
            seen.append(t)
            self.clock.advance(25)
            return {'Status': 'ENABLED'}

        watch(wait)
        watch(wait)
        watch(wait)
        self.assertEqual(seen, [60, 35, 10])

    def test_remaining_never_exceeds_the_cap_on_a_coarse_clock(self):
        # On a clock that has not ticked between the first and second
        # call (Windows' time.monotonic() before Python 3.13 has ~15.6ms
        # resolution), remaining is (t0 + cap) - t0, which float rounding
        # can push past the cap: t0 = 452.007 gives 60.00000000000006.
        self._force(60, True)
        watch = self._budget(_CI)
        self.clock.t = 452.007
        seen = []

        def wait(t):
            seen.append(t)
            return {'Status': 'ENABLED'}

        watch(wait)
        watch(wait)
        for t in seen:
            self.assertLessEqual(t, 60)
        self.assertEqual(seen, sorted(seen, reverse=True))


class TestBoundedWatch(unittest.TestCase):
    def setUp(self):
        self._real = ci_wait.resolve_wait_timeout

    def tearDown(self):
        ci_wait.resolve_wait_timeout = self._real

    def test_returns_response_on_success(self):
        ci_wait.resolve_wait_timeout = lambda *a, **k: (600, False)
        out = _Recorder()
        result = bounded_watch(
            lambda t: {'Status': 'ACTIVE'},
            stream_write=out,
        )
        self.assertEqual(result, {'Status': 'ACTIVE'})

    def test_returns_none_when_cap_fires(self):
        ci_wait.resolve_wait_timeout = lambda *a, **k: (60, True)
        out = _Recorder()
        result = bounded_watch(
            lambda t: (_ for _ in ()).throw(
                WaitTimeout('timed out', last_status='CREATING')
            ),
            label="Connector 'c1'",
            stream_write=out,
        )
        self.assertIsNone(result)
        self.assertIn('CREATING', out.text)


if __name__ == '__main__':
    unittest.main()
