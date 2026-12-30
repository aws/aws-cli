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

# Same block model as tests/functional/docs/test_examples.py.
_TITLE_RE = re.compile(r'^\*\*.+\*\*$')
_FMI_PREFIX = 'For more information'


class _Block:
    def __init__(self, kind, start, lines):
        self.kind = kind  # 'title', 'para' or 'literal'
        self.start = start  # 0-based index of the first line
        self.lines = lines

    @property
    def text(self):
        return ' '.join(line.strip() for line in self.lines)

    @property
    def is_command(self):
        return self.kind == 'literal' and self.lines[0].strip().startswith(
            'aws '
        )


def _parse_blocks(lines):
    blocks = []
    i = 0
    after_intro = False
    while i < len(lines):
        if not lines[i].strip():
            i += 1
            continue
        if after_intro and lines[i][:1] in (' ', '\t'):
            end = i
            while end < len(lines) and (
                not lines[end].strip() or lines[end][:1] in (' ', '\t')
            ):
                end += 1
            last = end
            while not lines[last - 1].strip():
                last -= 1
            blocks.append(_Block('literal', i, lines[i:last]))
            after_intro = False
            i = end
            continue
        end = i
        while end < len(lines) and lines[end].strip():
            end += 1
        para = lines[i:end]
        single_title = len(para) == 1 and _TITLE_RE.match(para[0].rstrip())
        blocks.append(_Block('title' if single_title else 'para', i, para))
        after_intro = para[-1].rstrip().endswith('::')
        i = end
    return blocks


def _text_after_backslash(line):
    """The 0-based index of an unquoted ``\\`` followed by whitespace and
    more text, or None.  Backslashes inside quotes are not continuations.
    """
    quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == '\\' and quote == '"':
                i += 1
            elif ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == '\\':
            rest = line[i + 1 :]
            if rest[:1] in (' ', '\t') and rest.strip():
                return i
            i += 1
        i += 1
    return None


@register
class ExamplesStyle(Rule):
    id = 'examples-style'
    title = (
        'Example .rst files have no repeated titles or "For more '
        'information" lines, and a continuation backslash ends its line'
    )
    scope = ('awscli/examples/**/*.rst',)

    def check(self, ctx):
        blocks = _parse_blocks(ctx.lines)
        yield from self._repeated_titles(ctx, blocks)
        yield from self._repeated_fmi(ctx, blocks)
        for block in blocks:
            # Command Prompt and PowerShell continue lines with ^ and `,
            # and a backslash there is a path separator.
            if block.is_command and block.lines[0][-1:] not in ('^', '`'):
                yield from self._continuations(ctx, block)

    def _repeated_titles(self, ctx, blocks):
        seen = {}
        for block in blocks:
            if block.kind != 'title':
                continue
            title = block.text
            if title in seen:
                yield ctx.violation(
                    block.start + 1,
                    f'title repeats line {seen[title]}; remove the '
                    'duplicated example or renumber it',
                )
            else:
                seen[title] = block.start + 1

    def _repeated_fmi(self, ctx, blocks):
        last = None  # (text, lineno) of the example's last FMI line
        for block in blocks:
            if block.kind == 'title' or block.is_command:
                # A new example, even when it has no title of its own.
                last = None
            elif block.kind == 'para' and block.text.startswith(_FMI_PREFIX):
                if last is not None and last[0] == block.text:
                    yield ctx.violation(
                        block.start + 1,
                        f'"{_FMI_PREFIX}" line repeats line {last[1]}; '
                        'remove the duplicate',
                    )
                last = (block.text, block.start + 1)

    def _continuations(self, ctx, block):
        for offset, line in enumerate(block.lines):
            index = _text_after_backslash(line)
            if index is not None:
                yield ctx.violation(
                    block.start + offset + 1,
                    'text after a continuation backslash; end the line '
                    'with " \\" and put the rest on the next line',
                    col=index + 1,
                )
