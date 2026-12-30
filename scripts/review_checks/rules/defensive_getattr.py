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

RECEIVERS = ('parsed_args', 'args')


def _arg_table_stmt(cls):
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        else:
            continue
        if any(
            isinstance(t, ast.Name) and t.id == 'ARG_TABLE' for t in targets
        ):
            return stmt
    return None


def _string_field(entry, key):
    for k, v in zip(entry.keys, entry.values):
        if (
            isinstance(k, ast.Constant)
            and k.value == key
            and isinstance(v, ast.Constant)
            and isinstance(v.value, str)
        ):
            return v.value
    return None


def _module_dicts(tree):
    """``{NAME: dict_node}`` for module-level ``NAME = {...}`` literals."""
    dicts = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        for target in targets:
            if not isinstance(target, ast.Name):
                continue
            if isinstance(value, ast.Dict):
                dicts[target.id] = value
            else:
                # A later non-literal rebinding makes the name unknown.
                dicts.pop(target.id, None)
    return dicts


def _arg_table_dests(cls, module_dicts):
    """Destinations of a literal ``ARG_TABLE = [{'name': ...}, ...]`` in
    the class body, or an empty set when the table is not a literal list.
    Entries may also be names of module-level dict literals of the same
    module; imported or computed entries are ignored."""
    stmt = _arg_table_stmt(cls)
    if stmt is None or not isinstance(stmt.value, ast.List):
        return set()
    dests = set()
    for entry in stmt.value.elts:
        if isinstance(entry, ast.Name):
            entry = module_dicts.get(entry.id)
        if isinstance(entry, ast.Dict):
            dest = _string_field(entry, 'dest') or _string_field(entry, 'name')
            if dest:
                dests.add(dest.replace('-', '_'))
    return dests


def _base_names(cls):
    for base in cls.bases:
        if isinstance(base, ast.Name):
            yield base.id
        elif isinstance(base, ast.Attribute):
            yield base.attr


def _getattr_target(node):
    """``(receiver, name)`` for ``getattr(parsed_args, 'name', ...)``."""
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == 'getattr'
        and len(node.args) >= 2
        and not node.keywords
    ):
        return None
    receiver, name = node.args[:2]
    if (
        isinstance(receiver, ast.Name)
        and receiver.id in RECEIVERS
        and isinstance(name, ast.Constant)
        and isinstance(name.value, str)
    ):
        return receiver.id, name.value
    return None


@register
class NoDefensiveGetattrOnParsedArgs(Rule):
    id = 'no-defensive-getattr-on-parsed-args'
    title = 'Read ARG_TABLE arguments as parsed_args.x, not with getattr'
    # Only methods of the class whose own literal ARG_TABLE defines the
    # name are checked: shared helpers (and parsed_globals) legitimately
    # see namespaces of other commands.  Classes subclassed in the same
    # module with a different ARG_TABLE are skipped, since the method may
    # run with the subclass's arguments.
    scope = ('awscli/customizations/**/*.py',)

    def check(self, ctx):
        classes = [
            n for n in ast.walk(ctx.tree) if isinstance(n, ast.ClassDef)
        ]
        module_dicts = _module_dicts(ctx.tree)
        overridden = set()
        for cls in classes:
            if _arg_table_stmt(cls) is not None:
                overridden.update(_base_names(cls))
        for cls in classes:
            if cls.name in overridden:
                continue
            dests = _arg_table_dests(cls, module_dicts)
            if not dests:
                continue
            for stmt in cls.body:
                if not isinstance(
                    stmt, (ast.FunctionDef, ast.AsyncFunctionDef)
                ):
                    continue
                for node in ast.walk(stmt):
                    target = _getattr_target(node)
                    if target is None or target[1] not in dests:
                        continue
                    receiver, name = target
                    yield ctx.violation(
                        node,
                        f'use {receiver}.{name} instead of '
                        f"getattr({receiver}, '{name}', ...): it is in "
                        f'{cls.name}.ARG_TABLE',
                    )
