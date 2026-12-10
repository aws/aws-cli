# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import binascii
import json
import struct

from botocore.awsrequest import AWSResponse
from urllib3.exceptions import ReadTimeoutError

from awscli.customizations.assistant.client import (
    SERVICE_NAME,
    TARGET_HEADER,
    TARGET_HEADER_VALUE,
)
from awscli.customizations.assistant.render import NOT_SHOWN_NOTE
from awscli.testutils import BaseCLIDriverTest, capture_output


def _frame(headers, payload):
    """One application/vnd.amazon.eventstream message."""
    encoded = b''
    for name, value in headers.items():
        name, value = name.encode(), value.encode()
        encoded += (
            bytes([len(name)])
            + name
            + bytes([7])
            + struct.pack('>H', len(value))
            + value
        )
    body = json.dumps(payload).encode()
    total = 12 + len(encoded) + len(body) + 4
    prelude = struct.pack('>II', total, len(encoded))
    prelude += struct.pack('>I', binascii.crc32(prelude))
    message = prelude + encoded + body
    return message + struct.pack('>I', binascii.crc32(message))


def event(event_type, payload):
    return _frame(
        {
            ':message-type': 'event',
            ':event-type': event_type,
            ':content-type': 'application/json',
        },
        payload,
    )


def error_frame(code='InternalFailure', message='An internal error'):
    """The unmodelled error frame the service sends mid-stream."""
    return _frame(
        {
            ':message-type': 'error',
            ':error-code': code,
            ':error-message': message,
        },
        {},
    )


def metadata(conversation_id='c-42'):
    return event(
        'messageMetadataEvent',
        {'conversationId': conversation_id, 'utteranceId': 'u-1'},
    )


def components(*entries):
    return event(
        'interactionComponentsEvent', {'interactionComponentEntries': entries}
    )


class RawStream:
    def __init__(self, data):
        self._data = data

    def stream(self, **kwargs):
        yield self._data

    def read(self, *args):
        data, self._data = self._data, b''
        return data

    def close(self):
        pass


class TimingOutStream(RawStream):
    """Sends its frames, then the socket read times out."""

    def stream(self, **kwargs):
        yield self._data
        raise ReadTimeoutError(None, None, 'Read timed out.')


class BaseAskTest(BaseCLIDriverTest):
    """Runs ``aws ask`` through real botocore; only the HTTP send is faked."""

    def setUp(self):
        super().setUp()
        self.sent = []
        self.stream_class = RawStream
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': 'Two buckets.'}
        )
        self.driver.session.register(
            f'before-send.{SERVICE_NAME}.SendMessage', self._send
        )

    def _send(self, request, **kwargs):
        self.sent.append(
            {
                'url': request.url,
                'headers': {
                    k: v.decode() if isinstance(v, bytes) else v
                    for k, v in request.headers.items()
                },
                'body': json.loads(request.body),
            }
        )
        return AWSResponse(
            request.url,
            200,
            {'content-type': 'application/vnd.amazon.eventstream'},
            self.stream_class(event('initial-response', {}) + self.frames),
        )

    def run_ask(self, *args):
        with capture_output() as captured:
            rc = self.driver.main(['ask', *args])
        return rc, captured.stdout.getvalue(), captured.stderr.getvalue()

    @property
    def request(self):
        self.assertEqual(len(self.sent), 1)
        return self.sent[0]

    @property
    def context(self):
        message = self.request['body']['conversationState']['currentMessage']
        return message['userInputMessage']['userInputMessageContext']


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
        self.stream_class = TimingOutStream
        self.frames = metadata() + event(
            'assistantResponseEvent', {'content': 'So far'}
        )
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
