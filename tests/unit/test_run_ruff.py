# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for scripts/ci/run-ruff."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.test_ruff_config import RUFF, needs_ruff

SCRIPT = Path(__file__).parents[2] / 'scripts' / 'ci' / 'run-ruff'
PYPROJECT = '[tool.ruff.lint]\nselect = ["F", "UP"]\n'

pytestmark = needs_ruff


class Repo:
    def __init__(self, root):
        self.root = root
        root.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Ruff Test')
        self.git('config', 'user.email', 'ruff@example.invalid')

    def git(self, *args):
        subprocess.run(['git', *args], cwd=self.root, check=True)

    def write(self, path, text):
        full = self.root / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text)

    def commit(self, message='change'):
        self.git('add', '-A')
        self.git('commit', '-q', '-m', message)

    def run(self, base='main'):
        env = dict(os.environ, RUFF=RUFF)
        env.pop('GITHUB_BASE_REF', None)
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                '--base',
                base,
                '--repo',
                str(self.root),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        return proc.returncode, proc.stdout, proc.stderr


LEGACY = 'import os\n\n\ndef f():\n    return "%s" % os.sep\n'


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    r = Repo(tmp_path / 'repo')
    r.write('pyproject.toml', PYPROJECT)
    r.write('pkg/mod.py', LEGACY)
    r.commit('base')
    r.git('checkout', '-q', '-b', 'feature')
    return r


def test_clean_change(repo):
    repo.write('pkg/mod.py', LEGACY + '\n\ndef g():\n    return 1\n')
    code, out, _ = repo.run()
    assert (code, out) == (0, 'run-ruff: clean (vs main)\n')


def test_legacy_problem_on_unchanged_line_is_not_reported(repo):
    # Line 5 already uses % formatting (UP031) on the base.
    repo.write('pkg/mod.py', LEGACY + '\n\nX = 1\n')
    assert repo.run()[0] == 0


def test_problem_on_added_line_is_reported(repo):
    repo.write('pkg/mod.py', LEGACY + '\n\ndef g():\n    return "%s" % 1\n')
    code, out, _ = repo.run()
    assert code == 1
    assert out.startswith('pkg/mod.py:9:')
    assert 'UP031' in out
    assert 'pkg/mod.py:5:' not in out


def test_problem_caused_on_unchanged_line_is_reported(repo):
    # Removing the last use of os leaves the unchanged import unused.
    repo.write('pkg/mod.py', 'import os\n\n\ndef f():\n    return "x"\n')
    code, out, _ = repo.run()
    assert code == 1
    assert 'pkg/mod.py:1:8: F401' in out


def test_committed_changes_are_checked(repo):
    repo.write('pkg/new.py', 'import sys\n')
    repo.commit()
    code, out, _ = repo.run()
    assert code == 1
    assert 'pkg/new.py:1:8: F401' in out


def test_untracked_file_is_checked(repo):
    repo.write('pkg/new.py', 'import sys\n')
    code, out, _ = repo.run()
    assert code == 1
    assert 'pkg/new.py:1:8: F401' in out


def test_format_on_added_lines_is_reported(repo):
    repo.write('pkg/mod.py', LEGACY + '\n\nX = {"a":1}\n')
    code, out, _ = repo.run()
    assert code == 1
    assert 'pkg/mod.py:8:1: ruff format would reformat line 8' in out


def test_format_of_unchanged_lines_is_not_reported(repo):
    repo.write('pkg/old.py', 'X = {"a":1}\n')
    repo.commit('legacy formatting')
    repo.git('checkout', '-q', '-b', 'more')
    repo.write('pkg/old.py', 'X = {"a":1}\n\n\nY = 2\n')
    assert repo.run(base='feature')[0] == 0


def test_renamed_file_keeps_its_history(repo):
    repo.git('mv', 'pkg/mod.py', 'pkg/renamed.py')
    assert repo.run()[0] == 0


def test_deleted_and_non_python_files_are_ignored(repo):
    (repo.root / 'pkg/mod.py').unlink()
    repo.write('notes.txt', 'import os\n')
    assert repo.run()[0] == 0


def test_unknown_base_is_usage_error(repo):
    code, _, err = repo.run(base='nope')
    assert code == 2
    assert 'merge-base nope HEAD failed' in err
