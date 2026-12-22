# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.astutil import FUNCTION_NODES
from lint.core import AstRule, register

_LOOKUP_METHODS = {'pop', 'get', 'setdefault'}
_LAUNCHERS = {
    'subprocess.run',
    'subprocess.call',
    'subprocess.check_call',
    'subprocess.check_output',
    'subprocess.Popen',
    'asyncio.create_subprocess_exec',
}
_POWERSHELL_RE = re.compile(r'(?i)\b(powershell|pwsh)(\.exe)?\b')
_POWERSHELL_VAR_RE = re.compile(r'(?i)(powershell|pwsh|^ps_exe$)')
_PSMODULEPATH = 'PSMODULEPATH'
_SET_PSMODULEPATH_RE = re.compile(r'(?i)\bset\s+PSModulePath=')


def _dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f'{inner}.{node.attr}' if inner else None
    return None


def _is_os_environ(node):
    return _dotted(node) == 'os.environ'


def _is_environ_copy(value):
    """os.environ.copy(), dict(os.environ) or {**os.environ}: plain dicts
    whose keys Windows has already upper-cased.  (os.environ itself is
    case-insensitive on Windows, so an alias of it is fine.)"""
    if isinstance(value, ast.Call):
        if (
            isinstance(value.func, ast.Attribute)
            and value.func.attr == 'copy'
            and _is_os_environ(value.func.value)
        ):
            return True
        if (
            isinstance(value.func, ast.Name)
            and value.func.id == 'dict'
            and value.args
            and _is_os_environ(value.args[0])
        ):
            return True
    if isinstance(value, ast.Dict):
        return any(
            k is None and _is_os_environ(v)
            for k, v in zip(value.keys, value.values)
        )
    return False


def _scopes(tree):
    yield tree
    for node in ast.walk(tree):
        if isinstance(node, FUNCTION_NODES):
            yield node


def _scope_walk(scope):
    """Nodes of ``scope`` without descending into nested functions."""
    todo = list(ast.iter_child_nodes(scope))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, (*FUNCTION_NODES, ast.Lambda)):
            todo.extend(ast.iter_child_nodes(node))


def _mixed_case_key(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        if node.value != node.value.upper():
            return node.value
    return None


def _env_copies(scope):
    names = set()
    for node in _scope_walk(scope):
        if isinstance(node, ast.Assign) and _is_environ_copy(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return names


def _filters_psmodulepath(scope):
    for node in ast.walk(scope):
        if isinstance(node, ast.Compare):
            parts = [node.left, *node.comparators]
            has_upper = any(
                isinstance(p, ast.Call)
                and isinstance(p.func, ast.Attribute)
                and p.func.attr in ('upper', 'casefold', 'lower')
                for p in parts
            )
            has_key = any(
                isinstance(p, ast.Constant)
                and isinstance(p.value, str)
                and p.value.upper() == _PSMODULEPATH
                for p in parts
            )
            if has_upper and has_key:
                return True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _SET_PSMODULEPATH_RE.search(node.value):
                return True
        elif isinstance(node, ast.Call):
            name = _dotted(node.func) or ''
            if 'psmodulepath' in name.lower():
                return True
    return False


def _launches_powershell(call, assigned):
    if not call.args:
        return False
    cmd = call.args[0]
    elements = cmd.elts if isinstance(cmd, (ast.List, ast.Tuple)) else [cmd]
    if not elements:
        return False
    first = elements[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return bool(_POWERSHELL_RE.search(first.value))
    name = _dotted(first) or ''
    if _POWERSHELL_VAR_RE.search(name.split('.')[-1]):
        return True
    for value in assigned.get(name, ()):
        if isinstance(value, ast.Call):
            callee = _dotted(value.func) or ''
            if 'powershell' in callee.lower():
                return True
        if isinstance(value, ast.BoolOp):
            text = ast.unparse(value)
            if 'powershell' in text.lower():
                return True
    return False


@register
class PowershellEnvDropPsmodulepathCaseInsensitive(AstRule):
    id = 'powershell-env-drop-psmodulepath-case-insensitive'
    title = (
        'Copied environments are keyed case-insensitively, and child '
        'PowerShell processes drop PSModulePath'
    )
    rationale = (
        'Inheriting PSModulePath breaks module resolution across PS5/PS7 '
        '(PR 10672, issue 10532). The first fix, '
        "`env = os.environ.copy(); env.pop('PSModulePath', None)`, was a "
        'no-op on Windows because os.environ.copy() returns a plain dict '
        'with upper-cased keys (PR 10845). Any mixed-case lookup on such a '
        'copy silently misses on Windows. Setting a mixed-case key is '
        'harmless and is not flagged. os.environ itself is '
        'case-insensitive, so lookups on it (or an alias of it) are fine.'
    )
    evidence_prs = (10672, 10845)
    scope = ('awscli/**/*.py',)
    diff_only = False
    fix = (
        "filter case-insensitively: {k: v for k, v in os.environ.items() "
        "if k.upper() != 'PSMODULEPATH'}"
    )

    def check(self, ctx):
        for scope in _scopes(ctx.tree):
            copies = _env_copies(scope)
            if copies:
                yield from self._mixed_case_lookups(ctx, scope, copies)
            if isinstance(scope, FUNCTION_NODES):
                yield from self._powershell_launches(ctx, scope)

    def _mixed_case_lookups(self, ctx, scope, copies):
        for node in _scope_walk(scope):
            key = None
            target = None
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _LOOKUP_METHODS
                and node.args
            ):
                target = node.func.value
                key = _mixed_case_key(node.args[0])
            elif isinstance(node, ast.Subscript) and not isinstance(
                node.ctx, ast.Store
            ):
                target = node.value
                key = _mixed_case_key(node.slice)
            elif isinstance(node, ast.Compare) and len(node.ops) == 1:
                if isinstance(node.ops[0], (ast.In, ast.NotIn)):
                    target = node.comparators[0]
                    key = _mixed_case_key(node.left)
            if key is None or not isinstance(target, ast.Name):
                continue
            if target.id not in copies:
                continue
            yield ctx.violation(
                node,
                f'{key!r} looked up on `{target.id}`, a copy of os.environ; '
                'on Windows its keys are upper-case, so this never matches',
                fix=f"compare keys with k.upper() == {key.upper()!r}",
            )

    def _powershell_launches(self, ctx, func):
        assigned = {}
        for node in _scope_walk(func):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    name = _dotted(target)
                    if name:
                        assigned.setdefault(name, []).append(node.value)
        filtered = None
        for node in _scope_walk(func):
            if not isinstance(node, ast.Call):
                continue
            if _dotted(node.func) not in _LAUNCHERS:
                continue
            env = next(
                (k.value for k in node.keywords if k.arg == 'env'), None
            )
            if env is None or (
                isinstance(env, ast.Constant) and env.value is None
            ):
                continue
            if not _launches_powershell(node, assigned):
                continue
            if filtered is None:
                filtered = _filters_psmodulepath(func)
            if filtered:
                continue
            yield ctx.violation(
                node,
                f'PowerShell is launched with env={ast.unparse(env)} that '
                'still carries the inherited PSModulePath',
            )
