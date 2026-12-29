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
"""validates_models tests must not call record_property in a loop."""

import ast

from review_checks.core import Rule, register

MARK = 'validates_models'
FIXTURE = 'record_property'
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_LOOPS = (ast.For, ast.AsyncFor, ast.While)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
# A statement directly followed by one of these runs at most once per loop.
_EXITS = (ast.Raise, ast.Return, ast.Break)


def _is_exit(stmt):
    """``stmt`` leaves the loop: raise, return, break, ``pytest.fail()``,
    ``fail()`` or ``assert False``."""
    if isinstance(stmt, _EXITS):
        return True
    if isinstance(stmt, ast.Assert):
        test = stmt.test
        return isinstance(test, ast.Constant) and test.value is False
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        func = stmt.value.func
        if isinstance(func, ast.Name):
            return func.id == 'fail'
        return (
            isinstance(func, ast.Attribute)
            and func.attr == 'fail'
            and isinstance(func.value, ast.Name)
            and func.value.id == 'pytest'
        )
    return False


def _mentions_mark(node):
    """``node`` names the marker, as in ``pytest.mark.validates_models``."""
    for child in ast.walk(node):
        if isinstance(child, ast.Attribute) and child.attr == MARK:
            return True
        if isinstance(child, ast.Name) and child.id == MARK:
            return True
    return False


def _pytestmark(body):
    """A ``pytestmark = ...`` in ``body`` names the marker."""
    for stmt in body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
        else:
            continue
        if any(
            isinstance(t, ast.Name) and t.id == 'pytestmark' for t in targets
        ) and _mentions_mark(stmt.value):
            return True
    return False


def _is_record_call(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == FIXTURE
    )


@register
class ValidatesModelsOneRecordPerCase(Rule):
    id = 'validates-models-one-record-per-case'
    title = 'validates_models tests do not call record_property in a loop'
    why = (
        'The internal build parses the JUnitXML of validates_models tests '
        'and needs one aws_service/aws_operation/shape per test case; a '
        'loop can record a property many times, which the conftest fixture '
        'only catches once the models make the loop run twice.'
    )
    source = (
        'https://github.com/aws/aws-cli/pull/10679#discussion_r4084529248',
        'https://github.com/aws/aws-cli/pull/10118#discussion_r2913843625',
    )
    scope = ('tests/**/*.py',)
    python = True

    def check(self, ctx):
        yield from self._visit(ctx, ctx.tree.body, _pytestmark(ctx.tree.body))

    def _visit(self, ctx, body, marked):
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                yield from self._visit(
                    ctx,
                    stmt.body,
                    marked
                    or any(_mentions_mark(d) for d in stmt.decorator_list)
                    or _pytestmark(stmt.body),
                )
            elif isinstance(stmt, _FUNCTIONS) and stmt.name.startswith('test'):
                if marked or any(
                    _mentions_mark(d) for d in stmt.decorator_list
                ):
                    yield from self._check_test(ctx, stmt)

    def _check_test(self, ctx, func):
        for node, repeated, block in _walk(func.body):
            if repeated and _is_record_call(node):
                if not _single_shot(node, block):
                    yield ctx.violation(
                        node,
                        f'{FIXTURE} is called in a loop of a {MARK} test; '
                        'parametrize the test so each case records once',
                    )


def _walk(body):
    """Yield ``(node, repeated, block)`` for every node in ``body``.

    ``repeated`` tells whether the node is inside a loop body or a
    comprehension; ``block`` is the statement list holding the node's
    innermost statement.
    """
    for stmt in body:
        yield stmt, False, body
        yield from _walk_children(stmt, False, body)


def _walk_children(node, repeated, block):
    for field, value in ast.iter_fields(node):
        # A loop's iterable and its ``else`` clause run once.
        inner = repeated or (
            (isinstance(node, _LOOPS) and field in ('body', 'test'))
            or (isinstance(node, _COMPREHENSIONS) and field != 'generators')
            or isinstance(node, ast.comprehension)
        )
        if isinstance(value, list):
            children = [v for v in value if isinstance(v, ast.AST)]
            is_block = bool(children) and all(
                isinstance(v, ast.stmt) for v in children
            )
            for child in children:
                yield child, inner, value if is_block else block
                yield from _walk_children(
                    child, inner, value if is_block else block
                )
        elif isinstance(value, ast.AST):
            yield value, inner, block
            yield from _walk_children(value, inner, block)


def _single_shot(call, block):
    """The call's statement is directly followed by a loop exit."""
    for i, stmt in enumerate(block):
        if any(node is call for node in ast.walk(stmt)):
            rest = block[i + 1 :]
            return bool(rest) and _is_exit(rest[0])
    return False
