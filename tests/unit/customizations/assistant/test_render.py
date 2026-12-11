# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from awscli.customizations.assistant.render import (
    active_step_index,
    progress_steps,
    render_turn,
)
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


def test_control_characters_are_removed():
    text = 'Red \x1b[31mtext\x1b[0m\x07 and\r\n\x9b2J tabs\tstay.'
    turn = make_turn([{'text': {'content': text}}])
    assert render_turn(turn) == (
        'Red [31mtext[0m and\n2J tabs\tstay.\n',
        False,
    )


def test_markdown_is_returned_unrendered():
    turn = make_turn([{'text': {'content': '**156** buckets'}}])
    assert render_turn(turn) == ('**156** buckets\n', False)


def step(label, state):
    return {'step': {'id': 0, 'state': state, 'label': label}}


def test_progress_steps_and_the_active_one():
    progress = {
        'progress': {
            'content': [
                step('ListBuckets', 'SUCCEEDED'),
                step('Planning...', 'LOADING'),
                step('', 'LOADING'),
                step('GetBucketPolicy', 'FAILED'),
            ]
        }
    }
    steps = progress_steps(make_turn([progress]))
    # Blank labels are dropped and a label's own ellipsis is trimmed.
    assert steps == [
        ('ListBuckets', 'SUCCEEDED'),
        ('Planning', 'LOADING'),
        ('GetBucketPolicy', 'FAILED'),
    ]
    assert active_step_index(steps) == 1
    assert active_step_index(steps[:1]) is None
