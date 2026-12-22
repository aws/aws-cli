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
"""Generate the public API surface of a source tree into a directory.

    python scripts/surface/generate.py --out /tmp/surface-head
    python scripts/surface/generate.py --out /tmp/surface-base \\
        --source-root /path/to/base/checkout
    python scripts/surface/generate.py --out /tmp/s --only s3,sts

The output is sorted, line-oriented and sharded (see
tests/surface/README.md); two runs on the same tree are byte-identical.
Compare two outputs with scripts/surface/compare.py.

``--source-root`` extracts another checkout (its ``awscli`` is put first
on PYTHONPATH and every subprocess checks it was imported from there);
the tool code, harness and Python environment are this checkout's.  Runs
hermetically: no network, no credentials, no writes outside temporary
sandboxes.  Results are cached in .pytest_cache/surface/ by tree (content
hash of the working tree, or the git tree id of a clean checkout).
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.surface import surface  # noqa: E402


def generate(
    out: Path,
    source_root: Path | None = None,
    *,
    only: list[str] | None = None,
    strict: bool = True,
    goldens: bool = True,
    rebuild: bool = False,
    tree: str | None = None,
) -> dict:
    """Write the surface of ``source_root`` to ``out``; returns timings."""
    timings: dict = {}
    started = time.monotonic()
    if not goldens:
        files = surface.extract(
            source_root,
            only=only,
            strict=strict,
            with_goldens=False,
            timings=timings,
        )
    else:
        files = surface.load(
            source_root,
            rebuild=rebuild,
            strict=strict,
            timings=timings,
            tree=tree,
            only=only,
        )
    size = surface.write_surface(
        files,
        out,
        meta={'only': only or None, 'goldens': goldens},
    )
    timings['total'] = round(time.monotonic() - started, 1)
    timings['files'] = len(files)
    timings['lines'] = sum(len(lines) for lines in files.values())
    timings['bytes'] = size
    return timings


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split('\n')[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split('\n', 1)[1],
    )
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument(
        '--source-root',
        type=Path,
        help='checkout to extract (default: this working tree)',
    )
    parser.add_argument('--only', help='comma-separated top-level commands')
    parser.add_argument(
        '--no-strict',
        action='store_true',
        help='record extraction errors instead of failing',
    )
    parser.add_argument(
        '--no-goldens',
        action='store_true',
        help='skip the golden output scenarios (not cached)',
    )
    parser.add_argument(
        '--rebuild', action='store_true', help='ignore the cache'
    )
    args = parser.parse_args(argv)
    only = [n for n in (args.only or '').split(',') if n] or None
    source_root = args.source_root.resolve() if args.source_root else None
    try:
        timings = generate(
            args.out,
            source_root,
            only=only,
            strict=not args.no_strict,
            goldens=not args.no_goldens,
            rebuild=args.rebuild,
        )
    except surface.SurfaceError as error:
        print(f'surface generation failed: {error}', file=sys.stderr)
        return 2
    print(
        f'wrote {timings["files"]} files, {timings["lines"]:,} records, '
        f'{timings["bytes"]:,} bytes to {args.out} '
        f'in {timings["total"]}s {timings}',
        file=sys.stderr,
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
