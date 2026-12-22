# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'split-unpack-of-user-input-guarded'
PATH = 'awscli/customizations/putmetricdata.py'


def check(source, path=PATH, **kw):
    return check_snippet(RULE, path, source, **kw)


def test_putmetricdata_dimensions():
    source = '''\
    from awscli.arguments import CustomArgument


    class PutMetricArgument(CustomArgument):
        def _add_param_dimensions(self, first_element, value):
            dimensions = []
            for pair in split_on_commas(value):
                key, value = pair.split('=')
                dimensions.append({'Name': key, 'Value': value})
    '''
    vs = check(source)
    assert [(v.line, v.message) for v in vs] == [
        (
            8,
            "unpacks `pair.split('=')` of user input into 2 names without "
            'handling ValueError',
        )
    ]


@pytest.mark.parametrize(
    'source',
    [
        'def parse(value):\n    a, b = value.split(",")\n',
        'def parse(value):\n    a, b, c = value.rsplit(":")\n',
        'class A(BaseCLIArgument):\n    def add_to_params(self, p, v):\n'
        '        [k, w] = v.split("=")\n',
    ],
)
def test_bad(source):
    assert check(source)


@pytest.mark.parametrize(
    'source',
    [
        "def parse(value):\n    key, sep, val = value.partition('=')\n",
        "def parse(value):\n    first, *rest = value.split('=')\n",
        "def parse(value):\n    key, val = value.split('=', 1)\n",
        "def parse(value):\n    key, val = value.split('=', maxsplit=1)\n",
        "def parse(value):\n    parts = value.split('=')\n",
        "def parse(value):\n    try:\n        k, v = value.split('=')\n"
        "    except ValueError:\n        raise ParamValidationError('x')\n",
        # Not user input: no argument class and no `value` parameter.
        "def parse(line):\n    k, v = line.split('=')\n",
    ],
)
def test_good(source):
    assert check(source) == []


def test_new_vs_base_ignores_existing_unpacks():
    base = 'def parse(value):\n    k, v = value.split("=")\n'
    head = base + 'def parse2(value):\n    a, b = value.split(":")\n'
    vs = check(
        head, mode='diff', status='M', added_lines={3, 4}, base_source=base
    )
    assert lines_of(vs) == [4]
