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

from tests.surface.classify import (
    ADDITIVE,
    BREAKING,
    INFO,
    ack_line,
    classify,
    compare,
    is_acked,
    parse,
    parse_acks,
)

HEADER = '# awscli.api format 1'
BASE = {
    'C s3 cp': 'custom',
    'I s3 cp --acl': 'string choices=private|public-read',
    'I s3 cp --recursive': 'boolean action=store_true',
    'I s3 cp <paths>': 'string required nargs=2',
    'C s3 ls': 'custom',
    'C eks get-token': 'custom',
    'I setting region': 'env=AWS_REGION config=region',
    'I rename ec2.*.no-egress': '--ingress',
    'I env AWS_CA_BUNDLE': '-',
    'P event building-command-table.main': '-',
    'I paramfile fileb://': 'mode=rb',
}


def run(edits, base=None):
    base = BASE if base is None else base
    head = dict(base)
    for key, value in edits.items():
        if value is None:
            del head[key]
        else:
            head[key] = value
    return [(f.key, f.rule, f.severity) for f in classify(base, head)]


def test_no_change():
    assert run({}) == []


def test_parse():
    text = (
        f'{HEADER}\n\nC s3 cp :: custom\nI s3 cp --acl :: string\n\nP x :: -\n'
    )
    header, records = parse(text)
    assert header == HEADER
    assert records == {
        'C s3 cp': 'custom',
        'I s3 cp --acl': 'string',
        'P x': '-',
    }


def test_r1_removed_command_folds_its_records():
    edits = {
        key: None for key in BASE if key.startswith(('C s3 cp', 'I s3 cp '))
    }
    assert run(edits) == [('C s3 cp', 'removed-command', BREAKING)]


def test_r1_folds_nested_removed_commands():
    base = {
        'C s3': 'custom',
        'C s3 cp': 'custom',
        'I s3 cp --acl': 'string',
        'C s3api': 'model',
    }
    edits = {'C s3': None, 'C s3 cp': None, 'I s3 cp --acl': None}
    assert run(edits, base) == [('C s3', 'removed-command', BREAKING)]


@pytest.mark.parametrize(
    'key',
    [
        'I s3 cp --recursive',
        'I s3 cp <paths>',
        'I setting region',
        'I rename ec2.*.no-egress',
        'I env AWS_CA_BUNDLE',
        'P event building-command-table.main',
        'I paramfile fileb://',
    ],
)
def test_r2_removed(key):
    assert run({key: None}) == [(key, 'removed', BREAKING)]


def test_r3_new_required_arg_on_existing_command():
    edits = {'I s3 cp --sse': 'string required'}
    assert run(edits) == [('I s3 cp --sse', 'new-required', BREAKING)]


def test_r3_new_positional_on_existing_command():
    edits = {'I s3 cp <target>': 'string required'}
    assert run(edits) == [('I s3 cp <target>', 'new-required', BREAKING)]


def test_r3_required_arg_on_new_command_is_additive():
    edits = {'C s3 new': 'custom', 'I s3 new --name': 'string required'}
    assert run(edits) == [
        ('C s3 new', 'added', ADDITIVE),
        ('I s3 new --name', 'added', ADDITIVE),
    ]


@pytest.mark.parametrize(
    'key, value',
    [
        ('I s3 cp --sse', 'string'),
        ('C s3 mv', 'custom'),
        ('I env AWS_NEW', '-'),
        ('I setting new_setting', 'config=new_setting'),
        ('P event before-call.*.*', '-'),
    ],
)
def test_r4_added(key, value):
    assert run({key: value}) == [(key, 'added', ADDITIVE)]


@pytest.mark.parametrize(
    'old, new, severity',
    [
        ('string choices=a|b', 'string choices=a|b|c', ADDITIVE),
        ('string choices=a|b', 'string', ADDITIVE),
        ('string required', 'string', ADDITIVE),
        ('string', 'string hidden', ADDITIVE),
        ('string hidden', 'string', ADDITIVE),
        ('member=Message', 'member=Message optional', ADDITIVE),
        ('member=Message optional', 'member=Message', BREAKING),
        ('string choices=a|b', 'string choices=a', BREAKING),
        ('string choices=a|b', 'string choices=a|c', BREAKING),
        ('string', 'string choices=a|b', BREAKING),
        ('string', 'string required', BREAKING),
        ('string', 'integer', BREAKING),
        ('string nargs=2', 'string nargs=+', BREAKING),
        ('boolean action=store_true', 'boolean action=store_false', BREAKING),
        ('integer default=3600', 'integer default=60', BREAKING),
        ('member=NoReboot', 'member=Reboot', BREAKING),
        ('member=Version', 'model-typed', BREAKING),
    ],
)
def test_r5_arg_changed(old, new, severity):
    base = {'C s3 cp': 'custom', 'I s3 cp --x': old}
    assert run({'I s3 cp --x': new}, base) == [
        ('I s3 cp --x', 'arg-changed', severity)
    ]


@pytest.mark.parametrize(
    'key, old, new, severity',
    [
        (
            'I setting region',
            'config=region',
            'env=AWS_REGION config=region',
            ADDITIVE,
        ),
        (
            'I setting region',
            'env=AWS_REGION config=region',
            'config=region',
            BREAKING,
        ),
        (
            'I setting region',
            'env=AWS_REGION env=AWS_DEFAULT_REGION config=region',
            'env=AWS_DEFAULT_REGION env=AWS_REGION config=region',
            BREAKING,
        ),
        ('I rename ec2.*.no-egress', '--ingress', '--inbound', BREAKING),
        ('I shorthand-legacy a.b.c', 'Key', 'Name', BREAKING),
        ('C s3 cp', 'custom', 'custom hidden', INFO),
        ('C ec2 create-image', 'model', 'custom', INFO),
    ],
)
def test_r6_changed(key, old, new, severity):
    assert run({key: new}, {key: old}) == [(key, 'changed', severity)]


def test_r7_other_format_is_not_compared():
    base = '# awscli.api format 1\n\nI env AWS_A :: -\n'
    assert compare(base, '# awscli.api format 2\n') is None
    findings = compare(base, '# awscli.api format 1\n')
    assert [(f.key, f.rule) for f in findings] == [('I env AWS_A', 'removed')]


# -- history replays ----------------------------------------------------------
def test_history_otel_rename_with_hidden_alias_passes():
    edits = {
        'C cloudwatch get-o-tel-enrichment': 'model hidden',
        'C cloudwatch get-otel-enrichment': 'model',
    }
    assert {severity for _, _, severity in run(edits)} == {ADDITIVE}


def test_history_sagemaker_version_rename_removed_breaks():
    command = 'sagemaker describe-image-version'
    base = {
        f'C {command}': 'model',
        f'I {command} --version-number': 'member=Version',
    }
    edits = {key: None for key in base}
    assert run(edits, base) == [(f'C {command}', 'removed-command', BREAKING)]


def test_history_env_var_removed_breaks():
    base = {'I env AWS_NEW_RETRIES_2026': '-'}
    assert run({'I env AWS_NEW_RETRIES_2026': None}, base) == [
        ('I env AWS_NEW_RETRIES_2026', 'removed', BREAKING)
    ]


def test_history_http_paramfile_prefix_removed_breaks():
    base = {'I paramfile file://': 'mode=r', 'I paramfile http://': '-'}
    assert run({'I paramfile http://': None}, base) == [
        ('I paramfile http://', 'removed', BREAKING)
    ]


def test_history_timestamp_choice_renamed_breaks():
    key = 'I global --cli-timestamp-format'
    base = {key: 'string choices=iso8601|none'}
    assert run({key: 'string choices=iso8601|wire'}, base) == [
        (key, 'arg-changed', BREAKING)
    ]


def test_history_s3_case_conflict_removed_breaks():
    key = 'I s3 cp --case-conflict'
    base = {'C s3 cp': 'custom', key: 'string choices=error|ignore'}
    assert run({key: None}, base) == [(key, 'removed', BREAKING)]


# -- acknowledgements ---------------------------------------------------------
def finding(key):
    return classify({key: '-'}, {})[0]


def test_head_only_ack_suppresses():
    patterns = parse_acks('# header\nI s3 cp --acl # dropped in 3.0\n')
    assert patterns == ['I s3 cp --acl']
    assert is_acked(finding('I s3 cp --acl'), patterns)


def test_base_ack_does_not_suppress():
    acks = 'I s3 cp --acl # dropped in 3.0\n'
    assert parse_acks(acks, acks) == []


def test_ack_fnmatch_pattern():
    patterns = parse_acks('I s3 cp --* # options regrouped\n')
    assert is_acked(finding('I s3 cp --acl'), patterns)
    assert not is_acked(finding('I s3 mv --acl'), patterns)


@pytest.mark.parametrize(
    'line', ['I s3 cp --acl', 'I s3 cp --acl # ', ' # reason only']
)
def test_ack_without_reason_is_rejected(line):
    with pytest.raises(ValueError):
        parse_acks(f'# header\n{line}\n')


@pytest.mark.parametrize(
    'key, other',
    [
        ('I rename ec2.*.no-egress', 'I rename ec2.run.no-egress'),
        ('I env AWS_ENDPOINT_URL_*', 'I env AWS_ENDPOINT_URL_S3'),
    ],
)
def test_ack_line_matches_only_its_key(key, other):
    patterns = parse_acks(ack_line(finding(key)))
    assert is_acked(finding(key), patterns)
    assert not is_acked(finding(other), patterns)
