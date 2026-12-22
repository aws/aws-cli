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
"""Simulated changes to a real generated surface, through the line format,
the classifier and the ``compare.py`` command line.

The base is the surface of this tree, generated for a few top-level
commands (``small_surface``); the "head" side is a mutated copy of its
lines, so the tree itself is never edited.  The end-to-end simulation on
an edited checkout is described in tests/surface/README.md.
"""

import copy
import json
import re
import subprocess
import sys

import pytest

from tests.adversarial.harness import REPO_ROOT
from tests.surface import report, surface

COMPARE = REPO_ROOT / 'scripts' / 'surface' / 'compare.py'


def mutate(files, rel, *, drop=None, add=(), sub=None):
    new = copy.deepcopy(dict(files))
    lines = new.get(rel, [])
    if drop is not None:
        pattern = re.compile(drop)
        kept = [line for line in lines if not pattern.search(line)]
        assert len(kept) < len(lines), f'{drop!r} matched nothing in {rel}'
        lines = kept
    if sub is not None:
        pattern, replacement = sub
        changed = [re.sub(pattern, replacement, line) for line in lines]
        assert changed != lines, f'{pattern!r} matched nothing in {rel}'
        lines = changed
    new[rel] = surface.sorted_lines([*lines, *add])
    return new


def compare(old, new):
    return report.compare_files(old, new, acks=[])


def found(result):
    return {(f.severity, f.rule, f.source, f.path) for f in result.findings}


def test_round_trip(small_surface):
    """Every generated line parses and renders back identically."""
    for rel, lines in small_surface.items():
        assert lines == surface.sorted_lines(lines), rel
        for line in lines:
            if rel.startswith('model/_shapes/'):
                name, shape = surface.parse_shape(line)
                again = (
                    surface.render_operation(name[1:], shape)
                    if name.startswith('@')
                    else surface.render_shape(name, shape)
                )
            elif line.startswith('A '):
                path, rest = line[2:].split(' :: ', 1)
                source = 'model' if rel.startswith('model/') else 'x'
                again = f'A {path} :: ' + surface.render_arg(
                    surface.parse_arg(rest, source)
                )
            else:
                continue
            assert again == line, rel
    records = surface.parse_files(small_surface)
    assert records.goldens and records.outputs
    for key, golden in records.goldens.items():
        top = key.split(' ', 1)[0].split('#', 1)[0]
        rendered = surface.render_golden(key, golden)
        assert set(rendered) <= set(small_surface[f'golden/{top}.golden'])


def test_unchanged_surface_is_clean(small_surface):
    result = compare(small_surface, copy.deepcopy(small_surface))
    assert result.findings == [] and result.changed_files == []
    assert result.exit_code == 0


def test_the_four_reference_changes(small_surface):
    """Remove a customization argument, change an exit-code constant,
    remove a model output member, change an error message: exactly the
    first three are BREAKING, the message is INFO."""
    new = mutate(
        small_surface,
        'custom/s3.surface',
        drop=r'^A s3 presign :: expires-in ',
    )
    new = mutate(
        new,
        surface.GLOBAL_FILE,
        sub=(r'^(R awscli\.constants\.CLIENT_ERROR_RC :: )254$', r'\g<1>249'),
    )
    new = mutate(
        new,
        'model/_outputs/sts.outputs',
        drop=r'^O sts assume-role :: SourceIdentity ',
    )
    new = mutate(
        new,
        surface.GLOBAL_FILE,
        sub=(r'Found invalid choice', 'Invalid choice:'),
    )
    result = compare(small_surface, new)
    breaking = {
        (f.rule, f.source, f.path)
        for f in result.findings
        if f.severity == 'BREAKING'
    }
    assert breaking == {
        ('arg-removed', 'customization', 's3 presign --expires-in'),
        ('exit-code-changed', 'cli-core', 'awscli.constants.CLIENT_ERROR_RC'),
        (
            'output-member-removed',
            'model',
            'sts assume-role => SourceIdentity',
        ),
    }
    info = {f.rule for f in result.findings if f.severity == 'INFO'}
    assert info == {'message-template-added', 'message-template-removed'}
    assert result.exit_code == 1


def test_model_input_member_removal_is_breaking(small_surface):
    new = mutate(
        small_surface,
        'model/ec2.surface',
        drop=r'^A ec2 describe-instances :: (no-)?include-managed-resources ',
    )
    new = mutate(
        new,
        'model/_shapes/ec2.shapes',
        sub=(
            r'^(DescribeInstancesRequest :: .*) '
            r'IncludeManagedResources:boolean',
            r'\1',
        ),
    )
    assert {
        (
            'BREAKING',
            'arg-removed',
            'model',
            'ec2 describe-instances --include-managed-resources',
        ),
        (
            'BREAKING',
            'input-member-removed',
            'model',
            'ec2#DescribeInstancesRequest.IncludeManagedResources',
        ),
    } <= found(compare(small_surface, new))


def test_arg_dropped_by_customization(small_surface):
    """The model still has the member, the CLI no longer exposes it."""
    new = mutate(
        small_surface,
        'model/ec2.surface',
        drop=r'^A ec2 describe-instances :: instance-ids ',
    )
    assert (
        'BREAKING',
        'arg-removed',
        'customization',
        'ec2 describe-instances --instance-ids',
    ) in found(compare(small_surface, new))


def test_choice_removal_and_output_format_removal(small_surface):
    new = mutate(
        small_surface,
        'custom/s3.surface',
        sub=(r'^(A s3 cp :: acl .*)"public-read",', r'\1'),
    )
    new = mutate(new, surface.GLOBAL_FILE, sub=(r',"yaml-stream"', ''))
    result = found(compare(small_surface, new))
    assert ('BREAKING', 'choice-removed', 'customization', 's3 cp --acl') in (
        result
    )
    assert ('BREAKING', 'choice-removed', 'cli.json', 'aws --output') in result


def test_additions_are_not_breaking(small_surface):
    new = mutate(
        small_surface,
        'custom/s3.surface',
        add=['A s3 presign :: brand-new-flag string -'],
    )
    new = mutate(
        new,
        'model/_outputs/sts.outputs',
        add=['O sts assume-role :: BrandNewMember string'],
    )
    new = mutate(new, surface.GLOBAL_FILE, add=['E AWS_BRAND_NEW :: ["m"]'])
    result = compare(small_surface, new)
    assert {f.severity for f in result.findings} == {'ADDITIVE'}
    assert result.exit_code == 0


def test_golden_output_changes(small_surface):
    rel = 'golden/s3.golden'
    new = mutate(
        small_surface,
        rel,
        sub=(
            r'^(U s3 ls#objects default :: line <date> <time>) <num> <v>$',
            r'\1 <v>',
        ),
    )
    new = mutate(
        new,
        rel,
        sub=(r'^(U s3 ls#no-such-bucket default :: rc) 254$', r'\1 255'),
    )
    new = mutate(
        new,
        'golden/sts.golden',
        drop=r'^U sts get-caller-identity#formats json :: key UserId ',
    )
    assert {
        (
            'BREAKING',
            'golden-column-removed',
            'customization',
            's3 ls#objects default',
        ),
        (
            'BREAKING',
            'golden-exit-code-changed',
            'customization',
            's3 ls#no-such-bucket default',
        ),
        (
            'BREAKING',
            'golden-key-removed',
            'cli-core',
            'sts get-caller-identity#formats json => UserId',
        ),
    } <= found(compare(small_surface, new))


def test_env_var_and_config_source_removal(small_surface):
    new = mutate(
        small_surface, surface.GLOBAL_FILE, drop=r'^E AWS_CLI_FILE_ENCODING '
    )
    new = mutate(
        new,
        surface.GLOBAL_FILE,
        sub=(r'^(V region :: .*),\["env","AWS_DEFAULT_REGION"\]', r'\1'),
    )
    result = found(compare(small_surface, new))
    assert (
        'BREAKING',
        'env-var-removed',
        'configprovider',
        'AWS_CLI_FILE_ENCODING',
    ) in result
    assert (
        'BREAKING',
        'config-source-removed',
        'configprovider',
        'region',
    ) in result


# -- files and the command line ---------------------------------------------
def _cli(*args):
    return subprocess.run(
        [sys.executable, str(COMPARE), *map(str, args)],
        capture_output=True,
        text=True,
    )


@pytest.fixture
def written(small_surface, tmp_path):
    base = tmp_path / 'base'
    head = tmp_path / 'head'
    surface.write_surface(small_surface, base)
    new = mutate(
        small_surface,
        'custom/s3.surface',
        drop=r'^A s3 presign :: expires-in ',
    )
    new = mutate(new, surface.GLOBAL_FILE, sub=('Found invalid', 'Bad'))
    surface.write_surface(new, head)
    return base, head


def test_written_surface_is_deterministic(small_surface, tmp_path):
    one, two = tmp_path / 'one', tmp_path / 'two'
    surface.write_surface(small_surface, one)
    surface.write_surface(small_surface, two)
    files = sorted(p.relative_to(one) for p in one.rglob('*') if p.is_file())
    assert files == sorted(
        p.relative_to(two) for p in two.rglob('*') if p.is_file()
    )
    for rel in files:
        assert (one / rel).read_bytes() == (two / rel).read_bytes()
    assert surface.read_surface(one) == small_surface


def test_compare_cli_exit_codes_and_formats(written, tmp_path):
    base, head = written
    no_acks = tmp_path / 'no-acks.txt'
    same = _cli(base, base)
    assert same.returncode == 0, same.stderr
    assert 'no unacknowledged breaking change' in same.stdout
    broken = _cli(base, head, '--format', 'json', '--acks', no_acks)
    assert broken.returncode == 1, broken.stderr
    data = json.loads(broken.stdout)
    rules = {(f['severity'], f['rule']) for f in data['findings']}
    assert ('BREAKING', 'arg-removed') in rules
    assert ('INFO', 'message-template-removed') in rules
    assert data['exit_code'] == 1 and data['blocking'] == 1
    summary = tmp_path / 'summary.md'
    text = _cli(base, head, '--summary', summary, '--acks', no_acks)
    assert text.returncode == 1
    assert 'arg-removed | s3 presign --expires-in |' in text.stdout
    markdown = summary.read_text()
    assert markdown.startswith('## API surface check')
    assert '1 unacknowledged breaking change' in markdown


def test_compare_cli_acknowledged_break_passes(written, tmp_path):
    base, head = written
    acks = tmp_path / 'acks.txt'
    acks.write_text('arg-removed | s3 presign --* | #1 intended\n')
    result = _cli(base, head, '--acks', acks)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '[acknowledged]' in result.stdout


def test_compare_cli_usage_errors(tmp_path):
    assert _cli(tmp_path).returncode == 2
    assert _cli(tmp_path / 'a', tmp_path / 'b').returncode == 2
    bad = tmp_path / 'bad'
    bad.mkdir()
    (bad / surface.META_FILE).write_text('{"schema": 1}')
    (bad / surface.GLOBAL_FILE).write_text('')
    assert _cli(bad, bad).returncode == 2
