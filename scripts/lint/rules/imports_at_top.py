# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import os

from lint.astutil import (
    FUNCTION_NODES,
    SCOPE_NODES,
    ancestors,
    in_import_guard,
    in_platform_guard,
    parent_map,
)
from lint.core import AstRule, register


def _module_level_imports(tree):
    """Imports executed at import time: module body, including inside
    module-level if/try/with blocks, but not inside defs or classes."""
    out = []
    todo = list(tree.body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            out.append(node)
        elif not isinstance(node, SCOPE_NODES):
            todo.extend(
                c for c in ast.iter_child_nodes(node) if isinstance(c, ast.AST)
            )
    return out


def _import_pairs(node):
    """(module, name) pairs.  ``import a.b`` -> ('a.b', None)."""
    if isinstance(node, ast.Import):
        return [(a.name, None) for a in node.names]
    module = ('.' * (node.level or 0)) + (node.module or '')
    return [(module, a.name) for a in node.names]


def _top_package(module):
    if module.startswith('.'):
        return None
    return module.split('.')[0]


def _is_submodule(root, module, name):
    """True if ``from module import name`` imports a submodule, which is
    a deliberate lazy load (or cycle break) even when ``module`` itself
    is already imported.  Without a repo root (in-memory snippets) the
    name is assumed not to be a submodule."""
    if root is None:
        return False
    base = os.path.join(root, *module.split('.'), name)
    return os.path.isdir(base) or os.path.isfile(base + '.py')


def _manipulates_modules(func):
    for node in ast.walk(func):
        if isinstance(node, ast.Attribute):
            if node.attr in ('reload', 'import_module') or (
                node.attr == 'modules'
                and isinstance(node.value, ast.Name)
                and node.value.id == 'sys'
            ):
                return True
        if isinstance(node, ast.Name) and node.id in (
            'reload',
            'import_module',
        ):
            return True
    return False


@register
class ImportsAtTopUnlessLazy(AstRule):
    id = 'imports-at-top-unless-lazy'
    title = (
        'Imports go at module top; function-level imports in awscli/ '
        'must be deliberate lazy loads'
    )
    rationale = (
        'Reviewers ask to hoist imports out of test bodies and branches '
        '(PR 10013 `from pathlib import Path` in a test; PR 10101). In '
        'awscli/ function-level imports are allowed for lazy loading '
        '(#10363) but are redundant when the module already imports the '
        'same thing at top level (PR 10231 logs/ui.py).'
    )
    evidence_prs = (10013, 10101, 10024, 10231)
    scope = ('tests/**/*.py', 'awscli/**/*.py')
    exclude = ('awscli/botocore/vendored/**',)
    noqa_codes = ('PLC0415',)
    fix = 'move the import to the top of the module'

    def check(self, ctx):
        tree = ctx.tree
        parents = parent_map(tree)
        is_test = ctx.path.startswith('tests/')
        top = _module_level_imports(tree)
        top_pairs = set()
        top_packages = set()
        for node in top:
            for module, name in _import_pairs(node):
                top_pairs.add((module, name))
                pkg = _top_package(module)
                if pkg and pkg != 'awscli':
                    top_packages.add(pkg)
        top_modules = {m for m, _ in top_pairs}
        top_ids = {id(n) for n in top}
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            if id(node) in top_ids:
                continue
            if isinstance(node, ast.ImportFrom) and (
                node.module == '__future__'
            ):
                continue
            if in_import_guard(node, parents):
                continue
            if in_platform_guard(node, parents):
                continue
            func = None
            for anc in ancestors(node, parents):
                if isinstance(anc, FUNCTION_NODES):
                    func = anc
            if func is not None and _manipulates_modules(func):
                continue
            pairs = _import_pairs(node)
            label = _label(node)
            if is_test:
                yield ctx.violation(
                    node,
                    f'PLC0415 `{label}` should be at the top of the ' 'module',
                    key=f'PLC0415:{label}',
                )
                continue
            dup = [p for p in pairs if p in top_pairs]
            if dup:
                yield ctx.violation(
                    node,
                    f'`{label}` is already imported at module level; '
                    'this function-level import is redundant',
                    fix='delete this import and use the module-level one',
                    key=f'dup:{label}',
                )
                continue
            same_module = [
                (m, n)
                for m, n in pairs
                if n is not None
                and m in top_modules
                and m.startswith('awscli.')
                and not _is_submodule(ctx.root, m, n)
            ]
            if same_module:
                module = same_module[0][0]
                yield ctx.violation(
                    node,
                    f'`{label}`: `{module}` is already imported at module '
                    'level, so this lazy import saves nothing',
                    fix='add the name to the module-level import',
                    key=f'mod:{label}',
                )
                continue
            pkgs = {_top_package(m) for m, _ in pairs} - {None, 'awscli'}
            hit = sorted(pkgs & top_packages)
            if hit:
                yield ctx.violation(
                    node,
                    f'`{label}`: package `{hit[0]}` is already imported at '
                    'module level, so this lazy import saves nothing',
                    key=f'pkg:{label}',
                )


def _label(node):
    try:
        return ast.unparse(node)
    except Exception:
        return 'import'
