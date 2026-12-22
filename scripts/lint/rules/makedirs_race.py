# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.astutil import FUNCTION_NODES, TRY_NODES, ancestors, parent_map
from lint.core import AstRule, register

_CHECK_RE = re.compile(r'\bnot\s+(?:os\.)?(?:path\.)?(?:isdir|exists)\(')
_RACE_HANDLERS = frozenset(
    ('FileExistsError', 'OSError', 'IOError', 'EnvironmentError', 'Exception')
)


def _is_makedirs(call):
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr == 'makedirs' and (
            isinstance(func.value, ast.Name) and func.value.id == 'os'
        )
    return isinstance(func, ast.Name) and func.id == 'makedirs'


def _exist_ok(call):
    for kw in call.keywords:
        if kw.arg == 'exist_ok':
            return not (
                isinstance(kw.value, ast.Constant) and kw.value.value is False
            )
        if kw.arg is None:
            return True  # **kwargs: cannot tell
    return len(call.args) >= 3


def _handles_race(try_node):
    for handler in try_node.handlers:
        if handler.type is None:
            return True
        types = (
            handler.type.elts
            if isinstance(handler.type, ast.Tuple)
            else [handler.type]
        )
        for t in types:
            name = t.attr if isinstance(t, ast.Attribute) else None
            if isinstance(t, ast.Name):
                name = t.id
            if name in _RACE_HANDLERS:
                return True
    return False


@register
class MakedirsNoCheckThenCreate(AstRule):
    id = 'makedirs-no-check-then-create'
    title = 'Do not guard os.makedirs with an isdir/exists check'
    rationale = (
        '`if not os.path.isdir(d): os.makedirs(d)` is a check-then-create '
        'race: two aws processes started together both see the directory '
        'missing and the second fails with [Errno 17] File exists. PR '
        '10789 (changelog 2.38.4, credentials) fixed exactly this in '
        'JSONFileCache with exist_ok=True; the idiom remains in 8 other '
        'places. Diff-only because those legacy hits are in shipped code '
        'this change does not touch.'
    )
    evidence_prs = (10789,)
    scope = ('awscli/**/*.py',)
    exclude = (
        'awscli/botocore/data/**',
        'awscli/examples/**',
        'awscli/testutils.py',
    )
    fix = 'drop the check and call os.makedirs(d, exist_ok=True)'

    def check(self, ctx):
        parents = None
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.Call) or not _is_makedirs(node):
                continue
            if _exist_ok(node):
                continue
            if parents is None:
                parents = parent_map(ctx.tree)
            guard = self._guard(node, parents)
            if guard is None:
                continue
            yield ctx.violation(
                node,
                'os.makedirs guarded by `'
                + ast.unparse(guard.test)
                + '` races with concurrent processes',
            )

    @staticmethod
    def _guard(node, parents):
        guard = None
        child = node
        for anc in ancestors(node, parents):
            if isinstance(anc, FUNCTION_NODES + (ast.ClassDef,)):
                break
            if isinstance(anc, TRY_NODES) and child in anc.body:
                if _handles_race(anc):
                    return None
            if guard is None and isinstance(anc, ast.If):
                if child not in anc.body or not _CHECK_RE.search(
                    ast.unparse(anc.test)
                ):
                    # The nearest If does not test for the directory.
                    return None
                guard = anc
            child = anc
        return guard
