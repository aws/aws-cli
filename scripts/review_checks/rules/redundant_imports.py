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
import os

from review_checks.core import Rule, register

# The checkout this rule lives in: scripts/review_checks/rules/<this file>.
_REPO_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 3)
)


def _package_of(path):
    """The dotted package a repo-relative ``.py`` path belongs to."""
    parts = path[: -len('.py')].split('/')
    return parts[:-1]


def _absolute(ctx, node):
    """The absolute module name an ``ImportFrom`` reads from, or None."""
    if not node.level:
        return node.module
    package = _package_of(ctx.path)
    if node.level > 1:
        package = package[: -(node.level - 1)]
    if not package:
        return None
    return '.'.join(package + ([node.module] if node.module else []))


def _is_plain_module(module):
    """True if ``module`` is a first-party ``.py`` file, so nothing
    imported from it can be a submodule."""
    if not module or not module.startswith('awscli.'):
        return False
    path = os.path.join(_REPO_ROOT, *module.split('.')) + '.py'
    return os.path.isfile(path)


def _may_be_submodule(module, name):
    # Module names are lowercase (PEP 8), so a name with a capital letter
    # is a class or constant.  A lowercase name may be a submodule that
    # ``from module import name`` loads lazily, unless the module is a
    # plain file.
    return name == name.lower() and not _is_plain_module(module)


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _own_nodes(func):
    """The nodes in ``func``'s body, not descending into nested functions
    (``ast.walk`` reaches those on their own)."""
    stack = list(func.body)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _FUNCTIONS):
            stack.extend(ast.iter_child_nodes(node))


@register
class NoRedundantFunctionImports(Rule):
    id = 'no-redundant-function-imports'
    title = (
        'Do not re-import inside a function a module the file already '
        'imports at the top'
    )
    scope = ('awscli/**/*.py',)

    def check(self, ctx):
        top = self._top_level_modules(ctx)
        if not top:
            return
        for func in ast.walk(ctx.tree):
            if not isinstance(func, _FUNCTIONS):
                continue
            for node in _own_nodes(func):
                violation = self._check_import(ctx, top, node)
                if violation:
                    yield violation

    def _top_level_modules(self, ctx):
        """Map each module the file imports unconditionally at module
        level to the line of its first import."""
        top = {}
        for stmt in ctx.tree.body:
            if isinstance(stmt, ast.Import):
                modules = [alias.name for alias in stmt.names]
            elif isinstance(stmt, ast.ImportFrom):
                modules = [_absolute(ctx, stmt)]
            else:
                continue
            for module in modules:
                if module:
                    top.setdefault(module, stmt.lineno)
        return top

    def _check_import(self, ctx, top, node):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in top:
                    return self._violation(ctx, node, alias.name, top)
        elif isinstance(node, ast.ImportFrom):
            module = _absolute(ctx, node)
            if module in top and not any(
                _may_be_submodule(module, alias.name) for alias in node.names
            ):
                return self._violation(ctx, node, module, top)
        return None

    def _violation(self, ctx, node, module, top):
        return ctx.violation(
            node,
            f'`{module}` is already imported at the top of the file '
            f'(line {top[module]}); use that import here',
        )
