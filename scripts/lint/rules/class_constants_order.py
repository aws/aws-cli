# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.astutil import FUNCTION_NODES
from lint.core import AstRule, register

_CONSTANT_RE = re.compile(r'^_?[A-Z][A-Z0-9_]*$')
_ENUM_BASES = {'Enum', 'IntEnum', 'StrEnum', 'Flag', 'IntFlag'}


def _base_names(cls):
    for base in cls.bases:
        if isinstance(base, ast.Attribute):
            yield base.attr
        elif isinstance(base, ast.Name):
            yield base.id


def _targets(stmt):
    if isinstance(stmt, ast.Assign):
        targets = stmt.targets
    else:
        targets = [stmt.target]
    names = []
    for target in targets:
        if not isinstance(target, ast.Name):
            return None
        names.append(target.id)
    return names


def _referenced_names(node):
    names = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
        elif (
            isinstance(sub, ast.Attribute)
            and isinstance(sub.value, ast.Name)
            and sub.value.id in ('self', 'cls')
        ):
            names.add(sub.attr)
    return names


@register
class ClassConstantsBeforeMethods(AstRule):
    id = 'class-constants-before-methods'
    title = 'Class-level UPPER_CASE constants go before the methods'
    rationale = (
        'In PR 11015 a reviewer flagged `_TAG_HELP_NOTE` being defined in '
        'the class body after `_build_arg_table`, which uses it; in PR '
        '10985 reviewers asked to move constants to the top. A constant '
        'that references a method or nested class defined earlier in the '
        'class body (a dispatch table) may follow it, as the PR 10985 '
        'author noted. Module-level ordering is not checked: grouping '
        'module constants next to their users is common and accepted.'
    )
    evidence_prs = (11015, 10985)
    scope = ('awscli/**/*.py',)
    diff_only = True
    diff_scope = 'lines'
    fix = 'move the constant above the first method of the class'

    def check(self, ctx):
        for cls in ast.walk(ctx.tree):
            if not isinstance(cls, ast.ClassDef):
                continue
            if _ENUM_BASES & set(_base_names(cls)):
                continue
            defined = set()
            first_method = None
            for stmt in cls.body:
                if isinstance(stmt, FUNCTION_NODES):
                    defined.add(stmt.name)
                    if first_method is None:
                        first_method = stmt
                    continue
                if isinstance(stmt, ast.ClassDef):
                    defined.add(stmt.name)
                    continue
                if first_method is None:
                    continue
                if not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    continue
                if stmt.value is None:
                    continue
                names = _targets(stmt)
                if not names or not all(_CONSTANT_RE.match(n) for n in names):
                    continue
                if _referenced_names(stmt.value) & defined:
                    continue
                yield ctx.violation(
                    stmt,
                    f'class constant `{names[0]}` in `{cls.name}` is '
                    f'defined after method `{first_method.name}` '
                    f'(line {first_method.lineno})',
                    key=f'{cls.name}.{names[0]}',
                )
