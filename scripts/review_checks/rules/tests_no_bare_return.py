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

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_NESTED_SCOPES = _FUNCTIONS + (ast.Lambda, ast.ClassDef)
_CHECK_NAME_RE = re.compile(r'^_*(?:assert|check|expect|verify)(?![a-z])')
_NOT_CHECK_NAMES = frozenset(['check_output', 'check_call'])
_FAIL_NAMES = frozenset(['fail', 'skip', 'skipTest', 'xfail', 'importorskip'])
_RAISES_CONTEXTS = frozenset(['raises', 'warns', 'deprecated_call'])


def _call_name(call):
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ''


def _local_name(call):
    """The same-file function a call may name: ``f(...)``,
    ``self.f(...)`` or ``cls.f(...)``; else None."""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in ('self', 'cls')
    ):
        return func.attr
    return None


def _scope_nodes(func):
    """Nodes of ``func``'s body, without nested scopes."""
    todo = [node for node in func.body if not isinstance(node, _NESTED_SCOPES)]
    while todo:
        node = todo.pop()
        yield node
        todo.extend(
            child
            for child in ast.iter_child_nodes(node)
            if not isinstance(child, _NESTED_SCOPES)
        )


def _is_fixture(func):
    for decorator in func.decorator_list:
        if isinstance(decorator, ast.Call):
            decorator = decorator.func
        if isinstance(decorator, ast.Name):
            name = decorator.id
        elif isinstance(decorator, ast.Attribute):
            name = decorator.attr
        else:
            continue
        if name == 'fixture':
            return True
    return False


def _tests(tree):
    todo = [tree]
    while todo:
        parent = todo.pop()
        for node in parent.body:
            if isinstance(node, ast.ClassDef):
                if node.name.startswith('Test') or any(
                    not (isinstance(base, ast.Name) and base.id == 'object')
                    for base in node.bases
                ):
                    todo.append(node)
            elif (
                isinstance(node, _FUNCTIONS)
                and node.name.startswith('test')
                and not _is_fixture(node)
            ):
                yield node


class _Checks:
    """Decides which nodes are checks, following same-file helpers."""

    def __init__(self, tree):
        self._functions = {}
        for node in ast.walk(tree):
            if isinstance(node, _FUNCTIONS):
                self._functions.setdefault(node.name, []).append(node)
        self._helper_cache = {}

    def _helper_checks(self, name, visited):
        """Whether helper ``name`` reaches a check.  ``visited`` is
        fresh for each top-level query, so only complete answers are
        cached and mutual recursion does not depend on traversal
        order."""
        if name in self._helper_cache:
            return self._helper_cache[name]
        if name in visited:
            return False
        visited.add(name)
        return any(
            self._is_check(node, visited)
            for func in self._functions.get(name, ())
            for node in _scope_nodes(func)
        )

    def is_check(self, node):
        return self._is_check(node, None)

    def _is_check(self, node, visited):
        if isinstance(node, (ast.Assert, ast.Raise)):
            return True
        if isinstance(node, (ast.With, ast.AsyncWith)):
            return any(
                isinstance(item.context_expr, ast.Call)
                and self._is_check_context(item.context_expr)
                for item in node.items
            )
        if not isinstance(node, ast.Call):
            return False
        name = _call_name(node)
        if name in _FAIL_NAMES or (
            _CHECK_NAME_RE.match(name) and name not in _NOT_CHECK_NAMES
        ):
            return True
        local = _local_name(node)
        if local is None:
            return False
        if visited is not None:
            return self._helper_checks(local, visited)
        if local not in self._helper_cache:
            self._helper_cache[local] = self._helper_checks(local, set())
        return self._helper_cache[local]

    def _is_check_context(self, call):
        name = _call_name(call)
        return name in _RAISES_CONTEXTS or bool(_CHECK_NAME_RE.match(name))


def _position(node):
    return (node.lineno, node.col_offset)


def _is_bare_return(node):
    if not isinstance(node, ast.Return):
        return False
    value = node.value
    return value is None or (
        isinstance(value, ast.Constant) and value.value is None
    )


@register
class NoBareReturnInTests(Rule):
    id = 'tests-no-bare-return'
    title = 'Tests skip instead of returning before their first check'
    scope = ('tests/**/test_*.py',)

    def check(self, ctx):
        checks = _Checks(ctx.tree)
        for func in _tests(ctx.tree):
            nodes = list(_scope_nodes(func))
            first_check = min(
                (_position(n) for n in nodes if checks.is_check(n)),
                default=None,
            )
            for node in nodes:
                if not _is_bare_return(node):
                    continue
                if first_check is not None and _position(node) > first_check:
                    continue
                yield ctx.violation(
                    node,
                    f'`return` in `{func.name}` before any check reports '
                    'the test as passed; call pytest.skip(reason) or '
                    'self.skipTest(reason) instead',
                )
