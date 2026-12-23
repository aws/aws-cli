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
import argparse
import io
import os
import stat
import sys
import threading
import zipfile
from unittest import mock

import pytest

from awscli.localfs import (
    ArchiveLimitExceeded,
    FileSystemPolicy,
    LocalFS,
    PathKind,
    PathOutsideRoot,
    PolicyViolation,
    SkipKind,
    SkipReport,
    SymlinkMode,
    get_localfs,
    symlink_args,
)
from awscli.localfs.arguments import PathArgument

needs_symlinks = pytest.mark.skipif(
    sys.platform == 'win32', reason='symlinks need privileges on Windows'
)
posix_only = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX modes')


class TestReadLikeOpen:
    def test_folder_raises_at_open_with_given_name(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        os.mkdir('d')
        with pytest.raises(OSError) as ours:
            LocalFS().open_read('d')
        with pytest.raises(OSError) as builtin:
            open('d', 'rb')
        assert type(ours.value) is type(builtin.value)  # noqa: E721
        assert str(ours.value) == str(builtin.value)

    def test_missing_file_names_path_as_given(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with pytest.raises(FileNotFoundError) as ours:
            LocalFS().open_read('nope.txt')
        with pytest.raises(FileNotFoundError) as builtin:
            open('nope.txt')
        assert str(ours.value) == str(builtin.value)

    @needs_symlinks
    def test_link_dotdot_opens_same_file_as_open(self, tmp_path, monkeypatch):
        # link -> sub/inner; "link/../x" is sub/x for the kernel, while a
        # lexical normalization would give ./x.
        monkeypatch.chdir(tmp_path)
        os.makedirs('sub/inner')
        (tmp_path / 'sub' / 'x').write_text('kernel')
        (tmp_path / 'x').write_text('lexical')
        os.symlink(tmp_path / 'sub' / 'inner', 'link')
        with open('link/../x') as f:
            expected = f.read()
        fs = LocalFS()
        assert fs.read_text('link/../x') == expected == 'kernel'
        lp = fs.resolve('link/../x', kind=PathKind.INPUT_FILE)
        assert fs.read_text(lp) == 'kernel'

    def test_empty_path_fails_like_open(self):
        with pytest.raises(FileNotFoundError):
            LocalFS().open_read('')

    def test_text_default_encoding_matches_open(self, tmp_path):
        p = tmp_path / 'f'
        p.write_bytes(b'x')
        with LocalFS().open_read(str(p), binary=False) as f:
            ours = f.encoding
        with open(p) as f:
            assert ours == f.encoding

    @needs_symlinks
    def test_root_aware_open_keeps_in_root_link(self, tmp_path):
        (tmp_path / 'a.txt').write_text('a')
        os.symlink(tmp_path / 'a.txt', tmp_path / 'link')
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.WITHIN_ROOT))
        assert fs.read_text(str(tmp_path / 'link'), root=tmp_path) == 'a'
        with pytest.raises(PolicyViolation):
            fs.open_read(str(tmp_path / 'link'))


class TestGetLocalFS:
    def test_mock_session_gets_real_localfs(self):
        fs = get_localfs(mock.Mock())
        assert isinstance(fs, LocalFS)

    def test_mock_session_is_not_registered_on(self):
        session = mock.Mock()
        get_localfs(session)
        session.register_component.assert_not_called()

    def test_bootstrap_policy_has_internal_roots(self):
        fs = get_localfs(None)
        assert fs.policy.internal_roots


class TestSymlinkArgs:
    def _parse(self, argv):
        from awscli.customizations.commands import BasicCommand

        class Cmd(BasicCommand):
            NAME = 'cmd'
            ARG_TABLE = symlink_args(include_mode=True)

        table = Cmd(mock.Mock())._build_arg_table()
        parser = argparse.ArgumentParser()
        for arg in table.values():
            arg.add_to_parser(parser)
        return parser.parse_args(argv)

    def test_absent_flag_is_none(self):
        args = self._parse([])
        assert args.follow_symlinks is None
        assert args.symlinks is None

    def test_flags(self):
        assert self._parse(['--follow-symlinks']).follow_symlinks is True
        assert self._parse(['--no-follow-symlinks']).follow_symlinks is False


class TestPathArgumentFilePrefix:
    def test_strip(self, tmp_path):
        arg = PathArgument('p', file_prefix='strip')
        err = io.StringIO()
        lp = arg.resolve_value(None, 'file://x.txt', stderr=err)
        assert lp.path == 'x.txt'
        assert 'not needed' in err.getvalue()

    def test_reject(self):
        from awscli.customizations.exceptions import ParamValidationError

        arg = PathArgument('p', file_prefix='reject')
        with pytest.raises(ParamValidationError):
            arg.resolve_value(None, 'file://x.txt')

    def test_legacy_leaves_value_alone(self):
        # In legacy mode the command already substituted file:// (the
        # load-cli-arg event); resolve_value sees the substituted value.
        lp = PathArgument('p').resolve_value(None, 'x.txt')
        assert lp.path == 'x.txt'

    def test_unknown_mode(self):
        with pytest.raises(ValueError):
            PathArgument('p', file_prefix='nope')


class TestTempDirCleanup:
    @posix_only
    def test_read_only_entries_are_removed(self):
        fs = LocalFS()
        with fs.temp_dir() as d:
            sub = os.path.join(d, 'sub')
            os.mkdir(sub)
            key = os.path.join(sub, 'key')
            with open(key, 'w') as f:
                f.write('k')
            os.chmod(key, 0o400)
            os.chmod(sub, 0o500)
        assert not os.path.exists(d)

    def test_cleanup_failure_raises_by_default(self):
        fs = LocalFS()
        with mock.patch(
            'awscli.localfs.core.shutil.rmtree', side_effect=OSError('boom')
        ):
            with pytest.raises(OSError):
                with fs.temp_dir() as d:
                    pass
        os.rmdir(d)

    def test_cleanup_failure_can_be_ignored(self):
        fs = LocalFS()
        with mock.patch(
            'awscli.localfs.core.shutil.rmtree', side_effect=OSError('boom')
        ):
            with fs.temp_dir(ignore_cleanup_errors=True) as d:
                pass
        os.rmdir(d)

    @posix_only
    @pytest.mark.parametrize('clean', ['temp_dir', 'remove_tree'])
    def test_link_target_keeps_its_mode(self, tmp_path, clean):
        # A link in a read-only folder makes unlink fail first; the retry
        # must not chmod the link's target outside the tree.
        victim = tmp_path / 'victim.txt'
        victim.write_text('x')
        os.chmod(victim, 0o644)

        def plant(d):
            sub = os.path.join(d, 'ro')
            os.mkdir(sub)
            os.symlink(str(victim), os.path.join(sub, 'link'))
            os.chmod(sub, 0o500)

        fs = LocalFS()
        if clean == 'temp_dir':
            with fs.temp_dir(dir=str(tmp_path)) as d:
                plant(d)
        else:
            d = str(tmp_path / 'tree')
            os.mkdir(d)
            plant(d)
            fs.remove_tree(d, clear_readonly=True)
        assert not os.path.exists(d)
        assert stat.S_IMODE(os.stat(victim).st_mode) == 0o644

    @posix_only
    def test_remove_tree_clear_readonly(self, tmp_path):
        sub = tmp_path / 'sub'
        sub.mkdir()
        (sub / 'f').write_text('x')
        os.chmod(sub, 0o500)
        try:
            LocalFS().remove_tree(str(sub), clear_readonly=True)
        finally:
            if sub.exists():
                os.chmod(sub, 0o700)
        assert not sub.exists()


@pytest.fixture
def linked_tree(tmp_path):
    root = tmp_path / 'root'
    (root / 'dir').mkdir(parents=True)
    (root / 'dir' / 'b.txt').write_text('b')
    (root / 'a.txt').write_text('a')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'o.txt').write_text('o')
    if sys.platform != 'win32':
        os.symlink(root / 'a.txt', root / 'file-link')
        os.symlink(root / 'dir', root / 'dir-link')
        os.symlink(outside, root / 'out-link')
        os.symlink(root, root / 'dir' / 'loop')
    return root


def _os_walk_files(root, followlinks):
    out = []
    for dirpath, _, filenames in os.walk(root, followlinks=followlinks):
        for name in filenames:
            out.append(os.path.relpath(os.path.join(dirpath, name), root))
    return out


@needs_symlinks
class TestTraversal:
    def test_walk_follow_files_matches_os_walk_default(self, linked_tree):
        entries = LocalFS().walk(
            str(linked_tree), default_mode=SymlinkMode.FOLLOW_FILES
        )
        assert [e.relative_path for e in entries] == _os_walk_files(
            str(linked_tree), followlinks=False
        )

    def test_policy_overrides_default_mode(self, linked_tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.SKIP))
        report = SkipReport()
        names = [
            e.relative_path
            for e in fs.walk(
                str(linked_tree),
                default_mode=SymlinkMode.FOLLOW_FILES,
                report=report,
            )
        ]
        assert 'file-link' not in names
        assert set(report.by_kind()) == {SkipKind.LINK}

    def test_children_reports_kinds(self, linked_tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.WITHIN_ROOT))
        report = SkipReport()
        trav = fs.traversal(str(linked_tree), report=report)
        kept = {e.name for e in trav.children(str(linked_tree))}
        assert 'out-link' not in kept
        assert {'a.txt', 'dir', 'file-link', 'dir-link'} <= kept
        assert report.by_kind()[SkipKind.OUTSIDE_ROOT] == [
            str(linked_tree / 'out-link')
        ]

    def test_include_skipped_and_enter(self, linked_tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.SKIP))
        trav = fs.traversal(str(linked_tree))
        entries = {
            e.name: e
            for e in trav.children(str(linked_tree), include_skipped=True)
        }
        assert entries['dir-link'].skip_kind == SkipKind.LINK
        assert not trav.enter(entries['dir-link'])
        assert trav.enter(entries['dir'])
        assert not trav.enter(entries['a.txt'])

    def test_ancestor_loop_detected(self, linked_tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.WITHIN_ROOT))
        report = SkipReport()
        list(fs.walk(str(linked_tree), report=report))
        assert (
            str(linked_tree / 'dir' / 'loop')
            in report.by_kind()[SkipKind.LOOP]
        )

    def test_visited_detection(self, linked_tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.WITHIN_ROOT))
        report = SkipReport()
        files = [
            e.relative_path
            for e in fs.walk(
                str(linked_tree), report=report, detect_loops='visited'
            )
        ]
        # dir/ and dir-link/ are the same folder: walked once.
        assert sum(f.endswith('b.txt') for f in files) == 1
        assert report.by_kind()[SkipKind.LOOP]

    def test_link_decision_current_dir_loop(self, linked_tree):
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.WITHIN_ROOT))
        loop = str(linked_tree / 'dir' / 'loop')
        assert (
            fs.link_decision(
                loop, str(linked_tree), current_dir=str(linked_tree / 'dir')
            )
            == 'symbolic link loop'
        )

    @posix_only
    def test_special_files_skipped_when_disallowed(self, tmp_path):
        os.mkfifo(tmp_path / 'fifo')
        (tmp_path / 'f').write_text('x')
        fs = LocalFS(FileSystemPolicy(allow_special_files=False))
        report = SkipReport()
        names = [
            e.relative_path for e in fs.walk(str(tmp_path), report=report)
        ]
        assert names == ['f']
        assert report.by_kind()[SkipKind.SPECIAL_FILE]


class TestInternalRoots:
    def test_internal_readable_outside_root(self, tmp_path):
        internal = tmp_path / 'internal'
        internal.mkdir()
        (internal / 'm.json').write_text('{}')
        work = tmp_path / 'work'
        work.mkdir()
        fs = LocalFS(
            FileSystemPolicy(root=str(work), internal_roots=(str(internal),))
        )
        assert fs.read_text(str(internal / 'm.json')) == '{}'
        with pytest.raises(PathOutsideRoot):
            fs.read_text(str(tmp_path / 'other.json'))

    def test_internal_never_writable(self, tmp_path):
        fs = LocalFS(FileSystemPolicy(internal_roots=(str(tmp_path),)))
        with pytest.raises(PolicyViolation):
            fs.write_bytes(str(tmp_path / 'x'), b'x')
        with pytest.raises(PolicyViolation):
            fs.makedirs(str(tmp_path / 'd'))


class TestReplaceDir:
    def test_swaps_contents(self, tmp_path):
        target = tmp_path / 'skills'
        target.mkdir()
        (target / 'old.txt').write_text('old')
        with LocalFS().replace_dir(str(target)) as swap:
            with open(os.path.join(swap.path, 'new.txt'), 'w') as f:
                f.write('new')
        assert sorted(os.listdir(target)) == ['new.txt']
        assert [p.name for p in tmp_path.iterdir()] == ['skills']

    def test_error_keeps_old(self, tmp_path):
        target = tmp_path / 'skills'
        target.mkdir()
        (target / 'old.txt').write_text('old')
        with pytest.raises(RuntimeError):
            with LocalFS().replace_dir(str(target)) as swap:
                open(os.path.join(swap.path, 'new.txt'), 'w').close()
                raise RuntimeError
        assert sorted(os.listdir(target)) == ['old.txt']
        assert [p.name for p in tmp_path.iterdir()] == ['skills']

    def test_creates_missing(self, tmp_path):
        target = tmp_path / 'new'
        with LocalFS().replace_dir(str(target)) as swap:
            open(os.path.join(swap.path, 'f'), 'w').close()
        assert os.listdir(target) == ['f']

    @needs_symlinks
    def test_replaces_link_not_target(self, tmp_path):
        real = tmp_path / 'real'
        real.mkdir()
        (real / 'keep').write_text('k')
        os.symlink(real, tmp_path / 'link')
        with LocalFS().replace_dir(str(tmp_path / 'link')) as swap:
            open(os.path.join(swap.path, 'f'), 'w').close()
        assert not os.path.islink(tmp_path / 'link')
        assert os.listdir(real) == ['keep']


class TestLock:
    def test_exclusive_between_threads(self, tmp_path):
        fs = LocalFS()
        path = str(tmp_path / 'lock')
        order = []
        with fs.lock(path):
            t = threading.Thread(
                target=lambda: _locked_append(fs, path, order, 'b')
            )
            t.start()
            t.join(0.2)
            order.append('a')
        t.join()
        assert order == ['a', 'b']

    def test_timeout(self, tmp_path):
        fs = LocalFS()
        path = str(tmp_path / 'lock')
        with fs.lock(path):
            err = []
            t = threading.Thread(target=lambda: _try_timeout(fs, path, err))
            t.start()
            t.join()
        assert err == ['timeout']

    @posix_only
    def test_created_0600(self, tmp_path):
        path = str(tmp_path / 'lock')
        with LocalFS().lock(path):
            pass
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def _locked_append(fs, path, order, value):
    with fs.lock(path):
        order.append(value)


def _try_timeout(fs, path, err):
    try:
        with fs.lock(path, timeout=0.1):
            pass
    except TimeoutError:
        err.append('timeout')


def _zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    buf.seek(0)
    return buf


class TestExtractZipLimits:
    def test_in_memory_archive(self, tmp_path):
        written = LocalFS().extract_zip(
            _zip_bytes([('a/b.txt', b'x')]), tmp_path
        )
        assert written == [str(tmp_path / 'a' / 'b.txt')]

    def test_max_entries(self, tmp_path):
        with pytest.raises(ArchiveLimitExceeded):
            LocalFS().extract_zip(
                _zip_bytes([('a', b''), ('b', b'')]), tmp_path, max_entries=1
            )
        assert os.listdir(tmp_path) == []

    def test_max_total_size(self, tmp_path):
        with pytest.raises(ArchiveLimitExceeded):
            LocalFS().extract_zip(
                _zip_bytes([('a', b'x' * 100)]), tmp_path, max_total_size=10
            )
        assert os.listdir(tmp_path) == []

    def test_max_ratio(self, tmp_path):
        with pytest.raises(ArchiveLimitExceeded):
            LocalFS().extract_zip(
                _zip_bytes([('bomb', b'\0' * 100000)]), tmp_path, max_ratio=10
            )

    def test_limit_is_a_policy_violation(self):
        assert issubclass(ArchiveLimitExceeded, PolicyViolation)
