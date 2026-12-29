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
from review_checks.testing import check_snippet

RULE = 'no-assert-after-raising-call'
PATH = 'tests/unit/test_example.py'


def check(text, path=PATH):
    return [
        (v.rule_id, v.line, v.col)
        for v in check_snippet(RULE, path, textwrap.dedent(text))
    ]


@pytest.mark.parametrize(
    'text, expected',
    [
        pytest.param(
            """
            with self.assertRaises(ValueError):
                func()
                self.assertEqual(x, 1)
            """,
            [(4, 5)],
            id='unittest-assert-method',
        ),
        pytest.param(
            """
            with self.assertRaisesRegex(ValueError, 'bad'):
                func()
                mock_obj.assert_called_once_with(1)
            """,
            [(4, 5)],
            id='mock-assert-method',
        ),
        pytest.param(
            """
            with pytest.raises(ValueError):
                func()
                assert x == 1
            """,
            [(4, 5)],
            id='pytest-raises-assert-statement',
        ),
        pytest.param(
            """
            from pytest import raises
            with raises(errors.ClientError) as e:
                func()
                assert_equal(e, 1)
            """,
            [(5, 5)],
            id='bare-raises-and-assert-function',
        ),
        pytest.param(
            """
            with self.assertRaises(ValueError) as cm:
                obj = Thing()
                obj.run()
                self.assertTrue('a' in cm)
                self.assertTrue('b' in cm)
            """,
            [(5, 5), (6, 5)],
            id='setup-before-raising-call',
        ),
        pytest.param(
            """
            with mock.patch('x'), self.assertRaises(ValueError):
                func()
                self.assertFalse(y)
            """,
            [(4, 5)],
            id='one-of-several-items',
        ),
        pytest.param(
            """
            with self.assertRaises(ValueError):
                for item in items:
                    func(item)
                self.assertFalse(y)
            """,
            [(5, 5)],
            id='raising-call-in-compound-statement',
        ),
        pytest.param(
            """
            async def test():
                async with self.assertRaises(ValueError):
                    await func()
                    self.assertFalse(y)
            """,
            [(5, 9)],
            id='async-with',
        ),
        pytest.param(
            """
            with pytest.raises(expected_exception=ValueError):
                func()
                assert x
            """,
            [(4, 5)],
            id='expected-exception-keyword',
        ),
        pytest.param(
            """
            import pytest as pt
            with pt.raises(ValueError):
                func()
                assert x
            """,
            [(5, 5)],
            id='pytest-module-alias',
        ),
        pytest.param(
            """
            from pytest import raises as must_raise
            with must_raise(ValueError):
                func()
                assert x
            """,
            [(5, 5)],
            id='raises-function-alias',
        ),
        pytest.param(
            """
            with self.assertRaises(ValueError):
                with mock.patch('x'):
                    func()
                    self.assertTrue(x)
                self.assertTrue(y)
            """,
            [(5, 9), (6, 5)],
            id='nested-with-at-the-end',
        ),
        pytest.param(
            """
            with self.assertRaises(ValueError):
                if flag:
                    func()
                    self.assertTrue(x)
                else:
                    other()
                    self.assertTrue(y)
            """,
            [(5, 9), (8, 9)],
            id='nested-if-at-the-end',
        ),
        pytest.param(
            """
            with self.assertRaises(ValueError):
                obj = Foo()
                self.assertEqual(obj.x, 1)
                obj.run()
                self.assertTrue(obj.done)
            """,
            [(6, 5)],
            id='only-after-the-last-call',
        ),
    ],
)
def test_flagged(text, expected):
    assert check(text) == [(RULE, line, col) for line, col in expected]


@pytest.mark.parametrize(
    'text',
    [
        pytest.param(
            """
            with self.assertRaises(ValueError) as cm:
                func()
            self.assertIn('bad', str(cm.exception))
            """,
            id='assertion-after-the-block',
        ),
        pytest.param(
            """
            with pytest.raises(ValueError):
                assert check() == 1
            """,
            id='assertion-is-the-raising-call',
        ),
        pytest.param(
            """
            with self.assertRaises(ValueError):
                self.assertTrue(ready)
                func()
            """,
            id='assertion-before-the-raising-call',
        ),
        pytest.param(
            """
            with self.assertRaises(ValueError):
                x = 1
                self.assert_raises_helper(x)
            """,
            id='only-non-raising-setup-before',
        ),
        pytest.param(
            """
            with self.assertRaises(AssertionError):
                func()
                self.assertEqual(x, 1)
            """,
            id='expects-assertion-error',
        ),
        pytest.param(
            """
            with pytest.raises((ValueError, AssertionError)):
                func()
                assert x
            """,
            id='expects-assertion-error-in-tuple',
        ),
        pytest.param(
            """
            with self.assertRaises(self.failureException):
                func()
                self.assertEqual(x, 1)
            """,
            id='expects-failure-exception',
        ),
        pytest.param(
            """
            with self.assertWarns(UserWarning):
                func()
                self.assertEqual(x, 1)
            """,
            id='assert-warns-keeps-running',
        ),
        pytest.param(
            """
            with mock.patch('x'):
                func()
                self.assertEqual(x, 1)
            """,
            id='not-a-raises-block',
        ),
        pytest.param(
            """
            with other.raises(ValueError):
                func()
                assert x
            """,
            id='raises-on-another-object',
        ),
        pytest.param(
            """
            with self.assertRaises(ValueError):
                obj = Foo()
                self.assertEqual(obj.x, 1)
                obj.run()
            """,
            id='assertion-between-setup-and-raising-call',
        ),
        pytest.param(
            """
            with self.assertRaises(ValueError):
                with mock.patch('x'):
                    func()
                    self.assertTrue(x)
                other()
            """,
            id='nested-with-followed-by-a-call',
        ),
        pytest.param(
            """
            with self.assertRaises(ValueError):
                for item in items:
                    func(item)
                    self.assertTrue(item)
            """,
            id='loop-body-is-not-looked-into',
        ),
        pytest.param(
            """
            with pytest.raises(match='bad'):
                func()
                assert x
            """,
            id='unknown-expected-exception',
        ),
    ],
)
def test_allowed(text):
    assert check(text) == []


def test_nested_raises_block_is_checked_on_its_own():
    text = """
    with mock.patch('x'):
        with self.assertRaises(ValueError):
            func()
        self.assertEqual(x, 1)
        with self.assertRaises(KeyError):
            other()
            self.assertEqual(y, 2)
    """
    assert check(text) == [(RULE, 8, 9)]


def test_suppressed():
    text = """
    with self.assertRaises(ValueError):
        func()
        # review-check: allow no-assert-after-raising-call
        self.assertEqual(x, 1)
    """
    assert check(text) == []


def test_only_tests_are_in_scope():
    dead = (
        'with self.assertRaises(ValueError):\n'
        '    func()\n'
        '    self.assertEqual(x, 1)\n'
    )
    assert check(dead, path='tests/functional/test_x.py') == [(RULE, 3, 5)]
    with pytest.raises(AssertionError):
        check_snippet(RULE, 'awscli/clidriver.py', 'x = 1\n')
