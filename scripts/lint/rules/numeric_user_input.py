# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.astutil import FUNCTION_NODES, parent_map
from lint.core import AstRule, register
from lint.rules._shared_ast import (
    caught_in_try_body,
    dotted_name,
    enclosing,
    enclosing_class,
    is_argument_class,
    param_names,
    qualname,
)

CONVERTERS = frozenset(('int', 'float', 'Decimal', 'decimal.Decimal'))
CONVERSION_ERRORS = (
    'ValueError',
    'TypeError',
    'InvalidOperation',
    'DecimalException',
    'ArithmeticError',
    'Exception',
    'BaseException',
)
NUMERIC_TYPES = frozenset(
    ('integer', 'long', 'float', 'double', 'int', 'decimal')
)
PARSED_NAMES = frozenset(('parsed_args', 'parsed_globals'))


def _is_value_hook(func):
    return func.name == 'add_to_params' or func.name.startswith('_add_param_')


def _numeric_arg_table_names(tree):
    """py_names of ARG_TABLE-style dict literals whose cli_type_name (or
    type) is numeric: argparse already converted those values."""
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        fields = {}
        for k, v in zip(node.keys, node.values):
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                fields[k.value] = v
        name = fields.get('name')
        if not (
            isinstance(name, ast.Constant) and isinstance(name.value, str)
        ):
            continue
        for key in ('cli_type_name', 'type'):
            typ = fields.get(key)
            if isinstance(typ, ast.Constant) and typ.value in NUMERIC_TYPES:
                out.add(name.value.replace('-', '_'))
            elif isinstance(typ, ast.Name) and typ.id in ('int', 'float'):
                out.add(name.value.replace('-', '_'))
    return out


def _class_sets_argparse_type(cls):
    """The class's own add_to_parser passes ``type=`` to add_argument,
    so the value reaching add_to_params is already converted."""
    for item in cls.body:
        if isinstance(item, FUNCTION_NODES) and item.name == 'add_to_parser':
            for node in ast.walk(item):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'add_argument'
                ):
                    for kw in node.keywords:
                        if kw.arg == 'type' and not (
                            isinstance(kw.value, ast.Constant)
                            and kw.value.value is None
                        ):
                            return True
    return False


def _parsed_attrs(node):
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Attribute)
            and isinstance(sub.value, ast.Name)
            and sub.value.id in PARSED_NAMES
        ):
            yield sub.attr


@register
class NumericConversionOfUserInputValidated(AstRule):
    id = 'numeric-conversion-of-user-input-validated'
    title = (
        'int()/float()/Decimal() of parsed_args or CustomArgument values '
        'turn conversion errors into ParamValidationError'
    )
    rationale = (
        'A raw ValueError or decimal.InvalidOperation from a customization '
        'reaches GeneralExceptionHandler and the user sees a bare Python '
        'message with no parameter name: `aws cloudwatch put-metric-data '
        "... --value abc` prints `[<class 'decimal.ConversionSyntax'>]` "
        "and `--storage-resolution x` prints `invalid literal for int()`. "
        'Found by the adversarial input tier (critique 35); no review '
        'caught it. PR 10716 is the house fix pattern: cloudfront sign '
        'turns parse errors into `ParamValidationError(f"Invalid value '
        'for --{arg_name}: ...")`. Values that '
        'argparse already converted (ARG_TABLE cli_type_name integer/'
        'long/float/double, or add_to_parser passing type=) are exempt. '
        'Diff-only (new-vs-base): the existing hits are known CLI bugs '
        'that stay as failing adversarial tests, and a change that removes '
        'an existing guard is still reported.'
    )
    evidence_prs = (10716,)
    scope = ('awscli/customizations/**/*.py',)
    diff_only = True
    diff_scope = 'new-vs-base'
    fix = (
        'wrap the conversion in try/except (ValueError, '
        'decimal.InvalidOperation) and raise ParamValidationError naming '
        'the parameter'
    )

    def check(self, ctx):
        tree = ctx.tree
        parents = parent_map(tree)
        typed = None
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and node.args):
                continue
            name = dotted_name(node.func)
            if name not in CONVERTERS:
                continue
            arg = node.args[0]
            source = None
            attrs = list(_parsed_attrs(arg))
            if attrs:
                if typed is None:
                    typed = _numeric_arg_table_names(tree)
                if all(a in typed for a in attrs):
                    continue
                source = f'parsed_args.{attrs[0]}'
            elif isinstance(arg, ast.Name) and arg.id == 'value':
                func = enclosing(node, parents, FUNCTION_NODES)
                if func is None or not _is_value_hook(func):
                    continue
                if 'value' not in param_names(func):
                    continue
                cls = enclosing_class(func, parents)
                if not is_argument_class(cls):
                    continue
                if _class_sets_argparse_type(cls):
                    continue
                source = f'`value` of {cls.name}.{func.name}'
            else:
                continue
            if caught_in_try_body(node, parents, CONVERSION_ERRORS):
                continue
            yield ctx.violation(
                node,
                f'`{name}()` of user input ({source}) without a '
                'ParamValidationError for bad values',
                key=f'{qualname(node, parents)}:{ast.unparse(node)}',
            )
