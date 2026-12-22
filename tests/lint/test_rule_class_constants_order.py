# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'class-constants-before-methods'
PATH = 'awscli/customizations/foo/command.py'


def test_pr_11015_constant_after_use():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        class DeployCommand(BasicCommand):
            NAME = 'deploy'

            def _build_arg_table(self):
                return build_tag_argument(note=self._TAG_HELP_NOTE)

            _TAG_HELP_NOTE = (
                'Tags ...'
            )
            _LIMIT: int = 5
        ''',
    )
    assert lines_of(vs) == [7, 10]
    assert '_TAG_HELP_NOTE' in vs[0].message


def test_good_constants_first_and_dispatch_tables():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import enum

        class Cmd:
            NAME = 'x'
            _HELP = 'help'

            def _a(self):
                pass

            class Inner:
                pass

            _DISPATCH = {'a': _a}
            _BY_SELF = (lambda self: self._a)
            _NESTED = Inner
            not_constant = 1

            if TYPE_CHECKING:
                TYPE_ONLY = 1

        class Color(enum.Enum):
            def label(self):
                return self.name
            RED = 1
        ''',
    )
    assert vs == []


def test_module_level_constants_are_not_checked():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        def f():
            pass

        LATE = 1
        ''',
    )
    assert vs == []


def test_diff_only_added_lines():
    src = '''\
    class C:
        def m(self):
            pass
        OLD = 1
        NEW = 2
    '''
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={5}
    )
    assert lines_of(vs) == [5]


def test_suppression():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        class C:
            def m(self):
                pass
            LATE = 1  # lint: allow class-constants-before-methods -- grouped
        ''',
    )
    assert vs == []
