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

_UNITTEST_SKIPS = ('skip', 'skipIf', 'skipUnless')

# Fully qualified names of decorators that apply a unittest skip.
_SKIP_DECORATORS = frozenset(
    [f'unittest.{name}' for name in _UNITTEST_SKIPS]
    + [
        'awscli.testutils.skip_if_windows',
        'awscli.testutils.if_windows',
        'awscli.testutils.skip_if_case_sensitive',
        'tests.utils.botocore.skip_if_windows',
        'tests.utils.botocore.skip_unless_has_memory_collection',
        'tests.utils.s3transfer.skip_if_windows',
        'tests.utils.s3transfer.skip_if_using_serial_implementation',
        'tests.utils.s3transfer.requires_crt',
    ]
)

# Re-exports: a qualified name starting with a key is the same object as
# the value with that prefix.
_REEXPORTS = {
    'awscli.testutils.unittest': 'unittest',
    'tests.unittest': 'unittest',
    'tests.utils.botocore.unittest': 'unittest',
    'tests.utils.s3transfer.unittest': 'unittest',
    'tests.skip_if_windows': 'awscli.testutils.skip_if_windows',
    'tests.if_windows': 'awscli.testutils.if_windows',
    'tests.requires_crt': 'tests.utils.s3transfer.requires_crt',
    'tests.skip_if_using_serial_implementation': (
        'tests.utils.s3transfer.skip_if_using_serial_implementation'
    ),
}


def _dotted(node):
    """``'a.b.c'`` for a Name/Attribute chain, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return '.'.join(reversed(parts))


def _package(path):
    """The package of the module (or ``__init__.py``) at ``path``, as a
    list of names; used to resolve relative imports."""
    return path.split('/')[:-1]


def _module_name(path):
    module = '.'.join(_package(path) + [path.split('/')[-1][: -len('.py')]])
    if module.endswith('.__init__'):
        module = module[: -len('.__init__')]
    return module


def _import_from_module(node, package):
    """The absolute module an ``ImportFrom`` imports from, or None when a
    relative import climbs past the top package."""
    if not node.level:
        return node.module
    if node.level > len(package):
        return None
    base = package[: len(package) - node.level + 1]
    return '.'.join(base + [node.module] if node.module else base)


def _scope_statements(body):
    """The statements of a scope, in order, including those nested in
    ``if``/``try``/``with``/loop blocks but not in functions or classes."""
    for stmt in body:
        yield stmt
        if isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            continue
        for field in ('body', 'orelse', 'finalbody'):
            yield from _scope_statements(getattr(stmt, field, None) or [])
        for handler in getattr(stmt, 'handlers', None) or []:
            yield from _scope_statements(handler.body)


def _bind_scope(body, outer, path, prefix):
    """``outer`` plus the names bound by the statements of one scope.

    Imports map to their qualified names.  Functions map to
    ``<prefix>.<name>``, so a helper is recognized in the module that
    defines it.  ``NAME = <skip decorator>`` (or a call of one) maps
    ``NAME`` to that decorator, so a skip saved in a variable is
    recognized; any other assignment shadows the outer binding.
    """
    package = _package(path)
    names = dict(outer)
    for stmt in _scope_statements(body):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname:
                    names[alias.asname] = alias.name
                else:
                    top = alias.name.split('.')[0]
                    names[top] = top
        elif isinstance(stmt, ast.ImportFrom):
            module = _import_from_module(stmt, package)
            for alias in stmt.names:
                if alias.name == '*':
                    continue
                bound = alias.asname or alias.name
                if module is None:
                    names.pop(bound, None)
                else:
                    names[bound] = f'{module}.{alias.name}'
        elif isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            names[stmt.name] = f'{prefix}.{stmt.name}'
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = (
                stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            )
            _, qualified = (
                _resolve(stmt.value, names) if stmt.value else (None, None)
            )
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                if qualified in _SKIP_DECORATORS:
                    names[target.id] = qualified
                else:
                    names[target.id] = f'{prefix}.{target.id}'
    return names


def _canonical(name):
    for prefix, target in _REEXPORTS.items():
        if name == prefix or name.startswith(prefix + '.'):
            return target + name[len(prefix) :]
    return name


def _resolve(node, imported):
    dotted = _dotted(node.func if isinstance(node, ast.Call) else node)
    if dotted is None:
        return None, None
    head, _, rest = dotted.partition('.')
    if head not in imported:
        return dotted, None
    qualified = imported[head] + ('.' + rest if rest else '')
    return dotted, _canonical(qualified)


def _plain_class_test(tree):
    """A function telling whether a module-level class name is a class
    that cannot be a TestCase."""
    classes = {
        node.name: node for node in tree.body if isinstance(node, ast.ClassDef)
    }
    memo = {}

    def is_plain(name, seen=frozenset()):
        if name not in memo:
            if name in seen or name not in classes:
                return False
            memo[name] = _bases_plain(
                classes[name], lambda base: is_plain(base, seen | {name})
            )
        return memo[name]

    return is_plain


def _bases_plain(cls, is_plain_name):
    """Whether every base of ``cls`` is ``object`` or a plain class."""
    if any(k.arg == 'metaclass' for k in cls.keywords):
        return False
    return all(
        isinstance(base, ast.Name)
        and (base.id == 'object' or is_plain_name(base.id))
        for base in cls.bases
    )


def _inherited_by_possible_test_case(tree, is_plain):
    """Names of classes that some class in the module which may be a
    ``TestCase`` inherits from, directly or through other classes.

    A skip on such a mixin or base does work: ``__unittest_skip__`` is
    inherited by the ``TestCase`` subclass.
    """
    bases_of = {}
    pending = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        base_names = [b.id for b in node.bases if isinstance(b, ast.Name)]
        bases_of.setdefault(node.name, []).extend(base_names)
        if not _bases_plain(node, is_plain):
            pending.extend(base_names)
    inherited = set()
    while pending:
        name = pending.pop()
        if name not in inherited:
            inherited.add(name)
            pending.extend(bases_of.get(name, ()))
    return inherited


@register
class UnittestSkipOnPlainClass(Rule):
    id = 'unittest-skip-on-plain-class'
    title = 'Do not use a unittest skip decorator on a non-TestCase class'
    scope = ('tests/**/*.py',)

    def check(self, ctx):
        tree = ctx.tree
        module = _module_name(ctx.path)
        is_plain = _plain_class_test(tree)
        inherited = _inherited_by_possible_test_case(tree, is_plain)
        yield from self._check_scope(
            ctx, tree.body, {}, module, is_plain, inherited
        )

    def _check_scope(self, ctx, body, outer, prefix, is_plain, inherited):
        names = _bind_scope(body, outer, ctx.path, prefix)
        for stmt in _scope_statements(body):
            if isinstance(stmt, ast.ClassDef):
                yield from self._check_class(
                    ctx, stmt, names, is_plain, inherited
                )
            if isinstance(
                stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                yield from self._check_scope(
                    ctx,
                    stmt.body,
                    names,
                    f'{prefix}.<locals>',
                    is_plain,
                    inherited,
                )

    def _check_class(self, ctx, node, names, is_plain, inherited):
        if not node.decorator_list or node.name in inherited:
            return
        if not _bases_plain(node, is_plain):
            return
        for decorator in node.decorator_list:
            written, qualified = _resolve(decorator, names)
            if qualified in _SKIP_DECORATORS:
                yield ctx.violation(
                    decorator,
                    f'{written} is a unittest skip, which pytest ignores '
                    f'on {node.name} because it is not a '
                    'unittest.TestCase; use a pytest mark (tests.markers '
                    'or pytest.mark.skipif) or subclass TestCase',
                )
