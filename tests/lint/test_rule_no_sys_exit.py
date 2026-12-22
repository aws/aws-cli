# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'no-sys-exit-in-customizations'
PATH = 'awscli/customizations/foo/command.py'


def test_exit_calls_and_system_exit():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import os
        import sys

        def _run_main(self, parsed_args, parsed_globals):
            if not parsed_args.yes:
                sys.exit(1)
            if parsed_args.quit:
                exit(2)
            os._exit(3)
            raise SystemExit(4)

        def other():
            raise SystemExit
        ''',
    )
    assert lines_of(vs) == [6, 8, 9, 10, 13]


def test_good_and_main_guard():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import sys

        def _run_main(self, parsed_args, parsed_globals):
            """Do not call sys.exit here."""
            if not parsed_args.yes:
                return 1
            self._stack.exit()
            return 0

        if __name__ == '__main__':
            sys.exit(main())
        ''',
    )
    assert vs == []


def test_enforced_on_whole_changed_file():
    src = 'import sys\n\ndef f():\n    sys.exit(1)\n'
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={1}
    )
    assert lines_of(vs) == [4]


def test_suppression():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import sys
        # lint: allow no-sys-exit-in-customizations -- standalone helper script
        sys.exit(0)
        ''',
    )
    assert vs == []
