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
import os

from review_checks.rules.readme_python_versions import (
    ReadmePythonVersionsSync,
    classifier_versions,
    readme_versions,
)
from review_checks.testing import check_snippet

REPO_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 3)
)
ALL = ('3.9', '3.10', '3.11', '3.12', '3.13', '3.14')


def pyproject(*versions, floor='3.9'):
    lines = [
        '[project]',
        f'requires-python = ">={floor}"',
        'classifiers = [',
        "    'Programming Language :: Python :: 3 :: Only',",
        '    "Programming Language :: Python :: 3",',
    ]
    for i, v in enumerate(versions):
        quote = "'" if i % 2 else '"'
        lines.append(
            f'    {quote}Programming Language :: Python :: {v}{quote},'
        )
    lines.append(']')
    return '\n'.join(lines) + '\n'


def readme(*versions, extra=''):
    bullets = ''.join(f'* {v}.x\n' for v in versions)
    return (
        'aws-cli\n=======\n\nThe aws-cli package works on Python versions:'
        f'\n\n{extra}{bullets}\n.. attention::\n   text\n'
    )


def rule_with_pyproject(text):
    """The rule, reading ``text`` as the checkout's pyproject.toml."""

    class Rule(ReadmePythonVersionsSync):
        def read_repo_file(self, path):
            assert path == 'pyproject.toml'
            return text

    return Rule


def check_readme(readme_text, pyproject_text):
    rule = rule_with_pyproject(pyproject_text)
    return [
        (v.line, v.rule_id, v.message)
        for v in check_snippet(rule, 'README.rst', readme_text)
    ]


def check_pyproject(text):
    return [
        (v.line, v.message)
        for v in check_snippet(
            ReadmePythonVersionsSync, 'pyproject.toml', text
        )
    ]


def test_parsers():
    assert list(classifier_versions(pyproject(*ALL))) == list(ALL)
    listed, intro = readme_versions(readme(*ALL).split('\n'))
    assert list(listed) == list(ALL)
    assert intro == 4
    assert listed['3.9'] == 6


def test_in_sync_is_clean():
    assert check_readme(readme(*ALL), pyproject(*ALL)) == []
    assert check_pyproject(pyproject(*ALL)) == []


def test_classifier_without_readme_bullet_is_flagged():
    # PR 10130: the 3.14 classifier was added without the README bullet.
    found = check_readme(readme(*ALL[:-1]), pyproject(*ALL))
    assert len(found) == 1
    line, rule_id, message = found[0]
    assert (line, rule_id) == (4, 'readme-python-versions-sync')
    assert 'Python 3.14 classified in pyproject.toml' in message


def test_several_missing_versions_are_reported_once_sorted():
    found = check_readme(readme('3.9', '3.10'), pyproject(*ALL))
    assert len(found) == 1
    assert 'Python 3.11, 3.12, 3.13, 3.14 classified' in found[0][2]


def test_readme_bullet_without_classifier_is_flagged():
    found = check_readme(readme('3.8', *ALL), pyproject(*ALL))
    assert found == [
        (
            6,
            'readme-python-versions-sync',
            '3.8.x is listed but pyproject.toml has no Python 3.8 classifier',
        )
    ]


def test_missing_readme_list_is_flagged():
    found = check_readme(
        'aws-cli\n=======\n\nNo list here.\n', pyproject(*ALL)
    )
    assert len(found) == 1
    assert found[0][0] == 1
    assert "no 'works on Python versions:' list" in found[0][2]


def test_list_ends_at_first_non_bullet():
    # Bullets after the list (for example elsewhere in the README) are
    # not part of it.
    text = readme(*ALL) + '\n* 3.8.x\n'
    assert check_readme(text, pyproject(*ALL)) == []


def test_dash_bullets_are_accepted():
    text = readme(*ALL).replace('* 3.', '- 3.')
    assert check_readme(text, pyproject(*ALL)) == []


def test_crlf_readme_is_clean():
    text = readme(*ALL).replace('\n', '\r\n')
    assert check_readme(text, pyproject(*ALL)) == []


def test_no_pyproject_or_no_classifiers_checks_nothing():
    assert check_readme(readme('3.9'), None) == []
    assert check_readme(readme('3.9'), '[project]\nname = "x"\n') == []


def test_requires_python_floor_mismatch_is_flagged():
    assert check_pyproject(pyproject(*ALL, floor='3.8')) == [
        (2, 'requires-python is >=3.8 but the lowest Python classifier is 3.9')
    ]


def test_floor_without_classifiers_or_requires_python_is_clean():
    assert check_pyproject('[project]\nrequires-python = ">=3.9"\n') == []
    text = pyproject(*ALL).replace('requires-python = ">=3.9"\n', '')
    assert check_pyproject(text) == []


def commented_out(text, version):
    """``text`` with the Python ``version`` classifier commented out."""
    out = []
    for line in text.split('\n'):
        if line.rstrip().endswith(f':: {version}",') or line.rstrip().endswith(
            f":: {version}',"
        ):
            line = '    # ' + line.strip()
        out.append(line)
    return '\n'.join(out)


def test_commented_out_classifier_is_ignored():
    text = commented_out(pyproject('3.8', *ALL), '3.8')
    assert '# "Programming Language :: Python :: 3.8",' in text
    assert '3.8' not in classifier_versions(text)
    # Neither the README check nor the floor check counts it.
    assert check_readme(readme(*ALL), text) == []
    assert check_pyproject(text) == []
    # A trailing comment naming a classifier is ignored too.
    trailing = pyproject(*ALL).replace(
        '"Programming Language :: Python :: 3",',
        '"Programming Language :: Python :: 3",  # was '
        '"Programming Language :: Python :: 3.8",',
    )
    assert list(classifier_versions(trailing)) == list(ALL)
    assert check_readme(readme(*ALL), trailing) == []
    assert check_pyproject(trailing) == []


SUPPRESS = '.. review-check: allow readme-python-versions-sync -- testing it\n'


def test_extra_bullet_suppressed_in_readme():
    text = readme('3.8', *ALL).replace('* 3.8.x\n', SUPPRESS + '* 3.8.x\n')
    assert check_readme(text, pyproject(*ALL)) == []


def test_missing_bullet_suppressed_in_readme():
    text = readme(*ALL[:-1]).replace('The aws-cli', SUPPRESS + 'The aws-cli')
    assert check_readme(text, pyproject(*ALL)) == []


def test_unneeded_readme_suppression_is_reported():
    text = readme(*ALL).replace('* 3.9.x\n', SUPPRESS + '* 3.9.x\n')
    found = check_readme(text, pyproject(*ALL))
    assert [rule_id for _, rule_id, _ in found] == ['unused-suppression']


def test_suppressed_in_pyproject():
    text = pyproject(*ALL, floor='3.8').replace(
        'requires-python = ">=3.8"',
        'requires-python = ">=3.8"  # review-check: allow '
        'readme-python-versions-sync -- testing the floor',
    )
    assert check_pyproject(text) == []


def read(path):
    with open(os.path.join(REPO_ROOT, path), encoding='utf-8') as f:
        return f.read()


def test_reads_pyproject_from_the_checkout():
    rule = ReadmePythonVersionsSync()
    assert rule.read_repo_file('pyproject.toml') == read('pyproject.toml')


def test_repo_readme_and_pyproject_are_in_sync():
    pyproject_text = read('pyproject.toml')
    assert check_readme(read('README.rst'), pyproject_text) == []
    assert check_pyproject(pyproject_text) == []
