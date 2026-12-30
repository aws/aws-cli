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

import pytest
from review_checks.rules.blackbox_asserts_traffic import BlackboxAssertsTraffic
from review_checks.testing import check_snippet

PATH = 'tests/blackbox/test_example.py'
HEADER = '''\
import os

from tests.blackbox.utils import cli_env, mock_server, run_cli
'''


def check(body, path=PATH):
    text = HEADER + textwrap.dedent(body)
    return [
        (v.rule_id, v.line)
        for v in check_snippet(BlackboxAssertsTraffic, path, text)
    ]


def lines(violations):
    return [line for _, line in violations]


def body_line(body, needle):
    """1-based line of ``needle`` in the checked text."""
    text = HEADER + textwrap.dedent(body)
    for number, line in enumerate(text.splitlines(), 1):
        if needle in line:
            return number
    raise AssertionError(needle)


# A test that never reads server.requests.


def test_flags_mock_server_without_reading_requests():
    body = '''
    async def test_ls(aws_cli):
        async with mock_server() as (server, proxy):
            _, _, rc = await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
        assert rc == 0
    '''
    assert check(body) == [
        ('blackbox-asserts-traffic', body_line(body, 'async with'))
    ]


def test_flags_unbound_or_discarded_server():
    body = '''
    async def test_unbound(aws_cli):
        async with mock_server():
            pass

    async def test_discarded(aws_cli):
        async with mock_server() as (_, proxy):
            await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))

    async def test_pair(aws_cli):
        async with mock_server() as pair:
            await run_cli(aws_cli, ['s3', 'ls'], cli_env(pair[1]))
    '''
    assert len(check(body)) == 3


def test_flags_requests_of_another_name():
    body = '''
    async def test_ls(aws_cli, other):
        async with mock_server() as (server, proxy):
            await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
        assert other.requests
    '''
    assert len(check(body)) == 1


def test_flags_server_only_passed_to_imported_helpers():
    # setup_responses and format_requests come from another module and do
    # not count as asserting on the traffic.
    body = '''
    async def test_ls(aws_cli):
        async with mock_server() as (server, proxy):
            setup_responses(server, [])
            _, _, rc = await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
        assert rc == 0, format_requests(server)
    '''
    assert len(check(body)) == 1


def test_flags_each_function_separately():
    body = '''
    async def test_checked(aws_cli):
        async with mock_server() as (server, proxy):
            await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
        assert server.requests

    async def test_unchecked(aws_cli):
        async with mock_server() as (server, proxy):
            await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
    '''
    assert lines(check(body)) == [body_line(body, 'def test_unchecked') + 1]


@pytest.mark.parametrize(
    'assertion',
    [
        'assert server.requests',
        'assert not server.requests',
        'assert len(server.requests) == 2',
        'assert_list_objects_v2(server.requests[0], Bucket="bucket")',
        'assert [r.method for r in server.requests] == ["GET"]',
    ],
)
def test_allows_reading_requests(assertion):
    body = f'''
    async def test_ls(aws_cli):
        async with mock_server() as (server, proxy):
            await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
        {assertion}
    '''
    assert check(body) == []


def test_allows_other_server_names_and_with_options():
    body = '''
    class TestCp:
        async def test_cp(self, aws_cli):
            async with mock_server(on_headers_received=handler) as (
                stub,
                proxy,
            ):
                await run_cli(aws_cli, ['s3', 'cp'], cli_env(proxy))
                assert len(stub.requests) == 1
    '''
    assert check(body) == []


def test_allows_reading_requests_through_module_helper():
    body = '''
    def _assert_attempts(srv, expected):
        assert len(srv.requests) == expected

    def _check(server):
        _assert_attempts(server, 3)

    async def test_retries(aws_cli):
        async with mock_server() as (server, proxy):
            await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
        _check(server=server)
    '''
    assert check(body) == []


def test_allows_reading_requests_through_method_helper():
    body = '''
    class TestCp:
        def _assert_one(self, srv):
            assert len(srv.requests) == 1

        def _check(self, server):
            self._assert_one(server)

        @classmethod
        def _check_cls(cls, server):
            assert server.requests

        @staticmethod
        def _check_static(server):
            assert server.requests

        async def test_self(self, aws_cli):
            async with mock_server() as (server, proxy):
                await run_cli(aws_cli, ['s3', 'cp'], cli_env(proxy))
            self._check(server)

        async def test_keyword(self, aws_cli):
            async with mock_server() as (server, proxy):
                await run_cli(aws_cli, ['s3', 'cp'], cli_env(proxy))
            self._assert_one(srv=server)

        async def test_cls(self, aws_cli):
            async with mock_server() as (server, proxy):
                await run_cli(aws_cli, ['s3', 'cp'], cli_env(proxy))
            self._check_cls(server)

        async def test_static(self, aws_cli):
            async with mock_server() as (server, proxy):
                await run_cli(aws_cli, ['s3', 'cp'], cli_env(proxy))
            self._check_static(server)
    '''
    assert check(body) == []


def test_method_helper_that_ignores_the_server_does_not_count():
    body = '''
    class TestCp:
        def _assert_ok(self, server, rc):
            assert rc == 0

        async def test_cp(self, aws_cli):
            async with mock_server() as (server, proxy):
                _, _, rc = await run_cli(aws_cli, ['s3', 'cp'], cli_env(proxy))
            self._assert_ok(server, rc)

        async def test_other_object(self, aws_cli, other):
            async with mock_server() as (server, proxy):
                await run_cli(aws_cli, ['s3', 'cp'], cli_env(proxy))
            other._assert_one(server)

        def _assert_one(self, srv):
            assert len(srv.requests) == 1
    '''
    assert len(check(body)) == 2


def test_helper_that_ignores_the_server_does_not_count():
    body = '''
    def _assert_ok(server, rc):
        assert rc == 0

    async def test_ls(aws_cli):
        async with mock_server() as (server, proxy):
            _, _, rc = await run_cli(aws_cli, ['s3', 'ls'], cli_env(proxy))
        _assert_ok(server, rc)
    '''
    assert len(check(body)) == 1


def test_ignores_other_context_managers():
    body = '''
    async def test_ls(aws_cli, tmp_path):
        with open(tmp_path / 'f') as f:
            f.write('x')
    '''
    assert check(body) == []


# run_cli env built from os.environ.


@pytest.mark.parametrize(
    'env',
    [
        'os.environ',
        'os.environ.copy()',
        'dict(os.environ)',
        'dict(os.environ, AWS_PAGER="")',
        '{**os.environ, "AWS_ACCESS_KEY_ID": "test"}',
        '{**cli_env(proxy), **os.environ}',
        '{k: v for k, v in os.environ.items() if k.startswith("AWS_")}',
    ],
)
def test_flags_env_copied_from_os_environ(env):
    body = f'''
    async def test_ls(aws_cli):
        async with mock_server() as (server, proxy):
            await run_cli(aws_cli, ['s3', 'ls'], {env})
        assert server.requests
    '''
    assert check(body) == [
        ('blackbox-asserts-traffic', body_line(body, 'await run_cli'))
    ]


def test_flags_os_environ_through_local_names_and_keyword():
    body = '''
    async def test_ls(aws_cli):
        base = {**os.environ}
        env = dict(base)
        env['AWS_PAGER'] = ''
        await run_cli(aws_cli, ['s3', 'ls', '--bad'], env=env)
    '''
    assert lines(check(body)) == [body_line(body, 'await run_cli')]


def test_flags_os_environ_merged_into_cli_env():
    body = '''
    async def test_ls(aws_cli):
        async with mock_server() as (server, proxy):
            env = cli_env(proxy)
            env.update(os.environ)
            await run_cli(aws_cli, ['s3', 'ls'], env)
        assert server.requests
    '''
    assert lines(check(body)) == [body_line(body, 'await run_cli')]


def test_flags_os_environ_through_module_helper_and_fixture():
    body = '''
    import pytest

    BASE = dict(os.environ)

    def _env():
        env = dict(BASE)
        return env

    @pytest.fixture
    def leaky_env():
        yield {**os.environ}

    async def test_helper(aws_cli):
        await run_cli(aws_cli, ['s3', 'ls', '--bad'], _env())

    async def test_fixture(aws_cli, leaky_env):
        await run_cli(aws_cli, ['s3', 'ls', '--bad'], leaky_env)
    '''
    assert len(check(body)) == 2


@pytest.mark.parametrize(
    'imports, env',
    [
        ('from os import environ', '{**environ}'),
        ('from os import environ as host_env', 'dict(host_env)'),
        ('import os as _os', 'dict(_os.environ)'),
    ],
)
def test_flags_aliased_os_environ(imports, env):
    body = f'''
    {imports}

    async def test_ls(aws_cli):
        await run_cli(aws_cli, ['s3', 'ls', '--bad'], {env})
    '''
    assert lines(check(body)) == [body_line(body, 'await run_cli')]


def test_allows_single_variables_from_aliased_os_environ():
    body = '''
    from os import environ
    import os as _os

    async def test_ls(aws_cli):
        env = {"PATH": environ.get("PATH", ""), "HOME": _os.environ["HOME"]}
        await run_cli(aws_cli, ['s3', 'ls', '--bad'], env)
    '''
    assert check(body) == []


@pytest.mark.parametrize(
    'env',
    [
        'cli_env(proxy)',
        '{**cli_env(proxy), "AWS_PAGER": ""}',
        '{"PATH": os.environ.get("PATH", ""), "HOME": os.environ["HOME"]}',
        '{"A": "1" if "CI" in os.environ else "0"}',
    ],
)
def test_allows_env_reading_single_variables(env):
    body = f'''
    async def test_ls(aws_cli):
        async with mock_server() as (server, proxy):
            await run_cli(aws_cli, ['s3', 'ls'], {env})
        assert server.requests
    '''
    assert check(body) == []


def test_allows_hermetic_helper_env_without_mock_server():
    # Presign sends no request, so it needs neither the stub nor an
    # assertion on its traffic.
    body = '''
    def presign_env():
        return {
            "PATH": os.environ.get("PATH", ""),
            "AWS_ACCESS_KEY_ID": "access_key",
        }

    async def test_presign(aws_cli):
        env = presign_env()
        env = dict(env)
        await run_cli(aws_cli, ['s3', 'presign', 's3://b/k'], env)
    '''
    assert check(body) == []


def test_run_cli_without_env_is_ignored():
    body = '''
    async def test_ls(aws_cli):
        await run_cli(aws_cli, ['s3', 'ls'])
    '''
    assert check(body) == []


def test_self_referencing_names_terminate():
    body = '''
    async def test_ls(aws_cli):
        env = {}
        env = dict(env)
        env.update(env)
        await run_cli(aws_cli, ['s3', 'ls', '--bad'], env)
    '''
    assert check(body) == []


# Suppression and scope.


def test_suppression():
    body = '''
    async def test_ls(aws_cli):
        # review-check: allow blackbox-asserts-traffic
        async with mock_server() as (server, proxy):
            pass
        env = {**os.environ}  # unrelated
        await run_cli(aws_cli, ['s3', 'ls'], env)  # review-check: allow blackbox-asserts-traffic
    '''
    assert check(body) == []


def test_scope():
    rule = BlackboxAssertsTraffic()
    assert rule.applies_to('tests/blackbox/test_ls_command.py')
    assert rule.applies_to('tests/blackbox/utils.py')
    assert rule.applies_to('tests/blackbox/credentials/test_env.py')
    assert not rule.applies_to('tests/functional/s3/test_ls_command.py')
    assert not rule.applies_to('tests/blackbox/README.md')
