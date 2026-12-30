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

FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
BLOCK_FIELDS = ('body', 'orelse', 'finalbody', 'handlers', 'cases')

UNITTEST_ASSERTS = frozenset(
    (
        'assertEqual',
        'assertEquals',
        'assertNotEqual',
        'assertTrue',
        'assertFalse',
        'assertIs',
        'assertIsNot',
        'assertIsNone',
        'assertIsNotNone',
        'assertIn',
        'assertNotIn',
        'assertIsInstance',
        'assertNotIsInstance',
        'assertGreater',
        'assertGreaterEqual',
        'assertLess',
        'assertLessEqual',
        'assertAlmostEqual',
        'assertNotAlmostEqual',
        'assertRegex',
        'assertNotRegex',
        'assertCountEqual',
        'assertDictEqual',
        'assertListEqual',
        'assertTupleEqual',
        'assertSetEqual',
        'assertSequenceEqual',
        'assertMultiLineEqual',
    )
)
# Calls that cannot change what an assertion observes. ``get`` is not
# here: ``Queue.get()`` consumes an item and ``Mock.get()`` records a call.
PURE_CALLS = frozenset(
    (
        'len',
        'isinstance',
        'dict',
        'str',
        'getvalue',
        'keys',
        'items',
        'values',
    )
)
# Calls that consume an iterator passed to them. They are pure only when
# every argument is a literal or a pure call, never a bare name or
# attribute that may hold an iterator.
CONSUMING_CALLS = frozenset(('list', 'sorted', 'set', 'tuple'))
# Mock checks that count calls. A repeated read followed by one of these
# is checking how often the read reaches the mock, so it is intentional.
CALL_COUNT_ASSERTS = frozenset(
    (
        'assert_called_once',
        'assert_called_once_with',
        'assert_not_called',
        'assert_awaited_once',
        'assert_awaited_once_with',
        'assert_not_awaited',
    )
)
# Mock verification methods: they read the mock and change nothing.
MOCK_ASSERTS = frozenset(
    (
        'assert_called',
        'assert_called_once',
        'assert_called_with',
        'assert_called_once_with',
        'assert_any_call',
        'assert_has_calls',
        'assert_not_called',
        'assert_awaited',
        'assert_awaited_once',
        'assert_awaited_with',
        'assert_awaited_once_with',
        'assert_any_await',
        'assert_has_awaits',
        'assert_not_awaited',
    )
)


def _call_name(call):
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return '.'.join(reversed(parts))
    return None


def _string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def patch_target(node):
    """A hashable key for ``patch('x')`` or ``patch.object(obj, 'attr')``,
    or None."""
    if not isinstance(node, ast.Call):
        return None
    dotted = _dotted(node.func) or ''
    if dotted == 'patch' or dotted.endswith('.patch'):
        target = _string(node.args[0]) if node.args else None
        return ('patch', target) if target is not None else None
    if dotted.endswith('patch.object') and len(node.args) >= 2:
        attr = _string(node.args[1])
        if attr is not None:
            return ('object', ast.dump(node.args[0]), attr)
    return None


def _shown(key):
    if key[0] == 'patch':
        return repr(key[1])
    return f'object(..., {key[2]!r})'


def _assertion_expr(stmt):
    """The node compared for duplicates when ``stmt`` is an ``assert`` or
    a call to a built-in unittest assertion."""
    if isinstance(stmt, ast.Assert):
        return stmt
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute)
        and stmt.value.func.attr in UNITTEST_ASSERTS
    ):
        return stmt.value
    return None


def _is_pure_call(call):
    name = _call_name(call)
    if name in PURE_CALLS:
        return True
    if name in CONSUMING_CALLS:
        args = call.args + [k.value for k in call.keywords]
        return all(
            isinstance(a, (ast.Constant, ast.List, ast.Tuple, ast.Set))
            or (isinstance(a, ast.Call) and _is_pure_call(a))
            for a in args
        )
    return False


def _is_pure(expr):
    for node in ast.walk(expr):
        if isinstance(node, (ast.Await, ast.Yield, ast.YieldFrom)):
            return False
        if isinstance(node, ast.NamedExpr):
            return False
        if isinstance(node, ast.Call) and node is not expr:
            if not _is_pure_call(node):
                return False
    return True


def _checks_call_count(stmt):
    """Whether ``stmt`` reads ``.call_count`` or asserts how many times a
    mock was called."""
    for node in ast.walk(stmt):
        if isinstance(node, ast.Attribute) and node.attr == 'call_count':
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in CALL_COUNT_ASSERTS
        ):
            return True
    return False


def _about_caching(func, classes):
    """Whether the test or a class around it is named for caching, where
    reading the same value twice is the behavior under test."""
    names = [func.name] + [cls.name for cls in classes]
    return any('cache' in name.lower() for name in names)


def _reads(expr):
    return {n.id for n in ast.walk(expr) if isinstance(n, ast.Name)}


def _stored(stmt):
    """Names (re)bound or deleted by ``stmt``."""
    return {
        n.id
        for n in ast.walk(stmt)
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))
    }


def _resets(stmt):
    """Whether ``stmt`` may change what an assertion observes: it calls
    non-assertion code, imports, awaits or yields, or stores into an attribute or
    item (which can reach the asserted value through an alias)."""
    for node in ast.walk(stmt):
        if isinstance(
            node,
            (ast.Await, ast.Yield, ast.YieldFrom, ast.Import, ast.ImportFrom),
        ):
            return True
        if isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            return True
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if _is_pure_call(node) or name in MOCK_ASSERTS:
                continue
            if name in UNITTEST_ASSERTS and isinstance(
                node.func, ast.Attribute
            ):
                continue
            return True
    return False


def _patch_lines(node):
    """``{patch target: line}`` of the first patch of each target among
    ``node``'s decorators."""
    lines = {}
    for dec in node.decorator_list:
        key = patch_target(dec)
        if key is not None:
            lines.setdefault(key, dec.lineno)
    return lines


def _sub_blocks(stmt):
    """The statement lists directly inside ``stmt``."""
    for field in BLOCK_FIELDS:
        block = getattr(stmt, field, None)
        if not isinstance(block, list):
            continue
        stmts = [s for s in block if isinstance(s, ast.stmt)]
        if stmts:
            yield stmts
        for child in block:  # ExceptHandler, match_case
            if not isinstance(child, ast.stmt) and getattr(
                child, 'body', None
            ):
                yield child.body


@register
class TestNoDuplicateStatements(Rule):
    id = 'test-no-duplicate-statements'
    title = 'Tests do not re-patch an active target or repeat an assertion'
    scope = ('tests/**/test_*.py',)

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if isinstance(node, ast.ClassDef):
                yield from self._decorators(ctx, node, {})
        for func, classes in self._test_functions(ctx.tree):
            # A class decorator patches only its own class's methods.
            active = _patch_lines(classes[-1]) if classes else {}
            yield from self._decorators(ctx, func, active)
            yield from self._withs(ctx, func.body, active)
            if not _about_caching(func, classes):
                yield from self._assertions(ctx, func)

    @staticmethod
    def _test_functions(tree):
        """Yield (test function, enclosing classes outermost first)."""
        todo = [(tree, ())]
        while todo:
            node, classes = todo.pop()
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.ClassDef):
                    todo.append((child, classes + (child,)))
                elif isinstance(child, FUNCTION_NODES):
                    if child.name.startswith('test'):
                        yield child, classes
                    todo.append((child, classes))
                elif isinstance(child, (ast.stmt, ast.excepthandler)):
                    todo.append((child, classes))

    # Patches: a with or decorator patching a target that is still active.

    def _decorators(self, ctx, node, active):
        for dec in node.decorator_list:
            key = patch_target(dec)
            if key is None:
                continue
            if key in active:
                yield self._dup_patch(ctx, dec, key, active[key])
            else:
                active[key] = dec.lineno

    def _withs(self, ctx, body, active):
        for stmt in body:
            if isinstance(stmt, FUNCTION_NODES + (ast.ClassDef,)):
                continue
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                inner = dict(active)
                for item in stmt.items:
                    key = patch_target(item.context_expr)
                    if key is None:
                        continue
                    if key in inner:
                        yield self._dup_patch(
                            ctx, item.context_expr, key, inner[key]
                        )
                    else:
                        inner[key] = item.context_expr.lineno
                yield from self._withs(ctx, stmt.body, inner)
                continue
            for block in _sub_blocks(stmt):
                yield from self._withs(ctx, block, active)

    @staticmethod
    def _dup_patch(ctx, node, key, first_line):
        return ctx.violation(
            node,
            f'patches {_shown(key)} while the patch from line {first_line} '
            'is still active',
        )

    # Assertions: one identical to an earlier one in the same block.

    def _assertions(self, ctx, func):
        todo = [func.body]
        while todo:
            block = todo.pop()
            yield from self._block(ctx, block)
            for stmt in block:
                if not isinstance(stmt, FUNCTION_NODES + (ast.ClassDef,)):
                    todo.extend(_sub_blocks(stmt))

    @staticmethod
    def _block(ctx, block):
        seen = {}  # ast.dump -> (line, names read)
        for index, stmt in enumerate(block):
            expr = _assertion_expr(stmt)
            if expr is not None and _is_pure(expr):
                key = ast.dump(expr)
                following = block[index + 1 : index + 2]
                if key in seen and not (
                    following and _checks_call_count(following[0])
                ):
                    yield ctx.violation(
                        stmt,
                        f'repeats the assertion on line {seen[key][0]}; '
                        'if the repeat is intentional (e.g. testing a '
                        'cache), suppress it with a reason',
                    )
                else:
                    seen[key] = (stmt.lineno, _reads(expr))
                continue
            if _resets(stmt):
                seen.clear()
                continue
            stored = _stored(stmt)
            for key in [k for k, (_, r) in seen.items() if r & stored]:
                del seen[key]
