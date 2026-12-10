# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import contextlib
import datetime
import re
import socket
import textwrap
import time

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.credentials import ContainerProvider, InstanceMetadataProvider
from botocore.exceptions import CredentialDaemonReauthRequiredError

from awscli.testutils import create_clidriver
from tests import mock
from tests.functional.credential_daemon.advice_helpers import cli_session
from tests.functional.credential_daemon.login_helpers import rendered_help
from tests.utils.credential_daemon import (
    KIND_IAM_USER,
    KIND_LOGIN,
    KIND_SSO,
    FakeCredentialDaemon,
)

DEVICE = 'arn:aws:iam::111122223333:mfa/dev'
ENV_KEY_ID = 'AKIAI44QH8DHBEXAMPLE'
INPUT = 'awscli.customizations.configure.mfalogin.compat_input'
CREATE_CLIENT = 'botocore.session.Session.create_client'
DEV = '''
[profile dev]
credential_daemon = keys.dev
'''
FILES_SOURCE = f'''
[profile src]
mfa_serial = {DEVICE}
'''
SRC_KEYS = '''
[src]
aws_access_key_id = AKIAIOSFODNN7EXAMPLE
aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY
'''
STS_RESPONSE = {
    'Credentials': {
        'AccessKeyId': 'ASIAIOSFODNN7EXAMPLE',
        'SecretAccessKey': 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY',
        'SessionToken': 'SESSION_TOKEN',
        'Expiration': datetime.datetime(
            2023, 5, 19, 18, 6, 10, tzinfo=datetime.timezone.utc
        ),
    }
}
NEW_PROFILE_WITH_DEVICE = (
    'Set its MFA device first, then store its keys and start a session:\n'
    '  aws configure set mfa_serial DEVICE-ARN --profile NEW-NAME\n'
    '  aws configure --profile NEW-NAME\n'
    '  aws configure mfa-login --profile NEW-NAME'
)
NO_DEVICE = (
    "The access keys for profile 'dev' were stored without an MFA device, "
    "so there's no MFA session to start. To use MFA, use a new profile. "
    + NEW_PROFILE_WITH_DEVICE
)
ENDED = (
    "The MFA session for profile 'dev' has ended or hasn't started. Run "
    'aws configure mfa-login --profile dev to start one.'
)


@contextlib.contextmanager
def no_host_credentials():
    """No container or instance credentials, as on a laptop."""
    with mock.patch.object(ContainerProvider, 'load', return_value=None):
        with mock.patch.object(
            InstanceMetadataProvider, 'load', return_value=None
        ):
            yield


def aws(*args):
    return create_clidriver().main(list(args))


def write(aws_dir, config='', credentials=''):
    (aws_dir / 'config').write_text(textwrap.dedent(config))
    (aws_dir / 'credentials').write_text(textwrap.dedent(credentials))
    (aws_dir / 'credentials').chmod(0o600)


def snapshot(aws_dir):
    return {
        path.name: path.read_bytes()
        for path in aws_dir.iterdir()
        if path.is_file()
    }


def methods(fake):
    return [method for method, _ in fake.calls]


@pytest.fixture
def keys(fake, aws_dir, daemon_env):
    """Profile dev, whose keys the fake holds with an MFA device."""
    fake.seed('keys.dev', kind=KIND_IAM_USER, mfa_serial=DEVICE)
    write(aws_dir, DEV)
    return fake


def error(capsys):
    """The message of the error the CLI printed, without its prefix."""
    err = capsys.readouterr().err.strip()
    return re.sub(r'^aws: \[ERROR\]: An error occurred \(\w+\): ', '', err)


def mfa_login(*args, codes=('123456',)):
    """Run aws configure mfa-login, typing ``codes`` at its prompts.
    Returns the exit code and the input mock."""
    with mock.patch(INPUT, side_effect=list(codes)) as typed:
        rc = aws('configure', 'mfa-login', *args)
    return rc, typed


class TestStartsTheSessionInTheDaemon:
    def test_the_code_starts_the_mfa_session(self, keys, aws_dir, capsys):
        before = snapshot(aws_dir)
        rc, typed = mfa_login('--profile', 'dev')
        assert rc == 0
        typed.assert_called_once_with('MFA token code: ')
        out = capsys.readouterr().out
        assert out.startswith(
            "MFA session started for profile 'dev' in the credential "
            'daemon. It expires at '
        )
        assert out.endswith(' UTC.\n')
        login = [p for m, p in keys.calls if m == 'credential/login']
        assert login == [{'credential': 'keys.dev'}]
        # The credential daemon serves the session; nothing is on disk.
        assert snapshot(aws_dir) == before
        assert keys.credential('keys.dev').mfa_expires_at is not None

    def test_the_profile_gets_credentials_after_it(self, keys):
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            cli_session(profile='dev').get_credentials()
        assert str(e.value).startswith(ENDED)
        assert mfa_login('--profile', 'dev')[0] == 0
        credentials = cli_session(profile='dev').get_credentials()
        assert credentials.get_frozen_credentials().token

    def test_an_ended_session_names_mfa_login(self, keys):
        assert mfa_login('--profile', 'dev')[0] == 0
        keys.expire('keys.dev')
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            cli_session(profile='dev').get_credentials()
        assert str(e.value).startswith(ENDED)

    def test_a_matching_serial_number_is_accepted(self, keys):
        assert mfa_login('--profile', 'dev', '--serial-number', DEVICE)[0] == 0

    def test_without_an_expiry_the_line_has_none(self, keys, capsys):
        keys.fail_next('credential/get', 'INTERNAL', 'boom')
        assert mfa_login('--profile', 'dev')[0] == 0
        assert capsys.readouterr().out == (
            "MFA session started for profile 'dev' in the credential "
            'daemon.\n'
        )

    def test_a_name_in_the_credentials_file_is_used(
        self, keys, aws_dir, capsys
    ):
        write(
            aws_dir, '[profile dev]\n', '[dev]\ncredential_daemon = keys.dev\n'
        )
        assert mfa_login('--profile', 'dev')[0] == 0

    def test_profile_option_wins_over_env_keys(self, keys, monkeypatch):
        # --profile makes the credential provider skip AWS_ACCESS_KEY_ID,
        # so the profile's MFA session in the credential daemon is used.
        monkeypatch.setenv('AWS_ACCESS_KEY_ID', ENV_KEY_ID)
        monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'env-secret')
        assert mfa_login('--profile', 'dev')[0] == 0
        assert 'credential/login' in methods(keys)

    def test_an_empty_env_key_id_doesnt_count(
        self, fake, aws_dir, daemon_env, monkeypatch
    ):
        # The credential provider skips an empty AWS_ACCESS_KEY_ID, so the
        # profile's credential_daemon is used.
        fake.seed('keys.dev', kind=KIND_IAM_USER, mfa_serial=DEVICE)
        write(aws_dir, '[default]\ncredential_daemon = keys.dev\n')
        monkeypatch.setenv('AWS_ACCESS_KEY_ID', '')
        assert mfa_login()[0] == 0
        assert 'credential/login' in methods(fake)


class TestRefusals:
    @pytest.mark.parametrize(
        'args, option',
        [
            (['--update-profile', 'other'], '--update-profile'),
            (['--duration-seconds', '3600'], '--duration-seconds'),
        ],
    )
    def test_options_that_cant_apply(self, keys, capsys, args, option):
        rc, typed = mfa_login('--profile', 'dev', *args)
        assert rc == 252
        typed.assert_not_called()
        assert error(capsys) == (
            f"{option} doesn't apply to profile 'dev': its "
            'MFA session stays in the credential daemon, which sets where '
            'it goes and how long it lasts.'
        )
        assert keys.calls == []

    def test_a_stopped_daemon_fails_before_the_prompt(self, keys, capsys):
        keys.stop()
        rc, typed = mfa_login('--profile', 'dev')
        assert rc == 253
        typed.assert_not_called()
        err = capsys.readouterr().err
        assert 'Then try again.' in err

    def test_a_failed_list(self, keys, capsys):
        keys.set_config_invalid('bad tag key')
        rc, typed = mfa_login('--profile', 'dev')
        assert rc == 253
        typed.assert_not_called()
        assert 'caller configuration does not validate' in (
            capsys.readouterr().err
        )

    def test_a_name_the_daemon_doesnt_have(
        self, fake, aws_dir, daemon_env, capsys
    ):
        write(aws_dir, DEV)
        rc, typed = mfa_login('--profile', 'dev')
        assert rc == 253
        typed.assert_not_called()
        assert error(capsys) == (
            "The credential daemon has no credential named "
            "'keys.dev' for profile 'dev'. To use files for it, remove "
            'credential_daemon from the profile and run aws configure set '
            'credential_storage file --profile dev and then aws configure '
            '--profile dev to enter its keys. Or, for MFA sessions in the '
            'credential daemon, use a new '
            'profile. ' + NEW_PROFILE_WITH_DEVICE
        )
        assert 'credential/login' not in methods(fake)

    def test_a_missing_name_with_the_variable_says_to_use_it(
        self, fake, aws_dir, daemon_env, capsys, monkeypatch
    ):
        # AWS_CREDENTIAL_STORAGE=daemon wins over credential_storage in the
        # config file, so the advice uses the variable instead.
        write(aws_dir, DEV)
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'daemon')
        rc, _ = mfa_login('--profile', 'dev')
        assert rc == 253
        assert (
            'remove credential_daemon from the profile and run aws configure '
            '--profile dev with AWS_CREDENTIAL_STORAGE=file to enter its '
            'keys. Or,'
        ) in error(capsys)

    def test_a_missing_name_with_storage_in_the_credentials_file(
        self, fake, aws_dir, daemon_env, capsys
    ):
        write(aws_dir, DEV, credentials='[dev]\ncredential_storage = daemon\n')
        rc, _ = mfa_login('--profile', 'dev')
        assert rc == 253
        assert (
            'remove credential_daemon from the profile, set '
            f"credential_storage = file in {aws_dir / 'credentials'} [dev], "
            'and then run aws configure --profile dev to enter its keys. Or,'
        ) in error(capsys)

    @pytest.mark.parametrize(
        'kind, advice',
        [
            (KIND_LOGIN, 'Run aws login --profile dev to sign in again.'),
            (
                KIND_SSO,
                "Sign in again with the tool that stored credential "
                "'keys.dev', or remove credential_daemon from the profile "
                'and run aws sso login --profile dev to sign in.',
            ),
        ],
    )
    def test_a_credential_that_isnt_keys(
        self, fake, aws_dir, daemon_env, capsys, kind, advice
    ):
        fake.seed('keys.dev', kind=kind, principal=None)
        write(aws_dir, DEV)
        rc, typed = mfa_login('--profile', 'dev')
        assert rc == 253
        typed.assert_not_called()
        assert error(capsys) == (
            'mfa-login starts MFA sessions only for access '
            f'keys in the credential daemon. {advice}'
        )
        assert 'credential/login' not in methods(fake)

    def test_keys_without_a_device(self, fake, aws_dir, daemon_env, capsys):
        fake.seed('keys.dev', kind=KIND_IAM_USER)
        write(aws_dir, DEV + f'mfa_serial = {DEVICE}\n')
        rc, typed = mfa_login('--profile', 'dev')
        assert rc == 253
        # The credential daemon asked for no code.
        typed.assert_not_called()
        assert error(capsys) == NO_DEVICE

    def test_another_serial_number(self, keys, capsys):
        rc, typed = mfa_login(
            '--profile', 'dev', '--serial-number', 'arn:aws:iam::1:mfa/old'
        )
        assert rc == 252
        typed.assert_not_called()
        assert error(capsys) == (
            "--serial-number doesn't match the MFA device "
            f"stored with the keys for profile 'dev' ({DEVICE}). Leave it "
            'out to use that device.'
        )
        assert keys.credential('keys.dev').mfa_expires_at is None

    def test_no_code(self, keys, capsys):
        rc, _ = mfa_login('--profile', 'dev', codes=[''])
        assert rc == 1
        assert 'MFA token code is required' in capsys.readouterr().err
        assert keys.credential('keys.dev').mfa_expires_at is None

    def test_a_wrong_code(self, keys, capsys):
        rc, _ = mfa_login('--profile', 'dev', codes=['000000'])
        assert rc == 1
        err = capsys.readouterr().err
        assert 'invalid MFA one time pass code' in err
        assert keys.credential('keys.dev').mfa_expires_at is None

    def test_ctrl_c_at_the_code_prompt(self, keys):
        rc, _ = mfa_login('--profile', 'dev', codes=[KeyboardInterrupt()])
        assert rc == 130
        assert keys.credential('keys.dev').mfa_expires_at is None

    def test_a_code_after_the_daemon_stops_waiting(
        self, aws_dir, monkeypatch, capsys
    ):
        with FakeCredentialDaemon(auth_timeout=0.2) as fake:
            monkeypatch.setenv(
                'AWS_CREDENTIAL_DAEMON_SOCKET', fake.socket_path
            )
            fake.seed('keys.dev', kind=KIND_IAM_USER, mfa_serial=DEVICE)
            write(aws_dir, DEV)

            def slow_code(prompt):
                time.sleep(0.5)
                return '123456'

            with mock.patch(INPUT, side_effect=slow_code):
                rc = aws('configure', 'mfa-login', '--profile', 'dev')
            assert rc == 253
            assert 'The sign-in timed out' in capsys.readouterr().err
            assert fake.credential('keys.dev').mfa_expires_at is None


class TestFilesFlow:
    """mfa-login for a profile that doesn't use the credential daemon:
    upstream's flow, which writes temporary keys to the credentials file,
    except into a profile that uses the credential daemon."""

    @pytest.fixture
    def sts(self):
        """The STS client's get_session_token. The files flow's own STS
        client and the one for typed keys both come from create_client."""
        client = mock.Mock()
        client.get_session_token.return_value = STS_RESPONSE
        with mock.patch(CREATE_CLIENT, return_value=client):
            yield client.get_session_token

    def test_a_files_profile_never_calls_the_daemon(
        self, fake, aws_dir, daemon_env, sts
    ):
        write(aws_dir, FILES_SOURCE, SRC_KEYS)
        rc, _ = mfa_login(
            '--profile', 'src', '--update-profile', 'tmp', codes=['123456']
        )
        assert rc == 0
        assert fake.calls == []
        # The duration STS gets when --duration-seconds isn't given.
        assert sts.call_args.kwargs['DurationSeconds'] == 43200
        assert 'aws_session_token = SESSION_TOKEN' in (
            (aws_dir / 'credentials').read_text()
        )

    def test_sso_profile_without_a_role_uses_files(
        self, fake, aws_dir, daemon_env, sts
    ):
        # The credential provider skips credential_daemon here, so the
        # profile's own keys sign the STS call, as before.
        config = (
            FILES_SOURCE + 'sso_session = acme\ncredential_daemon = sso.acme\n'
            '[sso-session acme]\nsso_start_url = https://example.com/start\n'
            'sso_region = us-east-1\n'
        )
        write(aws_dir, config, SRC_KEYS)
        rc, _ = mfa_login('--profile', 'src', '--update-profile', 'tmp')
        assert rc == 0
        assert fake.calls == []

    @pytest.mark.parametrize('aws_profile', [None, 'dev'])
    def test_env_keys_without_profile_option_use_files(
        self, fake, aws_dir, daemon_env, sts, monkeypatch, aws_profile
    ):
        # Without --profile, the credential provider uses
        # AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY before the profile,
        # even one with credential_daemon, so they sign the STS call as
        # before. That holds for [default] and for AWS_PROFILE.
        section = (
            'default' if aws_profile is None else f'profile {aws_profile}'
        )
        write(aws_dir, f'[{section}]\ncredential_daemon = keys.dev\n')
        if aws_profile is not None:
            monkeypatch.setenv('AWS_PROFILE', aws_profile)
        monkeypatch.setenv('AWS_ACCESS_KEY_ID', ENV_KEY_ID)
        monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'env-secret')
        fake.stop()
        rc, _ = mfa_login('--serial-number', DEVICE, '--update-profile', 'tmp')
        assert rc == 0
        assert sts.called
        assert '[tmp]\naws_access_key_id = ASIAIOSFODNN7EXAMPLE' in (
            (aws_dir / 'credentials').read_text()
        )

    def test_env_key_id_alone_fails_as_before(
        self, fake, aws_dir, daemon_env, sts, monkeypatch
    ):
        # The credential provider refuses AWS_ACCESS_KEY_ID without
        # AWS_SECRET_ACCESS_KEY, so the files flow's lookup reports it.
        write(aws_dir, '[default]\ncredential_daemon = keys.dev\n')
        monkeypatch.setenv('AWS_ACCESS_KEY_ID', ENV_KEY_ID)
        rc, typed = mfa_login()
        assert rc != 0
        assert fake.calls == []
        typed.assert_not_called()
        assert not sts.called

    @pytest.mark.parametrize(
        'target_config, message',
        [
            (
                '[profile ci]\ncredential_daemon = keys.ci\n',
                "Profile 'ci' uses the credential daemon (credential_daemon), "
                'so keys written to {credentials} wouldn\'t be used.',
            ),
            (
                '[profile ci]\ncredential_storage = daemon\n',
                "Profile 'ci' is set to keep its credentials in the "
                'credential daemon (credential_storage = daemon), so '
                "mfa-login won't write keys to {credentials} for it.",
            ),
        ],
    )
    @pytest.mark.parametrize('typed_target', [False, True])
    def test_a_target_that_uses_the_daemon_is_refused(
        self,
        fake,
        aws_dir,
        daemon_env,
        sts,
        capsys,
        target_config,
        message,
        typed_target,
    ):
        write(aws_dir, FILES_SOURCE + target_config, SRC_KEYS)
        before = snapshot(aws_dir)
        if typed_target:
            rc, _ = mfa_login('--profile', 'src', codes=['123456', 'ci'])
        else:
            rc, _ = mfa_login('--profile', 'src', '--update-profile', 'ci')
        assert rc == 253
        sts.assert_not_called()
        credentials = aws_dir / 'credentials'
        assert error(capsys) == message.format(credentials=credentials)
        assert snapshot(aws_dir) == before

    def test_a_target_set_in_the_credentials_file_is_refused(
        self, fake, aws_dir, daemon_env, sts, capsys
    ):
        write(
            aws_dir, FILES_SOURCE, SRC_KEYS + '[ci]\ncredential_daemon = a\n'
        )
        rc, _ = mfa_login('--profile', 'src', '--update-profile', 'ci')
        assert rc == 253
        sts.assert_not_called()
        assert error(capsys).startswith(
            "Profile 'ci' uses the credential daemon"
        )

    def test_a_target_name_is_shown_without_control_characters(
        self, fake, aws_dir, daemon_env, sts, capsys
    ):
        write(
            aws_dir,
            FILES_SOURCE + '[profile ci\x1b[2K]\ncredential_daemon = a\n',
            SRC_KEYS,
        )
        rc, _ = mfa_login('--profile', 'src', '--update-profile', 'ci\x1b[2K')
        assert rc == 253
        assert error(capsys).startswith(
            "Profile 'ci[2K' uses the credential daemon"
        )

    @pytest.mark.parametrize('env', [None, 'daemon', 'bogus'])
    def test_a_saved_daemon_target_is_refused_unless_the_variable_says_file(
        self, fake, aws_dir, daemon_env, sts, monkeypatch, env
    ):
        if env is not None:
            monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', env)
        write(
            aws_dir,
            FILES_SOURCE + '[profile ci]\ncredential_storage = daemon\n',
            SRC_KEYS,
        )
        rc, _ = mfa_login('--profile', 'src', '--update-profile', 'ci')
        assert rc == 253
        sts.assert_not_called()

    def test_a_target_the_provider_refuses_is_refused(
        self, fake, aws_dir, daemon_env, sts, capsys
    ):
        target = (
            '[profile ci]\ncredential_daemon = keys.ci\n'
            'role_arn = arn:aws:iam::111122223333:role/ci\n'
            'source_profile = src\n'
        )
        write(aws_dir, FILES_SOURCE + target, SRC_KEYS)
        rc, _ = mfa_login('--profile', 'src', '--update-profile', 'ci')
        assert rc == 253
        sts.assert_not_called()
        assert 'contains both credential_daemon and role_arn' in (
            error(capsys)
        )

    @pytest.mark.parametrize(
        'target_config, env',
        [
            # The variable sends this shell's credentials to files.
            ('[profile ci]\ncredential_storage = daemon\n', 'file'),
            # The variable alone doesn't refuse it.
            ('[profile ci]\nregion = us-west-2\n', 'daemon'),
            ('[profile ci]\ncredential_storage = file\n', None),
            (
                '[profile ci]\nsso_session = acme\n'
                'credential_daemon = sso.acme\n',
                None,
            ),
        ],
    )
    def test_other_targets_get_the_keys(
        self, fake, aws_dir, daemon_env, sts, monkeypatch, target_config, env
    ):
        if env is not None:
            monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', env)
        write(aws_dir, FILES_SOURCE + target_config, SRC_KEYS)
        rc, _ = mfa_login('--profile', 'src', '--update-profile', 'ci')
        assert rc == 0
        assert '[ci]\naws_access_key_id = ASIAIOSFODNN7EXAMPLE' in (
            (aws_dir / 'credentials').read_text()
        )

    @pytest.mark.parametrize('target, rc', [('ci', 253), ('tmp', 0)])
    def test_the_prompt_for_keys_checks_the_target_too(
        self, fake, aws_dir, daemon_env, sts, target, rc
    ):
        # No credentials at all: upstream asks for keys first.
        write(aws_dir, '[profile ci]\ncredential_daemon = keys.ci\n')
        with no_host_credentials():
            assert (
                mfa_login(codes=['AKIAX', 'secret', DEVICE, '123456', target])[
                    0
                ]
                == rc
            )
        assert sts.called is (rc == 0)

    def test_a_refused_update_profile_fails_before_the_code_prompt(
        self, fake, aws_dir, daemon_env, sts
    ):
        write(
            aws_dir,
            FILES_SOURCE + '[profile ci]\ncredential_daemon = keys.ci\n',
            SRC_KEYS,
        )
        rc, typed = mfa_login('--profile', 'src', '--update-profile', 'ci')
        assert rc == 253
        typed.assert_not_called()
        sts.assert_not_called()

    def test_a_refused_update_profile_fails_before_the_prompt_for_keys(
        self, fake, aws_dir, daemon_env, sts
    ):
        # No credentials at all: upstream would ask for keys and the code.
        write(aws_dir, '[profile ci]\ncredential_daemon = keys.ci\n')
        with no_host_credentials():
            rc, typed = mfa_login('--update-profile', 'ci')
        assert rc == 253
        typed.assert_not_called()
        sts.assert_not_called()


def test_help_text_is_unchanged_for_duration_seconds():
    # --duration-seconds has no argparse default now; its help never named
    # one, and still doesn't.
    help_text = rendered_help('configure', 'mfa-login')
    assert (
        '``--duration-seconds`` (integer) The duration, in seconds, that the '
        'credentials should remain valid. Minimum is 900 seconds (15 '
        'minutes), maximum is 129600 seconds (36 hours). ``--serial-number``'
    ) in help_text


def test_keys_removed_since_the_listing(keys, capsys):
    keys.fail_next(
        'credential/login', 'CREDENTIAL_NOT_FOUND', 'No credential named x'
    )
    rc, typed = mfa_login('--profile', 'dev')
    assert rc == 253
    typed.assert_not_called()
    assert error(capsys).startswith(
        "The credential daemon has no credential named 'keys.dev' for "
        "profile 'dev'. "
    )
