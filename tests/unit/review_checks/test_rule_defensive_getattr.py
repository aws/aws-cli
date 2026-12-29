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
import textwrap

from review_checks.testing import check_snippet

RULE = 'no-defensive-getattr-on-parsed-args'
PATH = 'awscli/customizations/amplifygen3/app/create.py'


def _check(text, path=PATH):
    return check_snippet(RULE, path, textwrap.dedent(text))


def _lines(violations):
    return [(v.rule_id, v.line) for v in violations]


# The PR 11015 hunk, in CreateCommand._create.
PR_11015 = '''\
class CreateCommand(BasicCommand):
    NAME = 'create'
    ARG_TABLE = [
        {'name': 'tag', 'action': 'append'},
        {'name': 'git-owner'},
        {'name': 'git-branch'},
    ]

    def _create(self, parsed_args, parsed_globals):
        # getattr, as for --git-owner below: older callers build
        # parsed_args without the attribute.
        tags = getattr(parsed_args, 'tag', None)
        owner = getattr(parsed_args, 'git_owner', None)
        branch = getattr(parsed_args, 'git_branch')
'''


def test_flags_the_pr_11015_code():
    vs = _check(PR_11015)
    assert [(v.rule_id, v.line, v.col) for v in vs] == [
        (RULE, 12, 16),
        (RULE, 13, 17),
        (RULE, 14, 18),
    ]
    assert vs[0].message == (
        "use parsed_args.tag instead of getattr(parsed_args, 'tag', ...): "
        'it is in CreateCommand.ARG_TABLE'
    )


def test_dest_args_receiver_and_nested_functions():
    vs = _check(
        '''\
        class C(BasicCommand):
            ARG_TABLE: list = [{'name': 'no-wait', 'dest': 'skip_wait'}]

            async def _run_main(self, args, parsed_globals):
                def inner():
                    return getattr(args, 'skip_wait', False)
                return getattr(args, 'no_wait', False)
        '''
    )
    # 'no_wait' is not the destination when 'dest' is given.
    assert _lines(vs) == [(RULE, 6)]


def test_entries_that_name_module_level_dicts():
    vs = _check(
        '''\
        from awscli.customizations.agenttoolkit.common import AGENT_ARG

        ALL_ARG = {'name': 'all', 'action': 'store_true'}
        HOOK_ARG: dict = {'name': 'hook-run', 'dest': 'hook'}
        COMPUTED_ARG = dict(name='computed')
        REBOUND_ARG = {'name': 'rebound'}
        REBOUND_ARG = make_arg('rebound')


        class C(BasicCommand):
            ARG_TABLE = [ALL_ARG, HOOK_ARG, AGENT_ARG, COMPUTED_ARG, REBOUND_ARG]

            def _run_main(self, parsed_args, parsed_globals):
                update_all = getattr(parsed_args, 'all', False)
                hook = getattr(parsed_args, 'hook', False)
                agent = getattr(parsed_args, 'agent', None)
                computed = getattr(parsed_args, 'computed', None)
                rebound = getattr(parsed_args, 'rebound', None)
        '''
    )
    # Imported, computed and non-literal rebound names are not resolved.
    assert _lines(vs) == [(RULE, 14), (RULE, 15)]


def test_allowed():
    vs = _check(
        '''\
        def add_page_size(parsed_args):
            # A shared helper sees namespaces of many commands.
            return getattr(parsed_args, 'page_size', None)


        class C(BasicCommand):
            ARG_TABLE = [{'name': 'tag'}]

            def _run_main(self, parsed_args, parsed_globals):
                region = getattr(parsed_globals, 'region', None)
                other = getattr(parsed_args, 'not_in_table', None)
                dynamic = getattr(parsed_args, name, None)
                tag = parsed_args.tag
                own = getattr(self, 'tag', None)
                has = hasattr(parsed_args, 'tag')


        class NotLiteral(BasicCommand):
            ARG_TABLE = BASE_ARGS + [{'name': 'tag'}]

            def _run_main(self, parsed_args, parsed_globals):
                return getattr(parsed_args, 'tag', None)


        class NoTable(BasicCommand):
            def _run_main(self, parsed_args, parsed_globals):
                return getattr(parsed_args, 'tag', None)


        class Base(BasicCommand):
            ARG_TABLE = [{'name': 'tag'}]

            def _run_main(self, parsed_args, parsed_globals):
                # Sub's table may not have it.
                return getattr(parsed_args, 'tag', None)


        class Sub(module.Base):
            ARG_TABLE = [{'name': 'other'}]
        '''
    )
    assert vs == []


def test_out_of_scope_paths():
    from review_checks.engine import load_rules

    rule = load_rules()[RULE]()
    assert rule.applies_to('awscli/customizations/login/logout.py')
    assert not rule.applies_to('awscli/clidriver.py')
    assert not rule.applies_to('tests/unit/customizations/test_x.py')


def test_suppressed():
    vs = _check(
        '''\
        class C(BasicCommand):
            ARG_TABLE = [{'name': 'tag'}]

            def _run_main(self, parsed_args, parsed_globals):
                # review-check: allow no-defensive-getattr-on-parsed-args
                return getattr(parsed_args, 'tag', None)
        '''
    )
    assert vs == []


def test_unused_suppression_is_reported():
    vs = _check(
        '''\
        class C(BasicCommand):
            ARG_TABLE = [{'name': 'tag'}]

            def _run_main(self, parsed_args, parsed_globals):
                # review-check: allow no-defensive-getattr-on-parsed-args
                return parsed_args.tag
        '''
    )
    assert [v.rule_id for v in vs] == ['bad-suppression']
