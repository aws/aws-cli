# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import os
import re

from lint.astutil import FUNCTION_NODES, decorator_names, walk_scope
from lint.core import AstRule, register

_ASSERT_CALL_RE = re.compile(r'^_*(assert|check|expect|verify)')
_FAIL_CALLS = {'fail', 'skip', 'xfail', 'importorskip'}
_RAISES_CONTEXTS = {'raises', 'warns', 'deprecated_call'}
_PYTEST_SECTION_RE = re.compile(r'^\[tool\.pytest\.ini_options\]\s*$')
_SECTION_RE = re.compile(r'^\[')
_XFAIL_STRICT_RE = re.compile(r'^\s*xfail_strict\s*=\s*true\b', re.I)


def _call_name(node):
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _helper_ref(node):
    """What a call may resolve to: ``('name', helper)`` for ``helper(...)``,
    ``self.helper(...)`` and ``cls.helper(...)``, or ``('attr', module,
    helper)`` for ``module.helper(...)``."""
    func = node.func
    if isinstance(func, ast.Name):
        return ('name', func.id)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in ('self', 'cls'):
            return ('name', func.attr)
        return ('attr', func.value.id, func.attr)
    return None


def _is_check_node(node):
    """An assertion-like node on its own (no helper resolution)."""
    if isinstance(node, ast.Assert):
        return True
    if isinstance(node, ast.Raise) and node.exc is not None:
        exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
        return isinstance(exc, ast.Name) and exc.id == 'AssertionError'
    if isinstance(node, (ast.With, ast.AsyncWith)):
        for item in node.items:
            expr = item.context_expr
            if isinstance(expr, ast.Call):
                name = _call_name(expr) or ''
                if name in _RAISES_CONTEXTS or _ASSERT_CALL_RE.match(name):
                    return True
        return False
    if isinstance(node, ast.Call):
        name = _call_name(node) or ''
        if _ASSERT_CALL_RE.match(name):
            return True
        if name in _FAIL_CALLS:
            return True
        if name == 'run_cmd':
            # awscli.testutils run_cmd asserts the return code
            # (expected_rc defaults to 0).
            return True
    return False


def _body_nodes(func):
    for node in walk_scope(func):
        if isinstance(node, (*FUNCTION_NODES, ast.Lambda, ast.ClassDef)):
            continue
        yield node


def _module_name(path):
    """Dotted module name of a repo-relative ``.py`` path."""
    parts = path[: -len('.py')].split('/')
    if parts[-1] == '__init__':
        parts.pop()
    return '.'.join(parts)


class _Module:
    """One parsed module: its functions and what its imports bind."""

    def __init__(self, name, tree, is_package=False):
        self.name = name
        self.functions = {}
        for node in ast.walk(tree):
            if isinstance(node, FUNCTION_NODES):
                self.functions.setdefault(node.name, []).append(node)
        package = name if is_package else name.rpartition('.')[0]
        #: local name -> ('from', module, name) or ('module', module)
        self.imports = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self.imports[alias.asname] = ('module', alias.name)
            elif isinstance(node, ast.ImportFrom):
                module = _absolute(package, node.module, node.level)
                if module is None:
                    continue
                for alias in node.names:
                    local = alias.asname or alias.name
                    self.imports[local] = ('from', module, alias.name)


def _absolute(package, module, level):
    if not level:
        return module
    parts = package.split('.') if package else []
    if level - 1 > len(parts):
        return None
    base = parts[: len(parts) - (level - 1)]
    if module:
        base.append(module)
    return '.'.join(base) or None


class _Checker:
    """Finds assertion-like calls in tests, following helpers through
    the same file and through first-party modules under the repo root
    (``from tests.x import verdict``, ``inputlib.verdict(...)``)."""

    def __init__(self, tree, path='', root=None):
        self.root = root
        self.module = _Module(
            _module_name(path) if path.endswith('.py') else '',
            tree,
            is_package=path.endswith('/__init__.py'),
        )
        self._modules = {self.module.name: self.module}
        self._cache = {}

    def _load(self, name):
        """The first-party module ``name`` (or None), parsed once."""
        if name in self._modules:
            return self._modules[name]
        self._modules[name] = None
        if self.root is None or not name:
            return None
        base = os.path.join(self.root, *name.split('.'))
        for path, is_package in (
            (base + '.py', False),
            (os.path.join(base, '__init__.py'), True),
        ):
            if not os.path.isfile(path):
                continue
            try:
                with open(path, encoding='utf-8') as f:
                    tree = ast.parse(f.read(), filename=path)
            except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
                return None
            self._modules[name] = _Module(name, tree, is_package)
            break
        return self._modules[name]

    def _resolve(self, module, ref):
        """(module, function name) a call ``ref`` in ``module`` names,
        or None when it is not a known first-party function."""
        if ref[0] == 'name':
            name = ref[1]
            if name in module.functions:
                return module, name
            bound = module.imports.get(name)
            if bound is None or bound[0] != 'from':
                return None
            target = self._load(bound[1])
            if target is not None and bound[2] in target.functions:
                return target, bound[2]
            return None
        _, owner, name = ref
        bound = module.imports.get(owner)
        if bound is None:
            return None
        if bound[0] == 'module':
            target = self._load(bound[1])
        else:
            target = self._load(f'{bound[1]}.{bound[2]}')
        if target is not None and name in target.functions:
            return target, name
        return None

    def _helper_checks(self, module, name):
        key = (module.name, name)
        if key not in self._cache:
            self._cache[key] = False  # recursion guard
            self._cache[key] = any(
                self._func_checks(module, func)
                for func in module.functions.get(name, ())
            )
        return self._cache[key]

    def _func_checks(self, module, func):
        return any(
            self._node_checks(module, func, node) for node in _body_nodes(func)
        )

    def _node_checks(self, module, func, node):
        if _is_check_node(node):
            return True
        if not isinstance(node, ast.Call):
            return False
        ref = _helper_ref(node)
        if ref is None:
            return False
        found = self._resolve(module, ref)
        if found is None:
            return False
        target, name = found
        if target is module and name == func.name:
            return False
        return self._helper_checks(target, name)

    def check_lines(self, func):
        """Line numbers of assertion-like nodes in ``func``, following
        helpers (same file or first-party modules) transitively."""
        return [
            node.lineno
            for node in _body_nodes(func)
            if self._node_checks(self.module, func, node)
        ]


def _is_test(func, parent):
    if not func.name.startswith('test'):
        return False
    if 'fixture' in decorator_names(func):
        return False
    if isinstance(parent, ast.Module):
        return True
    return isinstance(parent, ast.ClassDef)


def _tests(tree):
    for node in tree.body:
        if isinstance(node, FUNCTION_NODES) and _is_test(node, tree):
            yield node
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, FUNCTION_NODES) and _is_test(item, node):
                    yield item


@register
class NoVacuousTests(AstRule):
    id = 'tests-must-not-pass-vacuously'
    title = (
        'Tests fail rather than pass silently: strict xfail, an assertion '
        'in every test, no bare return before the first check'
    )
    rationale = (
        'Several PRs found tests that passed without exercising anything. '
        'PR 11156: shapes that reached no comparison "report as passed '
        '(bare `return` ...) ... Call `pytest.skip(reason)` instead of '
        'returning". PR 10356: parametrize lists that were empty because '
        'enum members were compared to strings. PR 11152 relied on '
        '`xfail(strict=True)` so a fixed bug cannot hide; '
        'xfail_strict = true in [tool.pytest.ini_options] makes that the '
        'default. tests/adversarial never uses xfail (known failures stay '
        'failing), so nothing here requires xfail settings for it. Calls '
        'to assert*/check*/expect*/verify* helpers, pytest.raises and '
        'helpers that assert (same file, or first-party modules such as '
        'tests/adversarial/response_support.py, followed transitively) '
        'count as checks; a deliberate '
        '"does not raise" smoke test takes a suppression with its reason.'
    )
    evidence_prs = (11156, 10356, 11152)
    scope = ('pyproject.toml', 'tests/**/*.py')
    diff_only = True
    diff_scope = 'file'
    fix = 'assert on the outcome, or pytest.skip(reason) instead of return'

    def check(self, ctx):
        if ctx.path == 'pyproject.toml':
            yield from self._pyproject(ctx)
            return
        if not ctx.path.rsplit('/', 1)[-1].startswith('test'):
            return
        checker = _Checker(ctx.tree, ctx.path, ctx.root)
        for func in _tests(ctx.tree):
            lines = checker.check_lines(func)
            first = min(lines) if lines else None
            if not lines and ctx.is_added(func.lineno):
                yield ctx.violation(
                    func,
                    f'`{func.name}` has no assertion, pytest.raises or '
                    'assert-like helper call, so it passes whatever the '
                    'code does',
                    fix='assert on the result (or suppress with a reason '
                    'for a deliberate does-not-raise smoke test)',
                )
            for node in _body_nodes(func):
                if not (isinstance(node, ast.Return) and node.value is None):
                    continue
                if first is not None and node.lineno > first:
                    continue
                if not ctx.is_added(node.lineno):
                    continue
                yield ctx.violation(
                    node,
                    f'bare `return` in `{func.name}` before any check '
                    'reports the test as passed',
                    fix='call pytest.skip(reason) (or self.skipTest) '
                    'instead of returning',
                )

    def _pyproject(self, ctx):
        start = end = None
        for lineno, line in enumerate(ctx.lines, 1):
            if start is None:
                if _PYTEST_SECTION_RE.match(line):
                    start = lineno
            elif _SECTION_RE.match(line):
                end = lineno - 1
                break
        if start is None:
            return
        if end is None:
            end = len(ctx.lines)
        section = ctx.lines[start - 1 : end]
        if any(_XFAIL_STRICT_RE.match(line) for line in section):
            return
        touched = any(ctx.is_added(n) for n in range(start, end + 1)) or any(
            'xfail_strict' in line for line in ctx.removed_lines
        )
        if not touched:
            return
        yield ctx.violation(
            start,
            '[tool.pytest.ini_options] does not set xfail_strict = true, so '
            'an xfail test that starts passing is reported as XPASS instead '
            'of failing',
            fix='add `xfail_strict = true` to [tool.pytest.ini_options]',
        )
