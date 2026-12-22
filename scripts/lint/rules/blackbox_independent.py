# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.core import AstRule, register
from lint.rules._shared_ast import call_name, docstring_nodes

IMPLEMENTATION_PACKAGES = ('awscli', 'botocore', 's3transfer')
# Strings that only make sense when reading the implementation's own
# package layout or service models.
EXACT_STRINGS = ('botocore', 's3transfer')
DYNAMIC_IMPORTS = ('importlib.import_module', 'import_module', '__import__')
SUBSTRINGS = ('botocore/data', 'service-2.json', 'endpoint-rule-set')


def _is_implementation_module(name):
    if not name:
        return False
    return name.split('.', 1)[0] in IMPLEMENTATION_PACKAGES


@register
class BlackboxImplementationIndependent(AstRule):
    id = 'blackbox-implementation-independent'
    title = (
        'tests/blackbox must not dynamically import awscli, botocore or '
        's3transfer or read service models'
    )
    rationale = (
        'The blackbox suite drives the `aws` binary through its command '
        'line and wire bytes only, so it can compare different CLI '
        'implementations. In PR 10591 the reviewer rejected '
        '`Path(...) / "awscli" / "botocore" / "data"` plus '
        '`service-2.json` loading: "This couples the `aws` binary under '
        'test to C2J models" and "seems counter to a blackbox testing '
        'approach". The model-driven adversarial generator lives in '
        'tests/adversarial, which is excluded on purpose (critique 37). '
        'Static imports are banned by ruff TID251 (tests/blackbox/'
        'ruff.toml); this catches import_module() and model paths.'
    )
    evidence_prs = (10591,)
    scope = ('tests/blackbox/**/*.py',)
    exclude = ('tests/adversarial/**', 'tests/blackbox/adversarial/**')
    diff_only = False
    fix = (
        'hard-code the expected wire values in the test; model-driven '
        'generators belong in tests/adversarial/'
    )

    def check(self, ctx):
        tree = ctx.tree
        docstrings = docstring_nodes(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = call_name(node)
                if name in DYNAMIC_IMPORTS and node.args:
                    arg = node.args[0]
                    if (
                        isinstance(arg, ast.Constant)
                        and isinstance(arg.value, str)
                        and _is_implementation_module(arg.value)
                    ):
                        yield ctx.violation(
                            node,
                            'dynamically imports implementation module '
                            f'`{arg.value}`',
                        )
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node not in docstrings
            ):
                text = node.value
                hit = None
                if text in EXACT_STRINGS:
                    hit = text
                else:
                    for sub in SUBSTRINGS:
                        if sub in text:
                            hit = sub
                            break
                if hit is not None:
                    yield ctx.violation(
                        node,
                        f'string {hit!r} reaches into the implementation '
                        'or its service models',
                    )
