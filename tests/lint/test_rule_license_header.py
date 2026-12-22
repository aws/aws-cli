# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.engine import load_rules
from lint.testing import check_snippet

from tests.lint.helpers import LICENSE

RULE = 'license-header-new-files'
LONG_HEADER = '''\
# Copyright 2024 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License.
'''


def check(source, path='awscli/autoprompt/exceptions.py', **kwargs):
    return [
        (v.severity, v.message)
        for v in check_snippet(RULE, path, source, dedent=False, **kwargs)
    ]


def test_new_file_without_header():
    assert check('class PromptError(Exception):\n    pass\n') == [
        ('error', 'new file has no Apache-2.0 license header')
    ]


@pytest.mark.parametrize(
    'source',
    [
        LICENSE + 'x = 1\n',
        '#!/usr/bin/env python\n' + LICENSE + 'x = 1\n',
        LONG_HEADER + 'x = 1\n',
        '',
        '\n',
    ],
)
def test_good_all_mode(source):
    assert check(source) == []


def test_year_form_in_new_file_is_a_warning():
    assert check(LONG_HEADER + 'x = 1\n', mode='diff', status='A') == [
        (
            'warning',
            'new file uses the year-form copyright line; prefer the short '
            'SPDX header',
        )
    ]


def test_modified_legacy_file_without_header_is_not_flagged():
    assert check('x = 2\n', mode='diff', status='M', added_lines={1}) == []


def test_removing_the_header_from_an_existing_file():
    removed = LONG_HEADER.splitlines()
    assert check(
        'x = 2\n',
        path='tests/unit/customizations/logs/test_startlivetail.py',
        mode='diff',
        status='M',
        added_lines={1},
        removed_lines=removed,
    ) == [('error', 'the change removed the license header from this file')]


def test_replacing_the_long_header_with_the_short_one_is_fine():
    assert (
        check(
            LICENSE + 'x = 2\n',
            mode='diff',
            status='M',
            added_lines={1, 2},
            removed_lines=LONG_HEADER.splitlines(),
        )
        == []
    )


def test_suppression_in_header_area():
    source = (
        '# lint: allow license-header-new-files -- MIT-licensed vendored '
        'code\nx = 1\n'
    )
    assert check(source) == []


def test_scope():
    rule = load_rules()[RULE]()
    assert rule.applies_to('tests/blackbox/conftest.py')
    assert not rule.applies_to('awscli/botocore/data/s3/x.py')
    assert not rule.applies_to('awscli/examples/s3/cp.rst')


def test_year_form_inside_a_string_is_not_the_header():
    source = LICENSE + "LONG = '''\\\n# Copyright 2024 Amazon.com, Inc.\n'''\n"
    vs = check_snippet(RULE, 'tests/unit/test_x.py', source, mode='diff')
    assert vs == []
