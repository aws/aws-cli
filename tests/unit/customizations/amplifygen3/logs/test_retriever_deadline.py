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
"""``CloudWatchLogRetriever.follow`` deadline behavior (the CI/agent cap).

``follow`` is the one genuinely unbounded loop in the Amplify customization,
so these cover the deadline that bounds it: that it stops, that it stops on
time, and that it never drops a line it already had in hand.
"""

import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.logs.retriever import (
    CloudWatchLogRetriever,
)


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def _make_retriever():
    session = MagicMock()
    client = MagicMock()
    session.create_client.return_value = client
    target = MagicMock()
    target.log_group = '/aws/amplify/proj/runtime'
    target.log_stream = None
    return CloudWatchLogRetriever(session, target), client


class TestFollowDeadline(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        # Sleeping advances the injected clock, so the loop makes progress
        # toward its deadline without real time passing.
        patcher = patch(
            'awscli.customizations.amplifygen3.logs.retriever.time.sleep',
            side_effect=self.clock.advance,
        )
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_deadline_terminates_the_generator(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {'events': []}
        events = list(retriever.follow(0, deadline=10, _now=self.clock.now))
        self.assertEqual(events, [])
        # Terminated rather than looping forever, which is the whole point.
        self.assertLessEqual(self.clock.now(), 10)

    def test_does_not_sleep_past_the_deadline(self):
        # A 2s poll interval must not hold the caller 2s beyond a deadline
        # that is about to pass.
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {'events': []}
        list(retriever.follow(0, deadline=5, _now=self.clock.now))
        self.assertLessEqual(self.clock.now(), 5)

    def test_yields_events_drained_before_the_deadline(self):
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {
            'events': [
                {'timestamp': 100, 'message': 'a'},
                {'timestamp': 200, 'message': 'b'},
            ],
        }
        events = list(retriever.follow(0, deadline=4, _now=self.clock.now))
        # The cap truncates the tail; it never discards a line already read.
        self.assertEqual(
            [e['message'] for e in events[:2]],
            ['a', 'b'],
        )

    def test_paginates_fully_within_a_capped_poll(self):
        retriever, client = _make_retriever()
        client.filter_log_events.side_effect = [
            {
                'events': [{'timestamp': 100, 'message': 'p1'}],
                'nextToken': 'tok',
            },
            {'events': [{'timestamp': 200, 'message': 'p2'}]},
            {'events': []},
        ]
        events = list(retriever.follow(0, deadline=3, _now=self.clock.now))
        self.assertEqual([e['message'] for e in events], ['p1', 'p2'])

    def test_pagination_stops_once_the_deadline_passes(self):
        # A stream that keeps returning a nextToken must not page on past
        # the deadline, so the wall-clock cap holds while paginating. The
        # page already in hand is still yielded.
        retriever, client = _make_retriever()
        pages = [
            {
                'events': [{'timestamp': 100, 'message': f'p{i}'}],
                'nextToken': f'tok{i}',
            }
            for i in range(1, 200)
        ]
        client.filter_log_events.side_effect = pages

        # Advance the clock on every wire call so the deadline arrives during
        # pagination rather than during a sleep.
        iter_pages = iter(pages)

        def _paged(**kwargs):
            self.clock.advance(1)
            return next(iter_pages)

        client.filter_log_events.side_effect = _paged

        events = list(retriever.follow(0, deadline=5, _now=self.clock.now))
        self.assertLessEqual(
            len(events),
            6,
            'pagination kept going past the deadline',
        )
        self.assertLessEqual(self.clock.now(), 6)
        # It stopped by deadline, not by exhausting the pages.
        self.assertLess(client.filter_log_events.call_count, len(pages))

    def test_no_deadline_keeps_the_unbounded_contract(self):
        # A human at a terminal must still get an endless tail.
        retriever, client = _make_retriever()
        client.filter_log_events.return_value = {
            'events': [{'timestamp': 100, 'message': 'x'}],
        }
        gen = retriever.follow(0, deadline=None, _now=self.clock.now)
        # Pull well past any interval the capped paths would have stopped at.
        for _ in range(50):
            self.assertIsNotNone(next(gen))
        gen.close()


if __name__ == '__main__':
    unittest.main()
