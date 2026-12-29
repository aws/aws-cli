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
from review_checks.rules.dependabot_v2 import DependabotCoversV2, parse_updates
from review_checks.testing import check_snippet

PATH = '.github/dependabot.yml'

# The develop copy reviewed in PR 10860, trimmed: github-actions targets
# develop and gh-pages but not v2.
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


def check(text, path=PATH):
    return [
        (v.line, v.rule_id, v.message)
        for v in check_snippet(DependabotCoversV2, path, textwrap.dedent(text))
    ]


def lines(text):
    return [line for line, _, _ in check(text)]


def test_pr_10860_github_actions_without_v2_entry():
    assert check(BEFORE_10860) == [
        (
            3,
            'dependabot-covers-v2',
            '`github-actions` updates for / target develop, gh-pages but '
            'not v2; add a copy of the entry with `target-branch: "v2"`',
        )
    ]


def test_fixed_config_passes():
    assert check(BEFORE_10860.replace('"gh-pages"', '"v2"')) == []


def test_missing_target_branch_means_develop():
    text = '''\
        version: 2
        updates:
          - package-ecosystem: npm
            directory: /web
            schedule:
              interval: daily
        '''
    assert lines(text) == [3]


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
    assert lines(text) == [3]


def test_ecosystems_are_separate_groups():
    text = '''\
        updates:
          - package-ecosystem: pip
            target-branch: v2
          - package-ecosystem: docker
            target-branch: develop
        '''
    assert lines(text) == [4]


def test_v2_only_and_other_branch_entries_are_fine():
    text = '''\
        version: 2
        updates:
        - package-ecosystem: docker
          directories: ["/a", "/b"]  # both
          target-branch: 'v2'  # v2 only
        - package-ecosystem: docker
          target-branch: gh-pages
        '''
    assert check(text) == []


def test_different_settings_per_branch_are_fine():
    # Only the presence of a v2 entry matters, not identical settings.
    text = '''\
        updates:
          - package-ecosystem: pip
            schedule:
              interval: daily
            target-branch: v2
            allow:
              - dependency-name: awscrt
          - package-ecosystem: pip
            schedule:
              interval: weekly
            target-branch: develop
            allow:
              - dependency-name: rsa
        '''
    assert check(text) == []


def test_flow_and_block_directories_are_the_same_group():
    text = '''\
        updates:
          - package-ecosystem: pip
            directories: ["/b", "/a"]
            target-branch: develop
          - package-ecosystem: pip
            directories:
              - /a
              - /b
            target-branch: v2
        '''
    assert check(text) == []


def test_package_ecosystem_need_not_be_the_first_key():
    text = '''\
        updates:
          - directory: /
            target-branch: develop
            package-ecosystem: pip
        '''
    assert lines(text) == [2]


def test_only_the_updates_list_is_read():
    text = '''\
        registries:
          - package-ecosystem: pip
            target-branch: develop
        updates: []
        '''
    assert check(text) == []


def test_suppressed_on_the_entry():
    text = '''\
        version: 2
        updates:
          # review-check: allow dependabot-covers-v2 -- v1-only tooling
          - package-ecosystem: bundler
            directory: /
            target-branch: develop
        '''
    assert check(text) == []


def test_suppression_without_a_violation_is_unused():
    text = '''\
        updates:
          # review-check: allow dependabot-covers-v2 -- not needed
          - package-ecosystem: pip
            target-branch: v2
        '''
    assert [rule_id for _, rule_id, _ in check(text)] == ['unused-suppression']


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
    assert check('version: 2\n', path) == []


@pytest.mark.parametrize(
    'path', ['dependabot.yml', '.github/workflows/dependabot.yml']
)
def test_out_of_scope(path):
    assert not DependabotCoversV2().applies_to(path)
