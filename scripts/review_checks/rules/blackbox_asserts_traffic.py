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

from review_checks.core import Rule, register

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
# How many assignments / helper returns to follow from a run_cli env.
_MAX_DEPTH = 8


def _call_name(call):
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _os_environ_names(tree):
    """Names the module binds to the ``os`` module and to ``os.environ``
    (``import os as X`` / ``from os import environ as Y``)."""
    modules, environs = {'os'}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'os' and alias.asname:
                    modules.add(alias.asname)
        elif isinstance(node, ast.ImportFrom) and node.module == 'os':
            for alias in node.names:
                if alias.name == 'environ':
                    environs.add(alias.asname or alias.name)
    return modules, environs


def _is_os_environ(node, modules, environs):
    if isinstance(node, ast.Name):
        return node.id in environs and isinstance(node.ctx, ast.Load)
    return (
        isinstance(node, ast.Attribute)
        and node.attr == 'environ'
        and isinstance(node.value, ast.Name)
        and node.value.id in modules
    )


def _parents(tree):
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _reads_one_variable(node, parents):
    """``os.environ.get(...)``, ``os.environ[...]`` and ``... in
    os.environ`` read single variables, which is fine."""
    parent = parents.get(node)
    if isinstance(parent, ast.Subscript) and parent.value is node:
        return True
    if isinstance(parent, ast.Compare):
        return True
    return (
        isinstance(parent, ast.Attribute)
        and parent.attr == 'get'
        and isinstance(parents.get(parent), ast.Call)
        and parents[parent].func is parent
    )


def _assignments(scope):
    """Name -> expressions assigned to it (or merged into it with
    ``.update()`` / ``|=``) anywhere in ``scope``."""
    out = {}
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out.setdefault(target.id, []).append(node.value)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            if isinstance(node.target, ast.Name) and node.value is not None:
                out.setdefault(node.target.id, []).append(node.value)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ('update', 'setdefault')
            and isinstance(node.func.value, ast.Name)
        ):
            values = list(node.args) + [kw.value for kw in node.keywords]
            out.setdefault(node.func.value.id, []).extend(values)
    return out


def _returns(func):
    for node in ast.walk(func):
        if isinstance(node, (ast.Return, ast.Yield)) and node.value:
            yield node.value


class _EnvResolver:
    """Decides whether a run_cli env expression copies os.environ,
    following local names, module-level names and module-level helper
    functions (pytest fixtures included) defined in the same file."""

    def __init__(self, tree, parents):
        self.parents = parents
        self.module_assigns = {}
        self.functions = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions[node.name] = node
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                for name, values in _assignments(node).items():
                    self.module_assigns.setdefault(name, []).extend(values)
        self._function_assigns = {}
        self.os_modules, self.os_environs = _os_environ_names(tree)

    def assigns_of(self, func):
        if func not in self._function_assigns:
            self._function_assigns[func] = _assignments(func)
        return self._function_assigns[func]

    def _from_function(self, func, depth, seen):
        assigns = self.assigns_of(func)
        return any(
            self.leaks(value, assigns, depth + 1, seen)
            for value in _returns(func)
        )

    def leaks(self, expr, assigns, depth=0, seen=frozenset()):
        if depth > _MAX_DEPTH:
            return False
        for node in ast.walk(expr):
            if _is_os_environ(
                node, self.os_modules, self.os_environs
            ) and not _reads_one_variable(node, self.parents):
                return True
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                if node.id in seen:
                    continue
                inner = seen | {node.id}
                if node.id in assigns:
                    values = assigns[node.id]
                elif node.id in self.module_assigns:
                    values = self.module_assigns[node.id]
                elif node.id in self.functions:
                    # A fixture parameter or a helper called by name.
                    if self._from_function(
                        self.functions[node.id], depth, inner
                    ):
                        return True
                    continue
                else:
                    continue
                if any(
                    self.leaks(v, assigns, depth + 1, inner) for v in values
                ):
                    return True
        return False


def _env_argument(call):
    for kw in call.keywords:
        if kw.arg == 'env':
            return kw.value
    if len(call.args) >= 3:
        return call.args[2]
    return None


def _enclosing_function(node, parents):
    node = parents.get(node)
    while node is not None and not isinstance(node, _FUNCTIONS):
        node = parents.get(node)
    return node


def _server_name(item):
    """The name bound to the server in ``mock_server() as (server, ...)``,
    or None when the server is not bound to a usable name."""
    target = item.optional_vars
    if isinstance(target, (ast.Tuple, ast.List)) and target.elts:
        target = target.elts[0]
    else:
        return None
    if isinstance(target, ast.Name) and target.id != '_':
        return target.id
    return None


def _parameter_for(func, call, name, skip=0):
    """The parameter of ``func`` that receives ``name`` in ``call``;
    ``skip`` drops leading parameters bound implicitly (self / cls)."""
    params = (func.args.posonlyargs + func.args.args)[skip:]
    for index, arg in enumerate(call.args):
        if isinstance(arg, ast.Name) and arg.id == name:
            return params[index].arg if index < len(params) else None
    for kw in call.keywords:
        if isinstance(kw.value, ast.Name) and kw.value.id == name:
            return kw.arg
    return None


def _enclosing_class(node, parents):
    node = parents.get(node)
    while node is not None and not isinstance(node, ast.ClassDef):
        node = parents.get(node)
    return node


def _is_staticmethod(func):
    return any(
        isinstance(d, ast.Name) and d.id == 'staticmethod'
        for d in func.decorator_list
    )


def _helper_for(call, functions, parents):
    """The same-module helper ``call`` invokes and how many leading
    parameters it binds implicitly: a module function called by name, or
    a method of the enclosing class called as ``self.x()`` / ``cls.x()``."""
    func = call.func
    if isinstance(func, ast.Name) and func.id in functions:
        return functions[func.id], 0
    if not (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in ('self', 'cls')
    ):
        return None, 0
    klass = _enclosing_class(call, parents)
    if klass is None:
        return None, 0
    for node in klass.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == func.attr
        ):
            return node, 0 if _is_staticmethod(node) else 1
    return None, 0


def _reads_requests(scope, name, functions, parents, depth=0):
    """Whether ``scope`` reads ``<name>.requests``, directly or through a
    helper of the same module (a module function, or a method of the
    enclosing class) that it passes ``name`` to."""
    if depth > _MAX_DEPTH:
        return False
    for node in ast.walk(scope):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == 'requests'
            and isinstance(node.ctx, ast.Load)
            and isinstance(node.value, ast.Name)
            and node.value.id == name
        ):
            return True
        if isinstance(node, ast.Call):
            helper, skip = _helper_for(node, functions, parents)
            if helper is None:
                continue
            param = _parameter_for(helper, node, name, skip)
            if param and _reads_requests(
                helper, param, functions, parents, depth + 1
            ):
                return True
    return False


@register
class BlackboxAssertsTraffic(Rule):
    id = 'blackbox-asserts-traffic'
    title = (
        'Blackbox tests read server.requests and never copy os.environ '
        'into a run_cli env'
    )
    scope = ('tests/blackbox/**/*.py',)

    def check(self, ctx):
        tree = ctx.tree
        parents = _parents(tree)
        resolver = _EnvResolver(tree, parents)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) == 'run_cli':
                yield from self._check_env(ctx, node, parents, resolver)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                yield from self._check_server(
                    ctx, node, parents, tree, resolver.functions
                )

    def _check_env(self, ctx, call, parents, resolver):
        env = _env_argument(call)
        if env is None:
            return
        func = _enclosing_function(call, parents)
        assigns = resolver.assigns_of(func) if func is not None else {}
        if resolver.leaks(env, assigns):
            yield ctx.violation(
                call,
                'run_cli env is built from os.environ, so real '
                'credentials, profiles and endpoint settings reach the CLI '
                'under test; start from cli_env(proxy) or a dict literal',
            )

    def _check_server(self, ctx, with_node, parents, tree, functions):
        for item in with_node.items:
            expr = item.context_expr
            if not (
                isinstance(expr, ast.Call)
                and _call_name(expr) == 'mock_server'
            ):
                continue
            name = _server_name(item)
            scope = _enclosing_function(with_node, parents) or tree
            if name is None or not _reads_requests(
                scope, name, functions, parents
            ):
                shown = name or 'server'
                yield ctx.violation(
                    with_node,
                    f'opens mock_server() but never reads {shown}.requests, '
                    'so the test would pass even if the CLI bypassed the '
                    f'stub; assert on {shown}.requests (for example '
                    f'`assert not {shown}.requests` when no call is '
                    'expected)',
                )
