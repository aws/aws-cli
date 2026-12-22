# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import FUNCTION_NODES
from lint.core import AstRule, register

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
# Calls that cannot change what an assertion observes.
PURE_CALLS = frozenset(
    (
        'len',
        'isinstance',
        'sorted',
        'set',
        'list',
        'dict',
        'tuple',
        'str',
        'getvalue',
        'keys',
        'items',
        'values',
        'get',
    )
)
# Mock verification methods: they read the mock and change nothing.
_MOCK_ASSERTS = frozenset(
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
_BLOCK_FIELDS = ('body', 'orelse', 'finalbody', 'handlers', 'cases')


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


# Patches -----------------------------------------------------------------


def patch_target(call):
    """A hashable key for mock.patch('x') / patch.object(obj, 'attr'),
    or None."""
    if not isinstance(call, ast.Call):
        return None
    func = call.func
    dotted = _dotted(func) or ''
    if dotted == 'patch' or dotted.endswith('.patch'):
        if call.args and isinstance(call.args[0], ast.Constant):
            if isinstance(call.args[0].value, str):
                return ('patch', call.args[0].value)
        return None
    if dotted.endswith('patch.object') and len(call.args) >= 2:
        attr = call.args[1]
        if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
            return ('object', ast.dump(call.args[0]), attr.value)
    return None


def _shown(key):
    if key[0] == 'patch':
        return repr(key[1])
    return f'object(..., {key[2]!r})'


# Assertions --------------------------------------------------------------


def _assertion_expr(stmt):
    """The expression compared for duplicates, if ``stmt`` is a plain
    assert or a call to a built-in unittest assertion."""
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


def _is_pure(expr, assertion_call=None):
    for node in ast.walk(expr):
        if isinstance(node, (ast.Await, ast.Yield, ast.YieldFrom)):
            return False
        if isinstance(node, ast.NamedExpr):
            return False
        if isinstance(node, ast.Call) and node is not assertion_call:
            if _call_name(node) not in PURE_CALLS:
                return False
    return True


def _reads(expr):
    return {n.id for n in ast.walk(expr) if isinstance(n, ast.Name)}


def _stored(stmt):
    """Names (re)bound by ``stmt``."""
    out = set()
    for node in ast.walk(stmt):
        if isinstance(node, ast.Name) and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            out.add(node.id)
    return out


def _resets(stmt):
    """Whether ``stmt`` may change state any assertion observes: it calls
    non-assertion code, awaits or yields, or mutates an object (an
    attribute or item store can reach the asserted value by aliasing,
    as in "changing the config does not change the client" tests)."""
    for node in ast.walk(stmt):
        if isinstance(node, (ast.Await, ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            return True
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name in PURE_CALLS or name in _MOCK_ASSERTS:
                continue
            if name in UNITTEST_ASSERTS and isinstance(
                node.func, ast.Attribute
            ):
                continue
            return True
    return False


@register
class TestNoDuplicateStatements(AstRule):
    id = 'test-no-duplicate-statements'
    title = 'No re-patching an active target or repeating an assertion'
    rationale = (
        'Reviewers flagged a test that patched '
        "awscli.telemetry._CACHE_DIR inside an active patch of the same "
        'target ("Why are we patching this twice?", PR 10013) and an '
        "assertEqual(... 'CopyObject') repeated a few lines later (\"this "
        'is already asserted on line 565", PR 10175). Patches: a with or '
        'decorator patching a target that is already active; sequential '
        'with-blocks are fine. Assertions: an assert or built-in '
        'unittest assertion identical to an earlier one in the same '
        'block, with only pure builtins in it and nothing in between that '
        'calls non-assertion code, mutates an object or rebinds a name it '
        'reads. Property-'
        'caching tests that repeat on purpose need a suppression.'
    )
    evidence_prs = (10013, 10175)
    scope = ('tests/**/test_*.py',)
    exclude = ('tests/lint/**',)
    fix = 'delete the duplicate'

    def check(self, ctx):
        for func, classes in self._test_functions(ctx.tree):
            active = {}
            for cls in classes:
                yield from self._decorators(ctx, cls, active)
            yield from self._decorators(ctx, func, active)
            yield from self._withs(ctx, func.body, active)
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

    # (a) patches ---------------------------------------------------------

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
            for field in _BLOCK_FIELDS:
                block = getattr(stmt, field, None)
                if not isinstance(block, list):
                    continue
                for child in block:
                    if isinstance(child, ast.stmt):
                        yield from self._withs(ctx, [child], active)
                    else:  # ExceptHandler, match_case
                        yield from self._withs(
                            ctx, getattr(child, 'body', []), active
                        )

    @staticmethod
    def _dup_patch(ctx, node, key, first_line):
        return ctx.violation(
            node,
            f'patches {_shown(key)} while the patch from line {first_line} '
            'is still active',
            fix='remove the inner patch, or end the outer one first',
        )

    # (b) assertions ------------------------------------------------------

    def _assertions(self, ctx, func):
        todo = [func.body]
        while todo:
            block = todo.pop()
            yield from self._block(ctx, block)
            for stmt in block:
                if isinstance(stmt, FUNCTION_NODES + (ast.ClassDef,)):
                    continue
                for field in _BLOCK_FIELDS:
                    sub = getattr(stmt, field, None)
                    if not isinstance(sub, list):
                        continue
                    stmts = [s for s in sub if isinstance(s, ast.stmt)]
                    if stmts:
                        todo.append(stmts)
                    for child in sub:
                        if not isinstance(child, ast.stmt):
                            body = getattr(child, 'body', None)
                            if body:
                                todo.append(body)

    def _block(self, ctx, block):
        seen = {}  # dump -> (line, reads)
        for stmt in block:
            expr = _assertion_expr(stmt)
            call = expr if isinstance(expr, ast.Call) else None
            if expr is not None and _is_pure(expr, call):
                key = ast.dump(expr)
                if key in seen:
                    yield ctx.violation(
                        stmt,
                        'repeats the assertion on line '
                        f'{seen[key][0]} with nothing in between that '
                        'could change its outcome',
                    )
                else:
                    seen[key] = (stmt.lineno, _reads(expr))
                continue
            if _resets(stmt):
                seen.clear()
                continue
            stored = _stored(stmt)
            if stored:
                for key in [k for k, (_, r) in seen.items() if r & stored]:
                    del seen[key]
