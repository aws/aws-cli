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
import json

import pytest
from review_checks.engine import load_rules
from review_checks.testing import check_snippet

RULE = 'changelog-entry-schema'
NEXT = '.changes/next-release/'


def entry(change_type='enhancement', category='s3', description='Fix it.'):
    return {
        'type': change_type,
        'category': category,
        'description': description,
    }


def generated(value):
    """The text scripts/new-change writes for ``value``."""
    return json.dumps(value, indent=2) + '\n'


def check(name, text):
    return [
        (v.line, v.message) for v in check_snippet(RULE, NEXT + name, text)
    ]


@pytest.mark.parametrize(
    'name, value',
    [
        ('enhancement-s3-12345.json', entry()),
        ('bugfix-cloudfront-sign.json', entry('bugfix', 'cloudfront')),
        ('enhancement-OpenSSL-3.5.10.json', entry(category='OpenSSL')),
        (
            'api-change-agentregistrycontrol-97894.json',
            entry('api-change', '``agent-registry-control``', 'Update.'),
        ),
        ('feature-s3-1.json', entry('feature', description='Add ``--x``.')),
        # Single backticks are valid RST and come from service models.
        ('api-change-ec2-1.json', entry('api-change', 'ec2', 'Use `x`.')),
        ('bugfix-s3-1.json', entry('bugfix', description='Caf\u00e9 ``a``')),
    ],
)
def test_allowed(name, value):
    assert check(name, generated(value)) == []


def test_crlf_line_endings_are_allowed():
    text = generated(entry()).replace('\n', '\r\n')
    assert check('enhancement-s3-1.json', text) == []


def test_flags_file_name_not_matching_type():
    assert check('waiter-delay.json', generated(entry())) == [
        (
            2,
            'file name should start with "enhancement-" to match the entry '
            'type; create entries with scripts/new-change',
        )
    ]


def test_flags_file_name_with_other_type_prefix():
    result = check('bugfix-s3-1.json', generated(entry('api-change')))
    assert [line for line, _ in result] == [2]
    assert '"api-change-"' in result[0][1]


def test_prefix_needs_separator():
    result = check('enhancements-s3-1.json', generated(entry()))
    assert [line for line, _ in result] == [2]


@pytest.mark.parametrize(
    'text, line',
    [
        # Compact, one-line JSON.
        (json.dumps(entry()) + '\n', 1),
        # Missing final newline.
        (json.dumps(entry(), indent=2), 5),
        # Four-space indent.
        (json.dumps(entry(), indent=4) + '\n', 2),
        # Literal non-ASCII; the generator escapes it.
        (
            json.dumps(
                entry(description='Caf\u00e9'), indent=2, ensure_ascii=False
            )
            + '\n',
            4,
        ),
        # Trailing blank line.
        (generated(entry()) + '\n', 6),
    ],
)
def test_flags_formatting(text, line):
    assert check('enhancement-s3-1.json', text) == [
        (
            line,
            'not formatted like scripts/new-change output '
            '(json.dumps(entry, indent=2) plus a final newline)',
        )
    ]


@pytest.mark.parametrize(
    'value, line, key',
    [
        (entry(description='Add ``--delay` option.'), 4, 'description'),
        (entry(description='``a`` and ``b'), 4, 'description'),
        (entry(category='``s3'), 3, 'category'),
    ],
)
def test_flags_unbalanced_inline_literals(value, line, key):
    assert check('enhancement-s3-1.json', generated(value)) == [
        (line, f'"{key}" has an unbalanced ``inline literal``')
    ]


def test_reports_every_problem():
    text = json.dumps(entry(description='``x')) + '\n'
    lines = [line for line, _ in check('s3-change.json', text)]
    assert lines == [1, 1, 1]


@pytest.mark.parametrize(
    'text',
    [
        '',
        '{not json',
        generated(entry()) + '# review-check: allow ' + RULE + ' -- x\n',
        generated([entry()]),
        generated(entry(change_type='breaking-change')),
    ],
)
def test_leaves_schema_errors_to_test_changelog(text):
    # tests/unit/test_changelog.py reports invalid JSON, non-objects and
    # unknown types; JSON has no comments, so nothing can be suppressed.
    assert check('misc.json', text) == []


@pytest.mark.parametrize(
    'path',
    [
        '.changes/2.0.0.json',
        '.changes/next-release/sub/enhancement-s3-1.json',
        '.changes/next-release/enhancement-s3-1.txt',
    ],
)
def test_scope(path):
    assert not load_rules()[RULE]().applies_to(path)
