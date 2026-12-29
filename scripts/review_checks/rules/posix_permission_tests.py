# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.

import ast
import stat

from review_checks.core import Rule, register

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_STAT_FUNCS = frozenset(('stat', 'lstat', 'fstat'))
_ASSERT_METHODS = frozenset(
    ('assertEqual', 'assertEquals', 'assertNotEqual', 'assertNotEquals')
)
_SKIP_CALLS = frozenset(('skip', 'skipTest', 'SkipTest'))
_SETUP_METHODS = frozenset(
    ('setUp', 'setup_method', 'setUpClass', 'setup_class')
)
# Permission literals: anything from 0o400 (owner read) to 0o777, except
# the modes Windows itself reports (read-only or writable files and
# directories), which an assertion can see there too.
_MODE_MIN, _MODE_MAX = 0o400, 0o777
_WINDOWS_MODES = frozenset((0o444, 0o666, 0o555, 0o777))
# What each platform expression evaluates to on Windows (lowercased).
_PLATFORM_VALUES = {
    'sys.platform': 'win32',
    'os.name': 'nt',
    'platform.system()': 'windows',
}
_CASE_METHODS = frozenset(('lower', 'upper', 'casefold'))
# Boolean flags named for the platform they are true on.
_WINDOWS_FLAGS = frozenset(('is_windows', 'is_win', 'on_windows', 'windows'))
_NON_WINDOWS_FLAGS = frozenset(
    ('is_posix', 'is_macos', 'is_mac', 'is_darwin', 'is_linux', 'posix')
)


def _name(func):
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _platform_value(node):
    """What ``node`` (``sys.platform``, ``os.name``, ``platform.system()``,
    optionally lowercased) is on Windows, or None."""
    while (
        isinstance(node, ast.Call)
        and not node.args
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _CASE_METHODS
    ):
        node = node.func.value
    return _PLATFORM_VALUES.get(ast.unparse(node))


def _strings(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value.lower()]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        values = [_strings(e) for e in node.elts]
        if all(v is not None and len(v) == 1 for v in values):
            return [v[0] for v in values]
    return None


def _on_windows(node):
    """The value of the condition ``node`` when running on Windows: True,
    False, or None when it does not depend on the platform (or is not
    understood)."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = _on_windows(node.operand)
        return None if value is None else not value
    if isinstance(node, ast.BoolOp):
        values = [_on_windows(v) for v in node.values]
        decisive = isinstance(node.op, ast.Or)
        if decisive in values:
            return decisive
        if all(v is (not decisive) for v in values):
            return not decisive
        return None
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        return _compare_on_windows(node.left, node.ops[0], node.comparators[0])
    if isinstance(node, ast.Call):
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == 'startswith'
            and len(node.args) == 1
        ):
            actual = _platform_value(func.value)
            prefixes = _strings(node.args[0])
            if actual is not None and prefixes is not None:
                return any(actual.startswith(p) for p in prefixes)
            return None
        if node.args or node.keywords:
            return None
        node = func
    flag = _name(node)
    if flag is not None and isinstance(node, (ast.Name, ast.Attribute)):
        if flag.lower() in _WINDOWS_FLAGS:
            return True
        if flag.lower() in _NON_WINDOWS_FLAGS:
            return False
    return None


def _compare_on_windows(left, op, right):
    if _platform_value(left) is None and isinstance(op, (ast.Eq, ast.NotEq)):
        left, right = right, left
    actual = _platform_value(left)
    expected = _strings(right)
    if actual is None or expected is None:
        return None
    if isinstance(op, ast.Eq) and len(expected) == 1:
        return actual == expected[0]
    if isinstance(op, ast.NotEq) and len(expected) == 1:
        return actual != expected[0]
    if isinstance(op, ast.In):
        return actual in expected
    if isinstance(op, ast.NotIn):
        return actual not in expected
    return None


def _condition(node):
    """A skip condition, parsing pytest's string form."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            return ast.parse(node.value, mode='eval').body
        except SyntaxError:
            return None
    return node


def _is_stat_call(node):
    """``os.stat(p)``, ``stat(p)``, or a pathlib ``p.stat()``."""
    if not isinstance(node, ast.Call) or _name(node.func) not in _STAT_FUNCS:
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return True
    receiver = func.value
    if isinstance(receiver, ast.Name) and receiver.id == 'os':
        return True
    # pathlib's stat() takes no positional argument; a mock's does.
    return not node.args and 'mock' not in ast.unparse(receiver).lower()


class _StatValues:
    """Names in one function bound to a real ``os.stat`` result, its
    ``st_mode``, or its permission bits. ``helpers`` are functions that
    return permission bits."""

    def __init__(self, func, helpers=frozenset()):
        self.helpers = helpers
        self.stats, self.raw, self.modes = set(), set(), set()
        assigns = []
        for node in ast.walk(func):
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets = [node.target]
            else:
                continue
            names = {t.id for t in targets if isinstance(t, ast.Name)}
            assigns.append((names, node.value))
        for _ in range(3):  # Enough for `st = ...; m = st.st_mode; ...`.
            for names, value in assigns:
                if self.is_stat(value):
                    self.stats |= names
                elif self.is_raw(value):
                    self.raw |= names
                elif self.is_mode(value):
                    self.modes |= names

    def is_stat(self, node):
        if isinstance(node, ast.Name):
            return node.id in self.stats
        return _is_stat_call(node)

    def is_raw(self, node):
        """``<stat>.st_mode``."""
        if isinstance(node, ast.Name):
            return node.id in self.raw
        return (
            isinstance(node, ast.Attribute)
            and node.attr == 'st_mode'
            and self.is_stat(node.value)
        )

    def is_mode(self, node):
        """``S_IMODE(<st_mode>)``, ``<st_mode> & MASK``, or a call of a
        helper returning one of those."""
        if isinstance(node, ast.Name):
            return node.id in self.modes
        if isinstance(node, ast.Call) and _name(node.func) == 'S_IMODE':
            return any(self._has_raw(a) for a in node.args)
        if isinstance(node, ast.Call) and _name(node.func) in self.helpers:
            return True
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitAnd):
            return self._has_raw(node.left) or self._has_raw(node.right)
        return False

    def _has_raw(self, node):
        return any(self.is_raw(sub) for sub in ast.walk(node))


def _mode_helpers(tree):
    """Non-test functions (or methods) returning permission bits."""
    helpers = set()
    candidates = [
        n
        for n in ast.walk(tree)
        if isinstance(n, _FUNCTIONS) and not n.name.startswith('test')
    ]
    for _ in range(2):  # One helper may call another.
        for func in candidates:
            values = _StatValues(func, frozenset(helpers))
            if any(
                isinstance(n, ast.Return)
                and n.value is not None
                and values.is_mode(n.value)
                for n in ast.walk(func)
            ):
                helpers.add(func.name)
    return frozenset(helpers)


def _mode_value(node):
    """The int value of a mode literal or an OR of ``stat.S_I*``."""
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    ):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left, right = _mode_value(node.left), _mode_value(node.right)
        if left is None or right is None:
            return None
        return left | right
    flag = _name(node)
    if (
        isinstance(node, (ast.Name, ast.Attribute))
        and flag is not None
        and flag.startswith('S_I')
        and isinstance(getattr(stat, flag, None), int)
    ):
        return getattr(stat, flag)
    return None


def _is_mode_literal(node, mask=None):
    """A POSIX permission value a Windows stat result never has, after
    ``& mask`` if given. A single ``stat.S_I*`` bit does not count:
    Windows honors the owner bits."""
    if not isinstance(node, (ast.Constant, ast.BinOp)):
        return False
    value = _mode_value(node)
    windows_modes = _WINDOWS_MODES
    if mask is not None:
        windows_modes = {mode & mask for mode in _WINDOWS_MODES}
    return (
        value is not None
        and _MODE_MIN <= value <= _MODE_MAX
        and value not in windows_modes
    )


def _mask_of(node, values):
    """The int literal ``MASK`` of ``<st_mode> & MASK``, else None."""
    if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitAnd)):
        return None
    for raw, other in ((node.left, node.right), (node.right, node.left)):
        if values._has_raw(raw):
            return _mode_value(other)
    return None


def _unwrap_oct(node):
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == 'oct'
        and len(node.args) == 1
    ):
        node = node.args[0]
    return node


def _skips_on_windows(node, aliases):
    """A decorator (or mark) that skips the test on Windows."""
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name) and target.id in aliases:
        return True
    name = _name(target)
    if name == 'skip_if_windows':
        return True
    if not isinstance(node, ast.Call):
        return False
    args = list(node.args[:1]) + [
        k.value for k in node.keywords if k.arg == 'condition'
    ]
    if not args:
        return False
    on_windows = _on_windows(_condition(args[0]))
    if name in ('skipif', 'skipIf'):
        return on_windows is True
    if name == 'skipUnless':
        return on_windows is False
    return False


def _exits(stmts, returns):
    for stmt in stmts:
        for sub in ast.walk(stmt):
            if returns and isinstance(sub, ast.Return):
                return True
            if isinstance(sub, ast.Call) and _name(sub.func) in _SKIP_CALLS:
                return True
    return False


def _skips_in_body(body, returns=True):
    """An ``if`` in ``body`` that skips the test (or returns early, when
    ``returns``) in its branch taken on Windows."""
    for stmt in body:
        if not isinstance(stmt, ast.If):
            continue
        on_windows = _on_windows(stmt.test)
        if on_windows is None:
            continue
        branch = stmt.body if on_windows else stmt.orelse
        if _exits(branch, returns):
            return True
    return False


def _parents(tree):
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _ancestors(node, parents):
    while node in parents:
        node = parents[node]
        yield node


@register
class PosixPermissionTestsSkipWindows(Rule):
    id = 'posix-permission-tests-skip-windows'
    title = 'Tests asserting POSIX file modes skip on Windows'
    scope = ('tests/**/*.py',)
    exclude = ('tests/unit/review_checks/**',)

    def check(self, ctx):
        if 'st_mode' not in ctx.text:
            return
        tree = ctx.tree
        aliases, module_skipped = self._module_skips(tree)
        if module_skipped:
            return
        parents = _parents(tree)
        helpers = _mode_helpers(tree)
        for func in ast.walk(tree):
            if not isinstance(func, _FUNCTIONS):
                continue
            if not func.name.startswith('test'):
                continue
            sites = list(self._mode_assertions(func, helpers))
            if not sites or self._is_skipped(func, parents, aliases):
                continue
            for site in sites:
                if not self._in_platform_if(site, parents, func):
                    yield ctx.violation(
                        site,
                        f'{func.name} asserts POSIX permission bits; skip '
                        "it on Windows (skip_if_windows('...'))",
                    )

    @staticmethod
    def _module_skips(tree):
        """Names bound to a platform skip, and whether ``pytestmark``
        skips the whole module on Windows."""
        aliases = set()
        module_skipped = False
        for stmt in tree.body:
            if not isinstance(stmt, ast.Assign):
                continue
            value = stmt.value
            items = (
                value.elts
                if isinstance(value, (ast.List, ast.Tuple))
                else [value]
            )
            if not any(_skips_on_windows(i, aliases) for i in items):
                continue
            for target in stmt.targets:
                if not isinstance(target, ast.Name):
                    continue
                if target.id == 'pytestmark':
                    module_skipped = True
                else:
                    aliases.add(target.id)
        return aliases, module_skipped

    @staticmethod
    def _mode_assertions(func, helpers):
        values = _StatValues(func, helpers)
        for node in ast.walk(func):
            if (
                isinstance(node, ast.Compare)
                and len(node.ops) == 1
                and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
            ):
                pair = (node.left, node.comparators[0])
            elif (
                isinstance(node, ast.Call)
                and _name(node.func) in _ASSERT_METHODS
                and len(node.args) >= 2
            ):
                pair = (node.args[0], node.args[1])
            else:
                continue
            pair = (_unwrap_oct(pair[0]), _unwrap_oct(pair[1]))
            for expr, literal in (pair, pair[::-1]):
                if values.is_mode(expr) and _is_mode_literal(
                    literal, _mask_of(expr, values)
                ):
                    yield node
                    break

    @staticmethod
    def _is_skipped(func, parents, aliases):
        if any(_skips_on_windows(d, aliases) for d in func.decorator_list):
            return True
        if _skips_in_body(func.body):
            return True
        for anc in _ancestors(func, parents):
            if not isinstance(anc, ast.ClassDef):
                continue
            if any(_skips_on_windows(d, aliases) for d in anc.decorator_list):
                return True
            for stmt in anc.body:
                if (
                    isinstance(stmt, _FUNCTIONS)
                    and stmt.name in _SETUP_METHODS
                    and _skips_in_body(stmt.body, returns=False)
                ):
                    return True
        return False

    @staticmethod
    def _in_platform_if(node, parents, func):
        """``node`` is in a branch of an ``if`` not taken on Windows."""
        child = node
        for anc in _ancestors(node, parents):
            if anc is func:
                return False
            if isinstance(anc, ast.If):
                on_windows = _on_windows(anc.test)
                if on_windows is False and _contains(anc.body, child):
                    return True
                if on_windows is True and _contains(anc.orelse, child):
                    return True
            child = anc
        return False


def _contains(stmts, node):
    return any(stmt is node for stmt in stmts)
