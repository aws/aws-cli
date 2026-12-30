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
import textwrap

import pytest
from review_checks.rules.unittest_skip_on_plain_class import (
    UnittestSkipOnPlainClass,
)
from review_checks.testing import check_snippet

RULE_ID = UnittestSkipOnPlainClass.id
PATH = 'tests/functional/test_mod.py'


def check(source, path=PATH):
    return [
        (v.line, v.col, v.rule_id)
        for v in check_snippet(
            UnittestSkipOnPlainClass, path, textwrap.dedent(source)
        )
    ]


@pytest.mark.parametrize(
    'imports, decorator',
    [
        ('import unittest', "unittest.skip('r')"),
        ('import unittest', "unittest.skipIf(True, 'r')"),
        ('import unittest', "unittest.skipUnless(False, 'r')"),
        ('import unittest as ut', "ut.skipIf(True, 'r')"),
        ('from unittest import skipIf', "skipIf(True, 'r')"),
        ('from unittest import skip as nope', "nope('r')"),
        ('from awscli.testutils import unittest', "unittest.skip('r')"),
        ('from tests import unittest', "unittest.skip('r')"),
        (
            'from awscli.testutils import skip_if_windows',
            "skip_if_windows('r')",
        ),
        ('from awscli.testutils import if_windows', "if_windows('r')"),
        (
            'from awscli.testutils import skip_if_case_sensitive',
            'skip_if_case_sensitive()',
        ),
        ('import awscli.testutils', "awscli.testutils.skip_if_windows('r')"),
        ('from awscli import testutils', "testutils.skip_if_windows('r')"),
        ('from tests import skip_if_windows', "skip_if_windows('r')"),
        ('from tests import requires_crt', 'requires_crt()'),
        (
            'from tests import skip_if_using_serial_implementation',
            "skip_if_using_serial_implementation('r')",
        ),
        (
            'from tests.utils.botocore import skip_if_windows',
            "skip_if_windows('r')",
        ),
        (
            'from tests.utils.botocore import '
            'skip_unless_has_memory_collection',
            'skip_unless_has_memory_collection',
        ),
        (
            'from tests.utils.s3transfer import requires_crt',
            "requires_crt('r')",
        ),
    ],
)
def test_flags_unittest_skip_on_plain_class(imports, decorator):
    source = f'{imports}\n\n\n@{decorator}\nclass TestThing:\n    pass\n'
    assert check(source) == [(4, 2, RULE_ID)]


@pytest.mark.parametrize(
    'bases',
    ['', '()', '(object)', '(Base)', '(Base, object)', '(Child)'],
)
def test_flags_classes_with_only_plain_bases(bases):
    source = f"""\
    import unittest


    class Base:
        pass


    class Child(Base):
        pass


    @unittest.skip('r')
    class TestThing{bases}:
        pass
    """
    assert check(source) == [(12, 2, RULE_ID)]


def test_flags_each_skip_decorator_and_nested_classes():
    source = """\
    import unittest
    from awscli.testutils import skip_if_windows


    def make():
        @skip_if_windows('r')
        @unittest.skipIf(True, 'r')
        class TestInner:
            pass
        return TestInner
    """
    assert check(source) == [(6, 6, RULE_ID), (7, 6, RULE_ID)]


def test_message_names_decorator_and_class():
    source = """\
    from awscli.testutils import skip_if_windows


    @skip_if_windows('r')
    class TestThing:
        pass
    """
    [violation] = check_snippet(
        UnittestSkipOnPlainClass, PATH, textwrap.dedent(source)
    )
    assert 'skip_if_windows' in violation.message
    assert 'TestThing' in violation.message


@pytest.mark.parametrize(
    'path, imports',
    [
        ('tests/test_mod.py', 'from . import unittest'),
        ('tests/functional/test_mod.py', 'from .. import skip_if_windows'),
        ('tests/test_mod.py', 'from . import skip_if_windows'),
        ('tests/utils/s3transfer/sub.py', 'from . import requires_crt'),
    ],
)
def test_resolves_relative_imports(path, imports):
    name = imports.split()[-1]
    call = "unittest.skip('r')" if name == 'unittest' else f"{name}('r')"
    source = f'{imports}\n\n\n@{call}\nclass TestThing:\n    pass\n'
    assert check(source, path) == [(4, 2, RULE_ID)]


def test_recognizes_helper_in_its_defining_module():
    source = """\
    import unittest


    def skip_unless_has_memory_collection(cls):
        return unittest.skip('r')(cls)


    @skip_unless_has_memory_collection
    class Plain:
        pass
    """
    assert check(source, 'tests/utils/botocore/__init__.py') == [
        (8, 2, RULE_ID)
    ]


@pytest.mark.parametrize(
    'bases',
    [
        '(unittest.TestCase)',
        '(TestCase)',
        '(BaseAWSCommandParamsTest)',
        '(Local)',
        '(Base, unittest.TestCase)',
        '(make_base())',
        '(metaclass=Meta)',
        '(Unknown, object)',
    ],
)
def test_allows_classes_that_may_be_test_cases(bases):
    source = f"""\
    import unittest
    from unittest import TestCase

    from awscli.testutils import BaseAWSCommandParamsTest


    class Base:
        pass


    class Local(unittest.TestCase):
        pass


    @unittest.skip('r')
    class TestThing{bases}:
        pass
    """
    assert check(source) == []


@pytest.mark.parametrize(
    'source',
    [
        # pytest marks, including the tests.markers helpers of the same
        # name, work on plain classes.
        'from tests.markers import skip_if_windows\n\n'
        '@skip_if_windows\nclass TestThing:\n    pass\n',
        'from tests import markers\n\n'
        '@markers.skip_if_windows\nclass TestThing:\n    pass\n',
        "import pytest\n\n@pytest.mark.skip('r')\nclass TestThing:\n"
        '    pass\n',
        # Methods and functions are skipped through SkipTest, which works.
        'import unittest\n\nclass TestThing:\n'
        "    @unittest.skip('r')\n    def test_a(self):\n        pass\n",
        "import unittest\n\n@unittest.skip('r')\ndef test_a():\n    pass\n",
        # An unresolved or unrelated name is not a unittest skip.
        "@skip_if_windows('r')\nclass TestThing:\n    pass\n",
        "from somewhere import skip\n\n@skip('r')\nclass TestThing:\n"
        '    pass\n',
        'import unittest\n\n@unittest.expectedFailure\nclass TestThing:\n'
        '    pass\n',
        # A relative import that climbs past the top package resolves to
        # nothing.
        "from ... import skip_if_windows\n\n@skip_if_windows('r')\n"
        'class TestThing:\n    pass\n',
    ],
)
def test_allows(source):
    assert check(source) == []


def test_suppressed():
    source = """\
    import unittest


    # review-check: allow unittest-skip-on-plain-class
    @unittest.skip('r')
    class TestThing:
        pass
    """
    assert check(source) == []


def test_unused_suppression_is_reported():
    source = """\
    import unittest


    # review-check: allow unittest-skip-on-plain-class
    @unittest.skip('r')
    class TestThing(unittest.TestCase):
        pass
    """
    assert [rule for _, _, rule in check(source)] == ['bad-suppression']


def test_scope_is_tests_only():
    rule = UnittestSkipOnPlainClass()
    assert rule.applies_to('tests/unit/test_x.py')
    assert not rule.applies_to('awscli/testutils.py')
    assert not rule.applies_to('scripts/foo.py')


@pytest.mark.parametrize(
    'subclasses',
    [
        'class TestX(SkipMixin, unittest.TestCase):\n    pass\n',
        'class Middle(SkipMixin):\n    pass\n\n\n'
        'class TestX(Middle, unittest.TestCase):\n    pass\n',
        'def make():\n'
        '    class TestX(SkipMixin, unittest.TestCase):\n'
        '        pass\n'
        '    return TestX\n',
    ],
)
def test_allows_skip_on_mixin_inherited_by_test_case(subclasses):
    # __unittest_skip__ is inherited, so the TestCase subclass is skipped.
    source = (
        'import unittest\n\n\n'
        "@unittest.skip('r')\nclass SkipMixin:\n    pass\n\n\n" + subclasses
    )
    assert check(source) == []


def test_flags_skip_on_mixin_inherited_only_by_plain_classes():
    source = """\
    import unittest


    @unittest.skip('r')
    class SkipMixin:
        pass


    class TestX(SkipMixin):
        pass
    """
    assert check(source) == [(4, 2, RULE_ID)]


@pytest.mark.parametrize(
    'alias',
    [
        "posix_only = unittest.skipUnless(False, 'r')",
        'posix_only = unittest.skip',
        "posix_only: object = unittest.skipIf(True, 'r')",
        "posix_only = skip_if_windows('r')",
    ],
)
def test_flags_skip_saved_in_module_variable(alias):
    source = f"""\
    import unittest

    from awscli.testutils import skip_if_windows

    {alias}


    @posix_only
    class TestThing:
        pass
    """
    assert check(source) == [(8, 2, RULE_ID)]


def test_allows_module_variable_rebound_to_something_else():
    source = """\
    import unittest

    posix_only = unittest.skip('r')
    posix_only = object()


    @posix_only
    class TestThing:
        pass
    """
    assert check(source) == []


def test_function_local_import_does_not_override_module_binding():
    source = """\
    from tests.markers import skip_if_windows


    def helper():
        from awscli.testutils import skip_if_windows

        return skip_if_windows


    @skip_if_windows
    class TestThing:
        pass
    """
    assert check(source) == []


def test_function_local_import_does_not_hide_module_binding():
    source = """\
    from awscli.testutils import skip_if_windows


    def helper():
        from tests.markers import skip_if_windows

        return skip_if_windows


    @skip_if_windows('r')
    class TestThing:
        pass
    """
    assert check(source) == [(10, 2, RULE_ID)]


def test_function_local_import_applies_to_classes_in_that_function():
    source = """\
    from tests.markers import skip_if_windows


    def make():
        from awscli.testutils import skip_if_windows

        @skip_if_windows('r')
        class TestInner:
            pass

        return TestInner


    @skip_if_windows
    class TestOuter:
        pass
    """
    assert check(source) == [(7, 6, RULE_ID)]


def test_module_level_import_in_conditional_block_is_resolved():
    source = """\
    try:
        from awscli.testutils import skip_if_windows
    except ImportError:
        pass


    @skip_if_windows('r')
    class TestThing:
        pass
    """
    assert check(source) == [(7, 2, RULE_ID)]
