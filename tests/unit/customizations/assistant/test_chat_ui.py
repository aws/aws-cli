# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest

from awscli.customizations.assistant.chat_ui import (
    LITE_LABEL,
    Snapshot,
    _checklist,
    _markdown_fragments,
    _to_rows,
    status_note,
    toolbar_info,
)
from awscli.customizations.assistant.turn import Turn


def test_rows_wrap_at_the_width_and_count_wide_characters():
    # Each wide character takes two columns.
    rows = _to_rows([('', 'abcdefgh\n日本語\n')], 4)
    assert [''.join(text for _, text in row) for row in rows] == [
        'abcd',
        'efgh',
        '日本',
        '語',
        '',
    ]


def test_rows_keep_each_fragment_style():
    rows = _to_rows([('b', 'ab'), ('', 'cd\ne')], 3)
    assert rows == [[('b', 'ab'), ('', 'c')], [('', 'd')], [('', 'e')]]


def test_markdown_is_styled_on_screen():
    assert _markdown_fragments('**156** buckets') == [
        ('class:md.bold', '156'),
        ('', ' buckets'),
        ('', '\n'),
    ]


@pytest.mark.parametrize(
    'active_step, text_grew_at, expected',
    [
        ('s3 ListBuckets', 9.9, 's3 ListBuckets'),
        (None, None, 'Thinking'),
        (None, 9.5, 'Writing'),
        (None, 8.0, 'Thinking'),
    ],
)
def test_status_note(active_step, text_grew_at, expected):
    assert status_note(active_step, text_grew_at, now=10.0) == expected


def test_checklist_without_colour():
    assert _checklist([('ListBuckets', 'SUCCEEDED')], use_color=False) == (
        '✓ ListBuckets\n'
    )


def test_checklist_colours_each_glyph():
    steps = [('ListBuckets', 'SUCCEEDED'), ('Plan', 'FAILED'), ('X', 'NEW')]
    assert _checklist(steps) == (
        '\x1b[32m✓\x1b[0m ListBuckets\n'
        '\x1b[31m✗\x1b[0m Plan\n'
        '\x1b[90m-\x1b[0m X\n'
    )


@pytest.mark.parametrize(
    'room, expected',
    [
        (100, 'conversation c-42  took 3.0s'),
        (20, 'conversation c-42'),
        (10, 'c-42'),
        (3, ''),
    ],
)
def test_toolbar_info_drops_what_does_not_fit(room, expected):
    assert toolbar_info('c-42', 'took 3.0s', room) == expected


def test_toolbar_info_names_a_documentation_only_conversation():
    assert toolbar_info(None, 'took 3.0s', 80, lite=True) == (
        f'{LITE_LABEL}  took 3.0s'
    )
    assert toolbar_info(None, 'took 3.0s', len(LITE_LABEL), lite=True) == (
        LITE_LABEL
    )


def test_snapshot_keeps_sources_and_the_closing_notice_out_of_the_live_answer():
    turn = Turn()
    turn.access_notices['account_access_required'] = 'Access required.'
    turn.response_text = 'Use S3.'
    turn.links = [{'title': 'S3', 'url': 'https://example.com/s3'}]
    turn.access_notices['account_access_try_again'] = 'Try again.'
    snapshot = Snapshot.of(turn)
    assert snapshot.answer == 'Access required.\n\nUse S3.\n'
    assert (
        snapshot.footer
        == 'Sources:\n- S3: https://example.com/s3\n\nTry again.'
    )
