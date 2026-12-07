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
import sys
import threading
import unittest
from io import StringIO
from unittest.mock import MagicMock, call, patch

from awscli.customizations.amplifygen3.log_streamer import LogStreamer


def _make_streamer(region_name=None):
    session = MagicMock()
    return LogStreamer(session, region_name=region_name), session


class TestStart(unittest.TestCase):
    def test_start_creates_a_thread(self):
        streamer, _ = _make_streamer()
        with patch.object(streamer, '_stream_loop'):
            streamer.start('lg', 'ls')
        self.assertIsNotNone(streamer._thread)

    def test_thread_is_daemon(self):
        streamer, _ = _make_streamer()
        with patch.object(streamer, '_stream_loop'):
            streamer.start('lg', 'ls')
        self.assertTrue(streamer._thread.daemon)

    def test_thread_receives_log_group_and_log_stream(self):
        streamer, _ = _make_streamer()
        captured = {}

        def fake_loop(log_group, log_stream):
            captured['log_group'] = log_group
            captured['log_stream'] = log_stream

        with patch.object(streamer, '_stream_loop', side_effect=fake_loop):
            streamer.start('/aws/amplifygen3/my-app/build', 'd-abc123')
            streamer._thread.join(timeout=2)

        self.assertEqual(
            captured['log_group'], '/aws/amplifygen3/my-app/build'
        )
        self.assertEqual(captured['log_stream'], 'd-abc123')


class TestStop(unittest.TestCase):
    def test_stop_sets_stop_event(self):
        streamer, _ = _make_streamer()
        with patch.object(streamer, '_stream_loop'):
            streamer.start('lg', 'ls')
        streamer.stop()
        self.assertTrue(streamer._stop_event.is_set())

    def test_stop_joins_thread(self):
        streamer, _ = _make_streamer()
        thread_mock = MagicMock(spec=threading.Thread)
        streamer._thread = thread_mock
        streamer.stop()
        thread_mock.join.assert_called_once_with(timeout=5)

    def test_stop_without_start_does_not_raise(self):
        streamer, _ = _make_streamer()
        streamer.stop()  # _thread is None — must not raise


class TestStreamLoop(unittest.TestCase):
    def _run_one_iteration(self, events, region_name=None):
        """Run _stream_loop for exactly one poll cycle then stop."""
        streamer, session = _make_streamer(region_name=region_name)
        cw_client = MagicMock()
        session.create_client.return_value = cw_client
        cw_client.filter_log_events.return_value = {'events': events}

        # Stop after the first wait() call so the loop exits cleanly.
        original_wait = streamer._stop_event.wait

        call_count = [0]

        def stop_after_first_wait(timeout=None):
            call_count[0] += 1
            if call_count[0] >= 1:
                streamer._stop_event.set()
            return streamer._stop_event.is_set()

        streamer._stop_event.wait = stop_after_first_wait
        return streamer, session, cw_client

    def test_leaves_the_region_to_the_session_when_none_provided(self):
        # A caller that has no region wired through gets the CloudWatch
        # client in the session's configured region (``region_name=None``),
        # not a pinned one. The sibling test below pins the explicit-region
        # path.
        streamer, session, _ = self._run_one_iteration([])
        streamer._stream_loop('/lg', '/ls')
        session.create_client.assert_called_once_with(
            'logs',
            region_name=None,
        )

    def test_creates_cloudwatch_client_with_provided_region(self):
        streamer, session, _ = self._run_one_iteration(
            [], region_name='us-west-2'
        )
        streamer._stream_loop('/lg', '/ls')
        session.create_client.assert_called_once_with(
            'logs', region_name='us-west-2'
        )

    def test_calls_filter_log_events_with_log_group_and_stream(self):
        streamer, _, cw_client = self._run_one_iteration([])
        streamer._stream_loop('/aws/amplifygen3/app/build', 'd-xyz')
        cw_client.filter_log_events.assert_called_once_with(
            logGroupName='/aws/amplifygen3/app/build',
            logStreamNames=['d-xyz'],
        )

    def test_events_are_printed_to_stdout(self):
        events = [
            {'message': 'line one\n', 'timestamp': 1000},
            {'message': 'line two\n', 'timestamp': 2000},
        ]
        streamer, _, _ = self._run_one_iteration(events)
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            streamer._stream_loop('lg', 'ls')
        output = mock_out.getvalue()
        self.assertIn('line one', output)
        self.assertIn('line two', output)

    def test_newline_appended_when_message_lacks_trailing_newline(self):
        events = [{'message': 'no newline', 'timestamp': 1000}]
        streamer, _, _ = self._run_one_iteration(events)
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            streamer._stream_loop('lg', 'ls')
        self.assertTrue(mock_out.getvalue().endswith('\n'))

    def test_no_extra_newline_when_message_already_ends_with_newline(self):
        events = [{'message': 'has newline\n', 'timestamp': 1000}]
        streamer, _, _ = self._run_one_iteration(events)
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            streamer._stream_loop('lg', 'ls')
        self.assertEqual(mock_out.getvalue(), 'has newline\n')

    def test_start_time_advances_after_each_event(self):
        events = [
            {'message': 'a\n', 'timestamp': 5000},
            {'message': 'b\n', 'timestamp': 6000},
        ]
        streamer, _, cw_client = self._run_one_iteration(events)

        # Run two iterations: first with events, second to observe startTime.
        call_count = [0]
        original_wait = streamer._stop_event.wait

        def stop_after_second_wait(timeout=None):
            call_count[0] += 1
            if call_count[0] >= 2:
                streamer._stop_event.set()
            return streamer._stop_event.is_set()

        streamer._stop_event.wait = stop_after_second_wait

        # Second call returns no events so we can inspect the kwargs.
        cw_client.filter_log_events.side_effect = [
            {'events': events},
            {'events': []},
        ]

        with patch('sys.stdout', new_callable=StringIO):
            streamer._stream_loop('lg', 'ls')

        second_call_kwargs = cw_client.filter_log_events.call_args_list[
            1
        ].kwargs
        # startTime should be last event timestamp + 1
        self.assertEqual(second_call_kwargs['startTime'], 6001)

    def test_no_start_time_on_first_call(self):
        streamer, _, cw_client = self._run_one_iteration([])
        streamer._stream_loop('lg', 'ls')
        kwargs = cw_client.filter_log_events.call_args.kwargs
        self.assertNotIn('startTime', kwargs)

    def test_filter_log_events_exception_is_swallowed(self):
        streamer, session, cw_client = self._run_one_iteration([])
        cw_client.filter_log_events.side_effect = Exception('network error')
        # Must not raise.
        streamer._stream_loop('lg', 'ls')

    def test_loop_exits_when_stop_event_is_set(self):
        streamer, session = _make_streamer()
        cw_client = MagicMock()
        session.create_client.return_value = cw_client
        cw_client.filter_log_events.return_value = {'events': []}

        streamer._stop_event.set()

        with patch('sys.stdout', new_callable=StringIO):
            streamer._stream_loop('lg', 'ls')

        cw_client.filter_log_events.assert_not_called()


class TestSentinel(unittest.TestCase):
    def _run_with_events(self, events):
        streamer, session = _make_streamer()
        cw_client = MagicMock()
        session.create_client.return_value = cw_client
        cw_client.filter_log_events.return_value = {'events': events}

        call_count = [0]

        def stop_after_first_wait(timeout=None):
            call_count[0] += 1
            if call_count[0] >= 1:
                streamer._stop_event.set()
            return streamer._stop_event.is_set()

        streamer._stop_event.wait = stop_after_first_wait
        return streamer

    def test_sentinel_event_set_on_success_line(self):
        streamer = self._run_with_events(
            [
                {'message': 'building...\n', 'timestamp': 1000},
                {
                    'message': 'build completed successfully\n',
                    'timestamp': 2000,
                },
            ]
        )
        with patch('sys.stdout', new_callable=StringIO):
            streamer._stream_loop('lg', 'ls')
        self.assertTrue(streamer._sentinel_event.is_set())

    def test_sentinel_event_set_on_failure_line(self):
        streamer = self._run_with_events(
            [
                {
                    'message': 'build failed: Error: Custom config file not found\n',
                    'timestamp': 2000,
                },
            ]
        )
        with patch('sys.stdout', new_callable=StringIO):
            streamer._stream_loop('lg', 'ls')
        self.assertTrue(streamer._sentinel_event.is_set())

    def test_sentinel_matching_is_case_insensitive(self):
        streamer = self._run_with_events(
            [
                {
                    'message': 'BUILD COMPLETED SUCCESSFULLY\n',
                    'timestamp': 2000,
                },
            ]
        )
        with patch('sys.stdout', new_callable=StringIO):
            streamer._stream_loop('lg', 'ls')
        self.assertTrue(streamer._sentinel_event.is_set())

    def test_sentinel_event_not_set_on_unrelated_lines(self):
        streamer = self._run_with_events(
            [
                {
                    'message': 'npm notice: update available\n',
                    'timestamp': 1000,
                },
                {'message': 'compiling...\n', 'timestamp': 2000},
            ]
        )
        with patch('sys.stdout', new_callable=StringIO):
            streamer._stream_loop('lg', 'ls')
        self.assertFalse(streamer._sentinel_event.is_set())

    def test_wait_for_sentinel_returns_true_when_sentinel_seen(self):
        streamer, _ = _make_streamer()
        streamer._sentinel_event.set()
        self.assertTrue(streamer.wait_for_sentinel(timeout=0.01))

    def test_wait_for_sentinel_returns_false_on_timeout(self):
        streamer, _ = _make_streamer()
        self.assertFalse(streamer.wait_for_sentinel(timeout=0.01))


if __name__ == '__main__':
    unittest.main()
