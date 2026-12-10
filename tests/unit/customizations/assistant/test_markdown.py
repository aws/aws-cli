# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest

from awscli.customizations.assistant.markdown import render, render_markdown
from awscli.customizations.assistant.styles import (
    BOLD,
    BULLET,
    CODE,
    CODEBLOCK,
    HEADING,
    ITALIC,
    LINK,
    QUOTE,
    RULE,
    TEXT,
    URL,
    Segment,
)


def plain(text):
    return render(text, color=False)


@pytest.mark.parametrize(
    'source, expected',
    [
        ('a **b** c', [(TEXT, 'a '), (BOLD, 'b'), (TEXT, ' c')]),
        ('a __b__ c', [(TEXT, 'a '), (BOLD, 'b'), (TEXT, ' c')]),
        ('a *b* c', [(TEXT, 'a '), (ITALIC, 'b'), (TEXT, ' c')]),
        ('a _b_ c', [(TEXT, 'a '), (ITALIC, 'b'), (TEXT, ' c')]),
        (
            'run `aws s3 ls` now',
            [(TEXT, 'run '), (CODE, 'aws s3 ls'), (TEXT, ' now')],
        ),
        ('`a **b** c`', [(CODE, 'a **b** c')]),
        (
            'see [docs](https://aws.amazon.com)',
            [
                (TEXT, 'see '),
                (LINK, 'docs'),
                (URL, ' (https://aws.amazon.com)'),
            ],
        ),
        (
            '[d](https://x.com "Title")',
            [(LINK, 'd'), (URL, ' (https://x.com)')],
        ),
        ('[](https://x.com)', [(LINK, 'https://x.com')]),
        (
            '**Visit [docs](https://x.com) now.**',
            [
                (BOLD, 'Visit '),
                (LINK, 'docs'),
                (URL, ' (https://x.com)'),
                (BOLD, ' now.'),
            ],
        ),
        ('**bold _and italic_**', [(BOLD, 'bold '), (ITALIC, 'and italic')]),
        ('***both***', [(BOLD, 'both')]),
        (
            r'\*not italic\*',
            [(TEXT, '*'), (TEXT, 'not italic'), (TEXT, '*')],
        ),
        (r's3://b/\*.log', [(TEXT, 's3://b/'), (TEXT, '*'), (TEXT, '.log')]),
        (r'`a\*b`', [(CODE, r'a\*b')]),
        (r'C:\Users\me', [(TEXT, r'C:\Users\me')]),
    ],
)
def test_inline(source, expected):
    segments = render_markdown(source)
    assert segments == [Segment(*s) for s in expected] + [Segment(TEXT, '\n')]


@pytest.mark.parametrize(
    'source',
    [
        'cost is 5*3 dollars',
        'a_var_name here',
        'a * b * c',
        'The action s3:* allows all, and ec2:Describe* allows reads.',
        'a _ b _ c',
        'Plain sentence with no markup.',
    ],
)
def test_text_without_markup_is_unchanged(source):
    assert render_markdown(source) == [
        Segment(TEXT, source),
        Segment(TEXT, '\n'),
    ]


@pytest.mark.parametrize(
    'source, expected',
    [
        ('## Results', [(HEADING, 'Results')]),
        ('### Results ###', [(HEADING, 'Results')]),
        (
            '## **Buckets** in `us-east-1`',
            [(BOLD, 'Buckets'), (HEADING, ' in '), (CODE, 'us-east-1')],
        ),
        (
            '> see `aws s3 ls`',
            [(QUOTE, '│ '), (QUOTE, 'see '), (CODE, 'aws s3 ls')],
        ),
        ('> note', [(QUOTE, '│ '), (QUOTE, 'note')]),
        ('---', [(RULE, '─' * 40)]),
        ('- one', [(BULLET, '• '), (TEXT, 'one')]),
        ('  * nested', [(BULLET, '  • '), (TEXT, 'nested')]),
        ('3. three', [(BULLET, '3. '), (TEXT, 'three')]),
        ('```\nx\n```', [(CODEBLOCK, '    x')]),
    ],
)
def test_block(source, expected):
    segments = render_markdown(source)
    assert segments == [Segment(*s) for s in expected] + [Segment(TEXT, '\n')]


@pytest.mark.parametrize(
    'source, expected',
    [
        ('- one\n- two', '• one\n• two\n'),
        ('1. one\n2. two', '1. one\n2. two\n'),
        ('a\n\nb', 'a\n\nb\n'),
        ('```bash\naws s3 ls **x**\n```', '    aws s3 ls **x**\n'),
        ('```\na\n\nb\n```', '    a\n\n    b\n'),
        ('# Title\n\nSome **bold** text.', 'Title\n\nSome bold text.\n'),
        (r'\# not a heading', '# not a heading\n'),
        (r'\- not a bullet', '- not a bullet\n'),
    ],
)
def test_plain_rendering(source, expected):
    assert plain(source) == expected


def test_color_rendering_wraps_styled_text_in_escapes():
    assert render('a **b** `c`', color=True) == (
        'a \x1b[1mb\x1b[0m \x1b[36mc\x1b[0m\n'
    )


def test_whitespace_only_segments_are_not_styled():
    assert render('\n', color=True) == '\n'


def test_plain_rendering_has_no_escapes():
    assert '\x1b' not in plain('# h\n**b** `c`\n| a |\n|---|\n| 1 |')


class TestTables:
    def test_pipe_table(self):
        source = '| id | state |\n|----|-------|\n| a | running |\n'
        assert plain(source) == ('id │ state\n───┼────────\na  │ running\n')

    def test_table_without_outer_pipes(self):
        source = 'id | state\n--- | ---\na | running\n'
        assert plain(source) == ('id │ state\n───┼────────\na  │ running\n')

    def test_alignment_from_delimiter_row(self):
        source = '| left | mid | right |\n|:---|:--:|---:|\n| 1 | 2 | 3 |\n'
        assert plain(source) == (
            'left │ mid │ right\n'
            '─────┼─────┼──────\n'
            '1    │  2  │     3\n'
        )

    def test_pipe_without_delimiter_row_is_not_a_table(self):
        source = 'pipe a | b together\n'
        assert plain(source) == source

    def test_escaped_pipe_stays_in_the_cell(self):
        source = '| a | b |\n|---|---|\n| x \\| y | z |\n'
        assert plain(source) == 'a     │ b\n──────┼──\nx | y │ z\n'

    def test_inline_markup_inside_cells(self):
        source = '| a |\n|---|\n| `code` |\n'
        assert render(source, color=True) == (
            '\x1b[1ma\x1b[0m\n\x1b[2m────\x1b[0m\n\x1b[36mcode\x1b[0m\n'
        )

    def test_header_only_table(self):
        assert plain('| a | b |\n|---|---|\n') == 'a │ b\n──┼──\n'

    def test_text_after_table(self):
        source = '| a |\n|---|\n| 1 |\n\nAfter the table.\n'
        assert plain(source) == 'a\n─\n1\n\nAfter the table.\n'

    def test_table_inside_fenced_code_is_not_rendered(self):
        source = '```\n| a | b |\n|---|---|\n```\n'
        assert plain(source) == '    | a | b |\n    |---|---|\n'

    def test_two_tables_in_one_answer(self):
        source = (
            '| a | b |\n|---|---|\n| 1 | 2 |\n'
            '\n'
            '| c | d |\n|---|---|\n| 3 | 4 |\n'
        )
        assert plain(source) == (
            'a │ b\n──┼──\n1 │ 2\n\nc │ d\n──┼──\n3 │ 4\n'
        )
