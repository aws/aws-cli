# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import enclosing_function, parent_map
from lint.core import AstRule, register

_LAUNCHERS = {
    'subprocess.run',
    'subprocess.call',
    'subprocess.check_call',
    'subprocess.check_output',
    'subprocess.Popen',
    'subprocess.getoutput',
    'subprocess.getstatusoutput',
    'shutil.which',
    'os.system',
    'os.popen',
    'os.startfile',
    'asyncio.create_subprocess_exec',
    'asyncio.create_subprocess_shell',
}
_SYSTEM_TOOLS = {
    'powershell',
    'powershell.exe',
    'pwsh',
    'pwsh.exe',
    'cmd',
    'cmd.exe',
    'ping',
    'ping.exe',
    'where',
    'where.exe',
    'reg',
    'reg.exe',
    'icacls',
    'icacls.exe',
    'certutil',
    'certutil.exe',
    'schtasks',
    'schtasks.exe',
}


def _dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f'{inner}.{node.attr}' if inner else None
    return None


def _program(call):
    if not call.args:
        return None
    first = call.args[0]
    if isinstance(first, (ast.List, ast.Tuple)):
        if not first.elts:
            return None
        first = first.elts[0]
    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
        return None  # a resolved path (Name, Call, ...) is fine
    words = first.value.split()
    if not words:
        return None
    program = words[0].strip('"\'').lower()
    return program if program in _SYSTEM_TOOLS else None


@register
class WindowsSystemExecutablesAbsolute(AstRule):
    id = 'windows-system-executables-absolute'
    title = (
        'Launch Windows system tools (powershell, cmd, ping, ...) by '
        'absolute path, not bare name'
    )
    rationale = (
        'On Windows, CreateProcess and shutil.which search the current '
        'directory before PATH, so a bare "powershell.exe" can run a '
        'binary planted in the working directory. PR 10801 fixed this in '
        '`aws update` by resolving PowerShell, cmd.exe and ping.exe through '
        'GetSystemDirectoryW. codedeploy/systems.py still launches '
        'powershell.exe by name (4 sites); they are known bugs, so the rule '
        'reports only launches a change adds (new-vs-base) and lists the '
        'existing ones under --all.'
    )
    evidence_prs = (10801,)
    scope = ('awscli/**/*.py',)
    exclude = ('awscli/botocore/data/**', 'awscli/examples/**')
    diff_only = True
    diff_scope = 'new-vs-base'
    fix = (
        'resolve the tool under the system directory (GetSystemDirectoryW) '
        'and pass the absolute path'
    )

    def check(self, ctx):
        parents = parent_map(ctx.tree)
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.Call):
                continue
            launcher = _dotted(node.func)
            if launcher not in _LAUNCHERS:
                continue
            program = _program(node)
            if program is None:
                continue
            func = enclosing_function(node, parents)
            where = func.name if func is not None else '<module>'
            yield ctx.violation(
                node,
                f'`{launcher}` runs {program!r} by bare name; on Windows '
                'that can resolve to a file in the current directory',
                key=f'{where}:{launcher}:{program}',
            )
