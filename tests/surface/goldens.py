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
"""Golden output structure of commands that shape their own output.

Model operations print their output shape, which the extractor records
from the model (``O`` lines).  The commands below print something else
(``s3 ls``, ``s3 cp``, ``ddb``, ``cloudformation deploy``, ``configure
list``, ``ecr get-login-password``, ...) or exercise the formatters and
the exit-code contract.  Each :class:`Scenario` runs the real CLI of the
tree under test through the adversarial harness (hermetic sandbox,
localstub, canned replies, network/write guard) once per output format,
and records only the *structure* of what it printed:

* ``rc <n>``: the exit code.
* ``key <path> <type>``: one per JSON/YAML key path
  (``Reservations[].Instances[].InstanceId string``) or URL query
  parameter (``?X-Amz-Signature param``).
* ``line <signature>``: one per distinct text/table line layout.  A
  token is kept literally when it is structure (a key of the scenario's
  JSON output, its upper-case text label, a word in ``Scenario.vocab``,
  an upper-case keyword such as ``PRE``, a ``word:`` label such as
  ``upload:``, punctuation, the ``NAME=`` part of ``NAME=value``);
  everything else becomes a value class (``<num>``, ``<date>``,
  ``<time>``, ``<ts>``, ``<s3>``, ``<v>``).

Replies are canned and the sandbox is pinned (TZ, locale, columns,
credentials), so the records are deterministic.  Both sides of a
compare run the same scenarios (the ones in the checkout running the
tool) against their own ``awscli``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from ruamel.yaml import YAML

from tests.adversarial.harness import runner
from tests.adversarial.harness.runner import Reply
from tests.adversarial.harness.sandbox import Sandbox

#: Output formats a scenario can be run with (``default`` = no
#: ``--output`` argument, parsed with ``Scenario.parse``).
FORMATS = ('default', 'json', 'yaml', 'text', 'table')
PARSERS = ('json', 'yaml', 'text', 'table', 'lines', 'url')
CONCURRENCY = max(1, min(8, os.cpu_count() or 1))
TIMEOUT = 60.0

_KEYWORD = re.compile(r'^(?:[A-Z][A-Z_]+|[a-z][a-z_-]*:)$')
_PUNCT = re.compile(r'^[^\w\s]+$')
_ASSIGN = re.compile(r'^([A-Za-z_$][\w:$]*)=(.*)$')
_CLASSES = (
    ('<ts>', re.compile(r'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}')),
    ('<date>', re.compile(r'^\d{4}-\d{2}-\d{2}$')),
    ('<time>', re.compile(r'^\d{2}:\d{2}:\d{2}(\.\d+)?$')),
    ('<num>', re.compile(r'^-?\d+(\.\d+)?(\s?[KMGTP]?i?B|\s?Bytes)?$')),
    ('<s3>', re.compile(r'^s3://')),
)
_SEPARATOR = re.compile(r'^[|+\-\s]*$')


@dataclass(frozen=True)
class Scenario:
    """One golden run (per format) of ``aws <argv>``."""

    #: ``<command path>#<variant>``, e.g. ``s3 ls#objects``.
    id: str
    argv: tuple[str, ...]
    #: ``{Operation: parsed reply}``, a callable ``(call) -> reply`` or
    #: None (no request expected).
    replies: Any = None
    formats: tuple[str, ...] = ('default',)
    parse: str = 'lines'
    vocab: frozenset[str] = frozenset()
    #: ``(sandbox) -> None``: files to create before the run.
    setup: Callable[[Sandbox], None] | None = None
    env: Mapping[str, str | None] = field(default_factory=dict)
    source: str = 'customization'

    @property
    def command(self) -> str:
        return self.id.split('#', 1)[0]


# -- structure --------------------------------------------------------------
def _json_type(value: Any) -> str:
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, (int, float)):
        return 'number'
    if isinstance(value, str):
        return 'string'
    if value is None:
        return 'null'
    if isinstance(value, list):
        return 'array'
    return 'object'


def key_paths(value: Any, prefix: str = '') -> dict[str, str]:
    """``{path: type}`` of a parsed JSON/YAML document (``$`` = root)."""
    out: dict[str, str] = {}
    if isinstance(value, dict):
        for key in value:
            path = f'{prefix}.{key}' if prefix else str(key)
            out[path] = _json_type(value[key])
            out.update(key_paths(value[key], path))
    elif isinstance(value, list):
        path = (prefix or '$') + '[]'
        for item in value:
            kind = _json_type(item)
            if out.get(path, kind) != kind:
                kind = 'mixed'
            out[path] = kind
            out.update(key_paths(item, path))
    elif not prefix:
        out['$'] = _json_type(value)
    return out


def vocabulary(paths: Iterable[str]) -> set[str]:
    """Key names in ``paths`` and their upper-case text-output labels."""
    words = set()
    for path in paths:
        for part in re.split(r'[.\[\]{}]+', path):
            if part and part != '$':
                words.add(part)
                words.add(part.upper())
    return words


def token_class(token: str, vocab: set[str]) -> str:
    token = token.strip()
    if token in vocab or _KEYWORD.match(token) or _PUNCT.match(token):
        return token
    assign = _ASSIGN.match(token)
    if assign:
        return f'{assign.group(1)}={token_class(assign.group(2), vocab)}'
    for label, pattern in _CLASSES:
        if pattern.match(token):
            return label
    return '<v>'


def line_signatures(text: str, mode: str, vocab: set[str]) -> list[str]:
    """Distinct line layouts of ``text`` in first-seen order.

    ``mode`` ``text``: tab-separated fields (``--output text``);
    ``table``: ``|``-separated cells, separator rows dropped;
    ``lines``: whitespace-separated tokens, runs of ``<v>`` collapsed (a
    value may contain spaces).
    """
    seen: dict[str, None] = {}
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if mode == 'table':
            if _SEPARATOR.match(line):
                continue
            cells = [c.strip() for c in line.split('|')]
            tokens = [token_class(c, vocab) for c in cells if c]
        elif mode == 'text':
            tokens = [token_class(c, vocab) for c in line.split('\t')]
        else:
            tokens = []
            for word in line.split():
                cls = token_class(word, vocab)
                if not (cls == '<v>' and tokens and tokens[-1] == '<v>'):
                    tokens.append(cls)
        seen.setdefault(' '.join(tokens) or '<empty>', None)
    return list(seen)


def url_params(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        if '?' in line:
            query = line.split('?', 1)[1]
            for name, _ in parse_qsl(query, keep_blank_values=True):
                out[f'?{name}'] = 'param'
    return out


def _load_yaml(text: str) -> Any:
    return YAML(typ='safe', pure=True).load(text)


def structure(
    text: str, parser: str, vocab: set[str]
) -> tuple[dict[str, str], list[str]]:
    """``(key paths, line signatures)`` of one run's stdout."""
    if parser in ('json', 'yaml'):
        try:
            data = json.loads(text) if parser == 'json' else _load_yaml(text)
        except Exception:  # noqa: BLE001 - not a document: record lines
            return {}, line_signatures(text, 'lines', vocab)
        if data is None:
            return {}, []
        return key_paths(data), []
    if parser == 'url':
        return url_params(text), []
    return {}, line_signatures(text, parser, vocab)


# -- scenarios --------------------------------------------------------------
BUCKET = 'golden-bucket'
TS = '2001-02-03T04:05:06Z'
STACK_ARN = 'arn:aws:cloudformation:us-east-1:123456789012:stack/s/1'
CHANGE_SET_ARN = 'arn:aws:cloudformation:us-east-1:123456789012:changeSet/c/1'
TEMPLATE = (
    'AWSTemplateFormatVersion: "2010-09-09"\n'
    'Resources:\n  Topic:\n    Type: AWS::SNS::Topic\n'
)
IDENTITY = {
    'Account': '123456789012',
    'Arn': 'arn:aws:iam::123456789012:user/golden',
    'UserId': 'aidagolden',
}
INSTANCES = {
    'Reservations': [
        {
            'ReservationId': 'r-1',
            'OwnerId': '123456789012',
            'Instances': [
                {
                    'InstanceId': 'i-1',
                    'InstanceType': 't3.micro',
                    'LaunchTime': TS,
                    'State': {'Code': 16, 'Name': 'running'},
                    'Tags': [{'Key': 'name', 'Value': 'web'}],
                    'SecurityGroups': [{'GroupId': 'sg-1', 'GroupName': 'g'}],
                }
            ],
        }
    ]
}
OBJECTS = {
    'Contents': [
        {'Key': 'p/a.txt', 'Size': 12, 'LastModified': TS, 'ETag': '"e"'},
        {'Key': 'p/b.txt', 'Size': 3000, 'LastModified': TS, 'ETag': '"e"'},
    ],
    'CommonPrefixes': [{'Prefix': 'p/dir/'}],
    'IsTruncated': False,
    'KeyCount': 3,
}
OBJECT = {'ContentLength': 5, 'ETag': '"e"', 'LastModified': TS}
TOKEN = base64.b64encode(b'AWS:golden-password').decode()
ECR_AUTH = {
    'authorizationToken': TOKEN,
    'proxyEndpoint': 'https://123456789012.dkr.ecr.us-east-1.amazonaws.com',
    'expiresAt': 981173106,
}
NO_STACK = {
    'Error': {
        'Code': 'ValidationError',
        'Message': 'Stack with id s does not exist',
    }
}
ACCESS_DENIED = {'Error': {'Code': 'AccessDenied', 'Message': 'denied'}}
NO_SUCH_BUCKET = {'Error': {'Code': 'NoSuchBucket', 'Message': 'none'}}


def _ops(table: Mapping[str, Any]) -> Callable:
    """Replies by operation name; unknown operations get an empty reply."""

    def reply(call):
        value = table.get(call.operation, {})
        if callable(value):
            value = value(call)
        if isinstance(value, Reply):
            return value
        status = 400 if 'Error' in value else None
        if value.get('Error', {}).get('Code') in ('NoSuchBucket', 'NotFound'):
            status = 404
        if value.get('Error', {}).get('Code') == 'AccessDenied':
            status = 403
        return Reply(value, status=status)

    return reply


def _files(**files: str) -> Callable[[Sandbox], None]:
    def setup(sandbox: Sandbox) -> None:
        for rel, text in files.items():
            sandbox.write(f'work/{rel.replace("__", "/")}', text)

    return setup


def _config(text: str) -> Callable[[Sandbox], None]:
    def setup(sandbox: Sandbox) -> None:
        sandbox.write_config(text)

    return setup


_S3_OBJECT_OPS = {
    'HeadObject': OBJECT,
    'GetObject': {**OBJECT, 'Body': b'hello'},
    'PutObject': {'ETag': '"e"'},
    'CopyObject': {'CopyObjectResult': {'ETag': '"e"', 'LastModified': TS}},
    'DeleteObject': {},
    'DeleteObjects': {'Deleted': [{'Key': 'p/a.txt'}, {'Key': 'p/b.txt'}]},
    'ListObjectsV2': OBJECTS,
    'CreateBucket': {'Location': f'/{BUCKET}'},
    'DeleteBucket': {},
}
_CFN_DEPLOY = {
    'DescribeStacks': lambda call: (
        Reply(NO_STACK, status=400)
        if call.index == 0
        else Reply(
            {
                'Stacks': [
                    {
                        'StackName': 's',
                        'StackId': STACK_ARN,
                        'CreationTime': TS,
                        'StackStatus': 'CREATE_COMPLETE',
                    }
                ]
            }
        )
    ),
    'CreateChangeSet': {'Id': CHANGE_SET_ARN, 'StackId': STACK_ARN},
    'DescribeChangeSet': {
        'ChangeSetName': 'c',
        'ChangeSetId': CHANGE_SET_ARN,
        'StackId': STACK_ARN,
        'Status': 'CREATE_COMPLETE',
        'ExecutionStatus': 'AVAILABLE',
        'Changes': [],
    },
    'ExecuteChangeSet': {},
}
_NO_CREDENTIALS = {'AWS_ACCESS_KEY_ID': None, 'AWS_SECRET_ACCESS_KEY': None}
_NO_REGION = {'AWS_DEFAULT_REGION': None, 'AWS_REGION': None}
_CORE = 'cli-core'
_ALL = ('json', 'yaml', 'text', 'table')

SCENARIOS: tuple[Scenario, ...] = (
    # -- formatters (model operations) --------------------------------------
    Scenario(
        'sts get-caller-identity#formats',
        ('sts', 'get-caller-identity'),
        _ops({'GetCallerIdentity': IDENTITY}),
        formats=_ALL,
        vocab=frozenset({'GetCallerIdentity'}),
        source=_CORE,
    ),
    Scenario(
        'ec2 describe-instances#formats',
        ('ec2', 'describe-instances'),
        _ops({'DescribeInstances': INSTANCES}),
        formats=_ALL,
        vocab=frozenset({'DescribeInstances'}),
        source=_CORE,
    ),
    Scenario(
        's3api list-objects-v2#max-items',
        ('s3api', 'list-objects-v2', '--bucket', BUCKET, '--max-items', '1'),
        _ops({'ListObjectsV2': OBJECTS}),
        formats=('json', 'text', 'table'),
        vocab=frozenset({'ListObjectsV2'}),
        source=_CORE,
    ),
    Scenario(
        's3api get-object#outfile',
        ('s3api', 'get-object', '--bucket', BUCKET, '--key', 'k', 'out.txt'),
        _ops(_S3_OBJECT_OPS),
        formats=('json',),
    ),
    # -- exit-code contract -------------------------------------------------
    Scenario(
        'sts get-caller-identity#client-error',
        ('sts', 'get-caller-identity'),
        _ops({'GetCallerIdentity': ACCESS_DENIED}),
        source=_CORE,
    ),
    Scenario(
        'sts get-caller-identity#unknown-option',
        ('sts', 'get-caller-identity', '--no-such-option'),
        source=_CORE,
    ),
    Scenario(
        'aws#unknown-command',
        ('no-such-command',),
        source=_CORE,
    ),
    Scenario(
        's3api head-object#missing-required',
        ('s3api', 'head-object', '--bucket', BUCKET),
        source=_CORE,
    ),
    Scenario(
        'ec2 describe-instances#bad-shorthand',
        ('ec2', 'describe-instances', '--filters', 'Name=a,Values=[b'),
        source=_CORE,
    ),
    Scenario(
        'sts get-caller-identity#bad-cli-input-json',
        ('sts', 'get-caller-identity', '--cli-input-json', '{not json'),
        source=_CORE,
    ),
    Scenario(
        'sts get-caller-identity#no-credentials',
        ('sts', 'get-caller-identity'),
        env=_NO_CREDENTIALS,
        source=_CORE,
    ),
    Scenario(
        'ec2 describe-instances#no-region',
        ('ec2', 'describe-instances'),
        env=_NO_REGION,
        source=_CORE,
    ),
    Scenario(
        'sts get-caller-identity#profile-not-found',
        ('sts', 'get-caller-identity', '--profile', 'no-such-profile'),
        source=_CORE,
    ),
    Scenario(
        'ec2 wait instance-running#success',
        ('ec2', 'wait', 'instance-running', '--instance-ids', 'i-1'),
        _ops({'DescribeInstances': INSTANCES}),
        source=_CORE,
    ),
    # -- s3 -----------------------------------------------------------------
    Scenario(
        's3 ls#buckets',
        ('s3', 'ls'),
        _ops(
            {
                'ListBuckets': {
                    'Buckets': [{'Name': BUCKET, 'CreationDate': TS}],
                    'Owner': {'ID': 'o'},
                }
            }
        ),
    ),
    Scenario(
        's3 ls#objects',
        ('s3', 'ls', f's3://{BUCKET}/p/'),
        _ops(_S3_OBJECT_OPS),
        vocab=frozenset({'PRE'}),
    ),
    Scenario(
        's3 ls#recursive-summarize',
        (
            's3',
            'ls',
            f's3://{BUCKET}/p/',
            '--recursive',
            '--human-readable',
            '--summarize',
        ),
        _ops(_S3_OBJECT_OPS),
        vocab=frozenset({'Total', 'Objects:', 'Size:'}),
    ),
    Scenario(
        's3 ls#no-such-bucket',
        ('s3', 'ls', f's3://{BUCKET}/'),
        _ops({'ListObjectsV2': NO_SUCH_BUCKET}),
    ),
    Scenario(
        's3 cp#download',
        ('s3', 'cp', f's3://{BUCKET}/k.txt', 'k.txt', '--no-progress'),
        _ops(_S3_OBJECT_OPS),
        vocab=frozenset({'to'}),
    ),
    Scenario(
        's3 cp#upload',
        ('s3', 'cp', 'f.txt', f's3://{BUCKET}/f.txt', '--no-progress'),
        _ops(_S3_OBJECT_OPS),
        vocab=frozenset({'to'}),
        setup=_files(**{'f.txt': 'hello'}),
    ),
    Scenario(
        's3 cp#copy',
        (
            's3',
            'cp',
            f's3://{BUCKET}/k.txt',
            f's3://{BUCKET}/k2.txt',
            '--no-progress',
        ),
        _ops(_S3_OBJECT_OPS),
        vocab=frozenset({'to'}),
    ),
    Scenario(
        's3 cp#stdout',
        ('s3', 'cp', f's3://{BUCKET}/k.txt', '-'),
        _ops(_S3_OBJECT_OPS),
    ),
    Scenario(
        's3 cp#missing-local-file',
        ('s3', 'cp', 'missing.txt', f's3://{BUCKET}/k.txt'),
        _ops(_S3_OBJECT_OPS),
    ),
    Scenario(
        's3 mv#upload',
        ('s3', 'mv', 'f.txt', f's3://{BUCKET}/f.txt', '--no-progress'),
        _ops(_S3_OBJECT_OPS),
        vocab=frozenset({'to'}),
        setup=_files(**{'f.txt': 'hello'}),
    ),
    Scenario(
        's3 rm#object',
        ('s3', 'rm', f's3://{BUCKET}/k.txt'),
        _ops(_S3_OBJECT_OPS),
    ),
    Scenario(
        's3 rm#recursive',
        ('s3', 'rm', f's3://{BUCKET}/p/', '--recursive'),
        _ops(_S3_OBJECT_OPS),
    ),
    Scenario(
        's3 sync#upload',
        ('s3', 'sync', 'dir', f's3://{BUCKET}/p', '--no-progress'),
        _ops({**_S3_OBJECT_OPS, 'ListObjectsV2': {'KeyCount': 0}}),
        vocab=frozenset({'to'}),
        setup=_files(**{'dir__a.txt': 'a', 'dir__b.txt': 'b'}),
    ),
    Scenario(
        's3 sync#download',
        ('s3', 'sync', f's3://{BUCKET}/p', 'dir', '--no-progress'),
        _ops(_S3_OBJECT_OPS),
        vocab=frozenset({'to'}),
    ),
    Scenario(
        's3 mb#bucket',
        ('s3', 'mb', f's3://{BUCKET}'),
        _ops(_S3_OBJECT_OPS),
    ),
    Scenario(
        's3 rb#bucket',
        ('s3', 'rb', f's3://{BUCKET}'),
        _ops(_S3_OBJECT_OPS),
    ),
    Scenario(
        's3 presign#object',
        ('s3', 'presign', f's3://{BUCKET}/k.txt'),
        parse='url',
    ),
    # -- other customizations ------------------------------------------------
    Scenario(
        'ddb select#scan',
        ('ddb', 'select', 'table'),
        _ops(
            {
                'Scan': {
                    'Items': [{'a': {'S': 'x'}, 'n': {'N': '1'}}],
                    'Count': 1,
                    'ScannedCount': 1,
                }
            }
        ),
        formats=('default', 'json'),
        parse='yaml',
    ),
    Scenario(
        'ddb put#item',
        ('ddb', 'put', 'table', '{a: x}'),
        _ops({'PutItem': {}}),
        formats=('default', 'json'),
        parse='yaml',
    ),
    Scenario(
        'cloudformation deploy#create',
        (
            'cloudformation',
            'deploy',
            '--template-file',
            'template.yaml',
            '--stack-name',
            's',
        ),
        _ops(_CFN_DEPLOY),
        setup=_files(**{'template.yaml': TEMPLATE}),
        vocab=frozenset({'Waiting', 'for', 'changeset', 'to', 'be'}),
    ),
    Scenario(
        'cloudformation package#no-artifacts',
        (
            'cloudformation',
            'package',
            '--template-file',
            'template.yaml',
            '--s3-bucket',
            BUCKET,
        ),
        _ops(_S3_OBJECT_OPS),
        parse='yaml',
        setup=_files(**{'template.yaml': TEMPLATE}),
    ),
    Scenario(
        'configure list#env',
        ('configure', 'list'),
        vocab=frozenset({'profile', 'access_key', 'secret_key', 'region'}),
    ),
    Scenario(
        'configure get#region',
        ('configure', 'get', 'region'),
        setup=_config('[default]\nregion = us-west-2\n'),
    ),
    Scenario(
        'configure get#missing',
        ('configure', 'get', 'no_such_key'),
    ),
    Scenario(
        'configure list-profiles#two',
        ('configure', 'list-profiles'),
        setup=_config('[default]\nregion = a\n[profile other]\nregion = b\n'),
    ),
    *(
        Scenario(
            f'configure export-credentials#{fmt}',
            ('configure', 'export-credentials', '--format', fmt),
            parse='json' if fmt == 'process' else 'lines',
            vocab=frozenset({'export', 'set'}),
        )
        for fmt in (
            'process',
            'env',
            'env-no-export',
            'powershell',
            'windows-cmd',
        )
    ),
    Scenario(
        'ecr get-login-password#token',
        ('ecr', 'get-login-password'),
        _ops({'GetAuthorizationToken': {'authorizationData': [ECR_AUTH]}}),
    ),
    Scenario(
        'ecr-public get-login-password#token',
        ('ecr-public', 'get-login-password', '--region', 'us-east-1'),
        _ops({'GetAuthorizationToken': {'authorizationData': ECR_AUTH}}),
    ),
    Scenario(
        'eks get-token#cluster',
        ('eks', 'get-token', '--cluster-name', 'c'),
        parse='json',
    ),
    Scenario(
        'rds generate-db-auth-token#token',
        (
            'rds',
            'generate-db-auth-token',
            '--hostname',
            'db.example.com',
            '--port',
            '5432',
            '--username',
            'u',
        ),
        parse='url',
    ),
    Scenario(
        'logs tail#events',
        ('logs', 'tail', 'group'),
        _ops(
            {
                'FilterLogEvents': {
                    'events': [
                        {
                            'logStreamName': 'stream',
                            'timestamp': 981173106000,
                            'message': 'hello',
                            'ingestionTime': 981173106000,
                            'eventId': '1',
                        }
                    ]
                }
            }
        ),
    ),
)


def scenario_runs(
    scenarios: Iterable[Scenario] = SCENARIOS,
) -> list[tuple[Scenario, str]]:
    return [(s, fmt) for s in scenarios for fmt in s.formats]


# -- running ------------------------------------------------------------------
def _argv(scenario: Scenario, fmt: str) -> list[str]:
    argv = list(scenario.argv)
    if fmt != 'default':
        argv += ['--output', fmt]
    return argv


def _parser(scenario: Scenario, fmt: str) -> str:
    return scenario.parse if fmt == 'default' else fmt


async def _run_one(
    scenario: Scenario, fmt: str, root: Path, tmp: Path, index: int
) -> dict:
    sandbox = Sandbox(tmp / f'run-{index}')
    if scenario.setup is not None:
        scenario.setup(sandbox)
    env = {
        'PYTHONPATH': os.pathsep.join([str(root), str(sandbox.guard_dir)]),
        **scenario.env,
    }
    result = await runner.arun(
        _argv(scenario, fmt),
        sandbox=sandbox,
        replies=scenario.replies or (lambda call: Reply({})),
        env=env,
        command=[sys.executable, '-m', 'awscli'],
        timeout=TIMEOUT,
        case_id=f'surface-golden/{scenario.id}/{fmt}',
    )
    problems = []
    awscli_file = os.path.realpath(result.awscli_file or '')
    if not awscli_file.startswith(os.path.realpath(root) + os.sep):
        problems.append(f'awscli imported from {result.awscli_file}')
    if result.timed_out:
        problems.append('timed out')
    if result.blocked_connects or result.outside_writes:
        problems.append('network or outside write blocked')
    if 'Traceback (most recent call last)' in result.stderr:
        problems.append('traceback')
    return {
        'rc': result.rc,
        'stdout': result.stdout.replace(str(sandbox.root), '<sandbox>'),
        'problems': problems,
    }


def _record(scenario: Scenario, fmt: str, raw: dict, vocab: set) -> dict:
    keys, lines = structure(raw['stdout'], _parser(scenario, fmt), vocab)
    return {
        'rc': raw['rc'],
        'source': scenario.source,
        'keys': keys,
        'lines': lines,
        'problems': raw['problems'],
    }


async def _collect(root: Path, runs: list[tuple[Scenario, str]]) -> dict:
    semaphore = asyncio.Semaphore(CONCURRENCY)
    with tempfile.TemporaryDirectory(prefix='surface-golden-') as tmp:

        async def one(index, scenario, fmt):
            async with semaphore:
                return await _run_one(scenario, fmt, root, Path(tmp), index)

        raws = await asyncio.gather(
            *(one(i, s, fmt) for i, (s, fmt) in enumerate(runs))
        )
    by_run = dict(zip(((s.id, fmt) for s, fmt in runs), raws))
    out = {}
    for scenario, fmt in runs:
        vocab = set(scenario.vocab)
        json_run = by_run.get((scenario.id, 'json'))
        if json_run is not None and fmt != 'json':
            # Table headers and text labels are the JSON keys.
            json_keys, _ = structure(json_run['stdout'], 'json', set())
            vocab |= vocabulary(json_keys)
        out[f'{scenario.id} {fmt}'] = _record(
            scenario, fmt, by_run[(scenario.id, fmt)], vocab
        )
    return out


def collect(
    root: Path, scenarios: Iterable[Scenario] = SCENARIOS
) -> dict[str, dict]:
    """``{'<scenario id> <format>': record}`` for the CLI under ``root``."""
    return asyncio.run(_collect(Path(root), scenario_runs(scenarios)))
