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
import pytest
from review_checks.rules.end_of_file import FilesEndWithNewline
from review_checks.testing import check_snippet

RULE_ID = FilesEndWithNewline.id


def check(text, path='awscli/mod.py'):
    return [
        (v.line, v.col, v.rule_id, v.message)
        for v in check_snippet(FilesEndWithNewline, path, text)
    ]


@pytest.mark.parametrize(
    'text',
    [
        '',
        'x = 1\n',
        'x = 1\r\n',
        'x = 1\r',
        'a\n\nb\n',
        'a\n   \n',  # whitespace-only last line is trailing-whitespace's job
    ],
)
def test_allowed(text):
    assert check(text) == []


@pytest.mark.parametrize(
    'path',
    ['README.md', 'requirements.txt', 'docker/Dockerfile', 'setup.cfg'],
)
def test_applies_to_any_text_file(path):
    assert check('x', path=path) == [
        (1, 2, RULE_ID, 'no newline at end of file')
    ]


def test_missing_newline_points_after_last_character():
    assert check('a = 1\nbb = 22') == [
        (2, 8, RULE_ID, 'no newline at end of file')
    ]


@pytest.mark.parametrize(
    'text, line',
    [
        ('a\n\n', 2),
        ('a\nb\n\n\n', 3),
        ('a\r\n\r\n', 2),
        ('a\n\r', 2),
        ('a\r\r', 2),
    ],
)
def test_blank_lines_at_end(text, line):
    assert check(text) == [(line, 1, RULE_ID, 'blank lines at end of file')]


@pytest.mark.parametrize('text', ['\n', '\n\n', '\r\n'])
def test_only_line_breaks(text):
    assert check(text) == [(1, 1, RULE_ID, 'file contains only blank lines')]


def test_trailing_suppression_on_last_line():
    text = 'x = 1  # review-check: allow files-end-with-newline -- fixture'
    assert check(text) == []


def test_file_suppression():
    text = (
        '# review-check: allow-file files-end-with-newline -- exact bytes\n'
        'x = 1\n\n'
    )
    assert check(text) == []


def test_unused_suppression_is_reported():
    text = 'x = 1  # review-check: allow files-end-with-newline -- fixture\n'
    assert [v[2] for v in check(text)] == ['unused-suppression']


@pytest.mark.parametrize(
    'path',
    [
        '.changes/next-release/api-change-s3-1.json',
        '.github/workflows/run-tests.yml',
        'CHANGELOG.rst',
        'configure',
        'configure.ac',
        'awscli/examples/s3/ls.rst',
        'awscli/topics/config-vars.rst',
        'tests/unit/botocore/response_parsing/xml/responses/x.xml',
        'tests/unit/customizations/cloudtrail/test_resource/result_1.csv.gz',
        'doc/source/images/logo.png',
    ],
)
def test_excluded_paths(path):
    assert not FilesEndWithNewline().applies_to(path)
