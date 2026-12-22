# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import (
    FUNCTION_NODES,
    decorator_names,
    is_stub_body,
    names_loaded,
)
from lint.core import AstRule, register

# Parameters that are part of a calling convention (event handlers,
# command hooks, visitors, signal handlers) and routinely go unused.
EXEMPT_PARAMS = frozenset(
    {
        'parsed_args',
        'parsed_globals',
        'session',
        'event_name',
        'event',
        'node',
        'args',
        'kwargs',
        'params',
        'context',
        'model',
        'operation_name',
        'signum',
        'frame',
        'self',
        'cls',
    }
)
EXEMPT_DECORATORS = frozenset(
    {'override', 'abstractmethod', 'overload', 'fixture', 'register'}
)


def _uses_locals(func):
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ('locals', 'vars')
            and not node.args
        ):
            return True
    return False


@register
class UnusedFunctionParams(AstRule):
    id = 'unused-function-params'
    title = 'No unused function parameters (ARG001)'
    rationale = (
        'Reviewers keep asking to drop unused parameters (PR 10505 '
        '`stream=None` never read). ruff ARG001 cannot exempt the '
        'parameter names that event handlers and command hooks must '
        'accept, so this checks plain functions with those names exempt. '
        'Methods (ARG002) are not checked because interface overrides '
        'dominate. Unused loop variables and locals are ruff B007 and '
        'F841 (scripts/ci/run-ruff).'
    )
    evidence_prs = (10505, 9979)
    scope = ('awscli/**/*.py',)
    exclude = ('awscli/botocore/**', 'awscli/s3transfer/**')
    noqa_codes = ('ARG001',)
    fix = 'remove it, or rename it with a leading underscore'

    def check(self, ctx):
        yield from self._params(ctx, ctx.tree, in_class=False)

    def _params(self, ctx, node, in_class):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                yield from self._params(ctx, child, in_class=True)
            elif isinstance(child, FUNCTION_NODES):
                if not in_class:
                    yield from self._check_params(ctx, child)
                yield from self._params(ctx, child, in_class=False)
            else:
                yield from self._params(ctx, child, in_class=in_class)

    def _check_params(self, ctx, func):
        if decorator_names(func) & EXEMPT_DECORATORS:
            return
        if is_stub_body(func.body) or _uses_locals(func):
            return
        loaded = set()
        for stmt in func.body:
            loaded |= names_loaded(stmt)
        args = func.args
        params = [
            *getattr(args, 'posonlyargs', []),
            *args.args,
            *args.kwonlyargs,
        ]
        for a in params:
            name = a.arg
            if name in loaded or name in EXEMPT_PARAMS or name.startswith('_'):
                continue
            yield ctx.violation(
                a,
                f'ARG001 parameter `{name}` of `{func.name}` is never used',
                fix=f'remove it, or rename it `_{name}` if a caller '
                'requires the signature',
                key=f'ARG001:{func.name}:{name}',
            )
