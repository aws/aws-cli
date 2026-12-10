# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest

from awscli.customizations.assistant.styles import (
    BOLD,
    CODE,
    TEXT,
    Segment,
    display_width,
    to_plain,
)
from awscli.customizations.assistant.tables import (
    CENTER,
    RIGHT,
    render_table,
)


def cell(text):
    return [Segment(TEXT, text)]


def table(rows, **kwargs):
    grid = [[cell(text) for text in row] for row in rows]
    return to_plain(render_table(grid, **kwargs))


@pytest.mark.parametrize(
    'text, expected',
    [
        ('abc', 3),
        ('', 0),
        ('名前', 4),
        ('\x1b\x1b', 2),
    ],
)
def test_display_width(text, expected):
    assert display_width(text) == expected


def test_empty_input():
    assert render_table([]) == []


def test_columns_are_padded_to_a_common_width():
    assert table([['id', 'state'], ['i-0abcdef', 'running']]) == (
        'id        │ state\n' '──────────┼────────\n' 'i-0abcdef │ running\n'
    )


def test_wide_characters_align():
    assert table(
        [['region', 'name'], ['us-east-1', '東京'], ['eu-west-1', 'x']]
    ) == (
        'region    │ name\n'
        '──────────┼─────\n'
        'us-east-1 │ 東京\n'
        'eu-west-1 │ x\n'
    )


def test_right_alignment():
    assert table([['n'], ['100']], aligns=[RIGHT]) == '  n\n───\n100\n'


def test_center_alignment():
    assert table([['x'], ['abcd']], aligns=[CENTER]) == ' x\n────\nabcd\n'


def test_no_header_skips_the_rule():
    assert table([['a'], ['b']], has_header=False) == 'a\nb\n'


def test_ragged_rows_are_padded():
    assert table([['a', 'b'], ['only']]) == 'a    │ b\n─────┼──\nonly │\n'


def test_empty_final_cell_leaves_no_trailing_whitespace():
    assert table([['a', 'b'], ['longer', '']]) == (
        'a      │ b\n───────┼──\nlonger │\n'
    )


def test_header_is_bold_and_cell_markup_is_kept():
    segments = render_table([[cell('id')], [[Segment(CODE, 'i-0abc')]]])
    assert Segment(BOLD, 'id') in segments
    assert Segment(CODE, 'i-0abc') in segments
