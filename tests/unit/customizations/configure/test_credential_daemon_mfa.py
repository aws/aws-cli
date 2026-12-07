# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from botocore.exceptions import (
    CredentialDaemonConnectionError,
    CredentialDaemonError,
    InvalidConfigError,
    ProfileNotFound,
)

from awscli.compat import compat_shell_quote
from awscli.customizations.configure.credential_daemon_mfa import (
    CredentialDaemonMFALogin,
    _format_expiry,
)
from awscli.customizations.credential_daemon.model import CredentialRow
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from tests import mock

DEVICE = 'arn:aws:iam::111122223333:mfa/dev'
RUNS_HERE = (
    'awscli.customizations.credential_daemon.command.'
    'credential_daemon_runs_here'
)


class StubClient:
    """A credential daemon client whose login sends ``steps`` and records
    the answers."""

    def __init__(
        self,
        source='aws_iam_user',
        steps=None,
        login_error=None,
        tags=CLI_TAGS,
    ):
        self._source = source
        self._tags = tags
        self._steps = (
            [{'type': 'mfa_required', 'serial': DEVICE}]
            if steps is None
            else steps
        )
        self._login_error = login_error
        self.answers = []
        self.get_result = {'expires_at': '2026-11-27T06:00:00Z'}

    def probe(self):
        pass

    def list_credentials(self):
        return [
            CredentialRow.from_wire(
                {
                    'credential': 'keys.dev',
                    'source': self._source,
                    'tags': self._tags,
                }
            )
        ]

    def login(self, name, on_progress=None):
        for step in self._steps:
            self.answers.append(on_progress(step))
        if self._login_error is not None:
            raise self._login_error
        return {}

    def get_credentials(self, name):
        if isinstance(self.get_result, Exception):
            raise self.get_result
        return self.get_result


def session(config=None, profile='dev'):
    session = mock.Mock()
    session.profile = profile
    # No credentials file, so the advice reads no real one.
    session.get_config_variable.return_value = '/nonexistent/credentials'
    if isinstance(config, Exception):
        session.get_scoped_config.side_effect = config
    else:
        session.get_scoped_config.return_value = (
            {'credential_daemon': 'keys.dev'} if config is None else config
        )
    return session


def start(client, config=None, code='123456', serial=None, **flags):
    mfa = CredentialDaemonMFALogin(session(config), client=client)
    with mock.patch(RUNS_HERE, return_value=True):
        return mfa.start(
            serial_number=serial,
            update_profile_given=flags.get('update', False),
            duration_given=flags.get('duration', False),
            get_mfa_token=lambda: code,
        )


class TestStart:
    def test_the_code_answers_the_daemon(self, capsys):
        client = StubClient()
        assert start(client) == 0
        assert client.answers == [{'selection': '123456'}]
        assert capsys.readouterr().out == (
            "MFA session started for profile 'dev' in the credential "
            'daemon. It expires at 2026-11-27 06:00:00 UTC.\n'
        )

    @pytest.mark.parametrize(
        'config',
        [
            {},
            {'region': 'us-west-2'},
            # The provider skips the credential daemon for it.
            {'sso_session': 'acme', 'credential_daemon': 'sso.acme'},
            ProfileNotFound(profile='dev'),
        ],
    )
    def test_profiles_that_dont_use_the_daemon_get_none(self, config):
        client = mock.Mock()
        assert start(client, config=config, update=True, duration=True) is (
            None
        )
        assert client.mock_calls == []

    def test_a_credential_daemon_value_the_provider_refuses(self):
        with pytest.raises(InvalidConfigError):
            start(mock.Mock(), config={'credential_daemon': 'my keys'})

    @pytest.mark.parametrize('flag', ['update', 'duration'])
    def test_options_are_refused_before_the_daemon(self, flag):
        client = mock.Mock()
        with pytest.raises(ParamValidationError):
            start(client, **{flag: True})
        assert client.mock_calls == []

    def test_the_not_found_advice_quotes_the_name_for_the_shell(self):
        # The credential daemon doesn't have the profile's credential.
        client = StubClient()
        client.list_credentials = lambda: []
        mfa = CredentialDaemonMFALogin(
            session(profile='my dev'), client=client
        )
        with mock.patch(RUNS_HERE, return_value=True):
            with pytest.raises(ConfigurationError) as e:
                mfa.start(None, False, False, lambda: '123456')
        name = compat_shell_quote('my dev')
        assert (
            'run aws configure set mfa_serial DEVICE-ARN --profile '
            f'{name}, then aws configure --profile {name} to enter its keys.'
        ) in str(e.value)
        assert client.answers == []

    def test_where_the_daemon_doesnt_run(self):
        mfa = CredentialDaemonMFALogin(session(), client=mock.Mock())
        with mock.patch(RUNS_HERE, return_value=False):
            with pytest.raises(ConfigurationError) as e:
                mfa.start(None, False, False, lambda: '123456')
        assert str(e.value) == (
            "The credential daemon isn't available on this platform, so "
            "profile 'dev' can't be used here. To use it on this machine, "
            'use files for it: remove credential_daemon from the profile and '
            'any credential_storage = daemon (or set it to file), then sign '
            "in again or enter its keys with 'aws configure'."
        )

    @pytest.mark.parametrize(
        'step', ['authorize_url', 'device_code', 'new\x1b]0;x\x07']
    )
    def test_another_sign_in_is_cancelled(self, step):
        # The row says access keys, so the advice is the keys advice.
        client = StubClient(steps=[{'type': step}])
        with pytest.raises(ConfigurationError) as e:
            start(client)
        assert str(e.value) == (
            'mfa-login starts MFA sessions only for access keys in the '
            'credential daemon. Run aws configure --profile dev to enter '
            'its keys again. To use an MFA device with them, set mfa_serial '
            'first.'
        )
        assert client.answers == []
        # The daemon's step, kept as the cause for --debug, has no control
        # characters.
        assert '\x1b' not in str(e.value.__cause__)

    def test_another_sign_in_on_another_tools_keys_names_that_tool(self):
        # aws configure doesn't replace keys another tool stored, so the
        # advice doesn't send the customer there.
        client = StubClient(steps=[{'type': 'authorize_url'}], tags={})
        with pytest.raises(ConfigurationError) as e:
            start(client)
        assert str(e.value) == (
            'mfa-login starts MFA sessions only for access keys in the '
            'credential daemon. Store the keys again with the tool that '
            "stored credential 'keys.dev', or run aws configure --profile "
            'NEW-NAME to store them in a new profile.'
        )

    @pytest.mark.parametrize(
        'tags, advice',
        [
            (
                CLI_TAGS,
                'To use MFA, run aws configure set mfa_serial DEVICE-ARN '
                '--profile dev, then aws configure --profile dev to enter '
                'its keys again.',
            ),
            (
                # aws configure doesn't replace keys another tool stored.
                {},
                'To use MFA, store them again with an MFA device using the '
                "tool that stored credential 'keys.dev', or run aws configure "
                'set mfa_serial DEVICE-ARN --profile NEW-NAME, then aws '
                'configure --profile NEW-NAME to store them in a new profile.',
            ),
        ],
    )
    def test_keys_without_a_device_name_who_can_store_them_again(
        self, tags, advice
    ):
        # The credential daemon returns at once, asking for no code.
        client = StubClient(steps=[], tags=tags)
        with pytest.raises(ConfigurationError) as e:
            start(client)
        assert str(e.value) == (
            "The access keys for profile 'dev' were stored without an MFA "
            f"device, so there's no MFA session to start. {advice}"
        )

    def test_a_row_without_a_source_is_refused(self):
        client = StubClient(source=None)
        with pytest.raises(ConfigurationError):
            start(client)
        assert client.answers == []

    @pytest.mark.parametrize('serial', [None, 7, ''])
    def test_a_step_without_a_device_is_refused(self, serial):
        client = StubClient(steps=[{'type': 'mfa_required', 'serial': serial}])
        with pytest.raises(ConfigurationError) as e:
            start(client)
        assert 'without naming the MFA device' in str(e.value)

    def test_the_device_is_shown_without_control_characters(self):
        client = StubClient(
            steps=[{'type': 'mfa_required', 'serial': f'{DEVICE}\x1b[2K'}]
        )
        with pytest.raises(ParamValidationError) as e:
            start(client, serial=DEVICE)
        assert '\x1b' not in str(e.value)

    def test_a_lost_connection_is_a_configuration_error(self):
        client = StubClient(
            login_error=CredentialDaemonConnectionError(error_msg='lost it')
        )
        with pytest.raises(ConfigurationError) as e:
            start(client)
        assert str(e.value) == 'lost it'

    def test_an_sts_error_exits_1(self, capsys):
        client = StubClient(
            login_error=CredentialDaemonError(
                error_msg='STS said no', code='INTERNAL'
            )
        )
        assert start(client) == 1
        assert 'STS said no' in capsys.readouterr().err

    @pytest.mark.parametrize(
        'result',
        [
            None,
            [],
            {},
            {'expires_at': 'soon'},
            CredentialDaemonError(error_msg='boom'),
        ],
    )
    def test_no_expiry(self, capsys, result):
        client = StubClient()
        client.get_result = result
        assert start(client) == 0
        assert capsys.readouterr().out == (
            "MFA session started for profile 'dev' in the credential "
            'daemon.\n'
        )


class TestFormatExpiry:
    @pytest.mark.parametrize(
        'value, shown',
        [
            ('2026-11-27T06:00:00Z', '2026-11-27 06:00:00 UTC'),
            ('2026-11-27T08:00:00+02:00', '2026-11-27 06:00:00 UTC'),
            # No zone: the credential daemon's times are UTC.
            ('2026-11-27T06:00:00', '2026-11-27 06:00:00 UTC'),
            ('', None),
            (None, None),
            (12, None),
            ('not a time', None),
            # Past the last date Python has, once in UTC.
            ('9999-12-31T23:59:59-05:00', None),
            ('0001-01-01T00:00:00+05:00', None),
        ],
    )
    def test_format(self, value, shown):
        assert _format_expiry(value) == shown


class TestRefuseShadowedTarget:
    def test_a_profile_in_neither_file_isnt_read(self):
        s = mock.Mock(available_profiles=['default'])
        CredentialDaemonMFALogin(s).refuse_shadowed_target('new')
        # Nothing else on the session was read.
        assert s.mock_calls == []
