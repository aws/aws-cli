# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from awscli.customizations.assistant.turn import Turn


def components_event(*entries):
    return {
        'interactionComponentsEvent': {'interactionComponentEntries': entries}
    }


def text(component_id, content):
    return {
        'interactionComponentId': component_id,
        'interactionComponent': {'text': {'content': content}},
    }


def test_seen_id_replaces_in_place():
    turn = Turn()
    turn.add_event(components_event(text('a', 'A'), text('b', 'B')))
    turn.add_event(components_event(text('a', 'A, updated')))
    assert turn.components == [
        {'text': {'content': 'A, updated'}},
        {'text': {'content': 'B'}},
    ]


def test_entries_without_id_are_never_replaced():
    alert = {'interactionComponent': {'alert': {'type': 'ERROR'}}}
    turn = Turn()
    turn.add_event(components_event(alert))
    turn.add_event(components_event(alert))
    assert len(turn.components) == 2


def test_timing_counts_from_the_start_to_the_first_text():
    ticks = iter([10.0, 11.0, 12.5, 14.0])
    turn = Turn(clock=lambda: next(ticks))
    turn.add_event({'messageMetadataEvent': {'conversationId': 'c'}})
    turn.add_event({'assistantResponseEvent': {'content': 'Hi'}})
    turn.add_event({'assistantResponseEvent': {'content': '!'}})
    assert turn.time_to_first_text == 2.5
    assert turn.total_time == 4.0
