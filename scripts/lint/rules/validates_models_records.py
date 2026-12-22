# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import FUNCTION_NODES, ancestors, parent_map
from lint.core import AstRule, register

MARK = 'validates_models'
FIXTURE = 'record_property'
_REPEATING = (
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.Lambda,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
)
_EXITS = (ast.Raise, ast.Return, ast.Break)


def _mentions_mark(nodes):
    for node in nodes:
        try:
            if MARK in ast.unparse(node):
                return True
        except Exception:
            continue
    return False


def _module_marked(tree):
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == 'pytestmark'
            for t in stmt.targets
        ):
            if _mentions_mark([stmt.value]):
                return True
    return False


def _statement_of(node, parents):
    while node in parents and not isinstance(node, ast.stmt):
        node = parents[node]
    return node


def _single_shot(call, parents):
    """The call's statement is directly followed by raise/return/break,
    so the enclosing loop records at most once."""
    stmt = _statement_of(call, parents)
    owner = parents.get(stmt)
    if owner is None:
        return False
    for field in ('body', 'orelse', 'finalbody'):
        block = getattr(owner, field, None)
        if isinstance(block, list) and stmt in block:
            i = block.index(stmt)
            rest = block[i + 1 :]
            return bool(rest) and isinstance(rest[0], _EXITS)
    return False


def _repeating_ancestor(node, parents, stop):
    for anc in ancestors(node, parents):
        if anc is stop:
            return None
        if isinstance(anc, _REPEATING):
            return anc
    return None


def _describe(loop):
    if isinstance(loop, (ast.For, ast.AsyncFor)):
        return 'a for loop'
    if isinstance(loop, ast.While):
        return 'a while loop'
    if isinstance(loop, ast.Lambda):
        return 'a lambda'
    if isinstance(loop, FUNCTION_NODES):
        return f'nested function {loop.name}'
    return 'a comprehension'


def _is_call_to(node, name):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
    )


@register
class ValidatesModelsOneRecordPerCase(AstRule):
    id = 'validates-models-one-record-per-case'
    title = (
        'validates_models tests call record_property once per key and '
        'never in a loop'
    )
    rationale = (
        'Internal build tooling parses the JUnitXML of validates_models '
        'tests, so each failure must map to one aws_service / '
        'aws_operation / shape. In PR 10679 the reviewer rejected '
        "record_property('aws_service', ...) inside a `for` over "
        'commands: "not potentially emit multiple of those in a loop" '
        '(PR 10118 explains the constraint). The conftest fixture '
        'validates_models_properties_are_unique only fails at run time '
        'and only when the loop runs twice for the current models. Also '
        'checked: record_property passed to a call inside a loop, and '
        'module helpers that receive it and record in a loop. A record '
        'directly followed by raise/return/break is single-shot.'
    )
    evidence_prs = (10679, 10118)
    scope = ('tests/functional/**/*.py',)
    diff_only = False
    fix = (
        'parametrize over the loop instead, so each case records its own '
        'properties once'
    )

    def check(self, ctx):
        tree = ctx.tree
        module_marked = _module_marked(tree)
        parents = parent_map(tree)
        helpers = {
            stmt.name: stmt
            for stmt in tree.body
            if isinstance(stmt, FUNCTION_NODES)
        }
        reported = set()
        for func in ast.walk(tree):
            if not isinstance(func, FUNCTION_NODES):
                continue
            if not func.name.startswith('test'):
                continue
            if not self._marked(func, parents, module_marked):
                continue
            for v in self._check_test(ctx, func, parents, helpers):
                if (v.line, v.col) not in reported:
                    reported.add((v.line, v.col))
                    yield v

    @staticmethod
    def _marked(func, parents, module_marked):
        if module_marked or _mentions_mark(func.decorator_list):
            return True
        for anc in ancestors(func, parents):
            if isinstance(anc, ast.ClassDef) and _mentions_mark(
                anc.decorator_list
            ):
                return True
        return False

    def _check_test(self, ctx, func, parents, helpers):
        seen = {}
        for node in ast.walk(func):
            if not isinstance(node, ast.Call):
                continue
            if _is_call_to(node, FIXTURE):
                loop = _repeating_ancestor(node, parents, func)
                if loop is not None:
                    if not _single_shot(node, parents):
                        yield ctx.violation(
                            node,
                            f'{FIXTURE} inside {_describe(loop)} of a '
                            f'{MARK} test',
                        )
                    continue
                key = node.args[0] if node.args else None
                if isinstance(key, ast.Constant):
                    if key.value in seen:
                        yield ctx.violation(
                            node,
                            f'{FIXTURE}({key.value!r}) is recorded twice '
                            f'(first on line {seen[key.value]})',
                        )
                    else:
                        seen[key.value] = node.lineno
                continue
            passed = self._passes_fixture(node)
            if passed is None:
                continue
            loop = _repeating_ancestor(node, parents, func)
            if loop is not None:
                yield ctx.violation(
                    node,
                    f'{FIXTURE} is passed to a call inside '
                    f'{_describe(loop)} of a {MARK} test',
                )
                continue
            helper = (
                helpers.get(node.func.id)
                if isinstance(node.func, ast.Name)
                else None
            )
            if helper is not None and helper is not func:
                param = self._param_for(helper, passed)
                if param:
                    yield from self._check_helper(ctx, helper, param, parents)

    @staticmethod
    def _passes_fixture(call):
        """('pos', index) or ('kw', name) where record_property is passed."""
        for i, arg in enumerate(call.args):
            if isinstance(arg, ast.Name) and arg.id == FIXTURE:
                return ('pos', i)
        for kw in call.keywords:
            if isinstance(kw.value, ast.Name) and kw.value.id == FIXTURE:
                return ('kw', kw.arg)
        return None

    @staticmethod
    def _param_for(helper, passed):
        kind, where = passed
        args = helper.args.posonlyargs + helper.args.args
        if kind == 'pos':
            return args[where].arg if where < len(args) else None
        names = {a.arg for a in args + helper.args.kwonlyargs}
        return where if where in names else None

    def _check_helper(self, ctx, helper, param, parents):
        for node in ast.walk(helper):
            if not _is_call_to(node, param):
                continue
            loop = _repeating_ancestor(node, parents, helper)
            if loop is not None and not _single_shot(node, parents):
                yield ctx.violation(
                    node,
                    f'{helper.name} records `{param}` inside '
                    f'{_describe(loop)} and is called from a {MARK} test',
                )
