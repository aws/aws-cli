# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import FUNCTION_NODES, parent_map
from lint.core import AstRule, register
from lint.rules._shared_ast import (
    caught_in_try_body,
    enclosing,
    enclosing_class,
    is_argument_class,
    param_names,
    qualname,
)

UNPACK_ERRORS = ('ValueError', 'Exception', 'BaseException')


def _is_bare_split(call):
    """``x.split(sep)`` / ``x.rsplit(sep)``: one positional arg and no
    maxsplit."""
    return (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr in ('split', 'rsplit')
        and len(call.args) == 1
        and not any(kw.arg == 'maxsplit' for kw in call.keywords)
    )


def _fixed_tuple(target):
    return (
        isinstance(target, (ast.Tuple, ast.List))
        and len(target.elts) >= 2
        and not any(isinstance(e, ast.Starred) for e in target.elts)
    )


@register
class SplitUnpackOfUserInputGuarded(AstRule):
    id = 'split-unpack-of-user-input-guarded'
    title = (
        'Unpacking str.split() of a user argument value into fixed names '
        'handles ValueError'
    )
    rationale = (
        "`key, value = pair.split('=')` raises 'not enough values to "
        "unpack' when the user leaves out '=' and 'too many values' when "
        "the value contains '='. `aws cloudwatch put-metric-data ... "
        "--dimensions novalue` exits 255 with `aws: [ERROR]: not enough "
        'values to unpack (expected 2, got 1)`, which names no parameter '
        '(found by the adversarial input tier; no review caught it). PR '
        '10716 is the house fix pattern: parse errors become a '
        'ParamValidationError naming the option. Checked in CLI argument '
        'classes and functions taking a `value` parameter. Diff-only '
        '(new-vs-base): the two putmetricdata.py hits are known CLI bugs '
        'kept as failing adversarial tests.'
    )
    evidence_prs = (10716,)
    scope = ('awscli/customizations/**/*.py',)
    diff_only = True
    diff_scope = 'new-vs-base'
    fix = (
        "use `key, sep, val = pair.partition('=')` and raise "
        'ParamValidationError naming the parameter when `sep` is empty'
    )

    def check(self, ctx):
        tree = ctx.tree
        parents = parent_map(tree)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and _fixed_tuple(node.targets[0])
                and _is_bare_split(node.value)
            ):
                continue
            func = enclosing(node, parents, FUNCTION_NODES)
            cls = enclosing_class(node, parents)
            user_input = is_argument_class(cls) or (
                func is not None and 'value' in param_names(func)
            )
            if not user_input:
                continue
            if caught_in_try_body(node, parents, UNPACK_ERRORS):
                continue
            n = len(node.targets[0].elts)
            yield ctx.violation(
                node,
                f'unpacks `{ast.unparse(node.value)}` of user input into '
                f'{n} names without handling ValueError',
                key=f'{qualname(node, parents)}:{ast.unparse(node)}',
            )
