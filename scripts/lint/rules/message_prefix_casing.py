# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.core import AstRule, register

_LEADING_RE = re.compile(r'^\s*note:\s')
_AFTER_NEWLINE_RE = re.compile(r'\nnote:\s')


def _docstring_nodes(tree):
    out = set()
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                out.add(id(body[0].value))
    return out


@register
class UserMessagePrefixCasing(AstRule):
    id = 'user-message-prefix-casing'
    title = "'Note:' prefixes in customization messages are capitalized"
    rationale = (
        'User-facing notes start with "Note:" (37 uses vs 0 lowercase). '
        'Reviewers corrected a lowercase "note:" in PR 11004 ("`note:` '
        'should be `Note: ` to match the other notes") and PR 10985. '
        'Checks str constants and the literal parts of f-strings, at the '
        'start or after an embedded newline; docstrings are skipped and '
        '"warning:" keeps its existing lowercase uses.'
    )
    evidence_prs = (11004, 10985)
    scope = ('awscli/customizations/**/*.py',)
    fix = 'capitalize it: "Note: ..."'

    def check(self, ctx):
        tree = ctx.tree
        docstrings = _docstring_nodes(tree)
        inside_fstring = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                parts = node.values
                for i, part in enumerate(parts):
                    if isinstance(part, ast.Constant):
                        inside_fstring.add(id(part))
                        if isinstance(part.value, str) and self._bad(
                            part.value, leading=i == 0
                        ):
                            yield self._report(ctx, node)
                            break
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in inside_fstring
                and id(node) not in docstrings
                and self._bad(node.value, leading=True)
            ):
                yield self._report(ctx, node)

    @staticmethod
    def _bad(text, leading):
        if leading and _LEADING_RE.match(text):
            return True
        return bool(_AFTER_NEWLINE_RE.search(text))

    @staticmethod
    def _report(ctx, node):
        return ctx.violation(
            node, 'message starts with lowercase "note:"; use "Note:"'
        )
