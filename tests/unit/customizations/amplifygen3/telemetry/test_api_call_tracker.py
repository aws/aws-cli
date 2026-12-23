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

from awscli.customizations.amplifygen3.telemetry.api_call_tracker import (
    ApiCallTracker,
    MAX_LAST_REQUESTS_PER_OPERATION,
)

_MODULE = 'awscli.customizations.amplifygen3.telemetry.api_call_tracker'


def _make_http_response(status_code):
    response = MagicMock()
    response.status_code = status_code
    return response


class TestApiCallTracker(unittest.TestCase):
    def setUp(self):
        # Use a list to control monotonic() return values:
        # First call (in __init__) returns 100.0, subsequent calls return _now
        self._now = 100.0
        self._first_call = True
        self._monotonic_patch = patch(
            f'{_MODULE}.time.monotonic',
            side_effect=self._fake_monotonic,
        )
        self._monotonic_patch.start()
        self._tracker = ApiCallTracker()

    def _fake_monotonic(self):
        if self._first_call:
            self._first_call = False
            return 100.0
        return self._now

    def tearDown(self):
        self._monotonic_patch.stop()

    def _set_call_time(self, seconds):
        """Set the absolute monotonic time for the next handler call."""
        self._now = seconds

    def test_empty_tracker_returns_empty_dict(self):
        self.assertEqual(self._tracker.api_calls, {})

    def test_single_call_tracked_with_timestamp(self):
        self._set_call_time(100.05)  # 50ms after start
        self._tracker.handler(
            event_name='after-call.amplifygen3.GetApp',
            parsed={'ResponseMetadata': {'RequestId': 'req-1'}},
            http_response=_make_http_response(200),
        )
        self.assertEqual(
            self._tracker.api_calls,
            {
                'amplifygen3:GetApp': {
                    'count': 1,
                    'last': [{'ts': 50, 'sc': 200}],
                },
            },
        )

    def test_multiple_operations_tracked_separately(self):
        self._set_call_time(100.1)
        self._tracker.handler(
            event_name='after-call.amplifygen3.GetApp',
            parsed={'ResponseMetadata': {'RequestId': 'req-1'}},
            http_response=_make_http_response(200),
        )
        self._set_call_time(100.2)
        self._tracker.handler(
            event_name='after-call.iam.CreateRole',
            parsed={'ResponseMetadata': {'RequestId': 'req-2'}},
            http_response=_make_http_response(200),
        )
        result = self._tracker.api_calls
        self.assertEqual(result['amplifygen3:GetApp']['count'], 1)
        self.assertEqual(result['iam:CreateRole']['count'], 1)
        self.assertEqual(result['amplifygen3:GetApp']['last'][0]['ts'], 100)
        self.assertEqual(result['iam:CreateRole']['last'][0]['ts'], 200)

    def test_repeated_calls_increment_count(self):
        for i in range(5):
            self._set_call_time(100.0 + i)
            self._tracker.handler(
                event_name='after-call.logs.GetLogEvents',
                parsed={'ResponseMetadata': {'RequestId': f'req-{i}'}},
                http_response=_make_http_response(200),
            )
        result = self._tracker.api_calls['logs:GetLogEvents']
        self.assertEqual(result['count'], 5)

    def test_only_last_n_requests_retained(self):
        for i in range(10):
            self._set_call_time(100.0 + i)
            self._tracker.handler(
                event_name='after-call.logs.GetLogEvents',
                parsed={'ResponseMetadata': {'RequestId': f'req-{i}'}},
                http_response=_make_http_response(200 if i < 9 else 429),
            )
        result = self._tracker.api_calls['logs:GetLogEvents']
        self.assertEqual(result['count'], 10)
        self.assertEqual(len(result['last']), MAX_LAST_REQUESTS_PER_OPERATION)
        self.assertEqual(
            result['last'],
            [
                {'ts': 7000, 'sc': 200},
                {'ts': 8000, 'sc': 200},
                {'ts': 9000, 'sc': 429},
            ],
        )

    def test_status_code_captured(self):
        self._set_call_time(100.5)
        self._tracker.handler(
            event_name='after-call.amplifygen3.CreateApp',
            parsed={'ResponseMetadata': {'RequestId': 'req-1'}},
            http_response=_make_http_response(403),
        )
        result = self._tracker.api_calls['amplifygen3:CreateApp']
        self.assertEqual(result['last'][0]['sc'], 403)

    def test_request_id_is_never_recorded(self):
        """AWS request ids must not reach the telemetry payload, whether
        the parsed response carries one, omits it, or is missing."""
        for parsed in [
            {'ResponseMetadata': {'RequestId': 'req-1'}},
            {'ResponseMetadata': {}},
            None,
        ]:
            with self.subTest(parsed=parsed):
                self._first_call = True
                tracker = ApiCallTracker()
                self._set_call_time(100.1)
                tracker.handler(
                    event_name='after-call.amplifygen3.GetApp',
                    parsed=parsed,
                    http_response=_make_http_response(200),
                )
                result = tracker.api_calls['amplifygen3:GetApp']
                self.assertEqual(result['count'], 1)
                self.assertEqual(result['last'], [{'ts': 100, 'sc': 200}])
                self.assertNotIn('req-1', repr(tracker.api_calls))

    def test_none_http_response_still_records_entry(self):
        self._set_call_time(100.1)
        self._tracker.handler(
            event_name='after-call.amplifygen3.GetApp',
            parsed={'ResponseMetadata': {'RequestId': 'req-1'}},
            http_response=None,
        )
        result = self._tracker.api_calls['amplifygen3:GetApp']
        self.assertEqual(result['count'], 1)
        self.assertEqual(result['last'], [{'ts': 100}])

    def test_no_request_id_and_no_http_response_still_records_ts(self):
        self._set_call_time(100.1)
        self._tracker.handler(
            event_name='after-call.amplifygen3.GetApp',
            parsed=None,
            http_response=None,
        )
        result = self._tracker.api_calls['amplifygen3:GetApp']
        self.assertEqual(result['count'], 1)
        self.assertEqual(result['last'], [{'ts': 100}])

    def test_malformed_event_name_ignored(self):
        self._tracker.handler(
            event_name='after-call',
            parsed={},
            http_response=None,
        )
        self._tracker.handler(
            event_name='after-call.only-one',
            parsed={},
            http_response=None,
        )
        self.assertEqual(self._tracker.api_calls, {})

    def test_api_calls_returns_copy_of_last_requests(self):
        self._set_call_time(100.05)
        self._tracker.handler(
            event_name='after-call.amplifygen3.GetApp',
            parsed={'ResponseMetadata': {'RequestId': 'req-1'}},
            http_response=_make_http_response(200),
        )
        result = self._tracker.api_calls
        result['amplifygen3:GetApp']['last'].append({'injected': True})
        # Original should be unaffected
        self.assertEqual(
            len(self._tracker.api_calls['amplifygen3:GetApp']['last']),
            1,
        )
