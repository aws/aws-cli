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

import ast
import re

from review_checks.core import Rule, register

# Labels that must be capitalized when they start a user message or one
# of its lines, optionally indented.  Add a word here to check it too.
# ``warning:`` is not listed: lowercase is the CLI's existing style there.
LABELS = ('note',)


def label_regex(labels):
    """Match a lowercase ``label:`` at the start of a string or a line."""
    words = '|'.join(map(re.escape, labels))
    return re.compile(r'(?:\A|\n)[ \t]*(' + words + r'):(?!:)')


_LOWERCASE_LABEL_RE = label_regex(LABELS)


def _bare_string_ids(tree):
    """Ids of strings used as bare expression statements (docstrings
    and the like); they are never printed."""
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and _is_string(node.value)
    }


def _is_string(node):
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


def _lowercase_label(node):
    """The first lowercase label in a string literal, or None."""
    if isinstance(node, ast.Constant):
        match = _LOWERCASE_LABEL_RE.search(node.value)
        return match and match.group(1)
    # An f-string: a constant part counts from the start of the string
    # only when it is the first part; later parts need a newline.
    for index, part in enumerate(node.values):
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            for match in _LOWERCASE_LABEL_RE.finditer(part.value):
                if index == 0 or match.group().startswith('\n'):
                    return match.group(1)
    return None


@register
class UserMessageCapitalization(Rule):
    id = 'user-message-capitalization'
    title = 'Labels in user messages are capitalized ("Note:", not "note:")'
    why = (
        'The CLI capitalizes the labels in the messages it prints, and '
        'reviews have corrected a lowercase "note:" more than once.'
    )
    scope = ('awscli/**/*.py',)
    # Vendored code follows upstream.
    exclude = ('awscli/botocore/**', 'awscli/s3transfer/**')
    python = True

    def check(self, ctx):
        skipped = _bare_string_ids(ctx.tree)
        # ast.walk visits an f-string before its constant parts, so the
        # parts can be skipped here and judged only with their f-string.
        for node in ast.walk(ctx.tree):
            if not _is_string(node):
                continue
            if isinstance(node, ast.JoinedStr):
                skipped.update(id(part) for part in node.values)
            if id(node) in skipped:
                continue
            label = _lowercase_label(node)
            if label:
                yield ctx.violation(
                    node,
                    f'capitalize "{label}:" as "{label.capitalize()}:" in '
                    'user messages',
                )
