# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import re

from lint.astutil import FUNCTION_NODES, enclosing_function, parent_map
from lint.core import AstRule, register

_CONFIG_BASE_RE = re.compile(
    r'(scoped_config|full_config|_loaded_config|config_data|profile_config|'
    r'get_scoped_config\(\)|_config\b)'
)
# Sections the loader always builds as dicts.
_ALWAYS_DICT_KEYS = {'profiles'}


def _is_empty_dict(node):
    if isinstance(node, ast.Dict):
        return not node.keys
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == 'dict'
        and not node.args
        and not node.keywords
    )


def _has_dict_isinstance(scope):
    for node in ast.walk(scope):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == 'isinstance'
            and len(node.args) == 2
        ):
            if 'dict' in ast.unparse(node.args[1]):
                return True
    return False


@register
class NestedConfigSectionIsinstance(AstRule):
    id = 'nested-config-section-isinstance'
    title = (
        'Chained .get() on a nested config section must check '
        'isinstance(section, dict)'
    )
    rationale = (
        'A nested section in the shared config (s3, services, ...) is a str '
        'when the user writes `s3 = value` instead of a nested block, so '
        "`config.get('s3', {}).get(...)` raises AttributeError and every "
        'command fails (sandbox repro: `[default] s3 = notnested` makes '
        "`aws s3api list-buckets` exit 255 with `'str' object has no "
        "attribute 'get'`; critique section 35, client.py). In PR 10112 a "
        "reviewer hit the same class (`aws configure get --sso-session "
        "non-existent sso_region` -> `'NoneType' object has no attribute "
        "'get'`) and asked for a proper error. The 4 existing "
        'sites are known bugs, so the rule reports only call sites a change '
        'adds (new-vs-base) instead of failing every PR that touches those '
        'files; `--all` lists them.'
    )
    evidence_prs = (10112,)
    scope = ('awscli/**/*.py',)
    exclude = ('awscli/botocore/data/**',)
    diff_only = True
    diff_scope = 'new-vs-base'
    fix = (
        "section = config.get('s3'); if not isinstance(section, dict): "
        'section = {}'
    )

    def check(self, ctx):
        parents = parent_map(ctx.tree)
        for node in ast.walk(ctx.tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'get'
            ):
                continue
            inner = node.func.value
            if not (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Attribute)
                and inner.func.attr == 'get'
                and len(inner.args) == 2
                and isinstance(inner.args[0], ast.Constant)
                and isinstance(inner.args[0].value, str)
                and _is_empty_dict(inner.args[1])
            ):
                continue
            section = inner.args[0].value
            if section in _ALWAYS_DICT_KEYS:
                continue
            base = ast.unparse(inner.func.value)
            if not _CONFIG_BASE_RE.search(base):
                continue
            func = enclosing_function(node, parents)
            if _has_dict_isinstance(func if func is not None else ctx.tree):
                continue
            where = func.name if isinstance(func, FUNCTION_NODES) else ''
            yield ctx.violation(
                node,
                f"`{base}.get({section!r}, {{}}).get(...)` raises "
                f'AttributeError when `{section}` is a plain value in the '
                'config file',
                key=f'{where}:{ast.unparse(node)}',
            )
