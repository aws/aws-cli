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
"""Keys read or removed from a copy of ``os.environ`` must be upper case.

On Windows ``os.environ`` upper-cases its keys, so ``os.environ.copy()``
is a plain dict with upper-case keys: ``env.pop('PSModulePath')`` finds
nothing there while ``os.environ.pop('PSModulePath')`` would.  Setting a
key is not flagged; only lookups, membership tests and removals are.

A name counts as a copy from the point it is assigned one
(``=``, an annotated ``=``, or ``:=``) until it is rebound to anything
else or deleted.  Tracking follows source order within one module,
class or function body (lambdas and comprehensions belong to the body
around them); it does not model branches or loops, does not follow
copies into nested functions, and does not see names bound by ``for``,
``with`` or function parameters.
"""

import ast

from review_checks.core import Rule, register

# dict methods whose first argument is a key that is looked up or removed.
_KEY_METHODS = frozenset(('get', 'pop', 'setdefault'))
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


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


def _environ_names(tree):
    """The dotted names that refer to ``os.environ`` in this module."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'os':
                    names.add(f'{alias.asname or "os"}.environ')
                elif alias.name.startswith('os.') and not alias.asname:
                    # ``import os.path`` binds ``os`` as well.
                    names.add('os.environ')
        elif isinstance(node, ast.ImportFrom) and node.module == 'os':
            for alias in node.names:
                if alias.name == 'environ':
                    names.add(alias.asname or 'environ')
    return names


def _scope_nodes(body):
    """The nodes of one scope, not descending into nested scopes."""
    stack = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, _SCOPES):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _is_copy_of(node, sources):
    """Whether ``node`` builds a plain dict copy of one of ``sources``:
    ``X.copy()``, ``copy.copy(X)``, ``dict(X)`` or ``{**X}``."""
    if isinstance(node, ast.Call) and not node.keywords:
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == 'copy'
            and not node.args
        ):
            return _dotted(func.value) in sources
        if (
            isinstance(func, ast.Name)
            and func.id == 'dict'
            and len(node.args) == 1
        ):
            return _dotted(node.args[0]) in sources
        if _dotted(func) == 'copy.copy' and len(node.args) == 1:
            return _dotted(node.args[0]) in sources
    if isinstance(node, ast.Dict) and node.keys and node.keys[0] is None:
        return _dotted(node.values[0]) in sources
    return False


def _target_names(target):
    """The dotted names bound by an assignment or ``del`` target."""
    if isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _target_names(element)
    elif isinstance(target, ast.Starred):
        yield from _target_names(target.value)
    else:
        name = _dotted(target)
        if name:
            yield name


def _binding(node):
    """``[(name, value), ...]`` when ``node`` rebinds names, else None.
    ``value`` is None for ``del`` and for tuple unpacking, which never
    bind a copy."""
    if isinstance(node, ast.Assign):
        targets = node.targets
        value = node.value
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        targets = [node.target]
        value = node.value
    elif isinstance(node, ast.NamedExpr):
        targets = [node.target]
        value = node.value
    elif isinstance(node, ast.Delete):
        targets = node.targets
        value = None
    else:
        return None
    names = []
    for target in targets:
        single = isinstance(target, (ast.Name, ast.Attribute))
        for name in _target_names(target):
            names.append((name, value if single else None))
    return names


def _string_key(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


@register
class EnvironCopyUpperCaseKeys(Rule):
    id = 'environ-copy-upper-case-keys'
    title = 'Look up and remove keys of an os.environ copy in upper case'
    why = (
        'On Windows os.environ.copy() has upper-case keys, so a lookup such '
        "as env.pop('PSModulePath') silently misses there (#10845)."
    )
    source = (
        'https://github.com/aws/aws-cli/pull/10672#discussion_r4274678494',
    )
    scope = ('**',)
    python = True

    def check(self, ctx):
        environ = _environ_names(ctx.tree)
        if not environ:
            return
        scopes = [ctx.tree.body]
        for node in ast.walk(ctx.tree):
            if isinstance(node, _SCOPES):
                scopes.append(node.body)
        for body in scopes:
            yield from self._check_scope(ctx, body, environ)

    def _check_scope(self, ctx, body, environ):
        # Bindings take effect where their statement or expression ends,
        # so ``env = env.get(...)`` still checks the old ``env``.
        events = []
        for node in _scope_nodes(body):
            binding = _binding(node)
            if binding is not None:
                end = (node.end_lineno, node.end_col_offset, 1)
                events.append((end, binding))
            if isinstance(node, (ast.Subscript, ast.Call, ast.Compare)):
                events.append(((node.lineno, node.col_offset, 0), node))
        events.sort(key=lambda event: event[0])
        copies = set()
        for _, event in events:
            if isinstance(event, list):
                sources = environ | copies
                for name, value in event:
                    if value is not None and _is_copy_of(value, sources):
                        copies.add(name)
                    else:
                        copies.discard(name)
                continue
            hit = self._lookup(event, copies)
            if hit is None:
                continue
            where, key = hit
            if key != key.upper():
                yield ctx.violation(
                    where,
                    f'key {key!r} of an os.environ copy is upper case on '
                    f'Windows; use {key.upper()!r} or compare with .upper()',
                )

    def _lookup(self, node, copies):
        """``(node, key)`` when ``node`` reads, tests or removes a string
        key of one of ``copies``."""
        if isinstance(node, ast.Subscript) and not isinstance(
            node.ctx, ast.Store
        ):
            key = _string_key(node.slice)
            if key is not None and _dotted(node.value) in copies:
                return node, key
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr in _KEY_METHODS
                and node.args
                and _dotted(func.value) in copies
            ):
                key = _string_key(node.args[0])
                if key is not None:
                    return node, key
        elif isinstance(node, ast.Compare):
            key = _string_key(node.left)
            if (
                key is not None
                and len(node.ops) == 1
                and isinstance(node.ops[0], (ast.In, ast.NotIn))
                and _dotted(node.comparators[0]) in copies
            ):
                return node, key
        return None
