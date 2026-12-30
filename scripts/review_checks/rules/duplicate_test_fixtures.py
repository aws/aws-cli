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
import copy
import os

from review_checks.core import Rule, register
from review_checks.engine import discover, find_root, read_text


def _is_fixture_decorator(dec):
    target = dec.func if isinstance(dec, ast.Call) else dec
    return ast.unparse(target) in ('pytest.fixture', 'fixture')


def _is_autouse(func):
    for dec in func.decorator_list:
        if isinstance(dec, ast.Call) and _is_fixture_decorator(dec):
            for kw in dec.keywords:
                if kw.arg == 'autouse':
                    return not (
                        isinstance(kw.value, ast.Constant)
                        and kw.value.value is False
                    )
    return False


def _fixtures(tree):
    """``(func, in_class)`` of the fixture functions at module level or
    directly in a class."""
    scopes = [(tree.body, False)]
    scopes += [
        (n.body, True) for n in tree.body if isinstance(n, ast.ClassDef)
    ]
    for body, in_class in scopes:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(map(_is_fixture_decorator, node.decorator_list)):
                    yield node, in_class


def _args_key(func, in_class):
    """The arguments, without the leading ``self`` or ``cls`` of a
    fixture defined in a class, so that a method copy of a module-level
    fixture matches it.  A body that uses ``self`` still differs."""
    args = func.args
    positional = args.posonlyargs + args.args
    if in_class and positional and positional[0].arg in ('self', 'cls'):
        args = copy.copy(args)
        if args.posonlyargs:
            args.posonlyargs = args.posonlyargs[1:]
        else:
            args.args = args.args[1:]
    return ast.dump(args)


def _is_simple_value(node):
    """A name, attribute, literal, or a call of one with no arguments,
    such as ``mock.Mock()`` or ``{'InstanceIds': ['i-123']}``."""
    if isinstance(node, ast.Call):
        return (
            not node.args
            and not node.keywords
            and isinstance(node.func, (ast.Name, ast.Attribute))
        )
    if isinstance(node, (ast.Name, ast.Attribute)):
        return True
    try:
        ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False
    return True


def _is_trivial(body):
    """A body not worth sharing: ``pass``, or returning or yielding a
    simple value, which is clearer inline than imported from elsewhere."""
    if len(body) != 1:
        return not body
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Return):
        value = stmt.value
    elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Yield):
        value = stmt.value.value
    else:
        return False
    return value is None or _is_simple_value(value)


def fixture_key(func, in_class=False):
    """What makes two fixtures the same: name, decorators, arguments
    (less a leading ``self`` or ``cls`` in a class) and body (docstring
    ignored).

    None for trivial bodies, and for autouse fixtures: a copy of those in
    each module that wants it is deliberate, since moving it to a
    conftest.py would apply it to every test below that directory.
    """
    if _is_autouse(func):
        return None
    body = func.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if _is_trivial(body):
        return None
    parts = [func.name, _args_key(func, in_class)]
    parts += [ast.dump(d) for d in func.decorator_list]
    parts += [ast.dump(stmt) for stmt in body]
    return '\n'.join(parts)


def group_of(path):
    """``tests/<tier>/<subdir>``: fixtures are only compared within one
    tier subdirectory, never across tiers or with top-level modules."""
    parts = path.split('/')
    if len(parts) < 4 or parts[0] != 'tests':
        return None
    return '/'.join(parts[:3])


@register
class NoDuplicateTestFixtures(Rule):
    id = 'no-duplicate-test-fixtures'
    title = 'A fixture is not copy-pasted across test modules'
    scope = ('tests/**/test_*.py', 'tests/**/conftest.py')

    _index_cache = None

    def files(self):
        """``(path, text)`` of every in-scope file of the checkout."""
        root = find_root(os.getcwd())
        for path in discover(root):
            if not self.applies_to(path):
                continue
            full = os.path.join(root, *path.split('/'))
            if os.path.isfile(full) and not os.path.islink(full):
                text = read_text(full)
                if text is not None:
                    yield path, text

    def _index(self):
        """{group: {key: [(path, line)]}}, built on first use; the files
        do not change during a run."""
        if self._index_cache is None:
            index = {}
            for path, text in self.files():
                group = group_of(path)
                if group is None:
                    continue
                try:
                    tree = ast.parse(text.encode('utf-8', 'surrogateescape'))
                except (SyntaxError, ValueError):
                    continue
                for func, in_class in _fixtures(tree):
                    key = fixture_key(func, in_class)
                    if key is not None:
                        index.setdefault(group, {}).setdefault(key, []).append(
                            (path, func.lineno)
                        )
            self._index_cache = index
        return self._index_cache

    def check(self, ctx):
        group = group_of(ctx.path)
        if group is None:
            return
        index = self._index().get(group, {})
        for func, in_class in _fixtures(ctx.tree):
            key = fixture_key(func, in_class)
            if key is None:
                continue
            others = sorted(
                (p, line)
                for p, line in index.get(key, ())
                if (p, line) != (ctx.path, func.lineno)
            )
            if not others:
                continue
            listed = ', '.join(f'{p}:{line}' for p, line in others)
            yield ctx.violation(
                func,
                f'fixture `{func.name}` is also defined, identically, at '
                f'{listed}; define it once in a shared conftest.py',
            )
