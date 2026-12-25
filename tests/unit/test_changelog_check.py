# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for scripts/ci/run-changelog-check."""

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / 'scripts' / 'ci' / 'run-changelog-check'


def _load_script():
    loader = importlib.machinery.SourceFileLoader(
        'changelog_check', str(SCRIPT)
    )
    spec = importlib.util.spec_from_loader('changelog_check', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


changelog_check = _load_script()


def entry(**fields):
    base = {
        'type': 'bugfix',
        'category': '``s3``',
        'description': 'Fix a thing.',
    }
    base.update(fields)
    return json.dumps({k: v for k, v in base.items() if v is not None})


# changelog-format -----------------------------------------------------------


@pytest.mark.parametrize(
    'name, text',
    [
        ('bugfix-s3-12345.json', entry()),
        ('enhancement-s3-tags.json', entry(type='enhancement')),
        ('api-change-ec2-1.json', entry(type='api-change')),
        ('feature-x-1.json', entry(type='feature', description='No dot')),
    ],
)
def test_format_good(name, text):
    assert changelog_check.format_problems(name, text) == []


@pytest.mark.parametrize(
    'name, text, expected',
    [
        (
            'bugfix-crt-1.json',
            '[' + entry() + ']',
            ['entry must be a JSON object, got list; one change per file'],
        ),
        (
            'bugfix-x-1.json',
            '{"type": "bugfix"\n "category": "s3"}',
            ["not valid JSON: Expecting ',' delimiter"],
        ),
        (
            'feature-Retries-1.json',
            entry(type='enhancement'),
            [
                "filename 'feature-Retries-1.json' does not start with the "
                "entry type 'enhancement'"
            ],
        ),
        (
            'enchancement-x-1.json',
            entry(type='enchancement'),
            [
                "type 'enchancement' is not one of api-change, bugfix, "
                'enhancement, feature'
            ],
        ),
        (
            'bugfix-x-1.json',
            json.dumps({'type': 'bugfix', 'category': '', 'extra': 1}),
            [
                'missing key(s): description',
                'unexpected key(s): extra; only category, description, '
                'type are allowed',
                '`category` must be a non-empty string',
            ],
        ),
    ],
)
def test_format_problems(name, text, expected):
    assert changelog_check.format_problems(name, text) == expected


# end to end -----------------------------------------------------------------


class Repo:
    def __init__(self, root):
        self.root = root
        root.mkdir()
        self.git('init', '-q', '-b', 'main')

    def git(self, *args):
        return subprocess.run(
            ['git', *args], cwd=self.root, check=True, capture_output=True
        ).stdout.decode()

    def write(self, path, text):
        full = self.root / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text)

    def commit(self, message='change'):
        self.git('add', '-A')
        self.git('commit', '-q', '--allow-empty', '-m', message)

    def check(self, labels=''):
        env = dict(os.environ, CHANGELOG_CHECK_PR_LABELS=labels)
        env.pop('GITHUB_BASE_REF', None)
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                '--base',
                'main',
                '--repo',
                str(self.root),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        return proc.returncode, proc.stdout + proc.stderr


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    for var in ('GIT_DIR', 'GIT_WORK_TREE'):
        monkeypatch.delenv(var, raising=False)
    r = Repo(tmp_path / 'repo')
    r.git('config', 'user.name', 'Changelog Test')
    r.git('config', 'user.email', 'changelog@example.invalid')
    r.write('awscli/customizations/configure/set.py', 'X = 1\n')
    r.write('awscli/examples/s3/cp.rst', 'old\n')
    r.commit('base')
    r.git('checkout', '-q', '-b', 'feature')
    return r


CODE = 'awscli/customizations/configure/set.py'
ENTRY = '.changes/next-release/bugfix-configure-1.json'


def test_code_change_without_entry_fails(repo):
    repo.write(CODE, 'X = 2\n')
    code, out = repo.check()
    assert code == 1
    assert f'{CODE}: changelog-entry-required {CODE} changed but no' in out


@pytest.mark.parametrize(
    'path',
    [
        'awscli/botocore/data/s3/completions-1.json',
        'awscli/data/x.json',
        'awscli/customizations/wizard/wizards/iam/new-role.yml',
    ],
)
def test_non_python_change_needs_entry(repo, path):
    repo.write(path, '{}\n')
    assert repo.check()[0] == 1


def test_deleting_code_needs_entry(repo):
    (repo.root / CODE).unlink()
    assert repo.check()[0] == 1


def test_entry_satisfies_the_check(repo):
    repo.write(CODE, 'X = 2\n')
    repo.write(ENTRY, entry())
    assert repo.check() == (0, 'changelog-check: clean (vs main)\n')


def test_committed_entry_satisfies_the_check(repo):
    repo.write(CODE, 'X = 2\n')
    repo.write(ENTRY, entry())
    repo.commit()
    assert repo.check()[0] == 0


@pytest.mark.parametrize(
    'path',
    [
        'awscli/examples/s3/cp.rst',
        'awscli/topics/config-vars.rst',
        'awscli/testutils.py',
        'tests/unit/test_x.py',
        'tests/functional/test_x.py',
        'tests/blackbox/test_x.py',
        'scripts/new-change',
    ],
)
def test_changelog_not_required(repo, path):
    repo.write(path, 'Y = 1\n')
    assert repo.check()[0] == 0


def test_no_changelog_label_opts_out(repo):
    repo.write(CODE, 'X = 2\n')
    assert repo.check(labels='bug, no-changelog')[0] == 0


def test_bad_entry_fails_format(repo):
    repo.write(CODE, 'X = 2\n')
    repo.write(ENTRY, entry(type='enhancement'))
    code, out = repo.check()
    assert code == 1
    assert f'{ENTRY}: changelog-format filename' in out
    assert 'changelog-entry-required' not in out


def test_modified_entry_is_format_checked(repo):
    repo.write(ENTRY, entry())
    repo.commit('entry')
    repo.git('checkout', '-q', '-b', 'edit')
    repo.write(ENTRY, '[]')
    code, out = repo.check()
    assert code == 1
    assert 'changelog-format entry must be a JSON object' in out


def test_released_changelogs_are_not_format_checked(repo):
    repo.write('.changes/2.0.0.json', '[]')
    assert repo.check()[0] == 0


def test_unknown_base_is_usage_error(repo):
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            '--base',
            'nope',
            '--repo',
            str(repo.root),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    assert 'is nope fetched?' in proc.stderr
