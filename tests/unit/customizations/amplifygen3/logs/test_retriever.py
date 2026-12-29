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
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError, EndpointConnectionError

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    NetworkError,
)
from awscli.customizations.amplifygen3.logs.logs import CloudWatchTarget
from awscli.customizations.amplifygen3.logs.retriever import (
    _FOLLOW_BASE_INTERVAL,
    _FOLLOW_LATE_WINDOW_MS,
    _FOLLOW_MAX_INTERVAL,
    CloudWatchLogRetriever,
)


def _make_target():
    return CloudWatchTarget(
        log_group='/aws/amplifygen3/proj/preview/access-logs',
    )


def _make_retriever():
    session = MagicMock()
    client = MagicMock()
    session.create_client.return_value = client
    retriever = CloudWatchLogRetriever(session, _make_target())
    return retriever, client


def _throttle_error():
    return ClientError(
        {'Error': {'Code': 'ThrottlingException', 'Message': 'slow down'}},
        'FilterLogEvents',
    )


def _not_found_error():
    return ClientError(
        {
            'Error': {
                'Code': 'ResourceNotFoundException',
                'Message': 'The specified log group does not exist.',
            },
            'ResponseMetadata': {'HTTPStatusCode': 400},
        },
        'FilterLogEvents',
    )


class TestIterEvents(unittest.TestCase):
    def test_yields_events_from_single_page(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {
            'events': [
                {'timestamp': 100, 'message': 'a'},
                {'timestamp': 200, 'message': 'b'},
            ],
        }
        events = list(retriever.iter_events(0, 1000))
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0], {'timestamp': 100, 'message': 'a'})
        self.assertEqual(events[1], {'timestamp': 200, 'message': 'b'})

    def test_paginates_across_three_pages(self):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {'events': [{'timestamp': 1, 'message': 'p1'}], 'nextToken': 't1'},
            {'events': [{'timestamp': 2, 'message': 'p2'}], 'nextToken': 't2'},
            {'events': [{'timestamp': 3, 'message': 'p3'}]},
        ]
        events = list(retriever.iter_events(0, 1000))
        self.assertEqual(len(events), 3)
        self.assertEqual(events[2]['message'], 'p3')
        self.assertEqual(client.filter_log_events.call_count, 3)

    def test_passes_filter_pattern(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {'events': []}
        list(retriever.iter_events(100, 200, filter_expr='ERROR'))
        kwargs = client.filter_log_events.call_args.kwargs
        self.assertEqual(kwargs['filterPattern'], 'ERROR')

    def test_passes_start_and_end_time(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {'events': []}
        list(retriever.iter_events(100, 200))
        kwargs = client.filter_log_events.call_args.kwargs
        self.assertEqual(kwargs['startTime'], 100)
        self.assertEqual(kwargs['endTime'], 200)

    def test_passes_log_group(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {'events': []}
        list(retriever.iter_events(0, 1000))
        kwargs = client.filter_log_events.call_args.kwargs
        self.assertEqual(
            kwargs['logGroupName'],
            '/aws/amplifygen3/proj/preview/access-logs',
        )
        self.assertNotIn('logStreamNames', kwargs)

    def test_passes_log_stream_names_when_target_has_stream(self):
        session = MagicMock()
        client = MagicMock()
        session.create_client.return_value = client
        target = CloudWatchTarget(
            log_group='/aws/amplifygen3/proj/build',
            log_stream='dep-1',
        )
        retriever = CloudWatchLogRetriever(session, target)
        client.filter_log_events.return_value = {'events': []}
        list(retriever.iter_events(0, 1000))
        kwargs = client.filter_log_events.call_args.kwargs
        self.assertEqual(kwargs['logStreamNames'], ['dep-1'])
        self.assertEqual(kwargs['logGroupName'], '/aws/amplifygen3/proj/build')

    def test_passes_stream_prefix_when_target_has_one(self):
        session = MagicMock()
        client = MagicMock()
        session.create_client.return_value = client
        target = CloudWatchTarget(
            log_group='/aws/amplifygen3/proj/preview/database-logs',
            log_stream_prefix='amplifygen3_database_logs/x/br-1',
        )
        retriever = CloudWatchLogRetriever(session, target)
        client.filter_log_events.return_value = {'events': []}
        list(retriever.iter_events(0, 1000))
        kwargs = client.filter_log_events.call_args.kwargs
        self.assertEqual(
            kwargs['logStreamNamePrefix'],
            'amplifygen3_database_logs/x/br-1',
        )
        # FilterLogEvents rejects the two together.
        self.assertNotIn('logStreamNames', kwargs)

    def test_omits_filter_pattern_when_none(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {'events': []}
        list(retriever.iter_events(0, 1000, filter_expr=None))
        kwargs = client.filter_log_events.call_args.kwargs
        self.assertNotIn('filterPattern', kwargs)

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_retries_on_throttle_then_succeeds(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            _throttle_error(),
            {'events': [{'timestamp': 1, 'message': 'ok'}]},
        ]
        events = list(retriever.iter_events(0, 1000))
        self.assertEqual(len(events), 1)
        mock_sleep.assert_called_once_with(1.0)

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_raises_network_error_after_max_retries(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [_throttle_error()] * 5
        with self.assertRaises(NetworkError) as ctx:
            list(retriever.iter_events(0, 1000))
        self.assertIn('max retries', str(ctx.exception))
        self.assertEqual(mock_sleep.call_count, 4)

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_backoff_doubles_on_each_retry(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [_throttle_error()] * 5
        with self.assertRaises(NetworkError):
            list(retriever.iter_events(0, 1000))
        sleep_values = [c.args[0] for c in mock_sleep.call_args_list]
        self.assertEqual(sleep_values, [1.0, 2.0, 4.0, 8.0])

    def test_empty_response_yields_nothing(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {'events': []}
        events = list(retriever.iter_events(0, 1000))
        self.assertEqual(events, [])


class TestFollow(unittest.TestCase):
    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_advances_start_time_after_events(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {
                'events': [
                    {'timestamp': 500, 'message': 'a'},
                    {'timestamp': 600, 'message': 'b'},
                ]
            },
            {'events': [{'timestamp': 700, 'message': 'c'}]},
        ]
        gen = retriever.follow(400)
        events = []
        for _ in range(3):
            events.append(next(gen))
        self.assertEqual(events[0]['timestamp'], 500)
        self.assertEqual(events[2]['timestamp'], 700)
        calls = client.filter_log_events.call_args_list
        self.assertEqual(calls[0].kwargs['startTime'], 401)
        # The newest line is under the re-read window, so the next check
        # starts at the floor rather than after the newest line.
        self.assertEqual(calls[1].kwargs['startTime'], 401)

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_keeps_start_time_on_empty_poll(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {'events': []},
            {'events': [{'timestamp': 500, 'message': 'a'}]},
        ]
        gen = retriever.follow(400)
        event = next(gen)
        self.assertEqual(event['timestamp'], 500)
        calls = client.filter_log_events.call_args_list
        self.assertEqual(calls[0].kwargs['startTime'], 401)
        self.assertEqual(calls[1].kwargs['startTime'], 401)

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_no_end_time_in_follow(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {
            'events': [{'timestamp': 100, 'message': 'x'}],
        }
        gen = retriever.follow(50)
        next(gen)
        kwargs = client.filter_log_events.call_args.kwargs
        self.assertNotIn('endTime', kwargs)

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_follow_keeps_the_stream_prefix(self, mock_sleep):
        session = MagicMock()
        client = MagicMock()
        session.create_client.return_value = client
        target = CloudWatchTarget(
            log_group='g',
            log_stream_prefix='amplifygen3_database_logs/br-1',
        )
        client.filter_log_events.return_value = {
            'events': [{'timestamp': 100, 'message': 'x'}],
        }
        gen = CloudWatchLogRetriever(session, target).follow(50)
        next(gen)
        kwargs = client.filter_log_events.call_args.kwargs
        self.assertEqual(
            kwargs['logStreamNamePrefix'],
            'amplifygen3_database_logs/br-1',
        )

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_passes_filter_expr(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {
            'events': [{'timestamp': 100, 'message': 'x'}],
        }
        gen = retriever.follow(50, filter_expr='ERROR')
        next(gen)
        kwargs = client.filter_log_events.call_args.kwargs
        self.assertEqual(kwargs['filterPattern'], 'ERROR')

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_sleeps_base_interval_after_events(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {'events': [{'timestamp': 100, 'message': 'a'}]},
            {'events': [{'timestamp': 200, 'message': 'b'}]},
            {'events': [{'timestamp': 300, 'message': 'c'}]},
        ]
        gen = retriever.follow(50)
        next(gen)  # yields 'a', then sleeps before next poll
        next(gen)  # yields 'b', then sleeps before next poll
        next(gen)  # yields 'c' — triggers second sleep
        sleep_values = [c.args[0] for c in mock_sleep.call_args_list]
        for val in sleep_values:
            self.assertEqual(val, _FOLLOW_BASE_INTERVAL)

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_doubles_interval_on_throttle(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            _throttle_error(),
            _throttle_error(),
            {'events': [{'timestamp': 100, 'message': 'ok'}]},
        ]
        gen = retriever.follow(50)
        event = next(gen)
        self.assertEqual(event['message'], 'ok')
        sleep_values = [c.args[0] for c in mock_sleep.call_args_list]
        self.assertEqual(sleep_values[0], _FOLLOW_BASE_INTERVAL * 2)
        self.assertEqual(sleep_values[1], _FOLLOW_BASE_INTERVAL * 4)

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_resets_interval_after_success(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            _throttle_error(),
            {'events': [{'timestamp': 100, 'message': 'a'}]},
            {'events': [{'timestamp': 200, 'message': 'b'}]},
        ]
        gen = retriever.follow(50)
        next(gen)
        next(gen)
        sleep_values = [c.args[0] for c in mock_sleep.call_args_list]
        self.assertEqual(sleep_values[-1], _FOLLOW_BASE_INTERVAL)

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_follow_paginates_within_single_poll(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {
                'events': [
                    {'timestamp': 100, 'message': 'p1a'},
                    {'timestamp': 200, 'message': 'p1b'},
                ],
                'nextToken': 'tok1',
            },
            {
                'events': [
                    {'timestamp': 300, 'message': 'p2a'},
                    {'timestamp': 400, 'message': 'p2b'},
                ],
            },
            {
                'events': [{'timestamp': 500, 'message': 'next-poll'}],
            },
        ]
        gen = retriever.follow(50)
        events = [next(gen) for _ in range(5)]
        messages = [e['message'] for e in events]
        self.assertEqual(
            messages,
            ['p1a', 'p1b', 'p2a', 'p2b', 'next-poll'],
        )
        # First poll: two API calls (page 1 + page 2 via nextToken)
        # Second poll: one API call, from the floor again (the newest line
        # is under the re-read window).
        calls = client.filter_log_events.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0].kwargs['startTime'], 51)
        self.assertNotIn('nextToken', calls[0].kwargs)
        self.assertEqual(calls[1].kwargs['nextToken'], 'tok1')
        self.assertEqual(calls[2].kwargs['startTime'], 51)
        self.assertNotIn('nextToken', calls[2].kwargs)

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_caps_interval_at_max(self, mock_sleep):
        retriever, client = _make_retriever()
        many_throttles = [_throttle_error() for _ in range(20)]
        many_throttles.append(
            {'events': [{'timestamp': 100, 'message': 'ok'}]}
        )
        client.filter_log_events.side_effect = many_throttles
        gen = retriever.follow(50)
        next(gen)
        sleep_values = [c.args[0] for c in mock_sleep.call_args_list]
        for val in sleep_values[:-1]:
            self.assertLessEqual(val, _FOLLOW_MAX_INTERVAL)


def _event(event_id, timestamp, message=None):
    return {
        'eventId': event_id,
        'timestamp': timestamp,
        'message': message or event_id,
    }


_VALIDATION_STREAM = (
    'log_stream_created_by_aws_to_validate_log_delivery_subscriptions'
)


def _validation_event(timestamp):
    return {
        'eventId': 'validation',
        'timestamp': timestamp,
        'logStreamName': _VALIDATION_STREAM,
        'message': (
            'Permissions are set correctly to allow AWS CloudWatch Logs '
            'to write into your logs while creating a subscription.'
        ),
    }


def _record(event_id, timestamp):
    return {
        'eventId': event_id,
        'timestamp': timestamp,
        'logStreamName': 'waf-stream',
        'message': '{"action": "ALLOW"}',
    }


class TestDeliveryValidationEvent(unittest.TestCase):
    """CloudWatch's delivery-validation event is not a log record, so
    neither the one-shot read nor the tail yields it."""

    def test_iter_events_yields_only_the_record(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {
            'events': [_validation_event(100), _record('r1', 200)],
        }
        events = list(retriever.iter_events(0, 1000))
        self.assertEqual(
            events,
            [
                {
                    'timestamp': 200,
                    'message': '{"action": "ALLOW"}',
                    'eventId': 'r1',
                }
            ],
        )

    def test_iter_events_yields_nothing_for_only_the_validation_event(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {
            'events': [_validation_event(100)],
        }
        self.assertEqual(list(retriever.iter_events(0, 1000)), [])

    def test_iter_events_keeps_paginating_past_a_validation_page(self):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {'events': [_validation_event(100)], 'nextToken': 't1'},
            {'events': [_record('r1', 200)]},
        ]
        events = list(retriever.iter_events(0, 1000))
        self.assertEqual([e['eventId'] for e in events], ['r1'])
        self.assertEqual(
            client.filter_log_events.call_args_list[1].kwargs['nextToken'],
            't1',
        )

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_follow_yields_only_the_record(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {'events': [_validation_event(100), _record('r1', 200)]},
            {'events': [_validation_event(100), _record('r2', 300)]},
        ]
        gen = retriever.follow(50)
        self.assertEqual(
            [next(gen)['eventId'] for _ in range(2)], ['r1', 'r2']
        )

    @patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
    def test_follow_does_not_advance_on_the_validation_event(self, mock_sleep):
        retriever, client = _make_retriever()
        late = 50 + _FOLLOW_LATE_WINDOW_MS * 10
        client.filter_log_events.side_effect = [
            {'events': [_validation_event(late)]},
            {'events': [_record('r1', 200)]},
        ]
        gen = retriever.follow(50)
        self.assertEqual(next(gen)['eventId'], 'r1')
        # The validation event's timestamp did not move the read window,
        # so the second read still starts at the floor.
        calls = client.filter_log_events.call_args_list
        self.assertEqual(calls[1].kwargs['startTime'], 51)


class TestIterEventsEventId(unittest.TestCase):
    def test_passes_event_id_through(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {
            'events': [_event('e1', 100, 'a')],
        }
        events = list(retriever.iter_events(0, 1000))
        self.assertEqual(
            events,
            [{'timestamp': 100, 'message': 'a', 'eventId': 'e1'}],
        )


@patch('awscli.customizations.amplifygen3.logs.retriever.time.sleep')
class TestFollowLateLines(unittest.TestCase):
    """Each check re-reads the last ``_FOLLOW_LATE_WINDOW_MS`` before the
    newest printed line and skips event ids already printed, so a line
    that reaches CloudWatch after a newer one is still printed, once.
    """

    T = 1_000_000

    def _messages(self, gen, n):
        return [next(gen)['message'] for _ in range(n)]

    def test_late_line_is_printed_on_a_later_check(self, mock_sleep):
        retriever, client = _make_retriever()
        newer = _event('newer', self.T + 5_000)
        late = _event('late', self.T + 4_000)
        client.filter_log_events.side_effect = [
            {'events': [newer]},
            # The late line has reached CloudWatch now; the re-read
            # returns it together with the line already printed.
            {'events': [late, newer]},
            {'events': [late, newer, _event('next', self.T + 9_000)]},
        ]
        gen = retriever.follow(self.T)
        self.assertEqual(self._messages(gen, 3), ['newer', 'late', 'next'])

    def test_rereads_the_window_before_the_newest_line(self, mock_sleep):
        retriever, client = _make_retriever()
        newest = self.T + 100_000
        client.filter_log_events.side_effect = [
            {'events': [_event('a', newest)]},
            {'events': [_event('b', newest + 1)]},
        ]
        gen = retriever.follow(self.T)
        self._messages(gen, 2)
        calls = client.filter_log_events.call_args_list
        self.assertEqual(calls[0].kwargs['startTime'], self.T + 1)
        self.assertEqual(
            calls[1].kwargs['startTime'],
            newest - _FOLLOW_LATE_WINDOW_MS,
        )

    def test_out_of_order_line_in_one_response_is_printed(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {'events': [_event('b', self.T + 2_000)]},
            {
                'events': [
                    _event('a', self.T + 1_000),
                    _event('b', self.T + 2_000),
                    _event('c', self.T + 3_000),
                ]
            },
        ]
        gen = retriever.follow(self.T)
        self.assertEqual(self._messages(gen, 3), ['b', 'a', 'c'])

    def test_line_in_the_overlap_is_not_repeated(self, mock_sleep):
        retriever, client = _make_retriever()
        a = _event('a', self.T + 1_000)
        b = _event('b', self.T + 2_000)
        client.filter_log_events.side_effect = [
            {'events': [a, b]},
            {'events': [a, b]},
            {'events': [a, b, _event('c', self.T + 3_000)]},
        ]
        gen = retriever.follow(self.T)
        self.assertEqual(self._messages(gen, 3), ['a', 'b', 'c'])

    def test_identical_text_with_its_own_id_is_printed(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {'events': [_event('id1', self.T + 1_000, 'same')]},
            {
                'events': [
                    _event('id1', self.T + 1_000, 'same'),
                    _event('id2', self.T + 1_000, 'same'),
                ]
            },
        ]
        gen = retriever.follow(self.T)
        self.assertEqual(self._messages(gen, 2), ['same', 'same'])

    def test_seen_ids_from_the_initial_fetch_are_not_repeated(
        self, mock_sleep
    ):
        retriever, client = _make_retriever()
        printed = _event('printed', self.T + 1_000)
        client.filter_log_events.side_effect = [
            {'events': [printed, _event('new', self.T + 2_000)]},
        ]
        gen = retriever.follow(
            self.T + 1_000,
            floor_ms=self.T,
            seen_ids={'printed': self.T + 1_000},
        )
        self.assertEqual(next(gen)['message'], 'new')
        self.assertEqual(
            client.filter_log_events.call_args_list[0].kwargs['startTime'],
            self.T,
        )

    def test_floor_bounds_the_reread(self, mock_sleep):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {'events': [_event('a', self.T + 1_000)]},
            {'events': [_event('b', self.T + 2_000)]},
        ]
        gen = retriever.follow(self.T, floor_ms=self.T - 500)
        self._messages(gen, 2)
        calls = client.filter_log_events.call_args_list
        self.assertEqual(calls[0].kwargs['startTime'], self.T - 500)
        self.assertEqual(calls[1].kwargs['startTime'], self.T - 500)

    def test_ids_older_than_the_window_are_forgotten(self, mock_sleep):
        retriever, client = _make_retriever()
        old = _event('old', self.T + 1_000)
        far = self.T + 1_000 + _FOLLOW_LATE_WINDOW_MS + 5_000
        seen_after_prune = []
        real_prune = CloudWatchLogRetriever._prune_seen

        def spy(seen, cutoff_ms):
            real_prune(seen, cutoff_ms)
            seen_after_prune.append(sorted(seen))

        client.filter_log_events.side_effect = [
            {'events': [old]},
            {'events': [_event('far', far)]},
            {'events': [_event('next', far + 1)]},
        ]
        with patch.object(
            CloudWatchLogRetriever, '_prune_seen', staticmethod(spy)
        ):
            gen = retriever.follow(self.T)
            self._messages(gen, 3)
        # Pruned before each read: 'old' survives while it is inside the
        # window, and is dropped once the window has moved past it.
        self.assertEqual(seen_after_prune, [[], ['old'], ['far']])


class TestWireErrorTranslation(unittest.TestCase):
    """A non-throttle wire error must not escape as a raw ClientError.

    The logs client is created directly rather than through the api
    module's translating wrapper, so this is the only place that keeps
    botocore's own prose away from the customer.
    """

    def test_iter_events_translates_not_found(self):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = _not_found_error()
        with self.assertRaises(AmplifyResourceNotFoundError):
            list(retriever.iter_events(0, 1000))

    def test_follow_translates_not_found(self):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = _not_found_error()
        with self.assertRaises(AmplifyResourceNotFoundError):
            list(retriever.follow(50))


class TestLogGroupExists(unittest.TestCase):
    """Whether the target's log group exists, for the missing-log message."""

    def setUp(self):
        self.retriever, self.client = _make_retriever()
        self.group = _make_target().log_group

    def test_named_group_listed(self):
        self.client.describe_log_groups.return_value = {
            'logGroups': [{'logGroupName': self.group}],
        }
        self.assertIs(self.retriever.log_group_exists(), True)
        self.client.describe_log_groups.assert_called_once_with(
            logGroupNamePrefix=self.group,
        )

    def test_only_other_groups_under_the_prefix(self):
        self.client.describe_log_groups.return_value = {
            'logGroups': [{'logGroupName': self.group + '-other'}],
        }
        self.assertIs(self.retriever.log_group_exists(), False)

    def test_named_group_on_a_later_page(self):
        self.client.describe_log_groups.side_effect = [
            {
                'logGroups': [{'logGroupName': self.group + '-a'}],
                'nextToken': 't1',
            },
            {'logGroups': [{'logGroupName': self.group}]},
        ]
        self.assertIs(self.retriever.log_group_exists(), True)
        self.assertEqual(
            self.client.describe_log_groups.call_args_list[1][1],
            {'logGroupNamePrefix': self.group, 'nextToken': 't1'},
        )

    def test_no_group_listed(self):
        self.client.describe_log_groups.return_value = {'logGroups': []}
        self.assertIs(self.retriever.log_group_exists(), False)

    def test_wire_error_is_unknown(self):
        for error in (
            ClientError(
                {'Error': {'Code': 'AccessDeniedException', 'Message': 'no'}},
                'DescribeLogGroups',
            ),
            EndpointConnectionError(endpoint_url='https://logs'),
        ):
            with self.subTest(error=type(error).__name__):
                self.client.describe_log_groups.side_effect = error
                self.assertIsNone(self.retriever.log_group_exists())

    def test_names_its_group_and_region(self):
        self.client.meta.region_name = 'us-west-2'
        self.assertEqual(self.retriever.log_group, self.group)
        self.assertEqual(self.retriever.region, 'us-west-2')


if __name__ == '__main__':
    unittest.main()
