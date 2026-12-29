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

from review_checks.core import Rule, register

RAISES_METHODS = frozenset(
    {'assertRaises', 'assertRaisesRegex', 'assertRaisesRegexp'}
)
ASSERTION_ERRORS = frozenset({'AssertionError', 'failureException'})
MESSAGE = (
    'this assertion follows the call that raises inside the raises block, '
    'so it never runs; move it after the with block'
)


def _pytest_aliases(tree):
    """Names bound to the ``pytest`` module and to ``pytest.raises``."""
    modules, raises = {'pytest'}, {'raises'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'pytest':
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == 'pytest':
            for alias in node.names:
                if alias.name == 'raises':
                    raises.add(alias.asname or alias.name)
    return modules, raises


def _is_raises_call(node, aliases):
    """``x.assertRaises*(...)``, ``pytest.raises(...)`` or ``raises(...)``."""
    if not isinstance(node, ast.Call):
        return False
    modules, raises = aliases
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr in RAISES_METHODS:
            return True
        return (
            func.attr == 'raises'
            and isinstance(func.value, ast.Name)
            and func.value.id in modules
        )
    return isinstance(func, ast.Name) and func.id in raises


def _expected_exception(call):
    if call.args:
        return call.args[0]
    for keyword in call.keywords:
        if keyword.arg == 'expected_exception':
            return keyword.value
    return None


def _expects_assertion_error(call):
    """The block expects ``AssertionError`` (or the exception class is
    not a plain name), so an assertion in it may be the very call that
    is meant to raise."""
    expected = _expected_exception(call)
    if expected is None:
        return True  # unknown; stay quiet
    names = expected.elts if isinstance(expected, ast.Tuple) else [expected]
    for name in names:
        if isinstance(name, ast.Attribute):
            name = ast.Name(id=name.attr)
        if not isinstance(name, ast.Name) or name.id in ASSERTION_ERRORS:
            return True
    return False


def _is_assertion(stmt):
    """``assert ...``, ``self.assertX(...)``, ``mock.assert_called...()``
    or ``assert_x(...)`` used as a statement."""
    if isinstance(stmt, ast.Assert):
        return True
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
        return False
    func = stmt.value.func
    if isinstance(func, ast.Attribute):
        return func.attr.startswith('assert')
    return isinstance(func, ast.Name) and func.id.startswith('assert')


def _may_raise(stmt):
    """The statement calls, raises or awaits something."""
    return any(
        isinstance(node, (ast.Call, ast.Raise, ast.Await))
        for node in ast.walk(stmt)
    )


def _dead_assertions(body, aliases):
    """Assertions in ``body`` after its last statement that can raise,
    given that nothing after ``body`` in the raises block can raise."""
    last = None
    for index, stmt in enumerate(body):
        if not _is_assertion(stmt) and _may_raise(stmt):
            last = index
    if last is None:
        return
    stmt = body[last]
    if isinstance(stmt, (ast.With, ast.AsyncWith)) and not any(
        _is_raises_call(item.context_expr, aliases) for item in stmt.items
    ):
        yield from _dead_assertions(stmt.body, aliases)
    elif isinstance(stmt, ast.If):
        yield from _dead_assertions(stmt.body, aliases)
        yield from _dead_assertions(stmt.orelse, aliases)
    for stmt in body[last + 1 :]:
        if _is_assertion(stmt):
            yield stmt


@register
class AssertAfterRaisingCall(Rule):
    id = 'no-assert-after-raising-call'
    title = 'No assertions after the raising call in a raises block'
    scope = ('tests/**/*.py',)

    def check(self, ctx):
        aliases = _pytest_aliases(ctx.tree)
        for node in ast.walk(ctx.tree):
            if not isinstance(node, (ast.With, ast.AsyncWith)):
                continue
            calls = [
                item.context_expr
                for item in node.items
                if _is_raises_call(item.context_expr, aliases)
            ]
            if not calls or any(_expects_assertion_error(c) for c in calls):
                continue
            for stmt in _dead_assertions(node.body, aliases):
                yield ctx.violation(stmt, MESSAGE)
