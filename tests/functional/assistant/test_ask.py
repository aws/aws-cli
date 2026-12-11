# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from unittest import mock

from urllib3.exceptions import ReadTimeoutError

from awscli.customizations.assistant.client import (
    SERVICE_NAME,
    TARGET_HEADER,
    TARGET_HEADER_VALUE,
)
from awscli.customizations.assistant.render import NOT_SHOWN_NOTE
from awscli.customizations.assistant.turn import Turn
from awscli.testutils import BaseCLIDriverTest
from tests.functional.assistant import (
    BaseAssistantTest,
    RawStream,
    components,
    error_frame,
    event,
    metadata,
)


class TimingOutStream(RawStream):
    """Sends its frames, then the socket read times out."""

    def stream(self, **kwargs):
        yield self._data
        raise ReadTimeoutError(None, None, 'Read timed out.')


class BaseAskTest(BaseAssistantTest):
    def run_ask(self, *args):
        return self.run_cli('ask', *args)


class TestCommandTable(BaseCLIDriverTest):
    def test_generated_service_command_is_removed(self):
        command_table = self.driver._get_command_table()
        self.assertIn('ask', command_table)
        self.assertNotIn(SERVICE_NAME, command_table)


class TestAskRequest(BaseAskTest):
    def test_socket_timeouts(self):
        timeouts = []

        def record_timeouts(context, **kwargs):
            config = context['client_config']
            timeouts.append((config.read_timeout, config.connect_timeout))

        self.session.register(
            f'before-call.{SERVICE_NAME}.SendMessage', record_timeouts
        )
        cases = [
            ([], (300, 60)),
            (['--cli-read-timeout', '30'], (30, 60)),
            (['--cli-connect-timeout', '0'], (300, None)),
            (
                ['--cli-read-timeout', '0', '--cli-connect-timeout', '3'],
                (None, 3),
            ),
        ]
        for flags, expected in cases:
            with self.subTest(flags=flags):
                timeouts.clear()
                rc, _, stderr = self.run_ask('q', *flags)
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(timeouts, [expected])

    def test_request_identifies_the_cli(self):
        rc, _, _ = self.run_ask('how many buckets?')
        self.assertEqual(rc, 0)
        body = self.request['body']
        self.assertEqual(body['source'], 'AWS_CLI')
        state = body['conversationState']
        self.assertNotIn('conversationId', state)
        self.assertNotIn('history', state)
        self.assertEqual(self.context['consoleState'], {'region': 'us-east-1'})

    def test_target_header_is_signed(self):
        self.run_ask('q')
        headers = self.request['headers']
        self.assertEqual(headers[TARGET_HEADER], TARGET_HEADER_VALUE)
        signed = headers['Authorization'].split('SignedHeaders=')[1]
        self.assertIn(TARGET_HEADER, signed.split(',')[0].split(';'))
        self.assertNotIn('Origin', headers)

    def test_conversation_id_continues_a_conversation(self):
        self.run_ask('q', '--conversation-id', 'c-1')
        state = self.request['body']['conversationState']
        self.assertEqual(state['conversationId'], 'c-1')


class TestAskRegions(BaseAskTest):
    def test_region_picks_the_endpoint(self):
        self.run_ask('q', '--region', 'eu-central-1')
        self.assertEqual(
            self.request['url'], 'https://q.eu-central-1.amazonaws.com/'
        )
        self.assertIn(
            '/eu-central-1/q/aws4_request',
            self.request['headers']['Authorization'],
        )

    def test_target_region_defaults_to_region_flag(self):
        self.environ['AWS_DEFAULT_REGION'] = 'eu-central-1'
        self.run_ask('q', '--region', 'us-east-1')
        self.assertEqual(self.context['consoleState'], {'region': 'us-east-1'})

    def test_target_region_overrides_region_flag(self):
        self.run_ask(
            'q', '--region', 'us-east-1', '--target-region', 'us-west-2'
        )
        self.assertEqual(self.context['consoleState'], {'region': 'us-west-2'})
        self.assertNotIn(
            'hasConsentedToCrossRegionCalls',
            self.context.get('userSettings', {}),
        )

    def test_unsupported_region_fails_before_sending(self):
        self.environ['AWS_DEFAULT_REGION'] = 'us-west-2'
        rc, _, stderr = self.run_ask('q')
        self.assertEqual(rc, 252)
        self.assertIn('does not support us-west-2', stderr)
        self.assertIn('--target-region us-west-2', stderr)
        self.assertEqual(self.sent, [])


class TestAskOutput(BaseAskTest):
    def test_debug_timing_includes_the_request(self):
        def make_turn():
            # Five seconds elapse while the HTTP request is in flight.
            return Turn(clock=lambda: 5.0 if self.sent else 0.0)

        with mock.patch('awscli.customizations.assistant.ask.Turn', make_turn):
            rc, _, stderr = self.run_ask('q', '--debug')
        self.assertEqual(rc, 0, stderr)
        self.assertIn(
            'Turn timing: first text after 5.00 s, total 5.00 s', stderr
        )

    def test_answer_on_stdout_conversation_id_on_stderr(self):
        rc, stdout, stderr = self.run_ask('q')
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, 'Two buckets.\n')
        self.assertIn('Conversation ID: c-42', stderr)

    def test_unknown_event_and_component_are_tolerated(self):
        clarification = {
            'interactionComponentId': 'clarification_1',
            'interactionComponent': {'clarification': {'questions': []}},
        }
        self.frames = (
            metadata()
            + event('brandNewEvent', {'anything': True})
            + components(clarification)
            + event('assistantResponseEvent', {'content': 'Partly.'})
        )
        rc, stdout, stderr = self.run_ask('q')
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, 'Partly.\n')
        self.assertIn(NOT_SHOWN_NOTE, stderr)

    def test_mid_stream_error_keeps_the_partial_answer(self):
        self.frames = (
            metadata()
            + event('assistantResponseEvent', {'content': 'So far'})
            + error_frame()
        )
        rc, stdout, stderr = self.run_ask('q')
        self.assertEqual(rc, 254)
        self.assertEqual(stdout, 'So far\n')
        self.assertIn('InternalFailure', stderr)

    def test_read_timeout_keeps_the_partial_answer(self):
        # botocore reads the event stream straight from urllib3, so a
        # timeout mid-stream raises urllib3's error, not botocore's.
        frames = metadata() + event(
            'assistantResponseEvent', {'content': 'So far'}
        )
        self.turns = [TimingOutStream(event('initial-response', {}) + frames)]
        rc, stdout, stderr = self.run_ask('q')
        self.assertEqual(rc, 255)
        self.assertEqual(stdout, 'So far\n')
        self.assertIn('Read timed out', stderr)

    def test_piped_answer_keeps_its_markdown(self):
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': '## Buckets\n\n- **a**'}
        )
        rc, stdout, _ = self.run_ask('q')
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, '## Buckets\n\n- **a**\n')

    def test_color_on_renders_markdown_when_piped(self):
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': '## Buckets\n\n- **a**'}
        )
        rc, stdout, _ = self.run_ask('q', '--color', 'on')
        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout,
            '\x1b[1;4mBuckets\x1b[0m\n\n' '\x1b[1m• \x1b[0m\x1b[1ma\x1b[0m\n',
        )

    def test_escape_sequences_from_the_service_are_removed(self):
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': 'ok\x1b]0;title\x07 done'}
        )
        rc, stdout, _ = self.run_ask('q', '--color', 'on')
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, 'ok]0;title done\n')
