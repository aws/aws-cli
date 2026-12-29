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
import pytest
from review_checks.rules.tests_private_imports import (
    NoPrivateTestHelperImports as Rule,
)
from review_checks.testing import check_snippet

PATH = 'tests/unit/customizations/test_thing.py'
RULE_ID = 'tests-no-private-helper-imports'


def found(text, path=PATH):
    return [
        (v.line, v.col, v.rule_id) for v in check_snippet(Rule, path, text)
    ]


def test_flags_private_name_from_test_module():
    text = 'from tests.unit.test_other import _make_command\n'
    violations = check_snippet(Rule, PATH, text)
    assert [(v.line, v.col) for v in violations] == [(1, 35)]
    assert "'_make_command'" in violations[0].message
    assert 'tests.unit.test_other' in violations[0].message


def test_flags_each_private_name_on_its_own_line():
    text = (
        'from tests.unit.test_db import (\n'
        '    CONN,\n'
        '    _args,\n'
        '    _LeafCase as Leaf,\n'
        ')\n'
    )
    assert found(text) == [(3, 5, RULE_ID), (4, 5, RULE_ID)]


def test_flags_private_name_from_tests_package():
    assert found('from tests import _helper\n') == [(1, 19, RULE_ID)]


def test_flags_relative_import():
    assert found('from .test_other import _Terminal\n') == [(1, 25, RULE_ID)]
    assert found('from . import _shared\n') == [(1, 15, RULE_ID)]


def test_flags_name_mangled_style_name():
    assert found('from tests.unit.helpers import __secret\n') == [
        (1, 32, RULE_ID)
    ]


def test_flags_nested_import():
    text = 'def test_x():\n    from tests.unit.helpers import _helper\n'
    assert found(text) == [(2, 36, RULE_ID)]


def test_position_skips_module_path_and_comments():
    text = (
        'from tests._private import (  # _x is shared\n'
        '    y,\n'
        '    _x,\n'
        ')\n'
    )
    assert found(text) == [(3, 5, RULE_ID)]


def test_position_after_other_statement_on_the_line():
    text = 'import _x; from tests.unit.helpers import _x\n'
    assert found(text) == [(1, 43, RULE_ID)]


@pytest.mark.parametrize(
    'text',
    [
        'from tests.unit.helpers import make_command, FakeSession\n',
        'from tests import __version__\n',
        'from tests.unit.helpers import *\n',
        'from awscli.customizations.foo import _private\n',
        'from testsuite import _private\n',
        'from tests_extra.helpers import _private\n',
        'import tests.unit.helpers._private\n',
        'from tests.unit._helpers import shared\n',
    ],
)
def test_allows(text):
    assert found(text) == []


def test_only_checks_tests():
    rule = Rule()
    assert rule.applies_to('tests/functional/test_x.py')
    assert not rule.applies_to('awscli/customizations/foo.py')
    assert not rule.applies_to('scripts/foo.py')


def test_trailing_suppression():
    text = (
        'from tests.unit.helpers import _helper  '
        '# review-check: allow tests-no-private-helper-imports\n'
    )
    assert found(text) == []


def test_own_line_suppression_covers_the_name_line():
    text = (
        'from tests.unit.helpers import (\n'
        '    public,\n'
        '    # review-check: allow tests-no-private-helper-imports\n'
        '    _helper,\n'
        '    _other,\n'
        ')\n'
    )
    assert found(text) == [(5, 5, RULE_ID)]
