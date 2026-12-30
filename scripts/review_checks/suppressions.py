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

import dataclasses
import re

MARKER = 'review-check:'
_SUPPRESSION_RE = re.compile(
    r'review-check:\s*allow\s+'
    r'(?P<ids>[a-z0-9-]+(?:\s*,\s*[a-z0-9-]+)*)\s*$'
)


@dataclasses.dataclass(frozen=True)
class Suppression:
    line: int
    rule_ids: tuple
    covers: frozenset

    def matches(self, violation):
        return (
            violation.rule_id in self.rule_ids
            and violation.line in self.covers
        )


def parse(ctx):
    """Return ``(suppressions, malformed_lines)`` from ``ctx.comments``.

    A trailing comment covers its own line; a comment on a line of its
    own covers the next line that is not blank or a comment.
    """
    if MARKER not in ctx.text:
        return [], []
    comment_lines = {c.line for c in ctx.comments if c.own_line}
    suppressions = []
    malformed = []
    for comment in ctx.comments:
        if MARKER not in comment.text:
            continue
        m = _SUPPRESSION_RE.search(comment.text)
        if not m:
            malformed.append(comment.line)
            continue
        covers = {comment.line}
        if comment.own_line:
            covers.add(_next_code_line(ctx, comment.line, comment_lines))
        ids = tuple(i.strip() for i in m.group('ids').split(','))
        suppressions.append(Suppression(comment.line, ids, frozenset(covers)))
    return suppressions, malformed


def _next_code_line(ctx, line, comment_lines):
    nxt = line + 1
    while nxt <= len(ctx.lines) and (
        nxt in comment_lines or not ctx.lines[nxt - 1].strip()
    ):
        nxt += 1
    return nxt
