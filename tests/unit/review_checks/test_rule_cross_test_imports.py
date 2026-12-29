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
from review_checks.engine import load_rules
from review_checks.testing import check_snippet

RULE = 'tests-no-import-from-test-modules'
PATH = 'tests/unit/customizations/test_commands.py'


def _hits(text, path=PATH):
    return [v for v in check_snippet(RULE, path, text) if v.rule_id == RULE]


def test_flags_the_pr_11027_import():
    vs = check_snippet(
        RULE,
        'tests/unit/test_linux.py',
        'import os\n'
        '\n'
        'from tests.unit.test_install_checks import shown_service\n',
    )
    assert [(v.rule_id, v.line, v.col) for v in vs] == [(RULE, 3, 1)]
    assert vs[0].message == (
        'imports test module tests.unit.test_install_checks; move the '
        'shared code into a helper module, conftest.py or awscli.testutils'
    )


@pytest.mark.parametrize(
    'statement, name',
    [
        ('import tests.unit.test_clidriver', 'tests.unit.test_clidriver'),
        (
            'import tests.unit.test_clidriver as driver',
            'tests.unit.test_clidriver',
        ),
        ('from tests.unit.test_clidriver import (\n    FakeSession,\n)', None),
        ('from .test_util import get_testdata', '.test_util'),
        ('from ..eks.test_util import get_testdata', '..eks.test_util'),
        ('from . import test_constants', '.test_constants'),
        (
            'from tests.unit.customizations.emr import test_constants as C',
            'tests.unit.customizations.emr.test_constants',
        ),
        ('from functional.s3.test_sync_command import X', None),
        ('from tests.unit.models_test import X', 'tests.unit.models_test'),
    ],
)
def test_flags_imports_of_test_modules(statement, name):
    vs = _hits(statement + '\n')
    assert len(vs) == 1
    assert vs[0].line == 1
    if name is not None:
        assert vs[0].message.startswith(f'imports test module {name};')


def test_flags_imports_inside_functions():
    vs = _hits(
        'def test_it():\n'
        '    from tests.unit.local.test_db_core import override\n'
        '    assert override\n'
    )
    assert [(v.line, v.col) for v in vs] == [(2, 5)]


def test_flags_each_test_module_in_one_import():
    vs = _hits('from . import helpers, test_a, test_b\n')
    assert [v.message.split(';')[0] for v in vs] == [
        'imports test module .test_a',
        'imports test module .test_b',
    ]


@pytest.mark.parametrize(
    'statement',
    [
        'import unittest',
        'import pytest',
        'from awscli.testutils import BaseAWSCommandParamsTest',
        'from tests import CLIRunner',
        'from tests.functional.s3 import BaseS3TransferCommandTest',
        'from tests.functional.eks.util import get_testdata',
        'from tests.unit.clidriver_fakes import FakeSession',
        'from . import get_private_key_path, helpers',
        'from .helpers import create_scenario',
        # A helper module inside a package named like a test.
        'from tests.unit.integration.test_type_plugins.helpers import x',
        'import tests.unit.integration.test_type_plugins.helpers',
        'from tests.testing import x',
        'from tests.unit.attest import x',
        'from tests.unit.latest_test_data import x',
    ],
)
def test_allows_helper_imports(statement):
    assert _hits(statement + '\n') == []


def test_allows_names_mentioned_in_strings_and_comments():
    text = (
        '# Mirrors tests/unit/test_clidriver.py.\n'
        "MODULE = 'tests.unit.test_clidriver'\n"
        '"""from tests.unit.test_clidriver import FakeSession"""\n'
    )
    assert _hits(text) == []


def test_suppressed_on_the_line():
    text = (
        'from tests.functional.botocore.test_useragent import (  '
        '# review-check: allow tests-no-import-from-test-modules\n'
        '    get_captured_ua_strings,\n'
        ')\n'
    )
    assert (
        check_snippet(RULE, 'tests/functional/test_useragent.py', text) == []
    )


def test_suppressed_by_the_comment_above():
    text = (
        '# review-check: allow tests-no-import-from-test-modules\n'
        'from tests.functional.botocore.test_useragent import (\n'
        '    get_captured_ua_strings,\n'
        ')\n'
    )
    assert (
        check_snippet(RULE, 'tests/functional/test_useragent.py', text) == []
    )


def test_scope_is_tests():
    rule = load_rules()[RULE]()
    assert rule.applies_to('tests/unit/test_clidriver.py')
    assert rule.applies_to('tests/functional/eks/test_kubeconfig.py')
    assert rule.applies_to('tests/unit/customizations/emr/conftest.py')
    assert rule.applies_to('tests/__init__.py')
    assert rule.applies_to('tests/functional/botocore/test_s3.py')
    assert rule.applies_to('tests/unit/botocore/test_signers.py')
    assert rule.applies_to('tests/functional/s3transfer/test_crt.py')
    assert rule.applies_to('tests/integration/botocore/test_s3.py')
    assert not rule.applies_to('awscli/testutils.py')
    assert not rule.applies_to('scripts/review_checks/core.py')
