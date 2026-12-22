# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.core import FileContext
from lint.engine import META_RULES, check_file, load_rules
from lint.testing import check_snippet, lines_of

RULE = 'blackbox-hermetic-and-asserts-traffic'
PATH = 'tests/blackbox/test_x.py'

GOOD = '''\
import pytest
from tests.blackbox.utils import cli_env, mock_server, run_cli


def _env_with_config(proxy, path):
    env = cli_env(proxy)
    env['AWS_CONFIG_FILE'] = path
    return env


@pytest.mark.asyncio
async def test_ls(aws_cli):
    async with mock_server() as (server, proxy):
        await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
    assert server.requests


async def test_ls_with_helper(aws_cli, tmp_path):
    async with mock_server() as (server, proxy):
        env = _env_with_config(proxy, str(tmp_path))
        await run_cli(aws_cli, ['s3', 'ls'], env=env)
    assert_list_objects(server.requests[0])


async def test_spread(aws_cli):
    async with mock_server() as (server, proxy):
        env = {**cli_env(proxy), 'AWS_PAGER': ''}
        await run_cli(aws_cli, ['s3', 'ls'], env)
    _assert_attempts(server, 1)


@pytest.mark.no_request
async def test_bad_args(aws_cli):
    env = {'PATH': '/usr/bin', 'AWS_ACCESS_KEY_ID': 'x'}
    _, stderr, rc = await run_cli(aws_cli, ['s3', 'ls', '--bogus'], env)
    assert rc == 252
'''


def test_good_file_is_clean():
    assert check_snippet(RULE, PATH, GOOD) == []


def test_os_environ_spread_is_always_flagged():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import os
        import pytest

        @pytest.mark.no_request
        async def test_extra_args(aws_cli):
            env = {**os.environ, 'AWS_ACCESS_KEY_ID': 'test'}
            await run_cli(aws_cli, ['s3', 'ls', '--x'], env)
        ''',
    )
    assert lines_of(vs) == [7]
    assert 'os.environ' in vs[0].message


def test_os_environ_copy_through_helper_is_flagged():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import os

        def _env():
            env = os.environ.copy()
            return env

        async def test_x(aws_cli, server):
            await run_cli(aws_cli, ['s3', 'ls'], env=_env())
            assert server.requests
        ''',
    )
    assert lines_of(vs) == [8]


def test_env_not_from_cli_env_and_no_request_assertion():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        async def test_presign(aws_cli):
            env = {'PATH': '/usr/bin'}
            stdout, _, rc = await run_cli(aws_cli, ['s3', 'presign', 'x'], env)
            assert rc == 0
        ''',
    )
    assert lines_of(vs) == [1, 3]
    assert 'not built from cli_env' in vs[1].message
    assert 'never checks server.requests' in vs[0].message


def test_class_level_no_request_mark():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import pytest

        @pytest.mark.no_request
        class TestPresign:
            async def test_presign(self, aws_cli):
                await run_cli(aws_cli, ['s3', 'presign', 'x'], {'A': 'b'})
        ''',
    )
    assert vs == []


def test_diff_mode_only_touched_tests_need_assertions():
    src = '''\
    async def test_old(aws_cli, proxy):
        await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))

    async def test_new(aws_cli, proxy):
        await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
    '''
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={4, 5}
    )
    assert lines_of(vs) == [4]


def test_diff_mode_environ_leak_reported_in_untouched_test():
    src = '''\
    import os

    async def test_old(aws_cli):
        await run_cli(aws_cli, ['s3', 'ls'], dict(os.environ))
    '''
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={1}
    )
    assert lines_of(vs) == [4]


def test_shared_helper_in_blackbox_utils_is_resolved(tmp_path):
    utils = tmp_path / 'tests' / 'blackbox' / 'utils.py'
    utils.parent.mkdir(parents=True)
    utils.write_text(
        'def hermetic_env(proxy):\n'
        '    env = cli_env(proxy)\n'
        '    env.pop("AWS_MAX_ATTEMPTS")\n'
        '    return env\n'
    )
    src = (
        'async def test_x(aws_cli, proxy, server):\n'
        '    await run_cli(aws_cli, ["s3", "ls"], hermetic_env(proxy))\n'
        '    assert server.requests\n'
    )
    rules = load_rules()
    ctx = FileContext(PATH, src, root=str(tmp_path))
    selected = [rules[RULE]()] + [rules[m]() for m in META_RULES]
    assert check_file(ctx, selected, set(rules)) == []
    # Without the shared helper the env cannot be resolved.
    assert lines_of(check_snippet(RULE, PATH, src)) == [2]


def test_suppression_with_reason():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        # lint: allow blackbox-hermetic-and-asserts-traffic -- smoke test
        async def test_x(aws_cli, proxy):
            await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
        ''',
    )
    assert vs == []


def test_adversarial_suite_is_out_of_scope():
    rule = load_rules()[RULE]()
    assert not rule.applies_to('tests/adversarial/test_x.py')
    assert not rule.applies_to('tests/blackbox/utils.py')
