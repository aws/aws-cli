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
import unittest
from unittest import mock
from unittest.mock import MagicMock, patch

import pytest

from awscli.customizations.amplifygen3.telemetry.metric import Metric
from awscli.customizations.amplifygen3.telemetry.transport import (
    TelemetryTransport,
)

# These test the send itself, with urllib3 patched, so the suite's
# telemetry guards (conftest.py) stay out of the way.
pytestmark = pytest.mark.telemetry_internals


class TestTelemetryTransport(unittest.TestCase):
    def setUp(self):
        self._metric = Metric(
            command_name='amplifygen3 deploy',
            session_id='a1b2c3d4-e5f6-7890-abcd-ef1234567890',
            installation_id='11111111-2222-3333-4444-555555555555',
            request_id='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
            duration_ms=1234.56,
            exit_code=0,
            exit_reason='Success',
            error_category=None,
            execution_environment='Local',
            python_version='3.11.6',
            cli_version='2.17.0',
            os_platform='Linux',
            timestamp='2025-01-15T10:30:00Z',
            aws_region='us-west-2',
            api_calls={},
        )
        self._endpoint = 'https://telemetry.example.com/metrics'

    @patch(
        'awscli.customizations.amplifygen3.telemetry.transport.threading.Thread'
    )
    @patch(
        'awscli.customizations.amplifygen3.telemetry.transport.urllib3.PoolManager'
    )
    def test_emit_spawns_daemon_thread_and_joins_with_timeout(
        self, mock_pool_manager, mock_thread_cls
    ):
        mock_thread = MagicMock()
        mock_thread_cls.return_value = mock_thread

        transport = TelemetryTransport(endpoint_url=self._endpoint)
        transport.emit(self._metric)

        mock_thread_cls.assert_called_once_with(
            target=transport._send,
            args=(mock.ANY,),
            daemon=True,
        )
        mock_thread.start.assert_called_once()
        mock_thread.join.assert_called_once_with(timeout=0.2)

    @patch(
        'awscli.customizations.amplifygen3.telemetry.transport.threading.Thread'
    )
    def test_emit_with_no_endpoint_returns_immediately(self, mock_thread_cls):
        transport = TelemetryTransport(endpoint_url=None)
        transport.emit(self._metric)

        mock_thread_cls.assert_not_called()

    @patch(
        'awscli.customizations.amplifygen3.telemetry.transport.threading.Thread'
    )
    def test_emit_drops_payload_exceeding_max_size(self, mock_thread_cls):
        # Create a metric with a very long command_name to exceed 10KB
        large_metric = Metric(
            command_name='x' * 20000,
            session_id='a1b2c3d4-e5f6-7890-abcd-ef1234567890',
            installation_id='11111111-2222-3333-4444-555555555555',
            request_id='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
            duration_ms=1234.56,
            exit_code=0,
            exit_reason='Success',
            error_category=None,
            execution_environment='Local',
            python_version='3.11.6',
            cli_version='2.17.0',
            os_platform='Linux',
            timestamp='2025-01-15T10:30:00Z',
            aws_region='us-west-2',
            api_calls={},
        )

        transport = TelemetryTransport(endpoint_url=self._endpoint)
        transport.emit(large_metric)

        mock_thread_cls.assert_not_called()

    @patch(
        'awscli.customizations.amplifygen3.telemetry.transport.threading.Thread'
    )
    @patch('awscli.customizations.amplifygen3.telemetry.transport.json.dumps')
    def test_emit_swallows_serialization_failure(
        self, mock_json_dumps, mock_thread_cls
    ):
        mock_json_dumps.side_effect = TypeError('not serializable')

        transport = TelemetryTransport(endpoint_url=self._endpoint)
        # Should not raise
        transport.emit(self._metric)

        mock_thread_cls.assert_not_called()

    @patch(
        'awscli.customizations.amplifygen3.telemetry.transport.urllib3.PoolManager'
    )
    def test_send_swallows_network_exception(self, mock_pool_manager):
        mock_http = MagicMock()
        mock_pool_manager.return_value = mock_http
        mock_http.request.side_effect = Exception('connection refused')

        transport = TelemetryTransport(endpoint_url=self._endpoint)
        payload = b'{"metrics": [{}]}'
        # Should not raise
        transport._send(payload)

    @patch(
        'awscli.customizations.amplifygen3.telemetry.transport.urllib3.PoolManager'
    )
    def test_send_posts_with_metrics_envelope(self, mock_pool_manager):
        mock_http = MagicMock()
        mock_pool_manager.return_value = mock_http

        transport = TelemetryTransport(endpoint_url=self._endpoint)
        transport._send(
            json.dumps({'metrics': [self._metric.to_dict()]}).encode('utf-8')
        )

        call_args = mock_http.request.call_args
        body = (
            call_args[1]['body'] if 'body' in call_args[1] else call_args[0][2]
        )
        parsed = json.loads(body)
        self.assertIn('metrics', parsed)
        self.assertIsInstance(parsed['metrics'], list)
        self.assertEqual(len(parsed['metrics']), 1)

    @patch(
        'awscli.customizations.amplifygen3.telemetry.transport.urllib3.PoolManager'
    )
    def test_send_sets_content_type_header(self, mock_pool_manager):
        mock_http = MagicMock()
        mock_pool_manager.return_value = mock_http

        transport = TelemetryTransport(endpoint_url=self._endpoint)
        payload = json.dumps({'metrics': [{}]}).encode('utf-8')
        transport._send(payload)

        call_args = mock_http.request.call_args
        headers = call_args[1].get('headers', {})
        self.assertEqual(headers.get('Content-Type'), 'application/json')
