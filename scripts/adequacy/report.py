# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Render the adequacy report as text, markdown or JSON."""

import json
from dataclasses import asdict

from adequacy.classify import (
    BROKEN,
    FAIL_TO_PASS,
    HEAD_ONLY,
    NOT_COLLECTED,
    NOT_RUNNABLE,
    ORDER,
    PASS_TO_PASS,
    SKIPPED,
)

MEANING = {
    FAIL_TO_PASS: 'fails on base, passes on head: proves the change',
    PASS_TO_PASS: 'passes on base too: does not exercise the change',
    NOT_RUNNABLE: 'cannot run on base (tests new code): excluded',
    BROKEN: 'fails on head: fix the test or the code',
    SKIPPED: 'skipped on head: not evaluated',
    HEAD_ONLY: 'passes on head (base not run: no source change)',
    NOT_COLLECTED: 'no pytest item (e.g. a mixin method): not evaluated',
}


def _sorted(results):
    return sorted(
        results, key=lambda r: (ORDER.index(r.classification), r.nodeid)
    )


def _counts(results):
    counts = {}
    for r in results:
        counts[r.classification] = counts.get(r.classification, 0) + 1
    return counts


def to_json(ctx, results, verdict):
    return json.dumps(
        {
            'verdict': 'pass' if verdict.ok else 'fail',
            'summary': verdict.summary,
            'hints': list(verdict.hints),
            **ctx,
            'counts': _counts(results),
            'tests': [asdict(r) for r in _sorted(results)],
        },
        indent=2,
        sort_keys=True,
    )


def to_text(ctx, results, verdict):
    lines = [
        f'Test adequacy: {ctx["base_ref"]} (merge base {ctx["merge_base"][:12]})'
        f' -> {ctx["head_ref"]}',
        f'Shipped source changed: {len(ctx["source_paths"])} file(s); '
        f'changed test files: {len(ctx["test_paths"])}; '
        f'selected tests: {len(results)}',
    ]
    for run in ctx['runs']:
        lines.append(
            f'  {run["label"]} run: {run["selected"]} test(s) in '
            f'{run["duration"]:.1f}s, awscli from {run["awscli_file"]}'
        )
    for note in ctx['notes']:
        lines.append(f'  note: {note}')
    if results:
        lines.append('')
    for r in _sorted(results):
        status = f'base={r.base_status or "-"} head={r.head_status}'
        lines.append(f'{r.classification.upper():<15} {r.nodeid}')
        extra = f' [{r.reason}]' if r.reason else ''
        lines.append(f'{"":<15} {status}{extra}')
        if r.detail:
            lines.append(f'{"":<15} {r.detail}')
    lines.append('')
    lines.append(
        f'Verdict: {"PASS" if verdict.ok else "FAIL"} - ' f'{verdict.summary}'
    )
    for hint in verdict.hints:
        lines.append(f'  hint: {hint}')
    return '\n'.join(lines) + '\n'


def _md(text):
    return (text or '').replace('|', '\\|').replace('\n', ' ')


def to_markdown(ctx, results, verdict):
    icon = 'PASS' if verdict.ok else 'FAIL'
    lines = [
        f'## Test adequacy: {icon}',
        '',
        f'**{_md(verdict.summary)}**',
        '',
        f'Base `{ctx["base_ref"]}` (merge base `{ctx["merge_base"][:12]}`), '
        f'head `{ctx["head_ref"]}`. Shipped source files changed: '
        f'{len(ctx["source_paths"])}. Selected tests: {len(results)}.',
        '',
    ]
    for hint in verdict.hints:
        lines.append(f'- {_md(hint)}')
    if verdict.hints:
        lines.append('')
    for note in ctx['notes']:
        lines.append(f'- note: {_md(note)}')
    if results:
        counts = _counts(results)
        lines.append(
            ', '.join(f'{c}: {counts[c]}' for c in ORDER if counts.get(c))
        )
        lines.append('')
        lines.append('| result | test | base | head | why selected | detail |')
        lines.append('|---|---|---|---|---|---|')
        for r in _sorted(results):
            lines.append(
                f'| {r.classification} | `{_md(r.nodeid)}` | '
                f'{r.base_status or "-"} | {r.head_status} | '
                f'{_md(r.reason)} | {_md(r.detail)} |'
            )
        lines.append('')
        lines.append('<details><summary>Legend</summary>')
        lines.append('')
        for c in ORDER:
            lines.append(f'- `{c}`: {MEANING[c]}')
        lines.append('')
        lines.append('</details>')
    return '\n'.join(lines) + '\n'


RENDERERS = {'text': to_text, 'markdown': to_markdown, 'json': to_json}
