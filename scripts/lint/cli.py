# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Command line interface; ``scripts/lint/run.py`` is a thin wrapper."""

import argparse
import json
import os
import sys

from lint import diffscope
from lint.engine import Engine, UsageError, load_rules, select_rules

EXIT_OK = 0
EXIT_VIOLATIONS = 1
EXIT_USAGE = 2


def build_parser():
    parser = argparse.ArgumentParser(
        prog='scripts/lint/run.py',
        description=(
            'Deterministic repo lint. Default: check what the working tree '
            f'changes relative to merge-base({diffscope.DEFAULT_BASE}, '
            'HEAD), including untracked files.'
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        '--all',
        action='store_true',
        help='check every tracked and untracked file, ignoring the diff',
    )
    mode.add_argument(
        '--diff',
        metavar='BASE',
        default=None,
        help=f'base ref (default {diffscope.DEFAULT_BASE}); the change set '
        'is the working tree vs merge-base(BASE, HEAD)',
    )
    parser.add_argument(
        '--rule',
        action='append',
        default=[],
        metavar='ID',
        help='run only this rule (repeatable)',
    )
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    parser.add_argument(
        '--list', action='store_true', help='list rules and exit'
    )
    parser.add_argument(
        '--no-untracked',
        action='store_true',
        help='ignore untracked files',
    )
    parser.add_argument(
        '--repo',
        default=None,
        help='repository root (default: the repo containing this script)',
    )
    parser.add_argument(
        'paths',
        nargs='*',
        help='only report on these files/directories/globs',
    )
    return parser


def _default_repo():
    here = os.path.dirname(os.path.abspath(__file__))
    return diffscope.repo_root(here)


def _list(rules, fmt, out):
    if fmt == 'json':
        json.dump(
            [rules[k].describe() for k in sorted(rules)],
            out,
            indent=2,
            sort_keys=True,
        )
        out.write('\n')
        return
    for rule_id in sorted(rules):
        cls = rules[rule_id]
        scope = 'diff-only' if cls.diff_only else 'always'
        if cls.diff_only:
            scope += f'/{cls.diff_scope}'
        prs = ', '.join(f'#{n}' for n in cls.evidence_prs) or '-'
        out.write(f'{rule_id} [{cls.kind}, {scope}] {cls.title}\n')
        out.write(f'    scope: {", ".join(cls.scope)}\n')
        out.write(f'    evidence: {prs}\n')


def main(argv=None, out=None, err=None):
    out = out or sys.stdout
    err = err or sys.stderr
    args = build_parser().parse_args(argv)
    all_rules = load_rules()
    if args.list:
        _list(all_rules, args.format, out)
        return EXIT_OK
    try:
        rules = select_rules(all_rules, args.rule)
        root = args.repo or _default_repo()
        engine = Engine(
            root,
            rules,
            mode='all' if args.all else 'diff',
            base_ref=args.diff or diffscope.DEFAULT_BASE,
            include_untracked=not args.no_untracked,
            paths=[p.replace(os.sep, '/') for p in args.paths],
        )
        result = engine.run()
    except (UsageError, diffscope.GitError) as e:
        err.write(f'lint: error: {e}\n')
        return EXIT_USAGE
    if args.format == 'json':
        json.dump(
            {
                'mode': result.mode,
                'base': result.base,
                'files_checked': result.files_checked,
                'rules': result.rules,
                'summary': result.summary(),
                'violations': [v.as_dict() for v in result.violations],
            },
            out,
            indent=2,
            sort_keys=True,
        )
        out.write('\n')
    else:
        for v in result.violations:
            out.write(v.format_text() + '\n')
        summary = result.summary()
        where = (
            'whole tree'
            if result.mode == 'all'
            else f'changes since {result.base[:12]}'
        )
        if summary:
            parts = ', '.join(f'{k}={n}' for k, n in summary.items())
            err.write(
                f'lint: {len(result.violations)} violation(s) in {where} '
                f'({result.files_checked} files checked): {parts}\n'
            )
        else:
            err.write(
                f'lint: clean ({where}, {result.files_checked} files '
                'checked)\n'
            )
    return EXIT_VIOLATIONS if result.errors else EXIT_OK
