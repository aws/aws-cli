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
import functools
import os
import re

from review_checks.core import Rule, register

# The checkout this rule lives in: scripts/review_checks/rules/<this file>.
_REPO_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 3)
)


# awscli/__init__.py makes the top-level names alias the vendored forks.
_VENDORED_ALIASES = ('botocore', 's3transfer')


def _canonical(module):
    """``module`` spelled through ``awscli`` if it is a vendored fork."""
    if module and module.split('.')[0] in _VENDORED_ALIASES:
        return f'awscli.{module}'
    return module


def _spellings(module):
    """Every dotted name ``module`` is importable by: ``botocore.x`` and
    ``awscli.botocore.x`` are the same module (likewise s3transfer)."""
    canonical = _canonical(module)
    short = canonical[len('awscli.') :]
    if short.split('.')[0] in _VENDORED_ALIASES:
        return [canonical, short]
    return [canonical]


def _is_plain_module(module):
    """True if ``module`` is a first-party ``.py`` file (not a package),
    so every name read from it can be imported with ``from``."""
    if not module:
        return False
    module = _canonical(module)
    path = os.path.join(_REPO_ROOT, *module.split('.')) + '.py'
    return os.path.isfile(path)


def _absolute(path, node):
    """The absolute module an ``ImportFrom`` in ``path`` reads from."""
    if not node.level:
        return node.module
    package = path[: -len('.py')].split('/')[:-1]
    if node.level > 1:
        package = package[: -(node.level - 1)]
    if not package:
        return None
    return '.'.join(package + ([node.module] if node.module else []))


@functools.cache
def _test_sources():
    """The text of every test file, joined; used to spot patch targets."""
    chunks = []
    tests = os.path.join(_REPO_ROOT, 'tests')
    for dirpath, _, filenames in os.walk(tests):
        for name in filenames:
            if name.endswith('.py'):
                full = os.path.join(dirpath, name)
                with open(full, encoding='utf-8', errors='replace') as f:
                    chunks.append(f.read())
    return '\n'.join(chunks)


def _is_patched(module, name, sources=None):
    """True if a test may patch ``module.name``: by its dotted path in a
    string (or an f-string ending in ``}.name``), or by attribute name via
    ``patch.object``/``setattr``.  Code reading ``module.name`` sees such
    a patch and a from-import would not.  ``sources`` defaults to the
    repo's test files."""
    if sources is None:
        sources = _test_sources()
    dotted = re.escape(f'{module}.{name}')
    if re.search(rf'[\'"]{dotted}[\'"]', sources):
        return True
    if re.search(rf'\}}\.{re.escape(name)}[\'"]', sources):
        return True
    by_name = rf'(?:patch\.object|setattr)\(\s*[\w.]+,\s*[\'"]{name}[\'"]'
    return re.search(by_name, sources) is not None


def _is_patched_through(module, name, sources=None):
    """True if a test patches an attribute reached through ``module.name``
    by dotted path, e.g. ``patch('pkg.mod.name.attr')``.  That only works
    while ``module`` keeps ``name`` bound, so the import must stay."""
    if sources is None:
        sources = _test_sources()
    dotted = re.escape(f'{module}.{name}.')
    return re.search(rf'[\'"]{dotted}', sources) is not None


def _module_level_bindings(body):
    """``(name, stmt)`` for each name bound at module level (including
    inside ``if``/``try``) by ``def``, ``class``, assignments and imports."""
    for stmt in body:
        if isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            yield stmt.name, stmt
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = getattr(stmt, 'targets', None) or [stmt.target]
            for target in targets:
                for node in ast.walk(target):
                    if isinstance(node, ast.Name):
                        yield node.id, stmt
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                yield alias.asname or alias.name.split('.')[0], stmt
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                yield alias.asname or alias.name, stmt
        elif isinstance(stmt, (ast.If, ast.Try)):
            for field in ('body', 'orelse', 'finalbody'):
                yield from _module_level_bindings(getattr(stmt, field, []))
            for handler in getattr(stmt, 'handlers', []):
                yield from _module_level_bindings(handler.body)


def _module_level_imports(body):
    """Imports run at module level, including inside ``if``/``try``."""
    for stmt in body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            yield stmt
        elif isinstance(stmt, (ast.If, ast.Try)):
            for field in ('body', 'orelse', 'finalbody'):
                yield from _module_level_imports(getattr(stmt, field, []))
            for handler in getattr(stmt, 'handlers', []):
                yield from _module_level_imports(handler.body)


def _attribute_chain(node, parents):
    """For a ``Name``, the outermost ``Attribute`` built on it and the
    dotted names read, e.g. ``a.b.c`` gives (that node, ['a', 'b', 'c'])."""
    names = [node.id]
    while isinstance(parents.get(node), ast.Attribute):
        node = parents[node]
        names.append(node.attr)
    return node, names


@register
class OneImportStylePerModule(Rule):
    id = 'one-import-style-per-module'
    title = (
        'Do not import a module both as a module and with from-import '
        'just to read one more name'
    )
    scope = ('**/*.py',)

    def check(self, ctx):
        tree = ctx.tree
        objects = []  # (import node, bound name, module, dotted prefix)
        from_imported = {}  # canonical module -> first from-import line
        for node in _module_level_imports(tree.body):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        objects.append(
                            (node, alias.asname, alias.name, [alias.asname])
                        )
                    else:
                        parts = alias.name.split('.')
                        objects.append((node, parts[0], alias.name, parts))
                continue
            module = _absolute(ctx.path, node)
            if not module:
                continue
            for alias in node.names:
                submodule = f'{module}.{alias.name}'
                if alias.name != '*' and _is_plain_module(submodule):
                    bound = alias.asname or alias.name
                    objects.append((node, bound, submodule, [bound]))
                else:
                    from_imported.setdefault(_canonical(module), node.lineno)
        candidates = [
            o
            for o in objects
            if _canonical(o[2]) in from_imported and _is_plain_module(o[2])
        ]
        if not candidates:
            return
        own_module = ctx.path[: -len('.py')].replace('/', '.')
        if own_module.endswith('.__init__'):
            own_module = own_module[: -len('.__init__')]
        parents = {}
        names = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent
            if isinstance(parent, ast.Name):
                names.setdefault(parent.id, []).append(parent)
        bindings = {}
        for name, stmt in _module_level_bindings(tree.body):
            bindings.setdefault(name, []).append(stmt)
        for node, bound, module, prefix in candidates:
            read = self._single_name_read(
                names.get(bound, ()), prefix, parents
            )
            if read is None:
                continue
            if any(
                not self._imports_itself(stmt, read, module, ctx.path)
                for stmt in bindings.get(read, ())
            ):
                continue  # A from-import of ``read`` would clash.
            if any(_is_patched(m, read) for m in _spellings(module)):
                continue
            if _is_patched(own_module, bound):
                continue  # A test replaces the module object itself.
            if _is_patched_through(own_module, bound):
                continue  # A test patches through the module object.
            line = from_imported[_canonical(module)]
            yield ctx.violation(
                node,
                f'{module} is imported as a module only to read {read}, '
                f'and also with from-import on line {line}; add {read} to '
                'that from-import and drop the module import',
            )

    @staticmethod
    def _imports_itself(stmt, name, module, path):
        """True if ``stmt`` is ``from module import name`` (no ``as``), the
        binding the suggested fix would use, so it is not a clash."""
        return (
            isinstance(stmt, ast.ImportFrom)
            and _canonical(_absolute(path, stmt)) == _canonical(module)
            and any(a.name == name and a.asname is None for a in stmt.names)
        )

    @staticmethod
    def _single_name_read(uses, prefix, parents):
        """The one attribute name the module object is used to read, or
        None if it is unused, used bare (passed to ``patch.object``,
        ``setattr`` and the like), assigned, or used to read several
        names or a dunder."""
        read = set()
        for use in uses:
            outer, chain = _attribute_chain(use, parents)
            if len(chain) == 1 or not isinstance(use.ctx, ast.Load):
                return None  # Used bare or rebound.
            if chain[: len(prefix)] != prefix:
                # ``import a.b`` also binds ``a``, used here for ``a.c``.
                return None
            if len(chain) == len(prefix):
                return None
            attr = chain[len(prefix)]
            if len(chain) == len(prefix) + 1 and not isinstance(
                outer.ctx, ast.Load
            ):
                return None  # ``module.name = ...`` or ``del module.name``
            if attr.startswith('__') and attr.endswith('__'):
                return None
            read.add(attr)
        return read.pop() if len(read) == 1 else None
