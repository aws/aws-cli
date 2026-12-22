# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'new-tests-pytest-style'


def check(source, path='tests/unit/autoprompt/test_history.py', **kw):
    return check_snippet(RULE, path, source, **kw)


def test_pr_10013_unittest_class_in_existing_file():
    source = '''\
    import unittest

    from awscli.testutils import skip_if_windows


    @skip_if_windows
    class TestHistoryDriverPermissions(unittest.TestCase):
        def test_mode(self):
            pass
    '''
    vs = check(source)
    assert [(v.line, v.message) for v in vs] == [
        (
            7,
            'new test class `TestHistoryDriverPermissions` subclasses '
            'unittest.TestCase',
        )
    ]


def test_pr_10299_botocore_path_is_not_exempt():
    source = '''\
    from tests import unittest


    class TestPrefixTrie(unittest.TestCase):
        pass
    '''
    assert lines_of(check(source, 'tests/unit/botocore/test_hooks.py')) == [4]


def test_pr_10808_upstream_port_marker_exempts():
    source = '''\
    # upstream-port: verbatim from botocore tests/unit/retries
    from tests import unittest


    class TestServiceSpecificRetries(unittest.TestCase):
        pass
    '''
    path = 'tests/unit/botocore/retries/test_standard.py'
    assert check(source, path) == []


def test_pr_10591_blackbox_test_class_without_bases():
    source = '''\
    import pytest


    @pytest.mark.asyncio
    class TestMBCommand:
        async def test_mb(self):
            pass
    '''
    vs = check(source, 'tests/blackbox/test_mb_command.py')
    assert [v.message for v in vs] == [
        'test class `TestMBCommand` in tests/blackbox; use module-level '
        'test functions'
    ]


def test_transitive_in_file_base():
    source = '''\
    from unittest import TestCase


    class BaseThing(TestCase):
        pass


    class TestThing(BaseThing):
        pass
    '''
    assert lines_of(check(source)) == [4, 8]


@pytest.mark.parametrize(
    'source',
    [
        'def test_new_thing():\n    assert True\n',
        'class TestThing:\n    def test_a(self):\n        pass\n',
        'from awscli.testutils import BaseAWSCommandParamsTest\n'
        'class TestCmd(BaseAWSCommandParamsTest):\n    pass\n',
        'class Base(BaseAWSHelpOutputTest):\n    pass\n'
        'class TestHelp(Base):\n    pass\n',
        'class Helper(object):\n    pass\n',
    ],
)
def test_good(source):
    assert check(source) == []


def test_blackbox_helper_classes_are_fine():
    source = 'class FakeServer:\n    pass\n'
    assert check(source, 'tests/blackbox/utils.py') == []


def test_diff_mode_only_flags_added_class_lines():
    source = '''\
    import unittest


    class TestOld(unittest.TestCase):
        def test_new_method(self):
            pass


    class TestNew(unittest.TestCase):
        pass
    '''
    vs = check(source, mode='diff', status='M', added_lines={5, 6, 9, 10})
    assert lines_of(vs) == [9]


def test_suppression_for_moved_class():
    source = '''\
    import unittest


    # lint: allow new-tests-pytest-style -- moved from test_old.py
    class TestMoved(unittest.TestCase):
        pass
    '''
    assert check(source) == []
