# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.astutil import FUNCTION_NODES, parent_map
from lint.core import FileRule, register

BOOLEAN_WORDS = frozenset(
    ('1', '0', 'true', 'false', 'yes', 'no', 'on', 'off')
)
# Truthy spellings other than "true"; the convention accepts only that.
_NON_TRUE_TRUTHY = frozenset(('1', 'yes', 'y', 'on'))
_STRING_METHODS = frozenset(('lower', 'upper', 'strip', 'casefold'))
_COMPARE_OPS = (ast.Eq, ast.NotEq, ast.In, ast.NotIn)

# A shell case arm such as `    1 | true | TRUE | yes)`.
_CASE_ARM_RE = re.compile(r'^\s*\(?\s*([^()#;]+?)\s*\)')
# A PowerShell comparison against a non-"true" truthy literal.
_PS_COMPARE_RE = re.compile(
    r'-(?:[ic]?eq|[ic]?in|[ic]?contains)\s+(?:@\(\s*)?'
    r'[\'"](?:1|yes|y|on)[\'"]',
    re.I,
)


def _env_read(node):
    """The env-var-name expression if ``node`` reads the environment:
    os.environ.get(N, ...), os.getenv(N), environ.get(N), os.environ[N],
    optionally followed by .lower()/.strip()/.upper()."""
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _STRING_METHODS
    ):
        node = node.func.value
    if isinstance(node, ast.Subscript) and _is_environ(node.value):
        return node.slice
    if not isinstance(node, ast.Call) or not node.args:
        return None
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr == 'get' and _is_environ(func.value):
            return node.args[0]
        if func.attr == 'getenv':
            return node.args[0]
    elif isinstance(func, ast.Name) and func.id == 'getenv':
        return node.args[0]
    return None


def _is_environ(node):
    if isinstance(node, ast.Attribute):
        return node.attr == 'environ'
    return isinstance(node, ast.Name) and node.id == 'environ'


def _strip_methods(node):
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _STRING_METHODS
    ):
        node = node.func.value
    return node


def _boolean_literals(node):
    """The str values if ``node`` is a str constant or a tuple/list/set of
    them, all spelled like booleans; otherwise None."""
    elts = [node]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        elts = node.elts
    values = []
    for elt in elts:
        if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
            return None
        if elt.value.strip().lower() not in BOOLEAN_WORDS:
            return None
        values.append(elt.value)
    return values or None


@register
class BooleanEnvUsesEnsureBoolean(FileRule):
    id = 'boolean-env-uses-ensure-boolean'
    title = (
        'Parse boolean AWS_* env values with ensure_boolean, not ad-hoc '
        'string sets'
    )
    rationale = (
        'The CLI convention for boolean environment variables is to accept '
        '"true", case-insensitively, through '
        'awscli.botocore.utils.ensure_boolean. In PR 10672 the reviewer '
        'rejected `case ... in 1 | true | TRUE | yes | YES)` in '
        'scripts/install-v2/install.sh and the same in the PowerShell '
        'installer. Only AWS_* variables are checked, so external '
        'conventions such as PYTHONUTF8 or CI=true are exempt.'
    )
    evidence_prs = (10672,)
    scope = (
        'awscli/**/*.py',
        'scripts/install-v2/*.sh',
        'scripts/install-v2/*.ps1',
    )
    exclude = ('awscli/botocore/data/**',)
    fix = (
        "use ensure_boolean(os.environ.get('AWS_...', 'false')); in shell, "
        'lower-case the value and accept only `true`'
    )

    def check(self, ctx):
        if ctx.path.endswith('.py'):
            yield from self._check_python(ctx)
        elif ctx.path.endswith('.sh'):
            yield from self._check_shell(ctx)
        elif ctx.path.endswith('.ps1'):
            yield from self._check_powershell(ctx)

    # Python -------------------------------------------------------------

    def _check_python(self, ctx):
        tree = ctx.tree
        constants = {}
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.Assign)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        constants[target.id] = stmt.value.value
        parents = parent_map(tree)
        aliases = self._env_aliases(tree, parents)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare) or len(node.ops) != 1:
                continue
            if not isinstance(node.ops[0], _COMPARE_OPS):
                continue
            sides = [(node.left, node.comparators[0])]
            if isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
                sides.append((node.comparators[0], node.left))
            for subject, literal in sides:
                values = _boolean_literals(literal)
                if values is None:
                    continue
                name = self._env_name(subject, node, parents, aliases)
                if name is None:
                    continue
                if isinstance(name, ast.Constant):
                    var = name.value
                elif isinstance(name, ast.Name):
                    var = constants.get(name.id)
                else:
                    var = None
                if not (isinstance(var, str) and var.startswith('AWS_')):
                    continue
                shown = ', '.join(repr(v) for v in values)
                yield ctx.violation(
                    node,
                    f'{var} is compared with {shown} instead of being '
                    'parsed with ensure_boolean',
                )
                break

    @staticmethod
    def _env_aliases(tree, parents):
        """{(scope node, name): env-name expr} for `x = os.environ.get(N)`."""
        out = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            target = node.targets[0]
            if not isinstance(target, ast.Name):
                continue
            env = _env_read(node.value)
            if env is not None:
                out[(_scope_of(node, parents), target.id)] = env
        return out

    @staticmethod
    def _env_name(subject, compare, parents, aliases):
        env = _env_read(subject)
        if env is not None:
            return env
        base = _strip_methods(subject)
        if isinstance(base, ast.Name):
            return aliases.get((_scope_of(compare, parents), base.id))
        return None

    # Shell and PowerShell ------------------------------------------------

    def _check_shell(self, ctx):
        for lineno, line in enumerate(ctx.lines, 1):
            m = _CASE_ARM_RE.match(line)
            if not m:
                continue
            alts = [a.strip().strip('\'"') for a in m.group(1).split('|')]
            if len(alts) < 2:
                continue
            lowered = {a.lower() for a in alts}
            if not lowered <= BOOLEAN_WORDS | _NON_TRUE_TRUTHY:
                continue
            extra = sorted(lowered & _NON_TRUE_TRUTHY)
            if not extra:
                continue
            yield ctx.violation(
                lineno,
                f'boolean case arm `{m.group(1).strip()}` accepts '
                f'{", ".join(extra)}; the convention is `true`, '
                'case-insensitively',
                col=m.start(1) + 1,
            )

    def _check_powershell(self, ctx):
        for lineno, line in enumerate(ctx.lines, 1):
            code = line.split('#', 1)[0]
            m = _PS_COMPARE_RE.search(code)
            if m:
                yield ctx.violation(
                    lineno,
                    f'boolean comparison `{m.group(0)}`; the convention '
                    "is `-ieq 'true'`",
                    col=m.start() + 1,
                )


def _scope_of(node, parents):
    while node in parents:
        node = parents[node]
        if isinstance(node, FUNCTION_NODES):
            return node
    return None
