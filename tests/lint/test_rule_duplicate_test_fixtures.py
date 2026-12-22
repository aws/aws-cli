# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import textwrap

from lint.core import FileContext
from lint.engine import META_RULES, check_file, load_rules
from lint.testing import check_snippet, lines_of

RULE = 'no-duplicate-test-fixtures'

HOME_REGION = '''\
import pytest


@pytest.fixture
def home_region_token(fetch_token):
    token = fetch_token()
    token['region'] = 'eu-north-1'
    return token


@pytest.fixture
def region():
    return 'us-west-2'
'''


def write(root, rel, text):
    full = root / rel
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(textwrap.dedent(text))
    return full


def lint_file(root, rel, **kwargs):
    rules = load_rules()
    text = (root / rel).read_text()
    ctx = FileContext(rel, text, root=str(root), **kwargs)
    selected = [rules[RULE]()] + [rules[m]() for m in META_RULES]
    return check_file(ctx, selected, set(rules))


def test_pr_11152_same_fixture_in_two_modules(tmp_path):
    login = 'tests/unit/customizations/login'
    write(tmp_path, f'{login}/test_signup.py', HOME_REGION)
    write(tmp_path, f'{login}/test_login.py', HOME_REGION)
    vs = lint_file(tmp_path, f'{login}/test_signup.py')
    # `region` is a trivial `return <const>` body and is not compared.
    assert lines_of(vs) == [5]
    assert 'test_login.py' in vs[0].message


def test_same_name_different_body_is_an_override(tmp_path):
    base = 'tests/integration/customizations/amplifygen3'
    write(tmp_path, f'{base}/test_a.py', HOME_REGION)
    write(
        tmp_path,
        f'{base}/test_b.py',
        HOME_REGION.replace("'eu-north-1'", "'us-east-1'"),
    )
    assert lint_file(tmp_path, f'{base}/test_a.py') == []


def test_different_tiers_are_not_compared(tmp_path):
    write(tmp_path, 'tests/unit/login/test_a.py', HOME_REGION)
    write(tmp_path, 'tests/functional/login/test_a.py', HOME_REGION)
    write(tmp_path, 'tests/unit/test_top.py', HOME_REGION)
    write(tmp_path, 'tests/functional/test_top.py', HOME_REGION)
    assert lint_file(tmp_path, 'tests/unit/login/test_a.py') == []
    assert lint_file(tmp_path, 'tests/unit/test_top.py') == []


def test_diff_mode_only_added_fixtures(tmp_path):
    base = 'tests/functional/login'
    write(tmp_path, f'{base}/test_a.py', HOME_REGION)
    write(tmp_path, f'{base}/test_b.py', HOME_REGION)
    vs = lint_file(
        tmp_path,
        f'{base}/test_b.py',
        status='M',
        added_lines={12},
        diff_mode=True,
    )
    assert vs == []
    vs = lint_file(
        tmp_path,
        f'{base}/test_b.py',
        status='M',
        added_lines={5},
        diff_mode=True,
    )
    assert lines_of(vs) == [5]


def test_pr_11152_two_fixtures_patch_the_same_target():
    vs = check_snippet(
        RULE,
        'tests/unit/customizations/sso/test_login.py',
        '''\
        import pytest
        from tests import mock

        @pytest.fixture
        def resolve_to(monkeypatch):
            calls = []
            monkeypatch.setattr(sso_login, 'resolve_start_url', calls.append)
            return calls

        @pytest.fixture
        def fake_resolve(monkeypatch):
            monkeypatch.setattr(sso_login, 'resolve_start_url', lambda **k: 1)

        @pytest.fixture
        def patched():
            with mock.patch('awscli.x.y'):
                yield

        @pytest.fixture
        def patched_again():
            with mock.patch('awscli.x.y', return_value=2):
                yield
        ''',
    )
    assert lines_of(vs) == [11, 20]
    assert {v.severity for v in vs} == {'warning'}
    assert 'resolve_start_url' in vs[0].message


def test_pr_10978_root_conftest_imports_feature_module():
    vs = check_snippet(
        RULE,
        'tests/unit/conftest.py',
        '''\
        import pytest
        from awscli.customizations.credential_daemon import messages

        @pytest.fixture(params=['linux', 'win32'])
        def shell_platform(request, monkeypatch):
            import awscli.customizations.login.utils
            monkeypatch.setattr(messages, 'sys_platform', request.param)
        ''',
    )
    assert lines_of(vs) == [2, 6]


def test_root_conftest_imports_enforced_in_whole_file():
    src = 'from awscli.customizations import s3\nimport pytest\n'
    vs = check_snippet(
        RULE,
        'tests/conftest.py',
        src,
        mode='diff',
        status='M',
        added_lines={2},
    )
    assert lines_of(vs) == [1]
    # Feature-level conftests may import their feature.
    assert (
        check_snippet(RULE, 'tests/unit/customizations/s3/conftest.py', src)
        == []
    )
