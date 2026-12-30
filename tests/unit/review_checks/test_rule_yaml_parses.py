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
    # The message wording differs with and without ruamel.yaml.clib.
    [(rule_id, line, col, message)] = _found('a: 1\nb: c: d\n')
    assert (rule_id, line, col) == ('yaml-parses', 2, 5)
    assert message.startswith(
        'does not load as YAML: mapping values are not allowed'
    )


def test_parser_error_includes_context():
    [(_, line, col, message)] = _found('a: [1\n')
    assert (line, col) == (2, 1)
    assert message.startswith(
        'does not load as YAML: while parsing a flow sequence: '
    )
    assert "',' or ']'" in message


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
        # The datetime message text differs between Python versions.
        ('a: 2020-02-30\n', 'ValueError: '),
        (
            'a: !!int abc\n',
            "ValueError: invalid literal for int() with base 10: 'abc'",
        ),
        ('a: !!bool maybe\n', "KeyError: 'maybe'"),
    ],
)
def test_scalar_construction_error(text, message):
    [(rule_id, line, col, found)] = _found(text)
    assert (rule_id, line, col) == ('yaml-parses', 1, 1)
    assert found.startswith(f'does not load as YAML: {message}')


def test_scalar_construction_error_suppressed():
    text = 'a: 2020-02-30  # review-check: allow yaml-parses\n'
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
    text = 'a: 1\nb: c: d  # review-check: allow yaml-parses\n'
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


def test_global_constructor_changes_do_not_leak_in():
    from ruamel.yaml.constructor import SafeConstructor

    names = ('yaml_constructors', 'yaml_multi_constructors')
    saved = {name: SafeConstructor.__dict__.get(name) for name in names}
    try:
        # What awscli/customizations/cloudformation/yamlhelper.py does.
        SafeConstructor.add_constructor(
            'tag:yaml.org,2002:map',
            lambda loader, node: dict(loader.construct_pairs(node)),
        )
        SafeConstructor.add_multi_constructor('!', lambda *args: None)
        assert [v[0] for v in _found('a: 1\na: 2\n')] == ['yaml-parses']
        assert [v[0] for v in _found('a: !Ref b\n')] == ['yaml-parses']
    finally:
        for name, table in saved.items():
            if table is None:
                delattr(SafeConstructor, name)
            else:
                setattr(SafeConstructor, name, table)
