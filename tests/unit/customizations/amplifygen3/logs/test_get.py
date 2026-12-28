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
import json
import sys
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.branch.get import _print_branch_detail
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AuthError,
    NetworkError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
    UNREACHABLE_RC,
)
from awscli.customizations.amplifygen3.logs.get import GetLogsCommand
from awscli.customizations.amplifygen3.logs.logs import LogPrinter


def _parsed_args(**overrides):
    args = MagicMock()
    args.env = overrides.get('env', 'preview')
    # Must default to None, not a bare Mock: it is forwarded to
    # resolve_app_name, where any truthy value wins outright.
    args.app = overrides.get('app', None)
    args.log_type = overrides.get('log_type', 'runtime')
    args.start_time = overrides.get('start_time', None)
    args.since = overrides.get('since', None)
    args.end_time = overrides.get('end_time', 'now')
    args.filter = overrides.get('filter', None)
    args.follow = overrides.get('follow', False)
    # Must default to None, not a bare Mock: None is what an omitted
    # --timeout parses to, and it is what selects the CI/agent cap.
    args.timeout = overrides.get('timeout', None)
    # deployment scope flags
    args.latest = overrides.get('latest', False)
    args.active = overrides.get('active', False)
    args.deployment_id = overrides.get('deployment_id', None)
    # Must default to None, not a bare Mock: any truthy value turns on the
    # branch filter.
    args.branch_arn = overrides.get('branch_arn', None)
    return args


def _parsed_globals(**overrides):
    g = MagicMock()
    g.region = overrides.get('region', 'us-east-1')
    g.endpoint_url = overrides.get('endpoint_url', None)
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    g.query = None
    g.color = 'off'
    return g


# Wire-shaped DeploymentSummary (PascalCase, as botocore returns it), with
# no other keys, so code reading a key no response shape has fails here.
_DEPLOYMENT = {
    'DeploymentId': 'dep0000001',
    'EnvironmentName': 'preview',
    'CreatedAt': '2026-04-30T12:00:00Z',
    'Status': 'SUCCEEDED',
}


def _rollout(count=2):
    """What --active resolves to while a gradual rollout splits traffic:
    ``count`` deployments of one environment, ``dep0000001`` first."""
    deployments = []
    for n in range(1, count + 1):
        deployment = dict(_DEPLOYMENT)
        deployment['DeploymentId'] = f'dep000000{n}'
        deployments.append(deployment)
    return deployments


_PATCHES = {
    'resolve_app_name': 'awscli.customizations.amplifygen3.logs.get.resolve_app_name',
    'validate_creds': 'awscli.customizations.amplifygen3.logs.get.validate_aws_credentials',
    'api_class': 'awscli.customizations.amplifygen3.logs.get.AmplifyApiClient',
    'resolve_latest': 'awscli.customizations.amplifygen3.logs.get.resolve_deployment_latest',
    'resolve_active': 'awscli.customizations.amplifygen3.logs.get.resolve_deployment_active',
    'resolve_by_id': 'awscli.customizations.amplifygen3.logs.get.resolve_deployment_by_id',
    'check_env': 'awscli.customizations.amplifygen3.logs.get.check_environment_mismatch',
    'check_sampling': 'awscli.customizations.amplifygen3.logs.get.check_sampling',
    'parse_time': 'awscli.customizations.amplifygen3.logs.get.parse_time_expression',
    'parse_since': 'awscli.customizations.amplifygen3.logs.get.parse_since',
    'validate_range': 'awscli.customizations.amplifygen3.logs.get.validate_range',
    'resolver_class': 'awscli.customizations.amplifygen3.logs.get.LogGroupResolver',
    'retriever_class': 'awscli.customizations.amplifygen3.logs.get.CloudWatchLogRetriever',
    'printer_class': 'awscli.customizations.amplifygen3.logs.get.LogPrinter',
    'now_ms': 'awscli.customizations.amplifygen3.logs.get._now_ms',
}


class _BaseGetLogsTest(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        self.cmd = GetLogsCommand(self.session)
        self.patchers = {}
        self.mocks = {}
        for name, target in _PATCHES.items():
            p = patch(target)
            self.patchers[name] = p
            self.mocks[name] = p.start()

        self.mocks['resolve_app_name'].return_value = 'sample-app'
        # Default: latest returns one deployment
        self.mocks['resolve_latest'].return_value = [dict(_DEPLOYMENT)]
        self.mocks['resolve_active'].return_value = [dict(_DEPLOYMENT)]
        self.mocks['resolve_by_id'].return_value = [dict(_DEPLOYMENT)]
        self.mocks['check_env'].return_value = 'preview'
        self.mocks['parse_time'].side_effect = [1000, 2000]
        self.mocks['parse_since'].return_value = 500
        self.mocks['now_ms'].return_value = 5000

        mock_retriever = MagicMock()
        mock_retriever.iter_events.return_value = iter(
            [
                {'timestamp': 1100, 'message': 'log line 1'},
                {'timestamp': 1200, 'message': 'log line 2'},
            ]
        )
        mock_retriever.follow.return_value = iter([])
        self.mocks['retriever_class'].return_value = mock_retriever
        self.mock_retriever = mock_retriever

        mock_printer = MagicMock()
        self.mocks['printer_class'].return_value = mock_printer
        self.mock_printer = mock_printer

        self.old_stderr = sys.stderr
        self.captured_stderr = StringIO()
        sys.stderr = self.captured_stderr

    def tearDown(self):
        sys.stderr = self.old_stderr
        for p in self.patchers.values():
            p.stop()


class TestDefaultLatest(_BaseGetLogsTest):
    """No scope flag → resolve_deployment_latest is called."""

    def test_returns_rc_0(self):
        rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)

    def test_calls_resolve_latest(self):
        self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.mocks['resolve_latest'].assert_called_once()
        self.mocks['resolve_active'].assert_not_called()
        self.mocks['resolve_by_id'].assert_not_called()

    def test_explicit_latest_flag_calls_resolve_latest(self):
        self.cmd._run_main(_parsed_args(latest=True), _parsed_globals())
        self.mocks['resolve_latest'].assert_called_once()

    def test_events_printed(self):
        self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(self.mock_printer.print_event.call_count, 2)

    def test_validate_credentials_called(self):
        self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.mocks['validate_creds'].assert_called_once()

    def test_check_sampling_called(self):
        self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.mocks['check_sampling'].assert_called_once()


class TestActiveFlag(_BaseGetLogsTest):
    """--active → resolve_deployment_active is called."""

    def test_calls_resolve_active(self):
        self.cmd._run_main(_parsed_args(active=True), _parsed_globals())
        self.mocks['resolve_active'].assert_called_once()
        self.mocks['resolve_latest'].assert_not_called()
        self.mocks['resolve_by_id'].assert_not_called()

    def test_multiple_active_deployments_read_the_group_once(self):
        # Every deployment writes to the one environment log group, so it
        # is read once rather than once per deployment.
        self.mocks['resolve_active'].return_value = _rollout()
        self.cmd._run_main(_parsed_args(active=True), _parsed_globals())
        self.mocks['retriever_class'].assert_called_once()
        self.mock_retriever.iter_events.assert_called_once_with(
            1000,
            2000,
            None,
        )

    def test_multiple_active_deployments_print_each_line_once(self):
        # Each line is printed once, sorted, and without a [dep-id] prefix:
        # nothing in the group says which deployment served it.
        self.mocks['resolve_active'].return_value = _rollout()
        self.mock_retriever.iter_events.return_value = iter(
            [
                {'timestamp': 1200, 'message': 'late'},
                {'timestamp': 1000, 'message': 'early'},
                {'timestamp': 1100, 'message': 'mid'},
            ]
        )
        self.cmd._run_main(_parsed_args(active=True), _parsed_globals())
        printed = [
            call.args[0]['message']
            for call in self.mock_printer.print_event.call_args_list
        ]
        self.assertEqual(printed, ['early', 'mid', 'late'])

    def test_follow_with_multiple_active_deployments_tails_once(self):
        self.mocks['resolve_active'].return_value = _rollout()
        self.mock_retriever.follow.return_value = iter(
            [
                {'timestamp': 1300, 'message': 'new line'},
            ]
        )
        rc = self.cmd._run_main(
            _parsed_args(active=True, follow=True),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.mock_retriever.follow.assert_called_once()
        printed = [
            call.args[0]['message']
            for call in self.mock_printer.print_event.call_args_list
        ]
        self.assertEqual(printed, ['log line 1', 'log line 2', 'new line'])

    def test_follow_interrupt_with_multiple_active_deployments(self):
        self.mocks['resolve_active'].return_value = _rollout()
        self.mock_retriever.iter_events.return_value = iter([])
        self.mocks['retriever_class'].return_value.follow.return_value = iter(
            [{'message': 'one event', 'timestamp': 1}]
        )
        # Interrupt from inside the main print loop.
        self.mocks[
            'printer_class'
        ].return_value.print_event.side_effect = KeyboardInterrupt
        stderr = StringIO()
        with patch('sys.stderr', stderr):
            rc = self.cmd._run_main(
                _parsed_args(active=True, follow=True),
                _parsed_globals(),
            )
        self.assertEqual(rc, AmplifyBaseCommand.INTERRUPT_EXIT_CODE)
        self.assertIn('Cancelled.', stderr.getvalue())

    def test_follow_with_single_active_deployment_returns_rc_0(self):
        # Single deployment: --follow uses the simple inline path.
        self.mocks['resolve_active'].return_value = [dict(_DEPLOYMENT)]
        self.mocks['parse_time'].side_effect = [1000, 2000]
        self.mocks[
            'retriever_class'
        ].return_value.iter_events.return_value = iter([])
        rc = self.cmd._run_main(
            _parsed_args(active=True, follow=True),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_returns_rc_0(self):
        rc = self.cmd._run_main(_parsed_args(active=True), _parsed_globals())
        self.assertEqual(rc, 0)


class TestDeploymentIdFlag(_BaseGetLogsTest):
    """--deployment-id → resolve_deployment_by_id is called."""

    def test_calls_resolve_by_id(self):
        self.cmd._run_main(
            _parsed_args(deployment_id='dep0000001'),
            _parsed_globals(),
        )
        self.mocks['resolve_by_id'].assert_called_once()
        self.mocks['resolve_latest'].assert_not_called()
        self.mocks['resolve_active'].assert_not_called()

    def test_deployment_id_passed_through(self):
        self.cmd._run_main(
            _parsed_args(deployment_id='depxyz0000'),
            _parsed_globals(),
        )
        call_kwargs = self.mocks['resolve_by_id'].call_args
        self.assertIn('depxyz0000', call_kwargs[0])

    def test_returns_rc_0(self):
        rc = self.cmd._run_main(
            _parsed_args(deployment_id='dep0000001'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_malformed_id_is_refused_before_any_call(self):
        # The service answers a malformed id with its raw pattern error,
        # so every log type checks the id's shape first.
        for log_type in (
            'runtime',
            'access',
            'firewall',
            'deployment',
            'database',
        ):
            for bad in ('does-not-exist', 'ABCDEFGHIJ', 'abc', '  '):
                with self.subTest(log_type=log_type, id=bad):
                    self.captured_stderr.truncate(0)
                    self.captured_stderr.seek(0)
                    rc = self.cmd._run_main(
                        _parsed_args(log_type=log_type, deployment_id=bad),
                        _parsed_globals(),
                    )
                    self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                    self.assertIn(
                        '--deployment-id must be',
                        self.captured_stderr.getvalue(),
                    )
                    self.assertNotIn(
                        'regular expression', self.captured_stderr.getvalue()
                    )
        self.mocks['api_class'].assert_not_called()
        self.mocks['resolve_by_id'].assert_not_called()

    def test_surrounding_spaces_are_dropped(self):
        self.cmd._run_main(
            _parsed_args(deployment_id=' dep0000001 '),
            _parsed_globals(),
        )
        self.assertEqual(
            self.mocks['resolve_by_id'].call_args[0][2], 'dep0000001'
        )


class TestClosedPipe(_BaseGetLogsTest):
    """``logs get | head``: the reader closes the pipe after a few lines,
    and the command stops quietly instead of printing a traceback."""

    def setUp(self):
        super().setUp()
        # The real printer, built inside each test's stdout patch.
        self.mocks['printer_class'].side_effect = lambda: LogPrinter()

    def test_closed_reader_stops_with_rc_0_and_no_error(self):
        self.mock_retriever.iter_events.return_value = iter(
            [{'timestamp': i, 'message': f'line {i}'} for i in range(5)]
        )
        writes = []

        def write(text):
            if len(writes) >= 2:
                raise BrokenPipeError(32, 'Broken pipe')
            writes.append(text)

        with patch('sys.stdout') as stdout:
            # Log events are written to the binary buffer as UTF-8.
            stdout.buffer.write.side_effect = write
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)
        self.assertEqual(self.captured_stderr.getvalue(), '')

    def test_closed_reader_stops_follow(self):
        self.mock_retriever.iter_events.return_value = iter([])
        self.mock_retriever.follow.return_value = iter(
            [{'timestamp': 1, 'message': 'x'}]
        )
        with patch('sys.stdout') as stdout:
            stdout.buffer.write.side_effect = BrokenPipeError(
                32, 'Broken pipe'
            )
            rc = self.cmd._run_main(
                _parsed_args(follow=True, timeout='5s'), _parsed_globals()
            )
        self.assertEqual(rc, 0)
        # Nothing after the closed pipe: no "Stopped following" note.
        self.assertNotIn('Stopped', self.captured_stderr.getvalue())


class TestNoLinesInWindow(_BaseGetLogsTest):
    """A read of an existing log group that finds no lines says so on
    stderr, so an empty result is not mistaken for nothing happening."""

    def setUp(self):
        super().setUp()
        self.mock_retriever.iter_events.return_value = iter([])

    def test_filter_that_matches_nothing_says_so(self):
        rc = self.cmd._run_main(
            _parsed_args(since='24h', filter='NO_SUCH_STRING_XYZ'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.captured_stderr.getvalue(),
            "No runtime lines for environment 'preview' matched the filter "
            f"'NO_SUCH_STRING_XYZ' from {format_timestamp(0.5)} to "
            f"{format_timestamp(1)}. Try a broader filter, or widen the "
            'window with --since.\n',
        )

    def test_access_and_firewall_filters_that_match_nothing_say_so(self):
        # Every log type words a filter with no match the same way.
        for log_type in ('access', 'firewall'):
            with self.subTest(log_type=log_type):
                self.captured_stderr.truncate(0)
                self.captured_stderr.seek(0)
                self.mock_retriever.iter_events.return_value = iter([])
                self.mocks['parse_time'].side_effect = [1000]
                self.cmd._run_main(
                    _parsed_args(
                        log_type=log_type, since='1h', filter='ERROR'
                    ),
                    _parsed_globals(),
                )
                self.assertIn(
                    f"No {log_type} lines for environment 'preview' matched "
                    "the filter 'ERROR' from ",
                    self.captured_stderr.getvalue(),
                )

    def test_empty_window_without_a_filter_says_so(self):
        rc = self.cmd._run_main(_parsed_args(since='5m'), _parsed_globals())
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.captured_stderr.getvalue(),
            "No runtime lines for environment 'preview' in this time "
            "window. Widen the window with --since.\n",
        )

    def test_lines_found_print_no_note(self):
        self.mock_retriever.iter_events.return_value = iter(
            [
                {'timestamp': 1, 'message': 'hello', 'eventId': 'e1'},
            ]
        )
        self.cmd._run_main(_parsed_args(since='5m'), _parsed_globals())
        self.assertNotIn('No runtime lines', self.captured_stderr.getvalue())


class TestMutualExclusion(_BaseGetLogsTest):
    def test_latest_and_active_returns_rc_1(self):
        rc = self.cmd._run_main(
            _parsed_args(latest=True, active=True),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('mutually exclusive', self.captured_stderr.getvalue())

    def test_latest_and_deployment_id_returns_rc_1(self):
        rc = self.cmd._run_main(
            _parsed_args(latest=True, deployment_id='dep0000001'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_active_and_deployment_id_returns_rc_1(self):
        rc = self.cmd._run_main(
            _parsed_args(active=True, deployment_id='dep0000001'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)


class TestSinceFlag(_BaseGetLogsTest):
    """--since sets start_ms via parse_since; composes with other flags."""

    def test_since_calls_parse_since(self):
        rc = self.cmd._run_main(_parsed_args(since='30m'), _parsed_globals())
        self.assertEqual(rc, 0)
        self.mocks['parse_since'].assert_called_once_with('30m')

    def test_since_start_ms_passed_to_retriever(self):
        # parse_since returns 500, end parsed to 1000 → window [500, 1000].
        self.mocks['parse_time'].side_effect = [1000]
        self.mocks['parse_since'].return_value = 500
        self.cmd._run_main(_parsed_args(since='30m'), _parsed_globals())
        iter_args = self.mock_retriever.iter_events.call_args
        self.assertEqual(iter_args[0][0], 500)

    def test_since_does_not_parse_start(self):
        # Only --end-time should be parsed via parse_time_expression when
        # --since is used (start is not parsed).
        self.mocks['parse_time'].side_effect = [2000]
        self.cmd._run_main(_parsed_args(since='3h'), _parsed_globals())
        self.assertEqual(self.mocks['parse_time'].call_count, 1)

    def test_since_and_start_mutually_exclusive_returns_rc_1(self):
        rc = self.cmd._run_main(
            _parsed_args(since='30m', start_time='1 hour ago'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'mutually exclusive',
            self.captured_stderr.getvalue(),
        )

    def test_since_composes_with_follow(self):
        self.mocks['parse_time'].side_effect = [1000]
        self.mock_retriever.iter_events.return_value = iter([])
        rc = self.cmd._run_main(
            _parsed_args(since='30m', follow=True),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.mock_retriever.follow.assert_called_once()

    def test_since_composes_with_filter(self):
        self.mocks['parse_time'].side_effect = [1000]
        self.cmd._run_main(
            _parsed_args(since='30m', filter='database'),
            _parsed_globals(),
        )
        iter_args = self.mock_retriever.iter_events.call_args
        self.assertEqual(iter_args[0][2], 'database')

    def test_start_arg_table_default_is_none(self):
        start_arg = next(
            a for a in GetLogsCommand.ARG_TABLE if a['name'] == 'start-time'
        )
        self.assertIsNone(start_arg['default'])

    def test_default_resolves_to_one_hour_ago(self):
        # Neither --since nor --start-time → parse_time called with '1 hour
        # ago' for the start value.
        self.cmd._run_main(_parsed_args(), _parsed_globals())
        first_call = self.mocks['parse_time'].call_args_list[0]
        self.assertEqual(first_call[0][0], '1 hour ago')
        self.mocks['parse_since'].assert_not_called()


class TestFollowMode(_BaseGetLogsTest):
    def test_follow_calls_retriever_follow(self):
        self.cmd._run_main(_parsed_args(follow=True), _parsed_globals())
        self.mock_retriever.follow.assert_called_once()

    def test_follow_uses_last_event_ms_when_end_is_now(self):
        self.cmd._run_main(
            _parsed_args(follow=True, end_time='now'),
            _parsed_globals(),
        )
        follow_args = self.mock_retriever.follow.call_args
        self.assertEqual(follow_args[0][0], 1200)

    def test_follow_uses_now_ms_when_no_events(self):
        self.mock_retriever.iter_events.return_value = iter([])
        self.cmd._run_main(
            _parsed_args(follow=True, end_time='now'),
            _parsed_globals(),
        )
        follow_args = self.mock_retriever.follow.call_args
        self.assertEqual(follow_args[0][0], 5000)

    def test_follow_uses_now_ms_when_end_is_not_now(self):
        self.mocks['parse_time'].side_effect = [1000, 2000]
        self.cmd._run_main(
            _parsed_args(follow=True, end_time='30 minutes ago'),
            _parsed_globals(),
        )
        follow_args = self.mock_retriever.follow.call_args
        self.assertEqual(follow_args[0][0], 5000)

    def test_follow_rereads_from_the_window_start_when_end_is_now(self):
        # parse_time gives the window [1000, 2000]; the re-read may reach
        # back to its start, so a line that reached CloudWatch after the
        # initial fetch is still printed.
        self.cmd._run_main(
            _parsed_args(follow=True, end_time='now'),
            _parsed_globals(),
        )
        kwargs = self.mock_retriever.follow.call_args.kwargs
        self.assertEqual(kwargs['floor_ms'], 1000)

    def test_follow_starts_after_now_when_end_is_not_now(self):
        self.mocks['parse_time'].side_effect = [1000, 2000]
        self.cmd._run_main(
            _parsed_args(follow=True, end_time='30 minutes ago'),
            _parsed_globals(),
        )
        kwargs = self.mock_retriever.follow.call_args.kwargs
        self.assertEqual(kwargs['floor_ms'], 5001)

    def test_follow_is_seeded_with_the_printed_event_ids(self):
        self.mock_retriever.iter_events.return_value = iter(
            [
                {'timestamp': 1100, 'message': 'a', 'eventId': 'e1'},
                {'timestamp': 1200, 'message': 'b', 'eventId': 'e2'},
            ]
        )
        self.cmd._run_main(_parsed_args(follow=True), _parsed_globals())
        kwargs = self.mock_retriever.follow.call_args.kwargs
        self.assertEqual(kwargs['seen_ids'], {'e1': 1100, 'e2': 1200})

    def test_multi_deployment_follow_is_one_tail_from_the_newest_line(self):
        # A rollout's deployments share one log group, so follow is one
        # tail, seeded with every printed id and starting from the newest.
        self.mocks['resolve_active'].return_value = _rollout(3)
        self.mock_retriever.iter_events.return_value = iter(
            [
                {'timestamp': 1900, 'message': 'a', 'eventId': 'e1'},
                {'timestamp': 1100, 'message': 'b', 'eventId': 'e2'},
            ]
        )
        rc = self.cmd._run_main(
            _parsed_args(active=True, follow=True),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.mock_retriever.follow.assert_called_once()
        call = self.mock_retriever.follow.call_args
        self.assertEqual(call.args[0], 1900)
        self.assertEqual(call.kwargs['seen_ids'], {'e1': 1900, 'e2': 1100})
        self.assertEqual(call.kwargs['floor_ms'], 1000)

    def test_one_shot_reads_once_and_prints_the_same_lines(self):
        self.mock_retriever.iter_events.return_value = iter(
            [
                {'timestamp': 1100, 'message': 'a', 'eventId': 'e1'},
                {'timestamp': 1200, 'message': 'b', 'eventId': 'e2'},
            ]
        )
        rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)
        self.mock_retriever.iter_events.assert_called_once_with(
            1000,
            2000,
            None,
        )
        self.mock_retriever.follow.assert_not_called()
        printed = [
            c.args[0]['message']
            for c in self.mock_printer.print_event.call_args_list
        ]
        self.assertEqual(printed, ['a', 'b'])

    def test_keyboard_interrupt_returns_rc_130(self):
        self.mock_retriever.follow.side_effect = KeyboardInterrupt
        rc = self.cmd._run_main(_parsed_args(follow=True), _parsed_globals())
        self.assertEqual(rc, 130)

    def test_no_follow_does_not_call_follow(self):
        self.cmd._run_main(_parsed_args(follow=False), _parsed_globals())
        self.mock_retriever.follow.assert_not_called()


class TestLocalRejectionPrecedesLookup(_BaseGetLogsTest):
    """Locally-rejected invocations must not reach the service.

    ``PARAM_VALIDATION_ERROR_RC`` asserts the CLI refused the input
    without calling Amplify, so these assert the absence of the
    deployment lookups rather than only the exit code. An exit-code
    assertion alone would still pass if the checks ran after the
    lookups.
    """

    def _assert_no_lookup(self):
        self.mocks['resolve_latest'].assert_not_called()
        self.mocks['resolve_active'].assert_not_called()
        self.mocks['resolve_by_id'].assert_not_called()
        self.mocks['validate_creds'].assert_not_called()
        self.mocks['resolve_app_name'].assert_not_called()

    def test_since_and_start_conflict_skips_lookup(self):
        rc = self.cmd._run_main(
            _parsed_args(since='30m', start_time='1 hour ago'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self._assert_no_lookup()

    def test_since_and_start_conflict_skips_lookup_for_build(self):
        rc = self.cmd._run_main(
            _parsed_args(
                log_type='deployment',
                since='30m',
                start_time='1 hour ago',
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self._assert_no_lookup()

    def test_scope_flag_conflict_skips_lookup(self):
        rc = self.cmd._run_main(
            _parsed_args(latest=True, active=True),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self._assert_no_lookup()

    def test_unparseable_start_skips_lookup(self):
        self.mocks['parse_time'].side_effect = ValidationError(
            "Could not parse time expression: 'nonsense'"
        )
        rc = self.cmd._run_main(
            _parsed_args(start_time='nonsense'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self._assert_no_lookup()

    def test_unparseable_since_skips_lookup(self):
        self.mocks['parse_since'].side_effect = ValidationError(
            "Could not parse --since value: 'nonsense'."
        )
        rc = self.cmd._run_main(
            _parsed_args(since='nonsense'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self._assert_no_lookup()

    def test_start_after_end_skips_lookup(self):
        self.mocks['validate_range'].side_effect = ValidationError(
            '--start-time must be before --end-time.'
        )
        rc = self.cmd._run_main(
            _parsed_args(start_time='now', end_time='1 hour ago'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self._assert_no_lookup()

    def test_start_after_end_skips_lookup_for_build(self):
        self.mocks['validate_range'].side_effect = ValidationError(
            '--start-time must be before --end-time.'
        )
        rc = self.cmd._run_main(
            _parsed_args(
                log_type='deployment',
                start_time='now',
                end_time='1 hour ago',
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self._assert_no_lookup()


class TestErrorPaths(_BaseGetLogsTest):
    def test_auth_error_returns_rc_1(self):
        self.mocks['validate_creds'].side_effect = AuthError('no creds')
        rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('no creds', self.captured_stderr.getvalue())

    def test_amplify_error_from_resolve_latest_returns_rc_1(self):
        self.mocks['resolve_latest'].side_effect = AmplifyError('no deploy')
        rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('no deploy', self.captured_stderr.getvalue())

    def test_amplify_error_from_resolve_active_returns_rc_1(self):
        self.mocks['resolve_active'].side_effect = AmplifyError('no alias')
        rc = self.cmd._run_main(_parsed_args(active=True), _parsed_globals())
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('no alias', self.captured_stderr.getvalue())

    def test_validation_error_returns_rc_1(self):
        self.mocks['validate_range'].side_effect = ValidationError(
            '--start-time must be before --end-time.'
        )
        rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_network_error_returns_rc_1(self):
        self.mock_retriever.iter_events.side_effect = NetworkError('throttled')
        rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, UNREACHABLE_RC)

    def test_no_deployments_returns_rc_1(self):
        self.mocks['resolve_latest'].side_effect = AmplifyError(
            "No deployments found for app 'proj' in environment 'preview'."
        )
        rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('No deployments found', self.captured_stderr.getvalue())

    def test_keyboard_interrupt_top_level_returns_rc_130(self):
        self.mocks['validate_creds'].side_effect = KeyboardInterrupt
        rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 130)


class TestEnvironmentMismatch(_BaseGetLogsTest):
    def test_mismatch_continues_execution(self):
        self.mocks['check_env'].return_value = 'production'
        rc = self.cmd._run_main(_parsed_args(env='preview'), _parsed_globals())
        self.assertEqual(rc, 0)

    def test_mismatch_uses_actual_env_for_resolver(self):
        self.mocks['check_env'].return_value = 'production'
        self.cmd._run_main(_parsed_args(env='preview'), _parsed_globals())
        resolver_call = self.mocks[
            'resolver_class'
        ].return_value.resolve.call_args
        self.assertEqual(resolver_call[0][1], 'production')


class TestSamplingWarning(_BaseGetLogsTest):
    def test_sampling_called_for_access_logs(self):
        rc = self.cmd._run_main(
            _parsed_args(log_type='access'), _parsed_globals()
        )
        self.assertEqual(rc, 0)
        self.mocks['check_sampling'].assert_called_once()

    def test_sampling_receives_the_api_app_and_env(self):
        # The rate lives on the environment, so the check needs the
        # environment, not a deployment.
        self.cmd._run_main(_parsed_args(log_type='access'), _parsed_globals())
        args = self.mocks['check_sampling'].call_args[0]
        self.assertIs(args[0], self.mocks['api_class'].return_value)
        self.assertEqual(args[1], 'sample-app')
        self.assertEqual(args[2], 'preview')
        self.assertEqual(args[3], 'access')

    def test_sampling_reported_once_for_split_traffic(self):
        # --active can resolve several deployments; sampling is a property
        # of the environment, so the note must not repeat per deployment.
        self.mocks['resolve_latest'].return_value = [
            dict(_DEPLOYMENT, DeploymentId='dep0000001'),
            dict(_DEPLOYMENT, DeploymentId='dep0000002'),
        ]
        self.cmd._run_main(_parsed_args(log_type='access'), _parsed_globals())
        self.mocks['check_sampling'].assert_called_once()

    def test_sampling_runs_before_any_events_are_fetched(self):
        # Load-bearing ordering: at 0% the user must read "not being
        # delivered" before the empty-result message.
        calls = []
        self.mocks['check_sampling'].side_effect = lambda *a, **k: (
            calls.append('sampling')
        )
        self.mock_retriever.iter_events.side_effect = lambda *a, **k: (
            calls.append('fetch') or iter([])
        )
        self.cmd._run_main(_parsed_args(log_type='access'), _parsed_globals())
        self.assertEqual(calls[0], 'sampling')
        self.assertIn('fetch', calls)


class TestAccessLogRegion(_BaseGetLogsTest):
    """--log-type access reads the app's region, as runtime and build do."""

    def test_access_logs_use_app_region_on_prod(self):
        self.cmd._run_main(
            _parsed_args(log_type='access'),
            _parsed_globals(region='eu-west-1'),
        )
        region = self.mocks['retriever_class'].call_args[1]['region_name']
        self.assertEqual(region, 'eu-west-1')


_WAF_LOG_GROUP = '/aws/amplifygen3/sample-app/preview/waf'
_WAF_LOG_GROUP_ARN = (
    'arn:aws:logs:us-east-1:123456789012:log-group:' + _WAF_LOG_GROUP
)
_ACCESS_LOG_GROUP_ARN = (
    'arn:aws:logs:us-east-2:123456789012:log-group:'
    '/aws/amplifygen3/sample-app/preview/access-logs'
)


class TestLogGroupFromArn(_BaseGetLogsTest):
    """Firewall logs read the log group named by LogGroupArn."""

    def _environment(self, body):
        api = self.mocks['api_class'].return_value
        api.get_environment.return_value = body
        return api

    def test_firewall_reads_the_group_and_region_in_the_arn(self):
        self._environment(
            {
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'LogGroupArn': _WAF_LOG_GROUP_ARN,
                        }
                    }
                ]
            }
        )
        self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(region='us-east-2'),
        )
        args, kwargs = self.mocks['retriever_class'].call_args
        self.assertEqual(args[1].log_group, _WAF_LOG_GROUP)
        self.assertEqual(kwargs['region_name'], 'us-east-1')

    def test_access_logs_keep_the_resolver_and_caller_region(self):
        self._environment(
            {
                'Web': {
                    'AccessLogConfig': {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'LogGroupArn': _ACCESS_LOG_GROUP_ARN,
                        },
                    }
                }
            }
        )
        resolver = self.mocks['resolver_class'].return_value
        resolved = resolver.resolve.return_value
        self.cmd._run_main(
            _parsed_args(log_type='access'),
            _parsed_globals(region='eu-west-1'),
        )
        args, kwargs = self.mocks['retriever_class'].call_args
        self.assertIs(args[1], resolved)
        self.assertEqual(kwargs['region_name'], 'eu-west-1')

    def test_arn_region_wins_over_the_callers_region(self):
        self._environment(
            {
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'LogGroupArn': _WAF_LOG_GROUP_ARN.replace(
                                'us-east-1',
                                'us-west-2',
                            ),
                        }
                    }
                ]
            }
        )
        self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(),
        )
        region = self.mocks['retriever_class'].call_args[1]['region_name']
        self.assertEqual(region, 'us-west-2')

    def test_without_an_arn_falls_back_to_the_resolver(self):
        self._environment(
            {
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                        }
                    }
                ]
            }
        )
        resolver = self.mocks['resolver_class'].return_value
        resolved = resolver.resolve.return_value
        self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(region='eu-west-1'),
        )
        args, kwargs = self.mocks['retriever_class'].call_args
        self.assertIs(args[1], resolved)
        self.assertEqual(kwargs['region_name'], 'eu-west-1')

    def test_failed_read_falls_back_to_the_resolver(self):
        api = self.mocks['api_class'].return_value
        api.get_environment.side_effect = AmplifyError('throttled')
        resolver = self.mocks['resolver_class'].return_value
        resolved = resolver.resolve.return_value
        rc = self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.assertIs(self.mocks['retriever_class'].call_args[0][1], resolved)

    def test_environment_read_once_and_shared_with_sampling(self):
        body = {
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'LogGroupArn': _WAF_LOG_GROUP_ARN,
                    }
                }
            ]
        }
        api = self._environment(body)
        self.mocks['resolve_latest'].return_value = [
            dict(_DEPLOYMENT, DeploymentId='dep0000001'),
            dict(_DEPLOYMENT, DeploymentId='dep0000002'),
        ]
        self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(),
        )
        api.get_environment.assert_called_once_with('sample-app', 'preview')
        self.assertIs(
            self.mocks['check_sampling'].call_args[1]['body'],
            body,
        )

    def test_runtime_logs_do_not_read_the_environment(self):
        api = self.mocks['api_class'].return_value
        self.cmd._run_main(
            _parsed_args(log_type='runtime'),
            _parsed_globals(),
        )
        api.get_environment.assert_not_called()


class TestBuildLogType(_BaseGetLogsTest):
    """--log-type build reads the deployment-scoped build stream."""

    def setUp(self):
        super().setUp()
        # Silence the follow-loop sleeps.
        self._sleep_patcher = patch(
            'awscli.customizations.amplifygen3.logs.get.time.sleep'
        )
        self._sleep_patcher.start()
        self.api = self.mocks['api_class'].return_value

    def tearDown(self):
        self._sleep_patcher.stop()
        super().tearDown()

    def test_returns_rc_0(self):
        rc = self.cmd._run_main(
            _parsed_args(log_type='deployment'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_defaults_to_latest_deployment(self):
        self.cmd._run_main(
            _parsed_args(log_type='deployment'),
            _parsed_globals(),
        )
        self.mocks['resolve_latest'].assert_called_once()
        self.mocks['resolve_active'].assert_not_called()
        self.mocks['resolve_by_id'].assert_not_called()

    def test_deployment_id_scopes_build(self):
        self.cmd._run_main(
            _parsed_args(log_type='deployment', deployment_id='dep0000009'),
            _parsed_globals(),
        )
        self.mocks['resolve_by_id'].assert_called_once()

    def test_resolver_called_with_deployment_log_type(self):
        self.cmd._run_main(
            _parsed_args(log_type='deployment'),
            _parsed_globals(),
        )
        resolve_call = self.mocks[
            'resolver_class'
        ].return_value.resolve.call_args
        self.assertEqual(resolve_call[0][3], 'deployment')

    def test_build_is_an_alias_for_deployment(self):
        calls = {}
        for log_type in ('deployment', 'build'):
            self.mocks['resolver_class'].return_value.resolve.reset_mock()
            self.mocks['check_sampling'].reset_mock()
            self.mocks['resolve_by_id'].reset_mock()
            self.cmd._run_main(
                _parsed_args(log_type=log_type, deployment_id='dep0000009'),
                _parsed_globals(),
            )
            calls[log_type] = (
                self.mocks[
                    'resolver_class'
                ].return_value.resolve.call_args_list,
                self.mocks['check_sampling'].call_args,
                self.mocks['resolve_by_id'].call_args,
            )
        self.assertEqual(calls['build'], calls['deployment'])
        self.assertEqual(calls['build'][0][0][0][3], 'deployment')

    def test_full_logs_start_at_epoch_by_default(self):
        # No --since / --start-time → whole build stream (start 0).
        self.mocks['parse_time'].side_effect = [1000]
        self.cmd._run_main(
            _parsed_args(log_type='deployment'),
            _parsed_globals(),
        )
        first_iter = self.mock_retriever.iter_events.call_args_list[0]
        self.assertEqual(first_iter[0][0], 0)

    def test_events_printed(self):
        self.cmd._run_main(
            _parsed_args(log_type='deployment'),
            _parsed_globals(),
        )
        self.assertEqual(self.mock_printer.print_event.call_count, 2)

    def test_build_output_is_not_double_spaced(self):
        # End-to-end through the real printer: build events carry their own
        # trailing newline, and the printer must not add a second one, which
        # would put a blank line between every line of the build log.
        # The harness mocks the printer, so this test restores the real one.
        written = StringIO()
        self.mocks['printer_class'].side_effect = lambda *a, **kw: LogPrinter(
            stream=written
        )
        self.mock_retriever.iter_events.return_value = iter(
            [
                {'timestamp': 1100, 'message': 'Running build command...\n'},
                {
                    'timestamp': 1200,
                    'message': 'Build completed successfully\n',
                },
            ]
        )
        self.cmd._run_main(
            _parsed_args(log_type='deployment'),
            _parsed_globals(),
        )
        self.assertEqual(
            written.getvalue(),
            'Running build command...\nBuild completed successfully\n',
        )
        self.assertNotIn('\n\n', written.getvalue())

    def test_no_follow_does_not_poll_deployment_state(self):
        self.cmd._run_main(
            _parsed_args(log_type='deployment'),
            _parsed_globals(),
        )
        self.api.get_deployment.assert_not_called()

    def test_since_narrows_build_window(self):
        self.mocks['parse_time'].side_effect = [1000]
        self.mocks['parse_since'].return_value = 500
        self.cmd._run_main(
            _parsed_args(log_type='deployment', since='30m'),
            _parsed_globals(),
        )
        first_iter = self.mock_retriever.iter_events.call_args_list[0]
        self.assertEqual(first_iter[0][0], 500)

    def test_since_and_start_mutually_exclusive_returns_rc_1(self):
        rc = self.cmd._run_main(
            _parsed_args(
                log_type='deployment',
                since='30m',
                start_time='1 hour ago',
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('mutually exclusive', self.captured_stderr.getvalue())

    def test_follow_exits_when_build_already_terminal(self):
        self.mocks['parse_time'].side_effect = [1000]
        self.mock_retriever.iter_events.side_effect = lambda *a, **k: iter([])
        self.api.get_deployment.return_value = {'Status': 'SUCCEEDED'}
        rc = self.cmd._run_main(
            _parsed_args(log_type='deployment', follow=True),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.api.get_deployment.assert_called()

    def test_follow_polls_until_terminal(self):
        self.mocks['parse_time'].side_effect = [1000]
        self.mock_retriever.iter_events.side_effect = lambda *a, **k: iter([])
        # In progress on the first check, terminal (failed) on the second.
        self.api.get_deployment.side_effect = [
            {'Status': 'IN_PROGRESS'},
            {'Status': 'FAILED'},
        ] + [{'Status': 'FAILED'}] * 10
        rc = self.cmd._run_main(
            _parsed_args(log_type='deployment', follow=True),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(self.api.get_deployment.call_count, 2)

    def test_follow_treats_lookup_failure_as_non_terminal(self):
        self.mocks['parse_time'].side_effect = [1000]
        self.mock_retriever.iter_events.side_effect = lambda *a, **k: iter([])
        # First state lookup raises (transient), then reports terminal.
        self.api.get_deployment.side_effect = [
            AmplifyError('transient'),
            {'Status': 'SUCCEEDED'},
        ] + [{'Status': 'SUCCEEDED'}] * 10
        rc = self.cmd._run_main(
            _parsed_args(log_type='deployment', follow=True),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_deployment_skips_sampling_notice(self):
        # check_sampling is invoked but with 'deployment', which the real
        # implementation treats as a no-op (and so issues no
        # GetEnvironment). Here we just confirm the log-type it receives.
        self.cmd._run_main(
            _parsed_args(log_type='deployment'),
            _parsed_globals(),
        )
        self.assertEqual(
            self.mocks['check_sampling'].call_args[0][3],
            'deployment',
        )


class TestFirewallLogType(_BaseGetLogsTest):
    """--log-type firewall reads env-scoped WAF logs via GetEnvironment."""

    def test_returns_rc_0(self):
        rc = self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_events_printed(self):
        self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(),
        )
        self.assertEqual(self.mock_printer.print_event.call_count, 2)

    def test_check_sampling_called_with_firewall(self):
        self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(),
        )
        self.assertEqual(
            self.mocks['check_sampling'].call_args[0][3],
            'firewall',
        )

    def test_resolver_called_with_firewall_log_type(self):
        self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(),
        )
        resolve_call = self.mocks[
            'resolver_class'
        ].return_value.resolve.call_args
        self.assertEqual(resolve_call[0][3], 'firewall')

    def test_retriever_uses_resolved_target(self):
        resolved = self.mocks[
            'resolver_class'
        ].return_value.resolve.return_value
        self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(),
        )
        self.assertIs(self.mocks['retriever_class'].call_args[0][1], resolved)

    def test_uses_app_region_on_prod(self):
        # Firewall logs read from the caller's region, like access,
        # runtime and build logs.
        self.cmd._run_main(
            _parsed_args(log_type='firewall'),
            _parsed_globals(region='eu-west-1'),
        )
        region = self.mocks['retriever_class'].call_args[1]['region_name']
        self.assertEqual(region, 'eu-west-1')


class TestMissingLogGroup(_BaseGetLogsTest):
    """A log group that does not exist yet is a state, not a failure.

    CloudWatch creates a log group on its first write, so a fresh
    deployment that has not served a request has none. Reported at RC 0
    with a note on stderr rather than as a failed command.
    """

    def _raise_not_found(self):
        self.mock_retriever.iter_events.side_effect = (
            AmplifyResourceNotFoundError(
                'The specified log group does not exist.'
            )
        )

    def test_returns_rc_0(self):
        self._raise_not_found()
        rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)

    def test_message_written_to_stderr(self):
        self._raise_not_found()
        self.cmd._run_main(_parsed_args(), _parsed_globals())
        captured = self.captured_stderr.getvalue()
        self.assertIn('No runtime logs exist', captured)
        self.assertIn("environment 'preview'", captured)

    def test_reported_once_with_multiple_active_deployments(self):
        self.mocks['resolve_active'].return_value = _rollout()
        self._raise_not_found()
        self.cmd._run_main(_parsed_args(active=True), _parsed_globals())
        self.mock_retriever.iter_events.assert_called_once()
        self.assertEqual(
            self.captured_stderr.getvalue().count('No runtime logs exist'),
            1,
        )

    def test_events_already_read_are_printed_not_discarded(self):
        # The group clearly exists if the read returned events before it
        # failed, so claiming there are none would be false -- and would
        # drop those lines.
        def read_then_fail(*_args, **_kwargs):
            yield {'timestamp': 1100, 'message': 'line 1'}
            raise AmplifyResourceNotFoundError('gone')

        self.mock_retriever.iter_events.side_effect = read_then_fail
        self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(self.mock_printer.print_event.call_count, 1)
        self.assertNotIn(
            'No runtime logs exist', self.captured_stderr.getvalue()
        )

    def test_follow_reports_instead_of_tailing(self):
        self._raise_not_found()
        rc = self.cmd._run_main(_parsed_args(follow=True), _parsed_globals())
        self.assertEqual(rc, 0)
        self.mock_retriever.follow.assert_not_called()

    def test_deployment_log_type_names_the_deployment(self):
        self._raise_not_found()
        self.mocks['resolve_latest'].return_value = [
            dict(_DEPLOYMENT, Status='IN_PROGRESS'),
        ]
        rc = self.cmd._run_main(
            _parsed_args(log_type='deployment'), _parsed_globals()
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            "No deployment log exists for deployment 'dep0000001'",
            self.captured_stderr.getvalue(),
        )


class TestMissingGroupWithDeliveryOff(_BaseGetLogsTest):
    """An access or firewall group that is missing because its
    CloudWatch delivery is off says so and names the command that turns it
    on, instead of "Send traffic to the app", which can never bring a line.
    """

    def _missing_group(self, log_type, body):
        self.mock_retriever.iter_events.side_effect = (
            AmplifyResourceNotFoundError('The log group does not exist.')
        )
        api = self.mocks['api_class'].return_value
        api.get_environment.return_value = body
        rc = self.cmd._run_main(
            _parsed_args(log_type=log_type),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        return self.captured_stderr.getvalue()

    def test_access_never_configured(self):
        err = self._missing_group('access', {'Web': {'AccessLogConfig': {}}})
        self.assertIn("No access logs exist for environment 'preview'", err)
        self.assertIn("'Access logs': CloudWatch is 'Not configured'", err)
        self.assertIn(
            'aws amplifygen3 logs-config edit -e preview '
            '--access-log-cwl-sampling-rate <rate>',
            err,
        )
        self.assertNotIn('Send traffic', err)

    def test_access_disabled(self):
        err = self._missing_group(
            'access',
            {
                'Web': {
                    'AccessLogConfig': {
                        'CloudWatchLogsConfig': {'Status': 'DISABLED'},
                    }
                }
            },
        )
        self.assertIn("CloudWatch is 'Disabled'", err)
        self.assertNotIn('Send traffic', err)

    def test_firewall_at_zero_percent(self):
        err = self._missing_group(
            'firewall',
            {
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'SamplingRate': 0,
                        },
                    }
                ]
            },
        )
        self.assertIn('CloudWatch is sampled at 0%', err)
        self.assertIn('--firewall-log-cwl-sampling-rate <rate>', err)
        self.assertNotIn('Send traffic', err)

    def test_delivery_on_still_says_send_traffic(self):
        err = self._missing_group(
            'access',
            {
                'Web': {
                    'AccessLogConfig': {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'SamplingRate': 5,
                        },
                    }
                }
            },
        )
        self.assertIn('Send traffic to the app, then retry.', err)
        self.assertNotIn('logs-config edit', err)

    def test_unreadable_environment_claims_nothing(self):
        self.mocks[
            'api_class'
        ].return_value.get_environment.side_effect = AmplifyError('throttled')
        err = self._missing_group('access', None)
        self.assertIn('Send traffic to the app, then retry.', err)
        self.assertNotIn('is off', err)

    def test_runtime_does_not_read_the_environment(self):
        self._missing_group('runtime', {})
        self.mocks[
            'api_class'
        ].return_value.get_environment.assert_not_called()


class TestAppOverride(_BaseGetLogsTest):
    """--app overrides the amplify.jsonc / package.json / cwd chain."""

    def test_app_arg_is_forwarded_to_resolver(self):
        self.cmd._run_main(_parsed_args(app='my-app'), _parsed_globals())
        self.mocks['resolve_app_name'].assert_called_once_with(
            'my-app', config_path='amplify.jsonc'
        )

    def test_omitted_app_forwards_none(self):
        # None lets resolve_app_name fall through to its normal chain
        # (amplify.jsonc -> package.json -> cwd basename).
        self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.mocks['resolve_app_name'].assert_called_once_with(
            None, config_path='amplify.jsonc'
        )


class TestShortOptionAliases(unittest.TestCase):
    """``amplifygen3 logs get`` accepts -e for --env, -p for --app, -d for
    --deployment-id and -f for --follow.

    Exercised through the real ArgTableArgParser and the command's real
    argument table, because the wiring being tested lives in
    ``_build_arg_table`` / ``_ShortAliasArgument.add_to_parser`` -- a parser
    built by hand here would not prove the CLI accepts the flags. A non-empty
    ``remaining`` is exactly what BasicCommand turns into
    "Unknown options: ...", so it is the assertion that matters.
    """

    def _parse(self, args):
        from awscli.argparser import ArgTableArgParser

        cmd = GetLogsCommand(MagicMock())
        parser = ArgTableArgParser(cmd._build_arg_table(), {})
        return parser.parse_known_args(args)

    def test_short_env_alias(self):
        parsed, remaining = self._parse(['-e', 'production'])
        self.assertEqual(remaining, [])
        self.assertEqual(parsed.env, 'production')

    def test_short_deployment_id_alias(self):
        parsed, remaining = self._parse(['-d', 'k317k77u06'])
        self.assertEqual(remaining, [])
        self.assertEqual(parsed.deployment_id, 'k317k77u06')

    def test_short_app_alias(self):
        parsed, remaining = self._parse(['-a', 'my-app'])
        self.assertEqual(remaining, [])
        self.assertEqual(parsed.app, 'my-app')

    def test_short_follow_alias(self):
        # -f is a store_true flag, so it takes no value and must land on
        # the same dest as --follow.
        parsed, remaining = self._parse(['-f'])
        self.assertEqual(remaining, [])
        self.assertTrue(parsed.follow)

    def test_all_short_aliases_together(self):
        parsed, remaining = self._parse(
            [
                '-e',
                'production',
                '-a',
                'my-app',
                '-d',
                'k317k77u06',
                '-f',
                '--log-type',
                'build',
            ]
        )
        self.assertEqual(remaining, [])
        self.assertEqual(parsed.env, 'production')
        self.assertEqual(parsed.app, 'my-app')
        self.assertEqual(parsed.deployment_id, 'k317k77u06')
        self.assertTrue(parsed.follow)
        self.assertEqual(parsed.log_type, 'build')

    def test_log_type_deployment_and_its_build_alias_parse(self):
        for log_type in ('deployment', 'build'):
            with self.subTest(log_type=log_type):
                parsed, remaining = self._parse(['--log-type', log_type])
                self.assertEqual(remaining, [])
                self.assertEqual(parsed.log_type, log_type)

    def test_log_type_help_names_build_as_the_alias(self):
        spec = next(
            a for a in GetLogsCommand.ARG_TABLE if a['name'] == 'log-type'
        )
        self.assertIn("'deployment' (alias 'build')", spec['help_text'])

    def test_long_forms_still_accepted(self):
        parsed, remaining = self._parse(
            [
                '--env',
                'production',
                '--app',
                'my-app',
                '--deployment-id',
                'k317k77u06',
                '--follow',
            ]
        )
        self.assertEqual(remaining, [])
        self.assertEqual(parsed.env, 'production')
        self.assertEqual(parsed.app, 'my-app')
        self.assertEqual(parsed.deployment_id, 'k317k77u06')
        self.assertTrue(parsed.follow)

    def test_defaults_preserved_when_aliases_omitted(self):
        # The alias rebinding must not drop the ARG_TABLE defaults.
        parsed, remaining = self._parse([])
        self.assertEqual(remaining, [])
        self.assertEqual(parsed.env, 'preview')
        self.assertIsNone(parsed.app)
        self.assertIsNone(parsed.deployment_id)
        self.assertFalse(parsed.follow)

    def test_follow_alias_keeps_boolean_arg_table_entry(self):
        # Rebinding --follow must not turn the flag into a value-taking
        # option: the whole ARG_TABLE spec (including action='store_true')
        # is forwarded to _ShortAliasArgument.
        arg = GetLogsCommand(MagicMock())._build_arg_table()['follow']
        self.assertEqual(arg.cli_type_name, 'boolean')
        self.assertIs(arg.cli_type, bool)

    def test_access_help_says_it_has_the_backend_and_is_sampled(self):
        spec = next(
            a for a in GetLogsCommand.ARG_TABLE if a['name'] == 'log-type'
        )
        self.assertIn(
            "'access' for the requests the environment served, the "
            "backend's included (sampled)",
            spec['help_text'],
        )
        self.assertIn(
            "Access logs include the backend's requests.",
            GetLogsCommand.DESCRIPTION,
        )

    def test_choices_still_enforced_after_rebinding(self):
        # Guard for the spec pass-through: rebinding the aliased entries
        # must leave the rest of the table intact, so an invalid
        # --log-type is still rejected.
        from awscli.argparser import ArgParseException

        with self.assertRaises(ArgParseException):
            self._parse(['--log-type', 'bogus'])

    def test_unknown_short_option_still_rejected(self):
        _, remaining = self._parse(['-z', 'bogus'])
        self.assertEqual(remaining, ['-z', 'bogus'])

    def test_option_registration_order_is_unchanged(self):
        # Entries are swapped in place so help output order is unaffected.
        cmd = GetLogsCommand(MagicMock())
        self.assertEqual(
            list(cmd._build_arg_table()),
            [arg['name'] for arg in GetLogsCommand.ARG_TABLE],
        )


class TestBackendLogTypes(_BaseGetLogsTest):
    """--log-type database reads the backend's per-environment
    group, like access and firewall do."""

    def test_database_resolves_its_log_type(self):
        rc = self.cmd._run_main(
            _parsed_args(log_type='database'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        args = self.mocks['resolver_class'].return_value.resolve.call_args[0]
        self.assertEqual(args[3], 'database')

    def test_backend_logs_use_app_region_on_prod(self):
        self.cmd._run_main(
            _parsed_args(log_type='database'),
            _parsed_globals(region='eu-west-1'),
        )
        region = self.mocks['retriever_class'].call_args[1]['region_name']
        self.assertEqual(region, 'eu-west-1')

    def test_missing_database_group_reports_and_exits_0(self):
        self.mock_retriever.iter_events.side_effect = (
            AmplifyResourceNotFoundError('gone')
        )
        rc = self.cmd._run_main(
            _parsed_args(log_type='database'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            'No database logs exist',
            self.captured_stderr.getvalue(),
        )

    def _empty(self, env_body):
        self.mocks[
            'api_class'
        ].return_value.get_environment.return_value = env_body
        self.mock_retriever.iter_events.return_value = iter([])

    def test_empty_read_with_delivery_never_configured_says_turn_it_on(self):
        self._empty({})
        self.cmd._run_main(
            _parsed_args(log_type='database'),
            _parsed_globals(),
        )
        stderr = self.captured_stderr.getvalue()
        self.assertIn("'Database logs' is 'Not configured'", stderr)
        self.assertIn(
            'aws amplifygen3 logs-config edit -e preview '
            '--database-log-cwl-sampling-rate <rate>',
            stderr,
        )
        self.assertNotIn('retry', stderr)

    def test_empty_read_with_delivery_on_says_lines_can_lag(self):
        self._empty(
            {
                'Backend': {
                    'DatabaseLogConfig': {
                        'CloudWatchLogsConfig': {'Status': 'ENABLED'},
                    }
                }
            }
        )
        self.cmd._run_main(
            _parsed_args(log_type='database'),
            _parsed_globals(),
        )
        self.assertEqual(
            self.captured_stderr.getvalue(),
            (
                "No database lines for environment 'preview' in this time "
                'window. Delivery is on; lines reach CloudWatch 1 to 3 minutes '
                'after the backend writes them, so retry in a few minutes, or '
                'widen the window with --since.\n'
            ),
        )

    def test_empty_read_with_filter_says_no_line_matched(self):
        self._empty(
            {
                'Backend': {
                    'DatabaseLogConfig': {
                        'CloudWatchLogsConfig': {'Status': 'ENABLED'},
                    }
                }
            }
        )
        self.cmd._run_main(
            _parsed_args(log_type='database', filter='ERROR', since='1h'),
            _parsed_globals(),
        )
        self.assertEqual(
            self.captured_stderr.getvalue(),
            (
                "No database lines for environment 'preview' matched the filter "
                f"'ERROR' from {format_timestamp(0.5)} to "
                f'{format_timestamp(1)}. Delivery is on. Try a broader filter, '
                'or widen the window with --since.\n'
            ),
        )

    def test_empty_read_with_filter_and_unreadable_setting(self):
        self.mocks[
            'api_class'
        ].return_value.get_environment.side_effect = AmplifyError('denied')
        self.mock_retriever.iter_events.return_value = iter([])
        self.cmd._run_main(
            _parsed_args(log_type='database', filter='ERROR', since='1h'),
            _parsed_globals(),
        )
        stderr = self.captured_stderr.getvalue()
        self.assertIn(
            "No database lines for environment 'preview' matched the filter "
            "'ERROR'",
            stderr,
        )
        self.assertIn(
            'The delivery setting could not be read; check that database '
            "logs are turned on with 'aws amplifygen3 logs-config get "
            "-e preview'.",
            stderr,
        )
        self.assertNotIn('minutes', stderr)

    def test_branch_selection_alone_is_not_a_user_filter(self):
        # --branch-arn sends a filter pattern of its own; the caller still
        # passed no --filter, so the no-filter wording stays.
        self._empty(
            {
                'Backend': {
                    'DatabaseLogConfig': {
                        'CloudWatchLogsConfig': {'Status': 'ENABLED'},
                    }
                }
            }
        )
        self.mocks[
            'api_class'
        ].return_value.get_branch.return_value = _GET_BRANCH
        self.cmd._run_main(
            _parsed_args(log_type='database', branch_arn=_BRANCH_ARN),
            _parsed_globals(),
        )
        stderr = self.captured_stderr.getvalue()
        self.assertIn('Delivery is on', stderr)
        self.assertNotIn('matched', stderr)

    def test_lines_found_print_no_note(self):
        self.mock_retriever.iter_events.return_value = iter(
            [
                {'timestamp': 1100, 'message': 'x'},
            ]
        )
        self.cmd._run_main(
            _parsed_args(log_type='database'),
            _parsed_globals(),
        )
        self.assertEqual(self.captured_stderr.getvalue(), '')


_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/arn-app/environment/'
    'prod/branch/main'
)
_BACKEND_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/arn-app/environment/'
    'prod/backend-branch/br-0a1b2c3d_main'
)
# Where the --branch-arn error sends the caller for an ARN.
_ARN_POINTER = (
    "'aws amplifygen3 branch get --name <branch> --env <env>' shows a "
    "branch's ARN, and 'aws amplifygen3 branch list --env <env> --output "
    "json' lists them."
)
# GetBranch for _BRANCH_ARN: the database it names is the backend's br- id.
_GET_BRANCH = {
    'AppName': 'arn-app',
    'EnvironmentName': 'prod',
    'BranchName': 'main',
    'BranchArn': _BRANCH_ARN,
    'Backend': {
        'DatabaseConnection': {
            'Host': 'br-0a1b2c3d.shard-0.db.example',
            'Port': 5432,
            'Username': 'amplify_admin',
            'DatabaseName': 'br-0a1b2c3d',
        },
    },
}


def _db_event(deployment_id, database_name, timestamp):
    """A database log event as Ingestion Hub delivers it."""
    record = {'database_name': database_name, 'event_message': 'ERROR: x'}
    if deployment_id is not None:
        record['deployment_id'] = deployment_id
    return {'timestamp': timestamp, 'message': json.dumps(record)}


def _printed_timestamps(printer):
    return [c[0][0]['timestamp'] for c in printer.print_event.call_args_list]


class TestBranchFilter(_BaseGetLogsTest):
    """--branch-arn narrows database logs to one branch: its lines in the
    environment's stream, by the database_name GetBranch reports."""

    def setUp(self):
        super().setUp()
        self.api = self.mocks['api_class'].return_value
        self.api.get_branch.return_value = _GET_BRANCH

    def _run(self, **overrides):
        args = dict(log_type='database')
        args.update(overrides)
        return self.cmd._run_main(_parsed_args(**args), _parsed_globals())

    def _resolve_call(self):
        return self.mocks['resolver_class'].return_value.resolve.call_args

    def _branch_sent(self):
        return self._resolve_call()[1].get('branch_id')

    def _stderr(self):
        return self.captured_stderr.getvalue()

    def test_arn_scopes_database_logs_to_its_branch(self):
        self.mocks['check_env'].return_value = 'prod'
        rc = self._run(branch_arn=_BRANCH_ARN)
        self.assertEqual(rc, 0)
        self.assertEqual(self._branch_sent(), 'br-0a1b2c3d')

    def test_arn_names_the_app_and_environment(self):
        self.mocks['check_env'].side_effect = lambda dep, env: env
        self._run(branch_arn=_BRANCH_ARN, env='prod')
        self.mocks['resolve_app_name'].assert_not_called()
        app, env = self._resolve_call()[0][:2]
        self.assertEqual((app, env), ('arn-app', 'prod'))
        self.assertEqual(
            self.mocks['resolve_latest'].call_args[0][1:],
            ('arn-app', 'prod'),
        )
        self.assertNotIn('Warning', self._stderr())

    def test_warns_when_app_differs_from_the_arn(self):
        self._run(branch_arn=_BRANCH_ARN, app='other')
        self.assertIn(
            'belongs to app arn-app, not other. Showing logs for arn-app.',
            self._stderr(),
        )

    def test_default_env_does_not_warn(self):
        # --env defaults to preview, so an ARN for prod alone is the common
        # call and must not be told it disagrees with an --env never passed.
        self.mocks['check_env'].side_effect = lambda dep, env: env
        self._run(branch_arn=_BRANCH_ARN)
        self.assertNotIn('Warning', self._stderr())
        self.assertEqual(self._resolve_call()[0][1], 'prod')

    def test_rejected_for_other_log_types_before_any_call(self):
        for log_type in (
            'runtime',
            'access',
            'deployment',
            'build',
            'firewall',
        ):
            with self.subTest(log_type=log_type):
                rc = self._run(log_type=log_type, branch_arn=_BRANCH_ARN)
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertIn(
                    '--branch-arn requires --log-type database.',
                    self._stderr(),
                )
        self.mocks['api_class'].assert_not_called()

    def test_rejects_an_arn_that_is_not_a_branch(self):
        for arn in (
            'not-an-arn',
            'arn:aws:amplifygen3:us-east-1:1:app/a/environment/e',
            'arn:aws:amplifygen3:us-east-1:1:app/a/environment/e/branch/',
        ):
            with self.subTest(arn=arn):
                rc = self._run(branch_arn=arn)
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertIn('is not a branch ARN', self._stderr())
        self.mocks['api_class'].assert_not_called()

    def test_a_malformed_arn_names_a_command_that_shows_one(self):
        # Branch list's table has no ARN column.
        rc = self._run(branch_arn='bogus')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(_ARN_POINTER, self._stderr())

    def test_the_help_names_a_command_that_shows_an_arn(self):
        help_text = (
            GetLogsCommand(MagicMock())
            ._build_arg_table()['branch-arn']
            .documentation
        )
        self.assertIn(
            '``aws amplifygen3 branch get --name &lt;branch&gt; --env '
            "&lt;env&gt;`` shows a branch's ARN",
            help_text,
        )

    def test_the_command_named_prints_the_arn(self):
        # The pointer holds only while branch get's view prints the ARN
        # (branch list's table has none: test_list test_arn_is_not_in_the_table).
        out = StringIO()
        _print_branch_detail(_GET_BRANCH, 'arn-app', 'prod', stream=out)
        self.assertIn(f'ARN:         {_BRANCH_ARN}', out.getvalue())

    def test_rejects_a_backend_branch_arn_by_name(self):
        # An old backend-branch ARN is not a branch ARN, so it is refused
        # with the generic message before any call.
        rc = self._run(branch_arn=_BACKEND_BRANCH_ARN)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('is not a branch ARN', self._stderr())
        self.mocks['api_class'].assert_not_called()

    def test_reads_the_database_name_from_get_branch(self):
        rc = self._run(branch_arn=_BRANCH_ARN)
        self.assertEqual(rc, 0)
        self.api.get_branch.assert_called_once_with('arn-app', 'prod', 'main')
        self.assertEqual(self._stderr(), '')

    def test_a_branch_with_no_database_reads_no_logs(self):
        for backend in (
            {},
            {'Url': 'https://b.example/'},
            {'DatabaseConnection': {}},
        ):
            with self.subTest(backend=backend):
                self.captured_stderr.truncate(0)
                self.captured_stderr.seek(0)
                self.mocks['retriever_class'].reset_mock()
                self.mocks['parse_time'].side_effect = [1000, 2000]
                self.api.get_branch.return_value = dict(
                    _GET_BRANCH,
                    Backend=backend,
                )
                rc = self._run(branch_arn=_BRANCH_ARN)
                self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
                self.assertIn(
                    "Branch 'main' in environment 'prod' reports no database",
                    self._stderr(),
                )
                self.mocks['retriever_class'].assert_not_called()

    def _no_database_with_status(self, status):
        self.captured_stderr.truncate(0)
        self.captured_stderr.seek(0)
        self.mocks['retriever_class'].reset_mock()
        self.mocks['parse_time'].side_effect = [1000, 2000]
        self.api.get_branch.return_value = dict(
            _GET_BRANCH, Backend={'Status': status}
        )
        rc = self._run(branch_arn=_BRANCH_ARN)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.mocks['retriever_class'].assert_not_called()
        return self._stderr()

    def test_a_paused_backend_says_to_resume_it(self):
        for status in ('PAUSED', 'PAUSING'):
            with self.subTest(status):
                text = self._no_database_with_status(status)
                self.assertIn(
                    "Branch 'main' in environment 'prod' reports no database",
                    text,
                )
                self.assertIn(f'its backend is {status}', text)
                self.assertIn(
                    "'aws amplifygen3 backend resume --app arn-app'", text
                )
                self.assertIn(
                    'aws amplifygen3 branch get --app arn-app --env prod '
                    '--name main',
                    text,
                )
                # The storage-limit pause is the one a resume may not clear,
                # and the hint says so without the service's internal name.
                self.assertIn('resuming it is refused until the plan', text)
                self.assertNotIn('Check that the app has a backend', text)

    def test_a_backend_coming_up_says_to_retry(self):
        for status in ('CREATING', 'RESUMING'):
            with self.subTest(status):
                text = self._no_database_with_status(status)
                self.assertIn(f'its backend is {status}', text)
                self.assertIn('Retry once', text)
                self.assertIn('shows READY', text)
                self.assertNotIn('backend resume', text)
                self.assertNotIn('Check that the app has a backend', text)

    def test_a_branch_being_deleted_says_so(self):
        text = self._no_database_with_status('DELETING')
        self.assertIn('the branch is being deleted', text)
        self.assertIn(
            'aws amplifygen3 branch list --app arn-app --env prod', text
        )
        self.assertNotIn('Check that the app has a backend', text)

    def test_a_branch_that_failed_to_create_says_so(self):
        text = self._no_database_with_status('FAILED_TO_CREATE')
        self.assertIn('its backend failed to create', text)
        self.assertNotIn('Check that the app has a backend', text)

    def test_a_ready_or_unfamiliar_status_keeps_the_general_hint(self):
        for status in ('READY', 'SOMETHING_NEW'):
            with self.subTest(status):
                text = self._no_database_with_status(status)
                self.assertIn(
                    'Check that the app has a backend and a deployment has '
                    'provisioned this branch.',
                    text,
                )

    def test_a_missing_branch_is_reported(self):
        self.api.get_branch.side_effect = AmplifyResourceNotFoundError(
            'Branch main not found.'
        )
        rc = self._run(branch_arn=_BRANCH_ARN)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(
            "Branch 'main' not found in environment 'prod' of app 'arn-app'.",
            self._stderr(),
        )
        self.mocks['retriever_class'].assert_not_called()

    def test_bad_deployment_id_is_rejected_before_any_call(self):
        rc = self._run(deployment_id='a" || 1', branch_arn=_BRANCH_ARN)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            '--deployment-id must be exactly 10 lowercase', self._stderr()
        )
        self.mocks['api_class'].assert_not_called()

    def test_scope_flags_do_not_narrow_to_a_branch(self):
        # Only --branch-arn narrows: a deployment's own
        # branch is never used, whichever scope flag selected it.
        deployment = dict(_DEPLOYMENT, Branch={'BranchArn': _BRANCH_ARN})
        for flag in (
            {},
            {'latest': True},
            {'active': True},
            {'deployment_id': 'dep0000001'},
        ):
            with self.subTest(flag=flag):
                self.mocks['parse_time'].side_effect = [1000, 2000]
                for name in (
                    'resolve_latest',
                    'resolve_active',
                    'resolve_by_id',
                ):
                    self.mocks[name].return_value = [dict(deployment)]
                self._run(log_type='database', **flag)
                self.assertIsNone(self._branch_sent())

    def test_deployment_id_with_the_arn_reads_its_lines_on_that_branch(self):
        # -d keeps its deployment_id filter and window; the ARN adds the
        # branch's database_name.
        self.mocks['check_env'].return_value = 'prod'
        rc = self._run(deployment_id='dep0000001', branch_arn=_BRANCH_ARN)
        self.assertEqual(rc, 0)
        self.assertEqual(self._branch_sent(), 'br-0a1b2c3d')
        self.assertEqual(
            self.mock_retriever.iter_events.call_args[0][2],
            '{ ($.deployment_id = "dep0000001") && '
            '($.database_name = "br-0a1b2c3d") }',
        )

    def test_deployment_id_and_text_filter_keep_only_the_branch_lines(self):
        self.mocks['check_env'].return_value = 'prod'
        self.mock_retriever.iter_events.return_value = iter(
            [
                _db_event('dep0000001', 'br-0a1b2c3d', 1500),
                _db_event('dep0000001', 'br-other', 1501),
                _db_event('dep0000002', 'br-0a1b2c3d', 1502),
            ]
        )
        rc = self._run(
            deployment_id='dep0000001',
            filter='ERROR',
            branch_arn=_BRANCH_ARN,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.mock_retriever.iter_events.call_args[0][2],
            'ERROR',
        )
        self.assertEqual(_printed_timestamps(self.mock_printer), [1500])

    def test_lines_are_picked_by_database_name(self):
        self.mocks['check_env'].return_value = 'prod'
        rc = self._run(branch_arn=_BRANCH_ARN)
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.mock_retriever.iter_events.call_args[0][2],
            '{ $.database_name = "br-0a1b2c3d" }',
        )

    def test_json_filter_is_anded_with_the_branch(self):
        self.mocks['check_env'].return_value = 'prod'
        self._run(
            filter='{ $.error_severity = "ERROR" }',
            branch_arn=_BRANCH_ARN,
        )
        self.assertEqual(
            self.mock_retriever.iter_events.call_args[0][2],
            '{ ($.database_name = "br-0a1b2c3d") && '
            '($.error_severity = "ERROR") }',
        )

    def test_combines_with_a_filter(self):
        # CloudWatch cannot AND a text pattern with a JSON one: the text is
        # sent as given and the branch is checked on each line.
        self.mocks['check_env'].return_value = 'prod'
        self.mock_retriever.iter_events.return_value = iter(
            [
                _db_event(None, 'br-0a1b2c3d', 1500),
                _db_event(None, 'br-other', 1501),
                {'timestamp': 1502, 'message': 'not json'},
            ]
        )
        rc = self._run(filter='ERROR', branch_arn=_BRANCH_ARN)
        self.assertEqual(rc, 0)
        self.assertEqual(self._branch_sent(), 'br-0a1b2c3d')
        self.assertEqual(
            self.mock_retriever.iter_events.call_args[0][2],
            'ERROR',
        )
        self.assertEqual(_printed_timestamps(self.mock_printer), [1500])

    def test_text_filter_follow_keeps_only_the_branch_lines(self):
        self.mocks['check_env'].return_value = 'prod'
        self.mock_retriever.iter_events.return_value = iter([])
        self.mock_retriever.follow.return_value = iter(
            [
                _db_event(None, 'br-other', 1600),
                _db_event(None, 'br-0a1b2c3d', 1601),
            ]
        )
        self._run(
            filter='ERROR',
            branch_arn=_BRANCH_ARN,
            follow=True,
            timeout='5s',
        )
        self.assertEqual(self.mock_retriever.follow.call_args[0][1], 'ERROR')
        self.assertEqual(_printed_timestamps(self.mock_printer), [1601])

    def test_the_retriever_reads_the_environment_stream_and_follow_keeps_it(
        self,
    ):
        # Real resolver: the target handed to the retriever, which --follow
        # reuses, carries the environment's database stream.
        from awscli.customizations.amplifygen3.logs.logs import (
            LogGroupResolver,
        )

        self.mocks['resolver_class'].side_effect = LogGroupResolver
        self.mocks['check_env'].return_value = 'prod'
        self._run(branch_arn=_BRANCH_ARN, follow=True, timeout='5s')
        target = self.mocks['retriever_class'].call_args[0][1]
        self.assertEqual(
            target.log_stream_prefix,
            'amplifygen3_database_logs/app/arn-app/environment/prod/CWL',
        )
        self.mock_retriever.follow.assert_called_once()
        self.assertEqual(
            self.mock_retriever.follow.call_args[0][1],
            '{ $.database_name = "br-0a1b2c3d" }',
        )


class TestFindARequest(_BaseGetLogsTest):
    """One request's lines are found with --filter; --request-id is gone."""

    _PATTERN = '{ $.request_id = "req-7f3a" }'

    def test_parser_rejects_request_id(self):
        from awscli.argparser import ArgTableArgParser

        parser = ArgTableArgParser(
            GetLogsCommand(MagicMock())._build_arg_table(),
            {},
        )
        parsed, remaining = parser.parse_known_args(
            ['--log-type', 'access', '--request-id', 'req-1'],
        )
        self.assertEqual(remaining, ['--request-id', 'req-1'])
        self.assertFalse(hasattr(parsed, 'request_id'))

    def test_help_does_not_name_request_id(self):
        names = {a['name'] for a in self.cmd.ARG_TABLE}
        self.assertNotIn('request-id', names)
        self.assertNotIn('request-id', self.cmd.DESCRIPTION)

    def test_a_request_id_filter_is_sent_as_given(self):
        rc = self.cmd._run_main(
            _parsed_args(log_type='access', filter=self._PATTERN),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.mock_retriever.iter_events.call_args[0][2],
            self._PATTERN,
        )

    def test_follow_sends_the_same_filter(self):
        self.cmd._run_main(
            _parsed_args(
                log_type='access',
                filter=self._PATTERN,
                follow=True,
            ),
            _parsed_globals(),
        )
        self.assertEqual(
            self.mock_retriever.follow.call_args[0][1],
            self._PATTERN,
        )

    def test_log_type_help_says_nothing_about_delivery_or_launch_stage(self):
        names = {a['name']: a for a in self.cmd.ARG_TABLE}
        text = names['log-type']['help_text']
        self.assertNotIn('delivered', text)
        self.assertNotIn('carry no', text)
        self.assertNotIn('Beta', text)

    def test_database_without_a_filter_is_unaffected(self):
        rc = self.cmd._run_main(
            _parsed_args(log_type='database'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.assertIsNone(self.mock_retriever.iter_events.call_args[0][2])


def _ms(iso):
    from datetime import datetime

    dt = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    return int(dt.timestamp() * 1000)


_STARTED = '2026-10-26T17:00:00Z'
_ENDED = '2026-10-26T17:01:00Z'
_GRACE_MS = 2 * 60 * 1000


class TestDeploymentDatabaseLogs(_BaseGetLogsTest):
    """-d <id> --log-type database shows only that deployment's migration
    lines, over the deployment's own window plus a grace period."""

    def setUp(self):
        super().setUp()
        self._sleep_patcher = patch(
            'awscli.customizations.amplifygen3.logs.get.time.sleep'
        )
        self.sleep = self._sleep_patcher.start()
        self.api = self.mocks['api_class'].return_value
        self.deployment = dict(
            _DEPLOYMENT,
            StartedAt=_STARTED,
            EndedAt=_ENDED,
            Status='FAILED',
        )
        self.mocks['resolve_by_id'].return_value = [self.deployment]
        self.api.get_deployment.return_value = self.deployment
        # Long after the grace period, unless a test says otherwise.
        self.mocks['now_ms'].return_value = _ms(_ENDED) + 10 * _GRACE_MS
        self.mock_retriever.iter_events.side_effect = None
        self.mock_retriever.iter_events.return_value = iter(
            [
                {
                    'timestamp': _ms(_STARTED) + 1,
                    'message': '{"deployment_id": "dep0000001", "message": "m1"}',
                },
            ]
        )

    def tearDown(self):
        self._sleep_patcher.stop()
        super().tearDown()

    def _run(self, **overrides):
        args = dict(log_type='database', deployment_id='dep0000001')
        args.update(overrides)
        return self.cmd._run_main(_parsed_args(**args), _parsed_globals())

    def _iter_call(self, index=0):
        return self.mock_retriever.iter_events.call_args_list[index][0]

    def _stderr(self):
        return self.captured_stderr.getvalue()

    def test_sends_the_deployment_filter(self):
        self.assertEqual(self._run(), 0)
        self.assertEqual(
            self._iter_call()[2],
            '{ $.deployment_id = "dep0000001" }',
        )

    def test_reads_the_deployment_window_plus_grace(self):
        self._run()
        start_ms, end_ms = self._iter_call()[:2]
        self.assertEqual(start_ms, _ms(_STARTED))
        self.assertEqual(end_ms, _ms(_ENDED) + _GRACE_MS)

    def test_window_starts_at_created_at_without_started_at(self):
        del self.deployment['StartedAt']
        self._run()
        self.assertEqual(self._iter_call()[0], _ms(_DEPLOYMENT['CreatedAt']))

    def test_running_deployment_reads_until_now(self):
        del self.deployment['EndedAt']
        self.deployment['Status'] = 'IN_PROGRESS'
        self.mocks['now_ms'].return_value = _ms(_STARTED) + 30000
        self._run()
        self.assertEqual(self._iter_call()[1], _ms(_STARTED) + 30000)

    def test_accepts_datetime_timestamps(self):
        from datetime import datetime, timezone

        self.deployment['StartedAt'] = datetime(
            2026,
            10,
            26,
            17,
            0,
            tzinfo=timezone.utc,
        )
        self._run()
        self.assertEqual(self._iter_call()[0], _ms(_STARTED))

    def test_since_overrides_the_start(self):
        self._run(since='30m')
        self.assertEqual(self._iter_call()[0], 500)

    def test_explicit_end_time_overrides_the_end(self):
        self._run(end_time='2026-10-26T17:00:30Z')
        self.assertEqual(self._iter_call()[1], 2000)

    def test_json_filter_is_anded_in_the_query(self):
        self._run(filter='{ $.error_severity = "ERROR" }')
        self.assertEqual(
            self._iter_call()[2],
            '{ ($.deployment_id = "dep0000001") && ($.error_severity = "ERROR") }',
        )

    def test_text_filter_is_sent_and_deployment_checked_locally(self):
        self.mock_retriever.iter_events.return_value = iter(
            [
                {
                    'timestamp': 1,
                    'message': '{"deployment_id": "dep0000001", "m": "ERROR a"}',
                },
                {
                    'timestamp': 2,
                    'message': '{"deployment_id": "dep0000002", "m": "ERROR b"}',
                },
                {'timestamp': 3, 'message': '{"m": "ERROR c"}'},
                {'timestamp': 4, 'message': 'ERROR not json'},
            ]
        )
        self._run(filter='ERROR')
        self.assertEqual(self._iter_call()[2], 'ERROR')
        printed = [
            c[0][0]['message']
            for c in self.mock_printer.print_event.call_args_list
        ]
        self.assertEqual(
            printed,
            ['{"deployment_id": "dep0000001", "m": "ERROR a"}'],
        )

    def test_rejects_an_id_that_could_change_the_pattern(self):
        rc = self._run(deployment_id='x" || $.a = "b')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.mocks['resolve_by_id'].assert_not_called()

    def test_uses_the_deployments_environment(self):
        self.mocks['check_env'].return_value = 'prod'
        self._run()
        args = self.mocks['resolver_class'].return_value.resolve.call_args[0]
        self.assertEqual(args[1], 'prod')
        self.assertEqual(args[3], 'database')

    def test_lines_still_in_grace_say_to_retry(self):
        self.api.get_environment.return_value = dict(_DB_ON)
        self.mocks['now_ms'].return_value = _ms(_ENDED) + 30000
        self.mock_retriever.iter_events.return_value = iter([])
        self._run()
        self.assertEqual(
            self._stderr(),
            (
                'No database lines for deployment dep0000001 yet. They can arrive up '
                'to 2 minutes after it ends; retry then, or add --follow to wait '
                'for them.\n'
            ),
        )

    def test_no_lines_after_grace_says_there_are_none(self):
        self.api.get_environment.return_value = dict(_DB_ON)
        self.deployment['StatusReasonCode'] = 'COLLAPSED'
        self.mock_retriever.iter_events.return_value = iter([])
        self._run()
        self.assertEqual(
            self._stderr(),
            'Deployment dep0000001 wrote no database lines. '
            'Deployment dep0000001 FAILED (COLLAPSED)\n',
        )

    def test_filter_with_no_match_after_grace_says_no_line_matched(self):
        self.api.get_environment.return_value = dict(_DB_ON)
        self.mock_retriever.iter_events.return_value = iter([])
        self._run(filter='ERROR')
        start_s = _ms(_STARTED) / 1000
        end_s = (_ms(_ENDED) + _GRACE_MS) / 1000
        self.assertEqual(
            self._stderr(),
            (
                "No database lines for deployment dep0000001 matched the filter "
                f"'ERROR' from {format_timestamp(start_s)} to "
                f'{format_timestamp(end_s)}. Delivery is on. Try a broader '
                'filter, or widen the window with --since.\n'
            ),
        )

    def test_filter_with_unreadable_setting_says_where_to_check(self):
        self.api.get_environment.side_effect = AmplifyError('denied')
        self.mock_retriever.iter_events.return_value = iter([])
        self._run(filter='ERROR')
        stderr = self._stderr()
        self.assertIn(
            'No database lines for deployment dep0000001 matched', stderr
        )
        self.assertIn(
            'The delivery setting could not be read; check that database '
            "logs are turned on with 'aws amplifygen3 logs-config get "
            "-e preview'.",
            stderr,
        )
        self.assertNotIn('minutes', stderr)

    def test_filter_within_grace_still_says_lines_can_arrive(self):
        # The deployment's lines may still be on their way, filter or not.
        self.api.get_environment.return_value = dict(_DB_ON)
        self.mocks['now_ms'].return_value = _ms(_ENDED) + 30000
        self.mock_retriever.iter_events.return_value = iter([])
        self._run(filter='ERROR')
        self.assertIn(
            'No database lines for deployment dep0000001 yet.', self._stderr()
        )

    def test_no_lines_with_delivery_off_says_how_to_turn_it_on(self):
        self.api.get_environment.return_value = dict(_DB_OFF)
        self.mock_retriever.iter_events.return_value = iter([])
        self._run()
        self.assertIn(
            '--database-log-cwl-sampling-rate <rate>', self._stderr()
        )
        self.assertNotIn('retry', self._stderr())

    def test_missing_group_reports_and_exits_0(self):
        self.mock_retriever.iter_events.side_effect = (
            AmplifyResourceNotFoundError('gone')
        )
        self.assertEqual(self._run(), 0)
        self.assertIn('No database logs exist', self._stderr())

    def test_follow_after_grace_exits_without_waiting(self):
        self.assertEqual(self._run(follow=True), 0)
        self.api.get_deployment.assert_called()
        self.sleep.assert_not_called()
        self.assertNotIn('late database lines', self._stderr())

    def test_follow_keeps_polling_until_the_grace_period_passes(self):
        end = _ms(_ENDED) + _GRACE_MS
        clock = iter([end - 6000, end - 4000, end - 2000, end, end + 2000])
        self.mocks['now_ms'].side_effect = lambda: next(clock)
        self.mock_retriever.iter_events.side_effect = lambda *a, **k: iter([])
        self.assertEqual(self._run(follow=True), 0)
        self.assertIn('late database lines', self._stderr())
        self.assertGreaterEqual(self.mock_retriever.iter_events.call_count, 3)
        self.assertIsNone(next(clock, None))

    def test_follow_polls_a_running_deployment_until_terminal(self):
        running = dict(self.deployment, Status='IN_PROGRESS')
        del running['EndedAt']
        self.mocks['resolve_by_id'].return_value = [running]
        self.api.get_deployment.side_effect = [running, self.deployment]
        self.mock_retriever.iter_events.side_effect = lambda *a, **k: iter([])
        self.assertEqual(self._run(follow=True), 0)
        self.assertEqual(self.api.get_deployment.call_count, 2)

    def test_follow_drains_with_the_deployment_filter(self):
        self.mock_retriever.iter_events.side_effect = lambda *a, **k: iter([])
        self._run(follow=True)
        patterns = {
            c[0][2] for c in self.mock_retriever.iter_events.call_args_list
        }
        self.assertEqual(patterns, {'{ $.deployment_id = "dep0000001" }'})

    def test_follow_deadline_during_grace_says_lines_may_still_arrive(self):
        clock = {'t': 0.0}
        self.sleep.side_effect = lambda seconds: clock.__setitem__(
            't', clock['t'] + seconds
        )
        self.mocks['now_ms'].return_value = _ms(_ENDED)
        self.mock_retriever.iter_events.side_effect = lambda *a, **k: iter([])
        rc = self.cmd._follow_build(
            self.api,
            self.mock_retriever,
            'sample-app',
            'preview',
            'dep0000001',
            None,
            self.mock_printer,
            0,
            timeout_seconds=10,
            capped=False,
            explicit=True,
            grace_ms=_GRACE_MS,
            what='Stopped following the deployment',
            _now=lambda: clock['t'],
        )
        self.assertEqual(rc, 0)
        self.assertLess(clock['t'], 10)
        self.assertIn(
            'Stopped following the deployment after 10s (--timeout). '
            'Late database lines may still arrive.',
            self._stderr(),
        )

    def _follow_timeout(self, environ, **overrides):
        """The (timeout_seconds, capped) the -d database follow gets."""
        with (
            patch.dict('os.environ', environ, clear=True),
            patch.object(
                self.cmd,
                '_follow_build',
                return_value=0,
            ) as follow_build,
        ):
            self._run(follow=True, **overrides)
        kwargs = follow_build.call_args.kwargs
        return kwargs['timeout_seconds'], kwargs['capped']

    def test_follow_is_capped_at_two_minutes_in_ci(self):
        self.assertEqual(self._follow_timeout({'CI': 'true'}), (120, True))

    def test_follow_timeout_overrides_the_ci_cap(self):
        self.assertEqual(
            self._follow_timeout({'CI': 'true'}, timeout='5m'),
            (300, False),
        )

    def test_follow_keeps_the_terminal_ceiling_outside_ci(self):
        self.assertEqual(self._follow_timeout({}), (1800.0, False))

    def test_follow_never_tails_the_whole_environment(self):
        self._run(follow=True)
        self.mock_retriever.follow.assert_not_called()

    def test_without_deployment_id_the_database_log_is_unchanged(self):
        self.mock_retriever.iter_events.return_value = iter([])
        self.mocks['parse_time'].side_effect = [1000, 2000]
        self.cmd._run_main(
            _parsed_args(log_type='database'),
            _parsed_globals(),
        )
        self.assertEqual(self._iter_call(), (1000, 2000, None))

    def test_other_log_types_with_deployment_id_are_unchanged(self):
        for log_type in ('runtime', 'access', 'firewall'):
            with self.subTest(log_type=log_type):
                self.mock_retriever.iter_events.reset_mock()
                self.mock_retriever.iter_events.return_value = iter([])
                self.mocks['parse_time'].side_effect = [1000, 2000]
                self.captured_stderr.seek(0)
                self.captured_stderr.truncate()
                self._run(log_type=log_type)
                self.assertEqual(self._iter_call(), (1000, 2000, None))
                # The read found nothing, so the only stderr is the note
                # saying so; nothing about deployment database logs.
                self.assertTrue(
                    self._stderr().startswith(
                        f"No {log_type} lines for environment "
                    ),
                    self._stderr(),
                )


_DB_ON = {
    'Backend': {
        'DatabaseLogConfig': {'CloudWatchLogsConfig': {'Status': 'ENABLED'}}
    },
}
_DB_OFF = {
    'Backend': {
        'DatabaseLogConfig': {'CloudWatchLogsConfig': {'Status': 'DISABLED'}}
    },
}


class TestDeploymentLog(_BaseGetLogsTest):
    """-d <id> --log-type deployment reads the deployment's stream only,
    then says how the deployment ended."""

    def setUp(self):
        super().setUp()
        self._sleep_patcher = patch(
            'awscli.customizations.amplifygen3.logs.get.time.sleep'
        )
        self.sleep = self._sleep_patcher.start()
        self.api = self.mocks['api_class'].return_value
        self.api.get_environment.return_value = dict(_DB_ON)
        self.deployment = dict(
            _DEPLOYMENT,
            StartedAt=_STARTED,
            EndedAt=_ENDED,
            Status='SUCCEEDED',
            Branch={
                'BranchName': 'b',
                'BranchArn': 'arn:aws:amplifygen3:::app/a/environment/e/branch/b',
            },
        )
        self.mocks['resolve_by_id'].return_value = [self.deployment]
        self.api.get_deployment.return_value = self.deployment
        self.mocks['now_ms'].return_value = _ms(_ENDED) + 10 * _GRACE_MS
        self.mocks['parse_time'].side_effect = None
        self.mocks['parse_time'].return_value = 2000
        t0 = _ms(_STARTED)
        self.events = [
            {
                'timestamp': t0 + 1000,
                'message': '[migrate] LOG statement: create table t (id int)\n',
            },
            {'timestamp': t0 + 3000, 'message': '> npm run build\n'},
            {'timestamp': t0 + 5000, 'message': 'done\n'},
        ]
        self.stream = MagicMock()
        self.stream.iter_events.side_effect = lambda *a, **k: iter(
            list(self.events)
        )
        resolver = self.mocks['resolver_class'].return_value
        resolver.resolve.side_effect = lambda app, env, dep, log_type: log_type
        self.mocks['retriever_class'].side_effect = (
            lambda session, target, region_name=None, parsed_globals=None: {
                'deployment': self.stream
            }[target]
        )

    def tearDown(self):
        self._sleep_patcher.stop()
        super().tearDown()

    def _run(self, **overrides):
        args = dict(log_type='deployment', deployment_id='dep0000001')
        args.update(overrides)
        return self.cmd._run_main(_parsed_args(**args), _parsed_globals())

    def _printed(self):
        return [
            c[0][0]['message']
            for c in self.mock_printer.print_event.call_args_list
        ]

    def _stderr(self):
        return self.captured_stderr.getvalue()

    def _no_stream(self):
        self.stream.iter_events.side_effect = AmplifyResourceNotFoundError(
            'no stream'
        )
        # The tests that name the group or stream set this themselves.
        self.stream.log_group_exists.return_value = None

    def test_prints_the_stream_as_it_is(self):
        self.assertEqual(self._run(), 0)
        self.assertEqual(
            self._printed(),
            [
                '[migrate] LOG statement: create table t (id int)\n',
                '> npm run build\n',
                'done\n',
            ],
        )

    def test_reads_only_the_deployment_stream(self):
        self._run()
        resolver = self.mocks['resolver_class'].return_value
        self.assertEqual(
            [c[0][3] for c in resolver.resolve.call_args_list],
            ['deployment'],
        )
        self.assertEqual(self.mocks['retriever_class'].call_count, 1)
        self.api.get_environment.assert_not_called()

    def test_build_alias_reads_the_same_stream(self):
        self.assertEqual(self._run(log_type='build'), 0)
        self.assertEqual(len(self._printed()), 3)
        self.assertEqual(self._stderr(), 'Deployment dep0000001 SUCCEEDED\n')

    def test_whole_stream_is_read_by_default(self):
        self._run()
        self.assertEqual(self.stream.iter_events.call_args[0], (0, 2000, None))

    def test_filter_is_passed_to_the_stream(self):
        self._run(filter='ERROR')
        self.assertEqual(self.stream.iter_events.call_args[0][2], 'ERROR')

    def test_ends_with_the_deployment_status(self):
        self.deployment.update(
            Status='FAILED',
            StatusReasonCode='MIGRATION_FAILED',
            StatusReason='Migration m2 failed at line 1.\n',
        )
        self.assertEqual(self._run(), 0)
        self.assertEqual(
            self._stderr(),
            'Deployment dep0000001 FAILED (MIGRATION_FAILED): '
            'Migration m2 failed at line 1.\n',
        )

    def test_status_without_a_reason(self):
        self._run()
        self.assertEqual(self._stderr(), 'Deployment dep0000001 SUCCEEDED\n')

    def test_no_stream_reports_no_log_then_the_status(self):
        self._no_stream()
        self.assertEqual(self._run(), 0)
        self.assertEqual(self._printed(), [])
        self.assertEqual(
            self._stderr(),
            (
                'Deployment dep0000001 ended SUCCEEDED without writing a deployment '
                'log, so there is none to show.\n'
                'Deployment dep0000001 SUCCEEDED\n'
            ),
        )
        self.api.get_environment.assert_not_called()

    def test_no_stream_names_the_missing_log_group(self):
        self._no_stream()
        self.stream.log_group = '/aws/amplifygen3/a/build'
        self.stream.region = 'us-east-1'
        self.stream.log_group_exists.return_value = False
        self.assertEqual(self._run(), 0)
        self.assertEqual(
            self._stderr(),
            (
                'Deployment dep0000001 ended SUCCEEDED, but log group '
                '/aws/amplifygen3/a/build does not exist in CloudWatch Logs '
                "(us-east-1). If it was deleted, the next deployment's build "
                'creates it again.\n'
                'Deployment dep0000001 SUCCEEDED\n'
            ),
        )

    def test_no_stream_in_an_existing_group(self):
        self._no_stream()
        self.stream.log_group = '/aws/amplifygen3/a/build'
        self.stream.region = 'us-east-1'
        self.stream.log_group_exists.return_value = True
        self.assertEqual(self._run(), 0)
        self.assertEqual(
            self._stderr(),
            (
                'Deployment dep0000001 ended SUCCEEDED, but log group '
                '/aws/amplifygen3/a/build in CloudWatch Logs (us-east-1) has no '
                'stream dep0000001.\n'
                'Deployment dep0000001 SUCCEEDED\n'
            ),
        )

    def test_without_deployment_id_no_stream_names_the_missing_group(self):
        self._no_stream()
        self.stream.log_group = '/aws/amplifygen3/a/build'
        self.stream.region = 'us-east-1'
        self.stream.log_group_exists.return_value = False
        self.mocks['resolve_latest'].return_value = [self.deployment]
        self.assertEqual(self._run(deployment_id=None), 0)
        self.assertEqual(
            self._stderr(),
            (
                'Deployment dep0000001 ended SUCCEEDED, but log group '
                '/aws/amplifygen3/a/build does not exist in CloudWatch Logs '
                "(us-east-1). If it was deleted, the next deployment's build "
                'creates it again.\n'
            ),
        )

    def test_failed_migration_with_no_stream_points_at_database_lines(self):
        self._no_stream()
        self.deployment.update(
            Status='FAILED',
            StatusReasonCode='MIGRATION_FAILED',
        )
        self.assertEqual(self._run(), 0)
        self.assertIn(
            'aws amplifygen3 logs get --log-type database -d dep0000001',
            self._stderr(),
        )

    def test_failed_migration_with_no_stream_and_database_logs_off(self):
        self._no_stream()
        self.api.get_environment.return_value = dict(_DB_OFF)
        self.deployment.update(
            Status='FAILED',
            StatusReasonCode='MIGRATION_FAILED',
        )
        self.assertEqual(self._run(), 0)
        self.assertNotIn('--log-type database', self._stderr())
        self.assertNotIn('--database-log-cwl-sampling-rate', self._stderr())

    def test_follow_ends_with_the_latest_status(self):
        running = dict(self.deployment, Status='IN_PROGRESS')
        del running['EndedAt']
        self.mocks['resolve_by_id'].return_value = [running]
        self.api.get_deployment.side_effect = None
        self.api.get_deployment.return_value = self.deployment
        self._run(follow=True)
        self.assertTrue(
            self._stderr().endswith('Deployment dep0000001 SUCCEEDED\n'),
        )

    def test_follow_status_falls_back_when_the_read_fails(self):
        self.api.get_deployment.side_effect = AmplifyError('throttled')
        self.assertEqual(self._run(follow=True, timeout='4s'), 0)
        self.assertTrue(
            self._stderr().endswith('Deployment dep0000001 SUCCEEDED\n'),
        )

    def test_follow_waits_for_the_first_line_of_a_running_deployment(self):
        running = dict(self.deployment, Status='IN_PROGRESS')
        del running['EndedAt']
        self.mocks['resolve_by_id'].return_value = [running]
        self.api.get_deployment.side_effect = [
            running,
            self.deployment,
            self.deployment,
        ]
        reads = iter(
            [
                AmplifyResourceNotFoundError('not yet'),
                AmplifyResourceNotFoundError('not yet'),
            ]
        )

        def read(start_ms, end_ms, filter_expr):
            item = next(reads, None)
            if item is not None:
                raise item
            return iter(e for e in self.events if e['timestamp'] >= start_ms)

        self.stream.iter_events.side_effect = read
        self.assertEqual(self._run(follow=True), 0)
        self.assertNotIn('No deployment log', self._stderr())
        self.assertEqual(len(self._printed()), 3)

    def test_finished_deployment_with_no_stream_is_not_followed(self):
        self._no_stream()
        self.assertEqual(self._run(follow=True), 0)
        self.api.get_deployment.assert_not_called()
        self.assertEqual(
            self._stderr().count(
                'ended SUCCEEDED without writing a deployment log'
            ),
            1,
        )

    def test_follow_stops_with_the_deployment_without_a_grace_period(self):
        self.assertEqual(self._run(follow=True), 0)
        self.assertEqual(self.sleep.call_count, 3)
        self.assertNotIn('late database lines', self._stderr())

    def test_without_deployment_id_there_is_no_status_line(self):
        for flags in ({}, {'active': True}, {'latest': True}):
            with self.subTest(flags=flags):
                self.mock_printer.print_event.reset_mock()
                self.captured_stderr.truncate(0)
                self.captured_stderr.seek(0)
                self.mocks['resolve_latest'].return_value = [self.deployment]
                self.mocks['resolve_active'].return_value = [self.deployment]
                self.cmd._run_main(
                    _parsed_args(log_type='deployment', **flags),
                    _parsed_globals(),
                )
                self.assertEqual(len(self._printed()), 3)
                self.assertEqual(self._stderr(), '')


if __name__ == '__main__':
    unittest.main()
