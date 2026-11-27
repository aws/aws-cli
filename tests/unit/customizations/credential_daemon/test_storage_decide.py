# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The pure parts of the storage decision: parsing a value, the decision's
refusals and their texts, and the command checks that read a decision.
Which row wins is pinned by ``test_storage_table.py``."""

import os

import botocore.session
import pytest
from botocore.exceptions import CredentialDaemonNotRunningError

from awscli.clidriver import CLIDriver
from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.messages import (
    raise_if_refused,
    refusal_error,
)
from awscli.customizations.credential_daemon.storage.decide import (
    Decision,
    StorageTarget,
    decide,
)
from awscli.customizations.credential_daemon.storage.setting import (
    StorageSettingProvider,
    env_raw,
    raw_setting,
)
from awscli.customizations.credential_daemon.storage.values import (
    Mode,
    Refusal,
    RefusalCode,
    Section,
    SectionKind,
    Source,
    Storage,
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
        'answer_section': Section(SectionKind.PROFILE, 'dev'),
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
        [('daemon', Storage.DAEMON), (' File\n', Storage.FILE)],
    )
    def test_values_ignore_case_and_spaces(self, raw, storage):
        assert parse_storage(raw, 'X') is storage

    def test_an_invalid_value_is_a_refusal(self):
        assert parse_storage('yes', 'X') == Refusal(
            RefusalCode.INVALID_VALUE, ('yes', 'X')
        )

    def test_a_value_that_isnt_one_line_is_a_refusal(self):
        assert parse_storage({'a': 'b'}, 'X') == Refusal(
            RefusalCode.NOT_ONE_VALUE, ('X',)
        )


class TestSettingReader:
    @pytest.mark.parametrize('value', [None, '', ' ', '\t\n'])
    def test_an_unset_or_blank_variable_is_none(self, value):
        environ = {} if value is None else {'AWS_CREDENTIAL_STORAGE': value}
        assert env_raw(environ) is None

    def test_the_variable_is_kept_as_set(self):
        assert env_raw({'AWS_CREDENTIAL_STORAGE': ' Daemon '}) == ' Daemon '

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
            Section(SectionKind.PROFILE, 'dev'),
            {'AWS_CREDENTIAL_STORAGE': 'file'},
        ) == ('file', 'daemon', 'profile "dev"')

    def test_raw_setting_for_a_profile_not_in_the_files(self):
        session = mock.Mock()
        session.full_config = {'profiles': {}}
        assert raw_setting(
            session, Section(SectionKind.PROFILE, 'new'), {}
        ) == (None, None, 'profile "new"')


class TestStorageSettingProvider:
    def session(self, profiles, profile=None):
        session = mock.Mock()
        session.full_config = {'profiles': profiles}
        session.get_config_variable.side_effect = lambda name: {
            'profile': profile
        }[name]
        return session

    def test_the_variable_comes_first(self):
        provider = StorageSettingProvider(
            self.session({'dev': {'credential_storage': 'daemon'}}),
            Section(SectionKind.PROFILE, 'dev'),
            {'AWS_CREDENTIAL_STORAGE': 'file'},
        )
        assert provider.provide() == 'file'

    @pytest.mark.parametrize('environ', [{}, {'AWS_CREDENTIAL_STORAGE': ' '}])
    def test_then_the_section(self, environ):
        provider = StorageSettingProvider(
            self.session({'dev': {'credential_storage': 'daemon'}}),
            Section(SectionKind.PROFILE, 'dev'),
            environ,
        )
        assert provider.provide() == 'daemon'

    def test_a_profile_not_in_the_files_is_none(self):
        provider = StorageSettingProvider(
            self.session({}), Section(SectionKind.PROFILE, 'new'), {}
        )
        assert provider.provide() is None

    @pytest.mark.parametrize(
        'profile, value', [('dev', 'daemon'), (None, 'file')]
    )
    def test_no_section_reads_the_session_profile(self, profile, value):
        session = self.session(
            {
                'dev': {'credential_storage': 'daemon'},
                'default': {'credential_storage': 'file'},
            },
            profile=profile,
        )
        assert StorageSettingProvider(session, environ={}).provide() == value


class TestRegisteredSetting:
    """``credential_storage`` as the CLI registers it, on a real session."""

    @pytest.fixture
    def files(self, tmp_path):
        (tmp_path / 'config').write_text(
            '[profile dev]\ncredential_storage = daemon\n'
            '[profile ops]\ncredential_storage = daemon\n'
            '[profile sso]\nsso_session = sso\n'
            '[sso-session sso]\ncredential_storage = daemon\n'
        )
        (tmp_path / 'credentials').write_text(
            '[ops]\ncredential_storage = file\n'
        )
        environ = {
            'AWS_CONFIG_FILE': str(tmp_path / 'config'),
            'AWS_SHARED_CREDENTIALS_FILE': str(tmp_path / 'credentials'),
        }
        with mock.patch.dict('os.environ', environ, clear=True):
            yield

    def setting(self, profile=None):
        session = botocore.session.Session()
        if profile is not None:
            session.set_config_variable('profile', profile)
        CLIDriver(session=session)
        return session.get_config_variable('credential_storage')

    def test_the_profile(self, files):
        assert self.setting('dev') == 'daemon'

    def test_the_variable_wins(self, files):
        os.environ['AWS_CREDENTIAL_STORAGE'] = 'file'
        assert self.setting('dev') == 'file'

    def test_a_blank_variable_is_unset(self, files):
        os.environ['AWS_CREDENTIAL_STORAGE'] = ' '
        assert self.setting('dev') == 'daemon'

    def test_aws_profile_selects_the_profile(self, files):
        os.environ['AWS_PROFILE'] = 'dev'
        assert self.setting() == 'daemon'

    def test_the_credentials_file_wins(self, files):
        assert self.setting('ops') == 'file'

    def test_the_sso_session_is_not_read(self, files):
        assert self.setting('sso') is None

    def test_a_profile_not_in_the_files_is_none(self, files):
        assert self.setting('new') is None


class TestDecide:
    def test_never_raises_and_keeps_target_and_mode(self):
        mode = Mode(may_ask=True)
        t = target(env_raw='bogus', saved_raw='also bogus')
        decision = decide(t, mode)
        assert decision == Decision(
            t,
            mode,
            refusal=Refusal(
                RefusalCode.INVALID_VALUE, ('bogus', 'AWS_CREDENTIAL_STORAGE')
            ),
        )

    def test_the_saved_value_names_where_it_is(self):
        decision = decide(target(saved_raw='x'))
        assert decision.refusal == Refusal(
            RefusalCode.INVALID_VALUE,
            ('x', 'credential_storage in profile "dev"'),
        )

    def test_sso_without_role_names_the_key(self):
        decision = decide(
            target(env_raw='daemon', sso_without_role_key='sso_start_url')
        )
        assert decision.refusal == Refusal(
            RefusalCode.SSO_WITHOUT_ROLE_DAEMON, ('dev', 'sso_start_url')
        )


class TestRefusalError:
    @pytest.mark.parametrize(
        'refusal, text',
        [
            (
                Refusal(RefusalCode.INVALID_VALUE, ('y\x1bes', 'X')),
                'Invalid value "yes" for X. Use "daemon" or "file".',
            ),
            (
                Refusal(RefusalCode.NOT_ONE_VALUE, ('X',)),
                'Invalid value for X: it isn\'t a single value. Use '
                '"daemon" or "file", on the same line as the key.',
            ),
            (
                Refusal(
                    RefusalCode.SSO_WITHOUT_ROLE_DAEMON, ('ci', 'sso_session')
                ),
                "Profile 'ci' has sso_session without an account or role, "
                "so the credential daemon can't serve its credentials. "
                'Nothing was changed. To store them in files, run the '
                'command again with AWS_CREDENTIAL_STORAGE=file.',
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
        return CredentialDaemonCommandSupport(mock.Mock(), mock.Mock())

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
        assert decision.source is Source.ENV
        assert 'AWS_CREDENTIAL_STORAGE=file' in str(
            self.support().unavailable_here(decision)
        )
