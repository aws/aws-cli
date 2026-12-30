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

_CONSTANT_RE = re.compile(r'^_?[A-Z][A-Z0-9_]*$')
_ENUM_BASES = frozenset(('Enum', 'IntEnum', 'StrEnum', 'Flag', 'IntFlag'))
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
# Classes whose annotated class-body names are fields: their order is
# the generated ``__init__`` / positional order, so moving one changes
# behavior.
_FIELD_BASES = frozenset(('NamedTuple', 'TypedDict'))
_FIELD_DECORATORS = frozenset(
    ('dataclass', 'define', 'frozen', 'mutable', 'attrs', 's')
)


def _base_names(cls):
    for base in cls.bases:
        if isinstance(base, ast.Attribute):
            yield base.attr
        elif isinstance(base, ast.Name):
            yield base.id


def _decorator_names(cls):
    for dec in cls.decorator_list:
        if isinstance(dec, ast.Call):
            dec = dec.func
        if isinstance(dec, ast.Attribute):
            yield dec.attr
        elif isinstance(dec, ast.Name):
            yield dec.id


def _has_ordered_fields(cls):
    return bool(
        _FIELD_BASES & set(_base_names(cls))
        or _FIELD_DECORATORS & set(_decorator_names(cls))
    )


def _constant_names(stmt):
    """The names a plain ``NAME = ...`` or ``NAME: T = ...`` statement
    binds when they are all UPPER_CASE, else None."""
    if isinstance(stmt, ast.Assign):
        targets = stmt.targets
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        targets = [stmt.target]
    else:
        return None
    if not all(isinstance(t, ast.Name) for t in targets):
        return None
    names = [t.id for t in targets]
    if all(_CONSTANT_RE.match(n) for n in names):
        return names
    return None


def _bound_names(stmt):
    if isinstance(stmt, _DEFS):
        return {stmt.name}
    return {
        node.id
        for node in ast.walk(stmt)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }


def _referenced_names(stmt):
    names = set()
    for node in ast.walk(stmt):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in ('self', 'cls')
        ):
            names.add(node.attr)
    return names


@register
class ClassConstantsBeforeMethods(Rule):
    id = 'class-constants-before-methods'
    title = 'Class-level UPPER_CASE constants go before the methods'
    scope = ('awscli/**/*.py',)

    def check(self, ctx):
        for cls in ast.walk(ctx.tree):
            if not isinstance(cls, ast.ClassDef):
                continue
            # Enum members are values, not configuration, and their
            # order is the iteration order.
            if _ENUM_BASES & set(_base_names(cls)):
                continue
            yield from self._check_class(ctx, cls)

    def _check_class(self, ctx, cls):
        fields_ordered = _has_ordered_fields(cls)
        first_method = None
        # Names bound in the class body after the first method that a
        # moved constant could not see any more.
        late_bound = set()
        for stmt in cls.body:
            if first_method is None:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    first_method = stmt
                    late_bound.add(stmt.name)
                continue
            names = _constant_names(stmt)
            # In a dataclass, attrs class, NamedTuple or TypedDict an
            # annotated name is a field, not a constant.
            if fields_ordered and isinstance(stmt, ast.AnnAssign):
                names = None
            # A constant built from something defined after the first
            # method (a dispatch table of methods, a nested class) has
            # to stay after it.
            if names and not _referenced_names(stmt.value) & late_bound:
                yield ctx.violation(
                    stmt,
                    f'class constant `{names[0]}` in `{cls.name}` is '
                    f'defined after method `{first_method.name}` '
                    f'(line {first_method.lineno}); move it above the '
                    f'first method',
                )
            else:
                late_bound |= _bound_names(stmt)
