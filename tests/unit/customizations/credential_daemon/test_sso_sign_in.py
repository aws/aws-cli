# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from dataclasses import replace

import pytest
from botocore.exceptions import (
    CredentialDaemonProtocolError,
    CredentialDaemonProviderUnavailableError,
    CredentialDaemonRequestRejectedError,
)

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.command import (
    refuses_redirect_port,
)
from awscli.customizations.credential_daemon.model import CredentialRow
from awscli.customizations.credential_daemon.names import is_cli_sso_row
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.ask import Choice
from awscli.customizations.credential_daemon.storage.decide import (
    StorageDecision,
    StorageTarget,
)
from awscli.customizations.credential_daemon.storage.lines import (
    OLDER_SDKS_URL as URL,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    ShadowedWriteError,
)
from awscli.customizations.credential_daemon.storage.values import (
    ConfigSection,
    ConfigSectionKind,
    CredentialLocation,
    SessionGroup,
    SSOSessionProfiles,
    StartUrlGroup,
    StorageContext,
    StorageDecisionSource,
    StorageQuestionKind,
)
from awscli.customizations.credential_daemon.storage.view import (
    BrokenCredentialDaemonSetting,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.sso.credential_daemon import (
    CredentialDaemonSSOSignInHandler,
    flow_fields,
    sign_in_failed_message,
)
from awscli.customizations.sso.file_move import MoveToDaemon, MoveToFiles
from awscli.customizations.sso.storage_flow import (
    SSOStorageFlow,
    SSOWrites,
)
from tests import mock

ACME = SessionGroup('acme')
ACME_SECTION = ConfigSection(ConfigSectionKind.SSO_SESSION, 'acme')


@pytest.mark.parametrize(
    'group, use_device_code, redirect_port, fields',
    [
        pytest.param(ACME, False, None, {}, id='default: authorization code'),
        pytest.param(
            ACME, True, None, {'remote': True}, id='--use-device-code'
        ),
        pytest.param(
            ACME, False, 8400, {'callback_port': 8400}, id='--redirect-port'
        ),
        pytest.param(
            ACME,
            True,
            8400,
            {'remote': True},
            id='device code listens on no port',
        ),
        pytest.param(
            StartUrlGroup('https://acme.awsapps.com/start'),
            False,
            8400,
            {'remote': True},
            id='a legacy group signs in with device code only',
        ),
    ],
)
def test_flow_fields(group, use_device_code, redirect_port, fields):
    assert flow_fields(group, use_device_code, redirect_port) == fields


@pytest.mark.parametrize(
    'port, use_device_code, refused',
    [
        (None, False, False),
        (1024, False, False),
        (65535, False, False),
        (80, False, True),
        (1023, False, True),
        (80, True, False),
    ],
)
def test_refuses_redirect_port(port, use_device_code, refused):
    assert refuses_redirect_port(port, not use_device_code) is refused


class TestSignInFailedMessage:
    def test_auth_code_refused(self):
        error = CredentialDaemonProviderUnavailableError(
            code='PROVIDER_UNAVAILABLE',
            data={'reason': 'auth_code_refused'},
            daemon_message='IAM Identity Center refused the sign-in: x',
        )
        assert sign_in_failed_message(error) == (
            'IAM Identity Center refused the sign-in: x.\n'
            'To sign in with a device code instead, run this command again '
            'with --use-device-code.'
        )

    def test_redirect_timeout(self):
        error = CredentialDaemonRequestRejectedError(
            error_msg='timed out',
            code='AUTH_TIMEOUT',
            data={'reason': 'redirect_timeout'},
            daemon_message='OAuth login timed out (5 minutes)',
        )
        assert sign_in_failed_message(error) == (
            'OAuth login timed out (5 minutes).\n'
            'If the browser is on another device, run this command again '
            'with --use-device-code (and --no-browser if this machine has '
            'none).'
        )

    @pytest.mark.parametrize(
        'data',
        [
            {},
            {'reason': 'something_else'},
            {'reason': None},
        ],
    )
    def test_any_other_error_is_none(self, data):
        error = CredentialDaemonRequestRejectedError(
            error_msg='auth_code_refused', code='AUTH_TIMEOUT', data=data
        )
        assert sign_in_failed_message(error) is None


class TestHandler:
    def show(self, progress):
        shown = mock.Mock()
        CredentialDaemonSSOSignInHandler(shown)(progress)
        return shown.call_args[1]

    def test_authorize_url(self):
        assert self.show({'type': 'authorize_url', 'url': 'https://x/a'}) == {
            'userCode': None,
            'verificationUri': 'https://x/a',
            'verificationUriComplete': 'https://x/a',
            'cross_device_flag': '--use-device-code',
        }

    def test_an_authorize_url_for_a_device_code_sign_in_is_refused(self):
        shown = mock.Mock()
        handler = CredentialDaemonSSOSignInHandler(shown, use_device_code=True)
        with pytest.raises(CredentialDaemonProtocolError) as e:
            handler({'type': 'authorize_url', 'url': 'https://x/a'})
        assert str(e.value) == (
            "This version of the credential daemon doesn't support "
            '--use-device-code. Update it, or run this command again without '
            '--use-device-code.'
        )
        shown.assert_not_called()

    def test_device_code_with_the_bare_url(self):
        assert self.show(
            {
                'type': 'device_code',
                'user_code': 'ABCD-EFGH',
                'verification_uri': 'https://x/device',
            }
        ) == {
            'userCode': 'ABCD-EFGH',
            'verificationUri': 'https://x/device',
            'verificationUriComplete': None,
            'cross_device_flag': None,
        }

    def test_device_code_with_the_complete_url(self):
        shown = self.show(
            {
                'type': 'device_code',
                'user_code': 'ABCD-EFGH',
                'verification_uri': 'https://x/device',
                'verification_uri_complete': 'https://x/device?c=1',
            }
        )
        assert shown['verificationUriComplete'] == 'https://x/device?c=1'

    def test_control_characters_are_removed(self):
        shown = self.show(
            {'type': 'authorize_url', 'url': 'https://x/\x1b[2Ja'}
        )
        assert shown['verificationUri'] == 'https://x/[2Ja'

    @pytest.mark.parametrize(
        'progress',
        [
            {'type': 'authorize_url'},
            {'type': 'authorize_url', 'url': ''},
            {'type': 'device_code', 'verification_uri': 'https://x'},
            {'type': 'device_code', 'user_code': 'A'},
        ],
    )
    def test_a_step_without_its_fields_fails(self, progress):
        with pytest.raises(CredentialDaemonProtocolError):
            CredentialDaemonSSOSignInHandler(mock.Mock())(progress)

    @pytest.mark.parametrize(
        'kind',
        [
            'select_account',
            'select_role',
            'enter_account_id',
            'enter_role_name',
        ],
    )
    def test_a_selection_cancels(self, kind):
        with pytest.raises(ConfigurationError) as e:
            CredentialDaemonSSOSignInHandler(mock.Mock())({'type': kind})
        assert "run 'aws configure sso'" in str(e.value)

    @pytest.mark.parametrize(
        'progress',
        [
            {'type': 'authorize_url', 'url': 'file:///etc/passwd'},
            {'type': 'authorize_url', 'url': 'javascript:alert(1)'},
            {'type': 'authorize_url', 'url': '--new-window=x'},
            {'type': 'authorize_url', 'url': 'http://x/a'},
            {
                'type': 'device_code',
                'user_code': 'A',
                'verification_uri': 'x-app://open',
            },
            {
                'type': 'device_code',
                'user_code': 'A',
                'verification_uri': 'https://x/device',
                'verification_uri_complete': 'file:///x',
            },
        ],
    )
    def test_only_https_urls_are_opened(self, progress):
        shown = mock.Mock()
        with pytest.raises(CredentialDaemonProtocolError) as e:
            CredentialDaemonSSOSignInHandler(shown)(progress)
        assert "isn't https" in str(e.value)
        shown.assert_not_called()

    def test_other_progress_is_ignored(self):
        shown = mock.Mock()
        assert (
            CredentialDaemonSSOSignInHandler(shown)({'type': 'polling'})
            is None
        )
        shown.assert_not_called()


@pytest.mark.parametrize(
    'source, expected',
    [('aws_idc_sso', True), ('aws_login', False), (None, False)],
)
def test_is_cli_sso_row(source, expected):
    row = CredentialRow.from_wire({'credential': 'sso.acme', 'source': source})
    assert is_cli_sso_row(row) is expected


def target(
    profile='dev',
    eligible=('dev', 'prod'),
    in_daemon=(),
    ignored=None,
    broken_signer=None,
    token_readers=(),
    saved=None,
    adds_profile=False,
):
    return StorageTarget(
        profile=profile,
        answer_section=ACME_SECTION,
        env_raw=None,
        saved_raw=saved,
        where='sso-session "acme"',
        own_key=False,
        group=ACME,
        session_profiles=SSOSessionProfiles(
            eligible=eligible,
            in_daemon=in_daemon,
            token_readers=token_readers,
            adds_profile=adds_profile,
        ),
        broken_signer=broken_signer,
        ignored_profile_raw=ignored,
    )


def choice(
    storage=CredentialLocation.DAEMON,
    new_answer=True,
    source=None,
    **target_args,
):
    decision = StorageDecision(
        target(**target_args),
        StorageContext(StorageQuestionKind.SSO, may_ask=True),
    )
    if source is None:
        source = (
            StorageDecisionSource.NEW_ANSWER
            if new_answer
            else StorageDecisionSource.SAVED
        )
    return Choice(decision, storage, source)


class TestLines:
    def question(self, **target_args):
        decision = StorageDecision(
            target(**target_args), StorageContext(StorageQuestionKind.SSO)
        )
        return lines.question(decision, '~/.aws/credentials')

    def test_the_question(self):
        assert self.question() == (
            "Store sso-session 'acme' (profiles: 'dev', 'prod') in the "
            'credential daemon instead of in ~/.aws?\n'
            "Older AWS SDKs can't use these profiles: they don't read the "
            f'credential daemon. For a workaround, see {URL} [Y/n] '
        )

    def test_the_question_for_one_profile(self):
        assert self.question(eligible=('dev',)).endswith(
            "Older AWS SDKs can't use this profile: they don't read the "
            f'credential daemon. For a workaround, see {URL} [Y/n] '
        )

    def test_the_question_cuts_a_long_list_short(self):
        names = tuple(f'p{i}' for i in range(10))
        assert "(profiles: 'p0', 'p1', 'p2' and 7 more)" in self.question(
            eligible=names
        )

    def test_the_question_with_no_profile_to_list(self):
        assert self.question(eligible=()) == (
            "Store sso-session 'acme' in the credential daemon instead of in "
            "~/.aws?\nOlder AWS SDKs can't use its profiles: they don't "
            f'read the credential daemon. For a workaround, see {URL} [Y/n] '
        )

    @pytest.mark.parametrize(
        'eligible, listed, them',
        [
            (('dev',), "'dev' and the new profile", 'these profiles'),
            ((), 'the new profile', 'this profile'),
        ],
    )
    def test_the_question_for_a_profile_being_added(
        self, eligible, listed, them
    ):
        assert self.question(eligible=eligible, adds_profile=True) == (
            f"Store sso-session 'acme' (profiles: {listed}) in the credential "
            "daemon instead of in ~/.aws?\nOlder AWS SDKs can't use "
            f"{them}: they don't read the credential daemon. For a "
            f'workaround, see {URL} [Y/n] '
        )

    def test_other_kinds_keep_their_questions(self):
        decision = StorageDecision(
            target(), StorageContext(StorageQuestionKind.SESSION)
        )
        assert lines.question(decision, '~/.aws/credentials').startswith(
            'The credential daemon is installed on this machine.'
        )

    @pytest.mark.parametrize(
        'names, line',
        [
            ((), None),
            (
                ('prod',),
                "Profile 'prod' now gets its credentials from the credential "
                'daemon.',
            ),
            (
                ('a', 'b', 'c', 'd'),
                "Profiles 'a', 'b', 'c' and 1 more now get their credentials "
                'from the credential daemon.',
            ),
        ],
    )
    def test_daemon_setting_line(self, names, line):
        assert lines.daemon_setting_line(names) == line

    def test_saved_line_names_the_session(self):
        assert lines.saved_line(
            choice(storage=CredentialLocation.FILE), '~/.aws/credentials'
        ) == (
            "Saved credential_storage = file for sso-session 'acme'. To use "
            'the credential daemon from the next sign-in: aws configure set '
            'credential_storage daemon --sso-session acme'
        )

    def test_ignored_storage_warning(self):
        assert lines.ignored_storage_warning(target(ignored='file')) == (
            "warning: credential_storage in profile 'dev' is ignored by aws "
            'sso login, because the profile uses '
            "sso-session 'acme'."
        )
        assert lines.ignored_storage_warning(target()) is None

    def test_no_ignored_storage_warning_when_both_agree(self):
        assert (
            lines.ignored_storage_warning(
                target(ignored='File ', saved='file')
            )
            is None
        )

    def test_broken_signer_note(self):
        broken = BrokenCredentialDaemonSetting(
            'my\x1bkeys', 'The value "my\x1bkeys" is bad'
        )
        assert lines.broken_signer_note(('d\x1bev', broken)) == (
            "Note: profile 'dev' doesn't use this sign-in: The value "
            '"mykeys" is bad.'
        )
        assert lines.broken_signer_note(None) is None


class TestScopesLines:
    def test_the_note_and_the_changed_line(self):
        t = target()
        assert lines.scopes_note(t) == (
            "Signed in with files: sso-session 'acme' sets "
            "sso_registration_scopes, which the credential daemon doesn't "
            'support.'
        )
        assert lines.scopes_changed_line(t) == (
            "Changed credential_storage for sso-session 'acme' to file. To "
            'use the credential daemon after removing '
            'sso_registration_scopes: aws configure set credential_storage '
            'daemon --sso-session acme'
        )

    @pytest.mark.parametrize(
        'saved, env, in_terminal, socket, printed',
        [
            ('daemon', None, False, False, True),
            (None, 'Daemon ', False, False, True),
            (None, None, True, True, True),
            (None, None, False, True, False),
            (None, None, True, False, False),
            ('file', None, False, False, False),
        ],
    )
    def test_when_the_note_prints(
        self, saved, env, in_terminal, socket, printed
    ):
        from dataclasses import replace

        t = replace(target(), saved_raw=saved, env_raw=env)
        c = Choice(
            StorageDecision(t, StorageContext(StorageQuestionKind.SSO)),
            CredentialLocation.FILE,
            StorageDecisionSource.SCOPES,
        )
        line = lines.storage_line(c, in_terminal, lambda: socket)
        assert (line is not None) is printed

    def test_no_eligible_profile_prints_nothing(self):
        c = Choice(
            StorageDecision(target(), StorageContext(StorageQuestionKind.SSO)),
            CredentialLocation.FILE,
            StorageDecisionSource.NO_SESSION_PROFILES,
        )
        assert lines.storage_line(c, True, lambda: True) is None


class TestFilesNoteBeforeTheSignIn:
    @pytest.mark.parametrize(
        'source',
        [StorageDecisionSource.SCOPES, StorageDecisionSource.TOKEN_READER],
    )
    def test_before_the_sign_in_only_the_tense_changes(self, source):
        t = target(token_readers=('ci',))
        c = Choice(
            StorageDecision(t, StorageContext(StorageQuestionKind.SSO)),
            CredentialLocation.FILE,
            source,
        )
        after = lines.storage_line(c, True, lambda: True)
        before = lines.storage_line(c, True, lambda: True, before_sign_in=True)
        assert after.startswith('Signed in with files: ')
        assert before == (
            'Signs in with files: ' + after[len('Signed in with files: ') :]
        )


class TestTokenReaderLines:
    def test_the_note_and_the_changed_line(self):
        t = target(token_readers=('c\x1bi', 'ci2'))
        assert lines.token_reader_note(t) == (
            "Signed in with files: profile 'ci' on sso-session 'acme' reads "
            "the SSO token from ~/.aws/sso/cache, which the credential daemon "
            "doesn't serve."
        )
        assert lines.token_reader_changed_line(t) == (
            "Changed credential_storage for sso-session 'acme' to file."
        )

    def test_with_scopes_the_changed_line_says_both(self):
        t = target(token_readers=('ci',))
        assert lines.scopes_changed_line(t) == (
            "Changed credential_storage for sso-session 'acme' to file. To "
            'use the credential daemon after removing '
            'sso_registration_scopes and once no profile on it reads the SSO '
            'token: aws configure set credential_storage daemon '
            '--sso-session acme'
        )

    def test_the_changed_line_names_a_session_with_a_space_as_is(self):
        t = replace(
            target(token_readers=('ci',)),
            answer_section=ConfigSection(
                ConfigSectionKind.SSO_SESSION, 'my team'
            ),
            group=SessionGroup('my team'),
        )
        assert lines.token_reader_changed_line(t) == (
            "Changed credential_storage for sso-session 'my team' to file."
        )

    @pytest.mark.parametrize(
        'saved, env, in_terminal, socket, printed',
        [
            ('daemon', None, False, False, True),
            (None, 'daemon', False, False, True),
            (None, None, True, True, True),
            (None, None, False, True, False),
            (None, None, True, False, False),
        ],
    )
    def test_when_the_note_prints(
        self, saved, env, in_terminal, socket, printed
    ):
        from dataclasses import replace

        t = replace(
            target(token_readers=('ci',)), saved_raw=saved, env_raw=env
        )
        c = Choice(
            StorageDecision(t, StorageContext(StorageQuestionKind.SSO)),
            CredentialLocation.FILE,
            StorageDecisionSource.TOKEN_READER,
        )
        line = lines.storage_line(c, in_terminal, lambda: socket)
        assert (line == lines.token_reader_note(t)) is printed
        assert (line is None) is not printed


class FakeStorage:
    def __init__(self):
        self.storage_line = mock.Mock(return_value=None)
        self.saved_line = mock.Mock(return_value=None)

    def values_for_write(self, choice):
        from awscli.customizations.credential_daemon.storage.values import (
            WritePlan,
        )

        if not choice.new_answer:
            return WritePlan(choice.profile, {})
        return WritePlan(
            choice.profile,
            {},
            {ACME_SECTION: {'credential_storage': choice.storage.value}},
        )


def flow(writer=None):
    session = mock.Mock()
    session.full_config = {'profiles': {}}
    session.get_config_variable.return_value = '/tmp/x/config'
    return SSOStorageFlow(
        session,
        storage=FakeStorage(),
        sign_in=mock.Mock(),
        config_writer=writer or mock.Mock(),
        token_dir='/nonexistent/sso-cache',
        credentials_dir='/nonexistent/cli-cache',
    )


class TestPlan:
    @pytest.fixture(autouse=True)
    def no_credentials_file(self):
        with mock.patch(
            'awscli.customizations.sso.storage_flow.refuse_shadowed_sections'
        ) as refuse:
            self.refuse = refuse
            yield

    def test_a_yes_saves_the_answer_and_sets_every_daemon_setting(self):
        writes = flow().plan(choice())
        assert writes.sections == {
            ACME_SECTION: {'credential_storage': 'daemon'},
            ConfigSection(ConfigSectionKind.PROFILE, 'dev'): {
                'credential_daemon': 'sso.acme'
            },
            ConfigSection(ConfigSectionKind.PROFILE, 'prod'): {
                'credential_daemon': 'sso.acme'
            },
        }
        self.refuse.assert_called_once_with(mock.ANY, writes.sections)

    def test_a_no_saves_only_the_answer(self):
        writes = flow().plan(choice(storage=CredentialLocation.FILE))
        assert writes.sections == {
            ACME_SECTION: {'credential_storage': 'file'}
        }
        assert writes.after == []

    def test_named_profiles_get_no_write(self):
        writes = flow().plan(choice(new_answer=False, in_daemon=('dev',)))
        assert list(writes.sections) == [
            ConfigSection(ConfigSectionKind.PROFILE, 'prod')
        ]

    def test_no_eligible_profile_writes_nothing(self):
        writes = flow().plan(choice(new_answer=False, eligible=()))
        assert writes.sections == {}

    @pytest.mark.parametrize(
        'saved, rewritten',
        [('daemon', True), (' DAEMON', True), ('file', False), (None, False)],
    )
    def test_scopes_rewrite_a_saved_daemon(self, saved, rewritten):
        from dataclasses import replace

        t = replace(target(), saved_raw=saved)
        c = Choice(
            StorageDecision(t, StorageContext(StorageQuestionKind.SSO)),
            CredentialLocation.FILE,
            StorageDecisionSource.SCOPES,
        )
        writes = flow().plan(c)
        if rewritten:
            assert writes.sections == {
                ACME_SECTION: {'credential_storage': 'file'}
            }
            assert writes.changed == [lines.scopes_changed_line(t)]
        else:
            assert writes.sections == {}
            assert writes.changed == []

    @pytest.mark.parametrize(
        'saved, rewritten', [('daemon', True), ('file', False), (None, False)]
    )
    def test_a_token_reader_rewrites_a_saved_daemon(self, saved, rewritten):
        from dataclasses import replace

        t = replace(target(token_readers=('ci',)), saved_raw=saved)
        c = Choice(
            StorageDecision(t, StorageContext(StorageQuestionKind.SSO)),
            CredentialLocation.FILE,
            StorageDecisionSource.TOKEN_READER,
        )
        writes = flow().plan(c)
        if rewritten:
            assert writes.sections == {
                ACME_SECTION: {'credential_storage': 'file'}
            }
            assert writes.changed == [lines.token_reader_changed_line(t)]
        else:
            assert writes.sections == {}
            assert writes.changed == []

    def test_a_move_out_removes_the_daemon_settings(self):
        writes = flow().plan(
            choice(
                storage=CredentialLocation.FILE,
                new_answer=False,
                in_daemon=('dev',),
            )
        )
        assert writes.sections == {
            ConfigSection(ConfigSectionKind.PROFILE, 'dev'): {
                'credential_daemon': None
            }
        }
        assert [type(step) for step in writes.after] == [MoveToFiles]

    def test_a_move_out_needs_a_named_profile(self):
        writes = flow().plan(
            choice(storage=CredentialLocation.FILE, new_answer=False)
        )
        assert writes.after == []

    def test_the_token_reader_signing_in_moves_out(self):
        from dataclasses import replace

        t = replace(
            target(profile='ci', in_daemon=('dev',), token_readers=('ci',)),
            sso_without_role_key='sso_session',
        )
        c = Choice(
            StorageDecision(t, StorageContext(StorageQuestionKind.SSO)),
            CredentialLocation.FILE,
            StorageDecisionSource.TOKEN_READER,
        )
        writes = flow().plan(c)
        assert writes.sections == {
            ConfigSection(ConfigSectionKind.PROFILE, 'dev'): {
                'credential_daemon': None
            }
        }
        assert [type(step) for step in writes.after] == [MoveToFiles]

    def test_a_move_in_needs_the_token_file(self, tmp_path):
        f = flow()
        f._token_dir = str(tmp_path)
        assert not any(
            isinstance(step, MoveToDaemon) for step in f.plan(choice()).after
        )
        (tmp_path / f'{ACME.cache_key()}.json').write_text('{}')
        assert any(
            isinstance(step, MoveToDaemon) for step in f.plan(choice()).after
        )
        writes = f.plan(choice(storage=CredentialLocation.FILE))
        assert not any(isinstance(step, MoveToDaemon) for step in writes.after)

    def test_a_refused_write_stops_the_plan(self):
        self.refuse.side_effect = ShadowedWriteError('shadowed')
        with pytest.raises(ShadowedWriteError):
            flow().plan(choice())


class TestFinish:
    @pytest.fixture(autouse=True)
    def no_credentials_file(self):
        with mock.patch(
            'awscli.customizations.sso.storage_flow.refuse_shadowed_sections'
        ):
            yield

    def test_writes_each_section_then_runs_the_steps(self):
        writer = mock.Mock()
        step = mock.Mock()
        step.release.return_value = 0
        writes = SSOWrites(
            sections={
                ACME_SECTION: {'credential_storage': 'daemon'},
                ConfigSection(ConfigSectionKind.PROFILE, 'dev'): {
                    'credential_daemon': 'sso.acme'
                },
            },
            after=[step],
        )
        assert flow(writer).finish(choice(), writes) == 0
        assert [c[0][0] for c in writer.update_config.call_args_list] == [
            {
                '__section__': 'sso-session acme',
                'credential_storage': 'daemon',
            },
            {'__section__': 'profile dev', 'credential_daemon': 'sso.acme'},
        ]
        step.release.assert_called_once_with()

    def test_a_failed_write_says_what_was_written_and_runs_no_step(
        self, capsys
    ):
        writer = mock.Mock()
        writer.update_config.side_effect = [None, OSError('disk full')]
        step = mock.Mock(spec=['release'])
        writes = SSOWrites(
            sections={
                ACME_SECTION: {'credential_storage': 'daemon'},
                ConfigSection(ConfigSectionKind.PROFILE, 'dev'): {
                    'credential_daemon': 'sso.acme'
                },
            },
            after=[step],
        )
        assert flow(writer).finish(choice(), writes) == 1
        step.release.assert_not_called()
        assert capsys.readouterr().err == (
            "Signed in, but the config file wasn't updated: disk full. "
            "Written so far: sso-session 'acme'. Sign in again to finish. "
            'The new session was signed out of the credential daemon.\n'
        )

    def test_after_a_failed_write_only_the_storage_line_prints(self):
        writer = mock.Mock()
        writer.update_config.side_effect = OSError('disk full')
        f = flow(writer)
        f.storage.storage_line.return_value = 'stored'
        f.storage.saved_line.return_value = 'saved'
        c = choice(
            in_daemon=('prod',),
            broken_signer=(
                'dev',
                BrokenCredentialDaemonSetting('my keys', 'bad value'),
            ),
        )
        writes = f.plan(c)
        assert f.finish(c, writes) == 1
        assert f.summary_lines(c, writes) == (
            ['stored'],
            ["Note: profile 'dev' doesn't use this sign-in: bad value."],
        )

    def test_a_step_that_leaves_something_exits_1(self):
        step = mock.Mock()
        step.release.return_value = 1
        assert flow().finish(choice(), SSOWrites(after=[step])) == 1


class TestMovedInLine:
    def test_names_what_was_deleted(self):
        from awscli.customizations.sso.file_move import moved_in_line

        assert moved_in_line("sso-session 'acme'", []) == (
            "Moved sso-session 'acme' into the credential daemon."
        )
        assert moved_in_line(
            "sso-session 'a\x1bcme'", ['files in ~/.aws/sso/cache']
        ) == (
            "Moved sso-session 'acme' into the credential daemon and deleted "
            'its files in ~/.aws/sso/cache.'
        )


class TestMoveToFilesRelease:
    def test_an_unsupported_platform_warns_and_exits_0(self):
        from types import SimpleNamespace

        from awscli.customizations.credential_daemon.results import (
            Cleared,
            ClearOutcome,
        )

        group = mock.Mock()
        group.label.return_value = "sso-session 'acme'"
        group.credential_name.return_value = 'sso.acme'
        profiles = SimpleNamespace(in_daemon=[], refused_named=[])
        target = SimpleNamespace(group=group, session_profiles=profiles)
        step = MoveToFiles(mock.Mock(), target, client=mock.Mock())
        step._releaser.users = lambda release: ()
        step._releaser.clear_old_copy = lambda sign_out: Cleared(
            ClearOutcome.UNSUPPORTED_PLATFORM
        )
        assert step.release() == 0
        assert step.lines == []
        assert len(step.notes) == 1
        assert "can't be cleared on this platform" in step.notes[0]


class TestSectionName:
    def test_the_last_of_several_sections_for_a_name_wins(self, tmp_path):
        from awscli.customizations.sso.storage_flow import _section_name

        path = tmp_path / 'config'
        path.write_text('[profile dev]\na = 1\n[profile  dev]\nb = 2\n')
        section = ConfigSection(ConfigSectionKind.PROFILE, 'dev')
        assert _section_name(str(path), section) == 'profile  dev'
