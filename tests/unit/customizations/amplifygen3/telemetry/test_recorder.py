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

from awscli.customizations.amplifygen3.error_category import CLI_ERROR
from awscli.customizations.amplifygen3.telemetry.error_classifier import (
    Outcome,
)
from awscli.customizations.amplifygen3.telemetry.recorder import (
    TelemetryRecorder,
)


_MODULE = 'awscli.customizations.amplifygen3.telemetry.recorder'


class TestTelemetryRecorder(unittest.TestCase):
    def setUp(self):
        self._config = MagicMock()
        self._config.is_enabled.return_value = True
        self._config.installation_id = 'install-id-1234'
        self._config.initialize.return_value = False

        self._get_instance_patch = patch(
            f'{_MODULE}.TelemetryConfig.get_instance',
            return_value=self._config,
        )
        self._monotonic_patch = patch(f'{_MODULE}.time.monotonic')
        self._classify_outcome_patch = patch(f'{_MODULE}.classify_outcome')
        self._detect_env_patch = patch(
            f'{_MODULE}.detect_execution_environment'
        )
        self._transport_patch = patch(f'{_MODULE}.TelemetryTransport')
        # The partition gate has its own tests; here it is held open so these
        # cases exercise the recorder rather than region resolution.
        self._partition_patch = patch(
            f'{_MODULE}.is_telemetry_partition', return_value=True
        )
        self._session = MagicMock()

        self._mock_get_instance = self._get_instance_patch.start()
        self._mock_is_partition = self._partition_patch.start()
        self._mock_monotonic = self._monotonic_patch.start()
        self._mock_classify_outcome = self._classify_outcome_patch.start()
        self._mock_detect_env = self._detect_env_patch.start()
        self._mock_transport_cls = self._transport_patch.start()

        self._mock_classify_outcome.return_value = Outcome('Success', None)
        self._mock_detect_env.return_value = 'Local'
        self._mock_monotonic.side_effect = [1.0, 2.5]

    def tearDown(self):
        self._partition_patch.stop()
        self._get_instance_patch.stop()
        self._monotonic_patch.stop()
        self._classify_outcome_patch.stop()
        self._detect_env_patch.stop()
        self._transport_patch.stop()

    def test_start_then_record_emits_metric(self):
        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        api_calls = {
            'amplifygen3:GetApp': {'count': 1, 'last': [{'ts': 52, 'sc': 200}]}
        }
        recorder.record(
            exit_code=0,
            exception=None,
            aws_region='us-west-2',
            api_calls=api_calls,
        )

        mock_transport = self._mock_transport_cls.return_value
        mock_transport.emit.assert_called_once()
        metric = mock_transport.emit.call_args[0][0]
        self.assertEqual(metric.command_name, 'amplifygen3 deploy')
        self.assertEqual(metric.exit_code, 0)
        self.assertEqual(metric.exit_reason, 'Success')
        self.assertIsNone(metric.error_category)
        self.assertEqual(metric.execution_environment, 'Local')
        self.assertEqual(metric.aws_region, 'us-west-2')
        self.assertEqual(metric.api_calls, api_calls)

    def test_disabled_config_short_circuits_no_emit(self):
        self._config.is_enabled.return_value = False

        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        recorder.record(exit_code=0, exception=None)

        mock_transport = self._mock_transport_cls.return_value
        mock_transport.emit.assert_not_called()

    def test_other_partition_short_circuits_no_emit(self):
        """A session outside the commercial partition is not measured. The
        collection endpoint is commercial, so emitting would carry the metric
        across a partition boundary."""
        self._mock_is_partition.return_value = False

        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        recorder.record(exit_code=0, exception=None, aws_region='cn-north-1')

        mock_transport = self._mock_transport_cls.return_value
        mock_transport.emit.assert_not_called()

    def test_opted_out_sessions_skip_the_partition_lookup(self):
        """Both gates must pass, so the cheap one goes first: someone who has
        opted out should not pay for a partition lookup whose answer cannot
        change the outcome."""
        self._config.is_enabled.return_value = False

        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)

        self._config.is_enabled.assert_called_once()
        self._mock_is_partition.assert_not_called()

    def test_partition_is_consulted_for_an_enabled_session(self):
        self._config.is_enabled.return_value = True

        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)

        self._mock_is_partition.assert_called_once_with(self._session)

    def test_record_without_start_does_not_emit(self):
        recorder = TelemetryRecorder()
        recorder.record(exit_code=1, exception=None)

        mock_transport = self._mock_transport_cls.return_value
        mock_transport.emit.assert_not_called()

    def test_duration_ms_calculation(self):
        # monotonic returns 1.0 for start, 2.5 for record
        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 status', self._session)
        recorder.record(exit_code=0)

        mock_transport = self._mock_transport_cls.return_value
        metric = mock_transport.emit.call_args[0][0]
        self.assertAlmostEqual(metric.duration_ms, 1500.0)

    def test_error_classification_delegation(self):
        exc = RuntimeError('something failed')
        self._mock_classify_outcome.return_value = Outcome(
            'RuntimeError',
            CLI_ERROR,
        )

        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        recorder.record(exit_code=1, exception=exc)

        self._mock_classify_outcome.assert_called_once_with(1, exc)
        mock_transport = self._mock_transport_cls.return_value
        metric = mock_transport.emit.call_args[0][0]
        self.assertEqual(metric.exit_reason, 'RuntimeError')
        self.assertEqual(metric.error_category, CLI_ERROR)

    def test_environment_detection_delegation(self):
        self._mock_detect_env.return_value = 'GitHubActions'

        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        recorder.record(exit_code=0)

        self._mock_detect_env.assert_called_once()
        mock_transport = self._mock_transport_cls.return_value
        metric = mock_transport.emit.call_args[0][0]
        self.assertEqual(metric.execution_environment, 'GitHubActions')

    def test_exception_during_metric_building_is_swallowed(self):
        # Force an exception inside the record() try block
        self._mock_classify_outcome.side_effect = RuntimeError('boom')

        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        # Should not raise
        recorder.record(exit_code=1, exception=ValueError('err'))

        mock_transport = self._mock_transport_cls.return_value
        mock_transport.emit.assert_not_called()

    def test_session_id_is_uuid_format(self):
        recorder = TelemetryRecorder()
        # UUID4 format: 8-4-4-4-12 hex chars
        parts = recorder._session_id.split('-')
        self.assertEqual(len(parts), 5)
        self.assertEqual([len(p) for p in parts], [8, 4, 4, 4, 12])

    @patch.dict(
        'os.environ',
        {'AWS_AMPLIFY_TELEMETRY_ENDPOINT': 'https://ep.example.com'},
    )
    def test_transport_receives_endpoint_and_ca_bundle(self):
        self._session.get_config_variable.return_value = '/path/ca.pem'
        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        recorder.record(exit_code=0)

        self._session.get_config_variable.assert_called_once_with('ca_bundle')
        self._mock_transport_cls.assert_called_once_with(
            endpoint_url='https://ep.example.com', ca_bundle='/path/ca.pem'
        )

    @patch.dict(
        'os.environ',
        {'AWS_AMPLIFY_TELEMETRY_ENDPOINT': 'https://ep.example.com'},
    )
    def test_ca_bundle_precedence(self):
        # --ca-bundle (verify_ssl path) beats the session; --no-verify-ssl
        # (False) and an unset flag (None) fall back to the session.
        self._session.get_config_variable.return_value = '/session/ca.pem'
        for verify_ssl, expected in [
            ('/flag/ca.pem', '/flag/ca.pem'),
            (False, '/session/ca.pem'),
            (None, '/session/ca.pem'),
        ]:
            self._mock_transport_cls.reset_mock()
            self._mock_monotonic.side_effect = [1.0, 2.5]
            recorder = TelemetryRecorder()
            recorder.start(
                'amplifygen3 deploy',
                self._session,
                MagicMock(verify_ssl=verify_ssl),
            )
            recorder.record(exit_code=0)
            self.assertEqual(
                self._mock_transport_cls.call_args.kwargs['ca_bundle'],
                expected,
            )

    def test_aws_region_defaults_to_empty_string_when_none(self):
        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        recorder.record(exit_code=0, aws_region=None)

        mock_transport = self._mock_transport_cls.return_value
        metric = mock_transport.emit.call_args[0][0]
        self.assertEqual(metric.aws_region, '')

    def test_api_calls_defaults_to_empty_dict_when_none(self):
        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        recorder.record(exit_code=0, aws_region='us-west-2', api_calls=None)

        mock_transport = self._mock_transport_cls.return_value
        metric = mock_transport.emit.call_args[0][0]
        self.assertEqual(metric.api_calls, {})

    def _record_raised(self, outcome):
        def fail():
            raise RuntimeError('something failed')

        try:
            fail()
        except RuntimeError as e:
            exc = e
        self._mock_classify_outcome.return_value = outcome
        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        recorder.record(exit_code=255, exception=exc)
        return self._mock_transport_cls.return_value.emit.call_args[0][0]

    def test_error_location_is_set_for_a_failure(self):
        metric = self._record_raised(Outcome('RuntimeError', CLI_ERROR))
        self.assertIsNotNone(metric.error_location)
        self.assertRegex(metric.error_location, r'fail:\d+$')

    def test_error_location_is_not_set_for_a_cancel(self):
        metric = self._record_raised(Outcome('UserCancelled', None))
        self.assertIsNone(metric.error_location)

    def test_error_location_is_not_set_on_success(self):
        recorder = TelemetryRecorder()
        recorder.start('amplifygen3 deploy', self._session)
        recorder.record(exit_code=0)
        metric = self._mock_transport_cls.return_value.emit.call_args[0][0]
        self.assertIsNone(metric.error_location)
