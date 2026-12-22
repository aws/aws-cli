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
"""Whole-request inputs and argument interactions.

* ``--cli-input-json`` / ``--cli-input-yaml`` documents (dimension 8);
* ``--generate-cli-skeleton`` in every mode, a catalog sample of
  operations per protocol (all nightly), and combined with invalid or
  missing arguments: a skeleton request must never send anything
  (critique 13);
* pagination arguments (dimension 10);
* argument interactions: the ``operation-args-parsed`` mutual-exclusion
  validators (secgroupsimplify, runinstances, putmetricdata, sesendemail,
  cloudfront), ``--cli-input-json`` against explicit flags and a pairwise
  layer over input form x output x paging x debug x value validity.
"""

from __future__ import annotations

import itertools
import json

import pytest
from ruamel.yaml import YAML

from tests.adversarial import inputlib
from tests.adversarial.harness import argv as argvmod
from tests.adversarial.harness import oracles, valuegen
from tests.adversarial.harness.catalog import load_catalog
from tests.adversarial.harness.plugin import adv_options
from tests.adversarial.inputlib import Case

pytestmark = [pytest.mark.adv_input]

DI = ('ec2', 'describe-instances')
GET_ITEM = ('dynamodb', 'get-item')
SKELETON_SAMPLE = 18


def _document_cases() -> list[Case]:
    reject = [
        ('json-invalid', ('--cli-input-json', '{bad')),
        ('json-list', ('--cli-input-json', '[1,2]')),
        ('json-null', ('--cli-input-json', 'null')),
        ('json-string', ('--cli-input-json', '"MaxResults"')),
        ('json-empty', ('--cli-input-json', '')),
        ('json-unknown-key', ('--cli-input-json', '{"Bogus": 1}')),
        ('json-wrong-type', ('--cli-input-json', '{"MaxResults": "5"}')),
        ('json-missing-file', ('--cli-input-json', 'file://nope.json')),
        ('yaml-int-key', ('--cli-input-yaml', '1: 2')),
        ('yaml-colons', ('--cli-input-yaml', ': : :')),
        ('yaml-recursive-alias', ('--cli-input-yaml', 'a: &a [*a]')),
        ('yaml-list', ('--cli-input-yaml', '- 1\n- 2\n')),
        ('yaml-unknown-key', ('--cli-input-yaml', 'Bogus: 1\n')),
        (
            'yaml-python-tag',
            (
                '--cli-input-yaml',
                'MaxResults: !!python/object/apply:os.system ["touch pwned"]',
            ),
        ),
        (
            'json-and-yaml',
            (
                '--cli-input-json',
                '{"MaxResults": 5}',
                '--cli-input-yaml',
                'MaxResults: 6',
            ),
        ),
    ]
    cases = [
        Case(f'input/cliinput/{name}', (*DI, *extra), 'reject')
        for name, extra in reject
    ]
    bomb = ['a0: &a0 ["x","x","x","x","x","x","x","x","x"]']
    for i in range(1, 9):
        bomb.append(f'a{i}: &a{i} [' + ','.join([f'*a{i - 1}'] * 9) + ']')
    cases += [
        Case(
            'input/cliinput/yaml-alias-bomb',
            (*DI, '--cli-input-yaml', '\n'.join(bomb) + '\n'),
            'either',
            timeout=30,
        ),
        Case(
            'input/cliinput/json-file',
            (*DI, '--cli-input-json', 'file://in.json'),
            'accept',
            files={'work/in.json': '{"MaxResults": 6}'},
            want={'MaxResults': 6},
        ),
        Case(
            'input/cliinput/yaml-file',
            (*DI, '--cli-input-yaml', 'file://in.yaml'),
            'accept',
            files={'work/in.yaml': 'MaxResults: 7\nDryRun: false\n'},
            want={'MaxResults': 7, 'DryRun': False},
        ),
        Case(
            'input/cliinput/flag-beats-document',
            (
                *DI,
                '--cli-input-json',
                '{"MaxResults": 5}',
                '--max-results',
                '7',
            ),
            'accept',
            want={'MaxResults': 7},
        ),
        Case(
            'input/cliinput/document-fills-required',
            (*GET_ITEM, '--cli-input-json', '{"TableName": "t", "Key": {}}'),
            'accept',
            want={'TableName': 't'},
        ),
        Case(
            'input/cliinput/document-and-required-flag',
            (
                *GET_ITEM,
                '--table-name',
                'flag',
                '--cli-input-yaml',
                'TableName: doc\nKey: {}\n',
            ),
            'accept',
            want={'TableName': 'flag'},
        ),
        Case(
            'input/cliinput/yaml-hex-int',
            (*DI, '--cli-input-yaml', 'MaxResults: 0x10\n'),
            'either',
        ),
        Case(
            'input/cliinput/yaml-bool-yes',
            (*DI, '--cli-input-yaml', 'DryRun: yes\n'),
            'either',
        ),
        Case(
            'input/cliinput/json-bom',
            (*DI, '--cli-input-json', 'file://bom.json'),
            'either',
            files={'work/bom.json': b'\xef\xbb\xbf{"MaxResults": 5}'},
        ),
    ]
    return cases


def _skeleton_cases() -> list[Case]:
    return [
        Case(
            'input/skeleton/invalid-int-value',
            (*DI, '--generate-cli-skeleton', 'input', '--max-results', 'abc'),
            'local',
            rc={0, 252},
        ),
        Case(
            'input/skeleton/invalid-json-value',
            (*DI, '--generate-cli-skeleton', '--filters', '[{'),
            'local',
            rc={0, 252},
        ),
        Case(
            'input/skeleton/invalid-document',
            (*DI, '--generate-cli-skeleton', '--cli-input-json', '{bad'),
            'local',
            rc={0, 252},
        ),
        Case(
            'input/skeleton/unknown-option',
            (*DI, '--generate-cli-skeleton', '--bogus-flag'),
            'reject',
        ),
        Case(
            'input/skeleton/bogus-mode',
            (*DI, '--generate-cli-skeleton', 'bogus'),
            'reject',
        ),
        Case(
            'input/skeleton/missing-required-input-mode',
            ('iam', 'get-role', '--generate-cli-skeleton'),
            'local',
            rc=0,
        ),
        Case(
            'input/skeleton/missing-required-output-mode',
            ('iam', 'get-role', '--generate-cli-skeleton', 'output'),
            'local',
            rc={0, 252},
        ),
        Case(
            'input/skeleton/with-debug',
            ('iam', 'get-role', '--generate-cli-skeleton', '--debug'),
            'local',
            rc=0,
        ),
        Case(
            'input/skeleton/with-endpoint-unreachable',
            (
                'sts',
                'get-caller-identity',
                '--generate-cli-skeleton',
                'output',
                '--endpoint-url',
                'https://192.0.2.1',
            ),
            'local',
            rc=0,
        ),
    ]


def _paging_cases() -> list[Case]:
    reject = [
        ('page-size-alpha', ('--page-size', 'abc')),
        ('max-items-alpha', ('--max-items', 'abc')),
        ('page-size-fraction', ('--page-size', '1.5')),
        ('no-paginate-with-page-size', ('--no-paginate', '--page-size', '5')),
        ('no-paginate-with-max-items', ('--no-paginate', '--max-items', '5')),
        (
            'no-paginate-with-starting-token',
            ('--no-paginate', '--starting-token', 'x'),
        ),
    ]
    cases = [
        Case(f'input/paging/{name}', (*DI, *extra), 'reject')
        for name, extra in reject
    ]
    cases += [
        Case(
            'input/paging/page-size-on-unpaginated',
            ('iam', 'get-role', '--role-name', 'r', '--page-size', '5'),
            'reject',
        ),
        Case(
            'input/paging/max-items-zero',
            (*DI, '--max-items', '0'),
            'either',
        ),
        Case(
            'input/paging/max-items-negative',
            (*DI, '--max-items', '-1'),
            'either',
        ),
        Case(
            'input/paging/page-size-zero',
            (*DI, '--page-size', '0'),
            'either',
        ),
        Case(
            'input/paging/starting-token-garbage',
            (*DI, '--starting-token', '@@@'),
            'either',
        ),
        Case(
            'input/paging/starting-token-base64-non-json',
            (*DI, '--starting-token', 'bm90IGpzb24='),
            'either',
        ),
        Case(
            'input/paging/starting-token-truncated',
            (*DI, '--starting-token', 'eyJOZXh0VG9rZW4iOiAi'),
            'either',
        ),
        Case(
            'input/paging/limit-key-with-page-size',
            (*DI, '--max-results', '5', '--page-size', '1'),
            'reject',
            forbid_stderr=('--no-paginate',),
            note='the conflict is reported as if --no-paginate was given',
        ),
        Case(
            'input/paging/limit-key-in-document-with-page-size',
            (*DI, '--cli-input-json', '{"MaxResults": 5}', '--page-size', '1'),
            'reject',
            forbid_stderr=('PaginationConfig',),
            note='the internal PaginationConfig parameter leaks',
        ),
        Case(
            'input/paging/page-size-maps-to-limit-key',
            (*DI, '--page-size', '6'),
            'accept',
            want={'MaxResults': 6},
        ),
    ]
    return cases


SG = ('ec2', 'authorize-security-group-ingress', '--group-id', 'sg-1')
PMD = ('cloudwatch', 'put-metric-data', '--namespace', 'n')
SES = (
    'ses',
    'send-email',
    '--from',
    'a@example.invalid',
    '--to',
    'b@example.invalid',
    '--subject',
    's',
)


def _interaction_cases() -> list[Case]:
    reject = [
        (
            'secgroup-shorthand-and-ip-permissions',
            (
                *SG,
                '--protocol',
                'tcp',
                '--port',
                '22',
                '--cidr',
                '10.0.0.0/8',
                '--ip-permissions',
                'IpProtocol=tcp,FromPort=22,ToPort=22',
            ),
        ),
        ('secgroup-port-alpha', (*SG, '--protocol', 'tcp', '--port', 'ab')),
        (
            'secgroup-port-range-open',
            (*SG, '--protocol', 'tcp', '--port', '1-', '--cidr', '1.2.3.4/32'),
        ),
        (
            'runinstances-count-alpha',
            ('ec2', 'run-instances', '--image-id', 'ami-1', '--count', 'x'),
        ),
        (
            'runinstances-secondary-ips-and-network-interfaces',
            (
                'ec2',
                'run-instances',
                '--image-id',
                'ami-1',
                '--secondary-private-ip-address-count',
                '2',
                '--network-interfaces',
                'DeviceIndex=0,SubnetId=subnet-1',
            ),
        ),
        (
            'putmetricdata-value-and-metric-data',
            (
                *PMD,
                '--metric-name',
                'm',
                '--value',
                '1',
                '--metric-data',
                'MetricName=m,Value=1',
            ),
        ),
        (
            'putmetricdata-value-alpha',
            (*PMD, '--metric-name', 'm', '--value', 'abc'),
        ),
        (
            'putmetricdata-timestamp-alpha',
            (*PMD, '--metric-name', 'm', '--value', '1', '--timestamp', 'x'),
        ),
        (
            'ses-message-and-text',
            (*SES, '--text', 't', '--message', 'Subject={Data=s},Body={}'),
        ),
        (
            'cloudfront-paths-and-batch',
            (
                'cloudfront',
                'create-invalidation',
                '--distribution-id',
                'D1',
                '--paths',
                '/a',
                '--invalidation-batch',
                'Paths={Quantity=1,Items=[/a]},CallerReference=r',
            ),
        ),
    ]
    cases = [
        Case(f'input/interaction/{name}', argv, 'reject')
        for name, argv in reject
    ]
    cases += [
        # No client-side check today; the service rejects these.
        Case(
            'input/interaction/runinstances-count-reversed',
            ('ec2', 'run-instances', '--image-id', 'ami-1', '--count', '5:1'),
            'either',
        ),
        Case(
            'input/interaction/putmetricdata-value-and-statistic-values',
            (
                *PMD,
                '--metric-name',
                'm',
                '--value',
                '1',
                '--statistic-values',
                'SampleCount=1,Sum=1,Minimum=1,Maximum=1',
            ),
            'either',
        ),
        Case(
            'input/interaction/secgroup-shorthand',
            (
                *SG,
                '--protocol',
                'tcp',
                '--port',
                '22-23',
                '--cidr',
                '10.0.0.0/8',
            ),
            'accept',
            want={
                'IpPermissions.0.FromPort': 22,
                'IpPermissions.0.ToPort': 23,
                'IpPermissions.0.IpRanges.0.CidrIp': '10.0.0.0/8',
            },
        ),
        Case(
            'input/interaction/runinstances-count-range',
            ('ec2', 'run-instances', '--image-id', 'ami-1', '--count', '2:4'),
            'accept',
            want={'MinCount': 2, 'MaxCount': 4},
        ),
        Case(
            'input/interaction/putmetricdata-value',
            (*PMD, '--metric-name', 'm', '--value', '1.5', '--unit', 'Count'),
            'accept',
            want={'MetricData.0.Value': 1.5, 'MetricData.0.Unit': 'Count'},
        ),
        Case(
            'input/interaction/ses-simple',
            (*SES, '--text', 'hello'),
            'accept',
            want={'Message.Body.Text.Data': 'hello'},
        ),
        Case(
            'input/interaction/cloudfront-paths',
            (
                'cloudfront',
                'create-invalidation',
                '--distribution-id',
                'D1',
                '--paths',
                '/a',
                '/b c',
            ),
            'accept',
            want={'InvalidationBatch.Paths.Items': ['/a', '/b c']},
        ),
    ]
    return cases


CASES = (
    _document_cases()
    + _skeleton_cases()
    + _paging_cases()
    + _interaction_cases()
)


@pytest.mark.parametrize('case', inputlib.case_params(CASES))
def test_case(case, adv_run):
    # An executed YAML tag would show as an exec (H8) of os.system.
    inputlib.run_case(adv_run, case)


# -- pairwise layer ---------------------------------------------------------
FACTORS = {
    'form': ('shorthand', 'json', 'cli-input-json', 'cli-input-yaml', 'file'),
    'output': ('json', 'text', 'yaml', 'table'),
    'paging': ('default', 'no-paginate', 'max-items', 'page-size'),
    'debug': ('off', 'on'),
    'value': ('valid', 'invalid'),
}


def _pairwise(factors: dict[str, tuple[str, ...]]) -> list[dict[str, str]]:
    """Greedy all-pairs covering array (deterministic)."""
    names = list(factors)
    uncovered = {
        ((a, va), (b, vb))
        for a, b in itertools.combinations(names, 2)
        for va in factors[a]
        for vb in factors[b]
    }
    rows = []
    candidates = [
        dict(zip(names, values))
        for values in itertools.product(*(factors[n] for n in names))
    ]
    while uncovered:

        def gain(row):
            return sum(
                ((a, row[a]), (b, row[b])) in uncovered
                for a, b in itertools.combinations(names, 2)
            )

        best = max(candidates, key=gain)
        rows.append(best)
        for a, b in itertools.combinations(names, 2):
            uncovered.discard(((a, best[a]), (b, best[b])))
    return rows


PAIRWISE = _pairwise(FACTORS)


def _pairwise_argv(row: dict[str, str]) -> tuple[list[str], dict]:
    """Filters in the row's form; 'invalid' uses an unmodeled key."""
    key = 'Name' if row['value'] == 'valid' else 'Bogus'
    filters = [{key: 'instance-state-name', 'Values': ['running']}]
    files = {}
    form = row['form']
    if form == 'shorthand':
        argv = [*DI, '--filters', f'{key}=instance-state-name,Values=running']
    elif form == 'json':
        argv = [*DI, '--filters', json.dumps(filters)]
    elif form == 'cli-input-json':
        argv = [*DI, '--cli-input-json', json.dumps({'Filters': filters})]
    elif form == 'cli-input-yaml':
        document = (
            f'Filters:\n- {key}: instance-state-name\n  Values: [running]\n'
        )
        argv = [*DI, '--cli-input-yaml', document]
    else:
        files['work/filters.json'] = json.dumps(filters)
        argv = [*DI, '--filters', 'file://filters.json']
    argv += ['--output', row['output']]
    argv += {
        'default': [],
        'no-paginate': ['--no-paginate'],
        'max-items': ['--max-items', '1'],
        'page-size': ['--page-size', '1'],
    }[row['paging']]
    if row['debug'] == 'on':
        argv.append('--debug')
    return argv, files


@pytest.mark.parametrize(
    'row',
    [
        pytest.param(
            row,
            marks=pytest.mark.adv_signature(
                'input/pairwise/' + '-'.join(row[k] for k in FACTORS)
            ),
        )
        for row in PAIRWISE
    ],
    ids=['-'.join(row[k] for k in FACTORS) for row in PAIRWISE],
)
def test_pairwise(row, adv_run):
    argv, files = _pairwise_argv(row)
    for rel, content in files.items():
        adv_run.sandbox.write(rel, content)
    result = inputlib.run(adv_run, argv)
    valid = row['value'] == 'valid'
    inputlib.verdict(
        result,
        rc=0 if valid else None,
        rejected_client_side=not valid,
        output=row['output'],
    )


# -- skeleton sweep ---------------------------------------------------------
def pytest_generate_tests(metafunc):
    if 'skeleton_spec' not in metafunc.fixturenames:
        return
    opts = adv_options(metafunc.config)
    specs = [
        s
        for s in load_catalog().iter_commands(('operation',))
        if not s.denylisted
        and s.has_arg('generate-cli-skeleton')
        and opts.wants(s.service, s.top)
    ]
    specs = opts.sample_items(
        specs,
        default=SKELETON_SAMPLE,
        label='input-skeleton',
        key=lambda s: s.path,
        group=lambda s: s.protocol,
    )
    params = [
        pytest.param(spec, mode, id=f'{spec.path.replace(" ", "/")}/{mode}')
        for spec in specs
        for mode in ('input', 'yaml-input', 'output')
        if mode != 'output' or _scalar_required(spec)
    ]
    metafunc.parametrize(('skeleton_spec', 'mode'), params)


def _scalar_required(spec) -> bool:
    return all(
        a.source == 'model' and a.member and not a.positional
        for a in spec.required_args
    )


def test_skeleton(skeleton_spec, mode, adv_run, adv_proto, adv_signature):
    adv_signature(
        f'input/skeleton/{skeleton_spec.protocol}/'
        f'{skeleton_spec.path.replace(" ", "-")}/{mode}'
    )
    argv = [*skeleton_spec.argv, '--generate-cli-skeleton', mode]
    if mode == 'output':
        # Output skeletons still parse (and validate) the required args:
        # give model-valid values so only the skeleton itself is tested.
        params = valuegen.baseline_params(adv_proto, skeleton_spec)
        argv = argvmod.render(
            skeleton_spec,
            params,
            proto=adv_proto,
            sandbox=adv_run.sandbox,
            extra=['--generate-cli-skeleton', mode],
        )
    result = inputlib.run(adv_run, argv)
    extra = []
    operation = adv_proto.operation_model(
        skeleton_spec.service, skeleton_spec.api
    )
    shape = operation.input_shape if mode != 'output' else None
    if result.rc == 0 and mode != 'yaml-input':
        try:
            document = json.loads(result.stdout or 'null')
        except ValueError as error:
            extra.append(
                oracles.Finding(
                    'hard', 'IN6', f'skeleton is not JSON: {error}'
                )
            )
        else:
            if shape is not None and isinstance(document, dict):
                unknown = sorted(set(document) - set(shape.members))
                if unknown:
                    extra.append(
                        oracles.Finding(
                            'contract',
                            'IN6',
                            f'skeleton keys not in the input shape: {unknown}',
                        )
                    )
    elif result.rc == 0 and mode == 'yaml-input':
        try:
            YAML(typ='safe').load(result.stdout)
        except Exception as error:  # noqa: BLE001 - any YAML error
            extra.append(
                oracles.Finding(
                    'hard', 'IN6', f'yaml skeleton does not parse: {error}'
                )
            )
    inputlib.verdict(
        result,
        extra=extra,
        rc=0,
        max_requests=0,
        json_stdout=False,
    )
