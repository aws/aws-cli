# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import ancestors, parent_map
from lint.core import AstRule, register

_EXIT_CALLS = {'sys.exit', 'exit', 'quit', 'os._exit'}


def _dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f'{inner}.{node.attr}' if inner else None
    return None


def _is_main_guard(node):
    if not isinstance(node, ast.If):
        return False
    test = node.test
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == '__name__'
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == '__main__'
    )


def _raises_system_exit(node):
    exc = node.exc
    if isinstance(exc, ast.Call):
        exc = exc.func
    return _dotted(exc) in ('SystemExit', 'builtins.SystemExit')


@register
class NoSysExitInCustomizations(AstRule):
    id = 'no-sys-exit-in-customizations'
    title = (
        'Customizations do not call sys.exit/exit/os._exit or raise '
        'SystemExit'
    )
    rationale = (
        'SystemExit skips the clidriver exception handlers, telemetry and '
        'the history flush, and GeneralExceptionHandler has a latent rc-0 '
        'fall-through for it (critique section 35). Commands return an '
        'int rc or raise an awscli error; amplifygen3/local/_output.py '
        'already routes its exit code through the command envelope for '
        'this reason, following the return-code conventions of PR 4890. '
        'The tree is clean, so this is a regression guard.'
    )
    evidence_prs = (4890,)
    scope = ('awscli/customizations/**/*.py',)
    diff_only = False
    fix = 'return a non-zero rc from _run_main, or raise an awscli error'

    def check(self, ctx):
        parents = parent_map(ctx.tree)
        for node in ast.walk(ctx.tree):
            if isinstance(node, ast.Call):
                name = _dotted(node.func)
                if name not in _EXIT_CALLS:
                    continue
                message = f'`{name}()` in a customization'
            elif isinstance(node, ast.Raise) and node.exc is not None:
                if not _raises_system_exit(node):
                    continue
                message = '`raise SystemExit` in a customization'
            else:
                continue
            if any(_is_main_guard(a) for a in ancestors(node, parents)):
                continue
            yield ctx.violation(node, message)
