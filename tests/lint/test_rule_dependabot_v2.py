# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.rules.dependabot_v2 import parse_updates
from lint.testing import check_snippet

RULE = 'dependabot-covers-v2'
PATH = '.github/dependabot.yml'

# origin/develop's copy (the one Dependabot actually reads) as of PR 10860.
BEFORE_10860 = '''\
version: 2
updates:
  - package-ecosystem: "github-actions"
    directory: "/"
    schedule:
      interval: "weekly"
    target-branch: "develop"
    ignore:
      - dependency-name: "*"
        update-types: ["version-update:semver-patch"]

  - package-ecosystem: "github-actions"
    directory: "/"
    target-branch: "gh-pages"

  - package-ecosystem: "pip"
    directory: "/"
    target-branch: "v2"
  - package-ecosystem: "pip"
    directory: "/"
    target-branch: "develop"
'''


def check(text):
    return [(v.line, v.message) for v in check_snippet(RULE, PATH, text)]


def test_pr_10860_github_actions_without_v2_entry():
    assert check(BEFORE_10860) == [
        (
            3,
            '`github-actions` updates for / target develop, gh-pages but '
            'not v2',
        )
    ]


def test_fixed_config_passes():
    fixed = BEFORE_10860.replace('"gh-pages"', '"v2"')
    assert check(fixed) == []


def test_missing_target_branch_means_default_branch():
    text = '''\
    version: 2
    updates:
      - package-ecosystem: npm
        directory: /web
        schedule:
          interval: daily
    '''
    assert check(text) == [
        (3, '`npm` updates for /web target develop but not v2')
    ]


def test_directories_are_separate_groups():
    text = '''\
    version: 2
    updates:
      - package-ecosystem: pip
        directory: /
        target-branch: develop
      - package-ecosystem: pip
        directory: /docs
        target-branch: v2
    '''
    assert [line for line, _ in check(text)] == [3]


def test_v2_only_entries_are_fine():
    text = '''\
    version: 2
    updates:
    - package-ecosystem: docker
      directories: ["/a", "/b"]
      target-branch: 'v2'  # v2 only
    '''
    assert check(text) == []


def test_suppression_on_the_entry():
    text = '''\
    version: 2
    updates:
      # lint: allow dependabot-covers-v2 -- v1-only tooling
      - package-ecosystem: bundler
        directory: /
        target-branch: develop
    '''
    assert check(text) == []


def test_parser_reads_block_directories_and_ignores_nested_keys():
    text = [
        'updates:',
        '  - package-ecosystem: pip',
        '    directories:',
        '      - /b',
        '      - /a',
        '    groups:',
        '      all:',
        '        target-branch: nested-not-real',
        '    target-branch: v2',
    ]
    assert parse_updates(text) == [
        {
            'line': 2,
            'ecosystem': 'pip',
            'directories': ('/a', '/b'),
            'branch': 'v2',
        }
    ]


@pytest.mark.parametrize('path', [PATH, '.github/dependabot.yaml'])
def test_scope(path):
    assert check_snippet(RULE, path, 'version: 2\n') == []
