# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'numeric-conversion-of-user-input-validated'
PATH = 'awscli/customizations/putmetricdata.py'

# The shape of awscli/customizations/putmetricdata.py today.
PUTMETRICDATA = '''\
import decimal

from awscli.arguments import CustomArgument


class PutMetricArgument(CustomArgument):
    def _add_param_value(self, first_element, value):
        first_element['Value'] = decimal.Decimal(value)

    def _add_param_storage_resolution(self, first_element, value):
        first_element['StorageResolution'] = int(value)
'''


def check(source, path=PATH, **kw):
    return check_snippet(RULE, path, source, **kw)


def test_putmetricdata_conversions_are_flagged():
    vs = check(PUTMETRICDATA)
    assert [(v.line, v.message) for v in vs] == [
        (
            8,
            '`decimal.Decimal()` of user input (`value` of '
            'PutMetricArgument._add_param_value) without a '
            'ParamValidationError for bad values',
        ),
        (
            11,
            '`int()` of user input (`value` of '
            'PutMetricArgument._add_param_storage_resolution) without a '
            'ParamValidationError for bad values',
        ),
    ]


def test_guarded_conversion_passes():
    source = '''\
    from awscli.arguments import CustomArgument, ParamValidationError


    class PutMetricArgument(CustomArgument):
        def _add_param_storage_resolution(self, first_element, value):
            try:
                first_element['StorageResolution'] = int(value)
            except ValueError:
                raise ParamValidationError(
                    f'--storage-resolution must be an integer: {value!r}'
                )
    '''
    assert check(source) == []


@pytest.mark.parametrize(
    'source',
    [
        'def run(parsed_args):\n    return int(parsed_args.page_size)\n',
        'def run(parsed_globals):\n    return float(parsed_globals.x)\n',
        'from decimal import Decimal\n'
        'def run(parsed_args):\n    return Decimal(parsed_args.v.strip())\n',
        'class A(BaseCLIArgument):\n'
        '    def add_to_params(self, parameters, value):\n'
        '        parameters["X"] = int(value)\n',
    ],
)
def test_bad(source):
    assert check(source, 'awscli/customizations/x.py')


@pytest.mark.parametrize(
    'source',
    [
        # argparse already converted ARG_TABLE integers.
        "ARG_TABLE = [{'name': 'page-size', 'cli_type_name': 'integer'}]\n"
        'def run(parsed_args):\n    return int(parsed_args.page_size)\n',
        "ARGS = [{'name': 'port', 'type': int}]\n"
        'def run(parsed_args):\n    return int(parsed_args.port)\n',
        # add_to_parser passes type=, so value is already a number.
        'class Page(BaseCLIArgument):\n'
        '    def add_to_parser(self, parser):\n'
        '        parser.add_argument(self.cli_name, type=int)\n'
        '    def add_to_params(self, parameters, value):\n'
        '        if int(value) <= 0:\n            pass\n',
        # Not an argument class / not the value hook.
        'class Thing:\n    def add_to_params(self, parameters, value):\n'
        '        parameters["X"] = int(value)\n',
        'class A(CustomArgument):\n    def helper(self, value):\n'
        '        return int(value)\n',
        'def f(response):\n    return int(response["Count"])\n',
        'def run(parsed_args):\n    try:\n'
        '        n = int(parsed_args.n)\n    except (TypeError, ValueError):\n'
        '        raise ParamValidationError("--n")\n',
    ],
)
def test_good(source):
    assert check(source, 'awscli/customizations/x.py') == []


def test_new_vs_base_reports_only_new_conversions():
    base = PUTMETRICDATA
    head = PUTMETRICDATA + (
        '\n    def _add_param_count(self, first_element, value):\n'
        "        first_element['Count'] = int(value)\n"
    )
    vs = check(
        head,
        mode='diff',
        status='M',
        added_lines={12, 13, 14},
        base_source=base,
        dedent=False,
    )
    assert lines_of(vs) == [14]


def test_new_vs_base_reports_a_removed_guard():
    base = '''\
    def run(parsed_args):
        try:
            return int(parsed_args.n)
        except ValueError:
            raise ParamValidationError('--n')
    '''
    head = 'def run(parsed_args):\n    return int(parsed_args.n)\n'
    vs = check(
        head,
        'awscli/customizations/x.py',
        mode='diff',
        status='M',
        added_lines={2},
        base_source=base,
    )
    assert lines_of(vs) == [2]
