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
import contextlib
import io
import os
import stat
import sys
import zipfile

import pytest

from awscli.localfs import (
    FileSystemPolicy,
    LinkAtWriteTarget,
    LocalFS,
    PathKind,
    PathOutsideRoot,
    PolicyNotEnforceable,
    PolicyViolation,
    SkipReport,
    SkipReporting,
    SymlinkMode,
)

needs_symlinks = pytest.mark.skipif(
    sys.platform == 'win32', reason='symlinks need privileges on Windows'
)


def legacy_make_zip(filename, source_root):
    """Copy of cloudformation package's make_zip at 8d5c629108."""
    zipfile_name = f"{filename}.zip"
    source_root = os.path.abspath(source_root)
    with open(zipfile_name, 'wb') as f:
        zip_file = zipfile.ZipFile(f, 'w', zipfile.ZIP_DEFLATED)
        with contextlib.closing(zip_file) as zf:
            for root, dirs, files in os.walk(source_root, followlinks=True):
                for filename in files:
                    full_path = os.path.join(root, filename)
                    relative_path = os.path.relpath(full_path, source_root)
                    zf.write(full_path, relative_path)
    return zipfile_name


@pytest.fixture
def tree(tmp_path):
    """src/app.py, src/_lib/util.py, src/lib -> _lib, src/shared -> outside."""
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'id_rsa').write_text('secret')
    src = tmp_path / 'src'
    (src / '_lib').mkdir(parents=True)
    (src / 'app.py').write_text('print(1)')
    (src / '_lib' / 'util.py').write_text('x = 1')
    (src / 'empty').mkdir()
    os.chmod(src / 'app.py', 0o755)
    if sys.platform != 'win32':
        os.symlink(src / '_lib', src / 'lib')
        os.symlink(outside, src / 'shared')
        os.symlink(outside / 'id_rsa', src / 'key')
    return src


def names(entries):
    return {e.relative_path.replace(os.sep, '/') for e in entries}


class TestPolicy:
    def test_defaults_match_today(self):
        policy = FileSystemPolicy()
        assert policy.symlinks is SymlinkMode.FOLLOW
        assert policy.link_at_write_target is LinkAtWriteTarget.WRITE_THROUGH
        assert policy.allow_special_files
        assert not policy.read_only

    def test_narrow_cannot_loosen_locked_field(self):
        policy = FileSystemPolicy(
            symlinks=SymlinkMode.SKIP, locked=frozenset({'symlinks'})
        )
        assert policy.narrow(symlinks=SymlinkMode.ERROR).symlinks is (
            SymlinkMode.ERROR
        )
        with pytest.raises(PolicyViolation):
            policy.narrow(symlinks=SymlinkMode.FOLLOW)

    def test_narrow_read_only_locked(self):
        policy = FileSystemPolicy(
            read_only=True, locked=frozenset({'read_only'})
        )
        with pytest.raises(PolicyViolation):
            policy.narrow(read_only=False)


class TestResolve:
    def test_relative_to_base_dir(self, tmp_path):
        fs = LocalFS()
        lp = fs.resolve(
            'a/../b.txt', kind=PathKind.INPUT_FILE, base_dir=tmp_path
        )
        # Kept as spelled, so the kernel resolves it as open() would.
        assert lp.path == os.path.join(str(tmp_path), 'a/../b.txt')
        assert lp.absolute == str(tmp_path / 'b.txt')
        assert lp.original == 'a/../b.txt'
        assert os.fspath(lp) == lp.path

    def test_normalize_opt_in(self, tmp_path):
        lp = LocalFS().resolve(
            'a/../b.txt',
            kind=PathKind.INPUT_FILE,
            base_dir=tmp_path,
            normalize=True,
        )
        assert lp.path == str(tmp_path / 'b.txt')

    def test_no_expansion_by_default(self, tmp_path):
        lp = LocalFS().resolve(
            '~/x', kind=PathKind.INPUT_FILE, base_dir=tmp_path
        )
        # Opened as spelled: the separator in '~/x' is kept as given.
        assert lp.path == os.path.join(str(tmp_path), '~/x')

    def test_expand_user(self):
        lp = LocalFS().resolve(
            '~/x', kind=PathKind.INPUT_FILE, expand_user=True
        )
        assert lp.path == os.path.expanduser('~/x')

    def test_must_exist(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            LocalFS().resolve(
                str(tmp_path / 'nope'),
                kind=PathKind.INPUT_ANY,
                must_exist=True,
            )

    def test_containment(self, tmp_path):
        fs = LocalFS(FileSystemPolicy(root=str(tmp_path / 'a')))
        with pytest.raises(PathOutsideRoot):
            fs.resolve(str(tmp_path / 'b'), kind=PathKind.INPUT_FILE)

    @needs_symlinks
    def test_containment_sees_through_links(self, tree, tmp_path):
        fs = LocalFS(FileSystemPolicy(root=str(tree)))
        with pytest.raises(PathOutsideRoot):
            fs.resolve(
                str(tree / 'shared' / 'id_rsa'), kind=PathKind.INPUT_FILE
            )


class TestWalk:
    @needs_symlinks
    @pytest.mark.parametrize(
        'mode, expected',
        [
            (
                SymlinkMode.FOLLOW,
                {
                    'app.py',
                    '_lib/util.py',
                    'lib/util.py',
                    'shared/id_rsa',
                    'key',
                },
            ),
            (
                SymlinkMode.WITHIN_ROOT,
                {'app.py', '_lib/util.py', 'lib/util.py'},
            ),
            (SymlinkMode.SKIP, {'app.py', '_lib/util.py'}),
        ],
    )
    def test_modes(self, tree, mode, expected):
        fs = LocalFS(FileSystemPolicy(symlinks=mode))
        report = SkipReport()
        assert names(fs.walk(tree, report=report)) == expected
        if mode is SymlinkMode.FOLLOW:
            assert not report
        else:
            skipped = {os.path.basename(p) for p, _ in report}
            assert {'shared', 'key'} <= skipped

    @needs_symlinks
    def test_error_mode(self, tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.ERROR))
        with pytest.raises(PolicyViolation):
            list(fs.walk(tree))

    def test_exclude_prunes(self, tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.SKIP))
        assert names(fs.walk(tree, exclude=['_lib'])) == {'app.py'}

    @needs_symlinks
    def test_loop_detected_outside_follow(self, tmp_path):
        (tmp_path / 'd').mkdir()
        (tmp_path / 'd' / 'f').write_text('x')
        os.symlink(tmp_path / 'd', tmp_path / 'd' / 'loop')
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.WITHIN_ROOT))
        report = SkipReport()
        assert names(fs.walk(tmp_path, report=report)) == {'d/f'}
        assert [r for _, r in report] == ['symbolic link loop']

    @needs_symlinks
    def test_order_matches_os_walk(self, tree):
        expected = []
        for root, _, files in os.walk(tree, followlinks=True):
            for f in files:
                expected.append(os.path.relpath(os.path.join(root, f), tree))
        got = [e.relative_path for e in LocalFS().walk(tree)]
        assert got == expected


class TestBuildZip:
    def test_golden_folder_zip_is_byte_identical(self, tree, tmp_path):
        legacy = legacy_make_zip(str(tmp_path / 'legacy'), tree)
        fs = LocalFS()
        with fs.build_zip(fs.resolve(str(tree), kind=PathKind.INPUT_DIR)) as z:
            with open(z, 'rb') as a, open(legacy, 'rb') as b:
                assert a.read() == b.read()
        assert not os.path.exists(z)

    def test_single_file_zip(self, tree):
        fs = LocalFS()
        with fs.build_zip(str(tree / 'app.py')) as z:
            with zipfile.ZipFile(z) as zf:
                assert zf.namelist() == ['app.py']
                assert zf.read('app.py') == b'print(1)'
                if sys.platform != 'win32':
                    # Windows has no exec bit to carry over.
                    mode = zf.getinfo('app.py').external_attr >> 16
                    assert mode & 0o111

    def test_deterministic_layout_is_stable(self, tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.SKIP))
        digests = []
        for _ in range(2):
            os.utime(tree / 'app.py')
            with fs.build_zip(str(tree), layout='deterministic') as z:
                with open(z, 'rb') as f:
                    digests.append(f.read())
        assert digests[0] == digests[1]

    def test_temp_archive_removed_on_failure(self, tree):
        fs = LocalFS()
        seen = []
        with pytest.raises(RuntimeError):
            with fs.build_zip(str(tree)) as z:
                seen.append(z)
                raise RuntimeError()
        assert not os.path.exists(seen[0])


class TestWrite:
    def test_in_place_write(self, tmp_path):
        fs = LocalFS()
        target = tmp_path / 'out.txt'
        target.write_text('old content')
        with fs.open_write(str(target), binary=False) as f:
            f.write('new')
        assert target.read_text() == 'new'

    def test_atomic_write_failure_leaves_target(self, tmp_path):
        fs = LocalFS()
        target = tmp_path / 'out.txt'
        target.write_text('old')
        with pytest.raises(RuntimeError):
            with fs.open_write(str(target), binary=False, atomic=True) as f:
                f.write('partial')
                raise RuntimeError()
        assert target.read_text() == 'old'
        assert os.listdir(tmp_path) == ['out.txt']

    @pytest.mark.skipif(sys.platform == 'win32', reason='POSIX modes')
    def test_secret_created_0600(self, tmp_path):
        fs = LocalFS()
        for atomic in (False, True):
            target = tmp_path / f'secret-{atomic}'
            with fs.open_write(str(target), secret=True, atomic=atomic) as f:
                f.write(b'x')
            assert stat.S_IMODE(os.stat(target).st_mode) == 0o600

    @pytest.mark.skipif(sys.platform == 'win32', reason='POSIX modes')
    def test_atomic_preserves_mode(self, tmp_path):
        target = tmp_path / 'cfg'
        target.write_text('a')
        os.chmod(target, 0o640)
        with LocalFS().open_write(str(target), atomic=True) as f:
            f.write(b'b')
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o640

    @needs_symlinks
    @pytest.mark.parametrize(
        'kwargs',
        [
            {'atomic': False},
            {
                'atomic': True,
                'link_at_target': LinkAtWriteTarget.WRITE_THROUGH,
            },
        ],
    )
    def test_write_through_link(self, tmp_path, kwargs):
        real = tmp_path / 'real'
        real.write_text('a')
        os.symlink(real, tmp_path / 'link')
        with LocalFS().open_write(str(tmp_path / 'link'), **kwargs) as f:
            f.write(b'b')
        assert os.path.islink(tmp_path / 'link')
        assert real.read_text() == 'b'

    @needs_symlinks
    def test_atomic_replaces_link_itself_by_default(self, tmp_path):
        real = tmp_path / 'real'
        real.write_text('a')
        os.symlink(real, tmp_path / 'link')
        with LocalFS().open_write(str(tmp_path / 'link'), atomic=True) as f:
            f.write(b'b')
        assert not os.path.islink(tmp_path / 'link')
        assert (tmp_path / 'link').read_text() == 'b'
        assert real.read_text() == 'a'

    @needs_symlinks
    def test_policy_refuse_beats_site_write_through(self, tmp_path):
        os.symlink(tmp_path / 'real', tmp_path / 'link')
        fs = LocalFS(
            FileSystemPolicy(link_at_write_target=LinkAtWriteTarget.REFUSE)
        )
        with pytest.raises(PolicyViolation):
            with fs.open_write(
                str(tmp_path / 'link'),
                link_at_target=LinkAtWriteTarget.WRITE_THROUGH,
            ):
                pass

    @needs_symlinks
    def test_rename_replaces_link_at_destination(self, tmp_path):
        real = tmp_path / 'real'
        real.write_text('a')
        os.symlink(real, tmp_path / 'link')
        src = tmp_path / 'src'
        src.write_text('b')
        LocalFS().rename(str(src), str(tmp_path / 'link'))
        assert not os.path.islink(tmp_path / 'link')
        assert (tmp_path / 'link').read_text() == 'b'
        assert real.read_text() == 'a'

    @needs_symlinks
    def test_rename_write_through_opt_in(self, tmp_path):
        real = tmp_path / 'real'
        real.write_text('a')
        os.symlink(real, tmp_path / 'link')
        src = tmp_path / 'src'
        src.write_text('b')
        LocalFS().rename(
            str(src),
            str(tmp_path / 'link'),
            link_at_target=LinkAtWriteTarget.WRITE_THROUGH,
        )
        assert os.path.islink(tmp_path / 'link')
        assert real.read_text() == 'b'

    @needs_symlinks
    def test_exclusive_refuses_dangling_link(self, tmp_path):
        os.symlink(tmp_path / 'missing', tmp_path / 'link')
        with pytest.raises(FileExistsError) as e:
            with LocalFS().open_write(str(tmp_path / 'link'), exclusive=True):
                pass
        assert e.value.filename == str(tmp_path / 'link')
        assert not (tmp_path / 'missing').exists()

    def test_error_names_path_as_given(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        os.mkdir('d')
        with pytest.raises(OSError) as builtin:
            open('d', 'w')
        # IsADirectoryError on POSIX, PermissionError on Windows: the same
        # error the builtin open() raises.
        with pytest.raises(type(builtin.value)) as e:
            with LocalFS().open_write('d'):
                pass
        assert e.value.filename == 'd'
        assert str(e.value) == str(builtin.value)

    def test_text_default_encoding_matches_open(self, tmp_path):
        target = str(tmp_path / 'f')
        with LocalFS().open_write(target, binary=False) as f:
            ours = f.encoding
        with open(target, 'w') as f:
            assert ours == f.encoding

    def test_makedirs_empty_path_raises_like_os(self):
        with pytest.raises(FileNotFoundError):
            LocalFS().makedirs('')

    @needs_symlinks
    def test_replace_link(self, tmp_path):
        real = tmp_path / 'real'
        real.write_text('a')
        os.symlink(real, tmp_path / 'link')
        fs = LocalFS(
            FileSystemPolicy(link_at_write_target=LinkAtWriteTarget.REPLACE)
        )
        with fs.open_write(str(tmp_path / 'link')) as f:
            f.write(b'b')
        assert not os.path.islink(tmp_path / 'link')
        assert real.read_text() == 'a'

    @needs_symlinks
    def test_refuse_link(self, tmp_path):
        os.symlink(tmp_path / 'real', tmp_path / 'link')
        fs = LocalFS(
            FileSystemPolicy(link_at_write_target=LinkAtWriteTarget.REFUSE)
        )
        with pytest.raises(PolicyViolation):
            with fs.open_write(str(tmp_path / 'link')):
                pass
        assert not os.path.exists(tmp_path / 'real')

    def test_read_only(self, tmp_path):
        fs = LocalFS(FileSystemPolicy(read_only=True))
        with pytest.raises(PolicyViolation):
            with fs.open_write(str(tmp_path / 'x')):
                pass

    def test_append(self, tmp_path):
        target = tmp_path / 'log'
        target.write_text('a')
        with LocalFS().open_write(str(target), binary=False, append=True) as f:
            f.write('b')
        assert target.read_text() == 'ab'


class TestRead:
    @needs_symlinks
    def test_no_follow_refuses_link(self, tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.SKIP))
        with pytest.raises(PolicyViolation):
            fs.open_read(str(tree / 'key'))
        assert LocalFS().read_text(str(tree / 'key')) == 'secret'

    @pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason='needs mkfifo')
    def test_special_files_refused_when_disallowed(self, tmp_path):
        fifo = tmp_path / 'fifo'
        os.mkfifo(fifo)
        fs = LocalFS(FileSystemPolicy(allow_special_files=False))
        with pytest.raises(PolicyViolation):
            fs.open_read(str(fifo))


class TestExtractZip:
    def _zip(self, tmp_path, entries):
        path = tmp_path / 'a.zip'
        with zipfile.ZipFile(path, 'w') as zf:
            for name, data in entries:
                zf.writestr(name, data)
        return path

    def test_extracts(self, tmp_path):
        archive = self._zip(tmp_path, [('a/b.txt', 'x')])
        dest = tmp_path / 'out'
        dest.mkdir()
        written = LocalFS().extract_zip(archive, dest)
        assert written == [str(dest / 'a' / 'b.txt')]

    @pytest.mark.parametrize('name', ['../evil', '/abs', 'a/../../evil'])
    def test_rejects_escape_and_writes_nothing(self, tmp_path, name):
        archive = self._zip(tmp_path, [('ok.txt', 'x'), (name, 'y')])
        dest = tmp_path / 'out'
        dest.mkdir()
        with pytest.raises(PolicyViolation):
            LocalFS().extract_zip(archive, dest)
        assert os.listdir(dest) == []

    @needs_symlinks
    def test_rejects_write_through_link(self, tmp_path):
        archive = self._zip(tmp_path, [('sub/x', 'y')])
        dest = tmp_path / 'out'
        dest.mkdir()
        (tmp_path / 'elsewhere').mkdir()
        os.symlink(tmp_path / 'elsewhere', dest / 'sub')
        with pytest.raises(PolicyViolation):
            LocalFS().extract_zip(archive, dest)


class TestRemove:
    @needs_symlinks
    def test_remove_tree_does_not_follow_links(self, tree, tmp_path):
        report = SkipReport()
        LocalFS().remove_tree(str(tree), report=report)
        assert not tree.exists()
        assert (tmp_path / 'outside' / 'id_rsa').exists()
        assert report


class TestForNative:
    @needs_symlinks
    def test_refuses_link_when_not_following(self, tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.SKIP))
        with pytest.raises(PolicyNotEnforceable):
            fs.for_native(str(tree / 'key'), consumer='the CRT client')
        assert LocalFS().for_native(str(tree / 'key')) == str(tree / 'key')


class TestCommandArgs:
    class Args:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    def test_no_follow_means_skip_and_warns(self):
        fs = LocalFS().with_command_args(self.Args(follow_symlinks=False))
        assert fs.policy.symlinks is SymlinkMode.SKIP
        assert fs.policy.skip_reporting is SkipReporting.WARN

    def test_absent_keeps_policy(self):
        base = LocalFS()
        assert base.with_command_args(self.Args(follow_symlinks=None)) is base

    def test_emit(self):
        out = io.StringIO()
        fs = LocalFS(
            FileSystemPolicy(skip_reporting=SkipReporting.WARN), stderr=out
        )
        report = SkipReport()
        report.add('/a', 'symbolic link')
        fs.emit(report)
        assert '/a: symbolic link' in out.getvalue()


class TestHotPathEquivalence:
    """The walk and bootstrap fast paths give the same answers as the
    calls they replaced."""

    @needs_symlinks
    def test_walk_relative_path_matches_relpath(self, tmp_path):
        (tmp_path / 'a' / 'b').mkdir(parents=True)
        (tmp_path / 'a' / 'b' / 'f.txt').write_text('x')
        (tmp_path / 'g.txt').write_text('y')
        os.symlink(tmp_path / 'g.txt', tmp_path / 'a' / 'link.txt')
        fs = LocalFS()
        for root in (
            str(tmp_path),
            str(tmp_path) + os.sep,
            os.path.join(str(tmp_path), 'a', '..'),
        ):
            entries = list(fs.walk(root))
            assert entries
            for e in entries:
                assert e.relative_path == os.path.relpath(e.path, root)
                assert e.is_link == os.path.islink(e.path)

    def test_environment_policy_follows_env_changes(self, monkeypatch):
        from awscli.localfs import SymlinkMode, policy_from_environment

        monkeypatch.delenv('AWS_CLI_FILE_SYMLINKS', raising=False)
        assert policy_from_environment().symlinks is SymlinkMode.FOLLOW
        monkeypatch.setenv('AWS_CLI_FILE_SYMLINKS', 'skip')
        assert policy_from_environment().symlinks is SymlinkMode.SKIP
        monkeypatch.delenv('AWS_CLI_FILE_SYMLINKS')
        assert policy_from_environment().symlinks is SymlinkMode.FOLLOW
