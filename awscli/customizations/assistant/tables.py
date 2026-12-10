# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from awscli.customizations.assistant.styles import (
    BOLD,
    MUTED,
    RULE,
    TEXT,
    Segment,
    display_width,
)

LEFT = 'left'
RIGHT = 'right'
CENTER = 'center'

COLUMN_SEP = ' │ '
HEADER_FILL = '─'
HEADER_JOINT = '─┼─'


def render_table(
    rows: list[list[list[Segment]]],
    aligns: list[str] | None = None,
    has_header: bool = True,
) -> list[Segment]:
    if not rows:
        return []

    column_count = max(len(row) for row in rows)
    if not column_count:
        return []
    grid = [list(row) + [[]] * (column_count - len(row)) for row in rows]
    alignments = list(aligns or [])
    alignments += [LEFT] * (column_count - len(alignments))

    if has_header:
        grid[0] = [_emphasize(cell) for cell in grid[0]]

    widths = [
        max(_cell_width(row[column]) for row in grid)
        for column in range(column_count)
    ]

    out: list[Segment] = []
    for index, row in enumerate(grid):
        line: list[Segment] = []
        for column in range(column_count):
            if column:
                line.append(Segment(MUTED, COLUMN_SEP))
            line.extend(
                _pad(
                    row[column],
                    widths[column],
                    alignments[column],
                    is_last=column == column_count - 1,
                )
            )
        out.extend(_trim_line_end(line))
        out.append(Segment(TEXT, '\n'))
        if index == 0 and has_header:
            out.append(Segment(RULE, _rule(widths)))
            out.append(Segment(TEXT, '\n'))
    return out


def _trim_line_end(line: list[Segment]) -> list[Segment]:
    while line and not line[-1].text.strip():
        line.pop()
    if line:
        role, text = line[-1]
        line[-1] = Segment(role, text.rstrip())
    return line


def _rule(widths: list[int]) -> str:
    return HEADER_JOINT.join(HEADER_FILL * width for width in widths)


def _cell_width(cell: list[Segment]) -> int:
    return display_width(''.join(segment.text for segment in cell))


def _emphasize(cell: list[Segment]) -> list[Segment]:
    return [
        Segment(BOLD, segment.text) if segment.role == TEXT else segment
        for segment in cell
    ]


def _pad(
    cell: list[Segment], width: int, align: str, is_last: bool
) -> list[Segment]:
    gap = max(0, width - _cell_width(cell))
    if align == RIGHT:
        before, after = gap, 0
    elif align == CENTER:
        before = gap // 2
        after = gap - before
    else:
        before, after = 0, gap

    out: list[Segment] = []
    if before:
        out.append(Segment(TEXT, ' ' * before))
    out.extend(cell)
    if after and not is_last:
        out.append(Segment(TEXT, ' ' * after))
    return out
