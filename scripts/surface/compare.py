#!/usr/bin/env python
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
"""Compare two generated API surfaces and classify every change.

    python scripts/surface/compare.py BASE_DIR HEAD_DIR
    python scripts/surface/compare.py BASE_DIR HEAD_DIR --format markdown
    python scripts/surface/compare.py --base-ref origin/v2
    python scripts/surface/compare.py --base-ref origin/v2 HEAD_DIR

BASE_DIR and HEAD_DIR are outputs of scripts/surface/generate.py.
``--base-ref REF`` generates the base itself from ``git archive`` of
merge-base(REF, HEAD) (``--exact-ref``: REF itself), and the head from
the working tree unless HEAD_DIR is given.

Exit status: 0 when there is no unacknowledged BREAKING finding, 1 when
there is one, 2 on a usage or extraction error.  BREAKING means an input
(command, argument, choice, env var, config key, input form) or an
output (output member, printed key/column, paginator result key) was
removed, or an exit code changed; additions and message/help text
changes never are.  Acknowledge an intended break in
tests/surface/acknowledged_breaks.txt (``rule | path pattern | reason``).
"""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.surface import classify as cls  # noqa: E402
from tests.surface import report, surface  # noqa: E402


def _git(*args: str) -> str:
    return subprocess.run(
        ['git', '-C', str(REPO_ROOT), *args],
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


def archive(commit: str, dest: Path) -> Path:
    """``awscli/`` and ``bin/`` of ``commit`` extracted into ``dest``."""
    tree = subprocess.run(
        [
            'git',
            '-C',
            str(REPO_ROOT),
            'archive',
            '--format=tar',
            commit,
            'awscli',
            'bin',
        ],
        capture_output=True,
        check=True,
    ).stdout
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(tree)) as tar:
        if hasattr(tarfile, 'data_filter'):
            tar.extractall(dest, filter='data')
        else:  # pragma: no cover - Python < 3.12
            tar.extractall(dest)
    return dest


def surface_of_ref(ref: str, *, exact: bool, timings: dict) -> tuple:
    """(files, label) of merge-base(ref, HEAD), or of ``ref`` itself."""
    commit = _git('rev-parse', '--verify', f'{ref}^{{commit}}')
    if not exact:
        commit = _git('merge-base', commit, 'HEAD')
    tree = _git('rev-parse', f'{commit}^{{tree}}')
    label = (
        f'{ref} ({commit[:12]})'
        if exact
        else f'merge-base {ref} ({commit[:12]})'
    )
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='surface-base-') as tmp:
        root = Path(tmp) / 'tree'
        files = surface.load(
            prepare=lambda: archive(commit, root),
            tree=f'git-{tree}',
            strict=False,
            timings=timings.setdefault('base', {}),
        )
    timings['base']['total'] = round(time.monotonic() - started, 1)
    return files, label


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split('\n')[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split('\n', 1)[1],
    )
    parser.add_argument('dirs', nargs='*', type=Path, metavar='DIR')
    parser.add_argument('--base-ref', help='generate the base from this ref')
    parser.add_argument(
        '--exact-ref',
        action='store_true',
        help='with --base-ref: use REF itself, not merge-base(REF, HEAD)',
    )
    parser.add_argument(
        '--format', choices=sorted(report.FORMATTERS), default='text'
    )
    parser.add_argument(
        '--summary',
        type=Path,
        help='also append the markdown report to this file '
        '(e.g. $GITHUB_STEP_SUMMARY)',
    )
    parser.add_argument(
        '--json-out', type=Path, help='also write the JSON report here'
    )
    parser.add_argument(
        '--acks',
        type=Path,
        help='acknowledged breaks file (default: '
        'tests/surface/acknowledged_breaks.txt of this checkout)',
    )
    parser.add_argument(
        '--limit', type=int, default=200, help='findings listed per section'
    )
    args = parser.parse_args(argv)
    expected = 1 if args.base_ref else 2
    if len(args.dirs) not in (expected - 1, expected) or (
        not args.base_ref and len(args.dirs) != 2
    ):
        parser.error('give BASE_DIR HEAD_DIR, or --base-ref REF [HEAD_DIR]')
    timings: dict = {}
    try:
        acks = cls.load_acks(args.acks)
        if args.base_ref:
            old_files, base_label = surface_of_ref(
                args.base_ref, exact=args.exact_ref, timings=timings
            )
            if args.dirs:
                new_files = surface.read_surface(args.dirs[0])
                head_label = str(args.dirs[0])
            else:
                started = time.monotonic()
                head_timings = timings.setdefault('head', {})
                new_files = surface.load(timings=head_timings)
                head_timings['total'] = round(time.monotonic() - started, 1)
                head_label = 'working tree'
        else:
            old_files = surface.read_surface(args.dirs[0])
            new_files = surface.read_surface(args.dirs[1])
            base_label, head_label = map(str, args.dirs)
        started = time.monotonic()
        result = report.compare_files(
            old_files,
            new_files,
            acks=acks,
            base=base_label,
            head=head_label,
        )
        timings['compare'] = round(time.monotonic() - started, 1)
    except (surface.SurfaceError, cls.AckError) as error:
        print(f'surface compare failed: {error}', file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as error:
        print(
            f'git failed: {" ".join(error.cmd)}: {error.stderr}',
            file=sys.stderr,
        )
        return 2
    result.timings = timings
    formatter = report.FORMATTERS[args.format]
    kwargs = {} if args.format == 'json' else {'limit': args.limit}
    print(formatter(result, **kwargs))
    if args.summary:
        with open(args.summary, 'a', encoding='utf-8') as handle:
            handle.write(report.format_markdown(result, limit=args.limit))
            handle.write('\n')
    if args.json_out:
        args.json_out.write_text(report.format_json(result), 'utf-8')
    print(f'timings: {timings}', file=sys.stderr)
    return result.exit_code


if __name__ == '__main__':
    sys.exit(main())
