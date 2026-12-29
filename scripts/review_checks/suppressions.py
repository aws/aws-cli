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
"""Suppression comments.

``#`` formats (Python, YAML, TOML, shell, cfg, ini)::

    x = thing()  # review-check: allow RULE-ID -- why this is fine
    # review-check: allow RULE-ID, OTHER-ID -- why (covers the next line)
    # review-check: allow-file RULE-ID -- why (covers the whole file)

reStructuredText uses an RST comment: ``.. review-check: allow RULE-ID --
why``.  The reason after ``--`` is mandatory.
"""

import dataclasses
import re

from review_checks.core import RST_SUFFIXES, RULE_ID_RE

MARKER = 'review-check:'
_HASH_MARKER_RE = re.compile(r'#\s*review-check:')
_RST_MARKER_RE = re.compile(r'^\.\.\s+review-check:')
_BODY_RE = re.compile(
    r'^\s*(?P<kind>allow-file|allow)\s+'
    r'(?P<ids>[^\s,]+(?:\s*,\s*[^\s,]+)*)'
    r'(?:\s+--(?P<reason>.*))?\s*$'
)


@dataclasses.dataclass(frozen=True)
class Suppression:
    line: int
    col: int
    rule_ids: frozenset
    file_level: bool
    covers: frozenset

    def matches(self, violation):
        return violation.rule_id in self.rule_ids and (
            self.file_level or violation.line in self.covers
        )


def parse(ctx, known_ids, meta_ids):
    """Return ``(suppressions, problems)`` for ``ctx``.

    ``problems`` are ``(line, col, message)`` for ``bad-suppression``.
    A suppression with any problem suppresses nothing.
    """
    if MARKER not in ctx.text:
        return [], []
    rst = ctx.path.endswith(RST_SUFFIXES)
    marker_re = _RST_MARKER_RE if rst else _HASH_MARKER_RE
    example = (
        '".. review-check: allow RULE-ID -- reason"'
        if rst
        else '"# review-check: allow RULE-ID -- reason"'
    )
    found = []
    problems = []
    for comment in ctx.comments:
        m = marker_re.search(comment.text)
        if not m:
            continue
        body = _BODY_RE.match(comment.text[m.end() :])
        if not body:
            problems.append(
                (comment.line, comment.col, f'malformed; expected {example}')
            )
            continue
        ids = [i.strip() for i in body.group('ids').split(',')]
        error = _check_ids(ids, known_ids, meta_ids)
        if error is None and not (body.group('reason') or '').strip():
            error = 'missing reason; add "-- <why this is acceptable>"'
        if error is not None:
            problems.append((comment.line, comment.col, error))
            continue
        found.append((comment, frozenset(ids), body.group('kind')))

    if rst:
        skip = {c.line for c, _, _ in found}
    else:
        skip = {c.line for c in ctx.comments if c.own_line}
    suppressions = []
    for comment, ids, kind in found:
        covers = {comment.line}
        if comment.own_line:
            covers.add(_next_line(ctx, comment.line, skip))
        suppressions.append(
            Suppression(
                comment.line,
                comment.col,
                ids,
                kind == 'allow-file',
                frozenset(covers),
            )
        )
    return suppressions, problems


def _check_ids(ids, known_ids, meta_ids):
    for rule_id in ids:
        if rule_id in meta_ids:
            return f'framework rule {rule_id} cannot be suppressed'
        if not RULE_ID_RE.match(rule_id) or rule_id not in known_ids:
            return f'unknown rule id {rule_id!r}'
    return None


def _next_line(ctx, line, skip):
    """The first line after ``line`` that is not blank or skipped."""
    nxt = line + 1
    while nxt <= len(ctx.lines) and (
        nxt in skip or not ctx.lines[nxt - 1].strip()
    ):
        nxt += 1
    return nxt
