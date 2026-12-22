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
"""The generator records this tree, and the golden structure helpers."""

import fnmatch

import pytest

import awscli
from tests.adversarial.harness import REPO_ROOT, catalog
from tests.surface import classify, goldens, surface


def test_surface_comes_from_this_tree(small_surface):
    """The extraction walked this repository's awscli (not a stale wheel)
    and recorded every kind of record."""
    assert awscli.__file__.startswith(str(REPO_ROOT / 'awscli'))
    records = surface.parse_files(small_surface)
    tops = {k for (letter, k) in records.misc if letter == 'T'}
    assert {'ec2', 's3', 's3api', 'configure', 'sts'} <= tops
    errors = [k for (letter, k) in records.misc if letter == 'Z']
    assert not errors, f'runtime inventory sections failed: {errors}'
    outputs = records.outputs['ec2 describe-instances']
    assert outputs['Reservations[].Instances[].InstanceId'] == 'string'
    assert records.paginators['ec2.DescribeInstances']['result_key']


def test_golden_scenarios_ran_cleanly(small_surface):
    records = surface.parse_files(small_surface).goldens
    assert records, 'no golden scenario ran'
    problems = {k: g['problems'] for k, g in records.items() if g['problems']}
    assert not problems
    assert records['s3 ls#objects default']['lines']
    assert records['sts get-caller-identity#formats json']['keys'] == {
        'Account': 'string',
        'Arn': 'string',
        'UserId': 'string',
    }
    assert records['sts get-caller-identity#client-error default']['rc'] == 254
    assert records['s3api head-object#missing-required default']['rc'] == 252


def test_scenarios_are_well_formed():
    ids = [s.id for s in goldens.SCENARIOS]
    assert len(ids) == len(set(ids))
    for scenario in goldens.SCENARIOS:
        assert '#' in scenario.id and ' :: ' not in scenario.id
        assert set(scenario.formats) <= set(goldens.FORMATS), scenario.id
        assert scenario.parse in goldens.PARSERS, scenario.id
        assert scenario.source in classify.SOURCES, scenario.id


@pytest.mark.parametrize(
    'text,parser,vocab,keys,lines',
    [
        (
            '{"A": [{"B": 1, "C": null}], "D": "x"}',
            'json',
            set(),
            {
                'A': 'array',
                'A[]': 'object',
                'A[].B': 'number',
                'A[].C': 'null',
                'D': 'string',
            },
            [],
        ),
        ('"just a string"', 'json', set(), {'$': 'string'}, []),
        (
            'a: 1\nb: [x]\n',
            'yaml',
            set(),
            {'a': 'number', 'b': 'array', 'b[]': 'string'},
            [],
        ),
        (
            '                           PRE dir/\n'
            '2001-02-03 04:05:06         12 my file.txt\n',
            'lines',
            set(),
            {},
            ['PRE <v>', '<date> <time> <num> <v>'],
        ),
        (
            'RESERVATIONS\t123\tr-1\nTAGS\tk\tv\n',
            'text',
            {'RESERVATIONS', 'TAGS'},
            {},
            ['RESERVATIONS <num> <v>', 'TAGS <v> <v>'],
        ),
        (
            '-----\n|  T  |\n+---+---+\n| Key | Value |\n+---+\n| k | v |\n',
            'table',
            {'Key', 'Value', 'T'},
            {},
            ['T', 'Key Value', '<v> <v>'],
        ),
        (
            'export AWS_ACCESS_KEY_ID=AKIA1\n$Env:AWS_X="y"\n',
            'lines',
            {'export'},
            {},
            ['export AWS_ACCESS_KEY_ID=<v>', '$Env:AWS_X=<v>'],
        ),
        (
            'https://h/k?X-Amz-Date=1&X-Amz-Signature=2\n',
            'url',
            set(),
            {'?X-Amz-Date': 'param', '?X-Amz-Signature': 'param'},
            [],
        ),
        ('not json\n', 'json', set(), {}, ['<v>']),
    ],
)
def test_structure(text, parser, vocab, keys, lines):
    assert goldens.structure(text, parser, vocab) == (keys, lines)


def test_vocabulary_has_text_labels():
    assert goldens.vocabulary(['Reservations[].Instances[].State.Name']) == {
        'Reservations',
        'RESERVATIONS',
        'Instances',
        'INSTANCES',
        'State',
        'STATE',
        'Name',
        'NAME',
    }


#: Non-Python files under awscli/ that cannot change the surface, so the
#: cache key may ignore them: help prose, the CA bundle, release notes,
#: and files read only when a command runs.
_UNKEYED_DATA = (
    'awscli/examples/*',
    'awscli/topics/*',
    'awscli/botocore/cacert.pem',
    'awscli/botocore/.changes/*',
    'awscli/customizations/sso/index.html',
    'awscli/customizations/amplifygen3/local/*',
)


def test_cache_key_covers_every_data_file():
    """A data file the cache key ignores would let a cached surface hide
    real changes (for example a new wizard spec adds a subcommand)."""
    keyed = tuple(f'{rel}/*' for rel in catalog.DATA_DIRS)
    unkeyed = []
    for path in sorted((REPO_ROOT / 'awscli').rglob('*')):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if not path.is_file() or path.suffix in ('.py', '.pyc'):
            continue
        if not any(fnmatch.fnmatch(rel, p) for p in keyed + _UNKEYED_DATA):
            unkeyed.append(rel)
    assert not unkeyed, (
        'add these to catalog.DATA_DIRS (they shape the surface) or '
        f'to _UNKEYED_DATA (they do not): {unkeyed[:20]}'
    )


def test_acknowledged_breaks_file_is_valid():
    acks = classify.load_acks()
    assert all(a.rule and a.path and a.reason for a in acks)
