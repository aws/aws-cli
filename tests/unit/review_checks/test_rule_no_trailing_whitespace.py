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
from review_checks.engine import load_rules
from review_checks.testing import check_snippet

RULE = 'no-trailing-whitespace'


def locations(path, text):
    return [
        (v.line, v.col, v.rule_id) for v in check_snippet(RULE, path, text)
    ]


@pytest.mark.parametrize(
    'text, expected',
    [
        ('x = 1 \n', [(1, 6)]),
        ('x = 1\t\n', [(1, 6)]),
        ('x = 1 \t \n', [(1, 6)]),
        ('x = 1\x0c\n', [(1, 6)]),
        ('x = 1\x0b\n', [(1, 6)]),
        ('def f():\n    \n    pass\n', [(2, 1)]),
        ('x = 1\ny = 2  ', [(2, 6)]),
        # A \r\n ending is fine, a space or a second \r before it is not.
        ('x = 1 \r\n', [(1, 6)]),
        ('x = 1\r\r\n', [(1, 6)]),
        # A \r at the very end has no \n, so it is not a line ending.
        ('x = 1\r', [(1, 6)]),
        # Whitespace inside a string literal still counts, like the hook.
        ('s = """a \nb"""\n', [(1, 9)]),
    ],
)
def test_flagged(text, expected):
    got = locations('pkg/mod.py', text)
    assert got == [(line, col, RULE) for line, col in expected]


@pytest.mark.parametrize(
    'path, text',
    [
        ('pkg/mod.py', 'x = 1\n'),
        ('pkg/mod.py', 'x = 1\r\ny = 2\r\n'),
        ('pkg/mod.py', 'x = 1'),
        ('pkg/mod.py', ''),
        ('pkg/mod.py', '\n\n'),
        ('pkg/mod.py', '    x = 1\n'),
        ('pkg/mod.py', 'x = 1  # comment\n'),
        # Non-ASCII spaces are not stripped by the hook.
        ('doc/a.txt', 'a\u00a0\n'),
        ('doc/a.txt', 'a\u3000\n'),
        # Not text for pre-commit: a control byte in the first 1024 bytes.
        ('data/blob.dat', '\x01\x02 \n'),
    ],
)
def test_allowed(path, text):
    assert locations(path, text) == []


@pytest.mark.parametrize(
    'path',
    [
        'README.md',
        'doc/source/index.rst',
        'setup.cfg',
        'scripts/tool',
        'a.json',
    ],
)
def test_all_text_files_are_checked(path):
    # Like the hook's default, two-space markdown line breaks are flagged.
    assert locations(path, 'line  \n') == [(1, 5, RULE)]


def test_control_byte_after_1024_bytes_is_still_text():
    text = 'a \n' + 'x' * 2000 + '\x01\n'
    assert locations('data/blob.dat', text) == [(1, 2, RULE)]


@pytest.mark.parametrize(
    'path',
    [
        '.changes/next-release/a.json',
        '.github/workflows/a.yml',
        'CHANGELOG.rst',
        'configure',
        'configure.ac',
        'awscli/examples/s3/ls.rst',
        'awscli/topics/config-vars.rst',
        'awscli/botocore/compat.py',
        'awscli/s3transfer/compat.py',
        'doc/source/guzzle_sphinx_theme/layout.html',
        'exe/assets/a.txt',
        'tests/functional/botocore/endpoint-rules/s3/a.json',
        'tests/functional/cloudformation/deploy_templates/booleans/input.yml',
        'tests/unit/botocore/auth/aws4_testsuite/get-vanilla.req',
        'tests/unit/botocore/data/endpoints/valid-rules/a.json',
        'tests/unit/botocore/response_parsing/xml/a.xml',
    ],
)
def test_pre_commit_excludes(path):
    assert not load_rules()[RULE]().applies_to(path)


def test_suppressed_on_next_line():
    text = (
        '# review-check: allow no-trailing-whitespace -- fixture\n'
        'x = 1 \n'
        'y = 2 \n'
    )
    assert locations('pkg/mod.py', text) == [(3, 6, RULE)]


def test_suppressed_for_file():
    text = (
        '# review-check: allow-file no-trailing-whitespace -- fixture\n'
        'x = 1 \n'
        'y = 2 \n'
    )
    assert locations('pkg/mod.py', text) == []


def test_unused_suppression():
    text = '# review-check: allow no-trailing-whitespace -- fixture\nx = 1\n'
    assert locations('pkg/mod.py', text) == [(1, 1, 'unused-suppression')]
