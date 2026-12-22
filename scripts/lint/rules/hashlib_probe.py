# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import SCOPE_NODES, TRY_NODES, parent_map
from lint.core import AstRule, register
from lint.rules._shared_ast import (
    caught_in_try_body,
    dotted_name,
    handler_names,
)

COMPAT_MODULE = 'awscli/botocore/compat.py'
BROAD = {'*', 'Exception', 'BaseException'}


def _catches_both(handlers):
    names = set()
    for handler in handlers:
        names |= handler_names(handler)
    if names & BROAD:
        return True
    return {'AttributeError', 'ValueError'} <= names


def _hashlib_probes(stmts):
    """Availability probes in ``stmts``: ``hashlib.<algo>()`` calls whose
    positional arguments are all constants (``hashlib.md5()``,
    ``hashlib.new('md5')``), not calls that hash real data.  Nested
    functions and classes are not searched."""
    todo = list(stmts)
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Call):
            name = dotted_name(node.func)
            if (
                name
                and name.startswith('hashlib.')
                and name.count('.') == 1
                and all(isinstance(a, ast.Constant) for a in node.args)
            ):
                yield node
        if not isinstance(node, SCOPE_NODES):
            todo.extend(ast.iter_child_nodes(node))


@register
class HashlibProbeCatchesAttributeError(AstRule):
    id = 'hashlib-probe-catches-attributeerror'
    title = (
        'md5 goes through compat (MD5_AVAILABLE/get_md5) and hashlib '
        'probes catch AttributeError as well as ValueError'
    )
    rationale = (
        'On FIPS-hardened Python builds hashlib can lack `md5` entirely '
        '(AttributeError) or refuse it (ValueError). The compat.py probe '
        'caught only ValueError, so the CLI crashed at import time; PR '
        '10735 (2.37.11) widened it to `(AttributeError, ValueError)`. '
        'Direct `hashlib.md5` use or `from hashlib import md5` elsewhere '
        're-introduces the crash, so it must use '
        'awscli.botocore.compat.get_md5 / MD5_AVAILABLE instead.'
    )
    evidence_prs = (10735,)
    scope = ('awscli/**/*.py',)
    exclude = ('awscli/botocore/data/**',)
    diff_only = False
    fix = (
        'use awscli.botocore.compat.get_md5()/MD5_AVAILABLE, or catch '
        '(AttributeError, ValueError)'
    )

    @staticmethod
    def _guarded(node, parents):
        if caught_in_try_body(node, parents, ('Exception', 'BaseException')):
            return True
        return caught_in_try_body(
            node, parents, ('AttributeError',)
        ) and caught_in_try_body(node, parents, ('ValueError',))

    def check(self, ctx):
        tree = ctx.tree
        parents = parent_map(tree)
        in_compat = ctx.path == COMPAT_MODULE
        for node in ast.walk(tree):
            if isinstance(node, TRY_NODES):
                calls = list(_hashlib_probes(node.body))
                if not calls:
                    continue
                names = set()
                for handler in node.handlers:
                    names |= handler_names(handler)
                if 'ValueError' in names and not _catches_both(node.handlers):
                    algo = dotted_name(calls[0].func)
                    yield ctx.violation(
                        node.handlers[0],
                        f'probe of `{algo}()` catches ValueError but not '
                        'AttributeError (hashlib without md5 on FIPS '
                        'builds)',
                    )
            if in_compat:
                continue
            if isinstance(node, ast.Call):
                if dotted_name(node.func) != 'hashlib.md5':
                    continue
                if self._guarded(node, parents):
                    continue
                yield ctx.violation(
                    node,
                    '`hashlib.md5()` outside compat crashes on FIPS builds',
                )
            elif isinstance(node, ast.ImportFrom):
                if node.module == 'hashlib' and node.level == 0:
                    for alias in node.names:
                        if alias.name == 'md5':
                            yield ctx.violation(
                                node,
                                '`from hashlib import md5` fails on FIPS '
                                'builds without md5',
                            )
