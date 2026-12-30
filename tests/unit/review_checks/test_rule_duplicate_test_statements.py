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
from review_checks.rules.duplicate_test_statements import (
    TestNoDuplicateStatements,
)
from review_checks.testing import check_snippet

RULE = TestNoDuplicateStatements
PATH = 'tests/unit/test_x.py'


def run(src, path=PATH):
    return check_snippet(RULE, path, textwrap.dedent(src))


def lines(violations):
    return [(v.rule_id, v.line) for v in violations]


def flagged(*line_numbers):
    return [('test-no-duplicate-statements', n) for n in line_numbers]


# The hunk from PR 10013 ("Why are we patching this twice?").
PR_10013 = """\
class TestCLISessionDatabaseConnectionPermissions:
    def test_create_directory_with_secure_permissions(self):
        cache_dir = self.files.full_path('cache')

        with patch('awscli.telemetry._CACHE_DIR', cache_dir):
            with patch('awscli.telemetry._DATABASE_FILENAME', 'session.db'):
                from pathlib import Path

                cache_path = Path(cache_dir)
                with patch('awscli.telemetry._CACHE_DIR', cache_path):
                    conn = CLISessionDatabaseConnection()
"""

# The hunk from PR 10175 ("Looks like this is already asserted").
PR_10175 = """\
class TestCp(BaseCPCommandTest):
    def test_cp_with_sse_c_copy_source_fileb(self):
        self.run_cmd(cmdline, expected_rc=0)
        self.assertEqual(len(self.operations_called), 2)
        self.assertEqual(self.operations_called[0][0].name, 'HeadObject')
        self.assertEqual(self.operations_called[1][0].name, 'CopyObject')
        expected_head_args = {
            'Bucket': 'bucket-one',
            'Key': 'key.txt',
        }
        self.assertDictEqual(self.operations_called[0][1], expected_head_args)

        self.assertEqual(self.operations_called[1][0].name, 'CopyObject')
"""


def test_flags_the_pr_10013_nested_patch():
    violations = run(PR_10013, 'tests/functional/test_telemetry.py')
    assert lines(violations) == flagged(10)
    assert violations[0].col == 22
    assert violations[0].message == (
        "patches 'awscli.telemetry._CACHE_DIR' while the patch from line 5 "
        'is still active'
    )


def test_flags_the_pr_10175_repeated_assertion():
    violations = run(PR_10175, 'tests/functional/s3/test_cp_command.py')
    assert lines(violations) == flagged(13)
    assert violations[0].message == (
        'repeats the assertion on line 6; if the repeat is intentional '
        '(e.g. testing a cache), suppress it with a reason'
    )


@pytest.mark.parametrize(
    'src, line',
    [
        pytest.param(
            """\
            @mock.patch('awscli.telemetry.os.chmod')
            def test_x(m):
                with mock.patch('awscli.telemetry.os.chmod'):
                    pass
            """,
            3,
            id='with-inside-decorator',
        ),
        pytest.param(
            """\
            @mock.patch('a.b')
            @mock.patch('a.b')
            def test_x(m1, m2):
                pass
            """,
            2,
            id='two-decorators',
        ),
        pytest.param(
            """\
            @mock.patch('a.b')
            class TestX(unittest.TestCase):
                @mock.patch('a.b')
                def test_x(self, m1, m2):
                    pass
            """,
            3,
            id='class-and-method-decorators',
        ),
        pytest.param(
            """\
            def test_x(self):
                with mock.patch.object(os, 'chmod'), patch.object(os, 'chmod'):
                    pass
            """,
            2,
            id='patch-object-same-with',
        ),
        pytest.param(
            """\
            def test_x(self):
                with patch('a.b'):
                    try:
                        with patch('a.b'):
                            pass
                    except ValueError:
                        pass
            """,
            4,
            id='nested-in-try',
        ),
        pytest.param(
            """\
            def test_x():
                assert len(out) == 2
                assert len(out) == 2
            """,
            3,
            id='plain-assert',
        ),
        pytest.param(
            """\
            def test_x(self):
                self.assertIn('a', out)
                # A comment and a blank line do not matter.

                self.assertIn(
                    'a',
                    out,
                )
            """,
            5,
            id='reformatted-copy',
        ),
        pytest.param(
            """\
            def test_x(self):
                for item in items:
                    self.assertTrue(item.ok)
                    self.assertTrue(item.ok)
            """,
            4,
            id='inside-loop',
        ),
        pytest.param(
            """\
            def test_x(self):
                self.assertEqual(m.call_count, 1)
                m.assert_called_once_with('a')
                self.assertEqual(m.call_count, 1)
            """,
            4,
            id='mock-assertion-in-between',
        ),
        pytest.param(
            """\
            def test_x(self):
                self.assertEqual(out, 1)
                other = 2
                self.assertEqual(out, 1)
            """,
            4,
            id='unrelated-name-rebound',
        ),
        pytest.param(
            """\
            class TestX:
                class TestInner:
                    async def test_x(self):
                        assert x == 1
                        assert x == 1
            """,
            5,
            id='nested-class-async-test',
        ),
        pytest.param(
            """\
            def test_x(self):
                assert sorted(d.keys()) == ['a']
                assert sorted(d.keys()) == ['a']
            """,
            3,
            id='sorted-of-pure-call',
        ),
        pytest.param(
            """\
            def test_x(self):
                self.assertEqual(m.call_count, 1)
                self.assertEqual(m.call_count, 1)
                self.assertTrue(done)
            """,
            3,
            id='followed-by-unrelated-assertion',
        ),
    ],
)
def test_flagged(src, line):
    assert lines(run(src)) == flagged(line)


@pytest.mark.parametrize(
    'src',
    [
        pytest.param(
            """\
            def test_x(self):
                with patch('sys.stderr'):
                    run()
                with patch('sys.stderr'):
                    run()
            """,
            id='sequential-patches',
        ),
        pytest.param(
            """\
            def test_x(self):
                with patch.object(a, 'x'):
                    with patch.object(b, 'x'):
                        pass
            """,
            id='same-attribute-different-objects',
        ),
        pytest.param(
            """\
            def test_x(self):
                with patch(target):
                    with patch(target):
                        pass
            """,
            id='non-literal-target',
        ),
        pytest.param(
            """\
            @mock.patch('a.b')
            def test_x(self):
                pass

            def test_y(self):
                with mock.patch('a.b'):
                    pass
            """,
            id='decorator-on-another-test',
        ),
        pytest.param(
            """\
            def test_x(self):
                self.assertEqual(lock.count, 0)
                lock.acquire()
                self.assertEqual(lock.count, 0)
            """,
            id='call-in-between',
        ),
        pytest.param(
            """\
            def test_x(self):
                assert out == 'a'
                out = 'a'
                assert out == 'a'
            """,
            id='name-rebound',
        ),
        pytest.param(
            """\
            def test_x(self):
                self.assertEqual(client.meta.region_name, 'us-west-2')
                config.region_name = 'us-east-1'
                self.assertEqual(client.meta.region_name, 'us-west-2')
            """,
            id='attribute-stored',
        ),
        pytest.param(
            """\
            async def test_x(self):
                assert queue.empty
                await asyncio.sleep(0)
                assert queue.empty
            """,
            id='await-in-between',
        ),
        pytest.param(
            """\
            def test_x(self):
                self.assertEqual(adder.add(1), 1)
                self.assertEqual(adder.add(1), 1)
            """,
            id='impure-call-in-assertion',
        ),
        pytest.param(
            """\
            def test_x(self):
                self.assert_params_for_cmd(cmd, params)
                self.assert_params_for_cmd(cmd, params)
            """,
            id='custom-assertion-helper',
        ),
        pytest.param(
            """\
            def test_x(self):
                if a:
                    assert x == 1
                else:
                    assert x == 1
            """,
            id='different-blocks',
        ),
        pytest.param(
            """\
            def test_x(self):
                self.assertEqual(x, 1)
                self.assertEqual(x, 2)
                self.assertNotEqual(x, 1)
            """,
            id='different-assertions',
        ),
        pytest.param(
            """\
            def helper(self):
                assert x == 1
                assert x == 1
            """,
            id='not-a-test',
        ),
        pytest.param(
            """\
            def test_x(self):
                self.assertEqual(self.q.get(), 'a')
                self.assertEqual(self.q.get(), 'a')
            """,
            id='queue-get-consumes',
        ),
        pytest.param(
            """\
            def test_x(self):
                m = mock.Mock()
                self.assertIsNotNone(m.get('k'))
                self.assertIsNotNone(m.get('k'))
                self.assertEqual(m.get.call_count, 2)
            """,
            id='mock-get-records-call',
        ),
        pytest.param(
            """\
            def test_x(self):
                assert list(it) == []
                assert list(it) == []
            """,
            id='list-of-iterator',
        ),
        pytest.param(
            """\
            def test_x(self):
                assert sorted(self.items) == [1]
                assert sorted(self.items) == [1]
            """,
            id='sorted-of-attribute',
        ),
        pytest.param(
            """\
            def test_content_property(self):
                self.assertEqual(self.response.content, b'data')
                self.assertEqual(self.response.content, b'data')
                self.assertEqual(self.response.raw.stream.call_count, 1)
            """,
            id='followed-by-call-count',
        ),
        pytest.param(
            """\
            def test_asks_once(self):
                self.assertEqual(target.hint, 'x')
                self.assertEqual(target.hint, 'x')
                ask.assert_called_once_with()
            """,
            id='followed-by-assert-called-once',
        ),
        pytest.param(
            """\
            def test_serialization_cache(self):
                self.assertEqual(shape.serialization['name'], 'other')
                self.assertEqual(shape.serialization['name'], 'other')
            """,
            id='test-named-for-caching',
        ),
        pytest.param(
            """\
            class TestCachedProperty(unittest.TestCase):
                def test_same_value(self):
                    self.assertEqual(c.foo, 'foo')
                    self.assertEqual(c.foo, 'foo')
            """,
            id='class-named-for-caching',
        ),
        pytest.param(
            """\
            @mock.patch('a')
            class TestOuter:
                @mock.patch('a')
                class TestInner:
                    pass

                @mock.patch('a')
                class TestOther:
                    def test_1(self, m):
                        pass
            """,
            id='outer-class-patch-does-not-reach-nested-class',
        ),
        pytest.param(
            """\
            def test_x():
                assert 'm' not in sys.modules
                import m
                assert 'm' not in sys.modules
            """,
            id='import-between-assertions',
        ),
    ],
)
def test_allowed(src):
    assert run(src) == []


def test_duplicate_class_patch_is_reported_once():
    src = """\
        @mock.patch('a')
        @mock.patch('a')
        class TestX:
            def test_1(self, m1, m2):
                pass

            def test_2(self, m1, m2):
                pass
        """
    assert lines(run(src)) == flagged(2)


def test_duplicate_class_patch_without_tests_is_reported():
    src = """\
        @mock.patch('a')
        @mock.patch('a')
        class TestX:
            pass
        """
    assert lines(run(src)) == flagged(2)


def test_files_outside_tests_are_not_in_scope():
    assert not RULE().applies_to('awscli/customizations/foo.py')
    assert not RULE().applies_to('tests/unit/helpers.py')
    assert RULE().applies_to('tests/functional/s3/test_cp.py')


def test_suppressed_intentional_repeat():
    src = """\
        def test_lazy(self):
            self.assertEqual(obj.foo, 1)
            # review-check: allow test-no-duplicate-statements
            self.assertEqual(obj.foo, 1)
        """
    assert run(src) == []


def test_suppressed_nested_patch():
    src = """\
        def test_x(self):
            with patch('a.b'):
                with patch('a.b'):  # review-check: allow test-no-duplicate-statements
                    pass
        """
    assert run(src) == []


def test_unused_suppression_is_reported():
    src = """\
        def test_x(self):
            assert x == 1
            # review-check: allow test-no-duplicate-statements
            assert x == 2
        """
    assert lines(run(src)) == [('bad-suppression', 3)]
