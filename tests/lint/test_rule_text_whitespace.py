# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.engine import load_rules
from lint.testing import check_snippet

RULE = 'text-files-end-with-single-newline'
EXAMPLE = 'awscli/examples/s3/cp.rst'


def found(vs):
    return [(v.line, v.col, v.message) for v in vs]


def check(source, path=EXAMPLE, **kwargs):
    return check_snippet(RULE, path, source, dedent=False, **kwargs)


def test_missing_final_newline():
    assert found(check('a\nsee `docs <url>`__')) == [
        (2, 19, 'file does not end with a newline')
    ]


def test_extra_trailing_blank_lines():
    assert found(check('a\n\n\n', path='.github/workflows/ci.yml')) == [
        (3, 1, 'file ends with blank lines')
    ]


def test_trailing_whitespace():
    assert found(check('ok\nbad  \nbad\t\n', path='awscli/x.py')) == [
        (2, 4, 'trailing whitespace'),
        (3, 4, 'trailing whitespace'),
    ]


def test_crlf_line_endings_are_not_trailing_whitespace():
    assert check('a\r\nb\r\n', path='awscli/topics/x.rst') == []


@pytest.mark.parametrize(
    'source',
    ['', 'one line\n', 'a\n\nb\n', 'hard break  \nnext\n'],
)
def test_good(source):
    path = 'docs/notes.md' if 'hard break' in source else EXAMPLE
    assert check(source, path=path) == []


def test_diff_mode_trailing_whitespace_only_on_added_lines():
    source = 'legacy  \nnew  \nend\n'
    vs = check(source, mode='diff', status='M', added_lines={2})
    assert found(vs) == [(2, 4, 'trailing whitespace')]


def test_diff_mode_final_newline_checked_for_any_touched_file():
    # Touching a legacy file means fixing its end, even if the last line
    # is not part of the change (the pre-commit hook rewrites whole files).
    vs = check('changed\nlast', mode='diff', status='M', added_lines={1})
    assert found(vs) == [(2, 5, 'file does not end with a newline')]


def test_generated_and_fixture_paths_are_excluded():
    rule = load_rules()[RULE]()
    assert rule.applies_to('awscli/examples/ec2/run-instances.rst')
    assert rule.applies_to('.github/workflows/run-tests.yml')
    assert not rule.applies_to('awscli/botocore/data/s3/2006-03-01/x.json')
    assert not rule.applies_to('CHANGELOG.rst')
    assert not rule.applies_to('.changes/2.0.0.json')
    assert not rule.applies_to('awscli/examples/s3/image.png')
