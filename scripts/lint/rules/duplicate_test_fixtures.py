# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import os
import posixpath

from lint.astutil import FUNCTION_NODES
from lint.core import AstRule, register

ROOT_CONFTESTS = (
    'tests/conftest.py',
    'tests/unit/conftest.py',
    'tests/functional/conftest.py',
)
_FEATURE_PACKAGE = 'awscli.customizations'
_INDEX_CACHE = {}


def _is_fixture(func):
    for dec in func.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        try:
            text = ast.unparse(target)
        except Exception:
            continue
        if text in ('pytest.fixture', 'fixture'):
            return True
    return False


def _fixtures(tree):
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, FUNCTION_NODES) and _is_fixture(node)
    ]


def _body_key(func):
    """ast.dump of the body without its docstring, or None when the body
    is too trivial to be worth sharing."""
    body = list(func.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body:
        return None
    if len(body) == 1:
        stmt = body[0]
        if isinstance(stmt, ast.Pass):
            return None
        value = None
        if isinstance(stmt, ast.Return):
            value = stmt.value
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Yield):
            value = stmt.value.value
        if isinstance(stmt, ast.Return) or value is not None:
            if value is None or isinstance(value, (ast.Constant, ast.Name)):
                return None
    return '\n'.join(ast.dump(stmt) for stmt in body)


def _group_dir(path):
    """tests/<tier>/<subdir> for files below a tier subdirectory; files
    are only compared within one such group, never across tiers."""
    parts = path.split('/')
    if len(parts) < 4 or parts[0] != 'tests':
        return None
    return '/'.join(parts[:3])


def _is_test_module(path):
    return posixpath.basename(path).startswith('test_')


def _group_index(root, group):
    """{(name, body_key): [(path, line)]} for every fixture in
    test_*.py files under ``group``.  Built once per group per process:
    a lint run does not change the files it reads."""
    full_group = os.path.join(root, *group.split('/'))
    if full_group in _INDEX_CACHE:
        return _INDEX_CACHE[full_group]
    index = {}
    for dirpath, dirnames, filenames in os.walk(full_group):
        dirnames[:] = sorted(d for d in dirnames if d != '__pycache__')
        for name in sorted(filenames):
            if not (name.startswith('test_') and name.endswith('.py')):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, '/')
            if rel.startswith('tests/lint/fixtures/'):
                continue
            try:
                with open(full, encoding='utf-8') as f:
                    tree = ast.parse(f.read())
            except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
                continue
            for func in _fixtures(tree):
                body = _body_key(func)
                if body is not None:
                    index.setdefault((func.name, body), []).append(
                        (rel, func.lineno)
                    )
    _INDEX_CACHE[full_group] = index
    return index


def _patch_targets(func):
    """Literal targets that a fixture monkeypatches or mock.patches."""
    targets = set()
    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        try:
            text = ast.unparse(callee)
        except Exception:
            continue
        args = node.args
        if text.endswith('.setattr') and 'monkeypatch' in text:
            if (
                args
                and isinstance(args[0], ast.Constant)
                and isinstance(args[0].value, str)
            ):
                targets.add(args[0].value)
            elif (
                len(args) >= 2
                and isinstance(args[1], ast.Constant)
                and isinstance(args[1].value, str)
            ):
                targets.add(f'{ast.unparse(args[0])}.{args[1].value}')
        elif text.endswith(('patch.object', 'patch.dict')):
            if len(args) >= 2 and isinstance(args[1], ast.Constant):
                targets.add(f'{ast.unparse(args[0])}.{args[1].value}')
        elif text in ('patch', 'mock.patch', 'mocker.patch'):
            if (
                args
                and isinstance(args[0], ast.Constant)
                and isinstance(args[0].value, str)
            ):
                targets.add(args[0].value)
    return targets


def _imports_feature_package(node):
    if isinstance(node, ast.Import):
        return any(
            a.name == _FEATURE_PACKAGE
            or a.name.startswith(_FEATURE_PACKAGE + '.')
            for a in node.names
        )
    if isinstance(node, ast.ImportFrom) and not node.level:
        module = node.module or ''
        if module == _FEATURE_PACKAGE or module.startswith(
            _FEATURE_PACKAGE + '.'
        ):
            return True
        if module == 'awscli':
            return any(a.name == 'customizations' for a in node.names)
    return False


@register
class NoDuplicateTestFixtures(AstRule):
    id = 'no-duplicate-test-fixtures'
    title = (
        'Fixtures with the same name and body are defined once, and root '
        'conftests do not import feature modules'
    )
    rationale = (
        'Reviewers asked to move copy-pasted fixtures into the shared '
        'conftest.py: `home_region_token` was defined identically in '
        'login/test_signup.py and test_login.py (PR 11152), and '
        '`shell_platform` was duplicated across test modules (PR 10978). '
        'PR 11152 also merged `resolve_to` and `fake_resolve`, two fixtures '
        'monkeypatching the same target (reported as a warning, since '
        'different fakes for one target can be legitimate), and PR 10978 '
        'kept the root unit conftest from importing credential_daemon. '
        'Same-named fixtures with different bodies are deliberate '
        'per-module overrides and are not reported. Duplicates are only '
        'compared within one tier subdirectory (tests/unit/X, '
        'tests/functional/X, ...).'
    )
    evidence_prs = (11152, 10978)
    scope = ('tests/**/*.py',)
    diff_only = True
    diff_scope = 'file'
    fix = 'define the fixture once in the nearest shared conftest.py'

    def check(self, ctx):
        tree = ctx.tree
        if ctx.path in ROOT_CONFTESTS:
            yield from self._root_conftest_imports(ctx, tree)
        base = posixpath.basename(ctx.path)
        if not (_is_test_module(ctx.path) or base == 'conftest.py'):
            return
        fixtures = _fixtures(tree)
        yield from self._same_target(ctx, fixtures)
        if _is_test_module(ctx.path) and ctx.root is not None:
            yield from self._cross_file(ctx, fixtures)

    def _root_conftest_imports(self, ctx, tree):
        for node in ast.walk(tree):
            if _imports_feature_package(node):
                yield ctx.violation(
                    node,
                    f'{ctx.path} imports a feature module from '
                    f'{_FEATURE_PACKAGE}; every test in the tier then '
                    'depends on it',
                    fix='move the fixture into the feature directory '
                    'conftest.py',
                )

    def _same_target(self, ctx, fixtures):
        seen = {}
        for func in fixtures:
            for target in sorted(_patch_targets(func)):
                first = seen.get(target)
                if first is None:
                    seen[target] = func
                    continue
                if first.name == func.name or not ctx.is_added(func.lineno):
                    continue
                yield ctx.violation(
                    func,
                    f'fixtures `{first.name}` (line {first.lineno}) and '
                    f'`{func.name}` both patch {target!r}',
                    fix='merge them into one fixture',
                    severity='warning',
                )

    def _cross_file(self, ctx, fixtures):
        group = _group_dir(ctx.path)
        if group is None:
            return
        index = _group_index(ctx.root, group)
        for func in fixtures:
            if not ctx.is_added(func.lineno):
                continue
            body = _body_key(func)
            if body is None:
                continue
            others = sorted(
                {
                    path
                    for path, _ in index.get((func.name, body), ())
                    if path != ctx.path
                }
            )
            if not others:
                continue
            listed = ', '.join(others[:3])
            if len(others) > 3:
                listed += f' and {len(others) - 3} more'
            yield ctx.violation(
                func,
                f'fixture `{func.name}` is also defined, with the same '
                f'body, in {listed}',
            )
