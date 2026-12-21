# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import socket
import textwrap
from argparse import Namespace

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.exceptions import (
    CredentialDaemonNotRunningError,
    CredentialDaemonReauthRequiredError,
    CredentialDaemonTimeoutError,
)
from botocore.session import Session

from awscli.customizations.configure.configure import ConfigureCommand
from awscli.customizations.configure.credential_daemon_keys import (
    TypedKeys,
)
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.messages import PREVIEW_NOTICE
from awscli.customizations.credential_daemon.names import (
    CLI_TAGS,
    KEYS_TAG,
    tagged_credential_name,
)
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.lines import (
    OLDER_SDKS_URL,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.testutils import create_clidriver
from tests import mock
from tests.functional.credential_daemon.advice_helpers import cli_session
from tests.utils.credential_daemon import KIND_IAM_USER, KIND_LOGIN
from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT

ACCESS_KEY = 'AKIAIOSFODNN7EXAMPLE'
SECRET_KEY = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
GLOBALS = Namespace(region=None, endpoint_url=None, verify_ssl=None)
# The developer preview notice, as printed on its own line.
PREVIEW_LINE = f'{PREVIEW_NOTICE}\n'
DEVICE = 'arn:aws:iam::111122223333:mfa/ci'
OTHER_IAM_USER = 'arn:aws:iam::123456789012:user/bob'
NOT_STORED = (
    "The keys for profile 'ci' may not have been stored in the credential "
    'daemon, and nothing was saved to ~/.aws.'
)


@pytest.fixture
def home(home_aws_dir):
    # Not readable by others, so there's no permissions warning.
    (home_aws_dir / 'credentials').chmod(0o600)
    return home_aws_dir


def write(home, name, text):
    (home / name).write_text(textwrap.dedent(text))


def read(home, name):
    return (home / name).read_text()


class Prompter:
    def __init__(self, **values):
        self._values = values

    def get_value(self, current_value, config_name, prompt_text=''):
        return self._values.get(config_name)


def new_keys(**extra):
    return dict(
        aws_access_key_id=ACCESS_KEY, aws_secret_access_key=SECRET_KEY, **extra
    )


def configure(
    fake, profile='ci', tty=True, answer=None, environ=None, **values
):
    """Run aws configure against the fake. Returns the storage question's
    mock."""
    session = Session(profile=profile)
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
    )
    if isinstance(answer, BaseException):
        ask = mock.Mock(side_effect=answer)
    else:
        ask = mock.Mock(return_value=answer)
    storage = CredentialStorage(
        session,
        credential_daemon_client=client,
        environ=environ if environ is not None else {},
        is_tty=lambda: tty,
        ask=ask,
    )
    command = ConfigureCommand(
        session,
        prompter=Prompter(**values),
        keys=TypedKeys(session, storage=storage, client=client),
    )
    with mock.patch(
        'awscli.customizations.configure.configure.maybe_prompt_agent_toolkit'
    ):
        assert command([], GLOBALS) == 0
    return ask


def bootstraps(fake):
    return [p for m, p in fake.calls if m == 'credential/bootstrap']


def fail_config_write(error):
    """An update_config that fails the ~/.aws/config write with
    ``error``."""
    update_config = ConfigFileWriter.update_config

    def update(writer, new_values, config_filename, **kwargs):
        if config_filename.endswith('config'):
            raise error
        return update_config(writer, new_values, config_filename, **kwargs)

    return mock.patch.object(ConfigFileWriter, 'update_config', update)


def assert_nothing_written(home, config=''):
    assert read(home, 'config') == textwrap.dedent(config)
    assert read(home, 'credentials') == ''


class TestNewProfile:
    @pytest.mark.fake_only
    def test_yes_stores_the_keys_in_one_config_write(self, fake, home, capsys):
        ask = configure(fake, answer=True, **new_keys(region='us-west-2'))
        assert ask.call_args[0][0] == (
            'Store these keys in the credential daemon instead of '
            '~/.aws/credentials?\n'
            'Programs will get temporary credentials instead of these keys, '
            'so IAM calls without MFA fail and presigned URLs expire with '
            'the temporary credentials.\n'
            'Older AWS SDKs can\'t use this profile: they don\'t read the '
            'credential daemon. For a workaround, see '
            + OLDER_SDKS_URL
            + ' [Y/n] '
        )
        credential = fake.credential('keys.ci')
        assert credential.kind == KIND_IAM_USER
        assert credential.secrets['secret_access_key'] == SECRET_KEY
        assert credential.tags == CLI_TAGS
        assert read(home, 'config') == (
            '[profile ci]\n'
            'region = us-west-2\n'
            'credential_storage = daemon\n'
            'credential_daemon = keys.ci\n'
        )
        assert read(home, 'credentials') == ''
        out = capsys.readouterr()
        assert out.out.endswith('Stored in the credential daemon.\n')
        assert out.err == PREVIEW_LINE

    @pytest.mark.fake_only
    def test_store_sends_the_keys_region_and_creator(self, fake, home):
        configure(fake, answer=True, **new_keys(region='eu-west-1'))
        (params,) = bootstraps(fake)
        assert params['credential'] == 'keys.ci'
        assert params['creator'] == 'aws-cli'
        assert params['provider']['type'] == 'aws_iam_user'
        assert fake.credential('keys.ci').secrets['access_key_id'] == (
            ACCESS_KEY
        )
        assert params['provider']['region'] == 'eu-west-1'

    @pytest.mark.fake_only
    def test_no_region_stores_with_us_east_1(self, fake, home):
        configure(fake, answer=True, **new_keys())
        (params,) = bootstraps(fake)
        assert params['provider']['region'] == 'us-east-1'
        assert read(home, 'config') == (
            '[profile ci]\n'
            'credential_storage = daemon\n'
            'credential_daemon = keys.ci\n'
        )

    @pytest.mark.fake_only
    def test_aws_region_isnt_the_stored_region(self, fake, home, monkeypatch):
        # No region typed or in the profile: us-east-1, as aws configure
        # import stores it, whatever the shell's AWS_REGION is.
        monkeypatch.setenv('AWS_REGION', 'eu-west-1')
        configure(fake, answer=True, **new_keys())
        (params,) = bootstraps(fake)
        assert params['provider']['region'] == 'us-east-1'

    def test_the_default_profile_is_named_keys_default(self, fake, home):
        configure(fake, profile=None, answer=True, **new_keys())
        assert fake.credential('keys.default').kind == KIND_IAM_USER
        assert read(home, 'config') == (
            '[default]\n'
            'credential_storage = daemon\n'
            'credential_daemon = keys.default\n'
        )

    @pytest.mark.fake_only
    def test_profile_name_is_cleaned_in_the_credential_name(self, fake, home):
        configure(fake, profile='me@corp', answer=True, **new_keys())
        (params,) = bootstraps(fake)
        assert params['credential'].startswith('keys.me-corp-')
        assert f"credential_daemon = {params['credential']}" in read(
            home, 'config'
        )

    def test_the_profile_then_gets_its_credentials_from_the_daemon(
        self, fake, home, daemon_env
    ):
        configure(fake, answer=True, **new_keys(region='us-west-2'))
        credentials = Session(profile='ci').get_credentials()
        assert credentials.method == 'credential-daemon'
        assert credentials.access_key != ACCESS_KEY

    @pytest.mark.fake_only
    def test_no_writes_the_files_and_saves_the_answer(
        self, fake, home, capsys
    ):
        configure(fake, answer=False, **new_keys(region='us-west-2'))
        assert read(home, 'credentials') == (
            '[ci]\n'
            f'aws_access_key_id = {ACCESS_KEY}\n'
            f'aws_secret_access_key = {SECRET_KEY}\n'
        )
        assert read(home, 'config') == (
            '[profile ci]\nregion = us-west-2\ncredential_storage = file\n'
        )
        assert bootstraps(fake) == []
        assert capsys.readouterr().out.endswith(
            "Saved credential_storage = file for 'ci'. The keys stay in "
            '~/.aws/credentials.\n'
        )

    @pytest.mark.fake_only
    def test_no_terminal_writes_the_files_without_asking(
        self, fake, home, capsys
    ):
        ask = configure(fake, tty=False, **new_keys())
        ask.assert_not_called()
        assert SECRET_KEY in read(home, 'credentials')
        assert 'credential_storage' not in read(home, 'config')
        assert fake.calls == []
        assert capsys.readouterr().err == ''

    @pytest.mark.fake_only
    def test_no_daemon_writes_the_files_without_asking(
        self, fake, home, capsys
    ):
        fake.stop()
        ask = configure(fake, **new_keys())
        ask.assert_not_called()
        assert SECRET_KEY in read(home, 'credentials')
        assert 'credential_storage' not in read(home, 'config')

    @pytest.mark.fake_only
    def test_ctrl_d_at_the_question_writes_nothing(self, fake, home):
        with pytest.raises(KeyboardInterrupt):
            configure(fake, answer=EOFError(), **new_keys())
        assert bootstraps(fake) == []
        assert_nothing_written(home)

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'values',
        [
            # Temporary keys.
            dict(
                aws_access_key_id='ASIAIOSFODNN7EXAMPLE',
                aws_secret_access_key=SECRET_KEY,
                aws_session_token='token',
            ),
            # A lone key ID or secret.
            dict(aws_access_key_id=ACCESS_KEY),
            dict(aws_secret_access_key=SECRET_KEY),
            # No keys.
            dict(region='us-west-2'),
        ],
    )
    def test_anything_but_a_long_term_pair_is_as_before(
        self, fake, home, values
    ):
        ask = configure(fake, **values)
        ask.assert_not_called()
        assert fake.calls == []
        assert 'credential_' not in read(home, 'config')

    def test_storage_from_the_environment_stores_without_a_terminal(
        self, fake, home
    ):
        ask = configure(
            fake,
            tty=False,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            **new_keys(),
        )
        ask.assert_not_called()
        assert fake.credential('keys.ci').kind == KIND_IAM_USER
        # The variable decides, so no answer is saved.
        assert read(home, 'config') == (
            '[profile ci]\ncredential_daemon = keys.ci\n'
        )
        assert read(home, 'credentials') == ''


class TestStoreFails:
    @pytest.mark.fake_only
    def test_a_refused_store_saves_nothing(self, fake, home):
        fake.fail_next(
            'credential/bootstrap', 'CONFIG_DRIFTED', 'config drifted'
        )
        with pytest.raises(ConfigurationError) as e:
            configure(fake, answer=True, **new_keys(region='us-west-2'))
        assert str(e.value) == f'config drifted (CONFIG_DRIFTED). {NOT_STORED}'
        assert fake.credential('keys.ci') is None
        assert_nothing_written(home)

    def test_a_daemon_that_stops_before_the_store_saves_nothing(
        self, fake, home
    ):
        error = CredentialDaemonNotRunningError(
            error_msg='Nothing answers at the socket.'
        )
        with mock.patch.object(
            CredentialDaemonClient, 'store_keys', side_effect=error
        ):
            with pytest.raises(ConfigurationError) as e:
                configure(fake, answer=True, **new_keys())
        assert 'Then try again.' in str(e.value)
        assert str(e.value).endswith(NOT_STORED)
        assert_nothing_written(home)

    @pytest.mark.fake_only
    def test_a_name_already_there_is_refused_before_the_store(
        self, fake, home
    ):
        fake.seed('keys.ci', kind=KIND_IAM_USER)
        with pytest.raises(ConfigurationError) as e:
            configure(fake, answer=True, **new_keys())
        assert str(e.value) == (
            "The credential daemon already has a credential named "
            "'keys.ci'. Use another profile name."
        )
        assert bootstraps(fake) == []
        assert_nothing_written(home)

    @pytest.mark.fake_only
    def test_a_name_stored_since_the_list_is_refused_the_same_way(
        self, fake, home
    ):
        fake.need_approval_next('credential/bootstrap', 'replace keys.ci')
        with pytest.raises(ConfigurationError) as e:
            configure(fake, answer=True, **new_keys())
        assert 'already has a credential named' in str(e.value)
        assert_nothing_written(home)

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'error, raised',
        [
            # Said as keys stored that the profile doesn't use.
            (OSError('disk full'), ConfigurationError),
            (KeyboardInterrupt(), KeyboardInterrupt),
        ],
    )
    def test_a_failed_config_write_leaves_the_stored_keys(
        self, fake, home, capsys, error, raised
    ):
        with fail_config_write(error):
            with pytest.raises(raised):
                configure(fake, answer=True, **new_keys())
        assert fake.credential('keys.ci') is not None
        methods = [m for m, _ in fake.calls]
        assert 'credential/remove' not in methods
        assert 'credential/clear' not in methods
        assert_nothing_written(home)
        assert capsys.readouterr().err == PREVIEW_LINE
        # Trying again with the same profile name, with another IAM user's
        # keys, replaces the keys the first run left once the credential
        # daemon's approval is given.
        fake.iam_user_principal = OTHER_IAM_USER
        with pytest.raises(ConfigurationError) as e:
            configure(fake, answer=True, **new_keys())
        assert str(e.value).endswith(
            'After you approve, run this command again with the same keys and '
            'region us-east-1.'
        )
        assert_nothing_written(home)
        fake.approve()
        configure(fake, answer=True, **new_keys())
        assert 'credential_daemon = keys.ci' in read(home, 'config')


def store_then_fail(error):
    """A store_keys that stores the keys, then fails with ``error``, as
    when the reply is lost or Ctrl-C comes after the keys were sent."""
    store_keys = CredentialDaemonClient.store_keys

    def store(client, *args, **kwargs):
        store_keys(client, *args, **kwargs)
        raise error

    return mock.patch.object(CredentialDaemonClient, 'store_keys', store)


@pytest.mark.fake_only
class TestStoreInterrupted:
    def assert_left_stored(self, fake, home):
        assert fake.credential('keys.ci') is not None
        assert 'credential/remove' not in [m for m, _ in fake.calls]
        assert_nothing_written(home)

    def test_ctrl_c_after_the_keys_were_sent_leaves_them(
        self, fake, home, capsys
    ):
        with store_then_fail(KeyboardInterrupt()):
            with pytest.raises(KeyboardInterrupt):
                configure(fake, answer=True, **new_keys())
        self.assert_left_stored(fake, home)
        assert capsys.readouterr().err == PREVIEW_LINE
        # Trying again with the same profile name names the way out.
        with pytest.raises(ConfigurationError) as e:
            configure(fake, answer=True, **new_keys())
        assert str(e.value) == (
            "The credential daemon already has a credential named "
            "'keys.ci'. Use another profile name."
        )

    def test_a_timeout_after_the_keys_were_sent_leaves_them(self, fake, home):
        error = CredentialDaemonTimeoutError(error_msg='No reply in 5s.')
        with store_then_fail(error):
            with pytest.raises(ConfigurationError) as e:
                configure(fake, answer=True, **new_keys())
        assert str(e.value).startswith('No reply in 5s. Start the ')
        assert str(e.value).endswith(NOT_STORED)
        self.assert_left_stored(fake, home)


@pytest.mark.fake_only
class TestExistingProfile:
    def test_keys_in_files_are_replaced_as_before_without_a_terminal(
        self, fake, home
    ):
        write(home, 'credentials', '[ci]\naws_access_key_id = AKIAOLD\n')
        ask = configure(fake, tty=False, **new_keys())
        ask.assert_not_called()
        assert fake.calls == []
        assert ACCESS_KEY in read(home, 'credentials')
        assert 'credential_' not in read(home, 'config')

    def test_a_profile_only_in_the_credentials_file_is_not_new(
        self, fake, home
    ):
        # credential_daemon there names the credential too, and the
        # profile exists, so the keys replace it, with no question.
        write(home, 'credentials', '[ci]\ncredential_daemon = keys.ci\n')
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        with pytest.raises(ConfigurationError) as e:
            configure(fake, **new_keys())
        assert 'run this command again with the same keys' in str(e.value)
        assert SECRET_KEY not in read(home, 'credentials')


class TestPreviewNotice:
    def test_said_once_before_the_storage_question(self, fake, home, capsys):
        ask = configure(fake, answer=True, **new_keys())
        assert ask.call_count == 1
        captured = capsys.readouterr()
        assert captured.err == PREVIEW_LINE
        assert PREVIEW_NOTICE not in captured.out

    def test_no_terminal_says_nothing(self, fake, home, capsys):
        ask = configure(fake, tty=False, **new_keys())
        assert not ask.called
        assert PREVIEW_NOTICE not in capsys.readouterr().err

    def test_the_env_var_says_nothing(self, fake, home, capsys):
        ask = configure(
            fake,
            environ={'AWS_CREDENTIAL_STORAGE': 'file'},
            **new_keys(),
        )
        assert not ask.called
        assert PREVIEW_NOTICE not in capsys.readouterr().err

    def test_a_role_profile_says_nothing(self, fake, home, capsys):
        write(
            home, 'config', '[profile ci]\nrole_arn = a\nsource_profile = b\n'
        )
        ask = configure(fake, **new_keys())
        assert not ask.called
        assert PREVIEW_NOTICE not in capsys.readouterr().err


@pytest.mark.fake_only
class TestSsoProfileWithoutRole:
    """aws configure on an SSO profile with no account and no role: the
    credential daemon can't serve its credentials, so credential_storage =
    daemon is refused as AWS_CREDENTIAL_STORAGE=daemon is, each named in
    the message, with nothing asked, sent or written; and an invalid value
    is refused as on any profile."""

    CONFIG = """
        [profile ci]
        sso_session = acme
        {setting}
        [sso-session acme]
        sso_start_url = https://acme.awsapps.com/start
        sso_region = us-east-1
        """

    def run(self, fake, home, setting, environ, tty):
        write(home, 'config', self.CONFIG.format(setting=setting))
        before = read(home, 'config')
        with pytest.raises(ConfigurationError) as e:
            configure(fake, tty=tty, environ=environ, **new_keys())
        assert fake.calls == []
        assert read(home, 'config') == before
        assert read(home, 'credentials') == ''
        return str(e.value)

    @pytest.mark.parametrize('tty', [True, False])
    def test_the_setting_is_refused_as_the_variable_is(self, fake, home, tty):
        saved = self.run(fake, home, 'credential_storage = daemon', {}, tty)
        from_env = self.run(
            fake, home, '', {'AWS_CREDENTIAL_STORAGE': 'daemon'}, tty
        )
        for message in (saved, from_env):
            assert message.startswith(
                "Profile 'ci' has sso_session without an account or role"
            )
        assert "The profile's credential_storage = daemon" in saved
        assert 'AWS_CREDENTIAL_STORAGE=daemon' in from_env

    def test_an_invalid_setting_is_refused(self, fake, home):
        message = self.run(fake, home, 'credential_storage = bogus', {}, True)
        assert message.startswith('Invalid value "bogus"')

    def test_the_keys_go_to_files_with_nothing_set(self, fake, home):
        write(home, 'config', self.CONFIG.format(setting=''))
        ask = configure(fake, tty=False, **new_keys())
        ask.assert_not_called()
        assert bootstraps(fake) == []
        assert SECRET_KEY in read(home, 'credentials')


def provider(fake):
    """The provider params of the one ``credential/bootstrap`` call."""
    (params,) = bootstraps(fake)
    return params['provider']


class TestMFADevice:
    """A new profile's keys are stored with the mfa_serial its config
    already has, and serve only MFA sessions."""

    @pytest.mark.fake_only
    def test_keys_are_stored_with_the_profiles_mfa_serial(
        self, fake, home, capsys
    ):
        write(home, 'config', f'[profile ci]\nmfa_serial = {DEVICE}\n')
        ask = configure(fake, answer=True, **new_keys(region='us-west-2'))
        assert ask.call_args[0][0] == (
            'Store these keys in the credential daemon instead of '
            '~/.aws/credentials?\n'
            'Programs will get temporary credentials instead of these keys, '
            'so IAM calls without MFA fail and presigned URLs expire with '
            'the temporary credentials.\n'
            'This profile has an MFA device (mfa_serial), so programs using '
            'it get no credentials until you run \'aws configure mfa-login\', '
            'and again after each MFA session ends.\n'
            'Older AWS SDKs can\'t use this profile: they don\'t read the '
            'credential daemon. For a workaround, see '
            + OLDER_SDKS_URL
            + ' [Y/n] '
        )
        assert provider(fake)['mfa_serial'] == DEVICE
        assert fake.credential('keys.ci').mfa_serial == DEVICE
        # mfa_serial stays as the customer wrote it.
        assert read(home, 'config') == (
            '[profile ci]\n'
            f'mfa_serial = {DEVICE}\n'
            'region = us-west-2\n'
            'credential_storage = daemon\n'
            'credential_daemon = keys.ci\n'
        )
        assert read(home, 'credentials') == ''
        assert capsys.readouterr().out.endswith(
            'Stored in the credential daemon with MFA device '
            f'{DEVICE}.\n'
            'To start an MFA session: aws configure mfa-login --profile ci\n'
        )

    @pytest.mark.fake_only
    def test_without_mfa_serial_the_keys_get_no_device(
        self, fake, home, capsys
    ):
        configure(fake, answer=True, **new_keys(region='us-west-2'))
        assert 'mfa_serial' not in provider(fake)
        assert fake.credential('keys.ci').mfa_serial is None
        assert 'MFA device' not in capsys.readouterr().out

    @pytest.mark.fake_only
    def test_settings_next_to_mfa_serial_keep_the_profile_new(
        self, fake, home
    ):
        write(
            home,
            'config',
            f"""\
            [profile ci]
            mfa_serial = {DEVICE}
            region = eu-west-1
            output = json
            cli_pager =
            """,
        )
        configure(fake, answer=True, **new_keys())
        assert provider(fake)['mfa_serial'] == DEVICE
        assert provider(fake)['region'] == 'eu-west-1'

    @pytest.mark.fake_only
    def test_the_default_profile_reads_its_mfa_serial(self, fake, home):
        write(home, 'config', f'[default]\nmfa_serial = {DEVICE}\n')
        configure(fake, profile=None, answer=True, **new_keys())
        assert fake.credential('keys.default').mfa_serial == DEVICE
        assert read(home, 'config') == (
            f'[default]\nmfa_serial = {DEVICE}\n'
            'credential_storage = daemon\n'
            'credential_daemon = keys.default\n'
        )

    @pytest.mark.fake_only
    def test_a_quoted_profile_name_reads_its_mfa_serial(self, fake, home):
        # aws configure writes a name with a space as [profile 'my dev'],
        # so that section gets credential_daemon and keeps mfa_serial.
        write(home, 'config', f"[profile 'my dev']\nmfa_serial = {DEVICE}\n")
        configure(fake, profile='my dev', answer=True, **new_keys())
        name = tagged_credential_name(KEYS_TAG, 'my dev')
        assert fake.credential(name).mfa_serial == DEVICE
        assert read(home, 'config') == (
            f"[profile 'my dev']\nmfa_serial = {DEVICE}\n"
            'credential_storage = daemon\n'
            f'credential_daemon = {name}\n'
        )

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'header,profile',
        [
            ('profile default', None),
            ('profile  ci', 'ci'),
            ('profiles ci', 'ci'),
            ('profile "my dev"', 'my dev'),
        ],
    )
    def test_a_section_aws_configure_would_not_edit_keeps_files(
        self, fake, home, header, profile
    ):
        # The session reads each of these as the profile's section, but
        # aws configure writes to [default], [profile ci] or
        # [profile 'my dev'], so a store would add that section after it
        # with credential_daemon, and the session, reading only the last,
        # would lose mfa_serial. Files, as before.
        config = f'[{header}]\nmfa_serial = {DEVICE}\n'
        write(home, 'config', config)
        ask = configure(fake, profile=profile, answer=True, **new_keys())
        ask.assert_not_called()
        assert fake.calls == []
        assert SECRET_KEY in read(home, 'credentials')
        assert 'credential_daemon' not in read(home, 'config')

    @pytest.mark.fake_only
    def test_an_invalid_storage_variable_is_refused(self, fake, home):
        # The profile is new, so the variable decides, as for a profile in
        # neither file.
        config = f'[profile ci]\nmfa_serial = {DEVICE}\n'
        write(home, 'config', config)
        with pytest.raises(ConfigurationError) as e:
            configure(
                fake, environ={'AWS_CREDENTIAL_STORAGE': 'bogus'}, **new_keys()
            )
        assert 'bogus' in str(e.value)
        assert fake.calls == []
        assert_nothing_written(home, config)

    def test_a_taken_name_says_to_set_mfa_serial_on_the_other_profile(
        self, fake, home
    ):
        config = f'[profile ci]\nmfa_serial = {DEVICE}\n'
        write(home, 'config', config)
        fake.seed('keys.ci', kind=KIND_IAM_USER)
        with pytest.raises(ConfigurationError) as e:
            configure(fake, answer=True, **new_keys())
        assert str(e.value) == (
            "The credential daemon already has a credential named "
            "'keys.ci'. Use another profile name. Set "
            'mfa_serial on it first.'
        )
        assert_nothing_written(home, config)

    def test_the_session_starts_with_mfa_login(
        self, fake, home, daemon_env, capsys
    ):
        write(home, 'config', f'[profile ci]\nmfa_serial = {DEVICE}\n')
        configure(fake, answer=True, **new_keys(region='us-west-2'))
        # No credentials until an MFA session starts.
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            cli_session(profile='ci').get_credentials()
        assert str(e.value).startswith(
            "The MFA session for profile 'ci' has ended or hasn't started. "
            'Run aws configure mfa-login --profile ci to start one.'
        )
        capsys.readouterr()
        with mock.patch(
            'awscli.customizations.configure.mfalogin.compat_input',
            return_value='123456',
        ):
            rc = create_clidriver().main(
                ['configure', 'mfa-login', '--profile', 'ci']
            )
        assert rc == 0
        assert capsys.readouterr().out.startswith(
            "MFA session started for profile 'ci' in the credential daemon."
        )
        credentials = cli_session(profile='ci').get_credentials()
        assert credentials.method == 'credential-daemon'
        assert credentials.access_key != ACCESS_KEY

    @pytest.mark.fake_only
    def test_no_terminal_with_the_variable_stores_the_device(self, fake, home):
        write(home, 'config', f'[profile ci]\nmfa_serial = {DEVICE}\n')
        ask = configure(
            fake,
            tty=False,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            **new_keys(),
        )
        ask.assert_not_called()
        assert provider(fake)['mfa_serial'] == DEVICE
        assert read(home, 'config') == (
            f'[profile ci]\nmfa_serial = {DEVICE}\n'
            'credential_daemon = keys.ci\n'
        )

    @pytest.mark.fake_only
    def test_no_keeps_the_keys_and_mfa_serial_in_files(
        self, fake, home, capsys
    ):
        write(home, 'config', f'[profile ci]\nmfa_serial = {DEVICE}\n')
        configure(fake, answer=False, **new_keys())
        assert bootstraps(fake) == []
        assert SECRET_KEY in read(home, 'credentials')
        assert read(home, 'config') == (
            f'[profile ci]\nmfa_serial = {DEVICE}\n'
            'credential_storage = file\n'
        )
        assert 'MFA device' not in capsys.readouterr().out

    @pytest.mark.fake_only
    def test_no_terminal_writes_the_files_without_asking(self, fake, home):
        write(home, 'config', f'[profile ci]\nmfa_serial = {DEVICE}\n')
        ask = configure(fake, tty=False, **new_keys())
        ask.assert_not_called()
        assert fake.calls == []
        assert SECRET_KEY in read(home, 'credentials')
        assert read(home, 'config') == (
            f'[profile ci]\nmfa_serial = {DEVICE}\n'
        )

    @pytest.mark.fake_only
    def test_a_refused_store_saves_nothing(self, fake, home):
        config = f'[profile ci]\nmfa_serial = {DEVICE}\n'
        write(home, 'config', config)
        fake.fail_next(
            'credential/bootstrap', 'CONFIG_DRIFTED', 'config drifted'
        )
        with pytest.raises(ConfigurationError):
            configure(fake, answer=True, **new_keys())
        assert fake.credential('keys.ci') is None
        assert_nothing_written(home, config)

    @pytest.mark.fake_only
    def test_control_characters_in_the_device_are_not_printed(
        self, fake, home, capsys
    ):
        device = 'arn:aws:iam::111122223333:mfa/ci\x1b[2J'
        (home / 'config').write_text(f'[profile ci]\nmfa_serial = {device}\n')
        configure(fake, answer=True, **new_keys())
        # Sent as written; the credential daemon and STS check it.
        assert provider(fake)['mfa_serial'] == device
        out = capsys.readouterr().out
        assert '\x1b' not in out
        assert f'with MFA device {DEVICE}[2J.\n' in out


@pytest.mark.fake_only
class TestMFADeviceExistingProfile:
    """Profiles that get their credentials another way, or have two
    config sections, keep today's behavior: the
    keys go to ~/.aws/credentials, and mfa_serial isn't sent anywhere.
    Existing profiles with keys in files are in
    test_configure_existing_profile.py."""

    @pytest.mark.parametrize(
        'config, credentials',
        [
            # A role profile with MFA.
            (
                f"""\
                [profile ci]
                mfa_serial = {DEVICE}
                role_arn = arn:aws:iam::111122223333:role/admin
                source_profile = base
                """,
                '',
            ),
            # Two sections for the default profile: the session reads the
            # last one only.
            (
                f"""\
                [default]
                region = us-west-2
                [profile default]
                mfa_serial = {DEVICE}
                """,
                '',
            ),
        ],
    )
    @pytest.mark.parametrize(
        'environ',
        [
            {},
            {'AWS_CREDENTIAL_STORAGE': 'daemon'},
            # Not read for these profiles.
            {'AWS_CREDENTIAL_STORAGE': 'bogus'},
        ],
    )
    def test_keys_go_to_files_as_before(
        self, fake, home, config, credentials, environ
    ):
        write(home, 'config', config)
        write(home, 'credentials', credentials)
        profile = 'default' if '[default]' in config else 'ci'
        ask = configure(fake, profile=profile, environ=environ, **new_keys())
        ask.assert_not_called()
        assert fake.calls == []
        assert SECRET_KEY in read(home, 'credentials')
        # Nothing typed goes to the config file; aws configure adds the
        # section header when there was none, as before.
        assert read(home, 'config') == (
            textwrap.dedent(config) or f'[profile {profile}]\n'
        )
