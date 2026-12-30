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
import os
import sys

from review_checks.engine import (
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
    return parser


def main(argv=None, cwd=None, rules=None):
    """Run the CLI.  ``rules`` (rule classes) replaces the registered
    rules, for tests."""
    args = build_parser().parse_args(argv)
    if rules is None:
        all_rules = load_rules()
    else:
        all_rules = {cls.id: cls for cls in rules}
    if args.list:
        for rule_id in sorted(all_rules):
            print(f'{rule_id}: {all_rules[rule_id].title}')
        return EXIT_OK
    cwd = cwd or os.getcwd()
    try:
        selected = select_rules(all_rules, args.rule)
        root = find_root(cwd)
        paths = to_repo_paths(root, cwd, args.paths) if args.paths else None
        violations = run(root, selected, set(all_rules), paths)
    except UsageError as e:
        print(f'review-checks: error: {e}', file=sys.stderr)
        return EXIT_USAGE
    for v in violations:
        print(v)
    if violations:
        files = len({v.path for v in violations})
        print(
            f'{len(violations)} violation(s) in {files} file(s)',
            file=sys.stderr,
        )
        return EXIT_VIOLATIONS
    print('All checks passed!', file=sys.stderr)
    return EXIT_OK
