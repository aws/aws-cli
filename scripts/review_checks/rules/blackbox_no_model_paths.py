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
"""tests/blackbox must not read service models or dynamically import the
implementation.  Static imports are banned by ruff TID251 instead (see
tests/blackbox/ruff.toml)."""

import ast
import re

from review_checks.core import Rule, register

IMPLEMENTATION_PACKAGES = ('awscli', 'botocore', 's3transfer')
DYNAMIC_IMPORT_CALLS = (
    'importlib.import_module',
    'import_module',
    '__import__',
)
# Whole strings that are only useful as path components into the
# implementation's package layout.
PACKAGE_NAME_STRINGS = ('botocore', 's3transfer')
# Substrings naming the service model directory or model files.
MODEL_PATH_RE = re.compile(
    r'botocore[/\\]data'
    r'|(?:service|paginators|waiters)-\d\.json'
    r'|endpoint-rule-set'
)


def _call_name(func):
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return f'{func.value.id}.{func.attr}'
    return None


def _docstring_nodes(tree):
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    result = set()
    for node in ast.walk(tree):
        if isinstance(node, owners) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                result.add(first.value)
    return result


def _string_arg(call):
    if call.args:
        arg = call.args[0]
    else:
        arg = next((k.value for k in call.keywords if k.arg == 'name'), None)
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg
    return None


@register
class BlackboxNoModelPaths(Rule):
    id = 'blackbox-no-model-paths'
    title = (
        'tests/blackbox does not read service models or dynamically '
        'import awscli, botocore or s3transfer'
    )
    why = (
        'The blackbox suite must be independent of any concrete CLI '
        'implementation, so it drives the aws binary and hard-codes '
        'expected wire values instead of loading models or internals.'
    )
    source = (
        'https://github.com/aws/aws-cli/pull/10591#discussion_r3832021158',
        'https://github.com/aws/aws-cli/pull/10591#discussion_r3832273121',
    )
    scope = ('tests/blackbox/**/*.py',)
    python = True

    def check(self, ctx):
        # Docstrings, and module names already reported as dynamic imports.
        skip = _docstring_nodes(ctx.tree)
        for node in ast.walk(ctx.tree):
            if isinstance(node, ast.Call):
                if _call_name(node.func) not in DYNAMIC_IMPORT_CALLS:
                    continue
                arg = _string_arg(node)
                name = arg.value if arg else ''
                if name.split('.')[0] in IMPLEMENTATION_PACKAGES:
                    skip.add(arg)
                    yield ctx.violation(
                        node,
                        f'dynamically imports implementation module {name!r}',
                    )
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node not in skip
            ):
                if node.value in PACKAGE_NAME_STRINGS:
                    hit = node.value
                else:
                    match = MODEL_PATH_RE.search(node.value)
                    hit = match.group() if match else None
                if hit:
                    yield ctx.violation(
                        node,
                        f'string {hit!r} reaches into the implementation '
                        'or its service models; hard-code the expected '
                        'wire values instead',
                    )
