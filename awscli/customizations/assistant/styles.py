# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple

from wcwidth import wcswidth


class Segment(NamedTuple):
    role: str
    text: str


TEXT = ''
HEADING = 'heading'
BOLD = 'bold'
ITALIC = 'italic'
CODE = 'code'
CODEBLOCK = 'codeblock'
LINK = 'link'
URL = 'url'
BULLET = 'bullet'
RULE = 'rule'
QUOTE = 'quote'
MUTED = 'muted'

ROLE_ANSI = {
    HEADING: '\x1b[1;4m',
    BOLD: '\x1b[1m',
    ITALIC: '\x1b[3m',
    CODE: '\x1b[36m',
    CODEBLOCK: '\x1b[36m',
    LINK: '\x1b[4;34m',
    URL: '\x1b[2m',
    BULLET: '\x1b[1m',
    RULE: '\x1b[2m',
    QUOTE: '\x1b[2;3m',
    MUTED: '\x1b[2m',
}

RESET = '\x1b[0m'


def to_plain(segments: Iterable[Segment]) -> str:
    return ''.join(segment.text for segment in segments)


def to_ansi(segments: Iterable[Segment]) -> str:
    parts = []
    for role, text in segments:
        code = ROLE_ANSI.get(role)
        if code and text.strip():
            parts.append(f'{code}{text}{RESET}')
        else:
            parts.append(text)
    return ''.join(parts)


def to_terminal(segments: Iterable[Segment], color: bool = True) -> str:
    return to_ansi(segments) if color else to_plain(segments)


def display_width(text: str) -> int:
    width = wcswidth(text)
    return len(text) if width < 0 else width
