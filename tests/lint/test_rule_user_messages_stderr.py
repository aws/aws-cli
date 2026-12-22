# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.engine import load_rules
from lint.testing import check_snippet, lines_of

RULE = 'user-messages-via-uni-print-and-stderr'
PATH = 'awscli/customizations/agenttoolkit/remove_skill.py'


def test_pr_10921_and_9924_warnings_on_stdout():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import sys

        def remove(skill, profile_name):
            uni_print(
                f'Warning: {skill.name} is also removed for other agents\\n'
            )
            uni_print(f'\\nWarning: Profile {profile_name!r} exists', sys.stdout)
            print('Error: bad input')
            print('error: x', file=sys.stdout)
            sys.stdout.write('warning: y\\n')
            self._stdout.write('Error' + ' z')
        ''',
    )
    assert lines_of(vs) == [4, 7, 8, 9, 10, 11]
    assert vs[0].message.startswith('warning message written to stdout')


def test_good_forms():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import sys

        def remove(skill, stream):
            uni_print('warning: skill not found\\n', sys.stderr)
            uni_print('Warning: x', out_file=self._stderr)
            uni_print('Warning: x', stream)
            print('Error: x', file=sys.stderr)
            print('Removed skill', skill)
            uni_print('Warnings are listed below')
            uni_print(f'{skill.name}: error count 0')
            self._stream.write('Warning: injected stream\\n')
        ''',
    )
    assert vs == []


def test_wizard_is_out_of_scope_and_diff_only():
    rule = load_rules()[RULE]()
    assert not rule.applies_to('awscli/customizations/wizard/ui/section.py')
    src = "print('Warning: a')\nprint('Warning: b')\n"
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={2}
    )
    assert lines_of(vs) == [2]
