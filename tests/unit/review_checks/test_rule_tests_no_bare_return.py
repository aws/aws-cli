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
from review_checks.rules.tests_no_bare_return import NoBareReturnInTests
from review_checks.testing import check_snippet

PATH = 'tests/functional/test_example.py'


def _check(source, path=PATH):
    return check_snippet(NoBareReturnInTests, path, textwrap.dedent(source))


def _lines(violations):
    return [(v.line, v.rule_id) for v in violations]


def test_flags_bare_return_before_first_assert():
    violations = _check(
        """\
        def test_operation(case):
            if not case.exposed:
                # Not exposed.
                return
            assert check(case)
        """
    )
    assert _lines(violations) == [(4, 'tests-no-bare-return')]
    assert 'test_operation' in violations[0].message
    assert 'pytest.skip' in violations[0].message


def test_flags_return_none_and_returns_in_test_without_checks():
    violations = _check(
        """\
        def test_none(case):
            if case.skipped:
                return None
            run(case)

        async def test_async(case):
            if case.skipped:
                return
            await run(case)
        """
    )
    assert _lines(violations) == [
        (3, 'tests-no-bare-return'),
        (8, 'tests-no-bare-return'),
    ]


def test_flags_methods_of_classes_and_nested_classes():
    violations = _check(
        """\
        class TestThing(unittest.TestCase):
            def test_method(self):
                if not self.enabled:
                    return
                self.assertTrue(self.thing.run())

            class TestInner:
                def test_inner(self):
                    return
        """
    )
    assert [v.line for v in violations] == [4, 9]


def test_flags_every_return_before_the_first_check():
    violations = _check(
        """\
        def test_x(case):
            if case.a:
                return
            for item in case.items:
                if item.b:
                    return
            assert case.ok
        """
    )
    assert [v.line for v in violations] == [3, 6]


@pytest.mark.parametrize(
    'check',
    [
        'assert x',
        'raise AssertionError(x)',
        'self.assertEqual(x, 1)',
        'mock.assert_called_once_with(x)',
        'self._assert_result(x)',
        'self._check_result(x)',
        'expect_failure(x)',
        'verify(x)',
        'pytest.fail(x)',
        'pytest.skip(x)',
        'self.skipTest(x)',
        'pytest.xfail(x)',
        'pytest.importorskip(x)',
        'self.fail(x)',
    ],
)
def test_return_after_a_check_is_allowed(check):
    violations = _check(
        f"""\
        def test_x(x):
            {check}
            if x:
                return
        """
    )
    assert violations == []


@pytest.mark.parametrize(
    'context',
    [
        'pytest.raises(ValueError)',
        'pytest.warns(UserWarning)',
        'pytest.deprecated_call()',
        'self.assertRaises(ValueError)',
        'self.assertLogs()',
    ],
)
def test_return_inside_a_checking_with_is_allowed(context):
    violations = _check(
        f"""\
        def test_x(x):
            with {context}:
                if x:
                    return
                run(x)
        """
    )
    assert violations == []


def test_return_in_loop_after_check_is_allowed():
    violations = _check(
        """\
        class TestCommands(unittest.TestCase):
            def test_get_is_registered(self):
                for entry in SUBCOMMANDS:
                    if entry['name'] == 'get':
                        self.assertIs(entry['command_class'], GetCommand)
                        return
                self.fail('get not found')
        """
    )
    assert violations == []


def test_same_line_check_before_return_is_allowed():
    violations = _check(
        """\
        def test_x(x):
            assert x; return
        """
    )
    assert violations == []


def test_same_file_helpers_that_check_count_as_checks():
    violations = _check(
        """\
        def compare(a, b):
            assert a == b

        def recursive(x):
            return recursive(x)

        class TestThing:
            def _compare(self, a):
                self.assertEqual(a, 1)

            def test_function_helper(self, x):
                compare(x, 1)
                if x:
                    return

            def test_method_helper(self, x):
                self._compare(x)
                if x:
                    return

            def test_recursive_helper_without_check(self, x):
                recursive(x)
                if x:
                    return
        """
    )
    assert [v.line for v in violations] == [24]


@pytest.mark.parametrize('order', ['assert_first', 'call_first'])
def test_mutually_recursive_helpers_reaching_a_check_count(order):
    if order == 'assert_first':
        body_b = 'self.assertTrue(1)\n                self.a()'
    else:
        body_b = 'self.a()\n                self.assertTrue(1)'
    violations = _check(
        f"""\
        class TestThing:
            def b(self):
                {body_b}

            def a(self):
                self.b()

            def test_1(self):
                self.b()

            def test_2(self):
                self.a()
                return
        """
    )
    assert violations == []


def test_mutually_recursive_helpers_without_check_do_not_count():
    violations = _check(
        """\
        class TestThing:
            def b(self):
                self.a()

            def a(self):
                self.b()

            def test_1(self):
                self.b()
                if self.x:
                    return

            def test_2(self):
                self.a()
                return
        """
    )
    assert [v.line for v in violations] == [11, 15]


@pytest.mark.parametrize(
    'call',
    [
        "subprocess.check_output(['ls'])",
        "subprocess.check_call(['ls'])",
        "check_output(['ls'])",
    ],
)
def test_subprocess_check_calls_are_not_checks(call):
    violations = _check(
        f"""\
        def test_x(y):
            {call}
            if y:
                return
            assert y
        """
    )
    assert [v.line for v in violations] == [4]


def test_methods_of_non_test_classes_are_ignored():
    violations = _check(
        """\
        class FakeRunner:
            def test_connection(self):
                if not self.ok:
                    return
                self.connect()

        class FakeClient(object):
            def test_connection(self):
                return

        class TestRunner(object):
            def test_run(self):
                return
        """
    )
    assert [v.line for v in violations] == [13]


def test_nested_functions_and_return_values_are_allowed():
    violations = _check(
        """\
        def test_x(mock_app):
            def side_effect(env):
                if env == 'ok':
                    return
                raise ValueError(env)

            async def run_async():
                return None

            callback = lambda: None
            class Fake:
                def run(self):
                    return
            mock_app.run(side_effect, run_async, callback, Fake)
        """
    )
    assert violations == []


def test_return_with_a_value_is_allowed():
    violations = _check(
        """\
        def test_x(x):
            if x:
                return 0
            run(x)
        """
    )
    assert violations == []


def test_non_tests_and_fixtures_are_ignored():
    violations = _check(
        """\
        import pytest

        def helper(x):
            if x:
                return
            run(x)

        @pytest.fixture
        def test_data():
            return

        @pytest.fixture(scope='module')
        def test_module_data():
            return

        class TestThing:
            def setUp(self):
                return
        """
    )
    assert violations == []


def test_only_test_modules_under_tests_are_in_scope():
    rule = NoBareReturnInTests()
    assert rule.applies_to('tests/unit/customizations/test_x.py')
    assert not rule.applies_to('tests/unit/customizations/utils.py')
    assert not rule.applies_to('tests/conftest.py')
    assert not rule.applies_to('awscli/test_x.py')


def test_suppression_with_reason():
    violations = _check(
        """\
        def test_x(case):
            if not case.exposed:
                return  # review-check: allow tests-no-bare-return
            assert case.ok
        """
    )
    assert violations == []


def test_unused_suppression_is_reported():
    violations = _check(
        """\
        def test_x(case):
            # review-check: allow tests-no-bare-return
            assert case.ok
        """
    )
    assert _lines(violations) == [(2, 'bad-suppression')]
