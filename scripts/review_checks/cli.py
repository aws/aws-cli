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
"""Command line interface; ``scripts/review-checks`` calls ``main``."""

import argparse
import dataclasses
import json
import os
import sys

from review_checks.engine import (
    META_RULES,
    UsageError,
    find_root,
    load_rules,
    run,
    select_rules,
    to_repo_paths,
)

EXIT_OK = 0
EXIT_VIOLATIONS = 1
EXIT_USAGE = 2

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def build_parser():
    parser = argparse.ArgumentParser(
        prog='review-checks',
        description=(
            'Check the repository against rules taken from code review. '
            'Exit status: 0 clean, 1 violations, 2 usage error.'
        ),
    )
    parser.add_argument(
        'paths',
        nargs='*',
        metavar='PATHS',
        help='only check files under these files or directories',
    )
    parser.add_argument(
        '--rule',
        action='append',
        default=[],
        metavar='ID',
        help='run only this rule (repeatable)',
    )
    parser.add_argument(
        '--list', action='store_true', help='list the rules and exit'
    )
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    return parser


def _write(stream, text):
    """Write ``text``, escaping what the stream cannot encode (such as
    an undecodable file name) instead of crashing."""
    encoding = getattr(stream, 'encoding', None)
    if encoding:
        text = text.encode(encoding, 'backslashreplace').decode(encoding)
    stream.write(text)


def _list_rules(all_rules, stdout):
    for rule_id in sorted(all_rules):
        cls = all_rules[rule_id]
        _write(stdout, f'{rule_id}: {cls.title}\n')
        for source in cls.source:
            _write(stdout, f'    source: {source}\n')


def main(argv=None, stdout=None, stderr=None, cwd=None, rules=None):
    """Run the CLI.  ``rules`` (rule classes) replaces the registered
    rules, for tests."""
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    args = build_parser().parse_args(argv)
    if rules is None:
        all_rules = load_rules()
    else:
        all_rules = {**META_RULES, **{cls.id: cls for cls in rules}}
    if args.list:
        _list_rules(all_rules, stdout)
        return EXIT_OK
    cwd = cwd or os.getcwd()
    try:
        selected = select_rules(all_rules, args.rule)
        root = find_root(cwd, _SCRIPTS_DIR)
        paths = to_repo_paths(root, cwd, args.paths) if args.paths else None
        result = run(root, selected, set(all_rules), paths)
    except UsageError as e:
        _write(stderr, f'review-checks: error: {e}\n')
        return EXIT_USAGE
    if args.format == 'json':
        json.dump(
            {
                'violations': [
                    dataclasses.asdict(v) for v in result.violations
                ],
                'files_checked': result.files_checked,
            },
            stdout,
            indent=2,
        )
        stdout.write('\n')
    else:
        for v in result.violations:
            _write(stdout, v.format_text() + '\n')
        if result.violations:
            files = len({v.path for v in result.violations})
            _write(
                stderr,
                f'{len(result.violations)} violation(s) in {files} file(s)\n',
            )
        else:
            _write(stderr, 'All checks passed!\n')
    return EXIT_VIOLATIONS if result.violations else EXIT_OK
