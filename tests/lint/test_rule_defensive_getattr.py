# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'no-defensive-getattr-on-parsed-args'
PATH = 'awscli/customizations/amplifygen3/app/create.py'

# The PR 11015 hunk, in CreateCommand._create.
PR_11015 = '''\
class CreateCommand(BasicCommand):
    NAME = 'create'
    ARG_TABLE = [
        {'name': 'tag', 'action': 'append'},
        {'name': 'git-owner'},
        {'name': 'git-branch'},
        {'name': 'role-permissions-mode'},
    ]

    def _create(self, parsed_args, parsed_globals):
        permission_mode = normalize_role_permissions_mode(
            parsed_args.role_permissions_mode
        )
        # getattr, as for --git-owner below: older callers build
        # parsed_args without the attribute.
        tags = getattr(parsed_args, 'tag', None)
        owner = getattr(parsed_args, 'git_owner', None)
        branch = getattr(parsed_args, 'git_branch', None)
'''


def test_flags_the_pr_11015_code():
    vs = check_snippet(RULE, PATH, PR_11015, dedent=False)
    assert lines_of(vs) == [16, 17, 18]
    assert vs[0].message == (
        "getattr(parsed_args, 'tag', ...) on an ARG_TABLE argument of "
        'CreateCommand'
    )
    assert vs[0].fix == 'use parsed_args.tag'


def test_dest_and_nested_functions():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        class C(BasicCommand):
            ARG_TABLE = [{'name': 'no-wait', 'dest': 'skip_wait'}]

            def _run_main(self, args, parsed_globals):
                def inner():
                    return getattr(args, 'skip_wait')
                return getattr(args, 'no_wait', False)
        ''',
    )
    assert lines_of(vs) == [6]


def test_good():
    src = '''\
        def add_page_size(parsed_args):
            # A shared helper sees namespaces of many commands.
            return getattr(parsed_args, 'page_size', None)


        class C(BasicCommand):
            ARG_TABLE = [{'name': 'tag'}]

            def _run_main(self, parsed_args, parsed_globals):
                region = getattr(parsed_globals, 'region', None)
                other = getattr(parsed_args, 'not_in_table', None)
                tag = parsed_args.tag
                obj = getattr(self, 'tag', None)


        class D(BasicCommand):
            ARG_TABLE = BASE_ARGS + [{'name': 'tag'}]

            def _run_main(self, parsed_args, parsed_globals):
                return getattr(parsed_args, 'tag', None)


        class Base(BasicCommand):
            ARG_TABLE = [{'name': 'tag'}]

            def _run_main(self, parsed_args, parsed_globals):
                # Sub's table may not have it.
                return getattr(parsed_args, 'tag', None)


        class Sub(Base):
            ARG_TABLE = [{'name': 'other'}]
        '''
    assert check_snippet(RULE, PATH, src) == []


def test_diff_only():
    vs = check_snippet(
        RULE,
        PATH,
        PR_11015,
        mode='diff',
        status='M',
        added_lines={16},
        dedent=False,
    )
    assert lines_of(vs) == [16]
