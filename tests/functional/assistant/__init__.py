# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import binascii
import json
import struct

from botocore.awsrequest import AWSResponse

from awscli.customizations.assistant.client import SERVICE_NAME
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


class BaseAssistantTest(BaseCLIDriverTest):
    """Runs a command through real botocore; only the HTTP send is faked.

    Each SendMessage gets the next entry of ``self.turns``, or
    ``self.frames`` once they run out.
    """

    def setUp(self):
        super().setUp()
        self.sent = []
        self.turns = []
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
        frames = self.turns.pop(0) if self.turns else self.frames
        if not isinstance(frames, RawStream):
            frames = RawStream(event('initial-response', {}) + frames)
        return AWSResponse(
            request.url,
            200,
            {'content-type': 'application/vnd.amazon.eventstream'},
            frames,
        )

    def run_cli(self, *args):
        with capture_output() as captured:
            rc = self.driver.main(list(args))
        return rc, captured.stdout.getvalue(), captured.stderr.getvalue()

    @property
    def request(self):
        self.assertEqual(len(self.sent), 1)
        return self.sent[0]

    @property
    def context(self):
        message = self.request['body']['conversationState']['currentMessage']
        return message['userInputMessage']['userInputMessageContext']
