# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""AST helpers shared by several rule modules in this package.

This module defines no rules; it is imported by the engine like every
other module in ``lint.rules`` and simply registers nothing.
"""

import ast

from lint.astutil import FUNCTION_NODES, TRY_NODES, ancestors

# Base classes of CLI argument objects whose ``value`` is raw user input.
ARGUMENT_BASES = frozenset(
    ('CustomArgument', 'BaseCLIArgument', 'CLIArgument', 'StatefulArgument')
)


def dotted_name(node):
    """``a.b.c`` for Name/Attribute chains, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return '.'.join(reversed(parts))
    return None


def last_name(node):
    """Last component of a dotted name (``unittest.TestCase`` ->
    ``TestCase``), or None."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def call_name(call):
    """Dotted name of the called function, or None."""
    return dotted_name(call.func)


def handler_names(handler):
    """Exception names a handler catches; ``{'*'}`` for a bare except."""
    if handler.type is None:
        return {'*'}
    types = (
        handler.type.elts
        if isinstance(handler.type, ast.Tuple)
        else [handler.type]
    )
    out = set()
    for t in types:
        name = last_name(t)
        if name:
            out.add(name)
    return out


def caught_in_try_body(node, parents, accepted):
    """True if ``node`` sits in the body (not a handler or finally) of a
    try statement, within the same function, that has a handler
    catching one of ``accepted`` (a bare except always counts)."""
    child = node
    for anc in ancestors(node, parents):
        if isinstance(anc, FUNCTION_NODES + (ast.Lambda, ast.ClassDef)):
            return False
        if isinstance(anc, TRY_NODES) and child in anc.body:
            for handler in anc.handlers:
                names = handler_names(handler)
                if '*' in names or names & set(accepted):
                    return True
        child = anc
    return False


def enclosing(node, parents, types):
    for anc in ancestors(node, parents):
        if isinstance(anc, types):
            return anc
    return None


def enclosing_class(node, parents):
    return enclosing(node, parents, (ast.ClassDef,))


def class_base_names(cls):
    return {last_name(b) for b in cls.bases} - {None}


def is_argument_class(cls):
    return cls is not None and bool(class_base_names(cls) & ARGUMENT_BASES)


def param_names(func):
    args = func.args
    every = (
        list(getattr(args, 'posonlyargs', []))
        + list(args.args)
        + list(args.kwonlyargs)
    )
    if args.vararg:
        every.append(args.vararg)
    if args.kwarg:
        every.append(args.kwarg)
    return {a.arg for a in every}


def docstring_nodes(tree):
    """The Constant nodes that are module/class/function docstrings."""
    out = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef) + FUNCTION_NODES)
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                out.add(first.value)
    return out


def qualname(node, parents):
    """Dotted class/function path enclosing ``node`` (for stable keys)."""
    names = []
    for anc in ancestors(node, parents):
        if isinstance(anc, FUNCTION_NODES + (ast.ClassDef,)):
            names.append(anc.name)
    return '.'.join(reversed(names)) or '<module>'
