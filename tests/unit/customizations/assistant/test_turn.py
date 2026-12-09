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
