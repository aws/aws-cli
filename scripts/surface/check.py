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
import argparse
import difflib
import logging
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.surface import classify, surface  # noqa: E402

SNAPSHOT = 'tests/surface/awscli.api'
ACKS = 'tests/surface/acknowledged_breaks.txt'
MAX_DIFF_LINES = 200


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Check the CLI API surface snapshot.'
    )
    parser.add_argument(
        '--base', help='git ref whose snapshot to classify the change from'
    )
    parser.add_argument(
        '--summary', type=Path, help='append a markdown report to this file'
    )
    args = parser.parse_args(argv)
    lines = []
    status = _check(args.base, lines)
    text = '\n'.join(lines) + '\n'
    sys.stdout.write(text)
    if args.summary:
        with open(args.summary, 'a', encoding='utf-8') as f:
            f.write(f'## API surface check\n\n```\n{text}```\n')
    return status


def _check(base_ref, out):
    if base_ref is not None and (
        _git('rev-parse', '--verify', '--quiet', f'{base_ref}^{{commit}}')
        is None
    ):
        out.append(f'error: {base_ref} is not a commit')
        return 2
    # Keep the CLI's debug records off the terminal.
    logging.getLogger().addHandler(logging.NullHandler())
    head = surface.render(surface.build())
    committed = (REPO_ROOT / SNAPSHOT).read_text(encoding='ascii')
    if committed != head:
        diff = list(
            difflib.unified_diff(
                committed.splitlines(),
                head.splitlines(),
                f'a/{SNAPSHOT} (committed)',
                f'b/{SNAPSHOT} (generated)',
                lineterm='',
            )
        )
        out.append(
            f'{SNAPSHOT} is stale. Run python scripts/surface/generate.py '
            'and commit the result.'
        )
        out.extend(diff[:MAX_DIFF_LINES])
        if len(diff) > MAX_DIFF_LINES:
            out.append(f'... {len(diff) - MAX_DIFF_LINES} more diff lines')
        return 1
    out.append(f'{SNAPSHOT} is up to date.')
    if base_ref is None:
        return 0
    base = _git('show', f'{base_ref}:{SNAPSHOT}')
    if base is None:
        out.append(
            f'Notice: {base_ref} has no {SNAPSHOT}; nothing to compare.'
        )
        return 0
    findings = classify.compare(base, head)
    if findings is None:
        out.append(
            f'Notice: the {SNAPSHOT} format differs at {base_ref}; '
            'nothing to compare.'
        )
        return 0
    head_acks = (REPO_ROOT / ACKS).read_text(encoding='utf-8')
    try:
        patterns = classify.parse_acks(
            head_acks, _git('show', f'{base_ref}:{ACKS}') or ''
        )
    except ValueError as e:
        out.append(f'error: {e}')
        return 2
    return _report(findings, patterns, base_ref, out)


def _report(findings, patterns, base_ref, out):
    unacked = [
        f
        for f in findings
        if f.severity == classify.BREAKING
        and not classify.is_acked(f, patterns)
    ]
    counts = ', '.join(
        f'{sum(f.severity == s for f in findings)} {s}'
        for s in classify.SEVERITIES
    )
    out.append(
        f'Changes from {base_ref}: {counts}; '
        f'{len(unacked)} BREAKING not acknowledged.'
    )
    for severity in classify.SEVERITIES:
        group = [f for f in findings if f.severity == severity]
        if group:
            out += ['', severity]
        for f in group:
            values = [v for v in (f.old, f.new) if v is not None]
            out.append(f'  [{f.rule}] {f.key} :: {" -> ".join(values)}')
            if f in unacked:
                out.append(f'    to acknowledge: {classify.ack_line(f)}')
            elif severity == classify.BREAKING:
                out.append('    (acknowledged)')
    if unacked:
        out += [
            '',
            'If a break is intended, add its "to acknowledge" line to',
            f'{ACKS} with <reason> filled in.',
        ]
    return 1 if unacked else 0


def _git(*args):
    result = subprocess.run(
        ('git',) + args,
        cwd=REPO_ROOT,
        capture_output=True,
        encoding='utf-8',
    )
    return result.stdout if result.returncode == 0 else None


if __name__ == '__main__':
    sys.exit(main())
