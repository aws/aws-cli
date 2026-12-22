# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Inline suppressions.

Syntax (a comment; the reason after ``--`` is mandatory)::

    x = thing()  # lint: allow RULE-ID -- why this is fine
    # lint: allow RULE-ID, OTHER-ID -- why (covers the next line)
    # lint: allow-file RULE-ID -- why (covers the whole file)

A trailing comment covers its own line.  A comment on a line of its own
covers that line and the next non-comment line.  Problems with a
suppression are reported as ``bad-suppression``; a suppression that
matched nothing is reported as ``unused-suppression``.

For rules that port a ruff check, ``# noqa: CODE`` (or a bare
``# noqa``) is honoured too, so existing code keeps working, but noqa
comments are never reported as unused.
"""

import re

_ALLOW_RE = re.compile(
    r'#\s*lint:\s*(?P<kind>allow-file|allow)\b(?P<rest>.*)$'
)
_ANY_LINT_RE = re.compile(r'#\s*lint:')
_IDS_RE = re.compile(
    r'^\s+(?P<ids>[A-Za-z0-9_-]+(?:\s*,\s*[A-Za-z0-9_-]+)*)'
    r'\s*(?:--\s*(?P<reason>.*?))?\s*$'
)
_NOQA_RE = re.compile(
    r'#\s*noqa(?::\s*(?P<codes>[A-Z]+[0-9]+(?:[\s,]+[A-Z]+[0-9]+)*))?',
    re.I,
)


class Suppression:
    def __init__(self, line, col, rule_ids, reason, file_level, covers):
        self.line = line
        self.col = col
        self.rule_ids = rule_ids
        self.reason = reason
        self.file_level = file_level
        self.covers = covers
        self.used = set()

    def matches(self, violation):
        if violation.rule not in self.rule_ids:
            return False
        if self.file_level or violation.line in self.covers:
            return True
        return any(line in self.covers for line in violation.suppress_lines)


class FileSuppressions:
    def __init__(self, suppressions, problems, noqa):
        self.suppressions = suppressions
        # (line, col, message) tuples for bad-suppression.
        self.problems = problems
        # line -> None (bare noqa) or set of codes.
        self.noqa = noqa

    def is_suppressed(self, violation, noqa_codes):
        hit = False
        for s in self.suppressions:
            if s.matches(violation):
                s.used.add(violation.rule)
                hit = True
        if hit:
            return True
        if noqa_codes:
            for line in (violation.line, *violation.suppress_lines):
                if line not in self.noqa:
                    continue
                codes = self.noqa[line]
                if codes is None or codes & set(noqa_codes):
                    return True
        return False


def _next_code_line(ctx, line):
    nxt = line + 1
    while nxt <= len(ctx.lines) and (
        not ctx.lines[nxt - 1].strip() or ctx.code_line_is_comment_only(nxt)
    ):
        nxt += 1
    return nxt


def parse(ctx, known_rule_ids):
    suppressions = []
    problems = []
    noqa = {}
    for line, (col, comment) in sorted(ctx.comments.items()):
        m = _NOQA_RE.search(comment)
        if m:
            codes = m.group('codes')
            noqa[line] = (
                None
                if not codes
                else {c.upper() for c in re.split(r'[\s,]+', codes) if c}
            )
        if not _ANY_LINT_RE.search(comment):
            continue
        m = _ALLOW_RE.search(comment)
        if not m:
            problems.append(
                (
                    line,
                    col + 1,
                    'malformed lint comment; expected '
                    '"# lint: allow RULE-ID -- reason"',
                )
            )
            continue
        ids_m = _IDS_RE.match(m.group('rest'))
        if not ids_m:
            problems.append(
                (
                    line,
                    col + 1,
                    'malformed suppression; expected '
                    '"# lint: allow RULE-ID -- reason"',
                )
            )
            continue
        ids = [i.strip() for i in ids_m.group('ids').split(',')]
        reason = (ids_m.group('reason') or '').strip()
        if not reason:
            problems.append(
                (
                    line,
                    col + 1,
                    f'suppression of {", ".join(ids)} has no reason; '
                    'add "-- <why this is acceptable>"',
                )
            )
            continue
        unknown = [i for i in ids if i not in known_rule_ids]
        if unknown:
            problems.append(
                (
                    line,
                    col + 1,
                    f'suppression names unknown rule(s) '
                    f'{", ".join(unknown)}',
                )
            )
            ids = [i for i in ids if i in known_rule_ids]
            if not ids:
                continue
        covers = {line}
        if ctx.code_line_is_comment_only(line):
            covers.add(_next_code_line(ctx, line))
        suppressions.append(
            Suppression(
                line,
                col + 1,
                frozenset(ids),
                reason,
                m.group('kind') == 'allow-file',
                covers,
            )
        )
    return FileSuppressions(suppressions, problems, noqa)
