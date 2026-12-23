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
"""Integration tests for amplifygen3 telemetry end-to-end.

These tests verify the full telemetry pipeline: TelemetryRecorder →
TelemetryTransport → HTTP POST to a real (local) endpoint. A local
HTTP server captures the payloads so we can assert on their content
without depending on any external service.

The ``aws()`` test helper runs the CLI as a subprocess, so environment
variables control the telemetry endpoint and opt-in/out behavior.

Only ``TestTelemetryEmitsMetric`` needs credentials -- it asserts the metric
for a *successful* command -- and it is marked ``end_to_end`` accordingly. The
other suites drive a command that fails locally in its own validation, which
still emits a metric, so they run anywhere.
"""

import json
import os
import shutil
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.telemetry import is_telemetry_disabled
from awscli.testutils import aws, unittest


def _build_env(**overrides):
    """Return a copy of os.environ with overrides applied.

    The aws() helper replaces the entire environment when env_vars is
    provided, so we must include PATH and other essentials.

    NOT ``service_env()``, despite looking like it: that sets
    ``AWS_AMPLIFY_TELEMETRY=0``, disabling the thing under test.
    """
    env = os.environ.copy()
    env.update(overrides)
    return env


class _TelemetryCollector:
    """A lightweight HTTP server that captures POST payloads."""

    def __init__(self):
        self.payloads = []
        self._lock = threading.Lock()
        self._server = None
        self._thread = None

    @property
    def url(self):
        host, port = self._server.server_address
        return f'http://127.0.0.1:{port}/metrics'

    def start(self):
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length)
                with collector._lock:
                    collector.payloads.append(
                        {
                            'body': body,
                            'content_type': self.headers.get('Content-Type'),
                        }
                    )
                self.send_response(200)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        self._server = HTTPServer(('127.0.0.1', 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
        )
        self._thread.start()

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._thread.join(timeout=5)

    def get_payloads(self):
        with self._lock:
            return list(self.payloads)


class _CapturedEmissionTestCase(unittest.TestCase):
    """Run one telemetry-emitting command per class and share the payload.

    Every assertion here is about one metric's contents, so running the
    command per test spent a subprocess (and a real API call) per field. Lazy
    and cached on the class rather than in ``setUpClass``, so a fully skipped
    run never starts a server or invokes the CLI.
    """

    #: ``(result, payloads)``, captured once. Set by the first test to run.
    _captured = None

    #: The command to run. Subclasses override.
    COMMAND = None

    def _capture(self):
        collector = _TelemetryCollector()
        collector.start()
        try:
            env = _build_env(
                AWS_AMPLIFY_TELEMETRY='1',
                AWS_AMPLIFY_TELEMETRY_ENDPOINT=collector.url,
            )
            result = aws(self.COMMAND, env_vars=env)
            return result, collector.get_payloads()
        finally:
            collector.stop()

    def setUp(self):
        cls = type(self)
        if cls._captured is None:
            cls._captured = self._capture()
        self.result, self.payloads = cls._captured

    def metric(self):
        """The single metric from the captured payload."""
        self.assertTrue(self.payloads, 'no telemetry payload was received')
        return json.loads(self.payloads[0]['body'])['metrics'][0]


@pytest.mark.end_to_end
@unittest.skipIf(
    is_telemetry_disabled(),
    'amplifygen3 telemetry is disabled via AWS_CLI_SESSION_ID_DISABLED, so '
    'no metric is emitted; unset it to run these tests.',
)
class TestTelemetryEmitsMetric(_CapturedEmissionTestCase):
    """A successful amplifygen3 command sends a metric to the endpoint.

    Marked ``end_to_end``: asserts ``exitCode == 0`` / ``exitReason ==
    'Success'``, so it needs the command to actually succeed. The failure
    suite below does not, and stays unmarked.
    """

    COMMAND = 'amplifygen3 app list'

    def test_successful_command_emits_telemetry_payload(self):
        self.assertEqual(self.result.rc, 0, self.result.stderr)
        self.assertEqual(len(self.payloads), 1)

    def test_telemetry_payload_contains_required_fields(self):
        data = json.loads(self.payloads[0]['body'])
        self.assertIn('metrics', data)
        self.assertIsInstance(data['metrics'], list)
        self.assertEqual(len(data['metrics']), 1)

        metric = data['metrics'][0]
        expected_fields = (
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
        )
        for field in expected_fields:
            with self.subTest(field=field):
                self.assertIn(field, metric)

    def test_telemetry_payload_has_correct_command_name(self):
        command_name = self.metric()['commandName']
        for token in ('amplifygen3', 'app', 'list'):
            with self.subTest(token=token):
                self.assertIn(token, command_name)

    def test_successful_command_records_zero_exit_code(self):
        self.assertEqual(self.result.rc, 0, self.result.stderr)
        metric = self.metric()
        self.assertEqual(metric['exitCode'], 0)
        self.assertEqual(metric['exitReason'], 'Success')
        # Sent only for a failure; the collector rejects a null.
        self.assertNotIn('errorCategory', metric)

    def test_telemetry_payload_content_type_is_json(self):
        self.assertEqual(self.payloads[0]['content_type'], 'application/json')

    def test_telemetry_payload_duration_ms_is_positive(self):
        self.assertGreater(self.metric()['durationMs'], 0)

    def test_telemetry_session_id_is_uuid4(self):
        parsed = uuid.UUID(self.metric()['sessionId'])
        self.assertEqual(parsed.version, 4)


@unittest.skipIf(
    is_telemetry_disabled(),
    'amplifygen3 telemetry is disabled via AWS_CLI_SESSION_ID_DISABLED, so '
    'no metric is emitted; unset it to run these tests.',
)
class TestTelemetryOnFailure(_CapturedEmissionTestCase):
    """Verify a failed command still emits a metric, classified as the error.

    The other telemetry suites all run ``app list``, which succeeds, so
    ``exitCode``/``exitReason`` are only ever observed as ``0``/``Success``.
    This is the only coverage of ``error_classifier.classify_outcome`` end
    to end.

    ``logs get --since invalid`` is chosen deliberately:

    * It fails in the command's own ``_execute`` (``parse_since`` raises
      ``ValidationError``), so it passes through ``AmplifyBaseCommand._run_main``
      and the metric is recorded in that method's ``finally``. An argparse
      failure would exit before ``_run_main`` and emit nothing.
    * That validation runs before credential resolution or any API client, so
      the test needs no credentials and makes no outbound call.
    """

    COMMAND = 'amplifygen3 logs get --since invalid'

    def test_failed_command_emits_telemetry_payload(self):
        self.assertEqual(
            self.result.rc, PARAM_VALIDATION_ERROR_RC, self.result.stderr
        )
        self.assertEqual(len(self.payloads), 1)

    def test_failed_command_records_the_commands_exit_code(self):
        # Must match what the shell saw, not a generic failure.
        self.assertEqual(self.result.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(self.metric()['exitCode'], PARAM_VALIDATION_ERROR_RC)

    def test_failed_command_classifies_the_exit_reason(self):
        # classify_outcome renders an AmplifyError subclass as
        # 'Amplify/<ClassName>'; the bare parent would be 'AmplifyError'.
        self.assertEqual(
            self.metric()['exitReason'], 'Amplify/ValidationError'
        )

    def test_failed_command_is_attributed_to_the_customer(self):
        # A bad --since is the customer's input, so it must not land in
        # the collector's alarmed CLIErrors.
        self.assertEqual(self.metric()['errorCategory'], 'CustomerError')

    def test_failed_command_names_the_command(self):
        command_name = self.metric()['commandName']
        for token in ('amplifygen3', 'logs', 'get'):
            with self.subTest(token=token):
                self.assertIn(token, command_name)


class TestTelemetryDisabled(unittest.TestCase):
    """Verify that telemetry is not emitted when opted out."""

    def setUp(self):
        self._collector = _TelemetryCollector()
        self._collector.start()

    def tearDown(self):
        self._collector.stop()

    def test_no_telemetry_when_env_var_is_zero(self):
        env = _build_env(
            AWS_AMPLIFY_TELEMETRY='0',
            AWS_AMPLIFY_TELEMETRY_ENDPOINT=self._collector.url,
        )
        # A command that definitely reached the emit path: with `app list`
        # and no credentials, zero payloads could mean the opt-out worked or
        # that the command died first.
        p = aws('amplifygen3 logs get --since invalid', env_vars=env)
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)

        self.assertEqual(len(self._collector.get_payloads()), 0)


class TestTelemetryNonBlocking(unittest.TestCase):
    """Verify telemetry does not block or crash the command.

    A command's outcome must be unaffected by whatever happens to the
    telemetry POST. Any command shows that, so these use the locally-failing
    one: no credentials needed, and it still exercises the full
    record-and-send path.
    """

    #: Fails in the command's own validation, before credentials or any API
    #: client. Its exit code is the telemetry-independent baseline.
    COMMAND = 'amplifygen3 logs get --since invalid'

    def test_command_outcome_is_unchanged_by_an_unreachable_endpoint(self):
        env = _build_env(
            AWS_AMPLIFY_TELEMETRY='1',
            AWS_AMPLIFY_TELEMETRY_ENDPOINT='http://127.0.0.1:1/unreachable',
        )
        # Connection refused immediately; the transport swallows it.
        p = aws(self.COMMAND, env_vars=env)
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)

    def test_command_does_not_hang_with_blackhole_endpoint(self):
        env = _build_env(
            AWS_AMPLIFY_TELEMETRY='1',
            # 192.0.2.1 is TEST-NET-1 (RFC 5737) — packets are dropped,
            # simulating a network blackhole. The transport joins the
            # sender thread with a 0.2s timeout so this must not hang.
            AWS_AMPLIFY_TELEMETRY_ENDPOINT='http://192.0.2.1:9999/blackhole',
        )
        p = aws(self.COMMAND, env_vars=env)
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)


class TestTelemetryPreferenceCommands(unittest.TestCase):
    """``telemetry disable`` and ``telemetry enable`` decide whether later
    commands send a metric.

    Each test runs with its own home directory, so the preference file the
    commands write is the test's alone, and with no ``AWS_AMPLIFY_TELEMETRY``,
    so the stored preference is what decides, and with no AWS profile, which
    that home could not hold. The command measured is the
    locally failing one the other suites use: it reaches the emit path with
    no credentials.
    """

    COMMAND = 'amplifygen3 logs get --since invalid'

    def setUp(self):
        self._home = tempfile.mkdtemp(prefix='amplifygen3-telemetry-')
        self.addCleanup(shutil.rmtree, self._home, ignore_errors=True)
        self._collector = _TelemetryCollector()
        self._collector.start()
        self.addCleanup(self._collector.stop)
        self.env = _build_env(
            HOME=self._home,
            USERPROFILE=self._home,
            AWS_AMPLIFY_TELEMETRY_ENDPOINT=self._collector.url,
        )
        self.env.pop('AWS_AMPLIFY_TELEMETRY', None)
        # The empty home has no AWS config, so a profile the caller names
        # is not found there and every command fails before telemetry. These
        # commands need no credentials.
        for name in ('AWS_PROFILE', 'AWS_DEFAULT_PROFILE'):
            self.env.pop(name, None)
        if is_telemetry_disabled():
            self.skipTest(
                'AWS_CLI_SESSION_ID_DISABLED turns telemetry off whatever '
                'the stored preference says; unset it to run these tests.'
            )

    def preference_file(self):
        with open(
            os.path.join(self._home, '.aws', 'amplify', 'telemetry.json'),
            encoding='utf-8',
        ) as f:
            return json.load(f)

    def set_preference(self, verb, *extra):
        p = aws(
            f'amplifygen3 telemetry {verb} {" ".join(extra)}',
            env_vars=self.env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return p

    def metrics_sent_by_one_command(self):
        before = len(self._collector.get_payloads())
        p = aws(self.COMMAND, env_vars=self.env)
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        return len(self._collector.get_payloads()) - before

    def test_disable_stops_metrics_and_enable_restarts_them(self):
        p = self.set_preference('disable')
        self.assertIn('Amplify telemetry is now disabled.', p.stdout)
        self.assertIs(self.preference_file().get('telemetry_enabled'), False)
        self.assertEqual(self.metrics_sent_by_one_command(), 0)

        p = self.set_preference('enable')
        self.assertIn('Amplify telemetry is now enabled.', p.stdout)
        self.assertIs(self.preference_file().get('telemetry_enabled'), True)
        self.assertEqual(self.metrics_sent_by_one_command(), 1)

        self.set_preference('disable')
        self.assertEqual(self.metrics_sent_by_one_command(), 0)

    def test_the_commands_are_not_themselves_recorded(self):
        self.set_preference('enable')
        self.set_preference('disable')
        self.set_preference('enable')
        self.assertEqual(self._collector.get_payloads(), [])

    def test_json_output_is_the_stored_setting(self):
        p = self.set_preference('disable', '--output json')
        self.assertEqual(json.loads(p.stdout), {'Enabled': False})
        p = self.set_preference('enable', '--output json')
        self.assertEqual(json.loads(p.stdout), {'Enabled': True})

    def test_an_environment_override_is_named_on_stderr(self):
        self.env['AWS_AMPLIFY_TELEMETRY'] = '0'
        p = self.set_preference('enable')
        self.assertIn('Amplify telemetry is now enabled.', p.stdout)
        self.assertIn('AWS_AMPLIFY_TELEMETRY', p.stderr)
        self.assertIn('takes precedence', p.stderr)
        # The variable still wins over the stored preference.
        self.assertEqual(self.metrics_sent_by_one_command(), 0)
