# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.astutil import FUNCTION_NODES
from lint.core import AstRule, register

_CALLER_CLASS = 'CLIOperationCaller'
_REQUEST_CALL = '_make_client_call'
_VALIDATOR_RE = re.compile(
    r'^(get_formatter|validate_output|_validate_output_settings|'
    r'_resolve_formatter)$'
)


def _call_name(node):
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_self_call(node, name):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == 'self'
    )


def _validates(node, helpers, seen):
    """True if call ``node`` resolves the formatter, directly or through
    a self.<helper>() whose body does (followed transitively)."""
    name = _call_name(node)
    if name and _VALIDATOR_RE.match(name):
        return True
    if _is_self_call(node, name) and name in helpers and name not in seen:
        seen.add(name)
        for sub in ast.walk(helpers[name]):
            if isinstance(sub, ast.Call) and _validates(sub, helpers, seen):
                return True
    return False


@register
class OutputSettingsValidatedBeforeRequest(AstRule):
    id = 'output-settings-validated-before-request'
    title = (
        'CLIOperationCaller.invoke resolves the output formatter before '
        '_make_client_call'
    )
    rationale = (
        'invoke only reaches get_formatter in _display_response, after the '
        'API call, so an invalid `output` from the config file or '
        'AWS_DEFAULT_OUTPUT sends the request (and runs a mutating '
        'operation) before it errors (critique section 35, '
        'clidriver.py:1156). PR 10094 (structured errors, `--output off`; '
        'reviewed as PR 9890) is the last rework of this formatter path. '
        'The current tree has this bug and it stays visible under --all '
        '(pair it with a blackbox test: `output = bogus` plus a mutating '
        'operation must record 0 requests). The rule '
        'is new-vs-base so a change that does not fix it is not blocked, '
        'and a fix cannot regress.'
    )
    evidence_prs = (10094, 9890)
    scope = ('awscli/clidriver.py',)
    diff_only = True
    diff_scope = 'new-vs-base'
    fix = (
        'resolve the formatter (get_formatter) before calling '
        '_make_client_call and pass it to _display_response'
    )

    def check(self, ctx):
        for cls in ast.walk(ctx.tree):
            if not isinstance(cls, ast.ClassDef) or cls.name != _CALLER_CLASS:
                continue
            helpers = {
                n.name: n for n in cls.body if isinstance(n, FUNCTION_NODES)
            }
            invoke = helpers.get('invoke')
            if invoke is None:
                continue
            calls = sorted(
                (n for n in ast.walk(invoke) if isinstance(n, ast.Call)),
                key=lambda n: (n.lineno, n.col_offset),
            )
            request = next(
                (c for c in calls if _is_self_call(c, _REQUEST_CALL)), None
            )
            if request is None:
                continue
            before = [
                c
                for c in calls
                if (c.lineno, c.col_offset)
                < (request.lineno, request.col_offset)
            ]
            if any(_validates(c, helpers, {'invoke'}) for c in before):
                continue
            yield ctx.violation(
                request,
                f'{_CALLER_CLASS}.invoke sends the request before the '
                'output formatter is resolved; an invalid `output` setting '
                'errors only after the API call has run',
                key=f'{_CALLER_CLASS}.invoke',
            )
