# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest

from tests.lint.helpers import GitRepo


@pytest.fixture
def git_env(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    empty = home / 'gitconfig'
    empty.write_text('')
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(empty))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_AUTHOR_NAME', 'Lint Test')
    monkeypatch.setenv('GIT_AUTHOR_EMAIL', 'lint@example.invalid')
    monkeypatch.setenv('GIT_COMMITTER_NAME', 'Lint Test')
    monkeypatch.setenv('GIT_COMMITTER_EMAIL', 'lint@example.invalid')
    monkeypatch.delenv('GIT_DIR', raising=False)
    monkeypatch.delenv('GIT_WORK_TREE', raising=False)


@pytest.fixture
def repo(tmp_path, git_env):
    """A repo with one base commit on branch ``main``; lint the working
    tree against it with ``repo.lint('--diff', 'main')`` after switching
    to a feature branch."""
    r = GitRepo(tmp_path / 'repo')
    r.write('README.rst', 'base\n')
    r.commit('base')
    return r
