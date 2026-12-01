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
import dataclasses
import json
import unittest
from datetime import datetime, timezone

from awscli.customizations.amplifygen3.telemetry.metric import Metric


class TestMetric(unittest.TestCase):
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
            api_calls={
                'amplifygen3:GetApp': {
                    'count': 1,
                    'last': [{'ts': 52, 'sc': 200}],
                }
            },
        )

    def test_to_dict_produces_exactly_14_keys_on_success(self):
        result = self._metric.to_dict()
        self.assertEqual(len(result), 14)

    def test_error_category_is_omitted_when_none(self):
        # The collector's request model types errorCategory as a string,
        # so a null would get the whole payload rejected.
        self.assertNotIn('errorCategory', self._metric.to_dict())

    def test_error_category_is_sent_for_a_failure(self):
        metric = dataclasses.replace(
            self._metric,
            exit_code=255,
            exit_reason='AmplifyError',
            error_category='CustomerError',
        )
        result = metric.to_dict()
        self.assertEqual(len(result), 15)
        self.assertEqual(result['errorCategory'], 'CustomerError')
        self.assertEqual(result['exitReason'], 'AmplifyError')

    def test_to_dict_uses_camel_case_keys(self):
        result = self._metric.to_dict()
        expected_keys = {
            'commandName',
            'sessionId',
            'installationId',
            'requestId',
            'durationMs',
            'exitCode',
            'exitReason',
            'executionEnvironment',
            'pythonVersion',
            'cliVersion',
            'osPlatform',
            'timestamp',
            'awsRegion',
            'apiCalls',
        }
        self.assertEqual(set(result.keys()), expected_keys)

    def test_to_dict_values_are_json_serializable(self):
        result = self._metric.to_dict()
        # json.dumps will raise TypeError if any value is not serializable
        serialized = json.dumps(result)
        self.assertIsInstance(serialized, str)

    def test_to_dict_preserves_field_values(self):
        result = self._metric.to_dict()
        self.assertEqual(result['commandName'], 'amplifygen3 deploy')
        self.assertEqual(
            result['sessionId'], 'a1b2c3d4-e5f6-7890-abcd-ef1234567890'
        )
        self.assertEqual(
            result['installationId'], '11111111-2222-3333-4444-555555555555'
        )
        self.assertEqual(
            result['requestId'], 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        )
        self.assertEqual(result['durationMs'], 1234.56)
        self.assertEqual(result['exitCode'], 0)
        self.assertEqual(result['exitReason'], 'Success')
        self.assertEqual(result['executionEnvironment'], 'Local')
        self.assertEqual(result['pythonVersion'], '3.11.6')
        self.assertEqual(result['cliVersion'], '2.17.0')
        self.assertEqual(result['osPlatform'], 'Linux')
        self.assertEqual(result['timestamp'], '2025-01-15T10:30:00Z')
        self.assertEqual(result['awsRegion'], 'us-west-2')
        self.assertEqual(
            result['apiCalls'],
            {
                'amplifygen3:GetApp': {
                    'count': 1,
                    'last': [{'ts': 52, 'sc': 200}],
                }
            },
        )

    def test_timestamp_is_iso8601_utc_format(self):
        result = self._metric.to_dict()
        ts = result['timestamp']
        # Should parse as a valid ISO 8601 datetime
        parsed = datetime.fromisoformat(ts.replace('Z', '+00:00'))
        self.assertEqual(parsed.tzinfo, timezone.utc)

    def test_metric_is_immutable(self):
        with self.assertRaises(AttributeError):
            self._metric.command_name = 'modified'

    def test_error_location_is_omitted_when_none(self):
        self.assertNotIn('errorLocation', self._metric.to_dict())

    def test_error_location_is_sent_for_a_failure(self):
        location = 'awscli.customizations.amplifygen3.api:AmplifyApiClient.get_app:812'
        metric = dataclasses.replace(
            self._metric,
            exit_code=255,
            exit_reason='Amplify/InternalCLIError',
            error_category='CLIError',
            error_location=location,
        )
        result = metric.to_dict()
        self.assertEqual(len(result), 16)
        self.assertEqual(result['errorLocation'], location)
