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
import argparse
import json
import os
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from awscli.customizations.amplifygen3.base import (
    STRUCTURED_ERROR_FORMATS,
    AmplifyBaseCommand,
    _enable_ci_for_agentic_caller,
    build_amplify_error_payload,
    format_structured_error,
    format_unstructured_error,
    write_amplify_error,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ReportedFailure,
    translate_client_error,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
)
from awscli.errorhandler import VALID_ERROR_FORMATS
from awscli.formatter import CLI_OUTPUT_FORMATS

_MODULE = 'awscli.customizations.amplifygen3.base'

# The region the stub command's session is configured with, which telemetry
# records as the region the command ran against.
_SESSION_REGION = 'us-east-2'


def _human(error):
    """The human rendering of an error, via the shared payload."""
    return format_unstructured_error(build_amplify_error_payload(error))


class _StubCommand(AmplifyBaseCommand):
    """Minimal concrete subclass for testing."""

    NAME = 'stub'
    DESCRIPTION = 'stub command'
    ARG_TABLE = []

    def __init__(self, execute_fn=None):
        self._execute_fn = execute_fn
        # Bypass BasicCommand.__init__; we only need _run_main.
        self._session = MagicMock()
        self._session.get_config_variable.side_effect = lambda name: (
            _SESSION_REGION if name == 'region' else None
        )

    @property
    def lineage_names(self):
        return ['aws', 'amplifygen3', 'stub']

    def _execute(self, parsed_args, parsed_globals):
        if self._execute_fn:
            return self._execute_fn(parsed_args, parsed_globals)
        return 0


class TestAmplifyBaseCommandTelemetry(unittest.TestCase):
    def setUp(self):
        self._recorder = MagicMock()
        self._recorder_patch = patch(
            f'{_MODULE}.TelemetryRecorder',
            return_value=self._recorder,
        )
        self._tracker = MagicMock()
        self._tracker.api_calls = {}
        self._tracker_patch = patch(
            f'{_MODULE}.ApiCallTracker',
            return_value=self._tracker,
        )
        self._mock_recorder_cls = self._recorder_patch.start()
        self._tracker_patch.start()

    def tearDown(self):
        self._recorder_patch.stop()
        self._tracker_patch.stop()

    def test_successful_execution_records_zero_exit_code(self):
        cmd = _StubCommand(execute_fn=lambda a, g: 0)
        parsed_globals = MagicMock()
        exit_code = cmd._run_main(MagicMock(), parsed_globals)

        self.assertEqual(exit_code, 0)
        # The session goes with the command name: the recorder reads the
        # partition from it to decide whether this invocation is measured.
        # The globals carry --ca-bundle.
        self._recorder.start.assert_called_once_with(
            'aws amplifygen3 stub', cmd._session, parsed_globals
        )
        self._recorder.record.assert_called_once_with(
            0,
            None,
            aws_region='us-east-2',
            api_calls={},
        )

    def test_amplify_error_records_exception_and_exit_code(self):
        err = AmplifyError('something broke')

        def raise_amplify_error(a, g):
            raise err

        cmd = _StubCommand(execute_fn=raise_amplify_error)
        exit_code = cmd._run_main(MagicMock(), MagicMock())

        self.assertEqual(exit_code, GENERAL_ERROR_RC)
        self._recorder.record.assert_called_once_with(
            GENERAL_ERROR_RC, err, aws_region='us-east-2', api_calls={}
        )

    def test_amplify_error_with_custom_exit_code(self):
        class CustomExitError(AmplifyError):
            exit_code = 42

        err = CustomExitError('custom')

        def raise_custom(a, g):
            raise err

        cmd = _StubCommand(execute_fn=raise_custom)
        exit_code = cmd._run_main(MagicMock(), MagicMock())

        self.assertEqual(exit_code, 42)
        self._recorder.record.assert_called_once_with(
            42, err, aws_region='us-east-2', api_calls={}
        )

    def test_keyboard_interrupt_records_exception_and_exit_code_130(self):
        err = KeyboardInterrupt()

        def raise_interrupt(a, g):
            raise err

        cmd = _StubCommand(execute_fn=raise_interrupt)
        exit_code = cmd._run_main(MagicMock(), MagicMock())

        self.assertEqual(exit_code, 130)
        self._recorder.record.assert_called_once_with(
            130, err, aws_region='us-east-2', api_calls={}
        )

    def test_reported_failure_exits_with_its_code_and_prints_nothing(self):
        # The command already rendered its failure; raising only hands
        # telemetry the cause.
        failure = ReportedFailure(
            249,
            errors=[AmplifyResourceNotFoundError('missing')],
        )

        def execute(args, globals_):
            raise failure

        cmd = _StubCommand(execute)
        with (
            patch(f'{_MODULE}.write_amplify_error') as write,
            patch('sys.stderr', new_callable=StringIO) as stderr,
        ):
            rc = cmd._run_main(MagicMock(), MagicMock())
        self.assertEqual(rc, 249)
        write.assert_not_called()
        self.assertEqual(stderr.getvalue(), '')
        self._recorder.record.assert_called_once_with(
            249,
            failure,
            aws_region='us-east-2',
            api_calls={},
        )

    def test_unexpected_exception_records_telemetry_then_reraises(self):
        err = RuntimeError('unexpected boom')

        def raise_runtime(a, g):
            raise err

        cmd = _StubCommand(execute_fn=raise_runtime)

        with self.assertRaises(RuntimeError) as ctx:
            cmd._run_main(MagicMock(), MagicMock())

        self.assertIs(ctx.exception, err)
        self._recorder.record.assert_called_once_with(
            GENERAL_ERROR_RC, err, aws_region='us-east-2', api_calls={}
        )

    def test_unexpected_type_error_records_telemetry_then_reraises(self):
        err = TypeError('bad type')

        def raise_type_error(a, g):
            raise err

        cmd = _StubCommand(execute_fn=raise_type_error)

        with self.assertRaises(TypeError) as ctx:
            cmd._run_main(MagicMock(), MagicMock())

        self.assertIs(ctx.exception, err)
        self._recorder.record.assert_called_once_with(
            GENERAL_ERROR_RC, err, aws_region='us-east-2', api_calls={}
        )

    def test_unexpected_exception_does_not_swallow_traceback(self):
        """The exception propagates — callers see the original traceback."""

        def raise_value_error(a, g):
            raise ValueError('important context')

        cmd = _StubCommand(execute_fn=raise_value_error)

        with self.assertRaises(ValueError) as ctx:
            cmd._run_main(MagicMock(), MagicMock())

        self.assertIn('important context', str(ctx.exception))


class TestErrorNotes(unittest.TestCase):
    """What a failed command left behind is carried on the error: shown after
    the hint, and as ``Notes`` in the structured payload."""

    def _error(self, **kwargs):
        error = AmplifyError('Boom.', **kwargs)
        error.notes = ['Nothing was created.', 'Second line.']
        return error

    def test_notes_follow_the_hint_and_precede_the_retry_advice(self):
        error = self._error(hint='Try again.', retryable=True)
        self.assertEqual(
            _human(error).splitlines(),
            [
                'Boom.',
                'Hint: Try again.',
                'Nothing was created.',
                'Second line.',
                'This error may be transient; retrying the command may succeed.',
            ],
        )

    def test_the_structured_payload_lists_them(self):
        payload = build_amplify_error_payload(self._error())
        self.assertEqual(
            payload['Notes'], ['Nothing was created.', 'Second line.']
        )

    def test_an_error_without_notes_renders_as_before(self):
        error = AmplifyError('Boom.', hint='Try again.')
        self.assertEqual(_human(error), 'Boom.\nHint: Try again.\n')
        self.assertNotIn('Notes', build_amplify_error_payload(error))

    def test_notes_on_one_error_do_not_leak_to_another(self):
        self._error()
        self.assertEqual(AmplifyError('Other.').notes, ())


class TestFormatUnstructuredError(unittest.TestCase):
    def test_message_only_matches_historical_rendering(self):
        self.assertEqual(_human(AmplifyError('boom')), 'boom\n')

    def test_hint_rendered_on_own_line(self):
        err = AmplifyError('boom', hint="Run 'aws amplifygen3 app list'.")
        self.assertEqual(
            _human(err),
            "boom\nHint: Run 'aws amplifygen3 app list'.\n",
        )

    def test_retryable_true_adds_retry_guidance(self):
        err = AmplifyError('service hiccup', retryable=True)
        self.assertEqual(
            _human(err),
            'service hiccup\n'
            'This error may be transient; retrying the command may succeed.\n',
        )

    def test_retryable_false_and_unknown_stay_silent(self):
        for retryable in (False, None):
            err = AmplifyError('nope', retryable=retryable)
            self.assertEqual(_human(err), 'nope\n')

    def test_request_id_is_carried_but_not_in_human_output(self):
        """Without ``show_ids`` the request id stays out of human output.

        Machine consumers get it under ``--cli-error-format``; see
        ``TestWriteAmplifyError``.
        """
        err = AmplifyError(
            'boom', hint='fix it', retryable=True, request_id='req-1'
        )
        rendered = _human(err)
        self.assertEqual(
            rendered,
            'boom\n'
            'Hint: fix it\n'
            'This error may be transient; retrying the command may succeed.\n',
        )
        self.assertNotIn('req-1', rendered)
        # Still available on the error for structured error output.
        self.assertEqual(err.request_id, 'req-1')

    def test_show_ids_puts_deployment_id_first_and_request_id_last(self):
        err = AmplifyError(
            'Deployment failed: build error',
            hint='fix it',
            request_id='req-1',
            deployment_id='d-1',
            show_ids=True,
        )
        self.assertEqual(
            format_unstructured_error(
                build_amplify_error_payload(err), show_ids=True
            ),
            'Deployment ID: d-1\n'
            'Deployment failed: build error\n'
            'Hint: fix it\n'
            'Request ID: req-1\n',
        )

    def test_show_ids_without_deployment_says_none_was_created(self):
        err = AmplifyError(
            "Environment 'staging' not found", request_id='req-1'
        )
        self.assertEqual(
            format_unstructured_error(
                build_amplify_error_payload(err), show_ids=True
            ),
            "Environment 'staging' not found\n"
            'No deployment was created. Request ID: req-1\n',
        )

    def test_show_ids_with_deployment_and_no_request_id(self):
        err = AmplifyError('Deployment failed', deployment_id='d-1')
        self.assertEqual(
            format_unstructured_error(
                build_amplify_error_payload(err), show_ids=True
            ),
            'Deployment ID: d-1\nDeployment failed\n',
        )

    def test_show_ids_with_neither_id_is_message_only(self):
        self.assertEqual(
            format_unstructured_error(
                build_amplify_error_payload(AmplifyError('bad flag')),
                show_ids=True,
            ),
            'bad flag\n',
        )

    def test_deployment_id_not_in_human_output_without_show_ids(self):
        err = AmplifyError('boom', request_id='req-1', deployment_id='d-1')
        self.assertEqual(_human(err), 'boom\n')

    def test_tolerates_exceptions_without_envelope_attrs(self):
        """A plain exception (no envelope fields) renders as message only."""
        self.assertEqual(_human(Exception('legacy')), 'legacy\n')


class TestRunMainRendersEnvelope(unittest.TestCase):
    def setUp(self):
        self._patches = [
            patch(f'{_MODULE}.TelemetryRecorder'),
            patch(f'{_MODULE}.ApiCallTracker'),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def test_envelope_written_to_stderr(self):
        err = AmplifyError(
            'boom', hint='try this', retryable=True, request_id='req-9'
        )

        def raise_err(a, g):
            raise err

        cmd = _StubCommand(execute_fn=raise_err)
        with patch(f'{_MODULE}.safe_stderr_write') as mock_write:
            exit_code = cmd._run_main(MagicMock(), MagicMock())

        self.assertEqual(exit_code, GENERAL_ERROR_RC)
        mock_write.assert_called_once_with(
            'boom\n'
            'Hint: try this\n'
            'This error may be transient; retrying the command may succeed.\n'
        )

    def test_plain_error_keeps_historical_single_line(self):
        def raise_err(a, g):
            raise AmplifyError('just a message')

        cmd = _StubCommand(execute_fn=raise_err)
        with patch(f'{_MODULE}.safe_stderr_write') as mock_write:
            cmd._run_main(MagicMock(), MagicMock())

        mock_write.assert_called_once_with('just a message\n')


class TestMaybeEnableCiForAgenticCaller(unittest.TestCase):
    def setUp(self):
        # Work on a copy of the environment so tests don't leak CI state.
        self._environ_patch = patch.dict(os.environ, clear=False)
        self._environ_patch.start()
        os.environ.pop('CI', None)
        self._agentic_patch = patch(f'{_MODULE}.is_agentic_caller')
        self._mock_is_agentic = self._agentic_patch.start()

    def tearDown(self):
        self._agentic_patch.stop()
        self._environ_patch.stop()

    def test_sets_ci_true_when_agentic_caller(self):
        self._mock_is_agentic.return_value = True
        _enable_ci_for_agentic_caller()
        self.assertEqual(os.environ['CI'], 'true')

    def test_does_not_set_ci_when_not_agentic_caller(self):
        self._mock_is_agentic.return_value = False
        _enable_ci_for_agentic_caller()
        self.assertNotIn('CI', os.environ)

    def test_does_not_override_existing_ci(self):
        os.environ['CI'] = 'false'
        self._mock_is_agentic.return_value = True
        _enable_ci_for_agentic_caller()
        # Explicit user value is left untouched.
        self.assertEqual(os.environ['CI'], 'false')
        # Detection is skipped entirely when CI is already set.
        self._mock_is_agentic.assert_not_called()

    def test_run_main_enables_ci_for_agentic_caller(self):
        with (
            patch(f'{_MODULE}.TelemetryRecorder'),
            patch(f'{_MODULE}.ApiCallTracker'),
            patch(f'{_MODULE}.is_agentic_caller', return_value=True),
        ):
            cmd = _StubCommand(execute_fn=lambda a, g: 0)
            cmd._run_main(MagicMock(), MagicMock())

        self.assertEqual(os.environ['CI'], 'true')


def _globals(error_format=None, color='off'):
    return argparse.Namespace(cli_error_format=error_format, color=color)


class TestBuildAmplifyErrorPayload(unittest.TestCase):
    def test_full_envelope(self):
        err = AmplifyError(
            'boom',
            hint='fix it',
            retryable=True,
            code='ThrottlingException',
            request_id='req-1',
        )
        self.assertEqual(
            build_amplify_error_payload(err),
            {
                'Code': 'ThrottlingException',
                'Message': 'boom',
                'Hint': 'fix it',
                'Retryable': True,
                'RequestId': 'req-1',
            },
        )

    def test_code_falls_back_to_class_name_without_wire_code(self):
        class AmplifyMadeUpError(AmplifyError):
            pass

        payload = build_amplify_error_payload(AmplifyMadeUpError('boom'))
        self.assertEqual(payload['Code'], 'AmplifyMadeUpError')

    def test_wire_code_is_preferred_over_the_class_name(self):
        """Machine consumers must see the service contract, not our class.

        Nothing populates ``code`` for a translated wire error, so
        without this the payload would advertise the internal class
        name (``ValidationError``) instead of what the service sent
        (``ValidationException``).
        """
        wire = ClientError(
            {
                'Error': {
                    'Code': 'ValidationException',
                    'Message': 'bad input',
                }
            },
            'CreateApp',
        )
        translated = translate_client_error(wire)
        self.assertIsNone(translated.code)
        self.assertEqual(
            build_amplify_error_payload(translated)['Code'],
            'ValidationException',
        )

    def test_granular_code_outranks_the_wire_code(self):
        err = AmplifyError(
            'boom',
            code='GIT_REPO_ACCESS_DENIED',
            wire_code='AccessDeniedException',
        )
        self.assertEqual(
            build_amplify_error_payload(err)['Code'],
            'GIT_REPO_ACCESS_DENIED',
        )

    def test_unknown_retryability_is_omitted_not_false(self):
        """``false`` would assert transience we have not established."""
        payload = build_amplify_error_payload(AmplifyError('boom'))
        self.assertNotIn('Retryable', payload)

    def test_known_false_retryability_is_emitted(self):
        payload = build_amplify_error_payload(
            AmplifyError('boom', retryable=False)
        )
        self.assertIs(payload['Retryable'], False)

    def test_absent_optional_fields_are_omitted(self):
        payload = build_amplify_error_payload(AmplifyError('boom'))
        self.assertEqual(set(payload), {'Code', 'Message'})

    def test_code_and_message_lead_the_payload(self):
        """``json`` renders insertion order; the others sort keys."""
        err = AmplifyError('boom', hint='h', request_id='r')
        self.assertEqual(
            list(build_amplify_error_payload(err))[:2], ['Code', 'Message']
        )


class TestStructuredErrorFormats(unittest.TestCase):
    def test_is_the_valid_error_formats_the_registry_can_build(self):
        """Derived, so an upstream addition needs no change here.

        Every structured format must be one ``get_formatter`` accepts,
        or routing to it would raise instead of rendering.
        """
        self.assertEqual(
            STRUCTURED_ERROR_FORMATS, {'json', 'yaml', 'text', 'table'}
        )
        for error_format in STRUCTURED_ERROR_FORMATS:
            with self.subTest(error_format=error_format):
                self.assertIn(error_format, VALID_ERROR_FORMATS)
                self.assertIn(error_format, CLI_OUTPUT_FORMATS)

    def test_excludes_the_human_formats(self):
        self.assertNotIn('enhanced', STRUCTURED_ERROR_FORMATS)
        self.assertNotIn('legacy', STRUCTURED_ERROR_FORMATS)


class TestWriteAmplifyError(unittest.TestCase):
    def _write(self, err, error_format=None, session=None):
        with patch(f'{_MODULE}.safe_stderr_write') as mock_write:
            write_amplify_error(err, _globals(error_format), session)
        self.assertEqual(mock_write.call_count, 1)
        return mock_write.call_args[0][0]

    def test_json_returns_parseable_payload_with_request_id(self):
        err = AmplifyError(
            'boom', hint='fix it', retryable=True, request_id='req-7'
        )
        parsed = json.loads(self._write(err, 'json'))
        self.assertEqual(parsed['Message'], 'boom')
        self.assertEqual(parsed['RequestId'], 'req-7')
        self.assertEqual(parsed['Hint'], 'fix it')
        self.assertIs(parsed['Retryable'], True)

    def test_request_id_reaches_json_but_not_human_output(self):
        """The agreed split: machines get the handle, users do not."""
        err = AmplifyError('boom', request_id='req-7')
        self.assertIn('req-7', self._write(err, 'json'))
        self.assertNotIn('req-7', self._write(err, 'enhanced'))

    def test_json_carries_deployment_id(self):
        err = AmplifyError('boom', request_id='req-7', deployment_id='d-7')
        parsed = json.loads(self._write(err, 'json'))
        self.assertEqual(parsed['DeploymentId'], 'd-7')
        self.assertEqual(parsed['RequestId'], 'req-7')

    def test_human_output_honours_the_error_show_ids(self):
        err = AmplifyError(
            'boom', request_id='req-7', deployment_id='d-7', show_ids=True
        )
        self.assertEqual(
            self._write(err, 'enhanced'),
            'Deployment ID: d-7\nboom\nRequest ID: req-7\n',
        )

    def test_enhanced_and_legacy_keep_the_human_rendering(self):
        err = AmplifyError('boom', hint='fix it', request_id='req-7')
        expected = _human(err)
        for error_format in ('enhanced', 'legacy'):
            with self.subTest(error_format=error_format):
                self.assertEqual(self._write(err, error_format), expected)

    def test_default_with_no_flag_is_the_human_rendering(self):
        err = AmplifyError('boom', request_id='req-7')
        self.assertEqual(self._write(err), _human(err))

    def test_format_is_case_insensitive(self):
        err = AmplifyError('boom', request_id='req-7')
        self.assertIn('req-7', self._write(err, 'JSON'))

    def test_unrecognised_format_falls_back_to_human_rendering(self):
        err = AmplifyError('boom', request_id='req-7')
        with self.assertLogs(_MODULE, level='WARNING'):
            self.assertEqual(self._write(err, 'nonsense'), _human(err))

    def test_unrecognised_format_warns_like_the_shared_handler(self):
        """A typo in the config variable must not be silently ignored."""
        err = AmplifyError('boom')
        with self.assertLogs(_MODULE, level='WARNING') as logs:
            self._write(err, 'josn')
        self.assertIn('josn', logs.output[0])
        self.assertIn('enhanced', logs.output[0])

    def test_valid_human_formats_do_not_warn(self):
        err = AmplifyError('boom')
        for error_format in ('enhanced', 'legacy', None):
            with self.subTest(error_format=error_format):
                with patch(f'{_MODULE}.LOG') as mock_log:
                    self._write(err, error_format)
                mock_log.warning.assert_not_called()

    def test_session_config_is_honoured_when_flag_absent(self):
        session = MagicMock()
        session.get_config_variable.return_value = 'json'
        err = AmplifyError('boom', request_id='req-7')
        self.assertIn('req-7', self._write(err, None, session))

    def test_command_line_flag_beats_session_config(self):
        session = MagicMock()
        session.get_config_variable.return_value = 'json'
        err = AmplifyError('boom', request_id='req-7')
        self.assertNotIn('req-7', self._write(err, 'enhanced', session))

    def test_unreadable_session_config_falls_back_to_human_rendering(self):
        session = MagicMock()
        session.get_config_variable.side_effect = KeyError('nope')
        err = AmplifyError('boom', request_id='req-7')
        self.assertEqual(self._write(err, None, session), _human(err))

    def test_other_structured_formats_render_without_error(self):
        err = AmplifyError('boom', hint='fix it', request_id='req-7')
        for error_format in ('yaml', 'text', 'table'):
            with self.subTest(error_format=error_format):
                rendered = self._write(err, error_format)
                self.assertIn('boom', rendered)
                self.assertIn('req-7', rendered)

    def test_formatter_failure_falls_back_to_human_rendering(self):
        """An error path must never swallow the error it is reporting."""
        err = AmplifyError('boom', request_id='req-7')
        with patch(f'{_MODULE}.get_formatter', side_effect=RuntimeError('x')):
            rendered = self._write(err, 'json')
        self.assertEqual(rendered, _human(err))

    def test_formatter_failure_writes_nothing_partial(self):
        """Buffering keeps a half-written payload off stderr."""
        err = AmplifyError('boom')
        failing = MagicMock(side_effect=RuntimeError('x'))
        with patch(f'{_MODULE}.get_formatter', return_value=failing):
            with patch(f'{_MODULE}.safe_stderr_write') as mock_write:
                write_amplify_error(err, _globals('json'))
        mock_write.assert_called_once_with(_human(err))


class TestRunMainHonoursErrorFormat(unittest.TestCase):
    def setUp(self):
        self._patches = [
            patch(f'{_MODULE}.TelemetryRecorder'),
            patch(f'{_MODULE}.ApiCallTracker'),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def _run(self, err, error_format):
        def raise_err(a, g):
            raise err

        cmd = _StubCommand(execute_fn=raise_err)
        with patch(f'{_MODULE}.safe_stderr_write') as mock_write:
            exit_code = cmd._run_main(MagicMock(), _globals(error_format))
        self.assertEqual(mock_write.call_count, 1)
        return exit_code, mock_write.call_args[0][0]

    def test_json_error_format_reaches_stderr_from_a_command(self):
        err = AmplifyError(
            'boom',
            hint='fix it',
            code='ValidationException',
            request_id='req-3',
        )
        exit_code, rendered = self._run(err, 'json')

        self.assertEqual(exit_code, GENERAL_ERROR_RC)
        self.assertEqual(
            json.loads(rendered),
            {
                'Code': 'ValidationException',
                'Message': 'boom',
                'Hint': 'fix it',
                'RequestId': 'req-3',
            },
        )

    def test_exit_code_is_unchanged_by_the_error_format(self):
        err = AmplifyError('boom')
        err.exit_code = 42
        for error_format in ('json', 'enhanced'):
            with self.subTest(error_format=error_format):
                exit_code, _ = self._run(err, error_format)
                self.assertEqual(exit_code, 42)


class TestFormatterSymmetry(unittest.TestCase):
    """One payload, two renderers that differ only in presentation."""

    def test_both_formatters_accept_the_same_payload(self):
        payload = build_amplify_error_payload(
            AmplifyError('boom', hint='fix it', request_id='req-9')
        )
        human = format_unstructured_error(payload)
        machine = format_structured_error(payload, 'json')

        for rendered in (human, machine):
            with self.subTest(rendered=rendered[:20]):
                self.assertIn('boom', rendered)
                self.assertIn('fix it', rendered)
        # The only difference is what each surface chooses to show.
        self.assertNotIn('req-9', human)
        self.assertIn('req-9', machine)

    def test_structured_returns_none_when_it_cannot_render(self):
        payload = build_amplify_error_payload(AmplifyError('boom'))
        with patch(f'{_MODULE}.get_formatter', side_effect=RuntimeError('x')):
            self.assertIsNone(format_structured_error(payload, 'json'))

    def test_payload_is_built_once_not_once_per_renderer(self):
        err = AmplifyError('boom')
        with patch(
            f'{_MODULE}.build_amplify_error_payload',
            wraps=build_amplify_error_payload,
        ) as spy:
            with patch(f'{_MODULE}.safe_stderr_write'):
                write_amplify_error(err, _globals('json'))
        spy.assert_called_once_with(err)

    def test_one_write_regardless_of_format(self):
        """Both paths end in a single safe_stderr_write."""
        err = AmplifyError('boom')
        for error_format in ('json', 'enhanced', 'nonsense'):
            with self.subTest(error_format=error_format):
                with patch(f'{_MODULE}.safe_stderr_write') as mock_write:
                    write_amplify_error(err, _globals(error_format))
                self.assertEqual(mock_write.call_count, 1)


class _Positional:
    positional_arg = True


class _Option:
    positional_arg = False


class TestFlaggedPositionals(unittest.TestCase):
    """Positional arguments passed as options are found, with their values."""

    TABLE = {'sql': _Positional(), 'file': _Option(), 'env': _Option()}

    def _found(self, *args):
        from awscli.customizations.amplifygen3.base import flagged_positionals

        return flagged_positionals(self.TABLE, list(args))

    def test_the_option_and_its_value_are_taken_out(self):
        self.assertEqual(
            self._found('--sql', 'select 1', '--env', 'preview'),
            ({'sql': 'select 1'}, ['--env', 'preview']),
        )

    def test_the_equals_form(self):
        self.assertEqual(
            self._found('--sql=select 1'), ({'sql': 'select 1'}, [])
        )

    def test_no_value_after_it(self):
        self.assertEqual(self._found('--sql'), ({'sql': None}, []))
        self.assertEqual(
            self._found('--sql', '--env', 'preview'),
            ({'sql': None}, ['--env', 'preview']),
        )

    def test_real_options_and_positionals_are_left_alone(self):
        self.assertEqual(
            self._found('select 1', '--file', 'q.sql'),
            ({}, ['select 1', '--file', 'q.sql']),
        )

    def test_nothing_after_a_double_dash_is_an_option(self):
        self.assertEqual(self._found('--', '--sql'), ({}, ['--', '--sql']))

    def test_a_name_that_is_also_an_option_is_not_flagged(self):
        from awscli.customizations.amplifygen3.base import flagged_positionals

        table = {'name': _Positional()}
        self.assertEqual(
            flagged_positionals(table, ['--name', 'x'])[0], {'name': 'x'}
        )
        both = type('_Both', (), {})()
        both.positional_arg = False
        self.assertEqual(
            flagged_positionals(
                {'name': _Positional(), 'x': both}, ['--x', '1']
            )[0],
            {},
        )


class TestFlaggedPositionalsMessage(unittest.TestCase):
    def _message(self, table, *args):
        from awscli.customizations.amplifygen3.base import (
            flagged_positionals,
            flagged_positionals_message,
        )

        found, rest = flagged_positionals(table, list(args))
        return flagged_positionals_message(
            ['amplifygen3', 'db', 'query'],
            table,
            found,
            rest,
        )

    def test_it_shows_the_users_command_with_the_value_in_position(self):
        text = self._message(
            {'sql': _Positional(), 'env': _Option()},
            '--sql',
            "select c from t where n = 'notes'",
            '--env',
            'preview',
        )
        self.assertIn('Unknown options: --sql', text)
        self.assertIn('--sql is not an option', text)
        self.assertIn(
            "aws amplifygen3 db query \"select c from t where n = 'notes'\" --env preview",
            text,
        )
        self.assertNotIn('Maybe you meant', text)

    def test_a_value_double_quotes_cannot_hold_is_quoted_safely(self):
        text = self._message(
            {'sql': _Positional()}, '--sql', 'select "Name" from t'
        )
        self.assertIn("db query 'select \"Name\" from t'", text)

    def test_with_no_value_the_place_is_shown(self):
        self.assertIn(
            'db query <sql>', self._message({'sql': _Positional()}, '--sql')
        )

    def test_two_positionals_given_as_options_are_put_in_order(self):
        table = {'key': _Positional(), 'value': _Positional()}
        text = self._message(table, '--value', 'V', '--key', 'K')
        self.assertIn('aws amplifygen3 db query K V', text)

    def test_with_only_some_given_as_options_the_usage_is_shown(self):
        table = {'key': _Positional(), 'value': _Positional()}
        text = self._message(table, 'K', '--value', 'V')
        self.assertIn('Usage:', text)
        self.assertIn('aws amplifygen3 db query <key> <value> [options]', text)


class TestFlaggedPositionalsThroughTheCli(unittest.TestCase):
    """Through the real CLI driver, as a user types it."""

    def setUp(self):
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.no_aliases = os.path.join(tmp.name, 'no-alias-file')
        env = patch.dict(
            os.environ,
            {
                'HOME': tmp.name,
                'AWS_CONFIG_FILE': os.devnull,
                'AWS_AMPLIFY_TELEMETRY': '0',
                'AWS_DEFAULT_REGION': 'us-east-2',
                'AWS_EC2_METADATA_DISABLED': 'true',
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def _main(self, argv, run_main=None):
        from awscli import clidriver
        from awscli.alias import AliasLoader
        from awscli.customizations.amplifygen3.base import AmplifyBaseCommand

        err = StringIO()
        reached = []

        def stop_at_the_command(command, parsed_args, parsed_globals):
            reached.append(parsed_args)
            return 0

        with (
            patch('sys.stderr', err),
            patch.object(
                clidriver, 'AliasLoader', lambda: AliasLoader(self.no_aliases)
            ),
            patch.object(AmplifyBaseCommand, '_run_main', stop_at_the_command),
        ):
            rc = clidriver.create_clidriver().main(argv)
        return rc, err.getvalue(), reached

    def _example(self, text):
        import shlex

        line = next(
            candidate.strip()
            for candidate in text.splitlines()
            if candidate.strip().startswith('aws amplifygen3')
        )
        return shlex.split(line)[1:]

    def test_db_query_sql_gets_the_right_hint(self):
        rc, err, reached = self._main(
            [
                'amplifygen3',
                'db',
                'query',
                '--sql',
                "select column_name from information_schema.columns where table_name = 'notes'",
            ]
        )
        self.assertEqual(rc, 252)
        self.assertEqual(reached, [])
        self.assertIn('--sql is not an option', err)
        self.assertNotIn('--psql', err)
        self.assertIn(
            "aws amplifygen3 db query \"select column_name from information_schema.columns "
            "where table_name = 'notes'\"",
            err,
        )

    def test_each_example_runs_as_printed(self):
        for argv, positionals in (
            (
                [
                    'amplifygen3',
                    'db',
                    'query',
                    '--sql',
                    "select * from t where n = 'x'",
                    '--env',
                    'preview',
                ],
                {'sql': "select * from t where n = 'x'"},
            ),
            (
                ['amplifygen3', 'local', 'db', 'query', '--sql=select 1'],
                {'sql': 'select 1'},
            ),
            (
                ['amplifygen3', 'var', 'set', '--value', 'V', '--key', 'K'],
                {'key': 'K', 'value': 'V'},
            ),
            (
                ['amplifygen3', 'domain', 'add', '--domain', 'example.com'],
                {'domain': 'example.com'},
            ),
        ):
            with self.subTest(argv=argv):
                _, err, _ = self._main(argv)
                rc, again, reached = self._main(self._example(err))
                self.assertEqual(rc, 0, again)
                self.assertEqual(len(reached), 1)
                for name, value in positionals.items():
                    self.assertEqual(getattr(reached[0], name), value)

    def test_a_correct_command_is_unchanged(self):
        rc, err, reached = self._main(
            ['amplifygen3', 'db', 'query', 'select 1']
        )
        self.assertEqual((rc, err), (0, ''))
        self.assertEqual(reached[0].sql, 'select 1')

    def test_other_unknown_options_keep_the_generic_message(self):
        rc, err, _ = self._main(
            ['amplifygen3', 'db', 'query', 'select 1', '--envv', 'preview']
        )
        self.assertEqual(rc, 252)
        self.assertIn('Maybe you meant', err)
        self.assertIn('--env (instead of --envv)', err)


class TestAnUnknownSubcommandListsTheGroups(unittest.TestCase):
    """``aws amplifygen3 local db status`` says what ``local db`` offers.

    The AWS CLI's own error names a valid subcommand only when the typo is
    close to one, so a user (or an agent) cannot see what the group has.
    """

    def setUp(self):
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.no_aliases = os.path.join(tmp.name, 'no-alias-file')
        env = patch.dict(
            os.environ,
            {
                'HOME': tmp.name,
                'AWS_CONFIG_FILE': os.devnull,
                'AWS_AMPLIFY_TELEMETRY': '0',
                'AWS_DEFAULT_REGION': 'us-east-2',
                'AWS_EC2_METADATA_DISABLED': 'true',
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def _main(self, *argv):
        from awscli import clidriver
        from awscli.alias import AliasLoader

        err = StringIO()
        with (
            patch('sys.stderr', err),
            patch.object(
                clidriver, 'AliasLoader', lambda: AliasLoader(self.no_aliases)
            ),
        ):
            rc = clidriver.create_clidriver().main(['amplifygen3', *argv])
        return rc, err.getvalue()

    def _group(self, *path):
        from awscli import clidriver

        group = clidriver.create_clidriver().subcommand_table['amplifygen3']
        # The driver hands out the top-level command as a lazy wrapper, which is
        # not an AmplifyGroupCommand itself; the group-wide checks need the real
        # one, as it is the group that holds the hidden aliases.
        group = group._resolve() if hasattr(group, '_resolve') else group
        for name in path:
            group = group.subcommand_table[name]
        return group

    def test_local_db_status_lists_what_local_db_offers(self):
        rc, err = self._main('local', 'db', 'status')
        self.assertEqual(rc, 252)
        self.assertIn(
            "Found invalid choice 'status' for 'aws amplifygen3 local db'.",
            err,
        )
        for name in (
            'token',
            'connect',
            'query',
            'lint',
            'dump',
            'inspect',
            'report',
        ):
            self.assertRegex(err, rf'\n  {name} +\S', name)
        self.assertIn('Run a SQL statement and show the result.', err)
        self.assertIn("Run 'aws amplifygen3 local db help' for more.", err)
        self.assertNotIn('Maybe you meant', err)

    def test_a_close_typo_keeps_its_suggestion_and_gets_the_list(self):
        rc, err = self._main('local', 'db', 'queri')
        self.assertEqual(rc, 252)
        self.assertIn('Maybe you meant:\n  * query', err)
        self.assertIn('Valid choices:', err)

    def test_a_bare_group_says_it_needs_a_subcommand(self):
        rc, err = self._main('local', 'db')
        self.assertEqual(rc, 252)
        self.assertIn("'aws amplifygen3 local db' needs a subcommand.", err)
        self.assertIn('  query', err)

    def test_hidden_aliases_are_left_out_and_still_work(self):
        _, err = self._main('bogus')
        listed = {
            line.split()[0]
            for line in err.splitlines()
            if line.startswith('  ')
        }
        for alias in ('integ', 'ac', 'net'):
            self.assertNotIn(alias, listed)
        self.assertIn('network', listed)
        self.assertIn('net', self._group().subcommand_table)

    def test_every_group_lists_exactly_its_visible_subcommands(self):
        from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
        from awscli.customizations.exceptions import ParamValidationError

        def groups(cmd, path):
            if isinstance(cmd, AmplifyGroupCommand):
                yield path, cmd
            for name, sub in (
                getattr(cmd, 'subcommand_table', {}) or {}
            ).items():
                yield from groups(sub, path + [name])

        found, top_checked = 0, False
        for path, group in groups(self._group(), ['amplifygen3']):
            if type(group).__call__ is not AmplifyGroupCommand.__call__:
                continue  # `logs` sends anything unknown to its default subcommand
            found += 1
            top_checked = top_checked or path == ['amplifygen3']
            with self.subTest(group=' '.join(path)):
                with self.assertRaises(ParamValidationError) as caught:
                    group(
                        ['no-such-subcommand'], argparse.Namespace(help=False)
                    )
                listed = [
                    line.split()[0]
                    for line in str(caught.exception).splitlines()
                    if line.startswith('  ')
                ]
                visible = [
                    n
                    for n in group.subcommand_table
                    if n not in group.subcommand_aliases
                ]
                self.assertEqual(listed, visible)
        self.assertGreater(found, 20)
        self.assertTrue(
            top_checked,
            'the top-level group, which has the aliases, was not checked',
        )

    def test_help_and_real_subcommands_are_unchanged(self):
        from awscli.customizations.amplifygen3.base import AmplifyGroupCommand

        with patch.object(
            AmplifyGroupCommand, '_display_help', return_value=0
        ) as shown:
            # The help path returns None, which the process exits as 0.
            for argv in (('local', 'db', 'help'), ('local', 'db', '--help')):
                rc, err = self._main(*argv)
                self.assertFalse(rc, argv)
                self.assertEqual(err, '', argv)
        self.assertEqual(shown.call_count, 2)
        rc, err = self._main('local', 'db', 'query', '--file', 'missing.sql')
        self.assertNotIn('Valid choices', err)
        self.assertNotIn('invalid choice', err)

    def test_a_typo_of_a_hidden_alias_suggests_the_command_it_stands_for(self):
        for typo, expected in (
            ('nett', 'network'),
            ('acc', 'access-control'),
            ('integr', 'integration'),
        ):
            with self.subTest(typo=typo):
                _, err = self._main(typo)
                suggested = err.split('Maybe you meant:\n', 1)[1].split(
                    '\n\n', 1
                )[0]
                self.assertEqual(suggested.strip(), f'* {expected}')

    def test_nothing_is_suggested_that_the_list_does_not_show(self):
        from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
        from awscli.customizations.exceptions import ParamValidationError

        def groups(cmd):
            if (
                isinstance(cmd, AmplifyGroupCommand)
                and type(cmd).__call__ is AmplifyGroupCommand.__call__
            ):
                yield cmd
            for sub in (getattr(cmd, 'subcommand_table', {}) or {}).values():
                yield from groups(sub)

        checked, checked_names = 0, set()
        for group in groups(self._group()):
            # A one-letter slip of every name the group has, hidden aliases too.
            for name in group.subcommand_table:
                typo = name + 'x'
                with self.assertRaises(ParamValidationError) as caught:
                    group([typo], argparse.Namespace(help=False))
                text = str(caught.exception)
                listed = {
                    line.split()[0]
                    for line in text.split('Valid choices:')[1].splitlines()
                    if line.startswith('  ')
                }
                suggested = {
                    line.strip()[2:]
                    for line in text.split('Valid choices:')[0].splitlines()
                    if line.strip().startswith('* ')
                }
                self.assertLessEqual(suggested, listed, typo)
                checked += 1
                checked_names.add(name)
        self.assertGreater(checked, 100)
        self.assertIn(
            'net', checked_names, 'the hidden aliases were not checked'
        )

    def test_a_typo_with_help_is_still_the_error_and_it_lists_the_choices(
        self,
    ):
        # `aws <group> <typo> --help` keeps the error, as test_cli_flags pins
        # for a close typo: the group's help would hide the typo. The error
        # carries what the help would have shown, the subcommands.
        rc, err = self._main('local', 'db', 'status', '--help')
        self.assertEqual(rc, 252)
        self.assertIn(
            "Found invalid choice 'status' for 'aws amplifygen3 local db'.",
            err,
        )
        self.assertIn('Valid choices:', err)
        self.assertIn('  query', err)


if __name__ == '__main__':
    unittest.main()
