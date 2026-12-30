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
from review_checks.rules.duplicate_test_fixtures import (
    NoDuplicateTestFixtures,
)
from review_checks.testing import check_snippet

RULE = 'no-duplicate-test-fixtures'
LOGIN = 'tests/unit/customizations/login'

HOME_REGION = '''\
import pytest


@pytest.fixture
def home_region_token(fetch_token):
    token = fetch_token()
    token['region'] = 'eu-north-1'
    return token
'''


def _check(files, path):
    """Check ``path`` as if the checkout held only ``files``."""
    files = {p: textwrap.dedent(t) for p, t in files.items()}

    class Rule(NoDuplicateTestFixtures):
        def files(self):
            return files.items()

    return check_snippet(Rule, path, files[path])


def _hits(files, path):
    return [(v.line, v.message) for v in _check(files, path)]


def _lines(files, path):
    return [line for line, _ in _hits(files, path)]


def test_flags_the_pr_11152_fixture_copied_across_modules():
    files = {
        f'{LOGIN}/test_signup.py': HOME_REGION,
        f'{LOGIN}/test_login.py': (
            '''\
            import pytest


            class TestProfileRegion:
                @pytest.fixture
                def home_region_token(self, fetch_token):
                    token = fetch_token()
                    token['region'] = 'eu-north-1'
                    return token
            '''
        ),
    }
    # The leading ``self`` of the method copy is not part of the fixture.
    assert _hits(files, f'{LOGIN}/test_signup.py') == [
        (
            5,
            'fixture `home_region_token` is also defined, identically, at '
            f'{LOGIN}/test_login.py:6; define it once in a shared conftest.py',
        )
    ]
    assert _lines(files, f'{LOGIN}/test_login.py') == [6]


def test_a_method_fixture_using_self_is_not_a_copy():
    files = {
        f'{LOGIN}/test_signup.py': HOME_REGION,
        f'{LOGIN}/test_login.py': (
            '''\
            import pytest


            class TestProfileRegion:
                @pytest.fixture
                def home_region_token(self, fetch_token):
                    token = fetch_token()
                    token['region'] = self.region
                    return token
            '''
        ),
    }
    assert _hits(files, f'{LOGIN}/test_signup.py') == []


def test_a_module_fixture_named_self_argument_is_kept():
    files = {
        f'{LOGIN}/test_signup.py': HOME_REGION,
        f'{LOGIN}/test_login.py': HOME_REGION.replace(
            '(fetch_token)', '(self, fetch_token)'
        ),
    }
    # Only a fixture defined in a class drops a leading ``self``.
    assert _hits(files, f'{LOGIN}/test_signup.py') == []


def test_flags_the_pr_10978_fixture_in_sibling_directories():
    shell_platform = '''\
        import pytest


        @pytest.fixture(params=['linux', 'win32'])
        def shell_platform(request, monkeypatch):
            monkeypatch.setattr(messages.sys, 'platform', request.param)
            return request.param
        '''
    files = {
        'tests/unit/customizations/credential_daemon/test_messages.py': (
            shell_platform
        ),
        'tests/unit/customizations/login/test_utils.py': shell_platform,
    }
    assert _lines(
        files, 'tests/unit/customizations/credential_daemon/test_messages.py'
    ) == [5]


def test_flags_a_copy_of_a_conftest_fixture():
    files = {
        f'{LOGIN}/conftest.py': HOME_REGION,
        f'{LOGIN}/test_signup.py': HOME_REGION,
    }
    assert _lines(files, f'{LOGIN}/test_signup.py') == [5]
    assert _lines(files, f'{LOGIN}/conftest.py') == [5]


def test_flags_copies_in_two_classes_of_one_module():
    text = '''\
        import pytest


        class TestA:
            @pytest.fixture
            def display(self, ptk_app_session):
                display = Display()
                yield display
                display.close()


        class TestB:
            @pytest.fixture
            def display(self, ptk_app_session):
                display = Display()
                yield display
                display.close()
        '''
    path = 'tests/unit/customizations/ecs/test_display.py'
    assert _lines({path: text}, path) == [6, 14]


def test_ignores_docstrings_and_comments():
    other = '''\
        import pytest


        @pytest.fixture
        def home_region_token(fetch_token):
            """A token for eu-north-1."""
            token = fetch_token()  # a fresh one
            token['region'] = 'eu-north-1'
            return token
        '''
    files = {f'{LOGIN}/test_a.py': HOME_REGION, f'{LOGIN}/test_b.py': other}
    assert _lines(files, f'{LOGIN}/test_a.py') == [5]


def test_bare_fixture_decorator_is_a_fixture():
    text = HOME_REGION.replace('import pytest', 'from pytest import fixture')
    text = text.replace('@pytest.fixture', '@fixture')
    files = {f'{LOGIN}/test_a.py': text, f'{LOGIN}/test_b.py': text}
    assert _lines(files, f'{LOGIN}/test_a.py') == [5]


@pytest.mark.parametrize(
    'old, new',
    [
        # A per-module override with another value.
        ("'eu-north-1'", "'us-east-1'"),
        # Different arguments.
        ('(fetch_token)', '(fetch_token, tmp_path)'),
        # Different decorator arguments.
        ('@pytest.fixture', "@pytest.fixture(scope='module')"),
        # Another name.
        ('def home_region_token', 'def region_token'),
    ],
)
def test_allows_fixtures_that_differ(old, new):
    files = {
        f'{LOGIN}/test_a.py': HOME_REGION,
        f'{LOGIN}/test_b.py': HOME_REGION.replace(old, new),
    }
    assert _hits(files, f'{LOGIN}/test_a.py') == []


@pytest.mark.parametrize(
    'body',
    [
        'pass',
        'return None',
        "return 'us-west-2'",
        'return DEFAULT_REGION',
        'return constants.DEFAULT_REGION',
        'return mock.Mock()',
        'return SessionStubber()',
        'yield Display()',
        "return {'InstanceIds': ['i-123']}",
        "return ['a', ('b', 1)]",
    ],
)
def test_allows_trivial_bodies(body):
    text = f'''\
        import pytest


        @pytest.fixture
        def value():
            {body}
        '''
    files = {f'{LOGIN}/test_a.py': text, f'{LOGIN}/test_b.py': text}
    assert _hits(files, f'{LOGIN}/test_a.py') == []


@pytest.mark.parametrize(
    'body',
    [
        'return argparse.Namespace(verify_ssl=None)',
        'return Mock(return_value=1)',
        "return {'Time': datetime.now()}",
        'return make_client()()',
    ],
)
def test_flags_one_line_bodies_that_build_something(body):
    text = f'''\
        import pytest


        @pytest.fixture
        def value():
            {body}
        '''
    files = {f'{LOGIN}/test_a.py': text, f'{LOGIN}/test_b.py': text}
    assert _lines(files, f'{LOGIN}/test_a.py') == [5]


def test_allows_autouse_fixtures():
    text = HOME_REGION.replace('@pytest.fixture', '@pytest.fixture(autouse=1)')
    files = {f'{LOGIN}/test_a.py': text, f'{LOGIN}/test_b.py': text}
    assert _hits(files, f'{LOGIN}/test_a.py') == []


def test_flags_autouse_false():
    text = HOME_REGION.replace(
        '@pytest.fixture', '@pytest.fixture(autouse=False)'
    )
    files = {f'{LOGIN}/test_a.py': text, f'{LOGIN}/test_b.py': text}
    assert _lines(files, f'{LOGIN}/test_a.py') == [5]


def test_allows_functions_that_are_not_fixtures():
    text = HOME_REGION.replace('@pytest.fixture', '@pytest.mark.slow')
    nested = '''\
        import pytest


        def test_it():
            @pytest.fixture
            def home_region_token(fetch_token):
                token = fetch_token()
                token['region'] = 'eu-north-1'
                return token
        '''
    files = {
        f'{LOGIN}/test_a.py': text,
        f'{LOGIN}/test_b.py': text,
        f'{LOGIN}/test_c.py': nested,
        f'{LOGIN}/test_d.py': nested,
    }
    assert _hits(files, f'{LOGIN}/test_a.py') == []
    assert _hits(files, f'{LOGIN}/test_c.py') == []


@pytest.mark.parametrize(
    'first, second',
    [
        # Different tiers.
        ('tests/unit/login/test_a.py', 'tests/functional/login/test_a.py'),
        # Different tier subdirectories.
        ('tests/unit/customizations/test_a.py', 'tests/unit/output/test_a.py'),
        # Top-level modules of a tier are not compared.
        ('tests/unit/test_a.py', 'tests/unit/test_b.py'),
    ],
)
def test_only_compares_within_one_tier_subdirectory(first, second):
    files = {first: HOME_REGION, second: HOME_REGION}
    assert _hits(files, first) == []


def test_skips_other_files_that_do_not_parse():
    files = {
        f'{LOGIN}/test_a.py': HOME_REGION,
        f'{LOGIN}/test_b.py': 'def broken(:\n',
    }
    assert _hits(files, f'{LOGIN}/test_a.py') == []


def test_suppressed():
    text = HOME_REGION.replace(
        'def home_region_token(fetch_token):',
        'def home_region_token(fetch_token):  # review-check: allow '
        'no-duplicate-test-fixtures',
    )
    files = {f'{LOGIN}/test_a.py': text, f'{LOGIN}/test_b.py': HOME_REGION}
    assert _hits(files, f'{LOGIN}/test_a.py') == []
    assert _lines(files, f'{LOGIN}/test_b.py') == [5]


def test_scope():
    rule = NoDuplicateTestFixtures()
    assert rule.applies_to(f'{LOGIN}/test_login.py')
    assert rule.applies_to(f'{LOGIN}/conftest.py')
    assert not rule.applies_to(f'{LOGIN}/helpers.py')
    assert not rule.applies_to('awscli/customizations/login/test_x.py')


def test_reads_the_checkout():
    # The fixture now lives in this conftest.py; a copy is reported.
    path = 'tests/unit/customizations/agenttoolkit/test_hint.py'
    text = textwrap.dedent(
        '''\
        import pytest


        @pytest.fixture
        def state_file(tmp_path):
            path = tmp_path / 'agent-toolkit' / 'state.json'
            with patch.object(state, 'STATE_PATH', str(path)):
                yield path
        '''
    )
    vs = check_snippet(RULE, path, text)
    assert [v.line for v in vs] == [5]
    assert 'agenttoolkit/conftest.py' in vs[0].message
