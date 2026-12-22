# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import stat

from lint.astutil import (
    TRY_NODES,
    ancestors,
    is_platform_test,
    parent_map,
)
from lint.core import AstRule, register

_OWNER_ONLY_MODES = {0o600, 0o700}
_TOLERATED = {'OSError', 'PermissionError', 'Exception', 'BaseException'}
_CHMOD_FUNCS = {'os.chmod', 'os.fchmod', 'os.lchmod'}


def _dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f'{inner}.{node.attr}' if inner else None
    return None


def _mode_value(node):
    """Evaluate a mode literal: 0o600, stat.S_IRUSR | stat.S_IWUSR, ..."""
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return node.value
    if isinstance(node, ast.Attribute) and _dotted(node.value) == 'stat':
        value = getattr(stat, node.attr, None)
        return value if isinstance(value, int) else None
    if isinstance(node, ast.Name) and node.id.startswith('S_I'):
        value = getattr(stat, node.id, None)
        return value if isinstance(value, int) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left, right = _mode_value(node.left), _mode_value(node.right)
        if left is not None and right is not None:
            return left | right
    return None


def _chmod_parts(call):
    """(path_expr, mode_expr) for a chmod-like call, else None."""
    func = call.func
    name = _dotted(func)
    mode = next((k.value for k in call.keywords if k.arg == 'mode'), None)
    if name in _CHMOD_FUNCS:
        path = call.args[0] if call.args else None
        if mode is None and len(call.args) >= 2:
            mode = call.args[1]
        return path, mode
    if isinstance(func, ast.Attribute) and func.attr == 'chmod':
        # Path.chmod(mode)
        if mode is None and call.args:
            mode = call.args[0]
        return func.value, mode
    return None


def _handler_names(handler):
    if handler.type is None:
        return {'BaseException'}
    types = (
        handler.type.elts
        if isinstance(handler.type, ast.Tuple)
        else [handler.type]
    )
    return {(_dotted(t) or '').split('.')[-1] for t in types}


def _in_tolerant_try(node, parents):
    child = node
    for anc in ancestors(node, parents):
        if isinstance(anc, TRY_NODES) and child in anc.body:
            if any(_handler_names(h) & _TOLERATED for h in anc.handlers):
                return True
        child = anc
    return False


def _compares_owner(expr):
    text = ast.unparse(expr)
    return 'st_uid' in text and 'getuid' in text


def _platform_branch(node, parents):
    for anc in ancestors(node, parents):
        if isinstance(anc, ast.If) and (
            is_platform_test(anc.test) or _compares_owner(anc.test)
        ):
            return anc
    return None


@register
class SensitiveFilePermissions(AstRule):
    id = 'sensitive-file-permissions'
    title = (
        'Owner-only chmod is wrapped in try/except OSError and never '
        'branched on the platform'
    )
    rationale = (
        'Reviewers of the file-permission hardening PRs asked for one '
        'shape. PR 10013: "do we need to branch for Windows? ... I\'d '
        'rather have simpler code" (chmod is a no-op there) and "Can we '
        'try-except an OSError from the chmod call? ... log a debug '
        'message and continue rather than start failing", which also '
        'covers files owned by another user (no st_uid == getuid() '
        'check). Only owner-only modes (0o600/0o700) must tolerate '
        'failure; functional modes such as 0o400 for ssh keys must fail '
        'loudly. chmod of user-supplied output paths (the PR 10215 '
        '/dev/null revert) is the user-output-path-no-mode-change rule.'
    )
    evidence_prs = (10013, 10850, 10192, 10194, 10205, 10197)
    scope = (
        'awscli/customizations/**/*.py',
        'awscli/autoprompt/history.py',
        'awscli/telemetry.py',
    )
    diff_only = True
    diff_scope = 'lines'
    fix = (
        "try: os.chmod(path, 0o600) except OSError as e: "
        "LOG.debug('chmod failed: %s', e)"
    )

    def check(self, ctx):
        parents = parent_map(ctx.tree)
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.Call):
                continue
            parts = _chmod_parts(node)
            if parts is None:
                continue
            _, mode_expr = parts
            mode = _mode_value(mode_expr) if mode_expr is not None else None
            branch = _platform_branch(node, parents)
            if branch is not None:
                yield ctx.violation(
                    node,
                    'chmod is guarded by a platform or owner check '
                    f'(`{ast.unparse(branch.test)}`); call it '
                    'unconditionally and tolerate OSError',
                    fix='drop the if; wrap chmod in try/except OSError',
                )
            elif mode in _OWNER_ONLY_MODES and not _in_tolerant_try(
                node, parents
            ):
                yield ctx.violation(
                    node,
                    f'owner-only chmod ({oct(mode)}) is not inside '
                    'try/except OSError; a file owned by another user or '
                    'an unsupported filesystem makes the command fail',
                )
