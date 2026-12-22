# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import TRY_NODES, ancestors, parent_map
from lint.core import AstRule, register

_SOFT_HANDLERS = frozenset(
    ('OSError', 'IOError', 'EnvironmentError', 'PermissionError', 'Exception')
)
_OPEN_FUNCS = frozenset(('open', 'compat_open'))
_WRITE_MODE_CHARS = frozenset('wax+')


def _handler_names(handler):
    if handler.type is None:
        return None  # bare except
    types = (
        handler.type.elts
        if isinstance(handler.type, ast.Tuple)
        else [handler.type]
    )
    out = set()
    for t in types:
        if isinstance(t, ast.Attribute):
            out.add(t.attr)
        elif isinstance(t, ast.Name):
            out.add(t.id)
    return out


def _fails_soft(try_node):
    for handler in try_node.handlers:
        names = _handler_names(handler)
        if names is None or names & _SOFT_HANDLERS:
            return True
    return False


def _write_mode(call):
    mode = call.args[1] if len(call.args) >= 2 else None
    for kw in call.keywords:
        if kw.arg == 'mode':
            mode = kw.value
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return bool(set(mode.value) & _WRITE_MODE_CHARS)
    return False


def _describe_write(call):
    """A short name for a filesystem-writing call, or None."""
    func = call.func
    if isinstance(func, ast.Attribute):
        owner = func.value
        if func.attr in ('makedirs', 'mkdir') and (
            isinstance(owner, ast.Name) and owner.id == 'os'
        ):
            return f'os.{func.attr}'
        if func.attr == 'mkdir':
            return '.mkdir()'
        if (
            func.attr == 'open'
            and isinstance(owner, ast.Name)
            and owner.id in ('io', 'codecs')
            and _write_mode(call)
        ):
            return f'{owner.id}.open(..., write mode)'
    elif isinstance(func, ast.Name):
        if func.id in ('makedirs', 'mkdir'):
            return func.id
        if func.id in _OPEN_FUNCS and _write_mode(call):
            return f'{func.id}(..., write mode)'
    return None


@register
class OptionalFeatureFsWritesFailSoft(AstRule):
    id = 'optional-feature-fs-writes-fail-soft'
    title = (
        'Filesystem writes in optional side features sit inside '
        'try/except OSError'
    )
    rationale = (
        'CLI history, the telemetry session DB and autoprompt history are '
        'side features: if their path cannot be written the user\'s '
        'command must still run. With cli_history=enabled and '
        'AWS_CLI_HISTORY_FILE under an unwritable directory, '
        '`aws configure get region` exits 255 because '
        'attach_history_handler calls os.makedirs outside its try '
        '(critique section 35). PRs 10013 and 10039 reverted history/cache '
        'permission changes that broke users the same way. Methods are '
        'exempt: their constructors run under the caller\'s try. '
        'Diff-only because the one legacy hit is shipped code that this '
        'linter must not change.'
    )
    evidence_prs = (10013, 10039)
    scope = (
        'awscli/customizations/history/**/*.py',
        'awscli/autoprompt/history.py',
        'awscli/telemetry.py',
    )
    fix = (
        'move the write into the try that already handles the feature '
        'failing, and log at debug instead of failing the command'
    )

    def check(self, ctx):
        parents = None
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.Call):
                continue
            what = _describe_write(node)
            if what is None:
                continue
            if parents is None:
                parents = parent_map(ctx.tree)
            if self._guarded_or_method(node, parents):
                continue
            yield ctx.violation(
                node,
                f'{what} in an optional feature is not inside '
                'try/except OSError',
            )

    @staticmethod
    def _guarded_or_method(node, parents):
        child = node
        for anc in ancestors(node, parents):
            if isinstance(anc, ast.ClassDef):
                return True
            if (
                isinstance(anc, TRY_NODES)
                and child in anc.body
                and _fails_soft(anc)
            ):
                return True
            child = anc
        return False
