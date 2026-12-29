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
from review_checks.rules import yaml_parses
from review_checks.rules.yaml_parses import YamlParses
from review_checks.testing import check_snippet

PATH = 'awscli/customizations/wizard/wizards/demo/new-thing.yml'


def _found(text, path=PATH):
    return [
        (v.rule_id, v.line, v.col, v.message)
        for v in check_snippet(YamlParses, path, text)
    ]


@pytest.mark.parametrize(
    'text',
    [
        'a: 1\nb: [1, 2]\n',
        '',
        '# only a comment\n',
        '---\na: 1\n...\n',
        '%YAML 1.1\n---\na: 1\n',
        '\ufeffa: 1\n',
        'a: 1\r\nb:\r\n  - x\r\n',
        'a: &anchor 1\nb: *anchor\n',
        'a: |\n  text: with: colons\n',
        'a: "caf\u00e9"\n',
    ],
)
def test_allowed(text):
    assert _found(text) == []


@pytest.mark.parametrize('path', ['x.yaml', 'deep/dir/x.yml'])
def test_both_extensions_in_scope(path):
    assert _found('a: [1\n', path=path) != []


def test_scanner_error():
    assert _found('a: 1\nb: c: d\n') == [
        (
            'yaml-parses',
            2,
            5,
            'does not load as YAML: mapping values are not allowed in '
            'this context',
        )
    ]


def test_parser_error_includes_context():
    [(_, line, col, message)] = _found('a: [1\n')
    assert (line, col) == (2, 1)
    assert message == (
        'does not load as YAML: while parsing a flow sequence: '
        "did not find expected ',' or ']'"
    )


def test_crlf_line_numbers():
    [(_, line, col, _)] = _found('a: 1\r\nb: c: d\r\n')
    assert (line, col) == (2, 5)


def test_multiple_documents_are_flagged():
    # The hook ran without --allow-multiple-documents.
    [(_, line, _, message)] = _found('a: 1\n---\nb: 2\n')
    assert line == 2
    assert 'expected a single document' in message


def test_duplicate_key():
    [(_, line, _, message)] = _found('a: 1\na: 2\n')
    assert line == 2
    assert 'found duplicate key "a"' in message


def test_unknown_tag():
    # A safe loader constructs only standard tags.
    [(_, line, col, message)] = _found('Value: !Ref Bucket\n')
    assert (line, col) == (1, 8)
    assert "could not determine a constructor for the tag '!Ref'" in message


def test_undefined_alias():
    [(_, line, _, message)] = _found('a: *missing\n')
    assert line == 1
    assert 'found undefined alias' in message


def test_non_printable_character():
    [(_, line, col, message)] = _found('a: 1\nb: "x\x01"\n')
    assert (line, col) == (2, 6)
    assert 'unacceptable character #x0001' in message


@pytest.mark.parametrize(
    'text, message',
    [
        (
            'a: 2020-02-30\n',
            'ValueError: day is out of range for month',
        ),
        (
            'a: !!int abc\n',
            "ValueError: invalid literal for int() with base 10: 'abc'",
        ),
        ('a: !!bool maybe\n', "KeyError: 'maybe'"),
    ],
)
def test_scalar_construction_error(text, message):
    assert _found(text) == [
        ('yaml-parses', 1, 1, f'does not load as YAML: {message}')
    ]


def test_scalar_construction_error_suppressed():
    text = 'a: 2020-02-30  # review-check: allow yaml-parses -- fixture\n'
    assert _found(text) == []


def test_not_utf8():
    text = b'a: 1\nb: caf\xe9\n'.decode('utf-8', 'surrogateescape')
    assert _found(text) == [('yaml-parses', 2, 7, 'is not valid UTF-8')]


def test_missing_ruamel_yaml(monkeypatch):
    def fail():
        raise ImportError('No module named ruamel')

    monkeypatch.setattr(yaml_parses, '_safe_loader', fail)
    [(_, line, _, message)] = _found('a: 1\n')
    assert line == 1
    assert message.startswith('cannot check: ruamel.yaml is not installed')


def test_suppressed_on_line():
    text = 'a: 1\nb: c: d  # review-check: allow yaml-parses -- fixture\n'
    assert _found(text) == []


def test_suppressed_for_file():
    text = (
        '# review-check: allow-file yaml-parses -- multi-document fixture\n'
        'a: 1\n---\nb: 2\n'
    )
    assert _found(text) == []


@pytest.mark.parametrize(
    'path',
    [
        '.github/workflows/run-tests.yml',
        '.changes/next-release/x.yml',
        'awscli/examples/s3/x.yaml',
        'tests/functional/cloudformation/deploy_templates/booleans/input.yml',
        'tests/functional/cloudformation/deploy_templates/nested-tag/input.yml',
        'tests/functional/botocore/endpoint-rules/x/y.yml',
        'setup.cfg',
        'x.json',
    ],
)
def test_out_of_scope(path):
    assert not YamlParses().applies_to(path)


@pytest.mark.parametrize(
    'path',
    [
        '.pre-commit-config.yaml',
        'tests/functional/cloudformation/deploy_templates/booleans/output.yml',
        'awscli/customizations/wizard/wizards/iam/new-role.yml',
    ],
)
def test_in_scope(path):
    assert YamlParses().applies_to(path)
