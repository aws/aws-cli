# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.rules.readme_python_versions import (
    classifier_versions,
    readme_versions,
)
from lint.testing import check_snippet

from tests.lint.helpers import REPO_ROOT

RULE = 'readme-python-versions-sync'


def pyproject(*versions, floor='3.9'):
    lines = [
        '[project]',
        f'requires-python = ">= {floor}"',
        'classifiers = [',
        "    'Programming Language :: Python :: 3 :: Only',",
        '    "Programming Language :: Python :: 3",',
    ]
    for i, v in enumerate(versions):
        q = "'" if i % 2 else '"'
        lines.append(f'    {q}Programming Language :: Python :: {v}{q},')
    lines.append(']')
    return '\n'.join(lines) + '\n'


def readme(*versions):
    bullets = ''.join(f'* {v}.x\n' for v in versions)
    return (
        'aws-cli\n=======\n\nThe aws-cli package works on Python versions:'
        f'\n\n{bullets}\n.. attention::\n   text\n'
    )


ALL = ('3.9', '3.10', '3.11', '3.12', '3.13', '3.14')


def lint(repo, *args):
    code, data = repo.lint_json(*args, '--rule', RULE)
    return [(v['path'], v['line'], v['message']) for v in data['violations']]


def test_parsers():
    assert list(classifier_versions(pyproject(*ALL))) == list(ALL)
    listed, intro = readme_versions(readme(*ALL))
    assert list(listed) == list(ALL)
    assert intro == 4


def test_in_sync_tree_is_clean(repo):
    repo.write('pyproject.toml', pyproject(*ALL), dedent=False)
    repo.write('README.rst', readme(*ALL), dedent=False)
    assert lint(repo, '--all') == []


def test_pr_10130_classifier_without_readme_bullet(repo):
    repo.write('pyproject.toml', pyproject(*ALL[:-1]), dedent=False)
    repo.write('README.rst', readme(*ALL[:-1]), dedent=False)
    repo.commit('3.13 era')
    repo.git('checkout', '-q', '-b', 'py314')
    # PR 10130: the classifier was added but README.rst was not updated.
    repo.write('pyproject.toml', pyproject(*ALL), dedent=False)
    assert lint(repo, '--diff', 'main') == [
        (
            'pyproject.toml',
            11,
            'pyproject.toml classifier(s) 3.14 not listed in README.rst',
        )
    ]
    # --all reports it once, on pyproject.toml.
    assert [p for p, _, _ in lint(repo, '--all')] == ['pyproject.toml']


def test_readme_only_change_is_checked_against_pyproject(repo):
    repo.write('pyproject.toml', pyproject(*ALL), dedent=False)
    repo.write('README.rst', readme(*ALL), dedent=False)
    repo.commit('base')
    repo.git('checkout', '-q', '-b', 'docs')
    repo.write('README.rst', readme(*ALL, '3.15'), dedent=False)
    assert lint(repo, '--diff', 'main') == [
        (
            'README.rst',
            12,
            'README.rst lists 3.15.x but pyproject.toml has no classifier '
            'for it',
        )
    ]


def test_requires_python_floor_must_match(repo):
    repo.write(
        'pyproject.toml', pyproject(*ALL[1:], floor='3.9'), dedent=False
    )
    repo.write('README.rst', readme(*ALL[1:]), dedent=False)
    assert lint(repo, '--all') == [
        (
            'pyproject.toml',
            2,
            'requires-python >=3.9 but the lowest classifier is 3.10',
        )
    ]


def test_missing_list_is_reported(repo):
    repo.write('pyproject.toml', pyproject(*ALL), dedent=False)
    repo.write('README.rst', 'aws-cli\n', dedent=False)
    msgs = [m for _, _, m in lint(repo, '--all')]
    assert msgs == [
        "no 'works on Python versions:' list in README.rst to compare "
        'with the pyproject.toml classifiers'
    ]


@pytest.mark.parametrize('path', ['pyproject.toml', 'README.rst'])
def test_snippets_without_a_repo_are_skipped(path):
    # The rule needs both files; in-memory snippets have no repo root.
    assert check_snippet(RULE, path, pyproject('3.9'), dedent=False) == []


def test_current_tree_is_in_sync():
    with open(f'{REPO_ROOT}/pyproject.toml') as f:
        classifiers = set(classifier_versions(f.read()))
    with open(f'{REPO_ROOT}/README.rst') as f:
        listed, _ = readme_versions(f.read())
    assert classifiers == set(listed)
