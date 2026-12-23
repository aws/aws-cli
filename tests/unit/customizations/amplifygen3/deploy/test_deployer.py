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
import re
import unittest
from unittest.mock import MagicMock, call, patch

from awscli.customizations.amplifygen3.deploy import deployer as _deployer_mod
from awscli.customizations.amplifygen3.deploy.deployer import (
    ALIAS_FALLBACK_NOTE,
    MAX_ATTEMPTS,
    URL_PENDING_NOTE,
    URL_PENDING_PLACEHOLDER,
    AmplifyDeployer,
    deployment_watch_hint,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AmplifyThrottledError,
    DeploymentFailedError,
)
from awscli.customizations.amplifygen3.error_category import (
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exit_codes import GENERAL_ERROR_RC
from awscli.customizations.amplifygen3.waiter import WaitTimeout


# The deployer's wait loop has an inner busy-spin tied to wall-clock
# time:
#
#   sleep_until = time.monotonic() + POLL_DELAY_SECONDS
#   while time.monotonic() < sleep_until:
#       ...
#       time.sleep(min(PROGRESS_TICK_SECONDS, max(0.0, remaining)))
#
# The tests patch ``time.sleep`` to a no-op, but they cannot
# practically patch ``time.monotonic`` -- it's used elsewhere by
# ``unittest`` / ``logging`` / etc. With sleep mocked but monotonic
# real, the inner loop becomes a CPU-bound busy spin that lasts
# ``POLL_DELAY_SECONDS`` of wall clock per outer iteration. With
# 18 tests and an outer loop bounded by ``MAX_ATTEMPTS = 360``,
# the suite hangs for tens of minutes.
#
# Pinning ``POLL_DELAY_SECONDS`` and ``PROGRESS_TICK_SECONDS`` to 0
# at the module level collapses the inner ``while time.monotonic()
# < sleep_until`` to "exit immediately" without changing any
# behavior the tests assert on (status transitions, max-attempts
# count, terminal-state handling). The patcher is active for the
# lifetime of the module so every test in the file benefits.
_TIMING_PATCHES = []


def setUpModule():
    patches = [
        patch.object(_deployer_mod, 'POLL_DELAY_SECONDS', 0),
        patch.object(_deployer_mod, 'PROGRESS_TICK_SECONDS', 0),
    ]
    for p in patches:
        p.start()
        _TIMING_PATCHES.append(p)


def tearDownModule():
    while _TIMING_PATCHES:
        _TIMING_PATCHES.pop().stop()


def _make_deployer():
    api = MagicMock()
    # The pre-existing tests in this module were authored before the
    # SUCCEEDED branch grew an alias-URL lookup. They assert about the
    # deployment-scoped DomainName (the original printed URL). With a
    # bare MagicMock, ``api.get_environment_alias(...)`` would return a MagicMock
    # whose ``.get('Url')`` is also a MagicMock -- truthy, but unrelated
    # to DomainName. Returning ``{}`` here drives ``_resolve_success_url``
    # down the documented "alias missing Url -> fall back to DomainName"
    # branch, preserving the original test semantics. The new alias-URL
    # tests (task 9.10) override this default per-test as needed.
    api.get_environment_alias.return_value = {}
    # The region the deploy ran in: the console link is to that region's console.
    api.region_name = 'us-east-2'
    return AmplifyDeployer(api), api


def _deployment(
    status,
    domain='d-abc123.my-app.example.com',
    environment='preview',
    deployment_id='d-abc123',
    status_reason=None,
    status_reason_code=None,
):
    result = {
        'DeploymentId': deployment_id,
        'Status': status,
        'DomainName': domain,
        'EnvironmentName': environment,
    }
    if status_reason is not None:
        result['StatusReason'] = status_reason
    if status_reason_code is not None:
        result['StatusReasonCode'] = status_reason_code
    return result


class TestSuccessfulDeployment(unittest.TestCase):
    def _run_sequence(self, statuses):
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = [_deployment(s) for s in statuses]
        with patch('time.sleep'), patch('sys.stdout') as mock_stdout:
            result = deployer.wait_for_deployment(
                'my-app', 'd-abc123', environment='preview'
            )
        return result, api, mock_stdout

    def test_returns_deployment_dict_on_succeeded(self):
        result, _, _ = self._run_sequence(['IN_PROGRESS', 'SUCCEEDED'])
        self.assertEqual(result['Status'], 'SUCCEEDED')
        self.assertEqual(result['DeploymentId'], 'd-abc123')

    def test_polls_get_deployment_for_each_status(self):
        _, api, _ = self._run_sequence(['IN_PROGRESS', 'SUCCEEDED'])
        self.assertEqual(api.get_deployment.call_count, 2)
        api.get_deployment.assert_called_with('my-app', 'preview', 'd-abc123')

    def test_prints_visit_url_on_success(self):
        _, _, mock_stdout = self._run_sequence(['SUCCEEDED'])
        written = ''.join(
            call.args[0] for call in mock_stdout.write.call_args_list
        )
        # get_environment_alias returns {} in these tests, so the
        # deployment-scoped DomainName is shown.
        self.assertIn('d-abc123.my-app.example.com', written)

    def test_url_is_never_a_locally_constructed_host(self):
        """The ``Visit:`` line only ever shows a service-published URL.

        The CLI never builds a host such as ``https://<env>.<app>.<stage
        domain>`` when the alias lookup comes up empty: that host is not
        what the service publishes and does not resolve in DNS. Negatives
        are scoped to the ``Visit:`` line so the
        ``Monitor:`` console URL (which legitimately includes
        ``/preview/`` and ``/d-abc123/`` path segments) doesn't trip
        them."""
        _, _, mock_stdout = self._run_sequence(['SUCCEEDED'])
        written = ''.join(
            call.args[0] for call in mock_stdout.write.call_args_list
        )
        visit_line = next(
            line
            for line in written.splitlines()
            if line.lstrip().startswith('Visit:')
        )
        self.assertIn('d-abc123.my-app.example.com', visit_line)
        self.assertNotIn('preview.my-app', visit_line)
        self.assertNotIn('/preview/', visit_line)
        self.assertNotIn('/d-abc123/', visit_line)

    def test_prints_success_header_with_deployment_and_environment(self):
        _, _, mock_stdout = self._run_sequence(['SUCCEEDED'])
        written = ''.join(
            call.args[0] for call in mock_stdout.write.call_args_list
        )
        self.assertIn(
            'DeploymentID d-abc123 created in Environment preview!', written
        )

    def test_prints_monitor_console_url_on_success(self):
        _, _, mock_stdout = self._run_sequence(['SUCCEEDED'])
        written = ''.join(
            call.args[0] for call in mock_stdout.write.call_args_list
        )
        self.assertIn('Monitor:  ', written)
        # The console URL is built from app / environment / deployment id
        # against the console host.
        self.assertIn(
            'https://us-east-2.console.aws.amazon.com'
            '/amplifygen3/apps/my-app/deployments/preview/d-abc123',
            written,
        )

    def test_the_console_url_is_for_the_region_the_deploy_ran_in(self):
        for region in ('us-east-1', 'eu-west-1'):
            with self.subTest(region=region):
                deployer, api = _make_deployer()
                api.region_name = region
                api.get_deployment.side_effect = [_deployment('SUCCEEDED')]
                with patch('sys.stdout') as mock_stdout:
                    deployer.wait_for_deployment(
                        'my-app', 'd-abc123', 'preview'
                    )
                written = ''.join(
                    c.args[0] for c in mock_stdout.write.call_args_list
                )
                self.assertIn(
                    f'https://{region}.console.aws.amazon.com'
                    '/amplifygen3/apps/my-app/deployments/preview/d-abc123',
                    written,
                )

    def test_prints_status_transitions_to_stdout(self):
        _, _, mock_stdout = self._run_sequence(['IN_PROGRESS', 'SUCCEEDED'])
        written = ''.join(
            call.args[0] for call in mock_stdout.write.call_args_list
        )
        self.assertIn('In progress', written)
        self.assertIn('succeeded', written)

    def test_does_not_reprint_status_when_unchanged(self):
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = [
            _deployment('IN_PROGRESS'),
            _deployment('IN_PROGRESS'),
            _deployment('SUCCEEDED'),
        ]
        with patch('time.sleep'), patch('sys.stdout') as mock_stdout:
            deployer.wait_for_deployment(
                'my-app', 'd-abc123', environment='preview'
            )
        written_lines = [
            call.args[0]
            for call in mock_stdout.write.call_args_list
            if 'In progress' in call.args[0]
        ]
        self.assertEqual(len(written_lines), 1)

    def test_sleeps_between_polls(self):
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = [
            _deployment('IN_PROGRESS'),
            _deployment('SUCCEEDED'),
        ]
        # This test specifically exercises the inner sleep-slice
        # loop, so it needs the production timing constants. The
        # module-level setUpModule pins them to 0 to keep the rest
        # of the suite snappy; restore them here.
        #
        # The clock is a fake that advances only when the code sleeps,
        # which is what a monotonic clock does from the caller's point of
        # view. Deliberately NOT a fixed list of readings: this loop is
        # not the only thing that reads the clock (the wait's own start
        # time, each phase change, the terminal line), so a list would
        # pin the number of unrelated reads and break on any change that
        # times something new. With the ticker off, the loop sleeps the
        # whole remaining interval, which lands exactly on `sleep_until`
        # and ends the slice loop -- so one sleep per poll interval.
        clock = {'now': 0.0}

        def fake_sleep(seconds):
            clock['now'] += seconds

        with (
            patch.object(_deployer_mod, 'POLL_DELAY_SECONDS', 5),
            patch.object(
                _deployer_mod,
                'PROGRESS_TICK_SECONDS',
                3,
            ),
            patch(
                'awscli.customizations.amplifygen3.deploy.deployer.'
                'time.monotonic',
                side_effect=lambda: clock['now'],
            ),
            patch('time.sleep', side_effect=fake_sleep) as mock_sleep,
            patch('sys.stdout'),
        ):
            deployer.wait_for_deployment(
                'my-app', 'd-abc123', environment='preview'
            )
        self.assertEqual(mock_sleep.call_count, 1)
        self.assertEqual(mock_sleep.call_args_list[0].args[0], 5)

    def test_no_domain_name_and_no_alias_prints_na_not_a_guessed_host(self):
        # With neither a DomainName nor a published alias there is no URL
        # the service has vouched for. N/A is printed rather than a
        # locally constructed host that would not resolve.
        deployer, api = _make_deployer()
        api.get_deployment.return_value = {
            'DeploymentId': 'd-abc123',
            'Status': 'SUCCEEDED',
            'DomainName': '',
            'EnvironmentName': 'preview',
        }
        with patch('time.sleep'), patch('sys.stdout') as mock_stdout:
            deployer.wait_for_deployment(
                'my-app', 'd-abc123', environment='preview'
            )
        written = ''.join(
            call.args[0] for call in mock_stdout.write.call_args_list
        )
        self.assertIn('Visit:    N/A\n', written)


class TestProgressSpinner(unittest.TestCase):
    """The TTY progress ticker renders an in-place spinner (single line
    redrawn via carriage return) rather than one appended line per tick."""

    def _make_ticker_deployer(self):
        api = MagicMock()
        api.get_environment_alias.return_value = {}
        return AmplifyDeployer(api, progress_ticker_enabled=True), api

    def test_render_spinner_redraws_single_line_without_newline(self):
        deployer, _ = self._make_ticker_deployer()
        with patch('sys.stdout') as mock_stdout:
            deployer._render_spinner('IN_PROGRESS')
            deployer._render_spinner('IN_PROGRESS')
        writes = [c.args[0] for c in mock_stdout.write.call_args_list]
        # Every frame starts with a carriage return and carries no
        # newline, so frames overwrite one another in place.
        self.assertTrue(all(w.startswith('\r') for w in writes))
        self.assertTrue(all('\n' not in w for w in writes))
        self.assertTrue(all('In progress...' in w for w in writes))
        # Consecutive frames advance through the spinner frame set.
        self.assertIn('|', writes[0])
        self.assertIn('/', writes[1])

    def test_render_spinner_uses_queued_label_for_queued_state(self):
        deployer, _ = self._make_ticker_deployer()
        with patch('sys.stdout') as mock_stdout:
            deployer._render_spinner('QUEUED')
        written = mock_stdout.write.call_args_list[0].args[0]
        self.assertIn('Queued...', written)

    def test_clear_spinner_line_erases_with_carriage_returns(self):
        deployer, _ = self._make_ticker_deployer()
        with patch('sys.stdout') as drawn:
            deployer._render_spinner('IN_PROGRESS')
        line = drawn.write.call_args_list[0].args[0].lstrip('\r')
        with patch('sys.stdout') as mock_stdout:
            deployer._clear_spinner_line()
        written = mock_stdout.write.call_args_list[0].args[0]
        self.assertTrue(written.startswith('\r'))
        self.assertTrue(written.endswith('\r'))
        self.assertEqual(written.strip('\r'), ' ' * len(line))

    def test_in_progress_not_printed_as_appended_line_when_ticker_on(self):
        # With the ticker enabled the static "  In progress...\n" line is
        # suppressed -- progress is conveyed solely by the spinner.
        deployer, api = self._make_ticker_deployer()
        api.get_deployment.side_effect = [
            _deployment('IN_PROGRESS'),
            _deployment('SUCCEEDED'),
        ]
        import itertools

        mono = itertools.chain(
            [0.0, 0.0, 0.0, 0.0, 0.0], itertools.repeat(1000.0)
        )
        with (
            patch.object(_deployer_mod, 'POLL_DELAY_SECONDS', 5),
            patch(
                'awscli.customizations.amplifygen3.deploy.deployer.'
                'time.monotonic',
                side_effect=lambda: next(mono),
            ),
            patch('time.sleep'),
            patch('sys.stdout') as mock_stdout,
        ):
            deployer.wait_for_deployment(
                'my-app', 'd-abc123', environment='preview'
            )
        writes = [c.args[0] for c in mock_stdout.write.call_args_list]
        # No appended static in-progress line.
        self.assertNotIn('  In progress...\n', writes)
        # A spinner frame was drawn in place, and the terminal summary
        # still shows the success line.
        self.assertTrue(
            any(w.startswith('\r') and 'In progress...' in w for w in writes)
        )
        joined = ''.join(writes)
        self.assertIn('Deployment succeeded!', joined)
        # The spinner line was cleared before the success output.
        self.assertTrue(
            any(set(w) <= {'\r', ' '} and '\r' in w for w in writes)
        )

    def test_spinner_line_cleared_before_timeout_error(self):
        # When the poll loop exhausts MAX_ATTEMPTS with an active
        # spinner, the spinner line must be erased before the timeout
        # AmplifyError is raised so the last frame doesn't garble the
        # terminal ahead of the error message.
        deployer, api = self._make_ticker_deployer()
        api.get_deployment.return_value = _deployment('IN_PROGRESS')
        import itertools

        mono = itertools.chain(
            [0.0, 0.0, 0.0, 0.0, 0.0], itertools.repeat(1000.0)
        )
        with (
            patch.object(_deployer_mod, 'MAX_ATTEMPTS', 1),
            patch.object(_deployer_mod, 'POLL_DELAY_SECONDS', 5),
            patch(
                'awscli.customizations.amplifygen3.deploy.deployer.'
                'time.monotonic',
                side_effect=lambda: next(mono),
            ),
            patch('time.sleep'),
            patch('sys.stdout') as mock_stdout,
        ):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIn('timed out', str(ctx.exception).lower())
        writes = [c.args[0] for c in mock_stdout.write.call_args_list]
        # A spinner frame was drawn, and a clear-line write (only \r and
        # spaces) was emitted before the error propagated.
        self.assertTrue(
            any(w.startswith('\r') and 'In progress...' in w for w in writes)
        )
        self.assertTrue(
            any(set(w) <= {'\r', ' '} and '\r' in w for w in writes)
        )


class TestFailedDeployment(unittest.TestCase):
    def test_raises_amplify_error_on_failed_status(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'FAILED', status_reason='Build command exited with code 1'
        )
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIn('Build command exited with code 1', str(ctx.exception))

    def test_failure_reason_included_in_error_message(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'FAILED', status_reason='Out of memory'
        )
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIn('Out of memory', str(ctx.exception))

    def test_status_reason_code_included_in_error_message(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'FAILED',
            status_reason='Build command exited with code 1',
            status_reason_code='BUILD_FAILED',
        )
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        message = str(ctx.exception)
        self.assertIn('Build command exited with code 1', message)
        self.assertIn('StatusReasonCode: BUILD_FAILED', message)

    def test_terminal_failure_stays_unclassified(self):
        # A terminal FAILED is most often the customer's own build, so
        # neither 245 ("not the caller's fault") nor a caller-fault code
        # is honest without splitting on StatusReasonCode. Until that
        # split is agreed, the code stays unclassified. This test exists
        # so the choice cannot be changed silently.
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'FAILED',
            status_reason='Build command exited with code 1',
            status_reason_code='BUILD_FAILED',
        )
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIs(type(ctx.exception), DeploymentFailedError)
        self.assertEqual(ctx.exception.exit_code, GENERAL_ERROR_RC)

    def test_terminal_failure_is_attributed_by_status_reason_code(self):
        # The exit code stays unclassified (above); telemetry still splits
        # the customer's own build from a failure inside the service.
        cases = {
            'BUILD_FAILED': CUSTOMER_ERROR,
            'GIT_CLONE_FAILED': CUSTOMER_ERROR,
            'ROLE_NOT_ASSUMABLE': CUSTOMER_ERROR,
            'INTERNAL_SERVICE_ERROR': SERVICE_ERROR,
            'SOURCE_DOWNLOAD_FAILED': SERVICE_ERROR,
            'A_CODE_ADDED_LATER': SERVICE_ERROR,
            None: SERVICE_ERROR,
        }
        for reason_code, category in cases.items():
            with self.subTest(reason_code=reason_code):
                deployer, api = _make_deployer()
                api.get_deployment.return_value = _deployment(
                    'FAILED',
                    status_reason='It failed',
                    status_reason_code=reason_code,
                )
                with patch('time.sleep'), patch('sys.stdout'):
                    with self.assertRaises(AmplifyError) as ctx:
                        deployer.wait_for_deployment(
                            'my-app', 'd-abc123', environment='preview'
                        )
                self.assertEqual(ctx.exception.category, category)

    def test_status_reason_code_omitted_when_absent_from_error_message(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'FAILED', status_reason='Out of memory'
        )
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertNotIn('StatusReasonCode', str(ctx.exception))

    def test_status_reason_code_included_in_status_line(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'FAILED',
            status_reason='Build command exited with code 1',
            status_reason_code='BUILD_FAILED',
        )
        with patch('time.sleep'), patch('sys.stdout') as mock_stdout:
            with self.assertRaises(AmplifyError):
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        written = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        self.assertIn(
            '\u2717 Deployment failed. (StatusReasonCode: BUILD_FAILED)',
            written,
        )

    def test_unknown_failure_reason_falls_back_to_default(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = {
            'DeploymentId': 'd-abc123',
            'Status': 'FAILED',
            'DomainName': '',
            'EnvironmentName': 'preview',
        }
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIn('Unknown error', str(ctx.exception))

    def test_failed_after_intermediate_statuses(self):
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = [
            _deployment('IN_PROGRESS'),
            _deployment('FAILED', status_reason='Syntax error'),
        ]
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIn('Syntax error', str(ctx.exception))


_LIVE_ALIAS = {
    'AliasName': 'preview',
    'Type': 'ENVIRONMENT',
    'Url': 'https://preview.my-app.example',
    'RoutingConfig': [{'DeploymentId': 'd-live', 'Weight': 100}],
}


def _answer(method, value):
    """Make the mocked ``method`` raise ``value`` if it is an exception,
    else return it."""
    if isinstance(value, Exception):
        method.side_effect = value
    else:
        method.return_value = value


_STILL_SERVING = (
    "  The preview environment's active deployment is still d-live. "
    'Database changes this deployment committed are not undone.\n'
)


class TestMigrationFailureSaysWhatStillServes(unittest.TestCase):
    """A deployment whose migration fails says which deployment
    the environment still serves, and only when it can tell one does."""

    def _deploy(
        self,
        *,
        alias_at_create=_LIVE_ALIAS,
        alias_at_failure=None,
        reason_code='MIGRATION_FAILED',
        status='FAILED',
    ):
        """Run ``deploy``'s calls: the up-front summary, then the wait.
        ``alias_at_create`` is what the environment's alias list holds when
        the deployment is created (an exception: the read fails), and
        ``alias_at_failure`` what ``GetAlias`` reads once it has failed
        (default: the same alias). Returns ``(stdout, error, api)``."""
        deployer, api = _make_deployer()
        _answer(api.get_environment_alias, alias_at_create)
        _answer(api.get_alias, alias_at_failure or alias_at_create)
        failed = _deployment(
            status,
            status_reason='Migration 20261113170845_shared_lists '
            'failed at line 120: column t.list_id does not exist '
            '(SQLSTATE 42703).',
            status_reason_code=reason_code,
        )
        api.get_deployment.return_value = failed
        with (
            patch('time.sleep'),
            patch('sys.stdout') as mock_stdout,
            patch('sys.stderr'),
        ):
            deployer.print_deployment_summary(
                failed,
                'my-app',
                'preview',
                pending_ok=True,
            )
            with self.assertRaises(DeploymentFailedError) as ctx:
                deployer.wait_for_deployment(
                    'my-app',
                    'd-abc123',
                    environment='preview',
                )
        stdout = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        return stdout, str(ctx.exception), api

    def test_a_live_deployment_is_named_after_the_failed_status_line(self):
        stdout, error, api = self._deploy()
        self.assertRegex(
            stdout,
            r'Deployment failed\. \(StatusReasonCode: '
            r'MIGRATION_FAILED\)[^\n]*\n' + re.escape(_STILL_SERVING),
        )
        # Read when the deployment ended, not from the lookup at create.
        api.get_alias.assert_called_once_with('my-app', 'preview', 'preview')
        # The error keeps the service's reason as it was.
        self.assertNotIn('still serves', error)
        self.assertIn('(SQLSTATE 42703)', error)

    def test_a_first_deploy_has_nothing_serving_and_prints_nothing(self):
        stdout, _, api = self._deploy(alias_at_create=None)
        self.assertNotIn('still serves', stdout)
        api.get_alias.assert_not_called()

    def test_an_alias_that_routes_nothing_prints_nothing(self):
        stdout, _, _ = self._deploy(
            alias_at_create=dict(_LIVE_ALIAS, Url=None, RoutingConfig=[]),
        )
        self.assertNotIn('still serves', stdout)

    def test_an_alias_lookup_that_failed_at_create_prints_nothing(self):
        stdout, _, api = self._deploy(
            alias_at_create=AmplifyError('Rate exceeded'),
        )
        self.assertNotIn('still serves', stdout)
        api.get_alias.assert_not_called()

    def test_an_alias_read_that_fails_prints_nothing_and_still_raises(self):
        for error in (
            AmplifyError('Rate exceeded'),
            RuntimeError('credentials refresh failed'),
        ):
            with self.subTest(error=type(error).__name__):
                stdout, message, _ = self._deploy(alias_at_failure=error)
                self.assertNotIn('still serves', stdout)
                self.assertIn('(SQLSTATE 42703)', message)

    def test_an_alias_it_cannot_parse_prints_nothing_and_still_raises(self):
        for alias in (
            dict(_LIVE_ALIAS, RoutingConfig=['d-live']),
            dict(_LIVE_ALIAS, GradualRolloutState='IN_PROGRESS'),
        ):
            with self.subTest(alias=alias):
                stdout, message, _ = self._deploy(alias_at_failure=alias)
                self.assertNotIn('still serves', stdout)
                self.assertIn('(SQLSTATE 42703)', message)

    def test_another_deployments_rollout_in_progress_prints_nothing(self):
        # The alias reads stable 100 until a rollout completes, while the
        # canary already takes a share: no one deployment serves.
        stdout, _, _ = self._deploy(
            alias_at_failure=dict(
                _LIVE_ALIAS,
                GradualRolloutState={'Status': 'IN_PROGRESS'},
            )
        )
        self.assertNotIn('still serves', stdout)
        stdout, _, _ = self._deploy(
            alias_at_failure=dict(
                _LIVE_ALIAS,
                GradualRolloutState={'Status': 'COMPLETED'},
            )
        )
        self.assertIn(_STILL_SERVING, stdout)

    def test_an_alias_routing_the_failed_deployment_prints_nothing(self):
        stdout, _, _ = self._deploy(
            alias_at_failure=dict(
                _LIVE_ALIAS,
                RoutingConfig=[{'DeploymentId': 'd-abc123', 'Weight': 100}],
            )
        )
        self.assertNotIn('still serves', stdout)

    def test_other_failures_print_no_line(self):
        for status, code in (
            ('FAILED', 'BUILD_FAILED'),
            ('FAILED', None),
            ('CANCELLED', None),
        ):
            with self.subTest(status=status, code=code):
                stdout, _, api = self._deploy(
                    status=status,
                    reason_code=code,
                )
                self.assertNotIn('still serves', stdout)
                api.get_alias.assert_not_called()


class TestCancelledDeployment(unittest.TestCase):
    def test_raises_amplify_error_on_cancelled_status(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'CANCELLED', status_reason='Cancelled by user'
        )
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIn('cancelled', str(ctx.exception).lower())
        self.assertIn('Cancelled by user', str(ctx.exception))

    def test_cancelled_after_intermediate_statuses(self):
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = [
            _deployment('QUEUED'),
            _deployment('IN_PROGRESS'),
            _deployment('CANCELLED', status_reason='Stopped'),
        ]
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIn('Stopped', str(ctx.exception))


class TestExpiredDeployment(unittest.TestCase):
    def test_raises_amplify_error_on_expired_status(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'EXPIRED', status_reason='Retention window elapsed'
        )
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIn('expired', str(ctx.exception).lower())
        self.assertIn('Retention window elapsed', str(ctx.exception))


class TestPollingTimeout(unittest.TestCase):
    def test_raises_amplify_error_after_max_attempts(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment('IN_PROGRESS')
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIn('timed out', str(ctx.exception).lower())

    def test_timeout_stays_unclassified(self):
        # Not 243: CreateDeployment returned 2xx and a deployment id at
        # command.py:444 before this loop started, so delivery is known
        # and 243's "no response was received" is false. Not 245 either,
        # since nothing failed. Pinned until the contract says which
        # block a poll deadline belongs to.
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment('IN_PROGRESS')
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIs(type(ctx.exception), WaitTimeout)
        self.assertEqual(ctx.exception.exit_code, GENERAL_ERROR_RC)

    def test_polls_exactly_max_attempts_times(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment('IN_PROGRESS')
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError):
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertEqual(api.get_deployment.call_count, MAX_ATTEMPTS)

    def test_timeout_is_attributed_to_the_service(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment('IN_PROGRESS')
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertEqual(ctx.exception.category, SERVICE_ERROR)

    def test_timeout_message_mentions_30_minutes(self):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment('IN_PROGRESS')
        with patch('time.sleep'), patch('sys.stdout'):
            with self.assertRaises(AmplifyError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        self.assertIn('30 minutes', str(ctx.exception))


_THROTTLED = 'Failed to get deployment: Too Many Requests'


class TestTransientPollErrors(unittest.TestCase):
    """A poll that fails with a retryable error is retried on the next
    poll instead of ending the wait: the deployment keeps running on the
    service, so ending the wait would report a failure that did not
    happen. Any other error still ends the wait."""

    def _wait(self, deployer):
        return deployer.wait_for_deployment(
            'my-app', 'd-abc123', environment='preview'
        )

    def test_a_throttled_poll_is_retried_and_the_outcome_returned(self):
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = [
            AmplifyThrottledError(_THROTTLED),
            _deployment('IN_PROGRESS'),
            _deployment('SUCCEEDED'),
        ]
        with (
            patch('time.sleep'),
            patch('sys.stdout') as mock_stdout,
            patch('sys.stderr') as mock_stderr,
        ):
            result = self._wait(deployer)
        self.assertEqual(result['Status'], 'SUCCEEDED')
        self.assertEqual(api.get_deployment.call_count, 3)
        errors = ''.join(c.args[0] for c in mock_stderr.write.call_args_list)
        self.assertIn(f'  Transient error (retrying): {_THROTTLED}\n', errors)
        # The note goes to stderr only, so --output json's stdout stays
        # a single document.
        output = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        self.assertNotIn('Transient error', output)

    def test_a_retryable_server_error_is_retried(self):
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = [
            AmplifyError(
                'Failed to get deployment: Internal Server Error',
                retryable=True,
            ),
            _deployment('SUCCEEDED'),
        ]
        with patch('time.sleep'), patch('sys.stdout'), patch('sys.stderr'):
            result = self._wait(deployer)
        self.assertEqual(result['Status'], 'SUCCEEDED')
        self.assertEqual(api.get_deployment.call_count, 2)

    def test_an_error_that_is_not_retryable_still_ends_the_wait(self):
        for error in (
            AmplifyError('Failed to get deployment: denied', retryable=False),
            # Unknown retryability is not treated as retryable.
            AmplifyError('Failed to get deployment: unknown'),
            AmplifyResourceNotFoundError('Deployment d-abc123 not found'),
        ):
            with self.subTest(error=str(error)):
                deployer, api = _make_deployer()
                api.get_deployment.side_effect = [error]
                with (
                    patch('time.sleep'),
                    patch('sys.stdout'),
                    patch('sys.stderr') as mock_stderr,
                ):
                    with self.assertRaises(AmplifyError) as ctx:
                        self._wait(deployer)
                self.assertIs(ctx.exception, error)
                self.assertEqual(api.get_deployment.call_count, 1)
                mock_stderr.write.assert_not_called()

    def test_a_retried_poll_waits_one_poll_interval(self):
        # The retry comes one poll interval later, not at once.
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = [
            AmplifyThrottledError(_THROTTLED),
            _deployment('SUCCEEDED'),
        ]
        with (
            patch.object(_deployer_mod, 'POLL_DELAY_SECONDS', 5),
            patch('time.sleep') as mock_sleep,
            patch('sys.stdout'),
            patch('sys.stderr'),
        ):
            self._wait(deployer)
        mock_sleep.assert_any_call(5)

    def test_retried_polls_count_toward_the_30_minute_limit(self):
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = AmplifyThrottledError(_THROTTLED)
        with patch('time.sleep'), patch('sys.stdout'), patch('sys.stderr'):
            with self.assertRaises(WaitTimeout) as ctx:
                self._wait(deployer)
        self.assertEqual(api.get_deployment.call_count, MAX_ATTEMPTS)
        self.assertIn('30 minutes', str(ctx.exception))

    def test_the_spinner_line_is_cleared_before_the_note(self):
        api = MagicMock()
        api.get_environment_alias.return_value = {}
        deployer = AmplifyDeployer(api, progress_ticker_enabled=True)
        api.get_deployment.side_effect = [
            _deployment('IN_PROGRESS'),
            AmplifyThrottledError(_THROTTLED),
            _deployment('SUCCEEDED'),
        ]
        # A clock that advances 3s per read: each poll's 5s wait draws
        # one spinner frame and then ends, without a busy loop.
        clock = iter(range(0, 100000, 3))
        events = []
        with (
            patch.object(_deployer_mod, 'POLL_DELAY_SECONDS', 5),
            patch(
                'awscli.customizations.amplifygen3.deploy.deployer.'
                'time.monotonic',
                side_effect=lambda: float(next(clock)),
            ),
            patch('time.sleep'),
            patch('sys.stdout') as mock_stdout,
            patch('sys.stderr') as mock_stderr,
        ):
            mock_stdout.write.side_effect = lambda t: events.append(('out', t))
            mock_stderr.write.side_effect = lambda t: events.append(('err', t))
            self._wait(deployer)
        note = next(
            i
            for i, (s, t) in enumerate(events)
            if s == 'err' and 'Transient error' in t
        )
        clear = [
            i
            for i, (s, t) in enumerate(events)
            if s == 'out' and '\r' in t and set(t) <= {'\r', ' '}
        ]
        self.assertTrue(clear)
        self.assertLess(clear[0], note)


class TestResolveSuccessUrl(unittest.TestCase):
    """Cover the ``_resolve_success_url`` matrix on the SUCCEEDED branch
    end-to-end through ``wait_for_deployment``.

    Every case below exercises the full success path so the checks
    include the surrounding behavior — the ``Visit:    …`` line
    on stdout, the optional fallback note on stderr, and (for case f)
    the invariant that the URL line is printed on every success branch
    regardless of which URL source ``_resolve_success_url`` selected.
    """

    def _run_success(
        self,
        *,
        get_environment_alias_return=None,
        get_environment_alias_side_effect=None,
    ):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'SUCCEEDED',
            domain='d-abc123.my-app.example.com',
            environment='preview',
        )
        if get_environment_alias_side_effect is not None:
            api.get_environment_alias.side_effect = (
                get_environment_alias_side_effect
            )
        elif get_environment_alias_return is not None:
            api.get_environment_alias.return_value = (
                get_environment_alias_return
            )
        with (
            patch('time.sleep'),
            patch('sys.stdout') as mock_stdout,
            patch('sys.stderr') as mock_stderr,
        ):
            result = deployer.wait_for_deployment(
                'my-app',
                'd-abc123',
                environment='preview',
            )
        stdout = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        stderr = ''.join(c.args[0] for c in mock_stderr.write.call_args_list)
        return result, api, stdout, stderr

    # ----- (a) default success: alias URL printed -----

    def test_default_success_prints_alias_url_on_stdout(self):
        _, _, stdout, _ = self._run_success(
            get_environment_alias_return={
                'AliasName': 'preview',
                'AliasArn': 'arn:aws:amplifygen3:::alias/preview',
                'Type': 'ENVIRONMENT',
                'Url': 'https://preview.my-app.example.com',
            },
        )
        self.assertIn(
            'Visit:    https://preview.my-app.example.com\n',
            stdout,
        )
        # The alias URL replaces — does not append to — the deployment-
        # scoped DomainName.
        self.assertNotIn('d-abc123.my-app.example.com', stdout)

    def test_default_success_stderr_silent(self):
        _, _, _, stderr = self._run_success(
            get_environment_alias_return={
                'AliasName': 'preview',
                'AliasArn': 'arn:aws:amplifygen3:::alias/preview',
                'Type': 'ENVIRONMENT',
                'Url': 'https://preview.my-app.example.com',
            },
        )
        self.assertEqual(stderr, '')

    def test_default_success_calls_get_environment_alias_once(self):
        _, api, _, _ = self._run_success(
            get_environment_alias_return={
                'AliasName': 'preview',
                'AliasArn': 'arn:aws:amplifygen3:::alias/preview',
                'Type': 'ENVIRONMENT',
                'Url': 'https://preview.my-app.example.com',
            },
        )
        self.assertEqual(api.get_environment_alias.call_count, 1)
        # Resolved by (app, environment) -- no alias name is passed,
        # so the convention-dependent name is never rebuilt.
        api.get_environment_alias.assert_called_once_with('my-app', 'preview')

    def test_default_success_passes_environment_verbatim(self):
        # The environment is forwarded to get_environment_alias exactly as
        # given (no lowercasing / name rebuilding); list_aliases keys off
        # the environment name and the alias is matched by Type.
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'SUCCEEDED',
            environment='Preview',
        )
        api.get_environment_alias.return_value = {
            'AliasName': 'preview',
            'AliasArn': 'arn:aws:amplifygen3:::alias/preview',
            'Type': 'ENVIRONMENT',
            'Url': 'https://preview.my-app.example.com',
        }
        with patch('time.sleep'), patch('sys.stdout'), patch('sys.stderr'):
            deployer.wait_for_deployment(
                'my-app',
                'd-abc123',
                environment='Preview',
            )
        api.get_environment_alias.assert_called_once_with('my-app', 'Preview')

    def test_no_leader_alias_yet_falls_back_to_domain_name(self):
        # First-deploy case: the environment has no leader alias yet, so
        # get_environment_alias returns None. The deployment-scoped
        # DomainName is shown, with the fallback note explaining the
        # substitution.
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'SUCCEEDED',
            environment='preview',
        )
        api.get_environment_alias.return_value = None
        with (
            patch('time.sleep'),
            patch('sys.stdout') as mock_stdout,
            patch('sys.stderr') as mock_stderr,
        ):
            deployer.wait_for_deployment(
                'my-app',
                'd-abc123',
                environment='preview',
            )
        stdout = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        stderr = ''.join(c.args[0] for c in mock_stderr.write.call_args_list)
        self.assertIn('Visit:    d-abc123.my-app.example.com\n', stdout)
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)

    # ----- (b) the alias is consulted on every success branch -----

    def test_success_always_consults_the_environment_alias(self):
        # The removed --no-promote flag was the only branch that skipped
        # GetAlias; every success path now resolves the alias.
        _, api, _, _ = self._run_success(
            get_environment_alias_return={
                'AliasName': 'preview',
                'Url': 'https://preview.my-app.example.com',
            },
        )
        api.get_environment_alias.assert_called_once_with('my-app', 'preview')

    # ----- (c) AmplifyResourceNotFoundError -> deployment DomainName -----

    _DOMAIN_URL = 'd-abc123.my-app.example.com'

    def test_alias_not_found_prints_domain_name_on_stdout(self):
        _, _, stdout, _ = self._run_success(
            get_environment_alias_side_effect=AmplifyResourceNotFoundError(
                "Alias 'preview' not found for app 'my-app' / "
                "environment 'preview'."
            ),
        )
        self.assertIn(f'Visit:    {self._DOMAIN_URL}\n', stdout)

    def test_alias_not_found_writes_fallback_note(self):
        # DomainName is a real host but not the environment URL, so the
        # substitution is explained on stderr.
        _, _, _, stderr = self._run_success(
            get_environment_alias_side_effect=AmplifyResourceNotFoundError(
                "Alias 'preview' not found for app 'my-app' / "
                "environment 'preview'."
            ),
        )
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)

    def test_alias_not_found_returns_deployment_dict(self):
        result, _, _, _ = self._run_success(
            get_environment_alias_side_effect=AmplifyResourceNotFoundError(
                "Alias 'preview' not found for app 'my-app' / "
                "environment 'preview'."
            ),
        )
        # Server-side deploy already SUCCEEDED — never re-raise on a
        # GetAlias error path.
        self.assertEqual(result['Status'], 'SUCCEEDED')
        self.assertEqual(result['DeploymentId'], 'd-abc123')

    # ----- (d) other GetAlias AmplifyErrors -> same DomainName fallback -----

    def test_bad_request_falls_back_to_domain_name(self):
        result, _, stdout, stderr = self._run_success(
            get_environment_alias_side_effect=AmplifyError(
                'Failed to get alias: BadRequestException: invalid alias'
            ),
        )
        self.assertIn(f'Visit:    {self._DOMAIN_URL}\n', stdout)
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)
        self.assertEqual(result['Status'], 'SUCCEEDED')

    def test_access_denied_falls_back_to_domain_name(self):
        result, _, stdout, stderr = self._run_success(
            get_environment_alias_side_effect=AmplifyError(
                'Failed to get alias: AccessDeniedException: no perm'
            ),
        )
        self.assertIn(f'Visit:    {self._DOMAIN_URL}\n', stdout)
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)
        self.assertEqual(result['Status'], 'SUCCEEDED')

    def test_too_many_requests_falls_back_to_domain_name(self):
        result, _, stdout, stderr = self._run_success(
            get_environment_alias_side_effect=AmplifyError(
                'Failed to get alias: TooManyRequestsException: slow down'
            ),
        )
        self.assertIn(f'Visit:    {self._DOMAIN_URL}\n', stdout)
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)
        self.assertEqual(result['Status'], 'SUCCEEDED')

    def test_internal_failure_falls_back_to_domain_name(self):
        result, _, stdout, stderr = self._run_success(
            get_environment_alias_side_effect=AmplifyError(
                'Failed to get alias: InternalFailureException: kaboom'
            ),
        )
        self.assertIn(f'Visit:    {self._DOMAIN_URL}\n', stdout)
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)
        self.assertEqual(result['Status'], 'SUCCEEDED')

    # ----- (e) GetAlias success but Url missing/empty -> same as (c) -----

    def test_alias_success_with_missing_url_falls_back(self):
        _, _, stdout, stderr = self._run_success(
            get_environment_alias_return={
                'AliasName': 'preview',
                'AliasArn': 'arn:aws:amplifygen3:::alias/preview',
                'Type': 'ENVIRONMENT',
                # No 'Url' key — optional in the smithy contract.
            },
        )
        self.assertIn(f'Visit:    {self._DOMAIN_URL}\n', stdout)
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)

    def test_alias_success_with_empty_url_falls_back(self):
        _, _, stdout, stderr = self._run_success(
            get_environment_alias_return={
                'AliasName': 'preview',
                'AliasArn': 'arn:aws:amplifygen3:::alias/preview',
                'Type': 'ENVIRONMENT',
                'Url': '',
            },
        )
        self.assertIn(f'Visit:    {self._DOMAIN_URL}\n', stdout)
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)

    def test_no_branch_ever_prints_a_locally_constructed_host(self):
        """No fallback branch builds a hostname from the
        app/environment names."""
        cases = [
            {'get_environment_alias_return': {'Type': 'ENVIRONMENT'}},
            {'get_environment_alias_return': None},
            {
                'get_environment_alias_side_effect': AmplifyResourceNotFoundError(
                    'missing'
                )
            },
            {
                'get_environment_alias_side_effect': AmplifyError(
                    'Failed to get alias: BadRequestException: x'
                )
            },
        ]
        for case in cases:
            with self.subTest(**{k: str(v) for k, v in case.items()}):
                _, _, stdout, _ = self._run_success(**case)
                visit_line = next(
                    line
                    for line in stdout.splitlines()
                    if line.lstrip().startswith('Visit:')
                )
                self.assertNotIn('preview.my-app', visit_line)

    # ----- (f) the existing console-link line (the ``Visit:`` line on
    # stdout) is printed on every success branch regardless of which URL
    # source ``_resolve_success_url`` selected. -----

    def test_url_line_printed_on_alias_url_branch(self):
        _, _, stdout, _ = self._run_success(
            get_environment_alias_return={
                'AliasName': 'preview',
                'AliasArn': 'arn:aws:amplifygen3:::alias/preview',
                'Type': 'ENVIRONMENT',
                'Url': 'https://preview.my-app.example.com',
            },
        )
        self.assertIn('Visit:    ', stdout)

    def test_url_line_printed_on_alias_not_found_branch(self):
        _, _, stdout, _ = self._run_success(
            get_environment_alias_side_effect=AmplifyResourceNotFoundError(
                'missing'
            ),
        )
        self.assertIn('Visit:    ', stdout)

    def test_url_line_printed_on_generic_amplify_error_branch(self):
        _, _, stdout, _ = self._run_success(
            get_environment_alias_side_effect=AmplifyError(
                'Failed to get alias: BadRequestException: invalid'
            ),
        )
        self.assertIn('Visit:    ', stdout)

    def test_url_line_printed_on_empty_url_branch(self):
        _, _, stdout, _ = self._run_success(
            get_environment_alias_return={
                'AliasName': 'preview',
                'AliasArn': 'arn:aws:amplifygen3:::alias/preview',
                'Type': 'ENVIRONMENT',
                'Url': '',
            },
        )
        self.assertIn('Visit:    ', stdout)

    # ----- (g) defense-in-depth: None / empty environment skips the
    # ``get_environment_alias`` lookup instead of crashing the
    # post-success path. The argparse table defaults ``--env`` to
    # ``preview``, so this branch should not normally fire; the guard
    # (``if not environment``) exists so a missing env never reaches the
    # alias lookup. To prove the guard short-circuits, the lookup is
    # wired to raise -- if it were ever called, the (non-AmplifyError)
    # exception would escape ``_resolve_success_url`` and crash the CLI
    # after a SUCCEEDED deployment. -----

    def _run_success_with_environment(self, environment):
        deployer, api = _make_deployer()
        api.get_deployment.return_value = _deployment(
            'SUCCEEDED',
            domain='d-abc123.my-app.example.com',
            environment='preview',
        )
        # Wire the alias lookup to raise so that, if the ``if not
        # environment`` guard failed to short-circuit, this non-AmplifyError
        # would surface instead of the fallback -- proving the guard runs
        # before the lookup.
        api.get_environment_alias.side_effect = TypeError(
            'lookup should not be called for a missing environment'
        )
        with (
            patch('time.sleep'),
            patch('sys.stdout') as mock_stdout,
            patch('sys.stderr') as mock_stderr,
        ):
            result = deployer.wait_for_deployment(
                'my-app',
                'd-abc123',
                environment=environment,
            )
        stdout = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        stderr = ''.join(c.args[0] for c in mock_stderr.write.call_args_list)
        return result, api, stdout, stderr

    def test_none_environment_falls_back_without_calling_get_environment_alias(
        self,
    ):
        result, api, stdout, stderr = self._run_success_with_environment(None)
        api.get_environment_alias.assert_not_called()
        self.assertEqual(result['Status'], 'SUCCEEDED')
        self.assertIn('Visit:    d-abc123.my-app.example.com', stdout)
        # Header omits the ``in Environment …`` segment when the
        # environment is missing — defense-in-depth so we never print
        # ``in Environment None!`` or ``in Environment !``.
        self.assertIn('DeploymentID d-abc123 created!', stdout)
        self.assertNotIn('Environment None', stdout)
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)

    def test_empty_environment_falls_back_without_calling_get_environment_alias(
        self,
    ):
        result, api, stdout, stderr = self._run_success_with_environment('')
        api.get_environment_alias.assert_not_called()
        self.assertEqual(result['Status'], 'SUCCEEDED')
        self.assertIn('Visit:    d-abc123.my-app.example.com', stdout)
        self.assertIn('DeploymentID d-abc123 created!', stdout)
        self.assertNotIn('in Environment', stdout)
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)


class TestPrintDeploymentSummaryReturnValue(unittest.TestCase):
    """``print_deployment_summary`` returns whether a usable URL was
    printed, and honors ``pending_ok`` for the first-deploy case where no
    URL is available at creation time.
    """

    def _summary(
        self,
        deployment,
        *,
        environment='preview',
        pending_ok=False,
        get_environment_alias_return=None,
        get_environment_alias_side_effect=None,
    ):
        deployer, api = _make_deployer()
        if get_environment_alias_side_effect is not None:
            api.get_environment_alias.side_effect = (
                get_environment_alias_side_effect
            )
        elif get_environment_alias_return is not None:
            api.get_environment_alias.return_value = (
                get_environment_alias_return
            )
        with (
            patch('sys.stdout') as mock_stdout,
            patch('sys.stderr') as mock_stderr,
        ):
            announced = deployer.print_deployment_summary(
                deployment,
                'my-app',
                environment,
                pending_ok=pending_ok,
            )
        stdout = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        stderr = ''.join(c.args[0] for c in mock_stderr.write.call_args_list)
        return announced, stdout, stderr

    def test_returns_true_when_alias_url_available(self):
        announced, stdout, _ = self._summary(
            {'DeploymentId': 'd-1', 'DomainName': 'd-1.my-app.example.com'},
            get_environment_alias_return={
                'Url': 'https://preview.my-app.example.com'
            },
        )
        self.assertTrue(announced)
        self.assertIn('Visit:    https://preview.my-app.example.com\n', stdout)

    def test_returns_false_and_prints_placeholder_when_alias_missing(self):
        # First deploy: the environment URL is not published yet. Nothing
        # is guessed and nothing provisional is shown -- the placeholder
        # goes out and ``announced`` is False so the caller announces the
        # real URL after the deploy completes.
        announced, stdout, stderr = self._summary(
            {'DeploymentId': 'd-1', 'DomainName': ''},
            pending_ok=True,
            get_environment_alias_side_effect=AmplifyResourceNotFoundError(
                'missing'
            ),
        )
        self.assertFalse(announced)
        self.assertIn(f'Visit:    {URL_PENDING_PLACEHOLDER}\n', stdout)
        self.assertIn(URL_PENDING_NOTE, stderr)

    def test_withholds_domain_name_up_front_when_alias_not_published(self):
        # DomainName is real but is not the environment URL, so showing it
        # up front would be superseded by a different URL on completion.
        # Under pending_ok the placeholder wins.
        announced, stdout, stderr = self._summary(
            {'DeploymentId': 'd-1', 'DomainName': 'd-1.my-app.example.com'},
            pending_ok=True,
            get_environment_alias_return={'Type': 'ENVIRONMENT'},
        )
        self.assertFalse(announced)
        self.assertIn(f'Visit:    {URL_PENDING_PLACEHOLDER}\n', stdout)
        self.assertNotIn('d-1.my-app.example.com', stdout)

    def test_prints_domain_name_at_terminal_when_alias_not_published(self):
        # The same state at the terminal announcement (pending_ok=False)
        # does print DomainName -- there is nothing better coming.
        announced, stdout, stderr = self._summary(
            {'DeploymentId': 'd-1', 'DomainName': 'd-1.my-app.example.com'},
            pending_ok=False,
            get_environment_alias_return={'Type': 'ENVIRONMENT'},
        )
        self.assertFalse(announced)
        self.assertIn('Visit:    d-1.my-app.example.com\n', stdout)
        self.assertIn(ALIAS_FALLBACK_NOTE, stderr)

    def test_returns_false_and_prints_placeholder_without_environment(self):
        # No environment: no alias can be looked up and there is no
        # DomainName either, so the pending placeholder appears.
        announced, stdout, stderr = self._summary(
            {'DeploymentId': 'd-1', 'DomainName': ''},
            environment='',
            pending_ok=True,
        )
        self.assertFalse(announced)
        self.assertIn(f'Visit:    {URL_PENDING_PLACEHOLDER}\n', stdout)
        self.assertIn(URL_PENDING_NOTE, stderr)

    def test_returns_false_and_prints_na_when_not_pending(self):
        # Terminal announcement (pending_ok=False) with no environment and
        # no DomainName: fall back to N/A as a last resort.
        announced, stdout, _ = self._summary(
            {'DeploymentId': 'd-1', 'DomainName': ''},
            environment='',
            pending_ok=False,
        )
        self.assertFalse(announced)
        self.assertIn('Visit:    N/A\n', stdout)


class TestDeploymentWatchHint(unittest.TestCase):
    def test_names_the_deployment_app_and_env(self):
        self.assertEqual(
            deployment_watch_hint('my-app', 'preview', 'd-abc123'),
            '\nNext:\n'
            '  Wait for the result:\n'
            '    aws amplifygen3 deployment get --id d-abc123 --app my-app '
            '--env preview --watch\n',
        )

    def test_quotes_values_for_the_shell(self):
        hint = deployment_watch_hint('my app', 'pr-1', 'd-1')
        self.assertIn("--app 'my app' --env pr-1", hint)


if __name__ == '__main__':
    unittest.main()


def _steps(**by_name):
    """A ``Steps`` map: ``_steps(Build=('SUCCEEDED', 0, 64))``.

    Each value is ``(status, started_epoch, ended_epoch)``; pass ``None`` for
    an end that has not happened. Epoch seconds are one of the three shapes
    the wire uses (`deploy/_timestamps.py`), so this exercises the real
    coercion rather than handing the code a ready-made datetime.
    """
    steps = {}
    for name, value in by_name.items():
        status, started, ended = value
        step = {'Status': status}
        if started is not None:
            step['StartedAt'] = float(started)
        if ended is not None:
            step['EndedAt'] = float(ended)
        steps[name] = step
    return steps


def _with_steps(deployment, **by_name):
    deployment['Steps'] = _steps(**by_name)
    return deployment


class TestPhaseLabels(unittest.TestCase):
    """The spinner names the phase from the step that says it is running.

    Every label has to be backed by something ``GetDeployment`` returned: the
    point is to replace an undifferentiated "In progress" with the truth, so
    a label the data cannot support would be worse than none.
    """

    def test_queued_status_is_the_queued_phase(self):
        self.assertEqual(
            AmplifyDeployer._phase_of('QUEUED', _deployment('QUEUED')),
            _deployer_mod.QUEUED_PHASE,
        )

    def test_each_running_step_names_its_own_phase(self):
        for name, (label, _) in _deployer_mod.STEP_WORDING.items():
            resp = _with_steps(
                _deployment('IN_PROGRESS'),
                **{name: ('IN_PROGRESS', 10, None)},
            )
            self.assertEqual(
                AmplifyDeployer._phase_of('IN_PROGRESS', resp),
                label,
            )

    def test_between_steps_falls_back_to_the_generic_phase(self):
        # No step at all (a frontend-only app), one not started, and one
        # finished while the deployment runs on: nothing claims the work.
        for resp in (
            _deployment('IN_PROGRESS'),
            _with_steps(
                _deployment('IN_PROGRESS'), Build=('NOT_STARTED', None, None)
            ),
            _with_steps(
                _deployment('IN_PROGRESS'), Build=('SUCCEEDED', 0, 10)
            ),
        ):
            self.assertEqual(
                AmplifyDeployer._phase_of('IN_PROGRESS', resp),
                _deployer_mod.IN_PROGRESS_PHASE,
            )

    def test_an_unknown_step_name_does_not_become_a_label(self):
        # A step the service adds before the CLI knows how to word it must
        # not leak a raw wire name into the user's terminal.
        resp = _deployment('IN_PROGRESS')
        resp['Steps'] = {'Teleport': {'Status': 'IN_PROGRESS'}}
        self.assertEqual(
            AmplifyDeployer._phase_of('IN_PROGRESS', resp),
            _deployer_mod.IN_PROGRESS_PHASE,
        )

    def test_the_spinner_line_carries_the_phase_and_a_clock(self):
        deployer, _ = _make_deployer()
        deployer._progress_ticker_enabled = True
        resp = _with_steps(
            _deployment('IN_PROGRESS'),
            Migration=('IN_PROGRESS', 10, None),
        )
        with patch('sys.stdout') as mock_stdout:
            deployer._render_spinner('IN_PROGRESS', resp)
        written = mock_stdout.write.call_args_list[0].args[0]
        self.assertIn('Applying migrations...', written)
        self.assertRegex(written, r'\d+\.\d+s')


class TestPhaseClock(unittest.TestCase):
    """The clock beside the label never jumps backwards.

    A counter that drops from "1m 04s" to "0.4s" reads as the deploy having
    restarted, which is a worse signal than a vague label.
    """

    def _deployer(self, now):
        deployer, _ = _make_deployer()
        deployer._progress_ticker_enabled = True
        with patch.object(_deployer_mod.time, 'monotonic', return_value=now):
            deployer._wait_started = now
            deployer._phase_started = now
        return deployer

    def test_a_named_step_counts_that_step(self):
        # No StartedAt, so the clock starts at the poll that first saw it
        # (TestReviewEdges covers the StartedAt seed).
        deployer = self._deployer(0.0)
        running = _with_steps(
            _deployment('IN_PROGRESS'),
            Build=('IN_PROGRESS', None, None),
        )
        with patch.object(_deployer_mod.time, 'monotonic', return_value=100.0):
            deployer._note_phase('IN_PROGRESS', running)
        with patch.object(_deployer_mod.time, 'monotonic', return_value=130.0):
            self.assertAlmostEqual(deployer._phase_elapsed(), 30.0)

    def test_the_generic_phase_counts_the_whole_wait_instead(self):
        # Entering the gap between steps at t=100 after a wait that began at
        # t=0 shows 100s, not a restart from zero.
        deployer = self._deployer(0.0)
        between = _with_steps(
            _deployment('IN_PROGRESS'),
            Build=('SUCCEEDED', 0, 90),
        )
        with patch.object(_deployer_mod.time, 'monotonic', return_value=100.0):
            deployer._note_phase('IN_PROGRESS', between)
            self.assertAlmostEqual(deployer._phase_elapsed(), 100.0)

    def test_an_unchanged_phase_does_not_restart_the_clock(self):
        deployer = self._deployer(0.0)
        running = _with_steps(
            _deployment('IN_PROGRESS'),
            Build=('IN_PROGRESS', 0, None),
        )
        with patch.object(_deployer_mod.time, 'monotonic', return_value=10.0):
            deployer._note_phase('IN_PROGRESS', running)
        started = deployer._phase_started
        with patch.object(_deployer_mod.time, 'monotonic', return_value=50.0):
            deployer._note_phase('IN_PROGRESS', running)
        self.assertEqual(deployer._phase_started, started)


class TestFinishedStepLines(unittest.TestCase):
    """A finished step leaves a permanent line with the service's own timing."""

    def _deployer(self):
        deployer, _ = _make_deployer()
        return deployer

    def test_each_step_is_announced_once_with_its_duration(self):
        deployer = self._deployer()
        resp = _with_steps(
            _deployment('IN_PROGRESS'),
            Build=('SUCCEEDED', 0, 64),
            Migration=('IN_PROGRESS', 64, None),
        )
        self.assertEqual(
            deployer._finished_step_lines(resp),
            [f'  {_deployer_mod.CHECK_MARK} Built in 1m 04s'],
        )
        # A second poll reporting the same finished step says nothing more.
        self.assertEqual(deployer._finished_step_lines(resp), [])

    def test_the_migration_line_reports_its_counts(self):
        deployer = self._deployer()
        resp = _with_steps(
            _deployment('IN_PROGRESS'), Migration=('SUCCEEDED', 0, 12)
        )
        resp['Steps']['Migration']['AppliedMigrationNames'] = [
            'a.sql',
            'b.sql',
        ]
        resp['Steps']['Migration']['SkippedMigrationNames'] = ['c.sql']
        line = deployer._finished_step_lines(resp)[0]
        self.assertIn('Migrations applied in 12s', line)
        self.assertIn('2 applied', line)
        self.assertIn('1 skipped', line)

    def test_nothing_skipped_is_left_off_the_line(self):
        deployer = self._deployer()
        resp = _with_steps(
            _deployment('IN_PROGRESS'), Migration=('SUCCEEDED', 0, 3)
        )
        resp['Steps']['Migration']['AppliedMigrationNames'] = ['a.sql']
        line = deployer._finished_step_lines(resp)[0]
        self.assertIn('1 applied', line)
        self.assertNotIn('skipped', line)

    def test_a_migration_step_with_nothing_to_do_says_so(self):
        # Every redeploy of an unchanged schema hits this, so it must not
        # read "Migrations applied ... (0 applied)".
        deployer = self._deployer()
        resp = _with_steps(
            _deployment('IN_PROGRESS'), Migration=('SUCCEEDED', 0, 2)
        )
        self.assertEqual(
            deployer._finished_step_lines(resp),
            [f'  {_deployer_mod.CHECK_MARK} No migrations to apply in 2.0s'],
        )

    def test_step_lines_land_above_the_terminal_status_line(self):
        # The poll that first sees SUCCEEDED is usually the one that first
        # sees the last step finish, so the order they are printed in is
        # what makes the transcript read in the order things happened.
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = [
            _with_steps(
                _deployment('SUCCEEDED'),
                Deploy=('SUCCEEDED', 0, 8),
            ),
        ]
        with patch('time.sleep'), patch('sys.stdout') as mock_stdout:
            deployer.wait_for_deployment(
                'my-app',
                'd-abc123',
                environment='preview',
            )
        written = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        self.assertLess(
            written.index('Deployed in 8.0s'),
            written.index('Deployment succeeded!'),
        )

    def test_a_step_that_finished_between_polls_is_still_reported(self):
        # The duration comes from the step's own timestamps, not from
        # watching it, so a step never seen IN_PROGRESS still reports.
        deployer = self._deployer()
        resp = _with_steps(_deployment('SUCCEEDED'), Build=('SUCCEEDED', 0, 2))
        self.assertEqual(
            deployer._finished_step_lines(resp),
            [f'  {_deployer_mod.CHECK_MARK} Built in 2.0s'],
        )

    def test_a_step_without_timestamps_is_announced_without_a_duration(self):
        deployer = self._deployer()
        resp = _with_steps(
            _deployment('IN_PROGRESS'), Build=('SUCCEEDED', None, None)
        )
        self.assertEqual(
            deployer._finished_step_lines(resp),
            [f'  {_deployer_mod.CHECK_MARK} Built'],
        )

    def test_a_failed_step_is_not_announced_as_done(self):
        # The deployment's own failure line reports it with the
        # StatusReasonCode; a "Built" line beside that would contradict it.
        deployer = self._deployer()
        resp = _with_steps(_deployment('FAILED'), Build=('FAILED', 0, 5))
        self.assertEqual(deployer._finished_step_lines(resp), [])

    def test_several_steps_landing_in_one_poll_report_in_order(self):
        deployer = self._deployer()
        resp = _with_steps(
            _deployment('SUCCEEDED'),
            Deploy=('SUCCEEDED', 80, 88),
            Build=('SUCCEEDED', 0, 64),
            Migration=('SUCCEEDED', 64, 80),
        )
        resp['Steps']['Migration']['AppliedMigrationNames'] = ['a.sql']
        lines = deployer._finished_step_lines(resp)
        self.assertEqual(
            [line.split(maxsplit=1)[1].split(' in ')[0] for line in lines],
            ['Built', 'Migrations applied', 'Deployed'],
        )
        self.assertEqual(len(lines), 3)

    def test_the_lines_are_printed_even_with_the_ticker_off(self):
        # A CI log or a piped transcript is where a per-step timing
        # breakdown is worth the most, and these are plain lines with no CR.
        deployer, api = _make_deployer()
        self.assertFalse(deployer._progress_ticker_enabled)
        api.get_deployment.side_effect = [
            _with_steps(_deployment('SUCCEEDED'), Build=('SUCCEEDED', 0, 64)),
        ]
        with patch('time.sleep'), patch('sys.stdout') as mock_stdout:
            deployer.wait_for_deployment(
                'my-app',
                'd-abc123',
                environment='preview',
            )
        written = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        self.assertIn('Built in 1m 04s', written)


class TestTerminalDuration(unittest.TestCase):
    """The terminal line reports the deployment's own duration."""

    def _wait(self, responses):
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = responses
        with patch('time.sleep'), patch('sys.stdout') as mock_stdout:
            try:
                deployer.wait_for_deployment(
                    'my-app',
                    'd-abc123',
                    environment='preview',
                )
            except AmplifyError:
                pass
        return ''.join(c.args[0] for c in mock_stdout.write.call_args_list)

    def _timed(self, status, started, ended, **kwargs):
        resp = _deployment(status, **kwargs)
        resp['StartedAt'] = float(started)
        resp['EndedAt'] = float(ended)
        return resp

    def test_success_line_uses_the_services_own_timestamps(self):
        # 134s of deployment, reported whatever the CLI's poll window was.
        written = self._wait(
            [_deployment('IN_PROGRESS'), self._timed('SUCCEEDED', 0, 134)]
        )
        self.assertIn('Deployment succeeded! (2m 14s)', written)

    def test_failure_line_keeps_the_reason_code_and_adds_the_duration(self):
        written = self._wait(
            [
                _deployment('IN_PROGRESS'),
                self._timed(
                    'FAILED', 0, 252, status_reason_code='BUILD_FAILED'
                ),
            ]
        )
        self.assertIn(
            'Deployment failed. (StatusReasonCode: BUILD_FAILED) (4m 12s)',
            written,
        )

    def test_no_duration_is_claimed_for_a_wait_shorter_than_one_poll(self):
        # With no server timestamps the only measure is this process's
        # window; below a poll interval it says nothing except "it was
        # already done when we looked", so printing it would read as a
        # deployment that took no time at all.
        #
        # Needs the production POLL_DELAY_SECONDS: setUpModule pins it to 0
        # to keep the suite quick, which would make every window qualify.
        with patch.object(_deployer_mod, 'POLL_DELAY_SECONDS', 5):
            written = self._wait([_deployment('SUCCEEDED')])
        self.assertIn('Deployment succeeded!', written)
        self.assertNotIn('Deployment succeeded! (', written)


class TestReviewEdges(unittest.TestCase):
    """The clock's start and the line order, where the data arrives late."""

    def test_a_running_steps_clock_starts_at_its_own_started_at(self):
        # The first poll lands 4s into the build: the spinner reads 4s, not
        # 0, because the clock is seeded from the step's StartedAt.
        deployer, _ = _make_deployer()
        resp = _with_steps(
            _deployment('IN_PROGRESS'),
            Build=('IN_PROGRESS', 1000, None),
        )
        with (
            patch.object(_deployer_mod.time, 'time', return_value=1004.0),
            patch.object(_deployer_mod.time, 'monotonic', return_value=50.0),
        ):
            deployer._note_phase('IN_PROGRESS', resp)
        self.assertAlmostEqual(deployer._phase_started, 46.0)

    def test_a_started_at_ahead_of_this_clock_is_not_trusted(self):
        # This host's clock behind the service's would make the step look
        # like it starts in the future, so the poll's own time is used.
        deployer, _ = _make_deployer()
        resp = _with_steps(
            _deployment('IN_PROGRESS'),
            Build=('IN_PROGRESS', 1010, None),
        )
        with (
            patch.object(_deployer_mod.time, 'time', return_value=1004.0),
            patch.object(_deployer_mod.time, 'monotonic', return_value=50.0),
        ):
            deployer._note_phase('IN_PROGRESS', resp)
        self.assertAlmostEqual(deployer._phase_started, 50.0)

    def test_a_running_status_line_opens_the_log_before_a_finished_step(self):
        # Without a ticker, the first poll may already see Build done. The log
        # still opens with the deployment's status, then the step.
        deployer, api = _make_deployer()
        api.get_deployment.side_effect = [
            _with_steps(
                _deployment('IN_PROGRESS'),
                Build=('SUCCEEDED', 0, 40),
                Deploy=('IN_PROGRESS', 40, None),
            ),
            _with_steps(
                _deployment('SUCCEEDED'),
                Build=('SUCCEEDED', 0, 40),
                Deploy=('SUCCEEDED', 40, 48),
            ),
        ]
        with patch('time.sleep'), patch('sys.stdout') as mock_stdout:
            deployer.wait_for_deployment(
                'my-app',
                'd-abc123',
                environment='preview',
            )
        written = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        order = [
            written.index('In progress...'),
            written.index('Built in 40s'),
            written.index('Deployed in 8.0s'),
            written.index('Deployment succeeded!'),
        ]
        self.assertEqual(order, sorted(order))


# The Steps the service returned for a real first deploy of a fullstack app: the
# migration step ran FIRST, then Build, then Deploy, with ISO timestamps.
LIVE_STEPS = {
    'Build': {
        'Status': 'SUCCEEDED',
        'StartedAt': '2026-11-14T00:01:21.279000+00:00',
        'EndedAt': '2026-11-14T00:01:21.875000+00:00',
    },
    'Migration': {
        'Status': 'SUCCEEDED',
        'StartedAt': '2026-11-14T00:00:55.623000+00:00',
        'EndedAt': '2026-11-14T00:01:19.128000+00:00',
        'AppliedMigrationNames': ['20261113000000_demo_note'],
        'SkippedMigrationNames': [],
    },
    'Deploy': {
        'Status': 'SUCCEEDED',
        'StartedAt': '2026-11-14T00:01:22.217000+00:00',
        'EndedAt': '2026-11-14T00:01:23.635000+00:00',
    },
}


class TestLiveStepShapes(unittest.TestCase):
    """What a real deployment reported."""

    def test_a_running_step_names_the_phase_while_the_deployment_is_queued(
        self,
    ):
        # The service keeps the top-level Status QUEUED while the migration step
        # runs, so the phase comes from the step, not the top-level status.
        resp = _deployment('QUEUED')
        resp['Steps'] = {
            'Migration': {
                'Status': 'IN_PROGRESS',
                'StartedAt': '2026-11-14T00:00:55.623000+00:00',
            }
        }
        self.assertEqual(
            AmplifyDeployer._phase_of('QUEUED', resp),
            _deployer_mod.STEP_WORDING['Migration'][0],
        )

    def test_queued_with_no_step_running_is_still_queued(self):
        resp = _deployment('QUEUED')
        resp['Steps'] = {'Migration': {'Status': 'NOT_STARTED'}}
        self.assertEqual(
            AmplifyDeployer._phase_of('QUEUED', resp),
            _deployer_mod.QUEUED_PHASE,
        )

    def test_finished_steps_print_in_the_order_they_ended(self):
        # All three land in one poll. They print as they happened (Migration,
        # Build, Deploy), not in the STEP_NAMES tie-break order.
        deployer, _ = _make_deployer()
        resp = _deployment('SUCCEEDED')
        resp['Steps'] = LIVE_STEPS
        mark = _deployer_mod.CHECK_MARK
        self.assertEqual(
            deployer._finished_step_lines(resp),
            [
                f'  {mark} Migrations applied in 23s (1 applied)',
                f'  {mark} Built in 0.6s',
                f'  {mark} Deployed in 1.4s',
            ],
        )

    def test_a_step_without_an_ended_at_sorts_after_the_stamped_ones(self):
        deployer, _ = _make_deployer()
        resp = _deployment('SUCCEEDED')
        resp['Steps'] = {
            'Build': {'Status': 'SUCCEEDED'},
            'Deploy': dict(LIVE_STEPS['Deploy']),
        }
        lines = deployer._finished_step_lines(resp)
        self.assertIn('Deployed', lines[0])
        self.assertIn('Built', lines[1])


class TestAFailedDeployThatAppliedMigrationsSaysTheyStay(unittest.TestCase):
    """A deployment that applied migrations and then failed for another
    reason (its build, say) says they stay applied, and names what the
    environment still serves when it can."""

    def _deploy(
        self, *, applied, alias=_LIVE_ALIAS, reason_code='BUILD_FAILED'
    ):
        deployer, api = _make_deployer()
        _answer(api.get_environment_alias, alias)
        _answer(api.get_alias, alias)
        failed = _deployment(
            'FAILED',
            status_reason='The build command exited with code 1.',
            status_reason_code=reason_code,
        )
        failed['Steps'] = {
            'Migration': {
                'Status': 'SUCCEEDED',
                'AppliedMigrationNames': list(applied),
            },
            'Build': {'Status': 'FAILED'},
        }
        api.get_deployment.return_value = failed
        with (
            patch('time.sleep'),
            patch('sys.stdout') as mock_stdout,
            patch('sys.stderr'),
        ):
            deployer.print_deployment_summary(
                failed, 'my-app', 'preview', pending_ok=True
            )
            with self.assertRaises(DeploymentFailedError) as ctx:
                deployer.wait_for_deployment(
                    'my-app', 'd-abc123', environment='preview'
                )
        stdout = ''.join(c.args[0] for c in mock_stdout.write.call_args_list)
        return stdout, str(ctx.exception)

    def test_a_build_failure_after_one_applied_migration_says_it_stays(self):
        stdout, error = self._deploy(
            applied=['20261123000001_create_notes.sql']
        )
        self.assertIn(
            '  The 1 migration this deployment applied stays applied: the '
            'database now has the new schema. Fix the failure and deploy '
            'again; the next deploy skips it. '
            "The preview environment's active deployment is still d-live, "
            'built from earlier code.\n',
            stdout,
        )
        self.assertIn('(StatusReasonCode: BUILD_FAILED)', error)

    def test_a_first_deploy_has_nothing_serving_and_still_warns(self):
        stdout, _ = self._deploy(applied=['a.sql', 'b.sql'], alias=None)
        self.assertIn(
            '  The 2 migrations this deployment applied stay applied: the '
            'database now has the new schema. Fix the failure and deploy '
            'again; the next deploy skips them.\n',
            stdout,
        )
        self.assertNotIn('active deployment is still', stdout)

    def test_a_failure_with_no_applied_migration_says_nothing_about_them(self):
        stdout, _ = self._deploy(applied=[])
        self.assertNotIn('stay applied', stdout)
        self.assertNotIn('active deployment is still', stdout)

    def test_a_migration_failure_keeps_its_own_note(self):
        stdout, _ = self._deploy(
            applied=['a.sql'], reason_code='MIGRATION_FAILED'
        )
        self.assertNotIn('stay applied', stdout)
        self.assertIn(_STILL_SERVING, stdout)
