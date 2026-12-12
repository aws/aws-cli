# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from awscli.customizations.assistant.conversation import (
    MAX_HISTORY,
    MAX_TURN_LENGTH,
    FullConversation,
    LiteConversation,
)


def test_lite_history_keeps_the_recent_turns_from_a_question():
    conversation = LiteConversation(client=None, target_region='us-east-1')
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
    conversation = LiteConversation(client=None, target_region='us-east-1')
    conversation._history = [
        {'role': 'assistant', 'content': 'a'},
        {'role': 'user', 'content': 'q'},
        {'role': 'assistant', 'content': 'a'},
    ]
    assert conversation.history()[0]['role'] == 'user'


def test_lite_history_drops_failed_and_empty_answers_and_citations():
    conversation = LiteConversation(client=None, target_region='us-east-1')
    conversation.record('a', None, 'Partial', failed=True)
    conversation.record('b', None, '${ref:1}', failed=False)
    conversation.record('c', None, 'See ${ref:2}the docs.', failed=False)
    assert conversation.history() == [
        {'role': 'user', 'content': 'c'},
        {'role': 'assistant', 'content': 'See the docs.'},
    ]


def test_lite_history_trims_long_turns():
    conversation = LiteConversation(client=None, target_region='us-east-1')
    conversation.record('q' * (MAX_TURN_LENGTH + 1), None, 'a', failed=False)
    assert len(conversation.history()[0]['content']) == MAX_TURN_LENGTH


def test_full_conversation_takes_the_id_the_service_sends():
    conversation = FullConversation(client=None, target_region='us-east-1')
    conversation.record('q', 'c-1', 'a', failed=False)
    conversation.record('q', None, '', failed=True)
    assert conversation.conversation_id == 'c-1'
