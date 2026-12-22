# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Small AST helpers shared by rules."""

import ast
import re

FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
TRY_NODES = tuple(
    getattr(ast, name) for name in ('Try', 'TryStar') if hasattr(ast, name)
)
LOOP_NODES = (ast.For, ast.AsyncFor, ast.While)

# Mirrors [tool.ruff.lint] dummy-variable-rgx in pyproject.toml.
DUMMY_RE = re.compile(r'^(_+|(_+[a-zA-Z0-9_]*[a-zA-Z0-9]+?))$')

_IMPORT_ERRORS = {'ImportError', 'ModuleNotFoundError'}
_PLATFORM_WORDS = re.compile(
    r'sys\.platform|os\.name|platform\.system|is_windows|IS_WINDOWS|'
    r'is_macos|is_linux|WINDOWS|win32|darwin|_IS_WINDOWS|IS_MAC'
)


def parent_map(tree):
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def ancestors(node, parents):
    while node in parents:
        node = parents[node]
        yield node


def walk_scope(node):
    """Like ast.walk over ``node``'s body but does not descend into
    nested functions, lambdas or classes (they are still yielded)."""
    todo = list(ast.iter_child_nodes(node))
    while todo:
        child = todo.pop()
        yield child
        if not isinstance(child, SCOPE_NODES):
            todo.extend(ast.iter_child_nodes(child))


def catches_import_error(try_node):
    for handler in try_node.handlers:
        if handler.type is None:
            return True
        types = (
            handler.type.elts
            if isinstance(handler.type, ast.Tuple)
            else [handler.type]
        )
        for t in types:
            name = t.attr if isinstance(t, ast.Attribute) else None
            if isinstance(t, ast.Name):
                name = t.id
            if name in _IMPORT_ERRORS or name == 'Exception':
                return True
    return False


def in_import_guard(node, parents):
    """True if ``node`` sits in the body of a try that handles
    ImportError."""
    child = node
    for anc in ancestors(node, parents):
        if isinstance(anc, TRY_NODES) and child in anc.body:
            if catches_import_error(anc):
                return True
        child = anc
    return False


def is_platform_test(expr):
    try:
        src = ast.unparse(expr)
    except Exception:
        return False
    return bool(_PLATFORM_WORDS.search(src))


def in_platform_guard(node, parents):
    for anc in ancestors(node, parents):
        if isinstance(anc, ast.If) and is_platform_test(anc.test):
            return True
        if isinstance(anc, FUNCTION_NODES):
            for dec in anc.decorator_list:
                if is_platform_test(dec):
                    return True
            if re.search(r'windows|win32|posix|darwin', anc.name, re.I):
                return True
    return False


def enclosing_function(node, parents):
    for anc in ancestors(node, parents):
        if isinstance(anc, FUNCTION_NODES):
            return anc
    return None


def names_loaded(node):
    """Names read anywhere under ``node`` (including nested scopes).
    Augmented assignment targets count as reads, like pyflakes."""
    names = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            if not isinstance(sub.ctx, ast.Store):
                names.add(sub.id)
        elif isinstance(sub, ast.AugAssign):
            if isinstance(sub.target, ast.Name):
                names.add(sub.target.id)
    return names


def target_names(target):
    if isinstance(target, ast.Name):
        yield target
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from target_names(elt)
    elif isinstance(target, ast.Starred):
        yield from target_names(target.value)


def is_stub_body(body):
    """Body is only a docstring / pass / ... / raise NotImplementedError."""
    for stmt in body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        if isinstance(stmt, ast.Raise):
            exc = stmt.exc
            if isinstance(exc, ast.Call):
                exc = exc.func
            if isinstance(exc, ast.Name) and exc.id == 'NotImplementedError':
                continue
        return False
    return True


def decorator_names(func):
    out = set()
    for dec in func.decorator_list:
        if isinstance(dec, ast.Call):
            dec = dec.func
        if isinstance(dec, ast.Attribute):
            out.add(dec.attr)
        elif isinstance(dec, ast.Name):
            out.add(dec.id)
    return out
