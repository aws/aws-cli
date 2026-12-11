# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest import mock

import pytest
from botocore.exceptions import CredentialDaemonCredentialNotFoundError

from awscli.customizations.credential_daemon.model import CredentialRow
from awscli.customizations.credential_daemon.release import (
    Action,
    AfterWrite,
    Expect,
    Kept,
    Release,
    Releaser,
    Wording,
)
from awscli.customizations.credential_daemon.results import ClearOutcome

CLI_KEYS = {
    'credential': 'keys.ci',
    'source': 'aws_iam_user',
    'tags': {'created-by': 'aws-cli'},
}
CLI_SSO = {'credential': 'sso.acme', 'source': 'aws_idc_sso'}
LOGIN = {'credential': 'login.dev', 'source': 'aws_login'}


class FakeClient:
    def __init__(self, socket_path, rows=()):
        self.socket_path = socket_path
        self._rows = [CredentialRow.from_wire(row) for row in rows]
        self.calls = []

    def list_credentials(self):
        self.calls.append('list_credentials')
        return self._rows

    def remove(self, name):
        self.calls.append(('remove', name))
        if name not in [row.name for row in self._rows]:
            raise CredentialDaemonCredentialNotFoundError(name=name)

    def logout(self, name):
        self.calls.append(('logout', name))
        return mock.Mock(signed_out=True, provider_failed=False)


@pytest.fixture
def make(tmp_path):
    config = tmp_path / 'config'
    config.write_text('')
    socket_path = tmp_path / 'daemon.sock'
    socket_path.touch()
    files = {
        'config_file': str(config),
        'credentials_file': str(tmp_path / 'credentials'),
    }
    session = mock.Mock()
    session.get_config_variable.side_effect = files.get

    def make(rows=(), config_text='', **kwargs):
        config.write_text(config_text)
        client = FakeClient(str(socket_path), rows)
        releaser = Releaser(session, client=client, **kwargs)
        releaser.runs_here = mock.Mock(return_value=True)
        return releaser, client

    return make


def release(name, action, expect, moved=()):
    return Release(
        name,
        action,
        expect,
        Wording.KEYS_MOVE_BACK,
        moved=frozenset(moved),
        subject="profile 'ci'",
        where='~/.aws/credentials',
    )


class TestKinds:
    def test_removes_the_clis_keys(self, make):
        releaser, client = make([CLI_KEYS])
        released = releaser.release(
            release('keys.ci', Action.REMOVE, Expect.CLI_KEYS)
        )
        assert released.cleared.outcome is ClearOutcome.CLEARED
        assert client.calls[-1] == ('remove', 'keys.ci')

    @pytest.mark.parametrize(
        'row',
        [
            {**CLI_KEYS, 'tags': {}},
            {**CLI_KEYS, 'source': 'aws_login'},
        ],
    )
    def test_keeps_keys_the_cli_didnt_store(self, make, row):
        releaser, client = make([row])
        released = releaser.release(
            release('keys.ci', Action.REMOVE, Expect.CLI_KEYS)
        )
        assert released.kept is Kept.OTHER_KIND
        assert client.calls == ['list_credentials']

    def test_a_missing_name_sends_nothing(self, make):
        releaser, client = make()
        released = releaser.release(
            release('keys.ci', Action.REMOVE, Expect.CLI_KEYS)
        )
        assert released.cleared.outcome is ClearOutcome.NOT_FOUND
        assert client.calls == ['list_credentials']

    def test_an_sso_sign_out_keeps_another_kind(self, make):
        releaser, client = make([{**LOGIN, 'credential': 'sso.acme'}])
        released = releaser.release(
            release('sso.acme', Action.SIGN_OUT, Expect.SSO_SESSION)
        )
        assert released.kept is Kept.OTHER_KIND
        assert client.calls == ['list_credentials']

    def test_a_replaced_sign_in_keeps_an_sso_session(self, make):
        releaser, client = make([CLI_SSO])
        released = releaser.release(
            release('sso.acme', Action.SIGN_OUT, Expect.NOT_SSO_SESSION)
        )
        assert released.kept is Kept.OTHER_KIND
        assert released.row.name == 'sso.acme'

    def test_any_signs_out_without_listing(self, make):
        releaser, client = make([LOGIN])
        released = releaser.release(
            release('login.dev', Action.SIGN_OUT, Expect.ANY)
        )
        assert released.cleared.outcome is ClearOutcome.CLEARED
        assert client.calls == [('logout', 'login.dev')]


class TestUsers:
    CONFIG = (
        '[profile dev]\ncredential_daemon = login.dev\n'
        '[profile ci]\nsso_session = acme\ncredential_daemon = login.dev\n'
    )

    def test_a_profile_that_uses_it_keeps_it(self, make):
        releaser, client = make([LOGIN], self.CONFIG)
        released = releaser.release(
            release('login.dev', Action.SIGN_OUT, Expect.ANY, moved=['ci'])
        )
        assert released.kept is Kept.FOR_USERS
        assert released.users == ('dev',)
        assert client.calls == []

    def test_the_moved_profiles_dont_count(self, make):
        releaser, client = make([LOGIN], self.CONFIG)
        released = releaser.release(
            release('login.dev', Action.SIGN_OUT, Expect.ANY, moved=['dev'])
        )
        # ci's pointer is one tools skip, so it doesn't keep login.dev.
        assert released.kept is None
        assert client.calls == [('logout', 'login.dev')]

    def test_users_are_read_when_it_runs(self, make, tmp_path):
        releaser, client = make([LOGIN], self.CONFIG)
        (tmp_path / 'config').write_text('[profile dev]\nregion = x\n')
        released = releaser.release(
            release('login.dev', Action.SIGN_OUT, Expect.ANY)
        )
        assert released.kept is None

    def test_a_file_it_cant_parse_falls_back_to_what_it_read(
        self, make, tmp_path
    ):
        releaser, client = make([LOGIN], '[profile dev\n')
        releaser._session.full_config = {
            'profiles': {'dev': {'credential_daemon': 'login.dev'}}
        }
        released = releaser.release(
            release('login.dev', Action.SIGN_OUT, Expect.ANY)
        )
        assert released.users == ('dev',)
        assert client.calls == []


class TestReport:
    def test_an_absent_daemon_is_a_note(self, make, tmp_path):
        releaser, client = make([CLI_KEYS])
        (tmp_path / 'daemon.sock').unlink()
        report = releaser.run(
            release('keys.ci', Action.REMOVE, Expect.CLI_KEYS)
        )
        assert report.exit_code == 0
        assert 'keys.ci' in report.err[0]
        assert client.calls == []

    def test_unsupported_platform_is_a_warning(self, make):
        releaser, client = make([CLI_KEYS])
        releaser.runs_here.return_value = False
        report = releaser.run(
            release('keys.ci', Action.REMOVE, Expect.CLI_KEYS)
        )
        assert report.exit_code == 0
        assert report.err[0].startswith("warning: profile 'ci' moved to")


def test_an_after_write_step_has_no_failed_write_note():
    assert AfterWrite().write_failed_note([]) is None
