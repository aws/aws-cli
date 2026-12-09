# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from awscli.customizations.assistant.render import render_turn
from awscli.customizations.assistant.turn import Turn


def make_turn(components=(), response_text=''):
    turn = Turn()
    turn.add_event(
        {
            'interactionComponentsEvent': {
                'interactionComponentEntries': [
                    {
                        'interactionComponentId': str(i),
                        'interactionComponent': c,
                    }
                    for i, c in enumerate(components)
                ]
            }
        }
    )
    turn.response_text = response_text
    return turn


def test_component_text_wins_over_deltas():
    turn = make_turn(
        [{'text': {'content': 'Rewritten.'}}], response_text='Original.'
    )
    assert render_turn(turn) == ('Rewritten.\n', False)


def test_deltas_when_no_component_has_text():
    alert = {'alert': {'type': 'WARNING', 'content': []}}
    turn = make_turn([alert], response_text='Answer.')
    assert render_turn(turn) == ('Answer.\n', False)


def test_progress_is_not_shown():
    progress = {
        'progress': {
            'content': [
                {
                    'step': {
                        'id': 0,
                        'state': 'SUCCEEDED',
                        'label': 'ListBuckets',
                    }
                }
            ]
        }
    }
    turn = make_turn([progress, {'text': {'content': 'Done.'}}])
    assert render_turn(turn) == ('Done.\n', False)
