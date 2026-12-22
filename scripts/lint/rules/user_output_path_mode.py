# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import FUNCTION_NODES, parent_map
from lint.core import AstRule, register
from lint.rules._shared_ast import (
    dotted_name,
    enclosing,
    enclosing_class,
    is_argument_class,
    qualname,
)

CHMOD_CALLS = frozenset(('os.chmod', 'os.fchmod', 'os.lchmod'))
USER_PATH_ATTRS = frozenset(
    ('value', '_value', '_output_file', '_outfile', 'output_file')
)
REGULAR_FILE_GUARDS = ('os.path.isfile', 'stat.S_ISREG', 'S_ISREG')


def _user_path(arg):
    """'self' or 'parsed_args' when ``arg`` names a user-supplied output
    path, else None."""
    if not (
        isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name)
    ):
        return None
    if arg.value.id == 'parsed_args':
        return 'parsed_args'
    if arg.value.id == 'self' and arg.attr in USER_PATH_ATTRS:
        return 'self'
    return None


def _has_regular_file_guard(func):
    for node in ast.walk(func):
        if isinstance(node, ast.Call):
            name = dotted_name(node.func)
            if name in REGULAR_FILE_GUARDS or (
                name and name.endswith('.S_ISREG')
            ):
                return True
    return False


def _sets_mode(call, name):
    if name in CHMOD_CALLS:
        return True
    # os.open(path, flags, mode)
    return len(call.args) >= 3 or any(kw.arg == 'mode' for kw in call.keywords)


@register
class UserOutputPathNoModeChange(AstRule):
    id = 'user-output-path-no-mode-change'
    title = (
        'Do not chmod, or os.open with a mode, a user-supplied output path '
        'unless it is a regular file'
    )
    rationale = (
        'Output-file arguments accept /dev/null, /dev/stdout, FIFOs and '
        'existing shared files. PR 10196 added `os.open(self._output_file, '
        '..., 0o600)` plus `os.chmod(self._output_file, 0o600)` to '
        'streamingoutputarg.py and s3events.py; `lambda invoke ... '
        "/dev/null` as root then changed /dev/null's mode and the change "
        'was reverted (PR 10215). Diff-only (new-vs-base): the surviving '
        'unconditional `os.chmod(self.value, self.perm)` in '
        'customizations/arguments.py is a known CLI bug kept as a failing '
        'test.'
    )
    evidence_prs = (10196, 10215)
    scope = ('awscli/customizations/**/*.py', 'awscli/arguments.py')
    diff_only = True
    diff_scope = 'new-vs-base'
    fix = (
        'only change the mode when os.path.isfile(path) (or stat.S_ISREG) '
        'and the file was just created; ignore OSError'
    )

    def check(self, ctx):
        tree = ctx.tree
        parents = parent_map(tree)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and node.args):
                continue
            name = dotted_name(node.func)
            if name not in CHMOD_CALLS and name != 'os.open':
                continue
            if not _sets_mode(node, name):
                continue
            owner = _user_path(node.args[0])
            if owner is None:
                continue
            if owner == 'self' and not is_argument_class(
                enclosing_class(node, parents)
            ):
                continue
            func = enclosing(node, parents, FUNCTION_NODES)
            if func is not None and _has_regular_file_guard(func):
                continue
            path = ast.unparse(node.args[0])
            yield ctx.violation(
                node,
                f'`{name}` sets the mode of user-supplied output path '
                f'`{path}` without a regular-file check',
                key=f'{qualname(node, parents)}:{name}:{path}',
            )
