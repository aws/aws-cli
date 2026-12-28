# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest import mock

import pytest
from botocore.exceptions import CredentialDaemonCredentialNotFoundError

from awscli.customizations.credential_daemon.model import CredentialRow
from awscli.customizations.credential_daemon.release import (
    Kept,
    Release,
    Releaser,
    Wording,
)
from awscli.customizations.credential_daemon.results import ClearOutcome

TAGS = {'created-by': 'aws-cli'}
CLI_KEYS = {'credential': 'keys.ci', 'source': 'aws_iam_user', 'tags': TAGS}
CLI_SSO = {'credential': 'sso.acme', 'source': 'aws_idc_sso', 'tags': TAGS}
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
            raise CredentialDaemonCredentialNotFoundError(
                error_msg='gone', code='CREDENTIAL_NOT_FOUND'
            )

    def logout(self, name):
        self.calls.append(('logout', name))
        return mock.Mock(signed_out=True, provider_failed=False)


@pytest.fixture
def make(tmp_path):
    config = tmp_path / 'config'
    socket_path = tmp_path / 'daemon.sock'
    socket_path.touch()
    files = {
        'config_file': str(config),
        'credentials_file': str(tmp_path / 'credentials'),
    }
    session = mock.Mock(full_config={'profiles': {}})
    session.get_config_variable.side_effect = files.get

    def make(rows=(), config_text=''):
        config.write_text(config_text)
        client = FakeClient(str(socket_path), rows)
        releaser = Releaser(session, client=client)
        releaser.runs_here = mock.Mock(return_value=True)
        return releaser, client

    return make


KEYS = Wording.KEYS_MOVE_BACK
LOGIN_BACK = Wording.LOGIN_MOVE_BACK
SSO_MOVE_OUT = Wording.SSO_MOVE_OUT
SSO_REPLACED = Wording.SSO_REPLACED


def release(name, wording, moved=()):
    return Release(
        name,
        wording,
        moved=frozenset(moved),
        subject="profile 'ci'",
        where='~/.aws/credentials',
        copy_of="the keys for profile 'ci'",
        profile='ci',
    )


class TestKinds:
    def test_removes_the_clis_keys(self, make):
        releaser, client = make([CLI_KEYS])
        released = releaser.release(release('keys.ci', KEYS))
        assert released.cleared.outcome is ClearOutcome.CLEARED
        assert client.calls[-1] == ('remove', 'keys.ci')

    @pytest.mark.parametrize(
        'row',
        [{**CLI_KEYS, 'tags': {}}, {**CLI_KEYS, 'source': 'aws_login'}],
        ids=['untagged', 'sign-in'],
    )
    def test_keeps_keys_the_cli_didnt_store(self, make, row):
        releaser, client = make([row])
        released = releaser.release(release('keys.ci', KEYS))
        assert released.kept is Kept.OTHER_KIND
        assert client.calls == ['list_credentials']

    @pytest.mark.parametrize('wording', list(Wording), ids=lambda w: w.name)
    def test_never_removes_keys_another_tool_stored(self, make, wording):
        releaser, client = make([{**CLI_KEYS, 'tags': {}}])
        releaser.release(release('keys.ci', wording))
        assert ('remove', 'keys.ci') not in client.calls

    def test_missing_keys_send_nothing(self, make):
        releaser, client = make()
        released = releaser.release(release('keys.ci', KEYS))
        assert released.cleared.outcome is ClearOutcome.NOT_FOUND
        assert client.calls == ['list_credentials']

    @pytest.mark.parametrize(
        'row, kept',
        [
            ({**LOGIN, 'credential': 'sso.acme'}, Kept.OTHER_KIND),
            ({**CLI_SSO, 'tags': {}}, Kept.NOT_TAGGED),
        ],
        ids=['not-sso', 'untagged'],
    )
    def test_an_sso_move_out_keeps_what_isnt_the_clis_session(
        self, make, row, kept
    ):
        releaser, client = make([row])
        released = releaser.release(release('sso.acme', SSO_MOVE_OUT))
        assert released.kept is kept
        assert client.calls == ['list_credentials']

    @pytest.mark.parametrize('rows', [[CLI_SSO], []], ids=['tagged', 'gone'])
    def test_an_sso_move_out_signs_out_the_clis_session(self, make, rows):
        releaser, client = make(rows)
        released = releaser.release(release('sso.acme', SSO_MOVE_OUT))
        assert released.kept is None
        assert client.calls[-1] == ('logout', 'sso.acme')

    def test_a_replaced_sign_in_keeps_an_sso_session(self, make):
        releaser, client = make([CLI_SSO])
        released = releaser.release(release('sso.acme', SSO_REPLACED))
        assert released.kept is Kept.OTHER_KIND
        assert released.row.name == 'sso.acme'
        assert client.calls == ['list_credentials']

    def test_any_signs_out_without_listing(self, make):
        releaser, client = make([LOGIN])
        released = releaser.release(release('login.dev', LOGIN_BACK))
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
            release('login.dev', LOGIN_BACK, moved=['ci'])
        )
        assert released.kept is Kept.FOR_USERS
        assert released.users == ('dev',)
        assert client.calls == []

    def test_the_moved_profiles_and_skipped_settings_dont_count(self, make):
        # ci's credential_daemon is one tools skip.
        releaser, client = make([LOGIN], self.CONFIG)
        released = releaser.release(
            release('login.dev', LOGIN_BACK, moved=['dev'])
        )
        assert released.kept is None
        assert client.calls == [('logout', 'login.dev')]

    def test_users_are_read_from_the_files_after_the_write(self, make):
        # The session read dev before the write; the files no longer name
        # login.dev.
        releaser, client = make([LOGIN], '[profile dev]\nregion = x\n')
        releaser._session.full_config = {
            'profiles': {'dev': {'credential_daemon': 'login.dev'}}
        }
        released = releaser.release(release('login.dev', LOGIN_BACK))
        assert released.kept is None
        assert client.calls == [('logout', 'login.dev')]

    def test_a_user_the_write_added_keeps_it(self, make):
        # Such as aws configure sso writing an account and role to ci,
        # whose credential_daemon tools skipped before.
        releaser, client = make(
            [LOGIN],
            '[profile ci]\nsso_session = acme\nsso_account_id = 1\n'
            'sso_role_name = r\ncredential_daemon = login.dev\n'
            '[sso-session acme]\nsso_start_url = https://acme\n'
            'sso_region = us-east-1\n',
        )
        released = releaser.release(release('login.dev', LOGIN_BACK))
        assert released.users == ('ci',)
        assert client.calls == []

    def test_the_credentials_file_counts_too(self, make, tmp_path):
        releaser, client = make([CLI_KEYS])
        (tmp_path / 'credentials').write_text(
            '[ci]\ncredential_daemon = keys.ci\n'
        )
        released = releaser.release(release('keys.ci', KEYS, moved=['dev']))
        assert released.users == ('ci',)

    def test_a_file_it_cant_parse_falls_back_to_what_it_read(self, make):
        releaser, client = make([LOGIN], '[profile dev\n')
        releaser._session.full_config = {
            'profiles': {'dev': {'credential_daemon': 'login.dev'}}
        }
        released = releaser.release(release('login.dev', LOGIN_BACK))
        assert released.users == ('dev',)
        assert client.calls == []


class TestReport:
    def test_an_absent_daemon_is_a_note_that_exits_0(self, make, tmp_path):
        releaser, client = make([CLI_KEYS])
        (tmp_path / 'daemon.sock').unlink()
        report = releaser.run(release('keys.ci', KEYS))
        assert report.exit_code == 0
        assert "the keys for profile 'ci'" in report.err[0]
        assert client.calls == []

    def test_unsupported_platform_is_a_warning(self, make):
        releaser, client = make([CLI_KEYS])
        releaser.runs_here.return_value = False
        report = releaser.run(release('keys.ci', KEYS))
        assert report.exit_code == 0
        assert report.err[0].startswith("warning: profile 'ci' moved to")
        assert client.calls == []

    def test_an_sso_move_out_reports_to_the_summary(self, make):
        releaser, client = make([CLI_SSO])
        report = releaser.run(release('sso.acme', SSO_MOVE_OUT))
        assert (report.out, report.err, report.exit_code) == ([], [], 0)
        assert report.lines == [
            "Moved profile 'ci' out of the credential daemon and into "
            '~/.aws/credentials.'
        ]

    def test_removed_keys_print_to_stdout(self, make):
        releaser, client = make([CLI_KEYS])
        report = releaser.run(release('keys.ci', KEYS))
        assert (report.out, report.err, report.exit_code) == (
            ['Removed keys.ci from the credential daemon.'],
            [],
            0,
        )

    def test_a_replaced_sign_in_with_no_daemon_is_a_note(self, make, tmp_path):
        releaser, client = make([LOGIN])
        (tmp_path / 'daemon.sock').unlink()
        report = releaser.run(release('login.dev', SSO_REPLACED))
        assert (report.out, report.err, report.exit_code) == ([], [], 0)
        assert report.notes == [
            "Profile 'ci' no longer uses credential 'login.dev', but it "
            "wasn't signed out: the credential daemon isn't running."
        ]
        assert client.calls == []

    def test_a_sign_in_already_gone_prints_nothing(self, make):
        releaser, client = make()
        client.logout = mock.Mock(
            side_effect=CredentialDaemonCredentialNotFoundError(
                error_msg='gone', code='CREDENTIAL_NOT_FOUND'
            )
        )
        report = releaser.run(release('login.dev', LOGIN_BACK))
        assert (report.out, report.err, report.exit_code) == ([], [], 0)
