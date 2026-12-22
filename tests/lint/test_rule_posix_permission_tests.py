# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'posix-permission-tests-skip-windows'
PATH = 'tests/unit/customizations/test_cache.py'


@pytest.mark.parametrize(
    'assertion',
    [
        'assert stat.S_IMODE(os.stat(p).st_mode) == 0o600',
        'assert os.stat(p).st_mode & 0o777 == 0o700',
        'self.assertEqual(stat.S_IMODE(os.lstat(p).st_mode), 0o600)',
        'assert 0o600 == S_IMODE(Path(p).stat().st_mode)',
    ],
)
def test_unguarded_mode_assertions(assertion):
    src = f'def test_mode(self, p):\n    {assertion}\n'
    vs = check_snippet(RULE, PATH, src, dedent=False)
    assert lines_of(vs) == [2]
    assert vs[0].message == (
        'test_mode asserts POSIX permission bits without a Windows skip'
    )


def test_stat_result_assigned_to_a_name():
    src = '''\
        def test_mode(tmp_path):
            st = os.stat(tmp_path / 'f')
            assert stat.S_IMODE(st.st_mode) == 0o600
        '''
    assert lines_of(check_snippet(RULE, PATH, src)) == [3]


@pytest.mark.parametrize(
    'src',
    [
        '''\
        @skip_if_windows('POSIX file modes')
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        ''',
        '''\
        @pytest.mark.skipif(os.name == 'nt', reason='POSIX')
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        ''',
        '''\
        @skip_if_windows('POSIX file modes')
        class TestModes(unittest.TestCase):
            def test_mode(self):
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        ''',
        # A module-level alias (agentregistry/test_sign_out.py).
        '''\
        posix_only = pytest.mark.skipif(os.name == 'nt', reason='modes')

        @posix_only
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        ''',
        '''\
        pytestmark = [pytest.mark.skipif(sys.platform == 'win32', reason='')]

        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        ''',
        # An inner platform guard (agenttoolkit/test_atomic.py).
        '''\
        def test_mode(p):
            write(p)
            if os.name != 'nt':
                assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        ''',
        '''\
        def test_mode(self, p):
            if platform.system() == 'Windows':
                self.skipTest('POSIX modes')
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        ''',
        # Comparing with a captured mode is Windows-safe.
        '''\
        def test_mode_kept(p):
            before = os.stat(p).st_mode
            touch(p)
            assert os.stat(p).st_mode == before
        ''',
        # A mock stat result.
        '''\
        def test_mode(mock_stat):
            result = mock.Mock(st_mode=0o100600)
            assert stat.S_IMODE(result.st_mode) == 0o600
        ''',
        # Not a test function.
        '''\
        def helper(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        ''',
    ],
)
def test_good(src):
    assert check_snippet(RULE, PATH, src) == []


def test_testutils_marker_on_a_plain_class_does_not_skip():
    # PR 11109: unittest.skipIf is ignored on a non-TestCase class.
    src = '''\
        @skip_if_windows('POSIX file modes')
        class TestSocketChecks:
            def test_mode(self, p):
                assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        '''
    vs = check_snippet(RULE, PATH, src)
    assert lines_of(vs) == [4]
    assert 'plain pytest class' in vs[0].message


def test_pytest_mark_on_a_plain_class_is_fine():
    src = '''\
        @pytest.mark.skipif(os.name == 'nt', reason='POSIX')
        class TestSocketChecks:
            def test_mode(self, p):
                assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        '''
    assert check_snippet(RULE, PATH, src) == []


# Part 2: the duplicate tests.markers helper ------------------------------


def test_flags_the_pr_11109_marker_forms():
    src = '''\
        from tests import markers
        from tests.markers import skip_if_windows


        @markers.skip_if_windows
        class TestSocketChecks:
            pass
        '''
    vs = check_snippet(RULE, PATH, src)
    assert lines_of(vs) == [1, 2, 5]


def test_awscli_testutils_import_is_fine():
    src = 'from awscli.testutils import skip_if_windows\n'
    assert check_snippet(RULE, PATH, src) == []


def test_marker_import_only_on_added_lines():
    src = '''\
        from tests.markers import skip_if_windows
        import os
        '''
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={2}
    )
    assert vs == []
