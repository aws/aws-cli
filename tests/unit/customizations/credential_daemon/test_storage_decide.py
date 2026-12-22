# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from botocore.exceptions import CredentialDaemonNotRunningError

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.messages import (
    raise_if_refused,
    refusal_error,
)
from awscli.customizations.credential_daemon.storage.decide import (
    StorageDecision,
    StorageTarget,
    decide,
    files_without_setting,
)
from awscli.customizations.credential_daemon.storage.setting import (
    env_raw,
    env_setting,
    raw_setting,
)
from awscli.customizations.credential_daemon.storage.values import (
    UNSET,
    ConfigSection,
    ConfigSectionKind,
    CredentialLocation,
    StorageContext,
    StorageDecisionSource,
    StorageRefusal,
    StorageRefusalCode,
    StorageSetting,
    parse_setting,
    parse_storage,
)
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from tests import mock

COMMAND = 'awscli.customizations.credential_daemon.command'


def target(**fields):
    values = {
        'profile': 'dev',
        'answer_section': ConfigSection(ConfigSectionKind.PROFILE, 'dev'),
        'env_raw': None,
        'saved_raw': None,
        'where': 'profile "dev"',
        'own_key': False,
    }
    values.update(fields)
    return StorageTarget(**values)


class TestParseStorage:
    @pytest.mark.parametrize(
        'raw, storage',
        [
            ('daemon', CredentialLocation.DAEMON),
            (' File\n', CredentialLocation.FILE),
        ],
    )
    def test_values_ignore_case_and_spaces(self, raw, storage):
        assert parse_storage(raw, 'X') is storage

    def test_an_invalid_value_is_a_refusal(self):
        assert parse_storage('yes', 'X') == StorageRefusal(
            StorageRefusalCode.INVALID_VALUE, ('yes', 'X')
        )

    def test_a_value_that_isnt_one_line_is_a_refusal(self):
        assert parse_storage({'a': 'b'}, 'X') == StorageRefusal(
            StorageRefusalCode.NOT_ONE_VALUE, ('X',)
        )


class TestParseSetting:
    def test_none_is_unset(self):
        assert parse_setting(None, 'X') is UNSET
        assert not UNSET.says(CredentialLocation.FILE)

    def test_a_value_keeps_what_it_names(self):
        setting = parse_setting(' Daemon', 'X')
        assert setting == StorageSetting(' Daemon', CredentialLocation.DAEMON)
        assert setting.says(CredentialLocation.DAEMON)
        assert not setting.says(CredentialLocation.FILE)

    def test_an_invalid_value_keeps_its_refusal(self):
        setting = parse_setting('yes', 'X')
        assert setting.refusal == parse_storage('yes', 'X')
        assert setting.storage is None


class TestSettingReader:
    @pytest.mark.parametrize('value', [None, '', ' ', '\t\n'])
    def test_an_unset_or_blank_variable_is_none(self, value):
        environ = {} if value is None else {'AWS_CREDENTIAL_STORAGE': value}
        assert env_raw(environ) is None

    def test_the_variable_is_kept_as_set(self):
        assert env_raw({'AWS_CREDENTIAL_STORAGE': ' Daemon '}) == ' Daemon '

    def test_the_variable_parsed(self):
        setting = env_setting({'AWS_CREDENTIAL_STORAGE': 'deamon'})
        assert setting.refusal == parse_storage(
            'deamon', 'AWS_CREDENTIAL_STORAGE'
        )
        assert env_setting({}) is UNSET

    def test_os_environ_by_default(self):
        with mock.patch.dict(
            'os.environ', {'AWS_CREDENTIAL_STORAGE': 'file'}, clear=True
        ):
            assert env_raw() == 'file'

    def test_raw_setting_reads_the_section(self):
        session = mock.Mock()
        session.full_config = {
            'profiles': {'dev': {'credential_storage': 'daemon'}}
        }
        assert raw_setting(
            session,
            ConfigSection(ConfigSectionKind.PROFILE, 'dev'),
            {'AWS_CREDENTIAL_STORAGE': 'file'},
        ) == ('file', 'daemon', 'profile "dev"')

    def test_raw_setting_reads_an_sso_session_from_its_own_section(self):
        # Not from a profile of the same name.
        session = mock.Mock()
        session.full_config = {
            'profiles': {'acme': {'credential_storage': 'file'}},
            'sso_sessions': {'acme': {'credential_storage': 'daemon'}},
        }
        assert raw_setting(
            session, ConfigSection(ConfigSectionKind.SSO_SESSION, 'acme'), {}
        ) == (None, 'daemon', 'sso-session "acme"')


class TestDecide:
    def test_never_raises_and_keeps_target_and_context(self):
        context = StorageContext(may_ask=True)
        t = target(env_raw='bogus', saved_raw='also bogus')
        decision = decide(t, context)
        assert decision == StorageDecision(
            t,
            context,
            refusal=StorageRefusal(
                StorageRefusalCode.INVALID_VALUE,
                ('bogus', 'AWS_CREDENTIAL_STORAGE'),
            ),
        )

    @pytest.mark.parametrize(
        'env_raw, saved_raw',
        [('file', 'daemon'), ('bogus', 'daemon'), (None, 'x'), (None, None)],
    )
    def test_the_decision_keeps_both_settings_parsed(self, env_raw, saved_raw):
        # Both, whichever one decided.
        decision = decide(target(env_raw=env_raw, saved_raw=saved_raw))
        assert decision.env == parse_setting(env_raw, 'AWS_CREDENTIAL_STORAGE')
        assert decision.saved == parse_setting(
            saved_raw, 'credential_storage in profile "dev"'
        )

    def test_files_without_setting_keeps_both_settings_parsed(self):
        decision = files_without_setting(
            target(env_raw='daemon', saved_raw='daemon')
        )
        assert decision.env.says(CredentialLocation.DAEMON)
        assert decision.saved.says(CredentialLocation.DAEMON)

    def test_the_saved_value_names_where_it_is(self):
        decision = decide(target(saved_raw='x'))
        assert decision.refusal == StorageRefusal(
            StorageRefusalCode.INVALID_VALUE,
            ('x', 'credential_storage in profile "dev"'),
        )

    def test_sso_without_role_names_the_key(self):
        decision = decide(
            target(env_raw='daemon', sso_without_role_key='sso_start_url')
        )
        assert decision.refusal == StorageRefusal(
            StorageRefusalCode.SSO_WITHOUT_ROLE_DAEMON,
            ('dev', 'sso_start_url', StorageDecisionSource.ENV),
        )

    @pytest.mark.parametrize(
        'env_raw, saved_raw, source',
        [
            ('daemon', None, StorageDecisionSource.ENV),
            (None, 'daemon', StorageDecisionSource.SAVED),
            # The variable wins, so it's what the refusal names.
            ('daemon', 'daemon', StorageDecisionSource.ENV),
            ('daemon', 'file', StorageDecisionSource.ENV),
            # With the variable set, the setting isn't read, even invalid.
            ('daemon', 'bogus', StorageDecisionSource.ENV),
        ],
    )
    def test_sso_without_role_names_what_said_daemon(
        self, env_raw, saved_raw, source
    ):
        decision = decide(
            target(
                env_raw=env_raw,
                saved_raw=saved_raw,
                sso_without_role_key='sso_session',
            )
        )
        assert decision.refusal == StorageRefusal(
            StorageRefusalCode.SSO_WITHOUT_ROLE_DAEMON,
            ('dev', 'sso_session', source),
        )


class TestRefusalError:
    @pytest.mark.parametrize(
        'refusal, text',
        [
            (
                StorageRefusal(
                    StorageRefusalCode.INVALID_VALUE, ('y\x1bes', 'X')
                ),
                'Invalid value "yes" for X. Use "daemon" or "file".',
            ),
            (
                StorageRefusal(StorageRefusalCode.NOT_ONE_VALUE, ('X',)),
                'Invalid value for X: it isn\'t a single value. Use '
                '"daemon" or "file", on the same line as the key.',
            ),
            (
                StorageRefusal(
                    StorageRefusalCode.SSO_WITHOUT_ROLE_DAEMON,
                    ('ci', 'sso_session', StorageDecisionSource.ENV),
                ),
                "Profile 'ci' has sso_session without an account or role, "
                "so the credential daemon can't serve its credentials. "
                "AWS_CREDENTIAL_STORAGE=daemon can't be used for it, so "
                'nothing was changed. To store them in files, run the '
                'command again with AWS_CREDENTIAL_STORAGE=file.',
            ),
            (
                StorageRefusal(
                    StorageRefusalCode.SSO_WITHOUT_ROLE_DAEMON,
                    ('ci', 'sso_session', StorageDecisionSource.SAVED),
                ),
                "Profile 'ci' has sso_session without an account or role, "
                "so the credential daemon can't serve its credentials. The "
                "profile's credential_storage = daemon can't be used, so "
                'nothing was changed. To store them in files, run aws '
                'configure set credential_storage file --profile ci to '
                'change the setting, or run the command again with '
                'AWS_CREDENTIAL_STORAGE=file.',
            ),
            (
                # The profile name is quoted for the shell in the command,
                # with control characters removed everywhere.
                StorageRefusal(
                    StorageRefusalCode.SSO_WITHOUT_ROLE_DAEMON,
                    ('my c\x1bi', 'sso_session', StorageDecisionSource.SAVED),
                ),
                "Profile 'my ci' has sso_session without an account or "
                "role, so the credential daemon can't serve its "
                "credentials. The profile's credential_storage = daemon "
                "can't be used, so nothing was changed. To store them in "
                'files, run aws configure set credential_storage file '
                f'--profile {compat_shell_quote("my ci")} to change the '
                'setting, or run the command again with '
                'AWS_CREDENTIAL_STORAGE=file.',
            ),
        ],
    )
    def test_text(self, refusal, text):
        error = refusal_error(refusal)
        assert type(error) is ConfigurationError
        assert str(error) == text

    def test_raise_if_refused_returns_a_decision_without_one(self):
        decision = decide(target(own_key=True))
        assert raise_if_refused(decision) is decision

    def test_raise_if_refused_raises_the_refusal(self):
        with pytest.raises(ConfigurationError, match='Invalid value "x"'):
            raise_if_refused(decide(target(env_raw='x')))


class TestCommandChecks:
    def support(self):
        session = mock.Mock()
        # No credentials file, so a saved answer is the config file's.
        session.get_config_variable.return_value = '/nonexistent/credentials'
        return CredentialDaemonCommandSupport(session, mock.Mock())

    @pytest.mark.parametrize(
        'fields, port_refused, refused',
        [
            ({'own_key': True}, True, True),
            ({'own_key': True}, False, False),
            ({'saved_raw': 'file', 'own_key': True}, True, False),
            ({}, True, False),
        ],
    )
    def test_refuse_redirect_port(self, fields, port_refused, refused):
        decision = decide(target(**fields))
        support = self.support()
        if refused:
            with pytest.raises(ParamValidationError):
                support.refuse_redirect_port(decision, port_refused)
        else:
            support.refuse_redirect_port(decision, port_refused)

    def test_check_ready_skips_files(self):
        support = self.support()
        support.check_ready(decide(target(saved_raw='file')))
        support.client().probe.assert_not_called()

    def test_check_ready_probes_for_the_daemon(self):
        support = self.support()
        support.client().probe.side_effect = CredentialDaemonNotRunningError(
            error_msg='down'
        )
        with (
            mock.patch(
                f'{COMMAND}.credential_daemon_runs_here', return_value=True
            ),
            pytest.raises(ConfigurationError, match='down'),
        ):
            support.check_ready(decide(target(saved_raw='daemon')))

    def test_check_ready_skips_an_sso_profile_without_role(self):
        # Its credential_daemon is skipped by tools, so it's never refused
        # where the credential daemon doesn't run.
        support = self.support()
        with mock.patch(
            f'{COMMAND}.credential_daemon_runs_here', return_value=False
        ):
            support.check_ready(
                decide(
                    target(own_key=True, sso_without_role_key='sso_session')
                )
            )
        support.client().probe.assert_not_called()

    def test_require_daemon_raises_what_unavailable_gives(self):
        support = self.support()
        error = ConfigurationError('not here')
        with (
            mock.patch(
                f'{COMMAND}.credential_daemon_runs_here', return_value=False
            ),
            pytest.raises(ConfigurationError) as e,
        ):
            support.require_daemon(unavailable=lambda: error)
        assert e.value is error
        support.client().probe.assert_not_called()

    def test_unavailable_here_from_the_variable(self):
        decision = decide(target(env_raw='daemon'))
        assert decision.source is StorageDecisionSource.ENV
        assert 'AWS_CREDENTIAL_STORAGE=file' in str(
            self.support().unavailable_here(decision)
        )
