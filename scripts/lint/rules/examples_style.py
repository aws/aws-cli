# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Example .rst checks that tests/functional/docs/test_examples.py does
not already make (it covers JSON indentation, duplicate JSON keys,
titles, descriptions, links, sanitization and the command name)."""

import re

from lint.core import FileRule, register

_TITLE_RE = re.compile(r'^\*\*.+\*\*$')
_FMI_PREFIX = 'For more information'
_OUTPUT_INTRO_RE = re.compile(r'^Output\s*::$')
_LINK_RE = re.compile(r'`([^`<]*)<([^>]+)>`__?')
# Options whose value is the secret itself (not --password-length or
# --password-stdin).
_SECRET_FLAG_RE = re.compile(
    r'(--(?:[a-z0-9]+-)*(password|passcode)s?)(?:[ =]+)(\S+)', re.I
)
_BACKSLASH_THEN_TEXT_RE = re.compile(r'\\[ \t]+\S')
_DOUBLE_SPACE_BACKSLASH_RE = re.compile(r'\S {2,}\\$')
_API_REF_URL = '/APIReference/'
_USER_GUIDE_URLS = ('/userguide/', '/latest/ug/')


class _Block:
    __slots__ = ('kind', 'start', 'lines', 'intro')

    def __init__(self, kind, start, lines, intro=None):
        self.kind = kind  # 'title', 'para' or 'literal'
        self.start = start  # 0-based index of the first line
        self.lines = lines
        self.intro = intro

    @property
    def text(self):
        return ' '.join(line.strip() for line in self.lines)

    @property
    def is_command(self):
        return self.kind == 'literal' and self.lines[0].strip().startswith(
            'aws '
        )

    @property
    def is_output(self):
        return (
            self.kind == 'literal'
            and not self.is_command
            and self.intro is not None
            and bool(_OUTPUT_INTRO_RE.match(self.intro.lines[-1].strip()))
        )


def parse_blocks(lines):
    """Split an example into title, paragraph and literal blocks; same
    model as test_examples._parse_blocks."""
    blocks = []
    i = 0
    intro = None
    while i < len(lines):
        if not lines[i].strip():
            i += 1
            continue
        if intro is not None and lines[i][:1] in (' ', '\t'):
            end = i
            while end < len(lines) and (
                not lines[end].strip() or lines[end][:1] in (' ', '\t')
            ):
                end += 1
            last = end
            while not lines[last - 1].strip():
                last -= 1
            blocks.append(_Block('literal', i, lines[i:last], intro))
            intro = None
            i = end
            continue
        end = i
        while end < len(lines) and lines[end].strip():
            end += 1
        para = lines[i:end]
        kind = (
            'title'
            if len(para) == 1 and _TITLE_RE.match(para[0].rstrip())
            else 'para'
        )
        block = _Block(kind, i, para)
        blocks.append(block)
        intro = block if para[-1].rstrip().endswith('::') else None
        i = end
    return blocks


def _sentence_after(text, pos):
    end = text.find('. ', pos)
    return text[pos:] if end == -1 else text[pos:end]


@register
class ExamplesStyleExtendTestExamples(FileRule):
    id = 'examples-style-extend-test-examples'
    title = (
        'Example .rst files: no repeated sections, matching guide links, '
        'secrets from files, nothing after Output, clean continuations'
    )
    rationale = (
        'Gaps reviewers still catch by hand that test_examples.py does not '
        'check: a repeated "**Example 2**" title and "For more information" '
        'line (PR 9452), an APIReference URL described as a User Guide (PR '
        '10417), a password given inline instead of loaded from a file (PR '
        '10643; a one-time passcode is a warning, since PR 11085 kept a '
        'short-lived one inline), a sentence after the Output block (PR '
        '11085, checked on new files only because about 324 existing files '
        'explain their output), and a backslash followed by more text or '
        'preceded by two spaces in a command (PR 10266). RST files have no '
        'comments, so there is no inline suppression.'
    )
    evidence_prs = (9452, 10417, 10643, 11085, 10266)
    scope = ('awscli/examples/**/*.rst',)
    diff_only = True
    diff_scope = 'lines'
    fix = 'see https://aws.github.io/aws-cli/docs_styleguide.html'

    def check(self, ctx):
        blocks = parse_blocks(ctx.lines)
        yield from self._repeated_sections(ctx, blocks)
        for block in blocks:
            if block.kind == 'literal':
                if block.is_command:
                    yield from self._command_lines(ctx, block)
                continue
            yield from self._links(ctx, block)
        if ctx.is_new:
            yield from self._after_output(ctx, blocks)

    def _repeated_sections(self, ctx, blocks):
        seen_titles = {}
        last_fmi = None
        for block in blocks:
            if block.is_command:
                # A new example, even when it has no title of its own.
                last_fmi = None
            elif block.kind == 'title':
                title = block.text
                if title in seen_titles:
                    yield ctx.violation(
                        block.start + 1,
                        f'title {title!r} repeats line '
                        f'{seen_titles[title]}',
                        fix='remove the duplicated example heading',
                    )
                else:
                    seen_titles[title] = block.start + 1
                last_fmi = None
            elif block.kind == 'para' and block.text.startswith(_FMI_PREFIX):
                if last_fmi is not None and last_fmi[0] == block.text:
                    yield ctx.violation(
                        block.start + 1,
                        "'For more information' line repeats line "
                        f'{last_fmi[1]} in the same example',
                        fix='remove the duplicated line',
                    )
                last_fmi = (block.text, block.start + 1)

    def _links(self, ctx, block):
        text = block.text
        for m in _LINK_RE.finditer(text):
            label, url = m.group(1), m.group(2)
            context = label + ' ' + _sentence_after(text, m.end())
            if _API_REF_URL in url and 'User Guide' in context:
                yield ctx.violation(
                    block.start + 1,
                    f'link to the API Reference ({url}) is described as a '
                    'User Guide',
                    fix='link the user guide page, or say "API Reference"',
                )
            elif any(u in url for u in _USER_GUIDE_URLS) and (
                'API Reference' in context
            ):
                yield ctx.violation(
                    block.start + 1,
                    f'link to a user guide ({url}) is described as the API '
                    'Reference',
                    fix='link the API Reference page, or say "User Guide"',
                )

    def _command_lines(self, ctx, block):
        for offset, line in enumerate(block.lines):
            lineno = block.start + offset + 1
            stripped = line.rstrip()
            m = _BACKSLASH_THEN_TEXT_RE.search(stripped)
            if m:
                yield ctx.violation(
                    lineno,
                    'backslash followed by more text; a continuation '
                    'backslash must end the line',
                    col=m.start() + 1,
                    fix='put each option on its own line',
                )
            if _DOUBLE_SPACE_BACKSLASH_RE.search(stripped):
                yield ctx.violation(
                    lineno,
                    'more than one space before the continuation backslash',
                    col=len(stripped),
                    fix='use exactly one space before the backslash',
                )
            for m in _SECRET_FLAG_RE.finditer(stripped):
                flag, kind, value = m.group(1), m.group(2), m.group(3)
                if value.startswith(('file://', 'fileb://', '\\', '--')):
                    continue
                passcode = kind.lower() == 'passcode'
                yield ctx.violation(
                    lineno,
                    f'{flag} is given inline; examples load secrets from a '
                    'file',
                    col=m.start() + 1,
                    fix=f'use {flag} file://<name>.txt',
                    severity='warning' if passcode else None,
                )

    def _after_output(self, ctx, blocks):
        for i, block in enumerate(blocks):
            if not block.is_output or i + 1 >= len(blocks):
                continue
            nxt = blocks[i + 1]
            text = nxt.text
            if nxt.kind == 'title' or text.startswith(('**', _FMI_PREFIX)):
                continue
            yield ctx.violation(
                nxt.start + 1,
                'text after the Output block; the next line must start a '
                "new example or be the 'For more information' link",
                fix='move the explanation into the description above the '
                'command',
            )
