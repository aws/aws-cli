# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'test-no-duplicate-statements'
PATH = 'tests/functional/test_telemetry.py'

# The PR 10013 hunk.
PR_10013 = '''\
@skip_if_windows
class TestCLISessionDatabaseConnectionPermissions:
    def test_create_directory_with_secure_permissions(self):
        cache_dir = self.files.full_path('cache')

        with patch('awscli.telemetry._CACHE_DIR', cache_dir):
            with patch('awscli.telemetry._DATABASE_FILENAME', 'session.db'):
                from pathlib import Path

                cache_path = Path(cache_dir)
                with patch('awscli.telemetry._CACHE_DIR', cache_path):
                    conn = CLISessionDatabaseConnection()
'''

# The PR 10175 hunk (tests/functional/s3/test_cp_command.py).
PR_10175 = '''\
class TestCp(BaseCPCommandTest):
    def test_cp_with_sse_c_copy_source_fileb(self):
        self.run_cmd(cmdline, expected_rc=0)
        self.assertEqual(len(self.operations_called), 2)
        self.assertEqual(self.operations_called[0][0].name, 'HeadObject')
        self.assertEqual(self.operations_called[1][0].name, 'CopyObject')
        expected_head_args = {
            'Bucket': 'bucket-one',
            'Key': 'key.txt',
            'SSECustomerAlgorithm': 'AES256',
            'SSECustomerKey': key_contents,
        }
        self.assertDictEqual(self.operations_called[0][1], expected_head_args)

        self.assertEqual(self.operations_called[1][0].name, 'CopyObject')
'''


def test_flags_the_pr_10013_nested_patch():
    vs = check_snippet(RULE, PATH, PR_10013, dedent=False)
    assert lines_of(vs) == [11]
    assert vs[0].message == (
        "patches 'awscli.telemetry._CACHE_DIR' while the patch from line 6 "
        'is still active'
    )


def test_flags_the_pr_10175_repeated_assertion():
    vs = check_snippet(
        RULE,
        'tests/functional/s3/test_cp_command.py',
        PR_10175,
        dedent=False,
    )
    assert lines_of(vs) == [15]
    assert vs[0].message == (
        'repeats the assertion on line 6 with nothing in between that '
        'could change its outcome'
    )


@pytest.mark.parametrize(
    'src, line',
    [
        (
            '''\
            @mock.patch('awscli.telemetry.os.chmod')
            def test_x(m):
                with mock.patch('awscli.telemetry.os.chmod'):
                    pass
            ''',
            3,
        ),
        (
            '''\
            @mock.patch('a.b')
            @mock.patch('a.b')
            def test_x(m1, m2):
                pass
            ''',
            2,
        ),
        (
            '''\
            @mock.patch('a.b')
            class TestX(unittest.TestCase):
                @mock.patch('a.b')
                def test_x(self, m1, m2):
                    pass
            ''',
            3,
        ),
        (
            '''\
            def test_x(self):
                with mock.patch.object(os, 'chmod'), patch.object(os, 'chmod'):
                    pass
            ''',
            2,
        ),
        (
            '''\
            def test_x():
                assert len(out) == 2
                assert len(out) == 2
            ''',
            3,
        ),
    ],
)
def test_bad(src, line):
    assert lines_of(check_snippet(RULE, 'tests/unit/test_x.py', src)) == [line]


@pytest.mark.parametrize(
    'src',
    [
        # Sequential (not nested) patches of the same target.
        '''\
        def test_x(self):
            with patch('sys.stderr'):
                run()
            with patch('sys.stderr'):
                run()
        ''',
        # Different objects patched with the same attribute.
        '''\
        def test_x(self):
            with patch.object(a, 'x'):
                with patch.object(b, 'x'):
                    pass
        ''',
        # Something with side effects in between.
        '''\
        def test_x(self):
            self.assertEqual(lock.count, 0)
            lock.acquire()
            self.assertEqual(lock.count, 0)
        ''',
        # The asserted name is rebound.
        '''\
        def test_x(self):
            assert out == 'a'
            out = 'a'
            assert out == 'a'
        ''',
        # An object is mutated ("does not change the client").
        '''\
        def test_x(self):
            self.assertEqual(client.meta.region_name, 'us-west-2')
            config.region_name = 'us-east-1'
            self.assertEqual(client.meta.region_name, 'us-west-2')
        ''',
        # A call that is not a pure builtin inside the assertion.
        '''\
        def test_x(self):
            self.assertEqual(adder.add(1), 1)
            self.assertEqual(adder.add(1), 1)
        ''',
        # A custom assertion helper (may run the command again).
        '''\
        def test_x(self):
            self.assert_params_for_cmd(cmd, params)
            self.assert_params_for_cmd(cmd, params)
        ''',
        # Different blocks.
        '''\
        def test_x(self):
            if a:
                assert x == 1
            else:
                assert x == 1
        ''',
        # Not a test.
        '''\
        def helper(self):
            assert x == 1
            assert x == 1
        ''',
    ],
)
def test_good(src):
    assert check_snippet(RULE, 'tests/unit/test_x.py', src) == []


def test_mock_assertions_do_not_reset():
    src = '''\
        def test_x(self):
            self.assertEqual(m.call_count, 1)
            m.assert_called_once_with('a')
            self.assertEqual(m.call_count, 1)
        '''
    assert lines_of(check_snippet(RULE, 'tests/unit/test_x.py', src)) == [4]


def test_suppression_for_property_caching_tests():
    src = '''\
        def test_cached(self):
            self.assertEqual(obj.foo, 1)
            # lint: allow test-no-duplicate-statements -- tests the cache
            self.assertEqual(obj.foo, 1)
        '''
    assert check_snippet(RULE, 'tests/unit/test_x.py', src) == []


def test_diff_only():
    src = '''\
        def test_x():
            assert a == 1
            assert a == 1
            assert b == 1
            assert b == 1
        '''
    vs = check_snippet(
        RULE,
        'tests/unit/test_x.py',
        src,
        mode='diff',
        status='M',
        added_lines={5},
    )
    assert lines_of(vs) == [5]
