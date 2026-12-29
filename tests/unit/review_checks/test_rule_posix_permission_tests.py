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

RULE = 'posix-permission-tests-skip-windows'
PATH = 'tests/unit/customizations/test_cache.py'


def check(src, path=PATH):
    return check_snippet(RULE, path, textwrap.dedent(src))


def lines(violations):
    return [(v.line, v.rule_id) for v in violations]


@pytest.mark.parametrize(
    'assertion',
    [
        'assert stat.S_IMODE(os.stat(p).st_mode) == 0o600',
        'assert os.stat(p).st_mode & 0o777 == 0o700',
        'assert 0o777 & os.lstat(p).st_mode != 0o644',
        'self.assertEqual(stat.S_IMODE(os.lstat(p).st_mode), 0o600)',
        'self.assertEqual(0o600, S_IMODE(Path(p).stat().st_mode))',
        'self.assertNotEqual(S_IMODE(os.fstat(fd).st_mode), 0o644)',
        # agenttoolkit/test_agents.py style.
        'assert oct(p.stat().st_mode & 0o777) == oct(0o600)',
        'assert stat.S_IMODE(os.stat(p).st_mode) == stat.S_IRUSR | S_IWUSR',
    ],
)
def test_flags_unguarded_mode_assertions(assertion):
    violations = check(f'def test_mode(self, p):\n    {assertion}\n')
    assert lines(violations) == [(2, RULE)]
    assert violations[0].message.startswith(
        'test_mode asserts POSIX permission bits'
    )


@pytest.mark.parametrize(
    'src',
    [
        # PR 10013 (tests/unit/customizations/history/test_db.py).
        """\
        def test_mode(p):
            st = os.stat(p)
            assert stat.S_IMODE(st.st_mode) == 0o600
        """,
        """\
        def test_mode(self):
            permissions = os.stat(self.filename).st_mode & 0o777
            self.assertEqual(permissions, 0o600)
        """,
        # codeartifact/test_adapter_login.py style.
        """\
        def test_mode(self):
            file_mode = os.stat(self.path).st_mode
            self.assertEqual(stat.S_IMODE(file_mode), 0o600)
        """,
        """\
        class TestCache(unittest.TestCase):
            def test_mode(self):
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        """,
        """\
        async def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        def test_mode(p):
            m: int = stat.S_IMODE(os.stat(p).st_mode)
            assert m == 0o600
        """,
        # A mode helper (agentregistry/test_cache.py style).
        """\
        def _mode(path):
            return stat.S_IMODE(os.stat(path).st_mode)

        def test_mode(p):
            assert _mode(p) == 0o600
        """,
        # A mode helper method (codedeploy/test_install.py style).
        """\
        class TestModes(unittest.TestCase):
            def _mode(self, path=None):
                return stat.S_IMODE(os.stat(path or self.path).st_mode)

            def test_mode(self):
                self.assertEqual(self._mode(), 0o600)
        """,
    ],
)
def test_flags_other_unguarded_forms(src):
    assert len(check(src)) == 1


@pytest.mark.parametrize(
    'src',
    [
        # Skipped on the wrong platform.
        """\
        @pytest.mark.skipif(sys.platform == 'darwin', reason='macOS')
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        def test_mode(p):
            if sys.platform == 'darwin':
                return
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        # Asserting the mode only on Windows.
        """\
        def test_mode(p):
            if sys.platform == 'win32':
                assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        def test_mode(p):
            if os.name != 'nt':
                pass
            else:
                assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        # A condition that mentions Windows but is not the platform.
        """\
        @pytest.mark.skipif(not os.environ.get('WINDOWS_CI'), reason='')
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        # skipUnless keeps the test on Windows.
        """\
        @unittest.skipUnless(is_windows, 'Windows')
        def test_mode(self):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        class TestModes(unittest.TestCase):
            def setUp(self):
                if not is_windows:
                    self.skipTest('Windows only')

            def test_mode(self):
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        """,
        """\
        posix_only = pytest.mark.skipif(os.name == 'posix', reason='')

        @posix_only
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
    ],
)
def test_flags_guards_that_do_not_exclude_windows(src):
    assert len(check(src)) == 1


def test_reports_every_assertion():
    src = """\
        def test_modes(p, d):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
            assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
        """
    assert lines(check(src)) == [(2, RULE), (3, RULE)]


@pytest.mark.parametrize(
    'src',
    [
        """\
        @skip_if_windows('POSIX file modes')
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        # The tests.markers pytest mark, used bare.
        """\
        @skip_if_windows
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        @pytest.mark.skipif(os.name == 'nt', reason='POSIX')
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        @unittest.skipIf(platform.system() == 'Windows', 'POSIX')
        @mock.patch('os.umask')
        def test_mode(self, umask):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        @skip_if_windows('POSIX file modes')
        class TestModes(unittest.TestCase):
            def test_mode(self):
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        """,
        """\
        @pytest.mark.skipif(sys.platform == 'win32', reason='POSIX')
        class TestOuter:
            class TestInner:
                def test_mode(self, p):
                    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        # A module-level alias (agentregistry/test_sign_out.py).
        """\
        posix_only = pytest.mark.skipif(os.name == 'nt', reason='modes')

        @posix_only
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        pytestmark = [pytest.mark.skipif(sys.platform == 'win32', reason='')]

        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        # An inner platform guard (agenttoolkit/test_atomic.py).
        """\
        def test_mode(p):
            write(p)
            if os.name != 'nt':
                assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        def test_mode(self, p):
            if platform.system() == 'Windows':
                self.skipTest('POSIX modes')
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        def test_mode(p):
            if sys.platform == 'win32':
                return
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        class TestModes(unittest.TestCase):
            def setUp(self):
                if is_windows:
                    self.skipTest('POSIX modes')

            def test_mode(self):
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        """,
        # codedeploy/test_install.py and amplifygen3/local/test_stop.py.
        """\
        @unittest.skipIf(os.name != 'posix', 'POSIX file modes only')
        class TestModes(unittest.TestCase):
            def test_mode(self):
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        """,
        """\
        @unittest.skipUnless(os.name == 'posix', 'POSIX')
        def test_mode(self):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        # agenttoolkit/test_hooks.py.
        """\
        @pytest.mark.skipif(
            os.name == 'nt' or os.geteuid() == 0, reason='POSIX, not root'
        )
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        @pytest.mark.skipif("sys.platform.startswith('win')", reason='')
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        @pytest.mark.skipif(platform.system().lower() == 'windows', reason='')
        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        def test_mode(p):
            if is_windows:
                assert stat.S_IMODE(os.stat(p).st_mode) == 0o444
            else:
                assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        """\
        def test_mode(p):
            if not is_windows:
                assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
    ],
)
def test_allows_skipped_tests(src):
    assert check(src) == []


@pytest.mark.parametrize(
    'src',
    [
        # Comparing with a captured mode works on Windows too.
        """\
        def test_mode_kept(p):
            before = os.stat(p).st_mode
            touch(p)
            assert os.stat(p).st_mode == before
        """,
        # A mock stat result.
        """\
        def test_mode(mock_stat):
            result = mock.Mock(st_mode=0o100600)
            assert stat.S_IMODE(result.st_mode) == 0o600
        """,
        # Single bits such as S_IRUSR are honored on Windows.
        """\
        def test_readable(p):
            assert os.stat(p).st_mode & stat.S_IRUSR == stat.S_IRUSR
        """,
        # Masked bits that a Windows mode also has.
        """\
        def test_readable(p):
            assert os.stat(p).st_mode & 0o400 == 0o400
        """,
        """\
        def test_writable(p):
            assert os.stat(p).st_mode & 0o600 == 0o600
        """,
        # Not a permission literal.
        """\
        def test_type(p):
            assert os.stat(p).st_mode & 0o170000 == 0o100000
        """,
        # Not a test function.
        """\
        def assert_private(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """,
        # Modes a Windows stat reports, which chmod can set there.
        """\
        def test_read_only(p):
            os.chmod(p, 0o444)
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o444
        """,
        """\
        def test_writable(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o666
        """,
        # A mock's stat(), which takes a path, unlike pathlib's.
        """\
        def test_mode(m):
            assert stat.S_IMODE(m.stat('x').st_mode) == 0o600
        """,
        """\
        def test_mode(mock_path):
            assert stat.S_IMODE(mock_path.stat().st_mode) == 0o600
        """,
        # Mode-like literals compared with each other.
        """\
        def test_ordering(p):
            assert sorted([0o600, 0o700]) == [0o600, 0o700]
        """,
    ],
)
def test_allows_non_mode_assertions(src):
    assert check(src) == []


def test_early_return_in_setup_is_not_a_skip():
    src = """\
        class TestModes(unittest.TestCase):
            def setUp(self):
                if os.name == 'nt':
                    return

            def test_mode(self):
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        """
    assert lines(check(src)) == [(7, RULE)]


def test_platform_if_outside_the_test_does_not_count():
    src = """\
        if os.name != 'nt':
            HOME = '/home'

        def test_mode(p):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """
    assert lines(check(src)) == [(5, RULE)]


def test_suppressed():
    src = """\
        def test_mode(p):
            # review-check: allow posix-permission-tests-skip-windows
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
        """
    assert check(src) == []


def test_only_checks_tests():
    with pytest.raises(AssertionError):
        check('x = 1\n', path='awscli/customizations/cache.py')
