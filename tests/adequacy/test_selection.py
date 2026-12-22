# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import textwrap

import pytest
from adequacy.selection import diff_file, is_test_file

PATH = 'tests/unit/test_x.py'


def picked(base, head):
    selected, _ = diff_file(
        PATH,
        None if base is None else textwrap.dedent(base),
        textwrap.dedent(head),
    )
    return {s.qualname: s.reason for s in selected}


@pytest.mark.parametrize(
    'path,expected',
    [
        ('tests/unit/test_a.py', True),
        ('tests/functional/s3/test_cp.py', True),
        ('tests/unit/a_test.py', True),
        ('tests/unit/helpers.py', False),
        ('tests/integration/test_a.py', False),
        ('awscli/test_a.py', False),
        ('tests/unit/test_a.txt', False),
    ],
)
def test_is_test_file(path, expected):
    assert is_test_file(path) is expected


def test_new_file_selects_every_test():
    head = '''
    def test_a():
        pass

    class TestB:
        def test_c(self):
            pass

        def helper(self):
            pass
    '''
    assert picked(None, head) == {'test_a': 'new', 'TestB.test_c': 'new'}


def test_new_and_modified_functions():
    base = '''
    def test_same():
        assert 1

    def test_changed():
        assert 1
    '''
    head = '''
    def test_same():
        assert 1

    def test_changed():
        assert 2

    def test_added():
        assert 3
    '''
    assert picked(base, head) == {
        'test_added': 'new',
        'test_changed': 'modified',
    }


def test_comments_and_formatting_do_not_select():
    base = '''
    def test_a():
        x = [1, 2]
        assert x
    '''
    head = '''
    # a comment
    def test_a():
        x = [
            1,
            2,  # trailing
        ]
        assert x
    '''
    assert picked(base, head) == {}


def test_parametrize_change_selects_the_test():
    base = '''
    import pytest

    @pytest.mark.parametrize('v', [1, 2])
    def test_p(v):
        assert v
    '''
    head = base.replace('[1, 2]', '[1, 2, 3]')
    assert picked(base, head) == {'test_p': 'modified'}


def test_changed_helper_selects_tests_that_use_it():
    base = '''
    def make():
        return 1

    def other():
        return 2

    def test_uses_make():
        assert make()

    def test_uses_other():
        assert other()
    '''
    head = base.replace('return 1', 'return 10')
    assert picked(base, head) == {'test_uses_make': 'uses changed make'}


def test_helper_change_propagates_through_helpers():
    base = '''
    def inner():
        return 1

    def outer():
        return inner()

    def test_outer():
        assert outer()
    '''
    head = base.replace('return 1', 'return 2')
    assert picked(base, head) == {'test_outer': 'uses changed outer'}


def test_changed_fixture_selects_tests_requesting_it():
    base = '''
    import pytest

    @pytest.fixture
    def client():
        return 1

    def test_one(client):
        assert client

    def test_two():
        pass
    '''
    head = base.replace('return 1', 'return 2')
    assert picked(base, head) == {'test_one': 'uses changed client'}


def test_new_import_only_selects_nothing():
    base = '''
    def test_a():
        pass
    '''
    head = 'import os\n' + textwrap.dedent(base)
    assert picked(base, head) == {}


def test_setup_change_selects_class_and_subclasses():
    base = '''
    import unittest

    class Base(unittest.TestCase):
        def setUp(self):
            self.x = 1

        def test_base(self):
            pass

    class Sub(Base):
        def test_sub(self):
            pass

    class Other(unittest.TestCase):
        def test_other(self):
            pass
    '''
    head = base.replace('self.x = 1', 'self.x = 2')
    assert picked(base, head) == {
        'Base.test_base': 'setUp changed',
        'Sub.test_base': 'setUp changed',
        'Sub.test_sub': 'setUp changed',
    }


def test_module_autouse_fixture_change_selects_whole_file():
    base = '''
    import pytest

    @pytest.fixture(autouse=True)
    def env():
        yield

    def test_a():
        pass

    def test_b():
        pass
    '''
    head = base.replace('yield', 'yield 1')
    assert set(picked(base, head)) == {'test_a', 'test_b'}


def test_class_header_change_selects_its_tests():
    base = '''
    class TestA:
        def test_a(self):
            pass

    class TestB:
        def test_b(self):
            pass
    '''
    head = base.replace('class TestA:', 'class TestA(object):')
    assert picked(base, head) == {'TestA.test_a': 'class definition changed'}


def test_syntax_error_on_head_is_a_note():
    selected, notes = diff_file(PATH, 'x = 1\n', 'def test_a(:\n')
    assert selected == []
    assert notes and 'syntax error on head' in notes[0]


def test_syntax_error_on_base_treats_all_as_new():
    assert picked('def (:\n', 'def test_a():\n    pass\n') == {'test_a': 'new'}


def test_super_setup_call_does_not_spread_to_unrelated_classes():
    base = '''
    import unittest

    class TestA(unittest.TestCase):
        def setUp(self):
            self.x = 1

        def test_a(self):
            pass

    class TestB(unittest.TestCase):
        def setUp(self):
            super().setUp()

        def test_b(self):
            pass
    '''
    head = base.replace('self.x = 1', 'self.x = 2')
    assert picked(base, head) == {'TestA.test_a': 'setUp changed'}
