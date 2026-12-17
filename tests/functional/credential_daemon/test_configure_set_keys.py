# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import ntpath
import sys
from argparse import Namespace

import pytest
from botocore.session import Session

from awscli.compat import compat_shell_quote
from awscli.customizations.configure.set import ConfigureSetCommand
from awscli.errorhandler import construct_cli_error_handlers_chain

GLOBALS = Namespace(region=None, endpoint_url=None, verify_ssl=None)
KEY_SETTINGS = [
    'aws_access_key_id',
    'aws_secret_access_key',
    'aws_session_token',
    'aws_security_token',
]
DAEMON_SETTING = '[profile dev]\ncredential_daemon = keys.dev\n'


@pytest.fixture(autouse=True)
def home(home_aws_dir, monkeypatch):
    for name in (
        'AWS_PROFILE',
        'AWS_DEFAULT_PROFILE',
        'AWS_CREDENTIAL_STORAGE',
    ):
        monkeypatch.delenv(name, raising=False)
    (home_aws_dir / 'credentials').chmod(0o600)
    return home_aws_dir


def test_home_is_the_test_folder_on_windows_too(home):
    # ntpath expands ~ as Windows does, on any OS.
    assert ntpath.normpath(
        ntpath.expanduser('~/.aws/credentials')
    ) == ntpath.normpath(str(home / 'credentials'))


def files(home):
    return (home / 'config').read_text(), (home / 'credentials').read_text()


def configure_set(capsys, args, profile=None):
    # The exit code and stderr, with the CLI's error handling.
    capsys.readouterr()
    session = Session(profile=profile)
    try:
        rc = ConfigureSetCommand(session)(args, GLOBALS)
    except Exception as e:
        rc = construct_cli_error_handlers_chain(session).handle_exception(
            e, stdout=sys.stdout, stderr=sys.stderr
        )
    return rc, capsys.readouterr().err


def assert_refused(home, capsys, args, profile='dev', name='dev', arg=None):
    before = files(home)
    rc, err = configure_set(capsys, args, profile)
    assert rc == 253
    assert err == (
        '\naws: [ERROR]: An error occurred (Configuration): The credential '
        "daemon doesn't support aws configure set for access keys. To store "
        f"or replace the keys for profile '{name}', run aws configure "
        f'--profile {arg or name} or aws configure import --csv.\n'
    )
    assert files(home) == before


def assert_written(home, capsys, args, profile='dev'):
    rc, err = configure_set(capsys, args, profile)
    assert (rc, err) == (0, '')
    assert files(home)[1] == f'[dev]\n{args[0]} = {args[1]}\n'


class TestRefusedForAProfileInTheDaemon:
    @pytest.mark.parametrize('key', KEY_SETTINGS)
    def test_with_profile(self, home, capsys, key):
        (home / 'config').write_text(DAEMON_SETTING)
        assert_refused(home, capsys, [key, 'AKIAEXAMPLE'])

    def test_with_aws_profile(self, home, capsys, monkeypatch):
        (home / 'config').write_text(DAEMON_SETTING)
        monkeypatch.setenv('AWS_PROFILE', 'dev')
        assert_refused(home, capsys, ['aws_access_key_id', 'AKIA'], None)

    def test_dotted_profile_name_wins_over_profile(self, home, capsys):
        (home / 'config').write_text(DAEMON_SETTING)
        assert_refused(
            home, capsys, ['profile.dev.aws_secret_access_key', 's'], 'prod'
        )

    @pytest.mark.parametrize('profile', [None, 'dev'])
    def test_default_profile(self, home, capsys, profile):
        (home / 'config').write_text('[default]\ncredential_daemon = k.d\n')
        args = ['aws_access_key_id', 'AKIA']
        if profile is not None:
            args = ['default.aws_access_key_id', 'AKIA']
        assert_refused(home, capsys, args, profile, name='default')

    def test_daemon_setting_in_the_credentials_file(self, home, capsys):
        (home / 'credentials').write_text('[dev]\ncredential_daemon = k.d\n')
        assert_refused(home, capsys, ['aws_session_token', 'token'])

    def test_saved_storage_daemon_without_a_daemon_setting(self, home, capsys):
        (home / 'config').write_text(
            '[profile dev]\ncredential_storage = daemon\n'
        )
        assert_refused(home, capsys, ['aws_access_key_id', 'AKIA'])

    def test_variable_daemon_for_a_new_profile(
        self, home, capsys, monkeypatch
    ):
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'daemon')
        assert_refused(home, capsys, ['aws_access_key_id', 'AKIA'])

    @pytest.mark.parametrize('key', ['aws_access_key_id', 'aws_session_token'])
    def test_saved_daemon_with_an_invalid_variable(
        self, home, capsys, monkeypatch, key
    ):
        # A typo in the variable doesn't hide a saved daemon: the keys
        # would go to the files of a profile tools read from the daemon
        # once the typo is fixed. Refused with the typo, as aws configure
        # and aws login refuse it.
        (home / 'config').write_text(
            '[profile dev]\ncredential_storage = daemon\n'
        )
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'deamon')
        before = files(home)
        rc, err = configure_set(capsys, [key, 'AKIA'], 'dev')
        assert rc == 253
        assert err == (
            '\naws: [ERROR]: An error occurred (Configuration): Invalid '
            'value "deamon" for AWS_CREDENTIAL_STORAGE. Use "daemon" or '
            '"file".\n'
        )
        assert files(home) == before

    @pytest.mark.parametrize('profile', [None, 'default'])
    def test_default_profile_saved_daemon_with_an_invalid_variable(
        self, home, capsys, monkeypatch, profile
    ):
        (home / 'config').write_text(
            '[default]\ncredential_storage = daemon\n'
        )
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'deamon')
        before = files(home)
        rc, err = configure_set(capsys, ['aws_access_key_id', 'AKIA'], profile)
        assert rc == 253
        assert 'Invalid value "deamon" for AWS_CREDENTIAL_STORAGE' in err
        assert files(home) == before

    def test_daemon_setting_wins_over_an_invalid_variable(
        self, home, capsys, monkeypatch
    ):
        (home / 'config').write_text(
            DAEMON_SETTING + 'credential_storage = daemon\n'
        )
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'deamon')
        assert_refused(home, capsys, ['aws_access_key_id', 'AKIA'])

    def test_daemon_setting_wins_over_storage_file(
        self, home, capsys, monkeypatch
    ):
        (home / 'config').write_text(
            DAEMON_SETTING + 'credential_storage = file\n'
        )
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'file')
        assert_refused(home, capsys, ['aws_access_key_id', 'AKIA'])

    @pytest.mark.parametrize(
        'config, message',
        [
            (
                '[profile dev]\ncredential_daemon = my keys\n',
                'The credential_daemon "my keys" in profile "dev" is not '
                'valid. Use 1 to 64 letters, digits, ".", "_" or "-", not '
                'starting with ".".',
            ),
            (
                DAEMON_SETTING
                + 'role_arn = arn:aws:iam::111122223333:role/Admin\n',
                'The profile "dev" contains both credential_daemon and '
                'role_arn. To assume a role with daemon credentials, set '
                'source_profile = dev in a separate profile.',
            ),
        ],
    )
    def test_a_daemon_setting_tools_refuse(
        self, home, capsys, config, message
    ):
        # Refused even with credential_storage = file, with the error every
        # tool gives for the daemon setting: keys in the files wouldn't be used
        # either, and aws configure fails on it the same way.
        (home / 'config').write_text(config + 'credential_storage = file\n')
        before = files(home)
        rc, err = configure_set(capsys, ['aws_access_key_id', 'AKIA'], 'dev')
        assert rc == 253
        assert err == (
            '\naws: [ERROR]: An error occurred (Configuration): '
            f'{message}\n'
        )
        assert files(home) == before

    # The name is quoted for the shell the CLI runs on: single quotes on
    # POSIX, double quotes on Windows.
    def test_profile_name_quoted_in_the_command(self, home, capsys):
        (home / 'config').write_text(
            "[profile 'my dev']\ncredential_daemon = keys.x\n"
        )
        assert_refused(
            home,
            capsys,
            ['aws_access_key_id', 'AKIA'],
            'my dev',
            name='my dev',
            arg=compat_shell_quote('my dev'),
        )


class TestTemporaryKeysGoToFiles:
    """With no credential_daemon, temporary keys go to the files as aws
    configure writes them, whatever the storage says."""

    SAVED = '[profile dev]\ncredential_storage = daemon\n'

    @pytest.mark.parametrize(
        'key', ['aws_session_token', 'aws_security_token']
    )
    def test_a_token_alone(self, home, capsys, key):
        (home / 'config').write_text(self.SAVED)
        assert_written(home, capsys, [key, 'token'])

    def test_a_token_with_the_variable(self, home, capsys, monkeypatch):
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'daemon')
        assert_written(home, capsys, ['aws_session_token', 'token'])

    @pytest.mark.parametrize(
        'key, value',
        [('aws_access_key_id', 'AKIANEW'), ('aws_secret_access_key', 'new')],
    )
    def test_a_key_next_to_a_token(self, home, capsys, key, value):
        # The pair is temporary once written, as aws configure sees it.
        (home / 'config').write_text(self.SAVED)
        temporary = (
            '[dev]\naws_access_key_id = AKIAOLD\n'
            'aws_secret_access_key = old\naws_session_token = tok\n'
        )
        (home / 'credentials').write_text(temporary)
        rc, err = configure_set(capsys, [key, value], 'dev')
        assert (rc, err) == (0, '')
        old = 'AKIAOLD' if key == 'aws_access_key_id' else 'old'
        assert files(home)[1] == temporary.replace(old, value)

    def test_a_temporary_key_id(self, home, capsys):
        (home / 'config').write_text(self.SAVED)
        assert_written(home, capsys, ['aws_access_key_id', 'ASIANEW'])

    def test_a_token_in_the_config_file_doesnt_count(self, home, capsys):
        # botocore reads the token from the section with the key ID: here
        # ~/.aws/credentials [dev], so a stale token in [profile dev]
        # leaves the keys long-term, and they'd go to the daemon.
        (home / 'config').write_text(
            self.SAVED + 'aws_session_token = stale\n'
        )
        (home / 'credentials').write_text(
            '[dev]\naws_access_key_id = AKIAOLD\n'
        )
        assert_refused(home, capsys, ['aws_secret_access_key', 's'])

    @pytest.mark.parametrize(
        'config',
        [
            # Its credentials come from the role, so aws configure keeps
            # its keys in the files.
            '[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/R\n'
            'source_profile = base\ncredential_storage = daemon\n'
            '[profile base]\nregion = x\n',
            # Two sections for the profile: aws configure keeps files.
            '[default]\nregion = x\n[profile default]\n'
            'credential_storage = daemon\n',
        ],
    )
    def test_long_term_keys_of_a_profile_kept_on_files(
        self, home, capsys, config
    ):
        (home / 'config').write_text(config)
        profile = 'dev' if 'profile dev' in config else 'default'
        rc, err = configure_set(capsys, ['aws_access_key_id', 'AKIA'], profile)
        assert (rc, err) == (0, '')
        assert files(home)[1] == f'[{profile}]\naws_access_key_id = AKIA\n'

    @pytest.mark.parametrize(
        'header, profile',
        [
            ('profile  ci', 'ci'),
            ('profiles ci', 'ci'),
            ('profile "my dev"', 'my dev'),
            ('profile default', 'default'),
        ],
    )
    @pytest.mark.parametrize(
        'key', ['aws_access_key_id', 'aws_secret_access_key']
    )
    def test_keys_of_a_section_aws_configure_does_not_write(
        self, home, capsys, header, profile, key
    ):
        # aws configure keeps these keys in the files too.
        (home / 'config').write_text(
            f'[{header}]\ncredential_storage = daemon\n'
        )
        rc, err = configure_set(capsys, [key, 'AKIA'], profile)
        assert (rc, err) == (0, '')
        assert files(home)[1] == f'[{profile}]\n{key} = AKIA\n'

    @pytest.mark.parametrize('key', ['aws_session_token', 'aws_access_key_id'])
    def test_a_daemon_setting_is_still_refused(self, home, capsys, key):
        (home / 'config').write_text(DAEMON_SETTING)
        (home / 'credentials').write_text('[dev]\naws_session_token = tok\n')
        assert_refused(home, capsys, [key, 'tok'])


class TestNestedKeyID:
    """Indented lines under an empty key ID make botocore read it as a
    nested section, not a key ID."""

    SAVED = '[profile dev]\ncredential_storage = daemon\n'
    NESTED = 'aws_access_key_id =\n    x = y\n'

    REFUSED = (
        '\naws: [ERROR]: An error occurred (Configuration): Profile '
        "'dev' has indented lines under aws_access_key_id in {where}, "
        "so the AWS CLI can't use its keys. Remove the indented lines, "
        'then run aws configure --profile dev or aws configure import '
        '--csv.\n'
    )

    def assert_nested_refused(self, home, capsys, args, where):
        before = files(home)
        rc, err = configure_set(capsys, args, 'dev')
        assert (rc, err) == (253, self.REFUSED.format(where=where))
        assert files(home) == before

    @pytest.mark.parametrize(
        'config, credentials, where',
        [
            (SAVED, f'[dev]\n{NESTED}', '~/.aws/credentials [dev]'),
            (SAVED + NESTED, '', '~/.aws/config [profile dev]'),
        ],
    )
    def test_a_secret_alone_is_refused(
        self, home, capsys, config, credentials, where
    ):
        (home / 'config').write_text(config)
        (home / 'credentials').write_text(credentials)
        self.assert_nested_refused(
            home, capsys, ['aws_secret_access_key', 'v'], where
        )

    @pytest.mark.parametrize(
        'key', ['aws_session_token', 'aws_security_token']
    )
    def test_an_empty_token_is_refused(self, home, capsys, key):
        # No token left, so only the key ID could say temporary.
        (home / 'config').write_text(self.SAVED)
        (home / 'credentials').write_text(f'[dev]\n{self.NESTED}')
        self.assert_nested_refused(
            home, capsys, [key, ''], '~/.aws/credentials [dev]'
        )

    def test_a_key_id_is_refused_as_for_any_profile(self, home, capsys):
        (home / 'config').write_text(self.SAVED)
        (home / 'credentials').write_text(f'[dev]\n{self.NESTED}')
        assert_refused(home, capsys, ['aws_access_key_id', 'AKIA'])

    @pytest.mark.parametrize(
        'key', ['aws_session_token', 'aws_security_token']
    )
    def test_a_token_still_goes_to_the_files(self, home, capsys, key):
        (home / 'config').write_text(self.SAVED)
        (home / 'credentials').write_text(f'[dev]\n{self.NESTED}')
        assert configure_set(capsys, [key, 'tok'], 'dev') == (0, '')
        assert f'{key} = tok\n' in files(home)[1]

    def test_a_secret_next_to_a_token_goes_to_the_files(self, home, capsys):
        (home / 'config').write_text(self.SAVED)
        (home / 'credentials').write_text(
            f'[dev]\n{self.NESTED}aws_session_token = tok\n'
        )
        rc, err = configure_set(capsys, ['aws_secret_access_key', 's'], 'dev')
        assert (rc, err) == (0, '')
        assert 'aws_secret_access_key = s\n' in files(home)[1]


class TestWrittenAsBefore:
    @pytest.mark.parametrize(
        'config',
        [
            '[profile dev]\nregion = us-west-2\n',
            '[profile dev]\ncredential_storage = file\n',
            '[profile prod]\ncredential_daemon = keys.prod\n',
            # An invalid value isn't checked: aws configure set checks no
            # setting's value.
            '[profile dev]\ncredential_storage = daemn\n',
            # Tools skip credential_daemon on an SSO profile with no account
            # and no role, and use the keys in the files.
            '[profile dev]\nsso_session = acme\n'
            'credential_daemon = keys.dev\n',
        ],
    )
    def test_profile_not_in_the_daemon(self, home, capsys, config):
        (home / 'config').write_text(config)
        assert_written(home, capsys, ['aws_access_key_id', 'AKIA'])

    @pytest.mark.parametrize(
        'config',
        [
            '',
            '[profile dev]\ncredential_storage = file\n',
            # Tools use the files for an SSO profile with no account and no
            # role, whatever it saves.
            '[profile dev]\nsso_session = acme\ncredential_storage = daemon\n',
            '[profile dev]\ncredential_storage = daemn\n',
        ],
    )
    def test_invalid_variable_without_a_saved_daemon(
        self, home, capsys, monkeypatch, config
    ):
        # The variable alone refuses nothing: aws configure set checks no
        # setting's value, so a typo in it would otherwise refuse every
        # files profile in that shell.
        (home / 'config').write_text(config)
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'deamon')
        assert_written(home, capsys, ['aws_access_key_id', 'AKIA'])

    def test_variable_file_without_a_daemon_setting(
        self, home, capsys, monkeypatch
    ):
        (home / 'config').write_text(
            '[profile dev]\ncredential_storage = daemon\n'
        )
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'file')
        assert_written(home, capsys, ['aws_session_token', 'token'])

    @pytest.mark.parametrize(
        'args',
        [
            ['region', 'us-east-1'],
            ['credential_storage', 'file'],
            ['mfa_serial', 'arn:aws:iam::111122223333:mfa/dev'],
        ],
    )
    def test_other_settings_on_a_profile_in_the_daemon(
        self, home, capsys, args
    ):
        (home / 'config').write_text(DAEMON_SETTING)
        assert configure_set(capsys, args, 'dev') == (0, '')
        assert files(home) == (f'{DAEMON_SETTING}{args[0]} = {args[1]}\n', '')

    def test_sso_session_section(self, home, capsys):
        (home / 'config').write_text('[default]\ncredential_daemon = k.d\n')
        args = ['aws_access_key_id', 'AKIA', '--sso-session', 'acme']
        assert configure_set(capsys, args) == (0, '')
        assert files(home) == (
            '[default]\ncredential_daemon = k.d\n'
            '[sso-session acme]\naws_access_key_id = AKIA\n',
            '',
        )
