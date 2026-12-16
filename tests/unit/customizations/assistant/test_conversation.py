# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from botocore.exceptions import ClientError

from awscli.customizations.assistant.conversation import (
    LITE_NOTICE,
    MAX_HISTORY,
    MAX_TURN_LENGTH,
    FallbackConversation,
    FullConversation,
    LiteConversation,
)


def lite_conversation(client=None):
    return LiteConversation(None, None, 'us-east-1', client=client or object())


def client_error(status, code, message=''):
    return ClientError(
        {
            'Error': {'Code': code, 'Message': message},
            'ResponseMetadata': {'HTTPStatusCode': status},
        },
        'SendMessage',
    )


class FakeClient:
    def __init__(self, *results):
        self.results = list(results)
        self.sent = []

    def send_message(self, question, *args, **kwargs):
        self.sent.append(question)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def fallback(full_client, lite_client):
    full = FullConversation(full_client, 'us-east-1')
    return FallbackConversation(full, lite_conversation(lite_client))


def test_lite_history_keeps_the_recent_turns_from_a_question():
    conversation = lite_conversation()
    for i in range(MAX_HISTORY):
        conversation.record(f'q{i}', None, f'a{i}', failed=False)
    history = conversation.history()
    assert len(history) == MAX_HISTORY
    assert history[0] == {'role': 'user', 'content': f'q{MAX_HISTORY // 2}'}
    assert history[-1] == {
        'role': 'assistant',
        'content': f'a{MAX_HISTORY - 1}',
    }


def test_lite_history_never_starts_with_an_answer():
    conversation = lite_conversation()
    conversation._history = [
        {'role': 'assistant', 'content': 'a'},
        {'role': 'user', 'content': 'q'},
        {'role': 'assistant', 'content': 'a'},
    ]
    assert conversation.history()[0]['role'] == 'user'


def test_lite_history_drops_failed_and_empty_answers_and_citations():
    conversation = lite_conversation()
    conversation.record('a', None, 'Partial', failed=True)
    conversation.record('b', None, '${ref:1}', failed=False)
    conversation.record('c', None, 'See ${ref:2}the docs.', failed=False)
    assert conversation.history() == [
        {'role': 'user', 'content': 'c'},
        {'role': 'assistant', 'content': 'See the docs.'},
    ]


def test_lite_history_trims_long_turns():
    conversation = lite_conversation()
    conversation.record('q' * (MAX_TURN_LENGTH + 1), None, 'a', failed=False)
    assert len(conversation.history()[0]['content']) == MAX_TURN_LENGTH


def test_full_conversation_takes_the_id_the_service_sends():
    conversation = FullConversation(
        client=None, target_region='us-east-1', conversation_id='typed'
    )
    assert conversation.service_conversation_id is None
    conversation.record('q', 'c-1', 'a', failed=False)
    conversation.record('q', None, '', failed=True)
    assert conversation.user_conversation_id == 'typed'
    assert conversation.service_conversation_id == 'c-1'


def test_fallback_stays_on_the_full_assistant_when_allowed():
    full = FakeClient('stream')
    conversation = fallback(full, FakeClient())
    assert conversation.send('q') == 'stream'
    assert not conversation.lite
    assert conversation.notice is None


def test_fallback_moves_to_lite_once_denied():
    full = FakeClient(client_error(403, 'AccessDeniedException'))
    lite = FakeClient('lite 1', 'lite 2')
    conversation = fallback(full, lite)
    assert conversation.send('q1') == 'lite 1'
    assert conversation.lite
    assert conversation.notice == LITE_NOTICE
    assert conversation.service_conversation_id is None
    # Later questions go straight to Lite.
    assert conversation.send('q2') == 'lite 2'
    assert full.sent == ['q1']
    assert lite.sent == ['q1', 'q2']


@pytest.mark.parametrize(
    'error',
    [
        client_error(403, 'ExpiredTokenException'),
        client_error(400, 'AccessDeniedException'),
        client_error(
            403,
            'AccessDeniedException',
            'The security token included in the request is invalid.',
        ),
        ConnectionError(),
    ],
)
def test_fallback_raises_other_failures(error):
    lite = FakeClient()
    conversation = fallback(FakeClient(error), lite)
    with pytest.raises(type(error)):
        conversation.send('q')
    assert lite.sent == []


def test_full_conversation_cannot_continue_an_unknown_id():
    conversation = FullConversation(
        client=None, target_region='us-east-1', conversation_id='typed'
    )
    not_found = client_error(400, 'ResourceNotFoundException')
    assert conversation.cannot_continue(not_found)
    assert not conversation.cannot_continue(ConnectionError())
    # Once the service has answered, the conversation exists.
    conversation.record('q', 'c-1', 'a', failed=False)
    assert not conversation.cannot_continue(not_found)


def test_lite_conversation_always_continues():
    conversation = lite_conversation()
    assert not conversation.cannot_continue(
        client_error(400, 'ResourceNotFoundException')
    )
