# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import os
import webbrowser

import pytest

from awscli.compat import is_windows
from tests import mock
from tests.functional.credential_daemon.login_helpers import (
    login,
    read_config,
)
from tests.utils.credential_daemon import (
    DEFAULT_PRINCIPAL,
    KIND_IAM_USER,
    KIND_LOGIN,
    KIND_SSO,
    NO_SESSION,
    RawClient,
    RawRpcError,
)
from tests.utils.credential_daemon.fake_harness import FakeHarness
from tests.utils.credential_daemon.real import (
    HARNESS_FIXTURE,
    RealCredentialDaemon,
    real_daemon,
)

BOB = 'arn:aws:sts::123456789012:assumed-role/Bob/bob'
BOB_USER = 'arn:aws:iam::123456789012:user/bob'
CAROL_USER = 'arn:aws:iam::123456789012:user/carol'


pytestmark = pytest.mark.skipif(
    is_windows, reason='The fake credential daemon needs Unix sockets'
)


# Every test here takes the real-target path on the fake, on either
# target, so that path runs in every test run.
@pytest.fixture
def credential_daemon_harness():
    return FakeHarness()


@pytest.fixture
def fake(request, monkeypatch, credential_daemon_harness):
    yield from real_daemon(request, monkeypatch)


def real_daemon_on(harness, monkeypatch):
    request = mock.Mock(param=None)
    request.getfixturevalue.return_value = harness
    return real_daemon(request, monkeypatch)


def bootstrap_keys(daemon, name, keys):
    access_key_id, secret = keys
    with RawClient(daemon.socket_path) as client:
        return client.call(
            'credential/bootstrap',
            {
                'credential': name,
                'provider': {
                    'type': KIND_IAM_USER,
                    'access_key_id': access_key_id,
                    'secret_access_key': secret,
                    'region': 'us-west-2',
                },
            },
        )


def test_the_fake_is_a_real_credential_daemon(fake):
    assert isinstance(fake, RealCredentialDaemon)
    assert isinstance(webbrowser.open, mock.Mock)
    assert isinstance(webbrowser.open_new_tab, mock.Mock)


@pytest.mark.parametrize(
    'kind, principal',
    [
        (KIND_LOGIN, BOB),
        (KIND_IAM_USER, BOB_USER),
        (KIND_SSO, DEFAULT_PRINCIPAL),
    ],
)
def test_seed_signs_in_and_reads_back(fake, kind, principal):
    credential = fake.seed('dev', kind=kind, principal=principal)
    assert (credential.kind, credential.status) == (kind, 'active')
    if kind != KIND_SSO:
        # Read back from the keys credential/get hands out.
        assert credential.principal == principal


def test_seed_signed_out_clears_the_session(fake):
    credential = fake.seed('dev', status=NO_SESSION, tags={'team': 'a'})
    assert (credential.status, credential.tags) == (NO_SESSION, {'team': 'a'})
    assert credential.secrets is None


def test_same_users_keys_replace_without_approval(
    fake, credential_daemon_harness
):
    fake.seed('ci', kind=KIND_IAM_USER, principal=BOB_USER)
    keys = credential_daemon_harness.iam_keys(BOB_USER)
    assert bootstrap_keys(fake, 'ci', keys) == {}
    assert fake.credential('ci').principal == BOB_USER


def test_another_users_keys_need_approval(fake, credential_daemon_harness):
    fake.seed('ci', kind=KIND_IAM_USER, principal=BOB_USER)
    keys = credential_daemon_harness.iam_keys(CAROL_USER)
    with pytest.raises(RawRpcError) as e:
        bootstrap_keys(fake, 'ci', keys)
    assert e.value.data_code == 'APPROVAL_REQUIRED'
    assert fake.credential('ci').principal == BOB_USER


def test_aws_login_follows_the_sign_in_page(fake, aws_dir, browser, capsys):
    fake.next_principal = BOB
    login(fake, storage_answer=True)
    assert read_config(aws_dir) == (
        '[profile dev]\n'
        'credential_storage = daemon\n'
        'credential_daemon = login.123456789012-role-Bob\n'
    )
    assert fake.credential('login.123456789012-role-Bob').principal == BOB
    assert f'Signed in as {BOB}' in capsys.readouterr().out
    assert browser.call_args[0][0].startswith(fake.sign_in_origin(None))


def test_each_call_opens_a_new_connection(fake):
    with RawClient(fake.socket_path) as client:
        client.close()
        assert client.call('system/health')


def test_following_with_no_sign_in_waiting_is_an_error(
    fake, credential_daemon_harness
):
    credential_daemon_harness.follow('https://signin.invalid/')
    assert credential_daemon_harness.errors == [
        'https://signin.invalid/: no sign-in was waiting'
    ]
    credential_daemon_harness.errors.clear()


def test_the_harness_env_is_set(monkeypatch):
    harness = FakeHarness()
    harness.env['AWS_CA_BUNDLE'] = '/ca.pem'
    daemon = real_daemon_on(harness, monkeypatch)
    next(daemon)
    assert os.environ['AWS_CA_BUNDLE'] == '/ca.pem'
    daemon.close()


def test_a_failed_sign_in_page_fails_the_test(monkeypatch):
    harness = FakeHarness()
    daemon = real_daemon_on(harness, monkeypatch)
    next(daemon)
    harness.errors.append('https://signin.invalid/: 500')
    with pytest.raises(pytest.fail.Exception, match='signin.invalid'):
        next(daemon)


def test_the_real_target_needs_the_harness_fixture(monkeypatch):
    request = mock.Mock(param=None)
    request.getfixturevalue.side_effect = pytest.FixtureLookupError(
        HARNESS_FIXTURE, request
    )
    with pytest.raises(pytest.fail.Exception, match=HARNESS_FIXTURE):
        next(real_daemon(request, monkeypatch))
