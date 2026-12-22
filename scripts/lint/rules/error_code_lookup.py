# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import FUNCTION_NODES, ancestors, parent_map
from lint.core import AstRule, register

_STATUS_GUARD_LIMITS = (300, 400)


def _chained_error_get(node):
    """BASE if ``node`` is BASE.get('Error', {}).get(...), else None."""
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'get'
    ):
        return None
    inner = node.func.value
    if not (
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and inner.func.attr == 'get'
        and len(inner.args) == 2
        and isinstance(inner.args[0], ast.Constant)
        and inner.args[0].value == 'Error'
        and isinstance(inner.args[1], ast.Dict)
        and not inner.args[1].keys
    ):
        return None
    return inner.func.value


def _handler_type_names(handler):
    if handler.type is None:
        return []
    types = (
        handler.type.elts
        if isinstance(handler.type, ast.Tuple)
        else [handler.type]
    )
    names = []
    for t in types:
        if isinstance(t, ast.Attribute):
            names.append(t.attr)
        elif isinstance(t, ast.Name):
            names.append(t.id)
    return names


def _is_modeled_error_type(name):
    return 'ClientError' in name or (
        name.endswith('Exception') and name != 'Exception'
    )


def _is_status_guard(test):
    for node in ast.walk(test):
        if not isinstance(node, ast.Compare) or len(node.ops) != 1:
            continue
        left = node.left
        attr = None
        if isinstance(left, ast.Attribute):
            attr = left.attr
        elif isinstance(left, ast.Name):
            attr = left.id
        right = node.comparators[0]
        if (
            attr == 'status_code'
            and isinstance(node.ops[0], (ast.GtE, ast.Gt))
            and isinstance(right, ast.Constant)
            and right.value in _STATUS_GUARD_LIMITS
        ):
            return True
    return False


def _isinstance_checks(func):
    """Yield (subject, [type names]) for isinstance calls in ``func``."""
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == 'isinstance'
            and len(node.args) == 2
        ):
            kinds = node.args[1]
            elts = kinds.elts if isinstance(kinds, ast.Tuple) else [kinds]
            names = []
            for e in elts:
                if isinstance(e, ast.Name):
                    names.append(e.id)
                elif isinstance(e, ast.Attribute):
                    names.append(e.attr)
            yield node.args[0], names


@register
class ErrorCodeViaGetParsedErrorCode(AstRule):
    id = 'error-code-via-get-parsed-error-code'
    title = (
        'Read an error code with get_parsed_error_code(), not '
        ".get('Error', {}).get(...)"
    )
    rationale = (
        'A parsed success response can model a top-level `Error` member '
        'that is a string (redshift-data DescribeStatement), and an '
        'arbitrary exception may lack a dict `response`. PR 11193 (2.44.5) '
        'fixed AuthErrorInvalidationHandler, where '
        "`(parsed_response or {}).get('Error', {}).get('Code')` made a "
        'successful call fail; PR 10745 (2.44.5) fixed s3 results.py, '
        "where `exception.response.get('Error', {}).get('Code')` raised "
        'AttributeError inside a done-callback and `s3 cp` exited 0 after '
        'a failed upload. Exempt: `<e>.response` where `e` is bound by an '
        'except clause for a ClientError/modeled exception, an error-path '
        'parse under `status_code >= 300`, `<e>.response` in a function '
        'that checks isinstance(e, ClientError), and functions that '
        'already check isinstance(..., dict).'
    )
    evidence_prs = (11193, 10745)
    scope = ('awscli/**/*.py',)
    exclude = ('awscli/botocore/data/**',)
    fix = (
        'use awscli.botocore.utils.get_parsed_error_code(response), with '
        "getattr(exc, 'response', None) for an arbitrary exception"
    )

    def check(self, ctx):
        tree = ctx.tree
        parents = None
        for node in ast.walk(tree):
            base = _chained_error_get(node)
            if base is None:
                continue
            if parents is None:
                parents = parent_map(tree)
            if self._exempt(node, base, parents):
                continue
            try:
                shown = ast.unparse(node.func.value)
            except Exception:
                shown = "...get('Error', {})"
            yield ctx.violation(
                node, f'`{shown}.get(...)` assumes `Error` is a dict'
            )

    def _exempt(self, node, base, parents):
        func = None
        for anc in ancestors(node, parents):
            if isinstance(anc, FUNCTION_NODES):
                func = anc
                break
            if isinstance(anc, ast.If) and _is_status_guard(anc.test):
                return True
        if func is not None:
            if func.name == 'get_parsed_error_code':
                return True
        checks = list(_isinstance_checks(func)) if func is not None else []
        if any('dict' in names for _, names in checks):
            return True
        if (
            isinstance(base, ast.Attribute)
            and base.attr == 'response'
            and isinstance(base.value, ast.Name)
        ):
            bound = base.value.id
            for subject, names in checks:
                if (
                    isinstance(subject, ast.Name)
                    and subject.id == bound
                    and any(_is_modeled_error_type(n) for n in names)
                ):
                    return True
            for anc in ancestors(node, parents):
                if isinstance(anc, ast.ExceptHandler) and anc.name == bound:
                    return any(
                        _is_modeled_error_type(n)
                        for n in _handler_type_names(anc)
                    )
                if isinstance(anc, FUNCTION_NODES):
                    break
        return False
