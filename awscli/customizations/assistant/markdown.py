# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re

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
    to_terminal,
)
from awscli.customizations.assistant.tables import (
    CENTER,
    LEFT,
    RIGHT,
    render_table,
)

_FENCE_RE = re.compile(r'^\s*(`{3,}|~{3,})\s*(\S*)\s*$')
_HEADING_RE = re.compile(r'^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$')
_RULE_RE = re.compile(r'^\s{0,3}([-*_])(?:\s*\1){2,}\s*$')
_QUOTE_RE = re.compile(r'^\s{0,3}>\s?(.*)$')
_BULLET_RE = re.compile(r'^(\s*)([-*+])\s+(.*)$')
_ORDERED_RE = re.compile(r'^(\s*)(\d{1,9})[.)]\s+(.*)$')

_INLINE_RE = re.compile(
    r'\\(?P<escaped>[!-/:-@\[-`{-~])'
    r'|(?P<fence>`+)(?P<code>.+?)(?P=fence)'
    r'|\*\*\*(?P<bold_italic>\S(?:.*?\S)?)\*\*\*'
    r'|\*\*(?P<bold>\S(?:.*?\S)?)\*\*'
    r'|__(?P<bold_alt>\S(?:.*?\S)?)__'
    r'|(?<![\w*])\*(?P<italic>[^\s*](?:[^*\n]*?[^\s*])?)\*(?![\w*])'
    r'|(?<![\w_])_(?P<italic_alt>[^\s_](?:[^_\n]*?[^\s_])?)_(?![\w_])'
    r'|\[(?P<link>[^\]\n]*)\]\((?P<url>[^)\s]*)(?:\s+"[^"]*")?\)',
    re.DOTALL,
)

_TABLE_DELIM_RE = re.compile(r'^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$')
_UNESCAPED_PIPE_RE = re.compile(r'(?<!\\)\|')

_RULE_WIDTH = 40
_CODE_INDENT = '    '


def render(text: str, color: bool = True) -> str:
    return to_terminal(render_markdown(text), color)


def render_markdown(text: str) -> list[Segment]:
    segments: list[Segment] = []
    lines = text.splitlines()
    in_fence = False
    index = 0
    while index < len(lines):
        line = lines[index]
        if _FENCE_RE.match(line) is not None:
            in_fence = not in_fence
            index += 1
            continue
        if in_fence:
            if line.strip():
                segments.append(Segment(CODEBLOCK, _CODE_INDENT + line))
            segments.append(Segment(TEXT, '\n'))
            index += 1
            continue
        consumed = _try_render_table(lines, index, segments)
        if consumed:
            index += consumed
            continue
        _render_line(line, segments)
        index += 1
    return segments


def _try_render_table(lines: list[str], start: int, out: list[Segment]) -> int:
    if start + 1 >= len(lines):
        return 0
    if '|' not in lines[start]:
        return 0
    if _TABLE_DELIM_RE.match(lines[start + 1]) is None:
        return 0

    header = _split_row(lines[start])
    aligns = [_alignment(cell) for cell in _split_row(lines[start + 1])]
    rows = [header]
    index = start + 2
    while index < len(lines):
        line = lines[index]
        if not line.strip() or '|' not in line:
            break
        rows.append(_split_row(line))
        index += 1

    cells = [[_inline_segments(cell) for cell in row] for row in rows]
    out.extend(render_table(cells, aligns))
    return index - start


def _split_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith('|'):
        stripped = stripped[1:]
    if stripped.endswith('|') and not stripped.endswith('\\|'):
        stripped = stripped[:-1]
    return [
        cell.strip().replace('\\|', '|')
        for cell in _UNESCAPED_PIPE_RE.split(stripped)
    ]


def _alignment(delimiter: str) -> str:
    cell = delimiter.strip()
    if cell.startswith(':') and cell.endswith(':'):
        return CENTER
    if cell.endswith(':'):
        return RIGHT
    return LEFT


def _inline_segments(text: str) -> list[Segment]:
    segments: list[Segment] = []
    _render_inline(text, segments)
    return segments


def _render_line(line: str, out: list[Segment]) -> None:
    if not line.strip():
        out.append(Segment(TEXT, '\n'))
        return

    if _RULE_RE.match(line):
        out.append(Segment(RULE, '─' * _RULE_WIDTH))
        out.append(Segment(TEXT, '\n'))
        return

    heading = _HEADING_RE.match(line)
    if heading is not None:
        _render_inline(heading.group(2), out, HEADING)
        out.append(Segment(TEXT, '\n'))
        return

    quote = _QUOTE_RE.match(line)
    if quote is not None:
        out.append(Segment(QUOTE, '│ '))
        _render_inline(quote.group(1), out, QUOTE)
        out.append(Segment(TEXT, '\n'))
        return

    bullet = _BULLET_RE.match(line)
    if bullet is not None:
        out.append(Segment(BULLET, f'{bullet.group(1)}• '))
        _render_inline(bullet.group(3), out)
        out.append(Segment(TEXT, '\n'))
        return

    ordered = _ORDERED_RE.match(line)
    if ordered is not None:
        out.append(Segment(BULLET, f'{ordered.group(1)}{ordered.group(2)}. '))
        _render_inline(ordered.group(3), out)
        out.append(Segment(TEXT, '\n'))
        return

    _render_inline(line, out)
    out.append(Segment(TEXT, '\n'))


def _render_inline(text: str, out: list[Segment], base: str = TEXT) -> None:
    pos = 0
    for match in _INLINE_RE.finditer(text):
        if match.start() > pos:
            out.append(Segment(base, text[pos : match.start()]))
        groups = match.groupdict()
        if groups['escaped'] is not None:
            out.append(Segment(base, groups['escaped']))
        elif groups['code'] is not None:
            out.append(Segment(CODE, groups['code']))
        elif groups['bold_italic'] is not None:
            _render_inline(groups['bold_italic'], out, BOLD)
        elif groups['bold'] is not None or groups['bold_alt'] is not None:
            _render_inline(groups['bold'] or groups['bold_alt'], out, BOLD)
        elif groups['italic'] is not None or groups['italic_alt'] is not None:
            _render_inline(
                groups['italic'] or groups['italic_alt'], out, ITALIC
            )
        else:
            out.append(Segment(LINK, groups['link'] or groups['url']))
            if groups['url'] and groups['link']:
                out.append(Segment(URL, f' ({groups["url"]})'))
        pos = match.end()
    if pos < len(text):
        out.append(Segment(base, text[pos:]))
