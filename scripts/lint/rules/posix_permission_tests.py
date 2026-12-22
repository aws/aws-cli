# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import (
    FUNCTION_NODES,
    ancestors,
    is_platform_test,
    parent_map,
)
from lint.core import AstRule, register

_STAT_FUNCS = frozenset(('stat', 'lstat', 'fstat'))
_MODE_MIN, _MODE_MAX = 0o400, 0o777
_ASSERT_PAIRS = frozenset(('assertEqual', 'assertNotEqual', 'assertEquals'))
_SKIP_CALLS = frozenset(('skip', 'skipTest', 'SkipTest'))


def _is_stat_call(node):
    return isinstance(node, ast.Call) and (
        (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in _STAT_FUNCS
        )
        or (isinstance(node.func, ast.Name) and node.func.id in _STAT_FUNCS)
    )


def _st_mode_source(node):
    """The `X` of an `X.st_mode` expression inside ``node``."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr == 'st_mode':
            return sub.value
    return None


def _is_mode_expr(node):
    """stat.S_IMODE(x.st_mode) or x.st_mode & MASK."""
    if isinstance(node, ast.Call):
        func = node.func
        name = (
            func.attr
            if isinstance(func, ast.Attribute)
            else (func.id if isinstance(func, ast.Name) else None)
        )
        return name == 'S_IMODE' and _st_mode_source(node) is not None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitAnd):
        return _st_mode_source(node) is not None
    return False


def _is_mode_literal(node):
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
        and _MODE_MIN <= node.value <= _MODE_MAX
    )


def _decorator_guards(dec, aliases):
    try:
        src = ast.unparse(dec)
    except Exception:
        return False
    if 'skip_if_windows' in src:
        return True
    target = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(target, ast.Name) and target.id in aliases:
        return True
    return 'skip' in src.lower() and is_platform_test(dec)


def _is_plain_class(cls):
    return all(isinstance(b, ast.Name) and b.id == 'object' for b in cls.bases)


def _is_testutils_marker(dec):
    # awscli.testutils.skip_if_windows takes a reason and wraps
    # unittest.skipIf, which pytest ignores on a non-TestCase class.
    return (
        isinstance(dec, ast.Call)
        and isinstance(dec.func, ast.Name)
        and dec.func.id == 'skip_if_windows'
    )


@register
class PosixPermissionTestsSkipWindows(AstRule):
    id = 'posix-permission-tests-skip-windows'
    title = (
        'Tests asserting POSIX file modes skip on Windows, using '
        'awscli.testutils.skip_if_windows'
    )
    rationale = (
        'Permission bits from os.stat are meaningless on Windows, so a '
        'test asserting `S_IMODE(st.st_mode) == 0o600` needs a platform '
        'guard (PR 10192 needed one after the fact; PR 10013 added '
        'permission tests). The repo has two skip_if_windows helpers; in '
        'PR 11109 the reviewer asked for the awscli.testutils one, which '
        'every other test uses, over tests.markers. That helper wraps '
        'unittest.skipIf, which pytest ignores on a plain class, so plain '
        'classes need pytest.mark.skipif. Accepted guards: a decorator on '
        'the test or class, a module-level alias of a platform skipif, a '
        'module pytestmark, or an enclosing platform `if`.'
    )
    evidence_prs = (10192, 10013, 11109)
    scope = ('tests/**/*.py',)
    exclude = ('tests/lint/**',)
    fix = (
        "decorate with awscli.testutils.skip_if_windows('POSIX file "
        "modes'), or pytest.mark.skipif(os.name == 'nt', ...) on a plain "
        'class'
    )

    def check(self, ctx):
        tree = ctx.tree
        aliases, module_guarded = self._module_guards(tree)
        parents = None
        yield from self._marker_imports(ctx, tree)
        if 'st_mode' not in ctx.text:
            return
        for func in ast.walk(tree):
            if not isinstance(func, FUNCTION_NODES):
                continue
            if not func.name.startswith('test'):
                continue
            sites = list(self._mode_assertions(func))
            if not sites or module_guarded:
                continue
            if parents is None:
                parents = parent_map(tree)
            guard = self._function_guard(func, parents, aliases)
            if guard is True:
                continue
            for site in sites:
                if self._in_platform_if(site, parents, func):
                    continue
                if guard == 'plain-class':
                    msg = (
                        'awscli.testutils.skip_if_windows does not skip a '
                        'plain pytest class; this POSIX mode assertion '
                        'runs on Windows'
                    )
                    fix = "use pytest.mark.skipif(os.name == 'nt', ...)"
                else:
                    msg = (
                        f'{func.name} asserts POSIX permission bits '
                        'without a Windows skip'
                    )
                    fix = None
                yield ctx.violation(site, msg, fix=fix)

    # Part 2: the duplicate tests.markers helper --------------------------

    def _marker_imports(self, ctx, tree):
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                if node.module == 'tests.markers' and any(
                    a.name == 'skip_if_windows' for a in node.names
                ):
                    yield ctx.violation(
                        node,
                        'skip_if_windows imported from tests.markers',
                        fix=(
                            'import it from awscli.testutils; on a plain '
                            'pytest class use pytest.mark.skipif instead'
                        ),
                    )
                elif node.module == 'tests' and any(
                    a.name == 'markers' for a in node.names
                ):
                    yield ctx.violation(
                        node,
                        '`from tests import markers`; use '
                        'awscli.testutils.skip_if_windows',
                        fix='import skip_if_windows from awscli.testutils',
                    )
            elif (
                isinstance(node, ast.Attribute)
                and node.attr == 'skip_if_windows'
                and isinstance(node.value, ast.Name)
                and node.value.id == 'markers'
            ):
                yield ctx.violation(
                    node,
                    '`markers.skip_if_windows` is the duplicate helper',
                    fix='use awscli.testutils.skip_if_windows',
                )

    # Part 1: mode assertions ---------------------------------------------

    def _mode_assertions(self, func):
        stat_names = set()
        for node in ast.walk(func):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                targets = (
                    node.targets
                    if isinstance(node, ast.Assign)
                    else [node.target]
                )
                if value is not None and _is_stat_call(value):
                    for t in targets:
                        if isinstance(t, ast.Name):
                            stat_names.add(t.id)
        for node in ast.walk(func):
            pairs = []
            if isinstance(node, ast.Compare) and len(node.ops) == 1:
                if isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
                    pairs.append((node.left, node.comparators[0]))
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _ASSERT_PAIRS
                and len(node.args) >= 2
            ):
                pairs.append((node.args[0], node.args[1]))
            for a, b in pairs:
                for expr, lit in ((a, b), (b, a)):
                    if _is_mode_expr(expr) and _is_mode_literal(lit):
                        if self._from_real_stat(expr, stat_names):
                            yield node
                            break
                else:
                    continue
                break

    @staticmethod
    def _from_real_stat(expr, stat_names):
        src = _st_mode_source(expr)
        if _is_stat_call(src):
            return True
        return isinstance(src, ast.Name) and src.id in stat_names

    # Guards --------------------------------------------------------------

    @staticmethod
    def _module_guards(tree):
        aliases = set()
        guarded = False
        for stmt in tree.body:
            if not isinstance(stmt, ast.Assign):
                continue
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            value = stmt.value
            elts = (
                value.elts
                if isinstance(value, (ast.List, ast.Tuple))
                else [value]
            )
            if any(_decorator_guards(e, aliases) for e in elts):
                if 'pytestmark' in names:
                    guarded = True
                aliases.update(n for n in names if n != 'pytestmark')
        return aliases, guarded

    @staticmethod
    def _function_guard(func, parents, aliases):
        if any(_decorator_guards(d, aliases) for d in func.decorator_list):
            return True
        for stmt in func.body:
            if isinstance(stmt, ast.If) and is_platform_test(stmt.test):
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.Return):
                        return True
                    if isinstance(sub, ast.Call):
                        f = sub.func
                        name = (
                            f.attr
                            if isinstance(f, ast.Attribute)
                            else (f.id if isinstance(f, ast.Name) else None)
                        )
                        if name in _SKIP_CALLS:
                            return True
        result = False
        for anc in ancestors(func, parents):
            if not isinstance(anc, ast.ClassDef):
                continue
            for dec in anc.decorator_list:
                if not _decorator_guards(dec, aliases):
                    continue
                if _is_plain_class(anc) and _is_testutils_marker(dec):
                    result = 'plain-class'
                    continue
                return True
        return result

    @staticmethod
    def _in_platform_if(node, parents, func):
        for anc in ancestors(node, parents):
            if anc is func:
                return False
            if isinstance(anc, ast.If) and is_platform_test(anc.test):
                return True
        return False
