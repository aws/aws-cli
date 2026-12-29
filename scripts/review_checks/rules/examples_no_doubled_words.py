# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.

import re

from review_checks.core import Rule, register

# Inline markup whose text is not prose: ``literal``, :role:`text` and
# `link`_ / `link <url>`__ / `interpreted`.  An unclosed ``literal``
# runs to the end of the line.
_INLINE_RE = re.compile(
    r'``.*?(?:``|$)|(?::[\w:+.-]+:)?`[^`]*`_{0,2}|:[\w:+.-]+:`[^`]*$'
)
# Letters only, so numbers in a table are not words.  The lookarounds
# keep parts of identifiers, paths, options and URLs out of it, while a
# word may still end a sentence or a clause.
_DOUBLED_RE = re.compile(
    r'(?<![\w`\-./:=])([^\W\d_]+)([ \t]+)(\1)(?![\w`\-=]|[./:]\w)',
    re.IGNORECASE,
)
# Repeats that are correct English.
_ALLOWED = frozenset({'that that', 'had had'})
_DIRECTIVE_OR_COMMENT_RE = re.compile(r'^\s*\.\.(?:\s|$)')


def _indent(line):
    return len(line) - len(line.lstrip())


def prose_lines(lines):
    """Yield ``(lineno, line)`` for the lines that are prose.

    Literal blocks (the indented lines after a paragraph ending in
    ``::``) and the bodies of directives and comments (lines starting
    with ``..``) are skipped.
    """
    block_indent = None  # skip lines indented deeper than this
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        if block_indent is not None:
            if _indent(line) > block_indent:
                continue
            block_indent = None
        if _DIRECTIVE_OR_COMMENT_RE.match(line):
            block_indent = _indent(line)
            continue
        if line.rstrip().endswith('::'):
            block_indent = _indent(line)
        yield lineno, line


def _mask(line):
    """Replace inline markup with backticks so it is never a word and
    never joins the words on either side of it."""
    return _INLINE_RE.sub(lambda m: '`' * len(m.group()), line)


@register
class ExamplesNoDoubledWords(Rule):
    id = 'examples-no-doubled-words'
    title = 'Example and topic prose has no doubled words'
    scope = ('awscli/examples/**/*.rst', 'awscli/topics/**/*.rst')

    def check(self, ctx):
        for lineno, line in prose_lines(ctx.lines):
            for m in _DOUBLED_RE.finditer(_mask(line)):
                first, word = m.group(1), m.group(3)
                if f'{first} {word}'.lower() in _ALLOWED:
                    continue
                yield ctx.violation(
                    lineno,
                    f'doubled word {line[m.start() : m.end()]!r}; '
                    f'keep one {word!r}',
                    col=m.start() + 1,
                )
