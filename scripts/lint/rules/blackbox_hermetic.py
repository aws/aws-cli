# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import os
import re

from lint.astutil import FUNCTION_NODES, parent_map
from lint.core import AstRule, register

_ASSERT_HELPER_RE = re.compile(r'^_*assert')
_HELPER_FILES = ('tests/blackbox/utils.py', 'tests/blackbox/conftest.py')
_MAX_DEPTH = 6
_HELPER_CACHE = {}


def _call_name(node):
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_os_environ(node):
    return (
        isinstance(node, ast.Attribute)
        and node.attr == 'environ'
        and isinstance(node.value, ast.Name)
        and node.value.id == 'os'
    )


def _local_assigns(func):
    out = {}
    for node in ast.walk(func):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out.setdefault(target.id, []).append(node.value)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            if isinstance(node.target, ast.Name) and node.value is not None:
                out.setdefault(node.target.id, []).append(node.value)
    return out


def _returns(func):
    for node in ast.walk(func):
        if isinstance(node, (ast.Return, ast.Yield)) and node.value:
            yield node.value


def _module_functions(tree):
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, FUNCTION_NODES)
    }


def _shared_helpers(root):
    """Module-level functions of the blackbox utils and conftest."""
    if root is None:
        return {}
    out = {}
    for rel in _HELPER_FILES:
        full = os.path.join(root, rel)
        try:
            mtime = os.path.getmtime(full)
        except OSError:
            continue
        key = (full, mtime)
        if key not in _HELPER_CACHE:
            try:
                with open(full, encoding='utf-8') as f:
                    tree = ast.parse(f.read())
            except (OSError, SyntaxError, ValueError):
                tree = ast.Module(body=[], type_ignores=[])
            _HELPER_CACHE[key] = _module_functions(tree)
        out.update(_HELPER_CACHE[key])
    return out


class _Resolver:
    """Follows an env expression through local names, fixtures and
    module-level helpers (one call level) to decide where it comes
    from."""

    def __init__(self, helpers):
        self.helpers = helpers

    def _expand(self, expr, assigns, depth, pred):
        if expr is None or depth > _MAX_DEPTH:
            return False
        if pred(expr):
            return True

        def again(e):
            return self._expand(e, assigns, depth + 1, pred)

        if isinstance(expr, ast.Name):
            if expr.id in assigns:
                return any(again(v) for v in assigns[expr.id])
            helper = self.helpers.get(expr.id)
            if helper is not None:
                # A fixture parameter: follow what the fixture returns.
                inner = _local_assigns(helper)
                return any(
                    self._expand(v, inner, depth + 2, pred)
                    for v in _returns(helper)
                )
            return False
        if isinstance(expr, ast.Dict):
            return any(
                k is None and again(v) for k, v in zip(expr.keys, expr.values)
            )
        if isinstance(expr, ast.BinOp):
            return again(expr.left) or again(expr.right)
        if isinstance(expr, ast.Call):
            name = _call_name(expr)
            if name == 'dict':
                return any(again(a) for a in expr.args) or any(
                    kw.arg is None and again(kw.value) for kw in expr.keywords
                )
            if (
                name == 'copy'
                and isinstance(expr.func, ast.Attribute)
                and not expr.args
            ):
                return again(expr.func.value)
            if isinstance(expr.func, ast.Name) and name in self.helpers:
                helper = self.helpers[name]
                inner = _local_assigns(helper)
                return any(
                    self._expand(v, inner, depth + 2, pred)
                    for v in _returns(helper)
                )
        return False

    def derives_from_cli_env(self, expr, assigns):
        return self._expand(
            expr,
            assigns,
            0,
            lambda e: isinstance(e, ast.Call) and _call_name(e) == 'cli_env',
        )

    def leaks_environ(self, expr, assigns):
        def pred(e):
            if _is_os_environ(e):
                return True
            return (
                isinstance(e, ast.Call)
                and isinstance(e.func, ast.Attribute)
                and e.func.attr == 'copy'
                and _is_os_environ(e.func.value)
            )

        return self._expand(expr, assigns, 0, pred)


def _env_arg(call):
    for kw in call.keywords:
        if kw.arg == 'env':
            return kw.value
    if len(call.args) >= 3:
        return call.args[2]
    return None


def _has_mark(decorators, name):
    for dec in decorators:
        try:
            if name in ast.unparse(dec):
                return True
        except Exception:
            continue
    return False


def _module_marked(tree, name):
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == 'pytestmark'
            for t in node.targets
        ):
            if name in ast.unparse(node.value):
                return True
    return False


def _asserts_traffic(func):
    for node in ast.walk(func):
        if isinstance(node, ast.Attribute) and node.attr == 'requests':
            if isinstance(node.ctx, ast.Load):
                return True
        if isinstance(node, ast.Call):
            name = _call_name(node) or ''
            if name == 'format_requests' or _ASSERT_HELPER_RE.match(name):
                return True
    return False


@register
class BlackboxHermeticAndAssertsTraffic(AstRule):
    id = 'blackbox-hermetic-and-asserts-traffic'
    title = (
        'Blackbox run_cli calls use cli_env, and the test asserts the stub '
        'received requests'
    )
    rationale = (
        'A binary that ignores HTTPS_PROXY, or an env that inherits the '
        "developer's os.environ (real profiles, credentials, endpoint "
        'overrides), can reach production AWS. In PR 10591 the reviewer '
        'asked for a guard against prod endpoints and to "assert that '
        '`server.requests` is truthy for every test where we expect '
        '`localstub` to intercept requests"; PR 10231 and 11152 asked to '
        'stub instead of making real requests. Spreading os.environ into '
        'the env is always an error. A missing request assertion or an env '
        'not built from cli_env() is reported for tests the change touches; '
        'tests that send no traffic (argument errors, presign) carry '
        '@pytest.mark.no_request. tests/adversarial uses its own sandbox '
        'env and is out of scope.'
    )
    evidence_prs = (10591, 10231, 11152)
    scope = ('tests/blackbox/**/test_*.py',)
    exclude = ('tests/adversarial/**',)
    diff_only = True
    diff_scope = 'file'
    fix = (
        'build env with cli_env(proxy) (or a helper that starts from it) '
        'and assert on server.requests / an assert_* helper; mark tests '
        'that send no traffic with @pytest.mark.no_request'
    )

    def check(self, ctx):
        tree = ctx.tree
        parents = parent_map(tree)
        helpers = dict(_shared_helpers(ctx.root))
        helpers.update(_module_functions(tree))
        resolver = _Resolver(helpers)
        module_no_request = _module_marked(tree, 'no_request')
        for func in ast.walk(tree):
            if not isinstance(func, FUNCTION_NODES):
                continue
            if not func.name.startswith('test_'):
                continue
            calls = [
                n
                for n in ast.walk(func)
                if isinstance(n, ast.Call) and _call_name(n) == 'run_cli'
            ]
            if not calls:
                continue
            decorators = list(func.decorator_list)
            parent = parents.get(func)
            if isinstance(parent, ast.ClassDef):
                decorators += parent.decorator_list
            no_request = module_no_request or _has_mark(
                decorators, 'no_request'
            )
            touched = ctx.is_added(func.lineno) or any(
                ctx.is_added(c.lineno) for c in calls
            )
            assigns = _local_assigns(func)
            for call in calls:
                env = _env_arg(call)
                if env is None:
                    continue
                if resolver.leaks_environ(env, assigns):
                    yield ctx.violation(
                        call,
                        f'`{func.name}` passes an env built from '
                        'os.environ to run_cli; real credentials, profiles '
                        'and endpoint settings leak into the CLI under test',
                        fix='start from cli_env(proxy), or a hermetic dict '
                        'literal for @pytest.mark.no_request tests',
                    )
                elif (
                    touched
                    and not no_request
                    and not resolver.derives_from_cli_env(env, assigns)
                ):
                    yield ctx.violation(
                        call,
                        f'`{func.name}` calls run_cli with an env that is '
                        'not built from cli_env(proxy), so traffic may '
                        'bypass the stub',
                    )
            if touched and not no_request and not _asserts_traffic(func):
                yield ctx.violation(
                    func,
                    f'`{func.name}` runs the CLI but never checks '
                    'server.requests (or an assert_* helper), so a binary '
                    'that bypasses the proxy would still pass',
                    fix='assert on server.requests, or mark the test '
                    '@pytest.mark.no_request if it must send nothing',
                )
