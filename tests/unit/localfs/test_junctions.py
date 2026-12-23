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
"""Windows junctions keep v2 behavior unless an opt-in mode is chosen.

CPython treats a junction as an ordinary folder (``os.path.islink``,
``DirEntry.is_symlink()`` and ``os.walk`` all see a folder), and so did
the CLI. Most tests model junctions with an injected predicate so they
run everywhere; one test builds a real junction on Windows.
"""

import os
import subprocess
import sys
import types
import zipfile

import pytest

from awscli.customizations.gamelift.uploadbuild import zip_directory
from awscli.customizations.s3.fileformat import FileFormat
from awscli.customizations.s3.filegenerator import FileGenerator
from awscli.localfs import (
    FileSystemPolicy,
    LocalFS,
    SkipReport,
    SymlinkMode,
)
from awscli.localfs.arguments import policy_from_environment


def _tree(tmp_path):
    # root/a.txt, root/j/b.txt (j stands for a junction), root/inner/d.txt
    root = tmp_path / 'root'
    (root / 'j').mkdir(parents=True)
    (root / 'inner').mkdir()
    (root / 'a.txt').write_text('a')
    (root / 'j' / 'b.txt').write_text('b')
    (root / 'inner' / 'd.txt').write_text('d')
    return root


def _junctions(*paths):
    names = {os.path.normcase(os.path.abspath(str(p))) for p in paths}

    def is_junction(path):
        path = os.path.abspath(os.fspath(path)).rstrip(os.sep)
        return os.path.normcase(path) in names

    return is_junction


def _listing(fs, root):
    files = FileFormat().format(
        str(root) + os.sep, 's3://bucket/prefix/', {'dir_op': True}
    )
    gen = FileGenerator(None, 'upload', follow_symlinks=False, localfs=fs)
    return sorted(
        os.path.relpath(f.src, str(root)).replace(os.sep, '/')
        for f in gen.call(files)
        if not hasattr(f, 'message')
    )


def _no_follow(fs):
    args = types.SimpleNamespace(follow_symlinks=False)
    return fs.with_command_args(args, report_explicit=False)


def _walk_files(fs, root, **kwargs):
    return sorted(
        e.relative_path.replace(os.sep, '/')
        for e in fs.walk(str(root), **kwargs)
    )


class TestDefaultsKeepJunctionsAsFolders:
    def test_s3_no_follow_symlinks_lists_junction_contents(self, tmp_path):
        root = _tree(tmp_path)
        fs = _no_follow(LocalFS(is_junction=_junctions(root / 'j')))
        assert _listing(fs, root) == ['a.txt', 'inner/d.txt', 'j/b.txt']

    def test_s3_no_follow_symlinks_lists_junction_root(self, tmp_path):
        root = _tree(tmp_path)
        fs = _no_follow(LocalFS(is_junction=_junctions(root)))
        assert _listing(fs, root) == ['a.txt', 'inner/d.txt', 'j/b.txt']

    def test_follow_files_walk_enters_junctions(self, tmp_path):
        # codedeploy push and gamelift upload-build used os.walk, which
        # enters junctions.
        root = _tree(tmp_path)
        fs = LocalFS(is_junction=_junctions(root / 'j'))
        report = SkipReport()
        assert _walk_files(
            fs, root, default_mode=SymlinkMode.FOLLOW_FILES, report=report
        ) == ['a.txt', 'inner/d.txt', 'j/b.txt']
        assert not report

    def test_gamelift_archive_keeps_junction_contents(self, tmp_path):
        root = _tree(tmp_path)
        fs = LocalFS(is_junction=_junctions(root / 'j'))
        dest = str(tmp_path / 'build.zip')
        zip_directory(dest, str(root), fs=fs)
        with zipfile.ZipFile(dest) as zf:
            names = sorted(n.replace('\\', '/') for n in zf.namelist())
        assert names == ['a.txt', 'inner/d.txt', 'j/b.txt']

    def test_link_decision_ignores_junctions(self, tmp_path):
        root = _tree(tmp_path)
        fs = _no_follow(LocalFS(is_junction=_junctions(root / 'j')))
        assert fs.link_decision(str(root / 'j'), str(root)) is None

    def test_follow_mode_from_environment_keeps_junctions(self, tmp_path):
        policy = policy_from_environment({'AWS_CLI_FILE_SYMLINKS': 'follow'})
        assert not policy.junctions_are_links


class TestOptInModesTreatJunctionsAsLinks:
    @pytest.mark.parametrize(
        'mode', ['skip', 'within-root', 'error', 'follow-files']
    )
    def test_environment_modes_turn_it_on(self, mode):
        policy = policy_from_environment({'AWS_CLI_FILE_SYMLINKS': mode})
        assert policy.junctions_are_links

    def test_symlinks_option_turns_it_on(self):
        fs = LocalFS().with_command_args(
            types.SimpleNamespace(symlinks='skip', follow_symlinks=None)
        )
        assert fs.policy.junctions_are_links

    def test_no_follow_symlinks_does_not(self):
        assert not _no_follow(LocalFS()).policy.junctions_are_links

    def test_skip_leaves_junction_out(self, tmp_path):
        root = _tree(tmp_path)
        fs = LocalFS(
            FileSystemPolicy(
                symlinks=SymlinkMode.SKIP, junctions_are_links=True
            ),
            is_junction=_junctions(root / 'j'),
        )
        report = SkipReport()
        assert _walk_files(fs, root, report=report) == [
            'a.txt',
            'inner/d.txt',
        ]
        assert [p for p, _ in report] == [str(root / 'j')]
        assert _listing(_no_follow(fs), root) == ['a.txt', 'inner/d.txt']

    def test_narrowing_keeps_it_on(self, tmp_path):
        fs = LocalFS(FileSystemPolicy(junctions_are_links=True))
        assert _no_follow(fs).policy.junctions_are_links


@pytest.mark.skipif(sys.platform != 'win32', reason='needs Windows junctions')
class TestRealJunction:
    @pytest.fixture
    def junction_tree(self, tmp_path):
        root = tmp_path / 'root'
        root.mkdir()
        (root / 'a.txt').write_text('a')
        outside = tmp_path / 'outside'
        outside.mkdir()
        (outside / 'b.txt').write_text('b')
        jroot = tmp_path / 'jroot'
        for link, target in ((root / 'j', outside), (jroot, root)):
            subprocess.run(
                ['cmd', '/c', 'mklink', '/J', str(link), str(target)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
        return root, jroot

    def test_cpython_sees_a_folder(self, junction_tree):
        root, _ = junction_tree
        assert not os.path.islink(str(root / 'j'))
        assert LocalFS().is_link(str(root / 'j'), junctions=True)

    def test_defaults_match_v2(self, junction_tree):
        root, jroot = junction_tree
        assert _listing(_no_follow(LocalFS()), root) == ['a.txt', 'j/b.txt']
        assert _listing(_no_follow(LocalFS()), jroot) == ['a.txt', 'j/b.txt']
        assert _walk_files(
            LocalFS(), root, default_mode=SymlinkMode.FOLLOW_FILES
        ) == ['a.txt', 'j/b.txt']

    def test_opt_in_skip_leaves_junction_out(self, junction_tree):
        root, _ = junction_tree
        fs = LocalFS(
            policy_from_environment({'AWS_CLI_FILE_SYMLINKS': 'skip'})
        )
        assert _walk_files(fs, root) == ['a.txt']
