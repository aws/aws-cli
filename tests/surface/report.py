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
"""Compare two generated surfaces and render the classification."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from tests.surface import classify as cls
from tests.surface.surface import parse_files

ACK_HINT = 'tests/surface/acknowledged_breaks.txt'


@dataclass
class Comparison:
    base: str
    head: str
    findings: list[cls.Finding] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    timings: dict = field(default_factory=dict)

    @property
    def blocking(self) -> list[cls.Finding]:
        return [f for f in self.findings if f.blocking]

    @property
    def exit_code(self) -> int:
        return 1 if self.blocking else 0


def changed_files(
    old: Mapping[str, list[str]], new: Mapping[str, list[str]]
) -> list[str]:
    return sorted(
        rel for rel in set(old) | set(new) if old.get(rel) != new.get(rel)
    )


def compare_files(
    old_files: Mapping[str, list[str]],
    new_files: Mapping[str, list[str]],
    *,
    acks: Iterable[cls.Ack] | None = None,
    base: str = 'base',
    head: str = 'head',
) -> Comparison:
    """Classify ``old_files`` -> ``new_files`` (relpath -> lines)."""
    result = Comparison(base, head)
    result.changed_files = changed_files(old_files, new_files)
    if not result.changed_files:
        return result
    old = parse_files(old_files)
    new = parse_files(new_files)
    findings = cls.classify(old, new)
    acks = cls.load_acks() if acks is None else acks
    result.findings = cls.acknowledge(findings, acks)
    return result


# -- formats ----------------------------------------------------------------
def _ack_example(finding: cls.Finding) -> str:
    return f'{finding.rule} | {finding.path} | #<PR> <why this is intended>'


def format_text(result: Comparison, limit: int = 200) -> str:
    out = [
        f'API surface {result.base} -> {result.head}: '
        f'{len(result.changed_files)} file(s) differ, '
        f'{len(result.findings)} finding(s)'
    ]
    if result.findings:
        out.append(cls.summarize(result.findings, limit=limit))
    if result.blocking:
        out += [
            '',
            f'{len(result.blocking)} unacknowledged BREAKING change(s). '
            'If intended, add a line per break to',
            f'  {ACK_HINT}',
            'for example:',
            f'  {_ack_example(result.blocking[0])}',
        ]
    else:
        out.append('no unacknowledged breaking change')
    return '\n'.join(out)


def _md_escape(text: str) -> str:
    return text.replace('|', '\\|').replace('`', "'").replace('\n', ' ')


def _md_rows(findings: list[cls.Finding], limit: int) -> list[str]:
    rows = [
        '| rule | source | path | detail |',
        '|---|---|---|---|',
    ]
    for f in findings[:limit]:
        ack = ' (acknowledged)' if f.acknowledged else ''
        rows.append(
            f'| `{f.rule}`{ack} | {f.source} | `{_md_escape(f.path)}` '
            f'| {_md_escape(f.detail[:200])} |'
        )
    if len(findings) > limit:
        rows.append(f'| ... | | {len(findings) - limit} more | |')
    return rows


def format_markdown(result: Comparison, limit: int = 300) -> str:
    """For ``$GITHUB_STEP_SUMMARY`` (kept well under its 1 MiB cap)."""
    blocking = result.blocking
    verdict = (
        f':x: **{len(blocking)} unacknowledged breaking change(s)**'
        if blocking
        else ':white_check_mark: **No unacknowledged breaking change**'
    )
    out = [
        '## API surface check',
        '',
        f'`{_md_escape(result.base)}` -> `{_md_escape(result.head)}`: '
        f'{len(result.changed_files)} surface file(s) differ.',
        '',
        verdict,
        '',
    ]
    table = cls.counts(result.findings)
    if result.findings:
        out += [
            '| severity | total | by source |',
            '|---|---|---|',
        ]
        for severity, per_source in table.items():
            total = sum(per_source.values())
            detail = ', '.join(f'{s} {n}' for s, n in per_source.items())
            out.append(f'| {severity} | {total} | {detail or "-"} |')
        out.append('')
    by_severity = {s: [] for s in cls.SEVERITIES}
    for finding in sorted(result.findings, key=cls.Finding.sort_key):
        by_severity[finding.severity].append(finding)
    if by_severity['BREAKING']:
        out += ['### BREAKING', ''] + _md_rows(by_severity['BREAKING'], limit)
        out.append('')
    if blocking:
        out += [
            f'To ship an intended break, add one line per break to '
            f'`{ACK_HINT}` in this pull request:',
            '',
            '```',
            *sorted({_ack_example(f) for f in blocking})[:20],
            '```',
            '',
        ]
    for severity in ('ADDITIVE', 'INFO'):
        if by_severity[severity]:
            out += [
                '<details>',
                f'<summary>{severity} ({len(by_severity[severity])})'
                '</summary>',
                '',
                *_md_rows(by_severity[severity], limit),
                '',
                '</details>',
                '',
            ]
    return '\n'.join(out)


def format_json(result: Comparison) -> str:
    return json.dumps(
        {
            'base': result.base,
            'head': result.head,
            'changed_files': result.changed_files,
            'counts': cls.counts(result.findings),
            'blocking': len(result.blocking),
            'exit_code': result.exit_code,
            'findings': [
                f.as_dict()
                for f in sorted(result.findings, key=cls.Finding.sort_key)
            ],
            'timings': result.timings,
        },
        indent=2,
        sort_keys=True,
    )


FORMATTERS = {
    'text': format_text,
    'markdown': format_markdown,
    'json': format_json,
}
