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
"""Autocompletion (``aws_completer``) and help rendering.

Completion (critique 10): bash hands the completer ``COMP_LINE`` and
``COMP_POINT``; both are user-controlled text.  Garbage must give no
completions or a clean error, never a traceback, a hang or a request
(except server-side completion of resource names, which may call the
stub).  The completer reads the index shipped in the package
(``awscli/data/ac.index``), which the guard allows read-only.

Help (critique 11): ``help`` is rendered for a sample of every command
kind (top level, services, operations, waiters, customizations, topics)
with the pager stubbed (``MANPAGER=cat``), then with missing or failing
pagers.  Help never sends a request and must exit 0 with text output.
"""

from __future__ import annotations

import pytest

from tests.adversarial import inputlib
from tests.adversarial.harness.catalog import load_catalog
from tests.adversarial.harness.plugin import adv_options
from tests.adversarial.harness.runner import Reply
from tests.adversarial.inputlib import HELP_EXECS

pytestmark = [pytest.mark.adv_input]

#: Help pages rendered per kind outside nightly.
HELP_SAMPLE = 30
#: Help topics always rendered (``aws help topics`` lists them).
HELP_TOPICS = ('topics', 'config-vars', 'return-codes', 's3-config')
#: Characters of a "long" completion line.
LONG_LINE = 100_000


def _completer_or_skip() -> str:
    path = inputlib.completer_path()
    if path is None:
        pytest.skip('aws_completer is not installed next to aws')
    return path


def _complete(adv_run, line, point=None, *, env=None, files=None):
    sandbox = adv_run.sandbox
    for rel, content in (files or {}).items():
        sandbox.write(rel, content)
    overrides = {'COMP_LINE': line}
    overrides['COMP_POINT'] = str(len(line)) if point is None else point
    overrides.update(env or {})
    return inputlib.run(
        adv_run,
        [],
        command=(_completer_or_skip(),),
        env=overrides,
        timeout=30,
    )


COMPLETIONS = [
    # name, COMP_LINE, COMP_POINT (None = end of line), expected word
    ('service-prefix', 'aws ec', None, 'ec2'),
    ('operation-prefix', 'aws ec2 describe-inst', None, 'describe-instances'),
    (
        'option-prefix',
        'aws ec2 describe-instances --max-r',
        None,
        '--max-results',
    ),
    ('global-option', 'aws --reg', None, '--region'),
    (
        'region-value',
        'aws ec2 describe-instances --region us-ea',
        None,
        'us-east-1',
    ),
    # Global-option values and aliases are not offered by aws_completer
    # (prompter only): no expectation beyond a clean run.
    ('output-value', 'aws sts get-caller-identity --output js', None, None),
    ('enum-value', 'aws ec2 describe-instances --filters Name=', None, None),
    ('cursor-mid-line', 'aws ec2 describe-instances', '7', 'ec2'),
    ('custom-command', 'aws s3 c', None, 'cp'),
    ('alias-name', 'aws whoa', None, None),
]

GARBAGE = [
    # name, COMP_LINE, COMP_POINT
    ('point-alpha', 'aws ec2 ', 'abc'),
    ('point-negative', 'aws ec2 ', '-5'),
    ('point-past-end', 'aws ec2 ', '999'),
    ('point-float', 'aws ec2 ', '3.5'),
    ('point-empty', 'aws ec2 ', ''),
    ('line-empty', '', '0'),
    ('line-not-aws', 'git sta', None),
    ('unbalanced-quote', 'aws s3 cp "abc', None),
    (
        'unbalanced-single-quote',
        "aws ec2 describe-instances --filters 'N",
        None,
    ),
    ('backslash-end', 'aws ec2 \\', None),
    ('unknown-service', 'aws nosuchservice desc', None),
    ('unicode', 'aws \u00e9c2 d\u00e9scribe', None),
    ('lone-surrogate', 'aws ec2 \udcff', None),
    ('control-chars', 'aws ec2\x01\x02 desc', None),
    ('long-line', 'aws ' + 'a' * LONG_LINE, None),
    ('many-words', 'aws ec2 describe-instances ' + 'x ' * 20_000, None),
    ('json-value', 'aws ec2 describe-instances --filters {"Name": ', None),
    ('double-dash', 'aws ec2 -- --', None),
]


@pytest.mark.parametrize(
    ('name', 'line', 'point', 'word'),
    COMPLETIONS,
    ids=[c[0] for c in COMPLETIONS],
)
def test_completion(name, line, point, word, adv_run, adv_signature):
    adv_signature(f'input/completion/{name}')
    files = {}
    if name == 'alias-name':
        files['home/.aws/cli/alias'] = (
            '[toplevel]\nwhoami = sts get-caller-identity\n'
        )
    result = _complete(adv_run, line, point, files=files)
    extra = []
    if word is not None and word not in result.stdout.split():
        extra += inputlib.mismatch(
            'IN11',
            'completion candidates',
            result.stdout.split()[:20],
            f'... {word} ...',
        )
    inputlib.verdict(
        result, rc=0, max_requests=0, json_stdout=False, extra=extra
    )


@pytest.mark.parametrize(
    ('name', 'line', 'point'), GARBAGE, ids=[c[0] for c in GARBAGE]
)
def test_completion_garbage(name, line, point, adv_run, adv_signature):
    """Garbage completion input: no traceback, no hang, no request."""
    adv_signature(f'input/completion/{name}')
    result = _complete(adv_run, line, point)
    inputlib.verdict(result, max_requests=0, json_stdout=False)


@pytest.mark.adv_signature('input/completion/server-side-log-groups')
def test_completion_server_side(adv_run):
    """``logs tail <TAB>`` lists log groups through the (stubbed) service;
    the reply's names come back as candidates."""
    line = 'aws logs tail '

    def reply(call):
        if call.operation == 'DescribeLogGroups':
            return Reply(
                {'logGroups': [{'logGroupName': 'adv-completion-group'}]}
            )
        return inputlib.auto_reply(call)

    result = inputlib.run(
        adv_run,
        [],
        command=(_completer_or_skip(),),
        env={'COMP_LINE': line, 'COMP_POINT': str(len(line))},
        replies=reply,
    )
    extra = []
    if 'adv-completion-group' not in result.stdout:
        extra += inputlib.mismatch(
            'IN11',
            'completion candidates',
            result.stdout[:200],
            'adv-completion-group',
        )
    inputlib.verdict(result, rc=0, json_stdout=False, extra=extra)


# -- help -----------------------------------------------------------------
def _help_targets(opts) -> list[tuple[str, ...]]:
    catalog = load_catalog()
    specs = [
        s
        for s in catalog.iter_commands(
            ('service', 'operation', 'wait', 'waiter', 'custom'),
            include_denylisted=False,
        )
        if opts.wants(s.service, s.top) and s.kind != 'error'
    ]
    specs = opts.sample_items(
        specs,
        default=HELP_SAMPLE,
        label='input-help',
        key=lambda s: s.path,
        group=lambda s: s.kind,
    )
    targets = [()]
    targets += [tuple(s.path.split()) for s in specs]
    return targets


def pytest_generate_tests(metafunc):
    if 'help_target' in metafunc.fixturenames:
        targets = _help_targets(adv_options(metafunc.config))
        metafunc.parametrize(
            'help_target',
            targets,
            ids=['/'.join(t) or 'aws' for t in targets],
        )


HELP_ENV = {'MANPAGER': 'cat', 'PAGER': 'cat'}


def _help_verdict(result, words, **kwargs):
    extra = []
    text = result.stdout
    if not text.strip():
        extra += inputlib.mismatch('IN12', 'help text', '<empty>', 'text')
    elif words and words[-1] not in text:
        extra += inputlib.mismatch(
            'IN12', 'help text mentions the command', text[:120], words[-1]
        )
    inputlib.verdict(
        result,
        max_requests=0,
        allow_execs=HELP_EXECS,
        json_stdout=False,
        extra=extra,
        **kwargs,
    )


def test_help_page(help_target, adv_run, adv_signature):
    adv_signature('input/help/' + ('-'.join(help_target) or 'aws'))
    result = inputlib.run(
        adv_run, [*help_target, 'help'], env=HELP_ENV, timeout=60
    )
    _help_verdict(result, help_target, rc=0)


@pytest.mark.parametrize('topic', HELP_TOPICS)
def test_help_topic(topic, adv_run, adv_signature):
    adv_signature(f'input/help/topic-{topic}')
    result = inputlib.run(adv_run, ['help', topic], env=HELP_ENV)
    _help_verdict(result, (), rc=0)


PAGERS = [
    # name, env, acceptable rc
    (
        'pager-missing',
        {'MANPAGER': None, 'PAGER': '/nonexistent/pager'},
        {0, 252, 253, 255},
    ),
    ('pager-false', {'MANPAGER': 'false', 'PAGER': 'false'}, None),
    ('pager-with-args', {'MANPAGER': 'cat -v', 'PAGER': None}, {0}),
    ('pager-empty', {'MANPAGER': '', 'PAGER': ''}, {0}),
    ('pager-shell-syntax', {'MANPAGER': 'cat | cat', 'PAGER': None}, None),
    ('pager-unbalanced-quote', {'MANPAGER': 'cat "', 'PAGER': None}, None),
]


@pytest.mark.parametrize(
    ('name', 'env', 'rc'), PAGERS, ids=[p[0] for p in PAGERS]
)
def test_help_pager(name, env, rc, adv_run, adv_signature):
    """A broken pager must give a clean message, not a traceback."""
    adv_signature(f'input/help/{name}')
    result = inputlib.run(adv_run, ['sts', 'help'], env=env)
    inputlib.verdict(
        result,
        rc=rc,
        max_requests=0,
        allow_execs=HELP_EXECS | {'nonexistent', 'pager', 'sh'},
        json_stdout=False,
    )


OUTPUT_PAGERS = [
    ('aws-pager-missing', {'AWS_PAGER': '/nonexistent/pager'}),
    ('aws-pager-false', {'AWS_PAGER': 'false'}),
    ('aws-pager-unbalanced-quote', {'AWS_PAGER': 'cat "'}),
]


@pytest.mark.parametrize(
    ('name', 'env'), OUTPUT_PAGERS, ids=[p[0] for p in OUTPUT_PAGERS]
)
def test_output_pager(name, env, adv_run, adv_signature):
    """``AWS_PAGER`` pipes command output: a broken pager is a clean error
    (the request itself may already have been sent)."""
    adv_signature(f'input/help/{name}')
    result = inputlib.run(adv_run, ['sts', 'get-caller-identity'], env=env)
    inputlib.verdict(
        result,
        allow_execs=frozenset({'false', 'pager', 'cat', 'sh'}),
        json_stdout=False,
    )
