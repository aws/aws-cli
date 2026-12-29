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
"""User-facing notes start with ``Note:``, not ``note:``."""

import ast
import re

from review_checks.core import Rule, register

# A lowercase ``note:`` that starts the string or one of its lines,
# optionally indented.  ``Note:``, ``NOTE:`` and ``.. note::`` are fine.
# ``warning:`` is left alone: lowercase is the CLI's existing style there.
_LOWERCASE_NOTE_RE = re.compile(r'(?:\A|\n)[ \t]*note:(?!:)')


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


def _starts_lowercase_note(node):
    if isinstance(node, ast.Constant):
        return bool(_LOWERCASE_NOTE_RE.search(node.value))
    # An f-string: a constant part counts from the start of the string
    # only when it is the first part; later parts need a newline.
    for index, part in enumerate(node.values):
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            for match in _LOWERCASE_NOTE_RE.finditer(part.value):
                if index == 0 or match.group().startswith('\n'):
                    return True
    return False


@register
class NotePrefixCasing(Rule):
    id = 'user-message-prefix-casing'
    title = 'User-facing notes start with "Note:", not "note:"'
    why = (
        'Every other note the CLI prints is capitalized, and reviews have '
        'corrected a lowercase "note:" more than once.'
    )
    source = (
        'https://github.com/aws/aws-cli/pull/11004#discussion_r4790372895',
        'https://github.com/aws/aws-cli/pull/10985#discussion_r4884008794',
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
            if id(node) not in skipped and _starts_lowercase_note(node):
                yield ctx.violation(
                    node, 'capitalize "note:" as "Note:" in user messages'
                )
