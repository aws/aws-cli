# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest

from tests.adequacy.helpers import GitRepo


@pytest.fixture
def git_env(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    empty = home / 'gitconfig'
    empty.write_text('')
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(empty))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_AUTHOR_NAME', 'Adequacy Test')
    monkeypatch.setenv('GIT_AUTHOR_EMAIL', 'adequacy@example.invalid')
    monkeypatch.setenv('GIT_COMMITTER_NAME', 'Adequacy Test')
    monkeypatch.setenv('GIT_COMMITTER_EMAIL', 'adequacy@example.invalid')
    monkeypatch.delenv('GIT_DIR', raising=False)
    monkeypatch.delenv('GIT_WORK_TREE', raising=False)


@pytest.fixture
def repo(tmp_path, git_env):
    """A repo whose ``main`` commit has ``awscli/calc.py`` with a buggy
    ``add`` and one passing test."""
    r = GitRepo(tmp_path / 'repo')
    r.write(
        'awscli/calc.py',
        '''
        def add(a, b):
            return a + b + (1 if a > 100 else 0)


        def neg(a):
            return -a
        ''',
    )
    r.write(
        'tests/unit/test_calc.py',
        '''
        from awscli.calc import add, neg


        def test_add_small():
            assert add(1, 2) == 3


        def test_neg():
            assert neg(1) == -1
        ''',
    )
    r.commit('base')
    r.git('checkout', '-q', '-b', 'feature')
    return r
