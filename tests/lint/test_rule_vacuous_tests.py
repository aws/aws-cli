# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'tests-must-not-pass-vacuously'
PATH = 'tests/functional/test_x.py'


def test_pr_11156_bare_return_before_any_check():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        def test_config_sections(edge):
            if _unreadable(edge):
                return
            assert read(edge) == expected(edge)
        ''',
    )
    assert lines_of(vs) == [3]
    assert 'pytest.skip' in vs[0].fix


def test_no_assertion_at_all():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import pytest

        def test_shape(shape):
            compare(shape)

        class TestThing:
            def test_method(self):
                self.thing.run()

            async def test_async(self):
                await self.thing.run()
        ''',
    )
    assert lines_of(vs) == [3, 7, 10]


def test_assertion_like_forms_count():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import pytest

        def _assert_bootstrap(result):
            assert result

        def helper_that_checks(x):
            assert x

        def test_assert():
            assert 1

        def test_raises():
            with pytest.raises(ValueError):
                int('x')

        def test_helpers(mock):
            mock.assert_called_once_with(1)
            check_output_matches('x')

        def test_same_file_helper():
            helper_that_checks(2)

        def test_prefixed_helper():
            _assert_bootstrap(run())

        def test_skip_or_fail():
            pytest.skip('not on this platform')

        def test_raise_assertion_error():
            raise AssertionError('x')

        class TestCmd(BaseAWSCommandParamsTest):
            def test_run_cmd(self):
                self.run_cmd('s3 ls')

            def test_unittest(self):
                self.assertEqual(1, 1)

            def test_method_helper(self):
                self._check(1)

            def _check(self, x):
                self.assertTrue(x)

        @pytest.fixture
        def test_data():
            return {'a': 1}

        def not_a_test():
            pass
        ''',
    )
    assert vs == []


def test_return_after_first_check_is_fine():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        def test_loop(self):
            for item in items:
                self.assertIs(item.ok, True)
                if item.last:
                    return
        ''',
    )
    assert vs == []


def test_return_with_value_is_not_bare():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        def test_x():
            def inner():
                return
            assert inner() is None
        ''',
    )
    assert vs == []


def test_diff_only_new_tests():
    src = '''\
    def test_old():
        run()

    def test_new():
        run()
    '''
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={4}
    )
    assert lines_of(vs) == [4]


def test_smoke_test_suppression():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        # lint: allow tests-must-not-pass-vacuously -- does-not-raise smoke test
        def test_import():
            import awscli  # noqa: F401
        ''',
    )
    assert vs == []


PYPROJECT = '''\
[tool.pytest.ini_options]
markers = [
    "slow: marks tests as slow",
]
{extra}
[tool.black]
line-length = 80
'''


def test_pyproject_requires_xfail_strict():
    text = PYPROJECT.format(extra='')
    vs = check_snippet(RULE, 'pyproject.toml', text, dedent=False)
    assert lines_of(vs) == [1]
    good = PYPROJECT.format(extra='xfail_strict = true\n')
    assert check_snippet(RULE, 'pyproject.toml', good, dedent=False) == []


def test_pyproject_only_when_pytest_section_touched():
    text = PYPROJECT.format(extra='')
    kwargs = dict(dedent=False, mode='diff', status='M')
    assert (
        check_snippet(RULE, 'pyproject.toml', text, added_lines={7}, **kwargs)
        == []
    )
    vs = check_snippet(RULE, 'pyproject.toml', text, added_lines={3}, **kwargs)
    assert lines_of(vs) == [1]
    vs = check_snippet(
        RULE,
        'pyproject.toml',
        text,
        added_lines=set(),
        removed_lines=['xfail_strict = true'],
        **kwargs,
    )
    assert lines_of(vs) == [1]


def test_adversarial_tests_are_checked_for_assertions_only():
    # The xfail_strict requirement lives in pyproject.toml; nothing is
    # demanded of tests/adversarial beyond real assertions.
    vs = check_snippet(
        RULE,
        'tests/adversarial/test_x.py',
        '''\
        def test_case(adv_run):
            result = adv_run(['s3', 'ls'])
            assert result.rc == 0
        ''',
    )
    assert vs == []


def _lint_repo(repo):
    code, data = repo.lint_json('--all', '--rule', RULE, 'tests')
    return sorted(
        (v['path'], v['line']) for v in data['violations'] if v['rule'] == RULE
    )


def test_first_party_helpers_are_followed(repo):
    # Suites delegate their single assertion to a shared helper module
    # (tests/adversarial/response_support.verdict -> check_invariants).
    repo.write('tests/__init__.py', '')
    repo.write('tests/suite/__init__.py', '')
    repo.write(
        'tests/suite/support.py',
        '''\
        from tests.suite import oracles


        def verdict(result):
            findings = oracles.findings(result)
            if findings:
                raise oracles.Violation(findings)


        def run_case(case):
            verdict(case.run())


        def not_a_check(result):
            return result
        ''',
    )
    repo.write(
        'tests/suite/oracles.py',
        '''\
        def findings(result):
            return check_invariants(result)
        ''',
    )
    repo.write(
        'tests/suite/test_cases.py',
        '''\
        from tests.suite import support
        from tests.suite.support import not_a_check, run_case, verdict
        from .support import verdict as relative_verdict


        def _local(result):
            support.verdict(result)


        def test_imported_function(adv_run):
            verdict(adv_run(['s3', 'ls']))


        def test_module_attribute(adv_run):
            support.verdict(adv_run(['s3', 'ls']))


        def test_two_levels(case):
            run_case(case)


        def test_relative_import(adv_run):
            relative_verdict(adv_run(['s3', 'ls']))


        def test_local_then_imported(adv_run):
            _local(adv_run(['s3', 'ls']))


        def test_helper_without_check(adv_run):
            not_a_check(adv_run(['s3', 'ls']))


        def test_unknown_module(adv_run):
            missing.verdict(adv_run(['s3', 'ls']))
        ''',
    )
    assert _lint_repo(repo) == [
        ('tests/suite/test_cases.py', 30),
        ('tests/suite/test_cases.py', 34),
    ]


def test_recursive_helpers_terminate(repo):
    repo.write(
        'tests/test_loop.py',
        '''\
        def ping(n):
            return pong(n)


        def pong(n):
            return ping(n)


        def test_loop():
            ping(1)
        ''',
    )
    assert _lint_repo(repo) == [('tests/test_loop.py', 9)]
