# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.core import AstRule, register

_RECEIVERS = frozenset(('parsed_args', 'args'))


def _arg_table_names(cls):
    """Destination names of a literal ``ARG_TABLE = [{'name': ...}, ...]``
    in the class body, or None when the class defines no literal table."""
    for stmt in cls.body:
        targets = []
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
        if not any(
            isinstance(t, ast.Name) and t.id == 'ARG_TABLE' for t in targets
        ):
            continue
        if not isinstance(stmt.value, ast.List):
            return None
        names = set()
        for elt in stmt.value.elts:
            if not isinstance(elt, ast.Dict):
                continue
            fields = {}
            for key, value in zip(elt.keys, elt.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value in ('name', 'dest')
                    and isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                ):
                    fields[key.value] = value.value
            dest = fields.get('dest', fields.get('name'))
            if dest:
                names.add(dest.replace('-', '_'))
        return names
    return None


def _defines_arg_table(cls):
    for stmt in cls.body:
        targets = []
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        if any(
            isinstance(t, ast.Name) and t.id == 'ARG_TABLE' for t in targets
        ):
            return True
    return False


def _base_names(cls):
    for base in cls.bases:
        if isinstance(base, ast.Name):
            yield base.id
        elif isinstance(base, ast.Attribute):
            yield base.attr


@register
class NoDefensiveGetattrOnParsedArgs(AstRule):
    id = 'no-defensive-getattr-on-parsed-args'
    title = "Use parsed_args.x directly when x is in the class's ARG_TABLE"
    rationale = (
        'argparse always sets every ARG_TABLE destination, so '
        "`getattr(parsed_args, 'tag', None)` only hides typos. In PR "
        '11015 the reviewer said: there are no "older callers", we can '
        'just do `parsed_args.tag` (and the same for git_owner and '
        'branch). Scoped to methods of the class whose own literal '
        'ARG_TABLE has the name: shared helpers and parsed_globals '
        'legitimately see namespaces from other commands. Classes whose '
        'subclasses in the same module redefine ARG_TABLE are skipped.'
    )
    evidence_prs = (11015,)
    scope = ('awscli/customizations/**/*.py',)
    fix = 'read the attribute directly: parsed_args.<name>'

    def check(self, ctx):
        classes = [
            n for n in ast.walk(ctx.tree) if isinstance(n, ast.ClassDef)
        ]
        overridden = set()
        for cls in classes:
            if _defines_arg_table(cls):
                overridden.update(_base_names(cls))
        for cls in classes:
            if cls.name in overridden:
                continue
            names = _arg_table_names(cls)
            if not names:
                continue
            for stmt in cls.body:
                if not isinstance(
                    stmt, (ast.FunctionDef, ast.AsyncFunctionDef)
                ):
                    continue
                for node in ast.walk(stmt):
                    hit = self._getattr_name(node)
                    if hit is None:
                        continue
                    receiver, attr = hit
                    if attr in names:
                        yield ctx.violation(
                            node,
                            f"getattr({receiver}, '{attr}', ...) on an "
                            f'ARG_TABLE argument of {cls.name}',
                            fix=f'use {receiver}.{attr}',
                        )

    @staticmethod
    def _getattr_name(node):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == 'getattr'
            and len(node.args) >= 2
        ):
            return None
        receiver, attr = node.args[0], node.args[1]
        if not (isinstance(receiver, ast.Name) and receiver.id in _RECEIVERS):
            return None
        if not (
            isinstance(attr, ast.Constant) and isinstance(attr.value, str)
        ):
            return None
        return receiver.id, attr.value
