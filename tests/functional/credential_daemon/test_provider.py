# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import contextlib
import functools
import json
import os
import pickle
import socket
import tempfile
import textwrap
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

import botocore.credentials
import botocore.endpoint
import botocore.session
from botocore.context import get_context, start_as_current_context
from botocore.credential_daemon import trust
from botocore.credential_daemon.client import (
    # What the provider builds; the CLI's subclass adds its own advice.
    CredentialDaemonClient as BotocoreCredentialDaemonClient,
)
from botocore.credential_daemon.discovery import (
    START_REMEDY,
    SocketSituation,
)
from botocore.credential_daemon.transport import SocketChecks, _Connection
from botocore.credentials import (
    ContainerProvider,
    CredentialDaemonFetcher,
    CredentialDaemonProvider,
    InstanceMetadataProvider,
    RefreshableCredentials,
    _ResilientRefreshableCredentials,
    invalidate_rejected_credentials,
)
from botocore.exceptions import (
    CredentialDaemonCredentialNotFoundError,
    CredentialDaemonCredentialUnusableError,
    CredentialDaemonError,
    CredentialDaemonInvalidConfigError,
    CredentialDaemonNotRunningError,
    CredentialDaemonProtocolError,
    CredentialDaemonProviderRefusedError,
    CredentialDaemonProviderUnavailableError,
    CredentialDaemonReauthRequiredError,
    CredentialDaemonRequestRejectedError,
    CredentialDaemonTimeoutError,
    CredentialDaemonUnsupportedMaterialError,
    CredentialDaemonUnsupportedPlatformError,
    CredentialDaemonUntrustedSocketError,
    InvalidConfigError,
)
from botocore.stub import ANY

import awscli
from awscli.clidriver import AWSCLIEntryPoint, create_clidriver
from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.messages import START_HINT
from awscli.customizations.credential_daemon.model import CredentialRow
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.testutils import BaseAWSCommandParamsTest, skip_if_windows
from tests import CLIRunner, HTTPResponse, StubbedSession, mock
from tests.functional.botocore.test_useragent import (
    parse_registered_feature_ids,
)
from tests.functional.credential_daemon.advice_helpers import (
    cli_event_emitter,
    cli_session,
)
from tests.functional.credential_daemon.login_helpers import (
    socket_checks_pass,
    timeout_message,
)
from tests.functional.credential_daemon.sso_helpers import (
    no_credential_daemon_calls,
)
from tests.utils.credential_daemon import (
    DEFAULT_ACCOUNT_ID,
    KIND_IAM_USER,
    KIND_LOGIN,
    KIND_SSO,
    NO_SESSION,
    UNRECOGNIZED_KEY_PREFIX,
    FakeCredentialDaemon,
)
from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT

DEV_PROFILE = '''
    [profile dev]
    credential_daemon = dev
'''
# The fake's credentials last 15 minutes, as aws login's do. Tests that
# count calls use an hour.
ONE_HOUR = pytest.mark.parametrize(
    'fake', [{'credential_lifetime': 3600}], indirect=True
)
SSO_PAIR_XFAIL = pytest.mark.xfail(
    strict=True,
    raises=CredentialDaemonRequestRejectedError,
    reason='The CLI sends the SSO pair to a non-SSO credential; the fix is '
    'a follow-up PR',
)


@pytest.fixture
def aws_dir(aws_dir, daemon_env, monkeypatch):
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    return aws_dir


def write_config(aws_dir, config, credentials=''):
    (aws_dir / 'config').write_text(textwrap.dedent(config))
    (aws_dir / 'credentials').write_text(textwrap.dedent(credentials))


def credential_gets(fake):
    return [
        params for method, params in fake.calls if method == 'credential/get'
    ]


@pytest.fixture
def no_host_credentials():
    """Fail the test if the chain goes on to container or instance
    credentials."""
    with (
        mock.patch.object(
            ContainerProvider, 'load', side_effect=AssertionError('fell back')
        ),
        mock.patch.object(
            InstanceMetadataProvider,
            'load',
            side_effect=AssertionError('fell back'),
        ),
    ):
        yield


class TestGettingCredentials:
    @pytest.mark.fake_only
    @ONE_HOUR
    def test_credentials_come_from_credential_daemon(self, fake, aws_dir):
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        credentials = cli_session(profile='dev').get_credentials()
        frozen = credentials.get_frozen_credentials()
        assert credentials.method == 'credential-daemon'
        assert isinstance(credentials, RefreshableCredentials)
        assert frozen.access_key.startswith('ASIA')
        assert frozen.token
        assert credential_gets(fake) == [{'credential': 'dev'}]

    @pytest.mark.fake_only
    def test_the_name_can_differ_from_the_profile(self, fake, aws_dir):
        fake.seed('dev')
        write_config(
            aws_dir,
            '''
            [profile staging]
            credential_daemon = dev
            ''',
        )
        credentials = cli_session(profile='staging').get_credentials()
        assert credentials.method == 'credential-daemon'
        assert credential_gets(fake) == [{'credential': 'dev'}]

    @pytest.mark.fake_only
    def test_comes_before_the_web_identity_environment_variables(
        self, fake, aws_dir, monkeypatch
    ):
        # The SEP's env-web-identity-and-daemon-profile: the daemon provider
        # is the first profile-based provider, so it comes before
        # AWS_ROLE_ARN and AWS_WEB_IDENTITY_TOKEN_FILE. AWS_PROFILE, not
        # cli_session(profile=...), so the chain reads those variables.
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        monkeypatch.setenv('AWS_PROFILE', 'dev')
        monkeypatch.setenv(
            'AWS_ROLE_ARN', 'arn:aws:iam::123456789012:role/WebIdentity'
        )
        monkeypatch.setenv(
            'AWS_WEB_IDENTITY_TOKEN_FILE', str(aws_dir / 'missing-token')
        )
        credentials = cli_session().get_credentials()
        assert credentials.method == 'credential-daemon'
        assert credential_gets(fake) == [{'credential': 'dev'}]

    @pytest.mark.fake_only
    def test_profiles_without_credential_daemon_are_unchanged(
        self, fake, aws_dir
    ):
        write_config(
            aws_dir,
            '''
            [profile keys]
            aws_access_key_id = AKIDEXAMPLE
            aws_secret_access_key = secret
            ''',
        )
        credentials = cli_session(profile='keys').get_credentials()
        assert credentials.method == 'config-file'
        assert credential_gets(fake) == []

    @pytest.mark.fake_only
    @ONE_HOUR
    def test_credentials_are_cached_until_near_expiry(self, fake, aws_dir):
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        credentials = cli_session(profile='dev').get_credentials()
        for _ in range(5):
            credentials.get_frozen_credentials()
        assert len(credential_gets(fake)) == 1

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'fake', [{'credential_lifetime': 45}], indirect=True
    )
    def test_credentials_are_refreshed_near_expiry(self, fake, aws_dir):
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        credentials = cli_session(profile='dev').get_credentials()
        credentials.get_frozen_credentials()
        assert len(credential_gets(fake)) == 2

    @pytest.mark.parametrize('storage', ['daemon', 'file'])
    def test_credential_storage_is_ignored(
        self, fake, aws_dir, monkeypatch, storage
    ):
        # A profile moves back to files at its next sign-in, not before.
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE + 'credential_storage = file\n')
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', storage)
        assert cli_session(profile='dev').get_credentials().method == (
            'credential-daemon'
        )


class TestPrecedence:
    @pytest.mark.parametrize(
        'other_settings',
        [
            'aws_access_key_id = AKIDEXAMPLE\naws_secret_access_key = s\n',
            'credential_process = /bin/false\n',
            'login_session = arn:aws:sts::123456789012:assumed-role/A/a\n',
            pytest.param(
                'sso_session = acme\nsso_account_id = 111111111111\n'
                'sso_role_name = Admin\n',
                marks=SSO_PAIR_XFAIL,
            ),
        ],
    )
    def test_credential_daemon_wins_within_the_profile(
        self, fake, aws_dir, other_settings
    ):
        fake.seed('dev')
        write_config(
            aws_dir,
            '[profile dev]\ncredential_daemon = dev\n'
            + other_settings
            + '[sso-session acme]\nsso_start_url = https://a.awsapps.com/start'
            '\nsso_region = us-east-1\n',
        )
        assert cli_session(profile='dev').get_credentials().method == (
            'credential-daemon'
        )

    def test_credential_daemon_wins_over_the_credentials_file(
        self, fake, aws_dir
    ):
        fake.seed('dev')
        write_config(
            aws_dir,
            DEV_PROFILE,
            credentials='''
            [dev]
            aws_access_key_id = AKIDEXAMPLE
            aws_secret_access_key = secret
            ''',
        )
        assert cli_session(profile='dev').get_credentials().method == (
            'credential-daemon'
        )

    @pytest.mark.fake_only
    @pytest.mark.parametrize('in_file', ['config', 'credentials'])
    def test_the_old_daemon_credential_key_is_ignored(
        self, fake, aws_dir, in_file
    ):
        # Renamed to credential_daemon with no alias.
        fake.seed('dev')
        profile = (
            'daemon_credential = dev\n'
            'aws_access_key_id = AKIDFILE\n'
            'aws_secret_access_key = secret\n'
        )
        if in_file == 'config':
            write_config(aws_dir, '[profile dev]\n' + profile)
        else:
            write_config(aws_dir, '', credentials='[dev]\n' + profile)
        credentials = cli_session(profile='dev').get_credentials()
        assert credentials.access_key == 'AKIDFILE'
        assert fake.calls == []

    @pytest.mark.fake_only
    def test_credential_daemon_in_the_credentials_file_is_used(
        self, fake, aws_dir
    ):
        # Read from both files like every other profile key: the credential
        # daemon wins over the keys next to it.
        fake.seed('dev')
        write_config(
            aws_dir,
            '[profile dev]\nregion = us-east-1\n',
            credentials='''
            [dev]
            credential_daemon = dev
            aws_access_key_id = AKIDNEXTPROVIDER
            aws_secret_access_key = secret
            ''',
        )
        credentials = cli_session(profile='dev').get_credentials()
        assert credentials.method == 'credential-daemon'
        assert credential_gets(fake) == [{'credential': 'dev'}]

    @pytest.mark.fake_only
    def test_the_credentials_files_credential_daemon_wins(self, fake, aws_dir):
        # As for any profile key set in both files.
        fake.seed('other')
        write_config(
            aws_dir,
            DEV_PROFILE,
            credentials='''
            [dev]
            credential_daemon = other
            ''',
        )
        assert cli_session(profile='dev').get_credentials().method == (
            'credential-daemon'
        )
        assert credential_gets(fake) == [{'credential': 'other'}]

    @pytest.mark.fake_only
    def test_a_role_next_to_a_credentials_file_credential_daemon(
        self, fake, aws_dir
    ):
        # SEP rule 2 across the files: role_arn in the config file and
        # credential_daemon in the credentials file are one profile with two
        # credential sources.
        write_config(
            aws_dir,
            '''
            [profile dev]
            role_arn = arn:aws:iam::123456789012:role/Dev
            source_profile = base
            ''',
            credentials='''
            [dev]
            credential_daemon = dev
            ''',
        )
        with mock.patch(
            'botocore.credentials.AssumeRoleProvider.'
            '_load_creds_via_assume_role',
        ) as assume:
            with pytest.raises(InvalidConfigError) as e:
                cli_session(profile='dev').get_credentials()
        assert 'contains both credential_daemon and role_arn' in str(e.value)
        assume.assert_not_called()
        assert fake.calls == []

    def test_environment_keys_still_win_with_aws_profile(
        self, fake, aws_dir, monkeypatch
    ):
        # As today: AWS_PROFILE doesn't stop the environment variables.
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        monkeypatch.setenv('AWS_PROFILE', 'dev')
        monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'AKIDENV')
        monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'secret')
        assert cli_session().get_credentials().method == 'env'

    def test_an_explicit_profile_ignores_environment_keys(
        self, fake, aws_dir, monkeypatch
    ):
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'AKIDENV')
        monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'secret')
        assert cli_session(profile='dev').get_credentials().method == (
            'credential-daemon'
        )


class TestNoFallback:
    @pytest.mark.parametrize(
        'seed, error_class, message',
        [
            (
                {'status': NO_SESSION},
                CredentialDaemonReauthRequiredError,
                "Session for profile 'dev' has ended. Run aws login --profile "
                'dev to sign in again. '
                "The credential daemon said: credential 'dev' requires "
                're-authentication (complete SSO sign-in in a browser)',
            ),
            (
                None,
                CredentialDaemonCredentialNotFoundError,
                'The credential daemon has no credential named '
                "'dev'. Run aws login --profile dev to sign in again, or run "
                'aws configure --profile dev to enter its keys again. The '
                'credential daemon said: credential not found',
            ),
        ],
    )
    def test_credential_daemon_errors_stop_the_chain(
        self,
        fake,
        aws_dir,
        no_host_credentials,
        seed,
        error_class,
        message,
    ):
        if seed is not None:
            fake.seed('dev', **seed)
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(error_class) as e:
            cli_session(profile='dev').get_credentials()
        assert str(e.value) == message

    def test_credential_daemon_not_running(
        self, aws_dir, no_host_credentials, sock_dir
    ):
        missing = str(sock_dir / 'missing.sock')
        write_config(aws_dir, DEV_PROFILE)
        with mock.patch.dict(
            'os.environ', AWS_CREDENTIAL_DAEMON_SOCKET=missing
        ):
            with pytest.raises(CredentialDaemonNotRunningError) as e:
                cli_session(profile='dev').get_credentials()
        assert str(e.value) == (
            'The credential daemon isn\'t running: can\'t connect to '
            f'{missing}: No such file or directory. Start the credential '
            'daemon, or install it with \'aws configure credential-daemon '
            'install\', link its socket with \'aws configure '
            'credential-daemon link\', or set AWS_CREDENTIAL_DAEMON_SOCKET.'
        )

    @pytest.mark.parametrize('socket_env', [None, '/x/credsd.sock'])
    def test_a_platform_without_the_credential_daemon(
        self, aws_dir, no_host_credentials, socket_env
    ):
        # Such as Windows: no Unix sockets. Only files can help, whatever
        # AWS_CREDENTIAL_DAEMON_SOCKET says, and nothing else is used.
        write_config(aws_dir, DEV_PROFILE)
        environ = {}
        if socket_env is not None:
            environ['AWS_CREDENTIAL_DAEMON_SOCKET'] = socket_env
        with (
            mock.patch.dict('os.environ', environ),
            mock.patch('botocore.credential_daemon.transport.socket') as sock,
            mock.patch('sys.platform', 'win32'),
        ):
            del sock.AF_UNIX
            with pytest.raises(CredentialDaemonUnsupportedPlatformError) as e:
                cli_session(profile='dev').get_credentials()
        assert str(e.value) == (
            "The credential daemon isn't available on this platform, so "
            "profile 'dev' can't be used here. To use it on this machine, "
            'use files for it: remove credential_daemon from the profile '
            'and any credential_storage = daemon (or set it to file), then '
            "sign in again or enter its keys with 'aws configure'."
        )

    def test_a_platform_without_the_credential_daemon_and_the_variable(
        self, aws_dir, no_host_credentials
    ):
        # AWS_CREDENTIAL_STORAGE=daemon wins over the profile, so editing
        # the profile alone would be refused again at the next sign-in.
        write_config(aws_dir, DEV_PROFILE)
        with (
            mock.patch.dict('os.environ', AWS_CREDENTIAL_STORAGE=' Daemon '),
            mock.patch('botocore.credential_daemon.transport.socket') as sock,
            mock.patch('sys.platform', 'win32'),
        ):
            del sock.AF_UNIX
            with pytest.raises(CredentialDaemonUnsupportedPlatformError) as e:
                cli_session(profile='dev').get_credentials()
        assert str(e.value) == (
            "The credential daemon isn't available on this platform, so "
            "profile 'dev' can't be used here. To use it on this machine, "
            'use files for it: remove credential_daemon from the profile and '
            'run the command again with AWS_CREDENTIAL_STORAGE=file.'
        )

    def test_control_characters_are_stripped_from_the_socket_path(
        self, aws_dir, no_host_credentials, sock_dir
    ):
        missing = str(sock_dir / 'missing\x1b[2K.sock')
        write_config(aws_dir, DEV_PROFILE)
        with mock.patch.dict(
            'os.environ', AWS_CREDENTIAL_DAEMON_SOCKET=missing
        ):
            with pytest.raises(CredentialDaemonNotRunningError) as e:
                cli_session(profile='dev').get_credentials()
        assert '\x1b' not in str(e.value)
        assert f'to {sock_dir}/missing[2K.sock: ' in str(e.value)

    @pytest.mark.fake_only
    def test_provider_unavailable(self, fake, aws_dir, no_host_credentials):
        fake.seed('dev')
        fake.fail_next('credential/get', 'PROVIDER_UNAVAILABLE')
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonProviderUnavailableError) as e:
            cli_session(profile='dev').get_credentials()
        # credsd still uses this code for some refusals it can't tell
        # apart, so the message doesn't say AWS couldn't be reached.
        assert str(e.value) == (
            'The credential daemon couldn\'t get credentials from AWS. The '
            'credential daemon said: Injected PROVIDER_UNAVAILABLE. If you '
            'use a proxy, set HTTPS_PROXY (and AWS_CA_BUNDLE, if the proxy '
            'inspects TLS) in the credential daemon\'s service settings. '
            'Settings in your shell don\'t reach it.'
        )
        assert e.value.code == 'PROVIDER_UNAVAILABLE'
        assert 'creds' not in str(e.value)

    @pytest.mark.fake_only
    def test_daemon_message_is_stripped(
        self, fake, aws_dir, no_host_credentials
    ):
        fake.seed('dev')
        fake.fail_next(
            'credential/get', 'REAUTH_REQUIRED', message='Revoked\x1b[2K\x07.'
        )
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            cli_session(profile='dev').get_credentials()
        assert str(e.value).endswith(
            ' The credential daemon said: Revoked[2K.'
        )
        assert e.value.code == 'REAUTH_REQUIRED'

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'code, error_class',
        [
            ('REAUTH_REQUIRED', CredentialDaemonReauthRequiredError),
            ('CREDENTIAL_NOT_FOUND', CredentialDaemonCredentialNotFoundError),
            ('CONFIG_DRIFTED', CredentialDaemonCredentialUnusableError),
        ],
    )
    def test_daemon_message_is_always_appended(
        self, fake, aws_dir, no_host_credentials, code, error_class
    ):
        # The SEP: an error from a daemon error reply MUST also include the
        # daemon's message, even where the CLI's own text covers it.
        fake.seed('dev')
        fake.fail_next('credential/get', code, message='dev is not usable')
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(error_class) as e:
            cli_session(profile='dev').get_credentials()
        assert str(e.value).endswith(
            ' The credential daemon said: dev is not usable'
        )
        assert e.value.daemon_message == 'dev is not usable'

    @pytest.mark.fake_only
    def test_unknown_codes_keep_the_daemon_message(
        self, fake, aws_dir, no_host_credentials
    ):
        fake.seed('dev')
        fake.fail_next(
            'credential/get', 'SOMETHING_NEW', message='Something new'
        )
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonError) as e:
            cli_session(profile='dev').get_credentials()
        assert 'Something new' in str(e.value)

    @pytest.mark.fake_only
    @skip_if_windows('The link is for Linux and macOS.')
    def test_refresh_looks_for_the_socket_again(self, monkeypatch):
        # SEP: look for the socket on each fetch. A refresh after the link
        # changes, or goes, dials where a new process would.
        with tempfile.TemporaryDirectory(dir='/tmp', prefix='h') as home:
            monkeypatch.delenv('AWS_CREDENTIAL_DAEMON_SOCKET', raising=False)
            monkeypatch.setenv('HOME', home)
            link = Path(home, '.aws', 'credential-daemon.sock')
            link.parent.mkdir(mode=0o700)
            provider = CredentialDaemonProvider(
                load_config=lambda: {
                    'profiles': {'dev': {'credential_daemon': 'dev'}}
                },
                profile_name='dev',
                credential_daemon_client=BotocoreCredentialDaemonClient(
                    timeout=SCRIPTED_CALL_TIMEOUT
                ),
            )
            with (
                FakeCredentialDaemon() as first,
                FakeCredentialDaemon() as second,
            ):
                first.seed('dev')
                second.seed('dev')
                link.symlink_to(first.socket_path)
                credentials = provider.load()
                # The link now points at another daemon.
                link.unlink()
                link.symlink_to(second.socket_path)
                credentials._refresh_using()
                assert [m for m, _ in first.calls] == ['credential/get']
                assert [m for m, _ in second.calls] == ['credential/get']
                # And when it goes, nothing is dialed.
                link.unlink()
                with pytest.raises(CredentialDaemonNotRunningError) as e:
                    credentials._refresh_using()
                assert 'there\'s no socket at' in str(e.value)
                assert len(first.calls) == len(second.calls) == 1

    @pytest.mark.fake_only
    def test_unknown_error_code(self, fake, aws_dir, no_host_credentials):
        fake.seed('dev')
        fake.fail_next('credential/get', 'SOMETHING_NEW', 'Something new')
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonRequestRejectedError) as e:
            cli_session(profile='dev').get_credentials()
        # The SEP's REQUEST_REJECTED: the credential daemon's message and
        # code.
        assert str(e.value) == 'Something new (SOMETHING_NEW)'
        assert e.value.code == 'SOMETHING_NEW'

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'code', ['CONFIG_DRIFTED', 'INTEGRITY_UNVERIFIABLE', 'CUSTODY_BROKEN']
    )
    def test_unusable_credential(
        self, fake, aws_dir, no_host_credentials, code
    ):
        fake.seed('dev')
        fake.fail_next(
            'credential/get',
            code,
            "environment 'dev' credential sources have drifted",
        )
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonCredentialUnusableError) as e:
            cli_session(profile='dev').get_credentials()
        assert str(e.value) == (
            "The credential daemon can't use credential 'dev' for profile "
            "'dev': its settings changed, or its stored data can't be "
            'checked. The credential daemon said: environment \'dev\' '
            'credential sources have drifted'
        )
        assert e.value.code == code

    @pytest.mark.fake_only
    def test_config_that_doesnt_validate_is_unusable(
        self, fake, aws_dir, no_host_credentials
    ):
        fake.seed('dev')
        fake.set_config_invalid('bad tag key')
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonCredentialUnusableError) as e:
            cli_session(profile='dev').get_credentials()
        assert str(e.value) == (
            "The credential daemon can't use credential 'dev' for profile "
            "'dev': its settings changed, or its stored data can't be "
            'checked. The credential daemon said: caller configuration does '
            'not validate: bad tag key; fix it, then run: creds revalidate'
        )
        assert e.value.code == 'CONFIG_INVALID'

    @pytest.mark.fake_only
    @ONE_HOUR
    def test_a_fetch_is_one_credential_get(
        self, fake, aws_dir, no_host_credentials
    ):
        # A fetch sends only credential/get, so a daemon's protocol version
        # doesn't stop it.
        fake.protocol_version = 2
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        assert cli_session(profile='dev').get_credentials().access_key
        assert [m for m, _ in fake.calls] == ['credential/get']

    def test_a_timeout_is_not_running(
        self, aws_dir, no_host_credentials, sock_dir
    ):
        # The SEP maps a call with no reply before the timeout to
        # NOT_RUNNING.
        path = str(sock_dir / 'silent.sock')
        silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        silent.bind(path)
        silent.listen(1)
        write_config(aws_dir, DEV_PROFILE)
        try:
            with mock.patch.dict(
                'os.environ', AWS_CREDENTIAL_DAEMON_SOCKET=path
            ):
                with mock.patch(
                    'botocore.credentials.CredentialDaemonClient',
                    functools.partial(
                        BotocoreCredentialDaemonClient, timeout=0.2
                    ),
                ):
                    session = cli_session(profile='dev')
                    with pytest.raises(CredentialDaemonNotRunningError) as e:
                        session.get_credentials()
        finally:
            silent.close()
        assert str(e.value) == (
            f'The credential daemon on {path} didn\'t respond within the '
            '0.2-second call timeout. Start the credential daemon, or '
            'install it with \'aws configure credential-daemon install\', '
            'link its socket with \'aws configure credential-daemon link\', '
            'or set AWS_CREDENTIAL_DAEMON_SOCKET.'
        )


@pytest.fixture(
    params=[
        'group-writable-folder',
        'socket-owned-by-another-user',
        'peer-runs-as-another-user',
    ]
)
def untrusted_socket(request, fake):
    """The fake's socket fails one of the checks the credential provider's
    credential/get makes. Yields the reason the error gives."""
    other_uid = os.geteuid() + 4242
    if request.param == 'group-writable-folder':
        folder = os.path.dirname(fake.socket_path)
        os.chmod(folder, 0o770)
        try:
            yield (
                f'the folder {folder} is writable by other users (mode '
                f"0770). Run 'chmod go-w {folder}', or move the socket to a "
                'folder only you can write to'
            )
        finally:
            os.chmod(folder, 0o700)
    elif request.param == 'socket-owned-by-another-user':
        real_lstat = os.lstat

        def lstat_(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if str(path) == fake.socket_path:
                fields = list(st)
                fields[4] = other_uid
                return os.stat_result(fields)
            return st

        with mock.patch('botocore.credential_daemon.trust.os.lstat', lstat_):
            yield f'the socket is owned by uid {other_uid}, not by you or root'
    else:
        with mock.patch(
            'botocore.credential_daemon.trust._peer_uid',
            return_value=other_uid,
        ):
            yield (
                f'the process serving it runs as uid {other_uid}, not as '
                'you, root or the socket\'s owner'
            )


@skip_if_windows('The credential daemon socket is for Linux and macOS.')
class TestSocketChecks:
    """The credential provider's credential/get checks the socket's
    folders, its owner and the user serving it (SocketChecks.PEER), and
    fails closed."""

    @pytest.mark.fake_only
    def test_the_provider_refuses_an_untrusted_socket(
        self, fake, aws_dir, no_host_credentials, untrusted_socket
    ):
        fake.seed('dev')
        fake.calls.clear()
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonUntrustedSocketError) as e:
            cli_session(profile='dev').get_credentials()
        assert e.value.code == 'UNTRUSTED_SOCKET'
        assert str(e.value) == (
            'The credential daemon socket '
            f'{fake.socket_path} isn\'t trusted, so nothing was sent to it: '
            f'{untrusted_socket}.'
        )
        assert START_HINT not in str(e.value)
        assert fake.calls == []

    @pytest.mark.fake_only
    @ONE_HOUR
    def test_the_provider_checks_a_trusted_socket(self, fake, aws_dir):
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        with (
            mock.patch(
                'botocore.credential_daemon.transport.check_socket',
                wraps=trust.check_socket,
            ) as check_socket,
            mock.patch(
                'botocore.credential_daemon.transport.check_peer',
                wraps=trust.check_peer,
            ) as check_peer,
        ):
            credentials = cli_session(profile='dev').get_credentials()
            assert credentials.get_frozen_credentials().access_key
        assert check_socket.call_count == check_peer.call_count == 1
        assert credential_gets(fake) == [{'credential': 'dev'}]

    def test_the_provider_asks_for_the_peer_checks(self, fake, aws_dir):
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        with mock.patch.object(
            _Connection, 'open', wraps=_Connection.open
        ) as open_:
            cli_session(profile='dev').get_credentials()
        assert [c.kwargs for c in open_.call_args_list] == [
            {'checks': SocketChecks.PEER}
        ]

    @pytest.mark.fake_only
    def test_the_provider_never_checks_the_code_signature(self, fake, aws_dir):
        # On macOS, the signature check is for calls that send secrets or
        # start sign-ins, not credential/get.
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        with (
            mock.patch(
                'botocore.credential_daemon.transport.checks_code_signature',
                return_value=True,
            ),
            mock.patch(
                'botocore.credential_daemon.transport.check_code_signature'
            ) as check,
        ):
            cli_session(profile='dev').get_credentials()
        check.assert_not_called()
        assert credential_gets(fake) == [{'credential': 'dev'}]

    def test_other_calls_keep_the_full_checks(self, fake):
        # Commands that send secrets or start sign-ins use the default,
        # which checks the code signature on macOS. The fake isn't signed.
        with (
            mock.patch.object(
                _Connection, 'open', wraps=_Connection.open
            ) as open_,
            mock.patch(
                'botocore.credential_daemon.transport.checks_code_signature',
                return_value=True,
            ),
            mock.patch(
                'botocore.credential_daemon.transport.check_code_signature'
            ) as check,
        ):
            CredentialDaemonClient(socket_path=fake.socket_path).probe()
        assert [c.kwargs for c in open_.call_args_list] == [
            {'checks': SocketChecks.FULL}
        ]
        check.assert_called_once()


class TestErrorAdviceByKind:
    """The advice must work for the kind of profile it's given to."""

    SSO_CONFIG = '''
        [profile admin]
        credential_daemon = acme
        sso_session = acme
        sso_account_id = 111111111111
        sso_role_name = Admin

        [sso-session acme]
        sso_start_url = https://acme.awsapps.com/start
        sso_region = us-east-1
    '''
    KEYS_CONFIG = '''
        [profile ci]
        credential_storage = daemon
        credential_daemon = ci
    '''
    # An older SSO profile, with no sso-session.
    LEGACY_SSO_CONFIG = '''
        [profile legacy]
        credential_daemon = legacy
        sso_start_url = https://acme.awsapps.com/start
        sso_region = us-east-1
        sso_account_id = 111111111111
        sso_role_name = Admin
    '''

    def not_running(self, aws_dir, sock_dir, config, profile):
        missing = str(sock_dir / 'missing.sock')
        write_config(aws_dir, config)
        with mock.patch.dict(
            'os.environ', AWS_CREDENTIAL_DAEMON_SOCKET=missing
        ):
            with pytest.raises(CredentialDaemonNotRunningError) as e:
                cli_session(profile=profile).get_credentials()
        return str(e.value)

    @pytest.mark.parametrize(
        'config, profile',
        [
            (DEV_PROFILE, 'dev'),
            (KEYS_CONFIG, 'ci'),
            (SSO_CONFIG, 'admin'),
            (LEGACY_SSO_CONFIG, 'legacy'),
        ],
    )
    def test_not_running_says_only_that(
        self, aws_dir, no_host_credentials, sock_dir, config, profile
    ):
        # Say only that the credential daemon isn't running, for every kind,
        # with no move-back advice.
        message = self.not_running(aws_dir, sock_dir, config, profile)
        missing = sock_dir / 'missing.sock'
        assert message == (
            'The credential daemon isn\'t running: can\'t connect to '
            f'{missing}: No such file or directory. Start the credential '
            'daemon, or install it with \'aws configure credential-daemon '
            'install\', link its socket with \'aws configure '
            'credential-daemon link\', or set AWS_CREDENTIAL_DAEMON_SOCKET.'
        )

    @pytest.mark.parametrize(
        'config, profile', [('KEYS_CONFIG', 'ci'), ('SSO_CONFIG', 'admin')]
    )
    def test_not_found_names_every_way_to_sign_in(
        self, fake, aws_dir, no_host_credentials, config, profile
    ):
        # With no row, nothing says what the credential held, and nothing
        # is guessed from the profile's config: following "Run aws login"
        # would turn a keys profile into an aws login profile, possibly for
        # another identity.
        write_config(aws_dir, getattr(self, config))
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            cli_session(profile=profile).get_credentials()
        name = 'ci' if profile == 'ci' else 'acme'
        assert str(e.value) == (
            f"The credential daemon has no credential named '{name}'. Run "
            f'aws login --profile {profile} to sign in again, or run aws '
            f'configure --profile {profile} to enter its keys again. The '
            'credential daemon said: credential not found'
        )

    @pytest.mark.parametrize(
        'environ, credentials',
        [
            ({'AWS_CREDENTIAL_STORAGE': 'daemon'}, ''),
            ({}, '[ci]\ncredential_storage = daemon\n'),
            ({}, '[ci]\ncredential_storage = file\n'),
        ],
    )
    def test_not_found_advice_is_the_same_whatever_sets_the_storage(
        self,
        fake,
        aws_dir,
        no_host_credentials,
        monkeypatch,
        environ,
        credentials,
    ):
        # aws configure stores the keys under the name the profile has, or
        # moves them to files when the storage says file, so one command
        # works whichever setting decides.
        write_config(aws_dir, self.KEYS_CONFIG, credentials=credentials)
        for name, value in environ.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            cli_session(profile='ci').get_credentials()
        assert str(e.value) == (
            "The credential daemon has no credential named 'ci'. Run aws "
            'login --profile ci to sign in again, or run aws configure '
            '--profile ci to enter its keys again. The credential daemon '
            'said: credential not found'
        )

    def test_not_found_names_the_credentials_file_that_set_the_name(
        self, fake, aws_dir, no_host_credentials
    ):
        # Editing ~/.aws/config wouldn't change the name, and every command
        # that signs in again is refused while the credentials file sets
        # it, so the message says where it is first.
        write_config(
            aws_dir,
            """
                [profile ci]
                credential_daemon = ci
            """,
            credentials="""
                [ci]
                credential_daemon = other
            """,
        )
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            cli_session(profile='ci').get_credentials()
        assert str(e.value) == (
            "The credential daemon has no credential named 'other' (set by "
            f"credential_daemon in {aws_dir / 'credentials'} [ci]). Remove "
            "it there, or run aws login --profile ci to sign in again, or "
            'run aws configure --profile ci to enter its keys again. The '
            'credential daemon said: credential not found'
        )

    def test_not_found_for_a_name_in_the_config_file_is_unchanged(
        self, fake, aws_dir, no_host_credentials
    ):
        # A credentials file that doesn't set credential_daemon adds
        # nothing.
        write_config(
            aws_dir,
            self.KEYS_CONFIG,
            credentials="""
                [ci]
                region = us-west-2
            """,
        )
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            cli_session(profile='ci').get_credentials()
        assert 'set by' not in str(e.value)
        assert str(e.value).startswith(
            "The credential daemon has no credential named 'ci'. Run aws "
            'login --profile ci to sign in again'
        )

    def test_botocore_not_found_names_the_credentials_file_too(
        self, fake, aws_dir, no_host_credentials
    ):
        # Without the CLI's advice, botocore's own wording still says where
        # the name came from, and names no command.
        write_config(
            aws_dir,
            """
                [profile ci]
                credential_daemon = ci
            """,
            credentials="""
                [ci]
                credential_daemon = other
            """,
        )
        session = botocore.session.Session(profile='ci')
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            session.get_credentials()
        assert str(e.value) == (
            "The credential daemon has no credential named 'other' (set by "
            f"credential_daemon in {aws_dir / 'credentials'} [ci]). Remove "
            "it there, or create it again for profile 'ci'. The credential "
            'daemon said: credential not found'
        )

    def test_reauth_advice_comes_from_the_source(
        self, fake, aws_dir, no_host_credentials
    ):
        # The credential daemon's row says what the credential holds,
        # whatever the profile's settings.
        fake.seed('dev', kind='aws_login', status=NO_SESSION)
        # The credential daemon asks again for keys only when they have an
        # MFA device.
        fake.seed(
            'ci',
            kind='aws_iam_user',
            status=NO_SESSION,
            mfa_serial='arn:aws:iam::111122223333:mfa/ci',
        )
        write_config(
            aws_dir,
            textwrap.dedent(DEV_PROFILE) + textwrap.dedent(self.KEYS_CONFIG),
        )
        with pytest.raises(CredentialDaemonReauthRequiredError) as login_error:
            cli_session(profile='dev').get_credentials()
        with pytest.raises(CredentialDaemonReauthRequiredError) as keys_error:
            cli_session(profile='ci').get_credentials()
        assert str(login_error.value) == (
            "Session for profile 'dev' has ended. Run aws login --profile "
            'dev to sign in again.'
            " The credential daemon said: credential 'dev' requires "
            're-authentication (complete SSO sign-in in a browser)'
        )
        assert str(keys_error.value) == (
            "The MFA session for profile 'ci' has ended or hasn't started. "
            'Run aws configure mfa-login --profile ci to start one.'
            " The credential daemon said: credential 'ci' requires "
            're-authentication (enter your MFA code for '
            'arn:aws:iam::111122223333:mfa/ci)'
        )

    @pytest.mark.fake_only
    def test_refused_keys_say_to_check_them(
        self, fake, aws_dir, no_host_credentials
    ):
        # The credential daemon stores keys without trying them, so a
        # mistyped pair is first refused here, with STS's message.
        fake.seed('ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        fake.credential('ci').secrets['access_key_id'] = (
            UNRECOGNIZED_KEY_PREFIX + 'EXAMPLE'
        )
        write_config(aws_dir, self.KEYS_CONFIG)
        with pytest.raises(CredentialDaemonProviderRefusedError) as e:
            cli_session(profile='ci').get_credentials()
        assert str(e.value) == (
            "AWS refused the access keys for profile 'ci'. Check the access "
            'key ID and secret access key. Run aws configure --profile ci to '
            'enter its keys again. To use an MFA device with them, set '
            'mfa_serial first. The credential daemon said: The security '
            'token included in the request is invalid.'
        )
        assert e.value.code == 'PROVIDER_REFUSED'

    @pytest.mark.fake_only
    def test_a_refused_login_credential_keeps_botocores_message(
        self, fake, aws_dir, no_host_credentials
    ):
        # Only keys get advice: for other sources the credential daemon's
        # message says what AWS refused.
        fake.seed('dev', kind='aws_login')
        fake.fail_next('credential/get', 'PROVIDER_REFUSED', 'Denied.')
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonProviderRefusedError) as e:
            cli_session(profile='dev').get_credentials()
        assert str(e.value) == (
            "AWS refused the credential for profile 'dev'. Trying again "
            "won't help until it's fixed. The credential daemon said: "
            'Denied.'
        )

    def test_an_sso_credential_on_a_login_profile_gets_the_sso_advice(
        self, fake, aws_dir, no_host_credentials
    ):
        fake.seed('dev', kind=KIND_SSO, principal=None, status=NO_SESSION)
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            cli_session(profile='dev').get_credentials()
        assert str(e.value).startswith(
            "Session for profile 'dev' has ended. Sign in again with the "
            "tool that stored credential 'dev', or remove credential_daemon "
            "from the profile and run aws sso login --profile dev to sign in."
        )

    @pytest.mark.parametrize(
        'source, tags, advice',
        [
            ('aws_login', {}, 'Run aws login --profile ci to sign in again.'),
            (
                'aws_idc_sso',
                {},
                "Sign in again with the tool that stored credential 'ci', or "
                'remove credential_daemon from the profile and run '
                'aws sso login --profile ci to sign in.',
            ),
            (
                'aws_iam_user',
                CLI_TAGS,
                'Run aws configure --profile ci to enter its keys again. To '
                'use an MFA device with them, set mfa_serial first.',
            ),
            (
                # Another tool's keys, which aws configure doesn't replace.
                'aws_iam_user',
                {},
                "Store the keys again with the tool that stored credential "
                "'ci', or run aws configure --profile NEW-NAME to store them "
                'in a new profile.',
            ),
        ],
    )
    def test_not_found_with_a_listed_source_follows_it(
        self, fake, aws_dir, no_host_credentials, source, tags, advice
    ):
        # Such as keys that were signed out: the list still has the row.
        write_config(aws_dir, self.KEYS_CONFIG)
        row = [
            CredentialRow.from_wire(
                {'credential': 'ci', 'source': source, 'tags': tags}
            )
        ]
        self._raises_not_found(row, advice)

    @pytest.mark.parametrize(
        'tags, advice',
        [
            (
                {'created-by': 'aws-cli'},
                'Run aws sso login --profile ci to sign in again.',
            ),
            (
                {'created-by': 'aws-cli', 'team': 'x'},
                'Run aws sso login --profile ci to sign in again.',
            ),
            # No tags, another value, or tags that aren't an object.
            (
                None,
                "Sign in again with the tool that stored credential 'ci', or "
                'remove credential_daemon from the profile and run '
                'aws sso login --profile ci to sign in.',
            ),
            (
                {},
                "Sign in again with the tool that stored credential 'ci', or "
                'remove credential_daemon from the profile and run '
                'aws sso login --profile ci to sign in.',
            ),
            (
                {'created-by': 'other-tool'},
                "Sign in again with the tool that stored credential 'ci', or "
                'remove credential_daemon from the profile and run '
                'aws sso login --profile ci to sign in.',
            ),
            (
                ['created-by', 'aws-cli'],
                "Sign in again with the tool that stored credential 'ci', or "
                'remove credential_daemon from the profile and run '
                'aws sso login --profile ci to sign in.',
            ),
        ],
    )
    def test_not_found_sso_row_follows_its_tags(
        self, fake, aws_dir, no_host_credentials, tags, advice
    ):
        write_config(aws_dir, self.KEYS_CONFIG)
        row = [
            CredentialRow.from_wire(
                {'credential': 'ci', 'source': 'aws_idc_sso', 'tags': tags}
            )
        ]
        self._raises_not_found(row, advice)

    def _raises_not_found(self, row, advice):
        with (
            mock.patch.object(
                CredentialDaemonClient, 'list_credentials', return_value=row
            ),
            pytest.raises(CredentialDaemonCredentialNotFoundError) as e,
        ):
            cli_session(profile='ci').get_credentials()
        assert str(e.value) == (
            f"The credential daemon has no credential named 'ci'. {advice} "
            'The credential daemon said: credential not found'
        )

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'config, profile, name',
        [
            ('DEV_PROFILE', 'dev', 'dev'),
            ('SSO_CONFIG', 'admin', 'acme'),
            ('LEGACY_SSO_CONFIG', 'legacy', 'legacy'),
            ('KEYS_CONFIG', 'ci', 'ci'),
        ],
    )
    @pytest.mark.parametrize('listed', ['failed', 'no row', 'no source'])
    def test_reauth_advice_without_a_source_names_every_way_to_sign_in(
        self,
        fake,
        aws_dir,
        no_host_credentials,
        config,
        profile,
        name,
        listed,
    ):
        # Only the row's source says what the credential holds. When the
        # list can't say, nothing is guessed from the profile's SSO
        # settings, and the credential daemon's error still shows.
        fake.seed(name, kind=KIND_SSO, principal=None, status=NO_SESSION)
        text = (
            DEV_PROFILE if config == 'DEV_PROFILE' else getattr(self, config)
        )
        write_config(aws_dir, text)
        if listed == 'failed':
            fake.fail_next('credential/list', 'INTERNAL', 'busy')
            rows = contextlib.nullcontext()
        else:
            row = (
                []
                if listed == 'no row'
                else [CredentialRow.from_wire({'credential': name})]
            )
            rows = mock.patch.object(
                CredentialDaemonClient, 'list_credentials', return_value=row
            )
        with rows, pytest.raises(CredentialDaemonReauthRequiredError) as e:
            cli_session(profile=profile).get_credentials()
        # Only a failed list says the CLI couldn't ask, and nothing calls
        # it a session, since it may hold keys.
        why = (
            ", and the CLI couldn't ask the credential daemon how it was "
            'stored'
            if listed == 'failed'
            else ''
        )
        assert str(e.value) == (
            f"The credential for profile '{profile}' can't be used{why}. Run "
            f"aws login --profile {profile} to sign in again, or run aws "
            f'configure --profile {profile} to enter its keys again. The '
            f"credential daemon said: credential '{name}' requires "
            're-authentication (complete SSO sign-in in a browser)'
        )
        assert e.value.code == 'REAUTH_REQUIRED'

    @SSO_PAIR_XFAIL
    def test_a_login_credential_on_an_sso_profile_says_aws_login(
        self, fake, aws_dir, no_host_credentials
    ):
        # The source wins over the profile's SSO settings too.
        fake.seed('acme', kind='aws_login', status=NO_SESSION)
        write_config(aws_dir, self.SSO_CONFIG)
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            cli_session(profile='admin').get_credentials()
        assert str(e.value) == (
            "Session for profile 'admin' has ended. Run aws login "
            "--profile admin to sign in again. The credential daemon said: "
            "credential 'acme' "
            'requires re-authentication (complete SSO sign-in in a browser)'
        )

    def test_sso_reauth_names_the_tool_that_stored_it(
        self, fake, aws_dir, no_host_credentials
    ):
        # No created-by tag: another tool stored it, so the advice names it.
        fake.seed('acme', kind=KIND_SSO, principal=None, status=NO_SESSION)
        write_config(aws_dir, self.SSO_CONFIG)
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            cli_session(profile='admin').get_credentials()
        assert str(e.value) == (
            "Session for profile 'admin' has ended. Sign in again with the "
            "tool that stored credential 'acme', or remove credential_daemon "
            "from the profile and run aws sso login --profile admin to sign "
            "in. The credential daemon said: credential 'acme' requires "
            're-authentication (complete SSO sign-in in a browser)'
        )


class TestProfileErrors:
    def test_invalid_name(self, aws_dir):
        write_config(
            aws_dir,
            '''
            [profile dev]
            credential_daemon = me@corp
            ''',
        )
        with pytest.raises(InvalidConfigError) as e:
            cli_session(profile='dev').get_credentials()
        assert '"me@corp"' in str(e.value)

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'key, value',
        [
            ('role_arn', 'arn:aws:iam::123456789012:role/Admin'),
            ('web_identity_token_file', '/tmp/token'),
        ],
    )
    def test_conflicting_keys(self, fake, aws_dir, key, value):
        fake.seed('dev')
        write_config(
            aws_dir,
            f'''
            [profile dev]
            credential_daemon = dev
            {key} = {value}
            ''',
        )
        with pytest.raises(InvalidConfigError) as e:
            cli_session(profile='dev').get_credentials()
        assert 'credential_daemon' in str(e.value)
        assert key in str(e.value)
        assert credential_gets(fake) == []


class TestSso:
    SSO_CONFIG = '''
        [profile admin]
        credential_daemon = acme
        sso_session = acme
        sso_account_id = 111111111111
        sso_role_name = Admin

        [sso-session acme]
        sso_start_url = https://acme.awsapps.com/start
        sso_region = us-east-1
    '''

    @pytest.mark.fake_only
    def test_sends_the_profiles_account_and_role(self, fake, aws_dir):
        fake.seed('acme', kind=KIND_SSO, principal=None)
        write_config(aws_dir, self.SSO_CONFIG)
        cli_session(profile='admin').get_credentials().get_frozen_credentials()
        assert credential_gets(fake) == [
            {
                'credential': 'acme',
                'account_id': '111111111111',
                'role_name': 'Admin',
            }
        ]

    @pytest.mark.fake_only
    @pytest.mark.parametrize('kind', [KIND_LOGIN, KIND_IAM_USER])
    def test_other_profiles_ignore_stray_sso_account_and_role(
        self, fake, aws_dir, kind
    ):
        # Only an SSO profile sends its account and role.
        fake.seed('dev', kind=kind, principal=None)
        write_config(
            aws_dir,
            DEV_PROFILE
            + '''
    sso_account_id = 111111111111
    sso_role_name = Admin
''',
        )
        cli_session(profile='dev').get_credentials()
        assert credential_gets(fake) == [{'credential': 'dev'}]

    def test_a_profile_without_account_and_role_falls_through(
        self, fake, aws_dir
    ):
        # Such a profile is for bearer-token services, such as CodeCatalyst.
        # As in SSOProvider, the next credential source is tried.
        fake.seed('acme', kind=KIND_SSO, principal=None)
        write_config(
            aws_dir,
            """
            [profile codecatalyst]
            credential_daemon = acme
            sso_session = acme

            [sso-session acme]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            """,
            """
            [codecatalyst]
            aws_access_key_id = AKIDFILE
            aws_secret_access_key = file-secret
            """,
        )
        with no_credential_daemon_calls() as call:
            credentials = cli_session(profile='codecatalyst').get_credentials()
        assert credentials.access_key == 'AKIDFILE'
        assert credentials.method == 'shared-credentials-file'
        call.assert_not_called()

    def test_a_profile_without_account_and_role_falls_through_to_a_process(
        self, fake, aws_dir
    ):
        write_config(
            aws_dir,
            """
            [profile codecatalyst]
            credential_daemon = acme
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            credential_process = make-credentials
            """,
        )
        process = mock.Mock(
            return_value=RefreshableCredentials.create_from_metadata(
                {
                    'access_key': 'AKIDPROCESS',
                    'secret_key': 'process-secret',
                    'token': None,
                    'expiry_time': '2100-01-01T00:00:00Z',
                },
                refresh_using=None,
                method='custom-process',
            )
        )
        with (
            mock.patch('botocore.credentials.ProcessProvider.load', process),
            no_credential_daemon_calls() as call,
        ):
            credentials = cli_session(profile='codecatalyst').get_credentials()
        assert credentials.access_key == 'AKIDPROCESS'
        assert credentials.method == 'custom-process'
        call.assert_not_called()

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'present, missing',
        [
            ('sso_role_name = Admin', 'sso_account_id'),
            ('sso_account_id = 111111111111', 'sso_role_name'),
        ],
        ids=['no-account', 'no-role'],
    )
    def test_a_profile_with_half_a_role_is_an_error(
        self, fake, aws_dir, present, missing
    ):
        fake.seed('acme', kind=KIND_SSO, principal=None)
        write_config(
            aws_dir,
            f"""
            [profile admin]
            credential_daemon = acme
            sso_session = acme
            {present}

            [sso-session acme]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            """,
        )
        with pytest.raises(InvalidConfigError) as e:
            cli_session(profile='admin').get_credentials()
        assert str(e.value) == (
            'The profile "admin" is configured to use SSO but is missing '
            f'required configuration: {missing}'
        )
        assert credential_gets(fake) == []

    @pytest.mark.parametrize(
        'config, missing',
        [
            (
                """
                [profile admin]
                credential_daemon = acme
                sso_start_url = https://acme.awsapps.com/start
                sso_role_name = Admin
                """,
                'sso_account_id, sso_region',
            ),
            (
                """
                [profile admin]
                credential_daemon = acme
                sso_session = acme
                sso_account_id = 111111111111
                sso_role_name = Admin

                [sso-session acme]
                sso_start_url = https://acme.awsapps.com/start
                """,
                'sso_region',
            ),
        ],
        ids=['legacy-keys', 'sso-session'],
    )
    def test_lists_missing_settings_as_sso_provider_does(
        self, fake, aws_dir, config, missing
    ):
        write_config(aws_dir, config)
        with (
            no_credential_daemon_calls() as call,
            pytest.raises(InvalidConfigError) as e,
        ):
            cli_session(profile='admin').get_credentials()
        assert str(e.value) == (
            'The profile "admin" is configured to use SSO but is missing '
            f'required configuration: {missing}'
        )
        call.assert_not_called()

    def test_a_missing_sso_session_section_is_an_error(self, fake, aws_dir):
        write_config(
            aws_dir,
            """
            [profile admin]
            credential_daemon = acme
            sso_session = acme
            sso_account_id = 111111111111
            sso_role_name = Admin
            """,
        )
        with (
            no_credential_daemon_calls() as call,
            pytest.raises(InvalidConfigError) as e,
        ):
            cli_session(profile='admin').get_credentials()
        assert str(e.value) == (
            'The specified sso-session does not exist: "acme"'
        )
        call.assert_not_called()

    MISMATCH_CONFIG = '''
        [profile admin]
        credential_storage = {profile}
        {daemon}
        sso_session = acme
        {region}
        sso_account_id = 111111111111
        sso_role_name = Admin

        [profile other]
        {daemon}
        sso_session = acme
        sso_account_id = 111111111111
        sso_role_name = Admin

        [sso-session acme]
        credential_storage = {session}
        sso_start_url = https://acme.awsapps.com/start
        sso_region = us-east-1
    '''

    @pytest.mark.fake_only
    def test_the_sso_sessions_storage_wins_when_it_is_the_daemon(
        self, fake, aws_dir
    ):
        # The profile says files, the sso-session says the daemon: aws sso
        # login signed in to the daemon and wrote credential_daemon to each
        # profile on the session.
        fake.seed('acme', kind=KIND_SSO, principal=None)
        write_config(
            aws_dir,
            self.MISMATCH_CONFIG.format(
                profile='file',
                session='daemon',
                daemon='credential_daemon = acme',
                region='',
            ),
        )
        for profile in ('admin', 'other'):
            credentials = cli_session(profile=profile).get_credentials()
            assert credentials.get_frozen_credentials().access_key
        assert {get['credential'] for get in credential_gets(fake)} == {'acme'}

    def test_the_sso_sessions_storage_wins_when_it_is_files(
        self, fake, aws_dir
    ):
        # The profile says the daemon, the sso-session says files: aws sso
        # login signed in with files and wrote no credential_daemon, so the
        # SSO provider is used and doesn't refuse the mismatch.
        write_config(
            aws_dir,
            self.MISMATCH_CONFIG.format(
                profile='daemon', session='file', daemon='', region=''
            ),
        )
        with no_credential_daemon_calls() as call:
            for profile in ('admin', 'other'):
                credentials = cli_session(profile=profile).get_credentials()
                assert credentials.method == 'sso'
        call.assert_not_called()

    @pytest.mark.parametrize(
        'daemon', ['', 'credential_daemon = acme'], ids=['files', 'daemon']
    )
    def test_another_sso_setting_that_differs_is_still_an_error(
        self, fake, aws_dir, daemon
    ):
        write_config(
            aws_dir,
            self.MISMATCH_CONFIG.format(
                profile='file',
                session='file',
                daemon=daemon,
                region='sso_region = eu-west-1',
            ),
        )
        with (
            no_credential_daemon_calls() as call,
            pytest.raises(InvalidConfigError) as e,
        ):
            cli_session(profile='admin').get_credentials()
        assert str(e.value) == (
            'The value for sso_region is inconsistent between '
            'profile (eu-west-1) and sso-session (us-east-1).'
        )
        call.assert_not_called()

    @pytest.mark.fake_only
    def test_the_profiles_credential_daemon_wins_over_the_sessions(
        self, fake, aws_dir
    ):
        # credential_daemon names the profile's own credential, so a
        # different one on the sso-session is no conflict and isn't used.
        fake.seed('acme', kind=KIND_SSO, principal=None)
        write_config(
            aws_dir,
            self.SSO_CONFIG.replace(
                'sso_region = us-east-1',
                'sso_region = us-east-1\n        credential_daemon = other',
            ),
        )
        credentials = cli_session(profile='admin').get_credentials()
        assert credentials.get_frozen_credentials().access_key
        assert [get['credential'] for get in credential_gets(fake)] == ['acme']

    @pytest.mark.fake_only
    def test_an_empty_value_counts_as_set(self, fake, aws_dir):
        # As in SSOProvider, only a missing key counts as missing, so the
        # empty value goes to the credential daemon, which rejects it.
        fake.seed('acme', kind=KIND_SSO, principal=None)
        write_config(
            aws_dir,
            """
            [profile admin]
            credential_daemon = acme
            sso_session = acme
            sso_account_id =
            sso_role_name = Admin

            [sso-session acme]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            """,
        )
        with pytest.raises(CredentialDaemonRequestRejectedError):
            cli_session(profile='admin').get_credentials()
        assert credential_gets(fake) == [
            {'credential': 'acme', 'account_id': '', 'role_name': 'Admin'}
        ]

    def test_reauth_names_the_tool_that_stored_it(self, fake, aws_dir):
        fake.seed('acme', kind=KIND_SSO, principal=None, status=NO_SESSION)
        write_config(aws_dir, self.SSO_CONFIG)
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            cli_session(profile='admin').get_credentials()
        assert (
            "Sign in again with the tool that stored credential 'acme', or "
            'remove credential_daemon from the profile and run '
            'aws sso login --profile admin to sign in.'
        ) in str(e.value)


@pytest.mark.fake_only
class TestRoleChaining:
    @ONE_HOUR
    def test_role_profile_uses_credential_daemon_source_credentials(
        self, fake, aws_dir
    ):
        fake.seed('dev')
        write_config(
            aws_dir,
            '''
            [profile admin]
            role_arn = arn:aws:iam::123456789012:role/Admin
            source_profile = dev
            region = us-east-1

            [profile dev]
            credential_daemon = dev
            ''',
        )
        session = StubbedSession(profile='admin')
        stubber = session.stub(
            'sts', aws_access_key_id='x', aws_secret_access_key='y'
        )
        stubber.add_response(
            'assume_role',
            {
                'Credentials': {
                    'AccessKeyId': 'ASIAROLEEXAMPLE12345',
                    'SecretAccessKey': 'role-secret',
                    'SessionToken': 'role-token',
                    'Expiration': datetime(2099, 1, 1, tzinfo=timezone.utc),
                },
                'AssumedRoleUser': {
                    'AssumedRoleId': 'AROA:a',
                    'Arn': 'arn:aws:sts::123456789012:assumed-role/Admin/a',
                },
            },
            {
                'RoleArn': 'arn:aws:iam::123456789012:role/Admin',
                'RoleSessionName': ANY,
            },
        )
        stubber.activate()
        create_client = mock.Mock(wraps=session.create_client)
        session.create_client = create_client

        credentials = session.get_credentials()
        assert (
            credentials.get_frozen_credentials().access_key
            == 'ASIAROLEEXAMPLE12345'
        )
        assert credential_gets(fake) == [{'credential': 'dev'}]
        sts_calls = [
            call
            for call in create_client.call_args_list
            if call[0] == ('sts',)
        ]
        source_key = sts_calls[-1][1]['aws_access_key_id']
        assert source_key.startswith('ASIA')
        assert source_key != 'ASIAROLEEXAMPLE12345'


class TestSsoProfileWithoutRoleAndARole:
    """An SSO daemon profile with neither sso_account_id nor sso_role_name
    resolves as if credential_daemon weren't set, so its role_arn or
    web_identity_token_file is used."""

    SSO_SESSION = '''
        [sso-session corp]
        sso_start_url = https://corp.awsapps.com/start
        sso_region = us-east-1
    '''
    BASE = '''
        [profile base]
        aws_access_key_id = AKIDBASE
        aws_secret_access_key = s
    '''
    ROLE_ARN = 'arn:aws:iam::123456789012:role/Admin'

    def stub_assume_role(self, session, operation='assume_role'):
        stubber = session.stub(
            'sts', aws_access_key_id='x', aws_secret_access_key='y'
        )
        expected = {'RoleArn': self.ROLE_ARN, 'RoleSessionName': ANY}
        if operation == 'assume_role_with_web_identity':
            expected['WebIdentityToken'] = 'token'
        stubber.add_response(
            operation,
            {
                'Credentials': {
                    'AccessKeyId': 'ASIAROLEEXAMPLE12345',
                    'SecretAccessKey': 'role-secret',
                    'SessionToken': 'role-token',
                    'Expiration': datetime(2099, 1, 1, tzinfo=timezone.utc),
                },
                'AssumedRoleUser': {
                    'AssumedRoleId': 'AROA:a',
                    'Arn': 'arn:aws:sts::123456789012:assumed-role/Admin/a',
                },
            },
            expected,
        )
        stubber.activate()
        create_client = mock.Mock(wraps=session.create_client)
        session.create_client = create_client
        return stubber, create_client

    def source_key(self, create_client):
        sts_calls = [
            call
            for call in create_client.call_args_list
            if call[0] == ('sts',)
        ]
        return sts_calls[-1][1].get('aws_access_key_id')

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'sso_keys',
        [
            'sso_session = corp',
            'sso_start_url = https://corp.awsapps.com/start\n'
            '            sso_region = us-east-1',
        ],
        ids=['sso-session', 'legacy-keys'],
    )
    def test_assumes_the_role_without_calling_credential_daemon(
        self, fake, aws_dir, sso_keys
    ):
        fake.seed('corp', kind=KIND_SSO, principal=None)
        write_config(
            aws_dir,
            f'''
            [profile dev]
            {sso_keys}
            credential_daemon = corp
            role_arn = {self.ROLE_ARN}
            source_profile = base
            '''
            + self.BASE
            + self.SSO_SESSION,
        )
        session = StubbedSession(profile='dev')
        stubber, create_client = self.stub_assume_role(session)
        with no_credential_daemon_calls() as call:
            credentials = session.get_credentials()
            frozen = credentials.get_frozen_credentials()
        assert frozen.access_key == 'ASIAROLEEXAMPLE12345'
        assert credentials.method == 'assume-role'
        assert self.source_key(create_client) == 'AKIDBASE'
        stubber.assert_no_pending_responses()
        call.assert_not_called()
        assert fake.calls == []

    def test_a_role_profile_can_source_it(self, fake, aws_dir):
        # The rules apply to a profile reached through source_profile too.
        write_config(
            aws_dir,
            f'''
            [profile top]
            role_arn = {self.ROLE_ARN}
            source_profile = dev

            [profile dev]
            sso_session = corp
            credential_daemon = corp
            role_arn = {self.ROLE_ARN}
            source_profile = base
            '''
            + self.BASE
            + self.SSO_SESSION,
        )
        session = StubbedSession(profile='top')
        stubber = session.stub(
            'sts', aws_access_key_id='x', aws_secret_access_key='y'
        )
        for key in ('ASIADEVEXAMPLE123456', 'ASIATOPEXAMPLE123456'):
            stubber.add_response(
                'assume_role',
                {
                    'Credentials': {
                        'AccessKeyId': key,
                        'SecretAccessKey': 'role-secret',
                        'SessionToken': 'role-token',
                        'Expiration': datetime(
                            2099, 1, 1, tzinfo=timezone.utc
                        ),
                    },
                },
                {'RoleArn': self.ROLE_ARN, 'RoleSessionName': ANY},
            )
        stubber.activate()
        with no_credential_daemon_calls() as call:
            credentials = session.get_credentials()
            frozen = credentials.get_frozen_credentials()
        assert frozen.access_key == 'ASIATOPEXAMPLE123456'
        stubber.assert_no_pending_responses()
        call.assert_not_called()

    def test_uses_web_identity_without_calling_credential_daemon(
        self, fake, aws_dir
    ):
        token_file = aws_dir / 'token'
        token_file.write_text('token')
        write_config(
            aws_dir,
            f'''
            [profile dev]
            sso_session = corp
            credential_daemon = corp
            role_arn = {self.ROLE_ARN}
            web_identity_token_file = {token_file}
            '''
            + self.SSO_SESSION,
        )
        session = StubbedSession(profile='dev')
        stubber, _ = self.stub_assume_role(
            session, 'assume_role_with_web_identity'
        )
        with no_credential_daemon_calls() as call:
            credentials = session.get_credentials()
            frozen = credentials.get_frozen_credentials()
        assert frozen.access_key == 'ASIAROLEEXAMPLE12345'
        assert credentials.method == 'assume-role-with-web-identity'
        stubber.assert_no_pending_responses()
        call.assert_not_called()

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'sso_role_keys',
        [
            'sso_account_id = 111111111111\n            sso_role_name = Admin',
            'sso_account_id = 111111111111',
            'sso_role_name = Admin',
        ],
        ids=['both-keys', 'account-only', 'role-only'],
    )
    @pytest.mark.parametrize(
        'key, value',
        [
            ('role_arn', ROLE_ARN),
            ('web_identity_token_file', '/tmp/token'),
        ],
    )
    def test_a_profile_with_a_key_is_still_an_error(
        self, fake, aws_dir, sso_role_keys, key, value
    ):
        fake.seed('corp', kind=KIND_SSO, principal=None)
        write_config(
            aws_dir,
            f'''
            [profile dev]
            sso_session = corp
            credential_daemon = corp
            {sso_role_keys}
            {key} = {value}
            source_profile = base
            '''
            + self.BASE
            + self.SSO_SESSION,
        )
        with pytest.raises(InvalidConfigError) as e:
            cli_session(profile='dev').get_credentials()
        assert 'credential_daemon' in str(e.value)
        assert key in str(e.value)
        assert credential_gets(fake) == []


class TestUserAgent:
    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'kind,config,profile',
        [
            (KIND_LOGIN, DEV_PROFILE, 'dev'),
            (KIND_IAM_USER, DEV_PROFILE, 'dev'),
            (KIND_SSO, TestSso.SSO_CONFIG, 'admin'),
        ],
    )
    def test_the_feature_id_is_credential_daemon(
        self, fake, aws_dir, kind, config, profile
    ):
        # SEP Feature ID: CREDENTIAL_DAEMON (Aq in FEATURES.md), for
        # every source, from one credential/get and no credential/list.
        name = 'acme' if profile == 'admin' else 'dev'
        fake.seed(name, kind=kind, principal=None)
        write_config(aws_dir, config)
        with start_as_current_context():
            cli_session(profile=profile).get_credentials()
            assert get_context().features == {'Aq'}
        assert [method for method, _ in fake.calls] == ['credential/get']

    @pytest.mark.fake_only
    def test_keys_in_files_dont_send_the_feature_id(self, fake, aws_dir):
        write_config(
            aws_dir,
            '''
            [profile dev]
            region = us-west-2
            ''',
            '''
            [dev]
            aws_access_key_id = AKIDFILE
            aws_secret_access_key = file-secret
            ''',
        )
        with start_as_current_context():
            credentials = cli_session(profile='dev').get_credentials()
            assert credentials.access_key == 'AKIDFILE'
            assert 'Aq' not in get_context().features
        assert fake.calls == []

    @pytest.mark.fake_only
    def test_every_fetch_is_one_credential_get(self, fake, aws_dir):
        fake.seed('dev', kind=KIND_LOGIN)
        write_config(aws_dir, DEV_PROFILE)
        for _ in range(2):
            with start_as_current_context():
                cli_session(profile='dev').get_credentials()
                assert get_context().features == {'Aq'}
        assert [method for method, _ in fake.calls] == [
            'credential/get',
            'credential/get',
        ]

    def test_requests_carry_the_feature_ids(self, fake, aws_dir):
        fake.seed('dev')
        write_config(aws_dir, DEV_PROFILE)
        data_path = os.path.join(os.path.dirname(awscli.__file__), 'data')
        runner = CLIRunner(
            env={
                'AWS_DATA_PATH': data_path,
                'AWS_DEFAULT_REGION': 'us-west-2',
                'AWS_CONFIG_FILE': str(aws_dir / 'config'),
                'AWS_SHARED_CREDENTIALS_FILE': str(aws_dir / 'credentials'),
                'AWS_EC2_METADATA_DISABLED': 'true',
                'AWS_CREDENTIAL_DAEMON_SOCKET': fake.socket_path,
                'HOME': str(aws_dir / 'home'),
                'AWS_LOGIN_CACHE_DIRECTORY': str(aws_dir / 'cache'),
            }
        )
        runner.add_response(
            HTTPResponse(
                body=(
                    b'<GetCallerIdentityResponse><GetCallerIdentityResult>'
                    b'<Account>123456789012</Account>'
                    b'</GetCallerIdentityResult></GetCallerIdentityResponse>'
                )
            )
        )
        result = runner.run(['sts', 'get-caller-identity', '--profile', 'dev'])
        assert result.rc == 0, result.stderr
        user_agent = (
            result.aws_requests[0].http_requests[0].headers['User-Agent']
        )
        features = set(parse_registered_feature_ids(user_agent))
        assert 'Aq' in features


class TestResponsesTheFakeDoesNotSend:
    PROFILE = {'profiles': {'dev': {'credential_daemon': 'dev'}}}

    def provider(self, result):
        client = mock.Mock()
        client.get_credentials.return_value = result
        return CredentialDaemonProvider(
            load_config=lambda: self.PROFILE,
            profile_name='dev',
            credential_daemon_client=client,
        )

    @pytest.mark.parametrize(
        'expiry', [{'expires_at': None}, {'expires_at': ''}, {}]
    )
    def test_credentials_of_unknown_lifetime_are_refused(self, expiry):
        # Like credsd's own client: the credential daemon always sends an
        # expiry for session credentials.
        result = {
            'material': {
                'type': 'session_credentials',
                'access_key_id': 'AKID',
                'secret_access_key': 'secret',
                'session_token': 'token',
            },
            **expiry,
        }
        with pytest.raises(CredentialDaemonProtocolError) as e:
            self.provider(result).load()
        assert str(e.value) == (
            "The credential daemon sent a reply that can't be used for 'dev': "
            'expires_at is missing.'
        )

    def test_a_reply_of_unknown_lifetime_on_a_refresh_keeps_the_credentials(
        self, caplog
    ):
        # PROTOCOL_ERROR is recoverable: a failed refresh, not an error.
        client = mock.Mock()
        client.get_credentials.return_value = {
            'material': {
                'type': 'session_credentials',
                'access_key_id': 'AKID',
                'secret_access_key': 'secret',
            },
            'expires_at': '2000-01-01T00:00:00Z',
        }
        credentials = CredentialDaemonProvider(
            load_config=lambda: self.PROFILE,
            profile_name='dev',
            credential_daemon_client=client,
        ).load()
        client.get_credentials.return_value = {
            'material': {
                'type': 'session_credentials',
                'access_key_id': 'AKID2',
                'secret_access_key': 'secret2',
            },
            'expires_at': None,
        }
        with caplog.at_level('WARNING', logger='botocore.credentials'):
            frozen = credentials.get_frozen_credentials()
        assert frozen.access_key == 'AKID'
        assert 'expires_at is missing' in caplog.text
        assert 'secret2' not in caplog.text
        assert client.get_credentials.call_count == 2

    @pytest.mark.parametrize(
        'result',
        [
            {},
            {'material': {'type': 'session_credentials'}},
            {
                'material': {
                    'type': 'session_credentials',
                    'access_key_id': 'AKID',
                    'secret_access_key': '',
                }
            },
            {
                'material': {
                    'type': 'session_credentials',
                    'access_key_id': 'AKID',
                    'secret_access_key': 'secret',
                },
                'expires_at': '2026-10-27T20:00:00',
            },
            {
                'material': {
                    'type': 'session_credentials',
                    'access_key_id': 'AKID',
                    'secret_access_key': 'secret',
                },
                'expires_at': 'soon',
            },
        ],
    )
    def test_unusable_responses(self, result):
        with pytest.raises(CredentialDaemonProtocolError):
            self.provider(result).load()

    def test_unsupported_material_type_names_it(self):
        # SEP: name the type and say to update.
        result = {
            'material': {'type': 'bearer\x1b[2K', 'token': 't'},
            'expires_at': '2099-01-01T00:00:00Z',
        }
        with pytest.raises(CredentialDaemonUnsupportedMaterialError) as e:
            self.provider(result).load()
        assert str(e.value) == (
            'Material type bearer[2K from the credential daemon for \'dev\' '
            'isn\'t supported by this client. Update the tool you\'re running '
            'to a newer version.'
        )
        assert e.value.code == 'UNSUPPORTED_MATERIAL'
        assert not isinstance(e.value, CredentialDaemonProtocolError)

    @pytest.mark.parametrize(
        'material',
        [
            {'type': 'access_token', 'token': 't'},
            # Whatever the other fields hold.
            {
                'type': 'access_token',
                'access_key_id': 'AKID',
                'secret_access_key': 'secret',
            },
        ],
    )
    def test_other_material_is_unsupported_material(self, material):
        result = {'material': material, 'expires_at': None}
        with pytest.raises(CredentialDaemonUnsupportedMaterialError) as e:
            self.provider(result).load()
        assert 'access_token' in str(e.value)

    @pytest.mark.parametrize(
        'material, field',
        [
            ({'access_key_id': 'AKID', 'secret_access_key': 's'}, 'type'),
            (
                {
                    'type': None,
                    'access_key_id': 'AKID',
                    'secret_access_key': 's',
                },
                'type',
            ),
            (
                {
                    'type': '',
                    'access_key_id': 'AKID',
                    'secret_access_key': 's',
                },
                'type',
            ),
            (
                {
                    'type': 'session_credentials',
                    'access_key_id': None,
                    'secret_access_key': 's',
                },
                'access_key_id',
            ),
            (
                {
                    'type': 'session_credentials',
                    'access_key_id': 'AKID',
                    'secret_access_key': '',
                },
                'secret_access_key',
            ),
            (
                {
                    'type': 'session_credentials',
                    'access_key_id': 'AKID',
                    'secret_access_key': 7,
                },
                'secret_access_key',
            ),
        ],
    )
    def test_a_missing_field_is_named(self, material, field):
        result = {'material': material, 'expires_at': '2099-01-01T00:00:00Z'}
        with pytest.raises(CredentialDaemonProtocolError) as e:
            self.provider(result).load()
        assert str(e.value) == (
            "The credential daemon sent a reply that can't be used for 'dev': "
            f'material.{field} is missing.'
        )

    def test_errors_dont_quote_the_reply(self):
        result = {
            'material': {
                'type': 'session_credentials',
                'access_key_id': 'ASIASECRETKEYID',
                'secret_access_key': 'topsecret',
                'session_token': 'tokensecret',
            },
            'expires_at': 'soon-topsecret',
        }
        with pytest.raises(CredentialDaemonProtocolError) as e:
            self.provider(result).load()
        for value in ('ASIASECRETKEYID', 'topsecret', 'tokensecret'):
            assert value not in str(e.value)
        assert 'expires_at isn\'t a time with a time zone' in str(e.value)

    @pytest.mark.parametrize(
        'expires_at, expected',
        [
            ('2026-10-27T20:27:02Z', '2026-10-27T20:27:02+00:00'),
            ('2026-10-27T20:27:02.5Z', '2026-10-27T20:27:02.500000+00:00'),
            (
                '2026-10-27T20:27:02.123456789Z',
                '2026-10-27T20:27:02.123456+00:00',
            ),
            # Any time with a time zone counts, in UTC.
            ('2026-10-27T20:27:02+00:00', '2026-10-27T20:27:02+00:00'),
            ('2026-10-27T21:27:02+01:00', '2026-10-27T20:27:02+00:00'),
            ('2026-10-27T15:27:02-05:00', '2026-10-27T20:27:02+00:00'),
            ('2026-10-27 20:27:02Z', '2026-10-27T20:27:02+00:00'),
            (
                '2026-10-27T20:27:02.1234567890Z',
                '2026-10-27T20:27:02.123456+00:00',
            ),
        ],
    )
    def test_expiry_is_any_time_with_a_time_zone_in_utc(
        self, expires_at, expected
    ):
        result = {
            'material': {
                'type': 'session_credentials',
                'access_key_id': 'AKID',
                'secret_access_key': 'secret',
            },
            'expires_at': expires_at,
        }
        fetcher = CredentialDaemonFetcher(mock.Mock(), 'dev', 'dev')
        assert fetcher._to_metadata(result)['expiry_time'] == expected

    @pytest.mark.parametrize(
        'expires_at',
        [
            'soon',
            7,
            # No time zone.
            '2026-10-27T20:27:02',
            '2026-10-27T20:27:02.Z',
            '2026-13-27T20:27:02Z',
            '2026-02-30T20:27:02Z',
            # Out of range once in UTC.
            '9999-12-31T23:59:59-01:00',
            # A zone name other than UTC has no offset, wherever the host is.
            '2026-10-27T20:27:02 EST',
            '2026-10-27T20:27:02 QWERT',
            # Longer than any time.
            '2026-10-27T20:27:02' + '0' * 64 + 'Z',
        ],
    )
    def test_an_unparseable_expiry_is_a_protocol_error(self, expires_at):
        result = {
            'material': {
                'type': 'session_credentials',
                'access_key_id': 'AKID',
                'secret_access_key': 'secret',
            },
            'expires_at': expires_at,
        }
        with pytest.raises(CredentialDaemonProtocolError) as e:
            self.provider(result).load()
        assert 'expires_at' in str(e.value)

    @pytest.mark.parametrize('zone', ['EST', 'QWERT'])
    def test_an_unknown_zone_name_prints_no_warning(self, zone):
        # dateutil warns about a zone name it doesn't know, and the warning
        # would show part of expires_at on stderr.
        result = {
            'material': {
                'type': 'session_credentials',
                'access_key_id': 'AKID',
                'secret_access_key': 'secret',
            },
            'expires_at': f'2026-10-27T20:27:02 {zone}',
        }
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            with pytest.raises(CredentialDaemonProtocolError):
                self.provider(result).load()

    def test_the_hosts_own_zone_name_isnt_local_time(self, monkeypatch):
        # dateutil reads a name in time.tzname as the host's local zone, so
        # the same reply would work on one host and not another.
        monkeypatch.setattr('time.tzname', ('PST', 'PDT'))
        result = {
            'material': {
                'type': 'session_credentials',
                'access_key_id': 'AKID',
                'secret_access_key': 'secret',
            },
            'expires_at': '2026-10-27T20:27:02 PST',
        }
        with pytest.raises(CredentialDaemonProtocolError):
            self.provider(result).load()

    def test_the_reply_credential_isnt_compared(self):
        # The reply on a connection answers its one request.
        result = {
            'credential': 'someone-else',
            'material': {
                'type': 'session_credentials',
                'access_key_id': 'AKID',
                'secret_access_key': 'secret',
            },
            'expires_at': '2099-01-01T00:00:00Z',
        }
        credentials = self.provider(result).load()
        assert credentials.get_frozen_credentials().access_key == 'AKID'

    def test_account_and_role_are_sent_only_together(self):
        client = mock.Mock()
        client.list_credentials.return_value = []
        client.get_credentials.return_value = {
            'material': {
                'type': 'session_credentials',
                'access_key_id': 'AKID',
                'secret_access_key': 'secret',
            },
            'expires_at': '2099-01-01T00:00:00Z',
        }
        # An SSO profile with an account and no role. Its SSO check is
        # stubbed out here, so the fetch runs, and sends neither.
        profile = {
            'credential_daemon': 'dev',
            'sso_session': 'acme',
            'sso_account_id': '111111111111',
        }
        provider = CredentialDaemonProvider(
            lambda: {'profiles': {'dev': profile}},
            'dev',
            credential_daemon_client=client,
        )
        with mock.patch(
            'botocore.credentials.load_sso_profile_config', return_value={}
        ):
            provider.load()
        client.get_credentials.assert_called_with(
            'dev', account_id=None, role_name=None
        )


class TestProfileNamesWithSpacesInCommands:
    # Every command the advice prints is quoted for the shell, so pasting
    # one for profile 'my dev' names that profile, not 'my'.
    COMMANDS = {
        None: [
            "aws login --profile 'my dev' to sign in again",
            "aws configure --profile 'my dev' to enter its keys",
        ],
        'aws_login': ["aws login --profile 'my dev' to sign in again"],
        'aws_idc_sso': ["aws sso login --profile 'my dev' to sign in"],
        'aws_iam_user': ["aws configure --profile 'my dev' to enter its keys"],
    }

    # Access keys that ask again hold an MFA device, so the advice starts
    # an MFA session.
    REAUTH = {
        **COMMANDS,
        'aws_iam_user': [
            'aws configure mfa-login --profile '
            f"{compat_shell_quote('my dev')} to start one"
        ],
    }

    def explain(self, error, source):
        client = mock.Mock()
        client.get_credentials.side_effect = error
        if source is None:
            client.list_credentials.return_value = []
        else:
            client.list_credentials.return_value = [
                # The CLI's tags: an aws_iam_user row without them is
                # another tool's keys, with other advice.
                CredentialRow.from_wire(
                    {'credential': 'dev', 'source': source, 'tags': CLI_TAGS}
                )
            ]
        fetcher = CredentialDaemonFetcher(
            client, 'my dev', 'dev', event_emitter=cli_event_emitter()
        )
        with pytest.raises(CredentialDaemonError) as e:
            fetcher.fetch_credentials()
        return str(e.value)

    @pytest.mark.parametrize('source', list(COMMANDS))
    def test_reauth_commands_are_quoted(self, source):
        error = CredentialDaemonReauthRequiredError(
            error_msg='ended', code='REAUTH_REQUIRED'
        )
        message = self.explain(error, source)
        for command in self.REAUTH[source]:
            assert command in message
        assert '--profile my ' not in message
        assert "'aws " not in message

    @pytest.mark.parametrize('source', list(COMMANDS))
    def test_not_found_commands_are_quoted(self, source):
        error = CredentialDaemonCredentialNotFoundError(
            error_msg='gone', code='CREDENTIAL_NOT_FOUND'
        )
        message = self.explain(error, source)
        for command in self.COMMANDS[source]:
            assert command in message
        assert '--profile my ' not in message
        assert "'aws " not in message


class TestProfileNamesInMessages:
    # Profile names aren't limited to a safe charset, so every provider
    # message shows the name without control characters.
    PROFILE = 'dev\x1b[2K\x07'
    SHOWN = 'dev[2K'

    def explain(self, error, rows=None):
        client = mock.Mock()
        client.get_credentials.side_effect = error
        if rows is None:
            client.list_credentials.side_effect = (
                CredentialDaemonRequestRejectedError(error_msg='busy')
            )
        else:
            client.list_credentials.return_value = rows
        fetcher = CredentialDaemonFetcher(
            client, self.PROFILE, 'dev', event_emitter=cli_event_emitter()
        )
        with pytest.raises(CredentialDaemonError) as e:
            fetcher.fetch_credentials()
        message = str(e.value)
        assert '\x1b' not in message
        assert '\x07' not in message
        return message

    @pytest.mark.parametrize(
        'source, expected',
        [
            (
                None,
                "The credential for profile 'dev[2K' can't be used, and the "
                "CLI couldn't ask the credential daemon how it was stored. "
                "Run aws login --profile 'dev[2K' to sign in again, or run "
                "aws configure --profile 'dev[2K' to enter its keys again.",
            ),
            (
                'aws_login',
                "Session for profile 'dev[2K' has ended. Run aws login "
                "--profile 'dev[2K' to sign in again.",
            ),
            (
                'aws_iam_user',
                "The MFA session for profile 'dev[2K' has ended or hasn't "
                'started. Run aws configure mfa-login --profile '
                f"{compat_shell_quote('dev[2K')} to start one.",
            ),
        ],
    )
    def test_reauth(self, source, expected):
        rows = (
            None
            if source is None
            else [
                # The CLI's tags: an aws_iam_user row without them is
                # another tool's keys, with other advice.
                CredentialRow.from_wire(
                    {'credential': 'dev', 'source': source, 'tags': CLI_TAGS}
                )
            ]
        )
        error = CredentialDaemonReauthRequiredError(
            error_msg='ended', code='REAUTH_REQUIRED'
        )
        assert self.explain(error, rows) == expected

    def test_the_mfa_login_command_quotes_the_name_for_the_shell(self):
        # Pasted as printed, the command names the same profile.
        client = mock.Mock()
        client.get_credentials.side_effect = (
            CredentialDaemonReauthRequiredError(
                error_msg='ended', code='REAUTH_REQUIRED'
            )
        )
        client.list_credentials.return_value = [
            CredentialRow.from_wire(
                {'credential': 'keys.dev', 'source': 'aws_iam_user'}
            )
        ]
        fetcher = CredentialDaemonFetcher(
            client, 'my dev', 'keys.dev', event_emitter=cli_event_emitter()
        )
        with pytest.raises(CredentialDaemonError) as e:
            fetcher.fetch_credentials()
        assert str(e.value) == (
            "The MFA session for profile 'my dev' has ended or hasn't "
            'started. Run aws configure mfa-login --profile '
            f"{compat_shell_quote('my dev')} to start one."
        )

    @pytest.mark.parametrize(
        'source, tags, expected',
        [
            # The list failed, so nothing says the credential holds keys.
            (
                None,
                {},
                "AWS refused the credential for profile 'dev[2K'. Trying "
                "again won't help until it's fixed.",
            ),
            (
                'aws_login',
                {},
                "AWS refused the credential for profile 'dev[2K'. Trying "
                "again won't help until it's fixed.",
            ),
            (
                'aws_iam_user',
                CLI_TAGS,
                "AWS refused the access keys for profile 'dev[2K'. Check the "
                'access key ID and secret access key. Run aws configure '
                "--profile 'dev[2K' to enter its keys again. To use an MFA "
                'device with them, set mfa_serial first.',
            ),
            (
                # Another tool's keys, which aws configure doesn't replace.
                'aws_iam_user',
                {},
                "AWS refused the access keys for profile 'dev[2K'. Check the "
                'access key ID and secret access key. Store the keys again '
                "with the tool that stored credential 'dev', or run aws "
                'configure --profile NEW-NAME to store them in a new profile.',
            ),
        ],
    )
    def test_refused(self, source, tags, expected):
        rows = (
            None
            if source is None
            else [
                CredentialRow.from_wire(
                    {'credential': 'dev', 'source': source, 'tags': tags}
                )
            ]
        )
        error = CredentialDaemonProviderRefusedError(
            error_msg='refused', code='PROVIDER_REFUSED'
        )
        assert self.explain(error, rows) == expected

    @pytest.mark.parametrize(
        'source, advice',
        [
            (
                None,
                "Run aws login --profile 'dev[2K' to sign in again, or run "
                "aws configure --profile 'dev[2K' to enter its keys again.",
            ),
            (
                'aws_idc_sso',
                "Run aws sso login --profile 'dev[2K' to sign in again.",
            ),
            (
                'aws_iam_user',
                "Run aws configure --profile 'dev[2K' to enter its keys "
                'again. To use an MFA device with them, set mfa_serial first.',
            ),
        ],
    )
    def test_not_found(self, source, advice):
        rows = (
            None
            if source is None
            else [
                # The CLI's tags: an aws_iam_user row without them is
                # another tool's keys, with other advice.
                CredentialRow.from_wire(
                    {'credential': 'dev', 'source': source, 'tags': CLI_TAGS}
                )
            ]
        )
        error = CredentialDaemonCredentialNotFoundError(
            error_msg='gone', code='CREDENTIAL_NOT_FOUND'
        )
        assert self.explain(error, rows) == (
            f"The credential daemon has no credential named 'dev'. {advice}"
        )

    def test_sso_advice_shows_the_credential_name_without_control_characters(
        self,
    ):
        # The provider refuses such names in the config, but the advice
        # strips them all the same, as it does the profile name. (The
        # error's own first sentence is botocore's and isn't checked here.)
        name = 'acme\x1b[2K'
        client = mock.Mock()
        client.get_credentials.side_effect = (
            CredentialDaemonCredentialNotFoundError(
                error_msg='gone', code='CREDENTIAL_NOT_FOUND'
            )
        )
        client.list_credentials.return_value = [
            CredentialRow.from_wire(
                {'credential': name, 'source': 'aws_idc_sso'}
            )
        ]
        fetcher = CredentialDaemonFetcher(
            client, self.PROFILE, name, event_emitter=cli_event_emitter()
        )
        with pytest.raises(CredentialDaemonError) as e:
            fetcher.fetch_credentials()
        assert (
            "Sign in again with the tool that stored credential 'acme[2K', or "
            'remove credential_daemon from the profile and run '
            "aws sso login --profile 'dev[2K' to sign in."
        ) in str(e.value)

    def test_unusable(self):
        error = CredentialDaemonCredentialUnusableError(
            error_msg='drifted', code='CONFIG_DRIFTED'
        )
        assert self.explain(error) == (
            "The credential daemon can't use credential 'dev' for profile "
            "'dev[2K': its settings changed, or its stored data can't be "
            'checked.'
        )

    def test_unsupported_platform(self):
        message = self.explain(
            CredentialDaemonUnsupportedPlatformError(error_msg='windows')
        )
        assert "profile 'dev[2K'" in message


class TestErrorFields:
    # The provider's errors are built from fields, as botocore's fmt
    # errors are; error_msg still gives the whole message.
    def test_fields_build_the_message_and_stay_on_the_error(self):
        error = CredentialDaemonCredentialNotFoundError(
            credential_name='dev',
            advice='Run aws login --profile dev to sign in again.',
            code='CREDENTIAL_NOT_FOUND',
            daemon_message='No credential named dev',
        )
        assert str(error) == (
            "The credential daemon has no credential named 'dev'. Run aws "
            "login --profile dev to sign in again. The credential daemon "
            'said: No credential named dev'
        )
        assert error.kwargs['credential_name'] == 'dev'
        assert 'daemon_said' not in error.kwargs
        assert error.code == 'CREDENTIAL_NOT_FOUND'

    def test_error_msg_wins_over_the_fields(self):
        error = CredentialDaemonCredentialNotFoundError(
            error_msg='No credential named dev', code='CREDENTIAL_NOT_FOUND'
        )
        assert str(error) == 'No credential named dev'

    @pytest.mark.parametrize(
        'daemon_message, said',
        [
            (None, ''),
            ('timed out', ' The credential daemon said: timed out.'),
            ('timed out!', ' The credential daemon said: timed out!'),
        ],
    )
    def test_provider_unavailable_ends_the_daemons_sentence(
        self, daemon_message, said
    ):
        error = CredentialDaemonProviderUnavailableError(
            daemon_message=daemon_message
        )
        assert str(error) == (
            "The credential daemon couldn't get credentials from AWS."
            f'{said} If you use a proxy, set HTTPS_PROXY (and AWS_CA_BUNDLE, '
            "if the proxy inspects TLS) in the credential daemon's service "
            "settings. Settings in your shell don't reach it."
        )

    @pytest.mark.parametrize(
        'error',
        [
            CredentialDaemonCredentialUnusableError(
                credential_name='dev', profile='dev', daemon_message='x'
            ),
            CredentialDaemonProtocolError(
                credential_name='dev', problem='expires_at is missing'
            ),
            CredentialDaemonProtocolError(error_msg='bad reply'),
        ],
    )
    def test_errors_built_from_fields_can_be_pickled(self, error):
        copy = pickle.loads(pickle.dumps(error))
        assert type(copy) is type(error)
        assert str(copy) == str(error)
        assert copy.kwargs == error.kwargs


class TestRefresh:
    PROFILE = {'profiles': {'dev': {'credential_daemon': 'dev'}}}
    START = datetime(2026, 1, 1, tzinfo=timezone.utc)
    NON_RECOVERABLE = [
        CredentialDaemonReauthRequiredError,
        CredentialDaemonCredentialNotFoundError,
        CredentialDaemonUnsupportedMaterialError,
        CredentialDaemonUnsupportedPlatformError,
    ]
    # Time left on the credentials when they're next used.
    WINDOWS = {
        'advisory': timedelta(minutes=12),
        'mandatory': timedelta(seconds=30),
        'expired': timedelta(seconds=-30),
    }

    @pytest.fixture(autouse=True)
    def clock(self, monkeypatch):
        self.now = self.START
        monkeypatch.setattr(
            botocore.credentials, '_local_now', lambda: self.now
        )

    def client(self, expires_at, access_key='AKID'):
        client = mock.Mock()
        client.list_credentials.return_value = []
        client.get_credentials.return_value = self.result(
            expires_at, access_key
        )
        return client

    def result(self, expires_at, access_key='AKID'):
        return {
            'material': {
                'type': 'session_credentials',
                'access_key_id': access_key,
                'secret_access_key': 'secret',
                'session_token': 'token',
            },
            'expires_at': expires_at.strftime('%Y-%m-%dT%H:%M:%SZ'),
        }

    def provider(self, client):
        return CredentialDaemonProvider(
            load_config=lambda: self.PROFILE,
            profile_name='dev',
            credential_daemon_client=client,
        )

    def load(self, client):
        return self.provider(client).load()

    def loaded_for(self, window):
        # Credentials for an hour, then the clock moved to the window.
        expires_at = self.START + timedelta(hours=1)
        client = self.client(expires_at)
        credentials = self.load(client)
        self.now = expires_at - self.WINDOWS[window]
        return client, credentials

    @pytest.mark.parametrize(
        'lifetime, advisory',
        [
            (timedelta(minutes=15), 5 * 60),
            (timedelta(hours=1), 15 * 60),
            (timedelta(hours=12), 60 * 60),
        ],
    )
    def test_refresh_windows_scale_with_the_lifetime(self, lifetime, advisory):
        credentials = self.load(self.client(self.START + lifetime))
        assert type(credentials) is _ResilientRefreshableCredentials
        assert credentials.method == 'credential-daemon'
        assert credentials._advisory_refresh_timeout == advisory
        assert credentials._mandatory_refresh_timeout == 60

    def test_no_refresh_outside_the_advisory_window(self):
        client = self.client(self.START + timedelta(hours=1))
        credentials = self.load(client)
        for _ in range(5):
            credentials.get_frozen_credentials()
        assert client.get_credentials.call_count == 1

    @pytest.mark.parametrize('window', sorted(WINDOWS))
    def test_refresh_gets_new_credentials(self, window):
        client, credentials = self.loaded_for(window)
        client.get_credentials.return_value = self.result(
            self.now + timedelta(hours=1), access_key='AKID2'
        )
        assert credentials.get_frozen_credentials().access_key == 'AKID2'
        assert client.get_credentials.call_count == 2

    @pytest.mark.parametrize('window', sorted(WINDOWS))
    def test_not_running_keeps_the_credentials_and_backs_off(
        self, window, caplog
    ):
        client, credentials = self.loaded_for(window)
        client.get_credentials.side_effect = CredentialDaemonNotRunningError(
            error_msg='not running'
        )
        with caplog.at_level('WARNING', logger='botocore.credentials'):
            frozen = credentials.get_frozen_credentials()
        assert (frozen.access_key, frozen.token) == ('AKID', 'token')
        assert 'Credential refresh failed: not running' in caplog.text
        # No new daemon call until the backoff (at least a minute) ends.
        self.now += timedelta(seconds=59)
        assert credentials.get_frozen_credentials().access_key == 'AKID'
        assert client.get_credentials.call_count == 2

    @pytest.mark.parametrize('error_class', NON_RECOVERABLE)
    @pytest.mark.parametrize('window', sorted(WINDOWS))
    def test_non_recoverable_errors_raise_and_are_cached(
        self, window, error_class
    ):
        client, credentials = self.loaded_for(window)
        client.get_credentials.side_effect = error_class(error_msg='no')
        with pytest.raises(error_class):
            credentials.get_frozen_credentials()
        # Cached for 1 to 5 seconds, so a retry doesn't call the daemon.
        self.now += timedelta(milliseconds=500)
        with pytest.raises(error_class):
            credentials.get_frozen_credentials()
        assert client.get_credentials.call_count == 2
        # Then the daemon is asked again, and a sign-in is picked up.
        self.now += timedelta(seconds=5)
        client.get_credentials.side_effect = None
        client.get_credentials.return_value = self.result(
            self.now + timedelta(hours=1), access_key='AKID2'
        )
        assert credentials.get_frozen_credentials().access_key == 'AKID2'
        assert client.get_credentials.call_count == 3

    @pytest.mark.parametrize('error_class', NON_RECOVERABLE)
    def test_a_non_recoverable_first_fetch_error_is_cached(self, error_class):
        client = mock.Mock()
        client.get_credentials.side_effect = error_class(error_msg='no')
        provider = self.provider(client)
        for _ in range(2):
            with pytest.raises(error_class):
                provider.load()
        assert client.get_credentials.call_count == 1
        self.now += timedelta(seconds=5)
        client.get_credentials.side_effect = None
        client.get_credentials.return_value = self.result(
            self.now + timedelta(hours=1)
        )
        assert provider.load().access_key == 'AKID'
        assert client.get_credentials.call_count == 2
        # A success clears the error, even if the clock steps back.
        self.now -= timedelta(seconds=5)
        assert provider.load().access_key == 'AKID'
        assert client.get_credentials.call_count == 3

    @pytest.mark.parametrize(
        'profile',
        [
            {'credential_daemon': 'me@corp'},
            {'credential_daemon': 'dev', 'role_arn': 'arn:aws:iam::1:role/A'},
        ],
    )
    def test_an_invalid_config_error_is_cached(self, profile):
        load_config = mock.Mock(return_value={'profiles': {'dev': profile}})
        client = self.client(self.START + timedelta(hours=1))
        provider = CredentialDaemonProvider(
            load_config=load_config,
            profile_name='dev',
            credential_daemon_client=client,
        )
        for _ in range(2):
            with pytest.raises(CredentialDaemonInvalidConfigError):
                provider.load()
        assert load_config.call_count == 1
        # Once the cache ends, the fixed profile is read again.
        self.now += timedelta(seconds=5)
        load_config.return_value = self.PROFILE
        assert provider.load().access_key == 'AKID'
        assert client.get_credentials.call_count == 1

    def test_a_recoverable_first_fetch_error_isnt_cached(self):
        client = mock.Mock()
        client.get_credentials.side_effect = CredentialDaemonNotRunningError(
            error_msg='not running'
        )
        provider = self.provider(client)
        for _ in range(2):
            with pytest.raises(CredentialDaemonNotRunningError):
                provider.load()
        assert client.get_credentials.call_count == 2

    def test_expired_credentials_on_the_first_fetch_are_returned(self):
        # Returned as received; the first use tries a refresh, and keeps
        # them if the daemon sends the same expired credentials again.
        expires_at = self.START - timedelta(minutes=1)
        client = self.client(expires_at)
        credentials = self.load(client)
        assert credentials._access_key == 'AKID'
        assert credentials._expiry_time == expires_at
        assert client.get_credentials.call_count == 1
        assert credentials.get_frozen_credentials().access_key == 'AKID'
        assert client.get_credentials.call_count == 2

    @pytest.mark.parametrize('window', sorted(WINDOWS))
    def test_a_stale_reply_on_a_refresh_is_a_failed_refresh(
        self, window, caplog
    ):
        client, credentials = self.loaded_for(window)
        client.get_credentials.return_value = self.result(
            self.now, access_key='AKID2'
        )
        with caplog.at_level('WARNING', logger='botocore.credentials'):
            frozen = credentials.get_frozen_credentials()
        assert frozen.access_key == 'AKID'
        assert 'returned expired credentials' in caplog.text
        assert credentials.get_frozen_credentials().access_key == 'AKID'
        assert client.get_credentials.call_count == 2

    def unusable(self):
        return CredentialDaemonCredentialUnusableError(
            credential_name='dev', profile='dev'
        )

    @pytest.mark.parametrize('window', ['advisory', 'mandatory'])
    def test_unusable_keeps_valid_cached_credentials(self, window):
        client, credentials = self.loaded_for(window)
        client.get_credentials.side_effect = self.unusable()
        assert credentials.get_frozen_credentials().access_key == 'AKID'

    # Pending a decision: whether CREDENTIAL_UNUSABLE raises once the cached
    # credentials can't be used. strict, so the change that decides it fails.
    @pytest.mark.xfail(
        strict=True, reason='CREDENTIAL_UNUSABLE is recoverable'
    )
    @pytest.mark.parametrize('rejected', [False, True])
    def test_unusable_raises_once_the_cached_credentials_cant_be_used(
        self, rejected
    ):
        window = 'mandatory' if rejected else 'expired'
        client, credentials = self.loaded_for(window)
        if rejected:
            invalidate_rejected_credentials(
                credentials, 'ExpiredToken', None, 'AKID'
            )
        client.get_credentials.side_effect = self.unusable()
        with pytest.raises(
            CredentialDaemonCredentialUnusableError, match='settings changed'
        ):
            credentials.get_frozen_credentials()

    @pytest.mark.fake_only
    @ONE_HOUR
    @pytest.mark.parametrize('window', sorted(WINDOWS))
    def test_a_refresh_from_an_untrusted_socket_keeps_the_credentials(
        self, window, fake, daemon_env, caplog
    ):
        fake.seed('dev')
        self.now = datetime.now(timezone.utc)
        provider = CredentialDaemonProvider(
            load_config=lambda: self.PROFILE, profile_name='dev'
        )
        credentials = provider.load()
        access_key = credentials.get_frozen_credentials().access_key
        self.now = credentials._expiry_time - self.WINDOWS[window]
        with (
            mock.patch(
                'botocore.credential_daemon.trust._peer_uid',
                return_value=os.geteuid() + 4242,
            ),
            caplog.at_level('WARNING', logger='botocore.credentials'),
        ):
            frozen = credentials.get_frozen_credentials()
        assert frozen.access_key == access_key
        assert [m for m, _ in fake.calls] == ['credential/get']
        assert 'Credential refresh failed' in caplog.text

    @pytest.mark.parametrize('error_class', NON_RECOVERABLE)
    def test_a_role_with_a_daemon_source_profile_raises_the_daemon_error(
        self, error_class, tmp_path, monkeypatch
    ):
        # After both expire, the daemon's error reaches the caller, not an
        # ExpiredToken from AssumeRole with the expired daemon credentials.
        config = tmp_path / 'config'
        config.write_text(
            '[profile dev]\ncredential_daemon = dev\n'
            '[profile role]\n'
            'role_arn = arn:aws:iam::123456789012:role/Admin\n'
            'source_profile = dev\n'
        )
        monkeypatch.setenv('AWS_CONFIG_FILE', str(config))
        monkeypatch.setenv(
            'AWS_SHARED_CREDENTIALS_FILE', str(tmp_path / 'credentials')
        )
        client = self.client(self.START + timedelta(hours=1))
        sts = mock.Mock()
        sts.assume_role.return_value = {
            'Credentials': {
                'AccessKeyId': 'ASIAROLE',
                'SecretAccessKey': 'secret',
                'SessionToken': 'token',
                'Expiration': self.START + timedelta(hours=1),
            },
            'AssumedRoleUser': {
                'Arn': 'arn:aws:sts::123456789012:assumed-role/Admin/x'
            },
        }
        with mock.patch.object(
            botocore.credentials, 'CredentialDaemonClient', return_value=client
        ):
            session = botocore.session.Session(profile='role')
            session.get_component('credential_provider').get_provider(
                'assume-role'
            )._client_creator = lambda *args, **kwargs: sts
            credentials = session.get_credentials()
            credentials._time_fetcher = lambda: self.now
            assert credentials.get_frozen_credentials().access_key == (
                'ASIAROLE'
            )
            client.get_credentials.side_effect = error_class(error_msg='no')
            self.now = self.START + timedelta(hours=1, minutes=1)
            with pytest.raises(error_class):
                credentials.get_frozen_credentials()
        assert sts.assume_role.call_count == 1


DAEMON_LIST_HEADER = (
    'NAME       : VALUE                    : TYPE              : LOCATION\n'
)


# Runs its own fake.
@pytest.mark.fake_only
class TestCommands(BaseAWSCommandParamsTest):
    def setUp(self):
        super().setUp()
        self.fake = FakeCredentialDaemon().start()
        self.addCleanup(self.fake.stop)
        self.environ['AWS_CREDENTIAL_DAEMON_SOCKET'] = self.fake.socket_path
        with open(self.environ['AWS_CONFIG_FILE'], 'w') as f:
            f.write(textwrap.dedent(DEV_PROFILE))
        # The driver reads the config file when it's created.
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)

    def test_api_call(self):
        self.fake.seed('dev')
        self.parsed_response = {'Account': DEFAULT_ACCOUNT_ID}
        self.run_cmd('sts get-caller-identity --profile dev')
        self.assertEqual(credential_gets(self.fake), [{'credential': 'dev'}])

    def test_a_failed_daemon_call_is_not_retried(self):
        # The SEP: the SDK's request retry policies don't apply to the
        # daemon call, so a command whose credential/get fails makes one
        # call, even with more retry attempts configured.
        self.environ['AWS_MAX_ATTEMPTS'] = '5'
        self.environ['AWS_RETRY_MODE'] = 'standard'
        self.fake.seed('dev')
        self.fake.fail_next('credential/get', 'PROVIDER_UNAVAILABLE')
        self.run_cmd('sts get-caller-identity --profile dev', expected_rc=255)
        self.assertEqual(credential_gets(self.fake), [{'credential': 'dev'}])

    def test_not_running_fails_the_command_and_sends_no_request(self):
        # The SEP: with no other credentials, a command fails with the
        # provider's error and sends nothing, signed or unsigned.
        del self.environ['AWS_ACCESS_KEY_ID']
        del self.environ['AWS_SECRET_ACCESS_KEY']
        socket_path = self.fake.socket_path
        self.fake.stop()
        _, stderr, _ = self.run_cmd(
            'sts get-caller-identity --profile dev', expected_rc=255
        )
        self.assertIn(f"isn't running: can't connect to {socket_path}", stderr)
        self.assertIn(START_HINT, stderr)
        self.assertFalse(botocore.endpoint.Endpoint.make_request.called)

    def test_json_error_format_has_the_sep_code(self):
        self.fake.seed('dev')
        self.fake.fail_next('credential/get', 'REAUTH_REQUIRED')
        _, stderr, _ = self.run_cmd(
            'sts get-caller-identity --profile dev --cli-error-format json',
            expected_rc=255,
        )
        self.assertEqual(
            json.loads(stderr),
            {
                'Code': 'REAUTH_REQUIRED',
                'Message': (
                    "Session for profile 'dev' has ended. Run aws login "
                    '--profile dev to sign in again. The credential daemon '
                    'said: Injected REAUTH_REQUIRED'
                ),
            },
        )

    def test_default_error_format_has_no_sep_code(self):
        self.fake.seed('dev')
        self.fake.fail_next('credential/get', 'REAUTH_REQUIRED')
        _, stderr, _ = self.run_cmd(
            'sts get-caller-identity --profile dev', expected_rc=255
        )
        self.assertEqual(
            stderr,
            "\naws: [ERROR]: Session for profile 'dev' has ended. Run aws "
            'login --profile dev to sign in again. The credential daemon '
            'said: Injected REAUTH_REQUIRED\n',
        )

    def test_json_error_format_has_invalid_config_for_a_bad_name(self):
        with open(self.environ['AWS_CONFIG_FILE'], 'w') as f:
            f.write('[profile dev]\ncredential_daemon = .bad\n')
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)
        _, stderr, _ = self.run_cmd(
            'sts get-caller-identity --profile dev --cli-error-format json',
            expected_rc=255,
        )
        self.assertEqual(json.loads(stderr)['Code'], 'INVALID_CONFIG')
        self.assertEqual(credential_gets(self.fake), [])

    def test_debug_output_of_a_reply_that_isnt_json_has_no_secret(self):
        # The decode error holds the whole reply line, with its secrets.
        # --debug logs the error and its traceback, so nothing it chains to
        # can carry the line.
        self.fake.seed('dev')
        line = (
            b'{"jsonrpc":"2.0","id":1,"result":{"material":'
            b'{"type":"session_credentials","access_key_id":"ASIADEBUGKEYID",'
            b'"secret_access_key":"debugsecret","session_token":"debugtoken"'
            b'},"expires_at":"2099-01-01T00:00:00Z"}}x\n'
        )
        with mock.patch.object(_Connection, '_read_line', return_value=line):
            _, stderr, _ = self.run_cmd(
                'sts get-caller-identity --profile dev --debug',
                expected_rc=255,
            )
        self.assertIn('Calling the credential daemon credential/get', stderr)
        self.assertIn("isn't valid JSON", stderr)
        for secret in ('ASIADEBUGKEYID', 'debugsecret', 'debugtoken'):
            self.assertNotIn(secret, stderr)

    def test_api_call_after_logout(self):
        self.fake.seed('dev', status=NO_SESSION)
        _, stderr, _ = self.run_cmd(
            'sts get-caller-identity --profile dev', expected_rc=255
        )
        self.assertIn(
            "Session for profile 'dev' has ended. Run aws login --profile "
            'dev to sign in again.',
            stderr,
        )

    def test_api_call_with_refused_keys(self):
        # A failed credential fetch exits 255, as for an ended session.
        self.fake.seed('dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        self.fake.credential('dev').secrets['access_key_id'] = (
            UNRECOGNIZED_KEY_PREFIX + 'EXAMPLE'
        )
        _, stderr, _ = self.run_cmd(
            'sts get-caller-identity --profile dev', expected_rc=255
        )
        self.assertIn(
            "AWS refused the access keys for profile 'dev'. Check the access "
            'key ID and secret access key. Run aws configure --profile dev '
            'to enter its keys again.',
            stderr,
        )
        self.assertNotIn('try again', stderr.lower())

    def test_export_credentials_with_refused_keys(self):
        # Not a sign-in-again error, so export-credentials' usual 253.
        self.fake.seed('dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        self.fake.credential('dev').secrets['access_key_id'] = (
            UNRECOGNIZED_KEY_PREFIX + 'EXAMPLE'
        )
        _, stderr, _ = self.run_cmd(
            'configure export-credentials --profile dev', expected_rc=253
        )
        self.assertIn(
            "AWS refused the access keys for profile 'dev'. Check the access "
            'key ID and secret access key. Run aws configure --profile dev '
            'to enter its keys again.',
            stderr,
        )

    def test_login_with_a_refused_region(self):
        # A refused sign-in exits 255, as any other failed sign-in, and
        # writes nothing.
        config = textwrap.dedent('''
            [profile ld]
            credential_storage = daemon
        ''')
        with open(self.environ['AWS_CONFIG_FILE'], 'w') as f:
            f.write(config)
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)
        _, stderr, _ = self.run_cmd(
            'login --profile ld --region xx-east-1', expected_rc=255
        )
        self.assertIn(
            "AWS refused the sign-in. Check the AWS Region 'xx-east-1' and "
            "run this command again. Profile 'ld' wasn't changed.",
            stderr,
        )
        with open(self.environ['AWS_CONFIG_FILE']) as f:
            self.assertEqual(f.read(), config)
        self.assertEqual(self.fake.list_rows(), [])

    def test_export_credentials(self):
        self.fake.seed('dev')
        stdout, _, _ = self.run_cmd(
            'configure export-credentials --profile dev --format process'
        )
        output = json.loads(stdout)
        self.assertTrue(output['AccessKeyId'].startswith('ASIA'))
        self.assertTrue(output['SessionToken'])
        self.assertTrue(output['Expiration'])

    def assert_export_says_sign_in_again(self, advice):
        # Exit 255 with the sign-in advice, like API calls and an expired
        # aws login session in files, not the 253 configuration error.
        _, stderr, _ = self.run_cmd(
            'configure export-credentials --profile dev', expected_rc=255
        )
        self.assertIn(f'aws: [ERROR]: {advice}', stderr)
        self.assertNotIn('Unable to retrieve credentials', stderr)

    def test_export_credentials_after_the_session_ends(self):
        self.fake.seed('dev', status=NO_SESSION)
        self.assert_export_says_sign_in_again(
            "Session for profile 'dev' has ended. Run "
            'aws login --profile dev to sign in again.'
        )

    def test_export_credentials_after_the_sso_session_ends(self):
        self.fake.seed('dev', kind=KIND_SSO, principal=None, status=NO_SESSION)
        self.assert_export_says_sign_in_again(
            "Session for profile 'dev' has ended. Sign in again with the "
            "tool that stored credential 'dev', or remove credential_daemon "
            "from the profile and run aws sso login --profile dev to sign in."
        )

    def test_export_credentials_after_the_mfa_session_ends(self):
        self.fake.seed(
            'dev',
            kind=KIND_IAM_USER,
            mfa_serial='arn:aws:iam::111122223333:mfa/dev',
        )
        self.assert_export_says_sign_in_again(
            "The MFA session for profile 'dev' has ended or hasn't started. "
            'Run aws configure mfa-login --profile dev to start one.'
        )

    def test_export_credentials_with_the_daemon_not_running(self):
        # Not a sign-in-again error, so still export-credentials'
        # configuration error.
        self.fake.stop()
        _, stderr, _ = self.run_cmd(
            'configure export-credentials --profile dev', expected_rc=253
        )
        self.assertIn('Unable to retrieve credentials:', stderr)

    def test_configure_list(self):
        self.fake.seed('dev')
        stdout, _, _ = self.run_cmd('configure list --profile dev')
        self.assertIn('credential-daemon', stdout)
        self.assertTrue(stdout.startswith(DAEMON_LIST_HEADER))

    def test_configure_list_lines_up_for_aws_profile(self):
        self.fake.seed('dev')
        self.environ['AWS_PROFILE'] = 'dev'
        stdout, _, _ = self.run_cmd('configure list')
        self.assertTrue(stdout.startswith(DAEMON_LIST_HEADER))

    def test_configure_list_lines_up_for_the_default_profile(self):
        with open(self.environ['AWS_CONFIG_FILE'], 'w') as f:
            f.write('[default]\ncredential_daemon = dev\n')
        self.driver = create_clidriver()
        self.entry_point = AWSCLIEntryPoint(self.driver)
        self.fake.seed('dev')
        stdout, _, _ = self.run_cmd('configure list')
        self.assertTrue(stdout.startswith(DAEMON_LIST_HEADER))

    @skip_if_windows('The link is for Linux and macOS.')
    def test_relative_daemon_socket_uses_the_link(self):
        # As the SEP says, a relative value counts as unset, so
        # ~/.aws/credential-daemon.sock is dialed.
        self.fake.seed('dev')
        home = tempfile.TemporaryDirectory(dir='/tmp', prefix='h')
        self.addCleanup(home.cleanup)
        link = Path(home.name, '.aws', 'credential-daemon.sock')
        link.parent.mkdir(mode=0o700)
        link.symlink_to(self.fake.socket_path)
        self.environ['HOME'] = home.name
        self.environ['AWS_CREDENTIAL_DAEMON_SOCKET'] = 'credsd.sock'
        self.parsed_response = {'Account': DEFAULT_ACCOUNT_ID}
        self.run_cmd('sts get-caller-identity --profile dev')
        self.assertEqual(credential_gets(self.fake), [{'credential': 'dev'}])


class TestBotocoreAlone:
    """botocore's provider without the CLI's advice: errors that name no
    command, and the event the CLI uses to add its own."""

    @pytest.mark.fake_only
    def test_reauth_names_no_command_and_lists_nothing(
        self, fake, aws_dir, no_host_credentials
    ):
        fake.seed('dev', kind='aws_login', status=NO_SESSION)
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            botocore.session.Session(profile='dev').get_credentials()
        assert str(e.value) == (
            "The credential for profile 'dev' needs a new sign-in. The "
            "credential daemon said: credential 'dev' requires "
            're-authentication (complete SSO sign-in in a browser)'
        )
        # Only the CLI's advice asks credential/list for the source.
        assert [method for method, _ in fake.calls] == ['credential/get']

    @pytest.mark.fake_only
    def test_a_refusal_says_trying_again_wont_help(
        self, fake, aws_dir, no_host_credentials
    ):
        # PROVIDER_REFUSED: the same request fails again, so there's no
        # proxy advice and no command to sign in again.
        fake.seed('dev', kind=KIND_IAM_USER)
        fake.fail_next('credential/get', 'PROVIDER_REFUSED', 'Not valid.')
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonProviderRefusedError) as e:
            botocore.session.Session(profile='dev').get_credentials()
        assert str(e.value) == (
            "AWS refused the credential for profile 'dev'. Trying again "
            "won't help until it's fixed. The credential daemon said: Not "
            'valid.'
        )
        assert e.value.code == 'PROVIDER_REFUSED'
        assert [method for method, _ in fake.calls] == ['credential/get']

    def test_not_found_names_no_command(
        self, fake, aws_dir, no_host_credentials
    ):
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            botocore.session.Session(profile='dev').get_credentials()
        assert str(e.value) == (
            "The credential daemon has no credential named 'dev'. Create it "
            "again for profile 'dev'. The credential daemon said: "
            'credential not found'
        )

    def test_no_socket_gives_the_seps_remedy(
        self, aws_dir, no_host_credentials, monkeypatch
    ):
        # The aws_dir fixture makes HOME a folder of its own.
        monkeypatch.delenv('AWS_CREDENTIAL_DAEMON_SOCKET', raising=False)
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonNotRunningError) as e:
            botocore.session.Session(profile='dev').get_credentials()
        link = aws_dir / 'home' / '.aws' / 'credential-daemon.sock'
        assert str(e.value) == (
            "The credential daemon isn't running: there's no socket at "
            f'{link}. To use the credential daemon, install it, link its '
            'socket, or set '
            'AWS_CREDENTIAL_DAEMON_SOCKET.'
        )
        assert e.value.situation is SocketSituation.NO_SOCKET

    def test_a_refused_connect_says_how_to_start_the_daemon(
        self, aws_dir, no_host_credentials, sock_dir, monkeypatch
    ):
        # A socket file nothing listens on: the connect is refused.
        path = sock_dir / 'd.sock'
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        listener.close()
        monkeypatch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', str(path))
        write_config(aws_dir, DEV_PROFILE)
        with pytest.raises(CredentialDaemonNotRunningError) as e:
            botocore.session.Session(profile='dev').get_credentials()
        assert str(e.value) == (
            "The credential daemon isn't running: can't connect to "
            f'{path}: Connection refused. Start the credential daemon, or '
            'set AWS_CREDENTIAL_DAEMON_SOCKET to its socket.'
        )

    @pytest.mark.parametrize('which', ['connect', 'call'])
    def test_a_timeout_says_how_to_start_the_daemon(
        self, which, default_client_timeouts
    ):
        path = '/run/d.sock'
        if which == 'connect':
            patches = {'connect': mock.Mock(side_effect=socket.timeout)}
        else:
            patches = {
                'connect': mock.Mock(),
                'sendall': mock.Mock(),
                'recv': mock.Mock(side_effect=socket.timeout),
            }
        client = BotocoreCredentialDaemonClient(socket_path=path)
        with (
            mock.patch.multiple(socket.socket, **patches),
            socket_checks_pass(path),
            pytest.raises(CredentialDaemonTimeoutError) as e,
        ):
            client.get_credentials('dev')
        assert str(e.value) == (
            f'{timeout_message(which, path)} {START_REMEDY}'
        )

    def test_unsupported_platform_names_no_way_out(
        self, aws_dir, no_host_credentials, monkeypatch
    ):
        monkeypatch.delenv('AWS_CREDENTIAL_DAEMON_SOCKET', raising=False)
        write_config(aws_dir, DEV_PROFILE)
        with mock.patch(
            'botocore.credential_daemon.host.Host.runs_credential_daemon',
            return_value=False,
        ):
            with pytest.raises(CredentialDaemonUnsupportedPlatformError) as e:
                botocore.session.Session(profile='dev').get_credentials()
        assert str(e.value) == (
            "The credential daemon isn't available on this platform, so "
            "profile 'dev' can't be used here."
        )

    def test_a_handler_replaces_the_error(
        self, fake, aws_dir, no_host_credentials
    ):
        write_config(aws_dir, DEV_PROFILE)
        session = botocore.session.Session(profile='dev')
        seen = []
        replacement = CredentialDaemonCredentialNotFoundError(
            error_msg='replaced'
        )

        def handler(error, profile_name, credential_name, **kwargs):
            seen.append((type(error), profile_name, credential_name))
            return replacement

        session.register('explain-credential-daemon-error', handler)
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            session.get_credentials()
        assert e.value is replacement
        assert isinstance(
            e.value.__cause__, CredentialDaemonCredentialNotFoundError
        )
        assert seen == [
            (CredentialDaemonCredentialNotFoundError, 'dev', 'dev')
        ]

    def test_a_handler_that_returns_nothing_keeps_the_error(
        self, fake, aws_dir, no_host_credentials
    ):
        write_config(aws_dir, DEV_PROFILE)
        session = botocore.session.Session(profile='dev')
        session.register(
            'explain-credential-daemon-error', lambda **kwargs: None
        )
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            session.get_credentials()
        assert "Create it again for profile 'dev'." in str(e.value)

    def test_a_handler_that_returns_a_non_error_keeps_the_error(
        self, fake, aws_dir, no_host_credentials
    ):
        # Raising the string would be a TypeError that hides the error.
        write_config(aws_dir, DEV_PROFILE)
        session = botocore.session.Session(profile='dev')
        session.register(
            'explain-credential-daemon-error', lambda **kwargs: 'not an error'
        )
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            session.get_credentials()
        assert "Create it again for profile 'dev'." in str(e.value)

    def test_a_handler_that_changes_the_class_keeps_the_error(
        self, fake, aws_dir, no_host_credentials
    ):
        # A plain CredentialDaemonError would make a non-recoverable error
        # recoverable.
        write_config(aws_dir, DEV_PROFILE)
        session = botocore.session.Session(profile='dev')
        session.register(
            'explain-credential-daemon-error',
            lambda **kwargs: CredentialDaemonError(error_msg='replaced'),
        )
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            session.get_credentials()
        assert "Create it again for profile 'dev'." in str(e.value)

    def test_a_handler_that_returns_a_subclass_keeps_the_error(
        self, fake, aws_dir, no_host_credentials
    ):
        # A subclass can add or drop the non-recoverable marker.
        class Subclass(CredentialDaemonCredentialNotFoundError):
            pass

        write_config(aws_dir, DEV_PROFILE)
        session = botocore.session.Session(profile='dev')
        session.register(
            'explain-credential-daemon-error',
            lambda **kwargs: Subclass(error_msg='replaced'),
        )
        with pytest.raises(CredentialDaemonCredentialNotFoundError) as e:
            session.get_credentials()
        assert type(e.value) is CredentialDaemonCredentialNotFoundError

    def test_the_clis_session_gives_its_advice(
        self, fake, aws_dir, no_host_credentials
    ):
        # The CLI registers its handler for every command, through the
        # handlers registry.
        fake.seed('dev', kind='aws_login', status=NO_SESSION)
        write_config(aws_dir, DEV_PROFILE)
        driver = create_clidriver()
        driver.session.set_config_variable('profile', 'dev')
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            driver.session.get_credentials()
        assert str(e.value).startswith(
            "Session for profile 'dev' has ended. Run aws login --profile "
            'dev to sign in again.'
        )
