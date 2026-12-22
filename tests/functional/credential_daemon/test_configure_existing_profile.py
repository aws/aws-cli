# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import socket
import sys
import textwrap
from argparse import Namespace
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.session import Session

from awscli.customizations.configure.configure import ConfigureCommand
from awscli.customizations.configure.credential_daemon_keys import (
    TypedKeys,
)
from awscli.customizations.configure.set import ConfigureSetCommand
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.messages import PREVIEW_NOTICE
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.lines import (
    OLDER_SDKS_URL,
)
from awscli.errorhandler import construct_cli_error_handlers_chain
from tests import StubbedSession, mock
from tests.functional.credential_daemon.keys_helpers import assert_keys_stored
from tests.utils.credential_daemon import (
    DEFAULT_IAM_USER_PRINCIPAL,
    KIND_IAM_USER,
)
from tests.utils.credential_daemon.skips import (
    skip_if_header_ends_at_first_bracket,
    skip_if_root,
)
from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT

NEW_ID = 'AKIAIOSFODNN7EXAMPLE'
NEW_SECRET = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
OLD_PAIR = 'aws_access_key_id = AKIAOLD\naws_secret_access_key = oldsecret\n'
DEVICE = 'arn:aws:iam::111122223333:mfa/dev'
GLOBALS = Namespace(region=None, endpoint_url=None, verify_ssl=None)
PREVIEW_LINE = f'{PREVIEW_NOTICE}\n'
QUESTION_START = (
    'Store these keys in the credential daemon instead of '
    '~/.aws/credentials?\n'
    'Programs will get temporary credentials instead of these keys, so IAM '
    'calls without MFA fail and presigned URLs expire with the temporary '
    'credentials.\n'
)
QUESTION_END = (
    "Older AWS SDKs can't use this profile: they don't read the credential "
    f'daemon. For a workaround, see {OLDER_SDKS_URL} [Y/n] '
)
REMOVAL_LINE = (
    'The keys for this profile in ~/.aws/credentials [dev] will be removed.\n'
)
STORED = 'Stored in the credential daemon.\n'
REMOVED = (
    "Removed the old keys for profile 'dev' from ~/.aws/credentials [dev].\n"
)
NOT_STORED = (
    "The keys for profile 'dev' may not have been stored in the credential "
    'daemon, and nothing was saved to ~/.aws.'
)
INVALID_DAEMN = (
    'Invalid value "daemn" for credential_storage in profile "dev". Use '
    '"daemon" or "file".'
)
DAEMON_SETTING = 'credential_daemon = keys.dev\n'
SSO_WITHOUT_ROLE = (
    "Profile 'dev' has sso_session without an account or role, so the "
    "credential daemon can't serve its credentials."
)
SSO_WITHOUT_ROLE_ENV = (
    f"{SSO_WITHOUT_ROLE} AWS_CREDENTIAL_STORAGE=daemon can't be used for "
    'it, so nothing was changed. To store them in files, run the command '
    'again with AWS_CREDENTIAL_STORAGE=file.'
)
SSO_WITHOUT_ROLE_SAVED = (
    f"{SSO_WITHOUT_ROLE} The profile's credential_storage = daemon can't be "
    'used, so nothing was changed. To store them in files, run aws '
    'configure set credential_storage file --profile dev to change the '
    'setting, or run the command again with AWS_CREDENTIAL_STORAGE=file.'
)


@pytest.fixture(autouse=True)
def no_metadata(monkeypatch):
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')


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


def new_pair(**extra):
    return dict(
        aws_access_key_id=NEW_ID, aws_secret_access_key=NEW_SECRET, **extra
    )


@dataclass
class Run:
    rc: int
    out: str
    err: str
    question: str


def configure(
    fake,
    capsys,
    profile='dev',
    tty=True,
    answer=None,
    environ=None,
    writer=None,
    **values,
):
    """aws configure against the fake, with the CLI's error handling: the
    exit code, stdout, stderr, and the storage question (None if not
    asked). ``writer`` is the ``ConfigFileWriter`` that removes the old
    keys."""
    capsys.readouterr()
    session = Session(profile=profile)
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
    )
    if callable(answer):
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
        keys=TypedKeys(session, storage=storage, client=client, writer=writer),
    )
    with mock.patch(
        'awscli.customizations.configure.configure.maybe_prompt_agent_toolkit'
    ):
        try:
            rc = command([], GLOBALS)
        except Exception as e:
            rc = construct_cli_error_handlers_chain(session).handle_exception(
                e, stdout=sys.stdout, stderr=sys.stderr
            )
    out = capsys.readouterr()
    question = ask.call_args[0][0] if ask.called else None
    return Run(rc, out.out, out.err, question)


class ReadOnlyWriter(ConfigFileWriter):
    """A writer whose every write fails, as for a read-only file."""

    def update_config(self, new_values, config_filename, **kwargs):
        raise PermissionError(13, 'Permission denied')

    def remove_options(self, names, section_name, config_filename, **kwargs):
        raise PermissionError(13, 'Permission denied')


class NoEditWriter(ConfigFileWriter):
    """A writer whose edits change nothing, so its last check finds the
    names still there."""

    def _update_section_contents(self, contents, section_name, new_values):
        pass


def error(message):
    """``message`` as the CLI prints a configuration error."""
    return f'\naws: [ERROR]: An error occurred (Configuration): {message}\n'


def bootstraps(fake):
    return [p for m, p in fake.calls if m == 'credential/bootstrap']


def assert_stored(fake, device=None):
    credential = fake.credential('keys.dev')
    assert credential.kind == KIND_IAM_USER
    assert credential.secrets['access_key_id'] == NEW_ID
    assert credential.secrets['secret_access_key'] == NEW_SECRET
    assert credential.tags == CLI_TAGS
    assert credential.mfa_serial == device


class TestKeysInFiles:
    """An existing profile with its keys in ~/.aws/credentials."""

    def given(self, home):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(home, 'config', '[profile dev]\nregion = us-west-2\n')

    @pytest.mark.fake_only
    def test_yes_stores_the_keys_and_removes_the_old_ones(
        self, fake, home, capsys
    ):
        self.given(home)
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.question == QUESTION_START + REMOVAL_LINE + QUESTION_END
        assert run.rc == 0
        assert run.out == STORED + REMOVED
        assert run.err == PREVIEW_LINE
        assert_stored(fake)
        assert read(home, 'config') == (
            '[profile dev]\nregion = us-west-2\n'
            'credential_storage = daemon\n' + DAEMON_SETTING
        )
        assert read(home, 'credentials') == ''

    @pytest.mark.fake_only
    def test_the_profiles_region_goes_with_the_keys_over_aws_region(
        self, fake, home, capsys, monkeypatch
    ):
        # Enter at the region prompt, which showed [us-east-1]: the keys
        # are stored with the profile's region, as aws configure import
        # stores them, not with AWS_REGION from the shell.
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(home, 'config', '[profile dev]\nregion = us-east-1\n')
        monkeypatch.setenv('AWS_REGION', 'us-west-2')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 0
        (params,) = bootstraps(fake)
        assert params['provider']['region'] == 'us-east-1'

    @pytest.mark.fake_only
    def test_a_typed_region_goes_with_the_keys(
        self, fake, home, capsys, monkeypatch
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(home, 'config', '[profile dev]\nregion = us-east-1\n')
        monkeypatch.setenv('AWS_REGION', 'us-west-2')
        run = configure(
            fake, capsys, answer=True, **new_pair(region='eu-west-1')
        )
        assert run.rc == 0
        (params,) = bootstraps(fake)
        assert params['provider']['region'] == 'eu-west-1'

    def test_the_profile_then_gets_its_credentials_from_the_daemon(
        self, fake, home, capsys, daemon_env
    ):
        self.given(home)
        configure(fake, capsys, answer=True, **new_pair())
        credentials = Session(profile='dev').get_credentials()
        assert credentials.method == 'credential-daemon'

    @pytest.mark.fake_only
    def test_no_writes_the_new_keys_to_the_files(self, fake, home, capsys):
        self.given(home)
        run = configure(fake, capsys, answer=False, **new_pair())
        assert run.question == QUESTION_START + REMOVAL_LINE + QUESTION_END
        assert run.rc == 0
        assert run.out == (
            "Saved credential_storage = file for 'dev'. The keys stay in "
            '~/.aws/credentials.\n'
        )
        assert run.err == PREVIEW_LINE
        assert bootstraps(fake) == []
        assert read(home, 'credentials') == (
            f'[dev]\naws_access_key_id = {NEW_ID}\n'
            f'aws_secret_access_key = {NEW_SECRET}\n'
        )
        assert read(home, 'config') == (
            '[profile dev]\nregion = us-west-2\ncredential_storage = file\n'
        )

    def test_other_settings_in_the_section_stay(self, fake, home, capsys):
        write(
            home,
            'credentials',
            f'[other]\n{OLD_PAIR}[dev]\n{OLD_PAIR}region = eu-west-1\n',
        )
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 0
        assert read(home, 'credentials') == (
            f'[other]\n{OLD_PAIR}[dev]\nregion = eu-west-1\n'
        )

    def test_an_old_session_token_goes_with_the_old_keys(
        self, fake, home, capsys
    ):
        write(
            home,
            'credentials',
            f'[dev]\n{OLD_PAIR}aws_session_token = oldtoken\n',
        )
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 0
        assert run.out == STORED + REMOVED
        assert read(home, 'credentials') == ''

    def test_keys_in_the_config_file_are_removed_there(
        self, fake, home, capsys
    ):
        write(home, 'config', f'[profile dev]\n{OLD_PAIR}')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.question == (
            QUESTION_START
            + 'The keys for this profile in ~/.aws/config [profile dev] '
            'will be removed.\n' + QUESTION_END
        )
        assert run.rc == 0
        assert run.out == STORED + (
            "Removed the old keys for profile 'dev' from ~/.aws/config "
            '[profile dev].\n'
        )
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = daemon\n' + DAEMON_SETTING
        )
        assert read(home, 'credentials') == ''

    def test_the_default_profile(self, fake, home, capsys):
        write(home, 'credentials', f'[default]\n{OLD_PAIR}')
        run = configure(fake, capsys, profile=None, answer=True, **new_pair())
        assert run.rc == 0
        assert run.out == STORED + (
            "Removed the old keys for profile 'default' from "
            '~/.aws/credentials [default].\n'
        )
        assert read(home, 'config') == (
            '[default]\ncredential_storage = daemon\n'
            'credential_daemon = keys.default\n'
        )
        assert read(home, 'credentials') == ''

    def test_a_profile_with_only_settings_is_asked(self, fake, home, capsys):
        # No keys anywhere: nothing to remove, so no removal line.
        write(home, 'config', '[profile dev]\nregion = us-west-2\n')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.question == QUESTION_START + QUESTION_END
        assert run.out == STORED
        assert read(home, 'config') == (
            '[profile dev]\nregion = us-west-2\n'
            'credential_storage = daemon\n' + DAEMON_SETTING
        )

    @pytest.mark.fake_only
    def test_no_terminal_writes_the_files_as_before(self, fake, home, capsys):
        self.given(home)
        run = configure(fake, capsys, tty=False, **new_pair())
        assert run.question is None
        assert run.rc == 0
        assert (run.out, run.err) == ('', '')
        assert fake.calls == []
        assert NEW_SECRET in read(home, 'credentials')
        assert read(home, 'config') == '[profile dev]\nregion = us-west-2\n'


class TestSavedDaemon:
    """credential_storage = daemon and no credential_daemon: the typed keys
    are stored with no question."""

    def given(self, home, config=''):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(
            home,
            'config',
            f'[profile dev]\ncredential_storage = daemon\n{config}',
        )

    @pytest.mark.fake_only
    @pytest.mark.parametrize('tty', [True, False])
    def test_stores_without_asking(self, fake, home, capsys, tty):
        self.given(home)
        run = configure(fake, capsys, tty=tty, **new_pair())
        assert run.question is None
        assert run.rc == 0
        assert run.out == STORED + REMOVED
        assert run.err == ''
        assert_stored(fake)
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = daemon\n' + DAEMON_SETTING
        )
        assert read(home, 'credentials') == ''

    def test_the_environment_variable_stores_without_asking(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        run = configure(
            fake,
            capsys,
            tty=False,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            **new_pair(),
        )
        assert run.rc == 0
        assert run.out == STORED + REMOVED
        assert read(home, 'config') == '[profile dev]\n' + DAEMON_SETTING
        assert read(home, 'credentials') == ''

    def test_a_new_secret_is_stored_with_the_current_key_id(
        self, fake, home, capsys
    ):
        # The ID prompt kept, so only the secret was typed: it's paired
        # with the ID the profile uses now, as the files would be.
        self.given(home)
        run = configure(fake, capsys, aws_secret_access_key=NEW_SECRET)
        assert run.question is None
        assert run.rc == 0
        assert run.out == STORED + REMOVED
        assert run.err == ''
        assert_keys_stored(fake, ('AKIAOLD', NEW_SECRET))
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = daemon\n' + DAEMON_SETTING
        )
        assert read(home, 'credentials') == ''

    def test_a_new_secret_for_a_key_id_in_the_config_file(
        self, fake, home, capsys
    ):
        write(
            home,
            'config',
            f'[profile dev]\ncredential_storage = daemon\n{OLD_PAIR}',
        )
        run = configure(fake, capsys, aws_secret_access_key=NEW_SECRET)
        assert run.rc == 0
        assert run.out == STORED + (
            "Removed the old keys for profile 'dev' from ~/.aws/config "
            '[profile dev].\n'
        )
        assert_keys_stored(fake, ('AKIAOLD', NEW_SECRET))
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = daemon\n' + DAEMON_SETTING
        )

    def test_a_new_secret_with_the_environment_variable(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        run = configure(
            fake,
            capsys,
            tty=False,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            aws_secret_access_key=NEW_SECRET,
        )
        assert run.rc == 0
        assert run.out == STORED + REMOVED
        assert read(home, 'credentials') == ''
        assert_keys_stored(fake, ('AKIAOLD', NEW_SECRET))

    @pytest.mark.fake_only
    def test_a_new_secret_is_stored_with_the_device(self, fake, home, capsys):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}mfa_serial = {DEVICE}\n')
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        run = configure(fake, capsys, aws_secret_access_key=NEW_SECRET)
        assert run.rc == 0
        assert (
            run.out
            == (
                f'Stored in the credential daemon with MFA device {DEVICE}.\n'
                'To start an MFA session: aws configure mfa-login --profile dev\n'
            )
            + REMOVED
        )
        assert run.err == ''
        assert fake.credential('keys.dev').mfa_serial == DEVICE
        assert read(home, 'credentials') == f'[dev]\nmfa_serial = {DEVICE}\n'

    @pytest.mark.fake_only
    def test_a_new_secret_with_file_storage_goes_to_the_files(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(home, 'config', '[profile dev]\ncredential_storage = file\n')
        run = configure(fake, capsys, aws_secret_access_key=NEW_SECRET)
        assert run.rc == 0
        assert (run.out, run.err) == ('', '')
        assert fake.calls == []
        assert read(home, 'credentials') == (
            '[dev]\naws_access_key_id = AKIAOLD\n'
            f'aws_secret_access_key = {NEW_SECRET}\n'
        )

    @pytest.mark.fake_only
    def test_a_new_secret_for_a_temporary_key_id_stays_in_files(
        self, fake, home, capsys
    ):
        write(
            home,
            'credentials',
            '[dev]\naws_access_key_id = ASIAOLD\n'
            'aws_secret_access_key = oldsecret\naws_session_token = token\n',
        )
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        run = configure(fake, capsys, aws_secret_access_key=NEW_SECRET)
        assert run.rc == 0
        assert run.err == (
            "Note: The credential daemon doesn't store temporary keys, so "
            "they're in ~/.aws/credentials.\n"
        )
        assert fake.calls == []
        assert read(home, 'credentials') == (
            '[dev]\naws_access_key_id = ASIAOLD\n'
            f'aws_secret_access_key = {NEW_SECRET}\n'
            'aws_session_token = token\n'
        )

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'token_name', ['aws_session_token', 'aws_security_token']
    )
    def test_a_new_secret_next_to_a_session_token_stays_in_files(
        self, fake, home, capsys, token_name
    ):
        # botocore reads either name as the session token, so the keys
        # are temporary even with a long-term key ID.
        old = f'[dev]\n{OLD_PAIR}{token_name} = token\n'
        write(home, 'credentials', old)
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        run = configure(fake, capsys, aws_secret_access_key=NEW_SECRET)
        assert run.rc == 0
        assert run.err == (
            "Note: The credential daemon doesn't store temporary keys, so "
            "they're in ~/.aws/credentials.\n"
        )
        assert fake.calls == []
        assert read(home, 'credentials') == old.replace(
            'oldsecret', NEW_SECRET
        )

    @pytest.mark.parametrize(
        'token_name', ['aws_session_token', 'aws_security_token']
    )
    def test_a_token_in_the_config_file_doesnt_make_the_pair_temporary(
        self, fake, home, capsys, token_name
    ):
        # botocore reads the token only from the section the pair is in,
        # here ~/.aws/credentials [dev], so the stale token in
        # [profile dev] isn't part of the keys.
        self.given(home, config=f'{token_name} = stale\n')
        run = configure(fake, capsys, aws_secret_access_key=NEW_SECRET)
        assert run.rc == 0
        assert run.out == STORED + REMOVED, run.err
        assert run.err == (
            f'Note: ~/.aws/config [profile dev] still has {token_name}, '
            "which the CLI doesn't use. Remove it if nothing else uses it.\n"
        )
        assert_keys_stored(fake, ('AKIAOLD', NEW_SECRET))
        assert read(home, 'credentials') == ''

    @pytest.mark.parametrize(
        'token_name', ['aws_session_token', 'aws_security_token']
    )
    def test_a_token_in_the_credentials_file_doesnt_make_the_pair_temporary(
        self, fake, home, capsys, token_name
    ):
        # ~/.aws/credentials [dev] has no key ID, so botocore uses the pair
        # in [profile dev] and doesn't read the token there.
        write(home, 'credentials', f'[dev]\n{token_name} = stale\n')
        write(
            home,
            'config',
            f'[profile dev]\ncredential_storage = daemon\n{OLD_PAIR}',
        )
        run = configure(fake, capsys, aws_secret_access_key=NEW_SECRET)
        assert run.rc == 0
        assert run.out == STORED + (
            "Removed the old keys for profile 'dev' from ~/.aws/config "
            '[profile dev].\n'
        ), run.err
        assert run.err == (
            f'Note: ~/.aws/credentials [dev] still has {token_name}, '
            "which the CLI doesn't use. Remove it if nothing else uses it.\n"
        )
        assert_keys_stored(fake, ('AKIAOLD', NEW_SECRET))
        assert read(home, 'credentials') == f'[dev]\n{token_name} = stale\n'

    @pytest.mark.fake_only
    def test_a_new_secret_with_no_current_key_id_is_refused(
        self, fake, home, capsys
    ):
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        before = (read(home, 'config'), read(home, 'credentials'))
        run = configure(fake, capsys, aws_secret_access_key=NEW_SECRET)
        assert run.rc == 253
        assert run.out == ''
        assert run.err == error(
            "To store keys for profile 'dev' in the credential daemon, "
            'enter both the access key ID and the secret access key.'
        )
        assert fake.calls == []
        assert (read(home, 'config'), read(home, 'credentials')) == before

    @pytest.mark.fake_only
    def test_only_a_new_key_id_is_refused(self, fake, home, capsys):
        self.given(home)
        before = (read(home, 'config'), read(home, 'credentials'))
        run = configure(fake, capsys, aws_access_key_id=NEW_ID)
        assert run.rc == 253
        assert run.out == ''
        assert run.err == error(
            "To store keys for profile 'dev' in the credential daemon, "
            'enter both the access key ID and the secret access key.'
        )
        assert fake.calls == []
        assert (read(home, 'config'), read(home, 'credentials')) == before

    @pytest.mark.fake_only
    def test_temporary_keys_stay_in_files_with_a_note(
        self, fake, home, capsys
    ):
        self.given(home)
        run = configure(
            fake,
            capsys,
            aws_access_key_id='ASIAIOSFODNN7EXAMPLE',
            aws_secret_access_key=NEW_SECRET,
            aws_session_token='token',
        )
        assert run.rc == 0
        assert run.out == ''
        assert run.err == (
            "Note: The credential daemon doesn't store temporary keys, so "
            "they're in ~/.aws/credentials.\n"
        )
        assert fake.calls == []
        assert read(home, 'credentials') == (
            '[dev]\naws_access_key_id = ASIAIOSFODNN7EXAMPLE\n'
            f'aws_secret_access_key = {NEW_SECRET}\n'
            'aws_session_token = token\n'
        )

    @pytest.mark.fake_only
    def test_daemon_down_is_todays_text_and_writes_nothing(
        self, fake, home, capsys
    ):
        self.given(home)
        before = (read(home, 'config'), read(home, 'credentials'))
        fake.stop()
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert run.err.startswith(
            error("The credential daemon isn't running")[:-1]
        )
        assert run.err.endswith(f'{NOT_STORED}\n')
        assert (read(home, 'config'), read(home, 'credentials')) == before

    @pytest.mark.fake_only
    def test_a_refused_store_writes_nothing(self, fake, home, capsys):
        self.given(home)
        before = (read(home, 'config'), read(home, 'credentials'))
        fake.fail_next(
            'credential/bootstrap', 'CONFIG_DRIFTED', 'config drifted'
        )
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert run.err == error(
            f'config drifted (CONFIG_DRIFTED). {NOT_STORED}'
        )
        assert (read(home, 'config'), read(home, 'credentials')) == before


class TestInterrupted:
    @pytest.mark.fake_only
    def test_a_store_that_fails_after_the_question_changes_no_file(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(home, 'config', '[profile dev]\nregion = us-west-2\n')
        before = (read(home, 'config'), read(home, 'credentials'))
        fake.fail_next(
            'credential/bootstrap', 'CONFIG_DRIFTED', 'config drifted'
        )
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.question == QUESTION_START + REMOVAL_LINE + QUESTION_END
        assert run.rc == 253
        assert (read(home, 'config'), read(home, 'credentials')) == before

    def test_ctrl_c_during_the_store_changes_no_file(self, fake, home, capsys):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        before = read(home, 'credentials')
        with mock.patch.object(
            CredentialDaemonClient,
            'store_keys',
            side_effect=KeyboardInterrupt(),
        ):
            with pytest.raises(KeyboardInterrupt):
                configure(fake, capsys, answer=True, **new_pair())
        assert read(home, 'credentials') == before
        assert read(home, 'config') == ''

    @pytest.mark.fake_only
    def test_a_failed_removal_says_what_is_left_and_exits_1(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        run = configure(
            fake, capsys, answer=True, writer=ReadOnlyWriter(), **new_pair()
        )
        assert run.rc == 1
        assert run.out == STORED
        assert run.err == PREVIEW_LINE + (
            "The old keys in ~/.aws/credentials [dev] couldn't be removed: "
            "~/.aws/credentials couldn't be written (Permission denied). "
            'Remove them from that section yourself.\n'
        )
        assert_stored(fake)
        assert DAEMON_SETTING in read(home, 'config')
        assert read(home, 'credentials') == f'[dev]\n{OLD_PAIR}'

    @pytest.mark.fake_only
    @skip_if_root('root writes read-only files')
    def test_a_failed_daemon_setting_write_says_the_keys_are_stored(
        self, fake, home, capsys
    ):
        config = '[profile dev]\ncredential_storage = daemon\n'
        write(home, 'config', config)
        (home / 'config').chmod(0o400)
        try:
            run = configure(fake, capsys, **new_pair())
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 253
        assert run.out == ''
        assert run.err == error(
            "The keys for profile 'dev' are in the credential daemon, but "
            "the profile doesn't use them: its credential_daemon setting "
            "couldn't be saved. "
            f"[Errno 13] Permission denied: '{home / 'config'}'. Fix that, "
            'then run this command again.'
        )
        assert_stored(fake)
        assert read(home, 'config') == config

    @skip_if_root('root writes read-only files')
    def test_a_failed_config_write_after_a_replace_is_as_before(
        self, fake, home, capsys
    ):
        # The profile already names the keys, so the error is the
        # write's own.
        fake.seed(
            'keys.dev',
            kind=KIND_IAM_USER,
            tags=CLI_TAGS,
            principal=DEFAULT_IAM_USER_PRINCIPAL,
        )
        # The seed's region, so the replace keeps its settings on both
        # targets.
        write(
            home,
            'config',
            '[profile dev]\nregion = us-west-2\n' + DAEMON_SETTING,
        )
        (home / 'config').chmod(0o400)
        try:
            run = configure(fake, capsys, **new_pair(output='json'))
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 255
        assert 'credential daemon' not in run.err
        assert '[Errno 13] Permission denied' in run.err

    @pytest.mark.fake_only
    @skip_if_root('root writes read-only files')
    def test_a_failed_config_write_for_files_is_as_before(
        self, fake, home, capsys
    ):
        write(home, 'config', '[profile dev]\ncredential_storage = file\n')
        (home / 'config').chmod(0o400)
        try:
            run = configure(fake, capsys, **new_pair(region='eu-west-1'))
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 255
        assert 'credential daemon' not in run.err
        assert '[Errno 13] Permission denied' in run.err
        assert fake.calls == []


ADMIN = (
    '[profile admin]\n'
    'role_arn = arn:aws:iam::111122223333:role/Admin\n'
    'source_profile = dev\n'
)


class TestSourceProfileUsers:
    """Keys another profile uses through source_profile are removed too:
    the CLI gets that profile's source credentials through this one's
    credential_daemon."""

    @pytest.mark.fake_only
    def test_keys_another_profile_uses_are_removed(self, fake, home, capsys):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(home, 'config', '[profile dev]\nregion = us-west-2\n' + ADMIN)
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.question == (
            QUESTION_START
            + REMOVAL_LINE
            + "Profile 'admin' uses these keys through source_profile and "
            'will get them from the credential daemon too.\n' + QUESTION_END
        )
        assert run.rc == 0
        assert run.out == STORED + REMOVED + (
            "Profile 'admin' uses these keys through source_profile and now "
            'gets them from the credential daemon too.\n'
        )
        assert run.err == PREVIEW_LINE
        assert_stored(fake)
        assert read(home, 'credentials') == ''
        assert read(home, 'config') == (
            '[profile dev]\nregion = us-west-2\n'
            'credential_storage = daemon\n' + DAEMON_SETTING + ADMIN
        )

    def test_a_shared_section_named_by_two_profiles_is_removed(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(
            home,
            'config',
            '[profile admin]\nrole_arn = a\nsource_profile = dev\n'
            '[profile ops]\nrole_arn = b\nsource_profile = dev\n',
        )
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.question == (
            QUESTION_START
            + REMOVAL_LINE
            + "Profiles 'admin' and 'ops' use these keys through "
            'source_profile and will get them from the credential daemon '
            'too.\n' + QUESTION_END
        )
        assert run.rc == 0
        assert run.out == STORED + REMOVED + (
            "Profiles 'admin' and 'ops' use these keys through "
            'source_profile and now get them from the credential daemon '
            'too.\n'
        )
        assert run.err == PREVIEW_LINE
        assert read(home, 'credentials') == ''

    def test_source_profile_without_role_arn_isnt_named(
        self, fake, home, capsys
    ):
        # botocore ignores source_profile without role_arn, so ops doesn't
        # use dev's keys.
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(home, 'config', '[profile ops]\nsource_profile = dev\n')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.question == QUESTION_START + REMOVAL_LINE + QUESTION_END
        assert run.out == STORED + REMOVED
        assert read(home, 'credentials') == ''

    @pytest.mark.fake_only
    def test_the_other_profile_still_assumes_its_role(
        self, fake, home, capsys, daemon_env
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(home, 'config', '[profile dev]\nregion = us-west-2\n' + ADMIN)
        configure(fake, capsys, answer=True, **new_pair())
        assert read(home, 'credentials') == ''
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
                    'Arn': 'arn:aws:sts::111122223333:assumed-role/Admin/a',
                },
            },
            {
                'RoleArn': 'arn:aws:iam::111122223333:role/Admin',
                'RoleSessionName': mock.ANY,
            },
        )
        stubber.activate()
        credentials = session.get_credentials().get_frozen_credentials()
        assert credentials.access_key == 'ASIAROLEEXAMPLE12345'
        gets = [p for m, p in fake.calls if m == 'credential/get']
        assert gets == [{'credential': 'keys.dev'}]
        stubber.assert_no_pending_responses()


class TestKeptKeys:
    """Keys botocore doesn't read for the profile stay."""

    def test_a_second_pair_in_the_config_file_stays(self, fake, home, capsys):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(home, 'config', f'[profile dev]\n{OLD_PAIR}')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 0
        assert run.out == STORED + REMOVED
        assert run.err == PREVIEW_LINE + (
            'Note: ~/.aws/config [profile dev] still has aws_access_key_id '
            "and aws_secret_access_key, which the CLI doesn't use. Remove "
            'them if nothing else uses them.\n'
        )
        assert read(home, 'credentials') == ''
        assert read(home, 'config') == (
            f'[profile dev]\n{OLD_PAIR}credential_storage = daemon\n'
            + DAEMON_SETTING
        )

    def test_a_key_split_across_the_files_stays(self, fake, home, capsys):
        write(home, 'credentials', '[dev]\naws_access_key_id = AKIAOLD\n')
        write(home, 'config', '[profile dev]\naws_secret_access_key = old\n')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.question == QUESTION_START + QUESTION_END
        assert run.rc == 0
        assert run.out == STORED
        assert run.err == PREVIEW_LINE + (
            'Note: ~/.aws/credentials [dev] still has aws_access_key_id, '
            "which the CLI doesn't use. Remove it if nothing else uses it.\n"
            'Note: ~/.aws/config [profile dev] still has '
            "aws_secret_access_key, which the CLI doesn't use. Remove it if "
            'nothing else uses it.\n'
        )
        assert read(home, 'credentials') == (
            '[dev]\naws_access_key_id = AKIAOLD\n'
        )

    def test_another_profiles_section_with_the_same_key_is_untouched(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}[ci]\n{OLD_PAIR}')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 0
        assert read(home, 'credentials') == f'[ci]\n{OLD_PAIR}'


class TestSymlinkedCredentialsFile:
    def test_the_removal_edits_the_file_the_link_names(
        self, fake, home, capsys, tmp_path
    ):
        # As aws configure's own writes do: the link stays a link.
        target = tmp_path / 'real-credentials'
        target.write_text(f'[dev]\n{OLD_PAIR}')
        target.chmod(0o600)
        (home / 'credentials').unlink()
        (home / 'credentials').symlink_to(target)
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 0
        assert (home / 'credentials').is_symlink()
        assert target.read_text() == ''


class TestRefused:
    """Refusals before anything is sent or written."""

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'config, credentials, environ, values, message',
        [
            # A typo in credential_storage.
            (
                '[profile dev]\ncredential_storage = daemn\n',
                f'[dev]\n{OLD_PAIR}',
                {},
                new_pair(),
                INVALID_DAEMN,
            ),
            # The same for temporary keys.
            (
                '[profile dev]\ncredential_storage = daemn\n',
                '',
                {},
                dict(
                    aws_access_key_id='ASIAIOSFODNN7EXAMPLE',
                    aws_secret_access_key=NEW_SECRET,
                    aws_session_token='token',
                ),
                INVALID_DAEMN,
            ),
            # A credential name tools refuse.
            (
                '[profile dev]\ncredential_daemon = my keys\n',
                '',
                {},
                new_pair(),
                None,
            ),
            # credential_daemon next to role_arn.
            (
                '[profile dev]\ncredential_daemon = keys.dev\n'
                'role_arn = arn:aws:iam::111122223333:role/Admin\n',
                '',
                {},
                new_pair(),
                None,
            ),
            # AWS_CREDENTIAL_STORAGE=daemon for an SSO profile
            # with no account and no role.
            (
                '[profile dev]\nsso_session = acme\n'
                '[sso-session acme]\nsso_start_url = https://x\n'
                'sso_region = us-east-1\n',
                '',
                {'AWS_CREDENTIAL_STORAGE': 'daemon'},
                new_pair(),
                SSO_WITHOUT_ROLE_ENV,
            ),
            # credential_storage = daemon on it.
            (
                '[profile dev]\nsso_session = acme\n'
                'credential_storage = daemon\n'
                '[sso-session acme]\nsso_start_url = https://x\n'
                'sso_region = us-east-1\n',
                '',
                {},
                new_pair(),
                SSO_WITHOUT_ROLE_SAVED,
            ),
        ],
    )
    def test_refused_with_nothing_written(
        self, fake, home, capsys, config, credentials, environ, values, message
    ):
        write(home, 'config', config)
        write(home, 'credentials', credentials)
        run = configure(fake, capsys, environ=environ, **values)
        assert run.rc == 253
        assert run.out == ''
        if message is not None:
            assert run.err == error(message)
        assert run.question is None
        assert fake.calls == []
        assert read(home, 'config') == config
        assert read(home, 'credentials') == credentials

    def test_a_broken_daemon_setting_names_the_value(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\ncredential_daemon = my keys\n')
        run = configure(fake, capsys, **new_pair())
        assert 'my keys' in run.err

    def test_a_daemon_setting_next_to_role_arn_names_both(
        self, fake, home, capsys
    ):
        write(
            home,
            'config',
            '[profile dev]\ncredential_daemon = keys.dev\nrole_arn = a\n',
        )
        run = configure(fake, capsys, **new_pair())
        assert run.err.startswith(
            error(
                'The profile "dev" contains both credential_daemon and role_arn'
            )[:-1]
        )

    @pytest.mark.fake_only
    def test_a_name_another_profile_uses_isnt_a_failed_store(
        self, fake, home, capsys
    ):
        # Decided before anything is sent, so the message doesn't say the
        # keys may not have been stored.
        config = (
            '[profile dev]\nregion = us-west-2\n[profile ci]\n'
            + DAEMON_SETTING
        )
        write(home, 'config', config)
        run = configure(
            fake,
            capsys,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            **new_pair(),
        )
        assert run.rc == 253
        assert run.err == error(
            "Profile 'ci' already uses the name 'keys.dev' in the credential "
            'daemon. Use another profile name.'
        )
        assert bootstraps(fake) == []
        assert read(home, 'config') == config

    @pytest.mark.fake_only
    def test_a_name_in_the_daemon_isnt_a_failed_store(
        self, fake, home, capsys
    ):
        fake.seed('keys.dev', kind=KIND_IAM_USER)
        write(home, 'config', '[profile dev]\nregion = us-west-2\n')
        run = configure(
            fake,
            capsys,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            **new_pair(),
        )
        assert run.rc == 253
        assert run.err == error(
            "The credential daemon already has a credential named "
            "'keys.dev'. Use another profile name."
        )
        assert bootstraps(fake) == []

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'config',
        [
            # Enter at both key prompts, a new region.
            '[profile dev]\ncredential_storage = daemn\n',
            # A credential name tools refuse.
            '[profile dev]\ncredential_daemon = my keys\n',
        ],
    )
    def test_a_region_only_edit_still_works(self, fake, home, capsys, config):
        write(home, 'config', config)
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        run = configure(fake, capsys, region='eu-west-1')
        assert run.rc == 0
        assert (run.out, run.err) == ('', '')
        assert fake.calls == []
        assert read(home, 'config') == config + 'region = eu-west-1\n'
        assert read(home, 'credentials') == f'[dev]\n{OLD_PAIR}'


class TestDefaultKeysInProfileDefault:
    """The default profile with its keys only in ~/.aws/config [profile
    default]: aws configure writes the default profile to [default], and a
    new [default] would hide [profile default]."""

    SECTION = f'[profile default]\nregion = us-west-2\n{OLD_PAIR}'
    REFUSED = (
        "Profile 'default' has its keys in ~/.aws/config [profile default], "
        'but aws configure writes the default profile to [default], which '
        'would then be the only section used. Rename [profile default] to '
        '[default], then run the command again.'
    )

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'config, environ',
        [
            (SECTION, {'AWS_CREDENTIAL_STORAGE': 'daemon'}),
            (SECTION + 'credential_storage = daemon\n', {}),
        ],
    )
    @pytest.mark.parametrize(
        'values', [new_pair(), {'aws_secret_access_key': NEW_SECRET}]
    )
    def test_daemon_storage_is_refused_before_anything_is_written(
        self, fake, home, capsys, config, environ, values
    ):
        write(home, 'config', config)
        run = configure(
            fake, capsys, profile=None, environ=environ, answer=True, **values
        )
        assert run.rc == 253
        assert run.out == ''
        assert run.err == error(self.REFUSED)
        assert run.question is None
        assert fake.calls == []
        assert read(home, 'config') == config
        assert read(home, 'credentials') == ''

    @pytest.mark.fake_only
    def test_no_storage_set_isnt_asked_and_uses_the_files(
        self, fake, home, capsys
    ):
        # Asking would offer a store that's then refused, so the keys go to
        # the files as before.
        write(home, 'config', self.SECTION)
        run = configure(fake, capsys, profile=None, answer=True, **new_pair())
        assert run.question is None
        assert run.rc == 0
        assert fake.calls == []
        # As before, aws configure adds an empty [default].
        assert read(home, 'config') == self.SECTION + '[default]\n'
        assert NEW_SECRET in read(home, 'credentials')

    def test_after_the_rename_the_keys_are_stored(self, fake, home, capsys):
        write(home, 'config', f'[default]\n{OLD_PAIR}')
        run = configure(fake, capsys, profile=None, answer=True, **new_pair())
        assert run.rc == 0
        assert fake.credential('keys.default') is not None
        assert 'credential_daemon = keys.default\n' in read(home, 'config')


@pytest.mark.fake_only
class TestSectionAwsConfigureDoesNotWrite:
    """A profile whose one config section isn't the one aws configure
    writes to: the keys go to the files, nothing asked, even with keys
    already and the storage set to daemon. A store would add aws
    configure's section after it, and later runs would treat the two
    sections as files."""

    @pytest.mark.parametrize(
        'header, profile, section',
        [
            ('profile default', None, 'default'),
            ('profile  ci', 'ci', 'ci'),
            ('profiles ci', 'ci', 'ci'),
            ('profile "my dev"', 'my dev', 'my dev'),
        ],
    )
    @pytest.mark.parametrize(
        'saved, environ',
        [
            ('', {'AWS_CREDENTIAL_STORAGE': 'daemon'}),
            ('credential_storage = daemon\n', {}),
            ('', {}),
        ],
    )
    def test_keys_stay_in_the_files(
        self, fake, home, capsys, header, profile, section, saved, environ
    ):
        config = f'[{header}]\nregion = us-west-2\n{saved}'
        write(home, 'config', config)
        write(home, 'credentials', f'[{section}]\n{OLD_PAIR}')
        run = configure(
            fake,
            capsys,
            profile=profile,
            environ=environ,
            answer=True,
            **new_pair(),
        )
        assert run.question is None
        assert run.rc == 0
        assert run.err == ''
        assert fake.calls == []
        assert 'credential_daemon' not in read(home, 'config')
        assert read(home, 'credentials') == (
            f'[{section}]\naws_access_key_id = {NEW_ID}\n'
            f'aws_secret_access_key = {NEW_SECRET}\n'
        )

    def test_the_next_runs_stay_in_the_files(self, fake, home, capsys):
        # A store, a rotation, then a move back: each
        # keeps the keys in the files and leaves no credential_daemon.
        write(home, 'config', '[profile default]\nregion = us-west-2\n')
        write(home, 'credentials', f'[default]\n{OLD_PAIR}')
        daemon = {'AWS_CREDENTIAL_STORAGE': 'daemon'}
        for environ in (daemon, {}, {'AWS_CREDENTIAL_STORAGE': 'file'}):
            run = configure(
                fake, capsys, profile=None, environ=environ, **new_pair()
            )
            assert run.rc == 0
            assert fake.calls == []
            assert 'credential_daemon' not in read(home, 'config')
            write(home, 'credentials', f'[default]\n{OLD_PAIR}')

    def test_a_new_secret_alone_stays_in_the_files(self, fake, home, capsys):
        # Paired with the key ID in use, it would be stored as for a typed
        # pair, adding [profile ci] after [profile  ci].
        config = (
            '[profile  ci]\nregion = us-west-2\ncredential_storage = daemon\n'
        )
        write(home, 'config', config)
        write(home, 'credentials', f'[ci]\n{OLD_PAIR}')
        run = configure(
            fake, capsys, profile='ci', aws_secret_access_key=NEW_SECRET
        )
        assert run.rc == 0
        assert fake.calls == []
        assert 'credential_daemon' not in read(home, 'config')
        assert read(home, 'credentials') == (
            '[ci]\naws_access_key_id = AKIAOLD\n'
            f'aws_secret_access_key = {NEW_SECRET}\n'
        )

    def test_a_new_secret_with_no_key_id_stays_in_the_files(
        self, fake, home, capsys
    ):
        # Not refused for want of both keys: both would go to the files too.
        config = (
            '[profile  ci]\nregion = us-west-2\ncredential_storage = daemon\n'
        )
        write(home, 'config', config)
        run = configure(
            fake, capsys, profile='ci', aws_secret_access_key=NEW_SECRET
        )
        assert run.rc == 0
        assert fake.calls == []
        assert 'credential_daemon' not in read(home, 'config')
        assert read(home, 'credentials') == (
            f'[ci]\naws_secret_access_key = {NEW_SECRET}\n'
        )


@pytest.mark.fake_only
class TestOtherSources:
    """Keys go to the files as before, nothing asked or sent, whatever the
    storage says."""

    @pytest.mark.parametrize(
        'config',
        [
            # SSO with an account and a role.
            '[profile dev]\nsso_session = acme\nsso_account_id = 1\n'
            'sso_role_name = r\n'
            '[sso-session acme]\nsso_start_url = https://x\n'
            'sso_region = us-east-1\n',
            # A role with source_profile.
            '[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/A\n'
            'source_profile = base\n',
            '[profile dev]\ncredential_process = /bin/creds\n',
            '[profile dev]\nlogin_session = arn:aws:sts::1:assumed-role/a/b\n',
        ],
    )
    @pytest.mark.parametrize(
        'environ',
        [
            {},
            {'AWS_CREDENTIAL_STORAGE': 'daemon'},
            {'AWS_CREDENTIAL_STORAGE': 'bogus'},
        ],
    )
    def test_keys_go_to_the_files(self, fake, home, capsys, config, environ):
        write(home, 'config', config)
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        run = configure(fake, capsys, environ=environ, **new_pair())
        assert run.question is None
        assert run.rc == 0
        assert (run.out, run.err) == ('', '')
        assert fake.calls == []
        assert read(home, 'config') == config
        assert read(home, 'credentials') == (
            f'[dev]\naws_access_key_id = {NEW_ID}\n'
            f'aws_secret_access_key = {NEW_SECRET}\n'
        )

    def test_two_sections_for_the_default_profile(self, fake, home, capsys):
        config = (
            f'[default]\nregion = us-west-2\n[profile default]\n'
            f'mfa_serial = {DEVICE}\n'
        )
        write(home, 'config', config)
        run = configure(fake, capsys, profile=None, answer=True, **new_pair())
        assert run.question is None
        assert run.rc == 0
        assert fake.calls == []
        assert NEW_SECRET in read(home, 'credentials')
        assert read(home, 'config') == config

    def test_two_sections_with_the_keys_in_the_second(
        self, fake, home, capsys
    ):
        config = (
            f'[default]\nregion = us-west-2\n[profile default]\n{OLD_PAIR}'
        )
        write(home, 'config', config)
        run = configure(fake, capsys, profile=None, answer=True, **new_pair())
        assert run.rc == 0, run.err
        assert run.question is None
        assert fake.calls == []
        assert NEW_SECRET in read(home, 'credentials')

    def test_an_sso_profile_without_a_role(self, fake, home, capsys):
        config = (
            '[profile dev]\nsso_session = acme\n'
            'credential_daemon = sso.acme\n'
            '[sso-session acme]\nsso_start_url = https://x\n'
            'sso_region = us-east-1\n'
        )
        write(home, 'config', config)
        run = configure(fake, capsys, **new_pair())
        assert run.question is None
        assert run.rc == 0
        assert run.out == ''
        assert bootstraps(fake) == []
        assert read(home, 'config') == config
        assert NEW_SECRET in read(home, 'credentials')


@pytest.mark.fake_only
class TestTemporaryKeysNewProfile:
    def test_the_variable_adds_a_note(self, fake, home, capsys):
        run = configure(
            fake,
            capsys,
            tty=False,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            aws_access_key_id='ASIAIOSFODNN7EXAMPLE',
            aws_secret_access_key=NEW_SECRET,
            aws_session_token='token',
        )
        assert run.rc == 0
        assert run.err == (
            "Note: The credential daemon doesn't store temporary keys, so "
            "they're in ~/.aws/credentials.\n"
        )
        assert fake.calls == []
        assert 'aws_session_token = token' in read(home, 'credentials')


@pytest.mark.fake_only
class TestMFADevice:
    def test_a_device_in_the_credentials_file_is_stored(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}mfa_serial = {DEVICE}\n')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.question == (
            QUESTION_START
            + REMOVAL_LINE
            + 'This profile has an MFA device (mfa_serial), so programs using '
            "it get no credentials until you run 'aws configure mfa-login', "
            'and again after each MFA session ends.\n' + QUESTION_END
        )
        assert run.rc == 0
        assert run.out == (
            f'Stored in the credential daemon with MFA device {DEVICE}.\n'
            'To start an MFA session: aws configure mfa-login --profile dev\n'
            + REMOVED
        )
        assert_stored(fake, DEVICE)
        assert read(home, 'credentials') == f'[dev]\nmfa_serial = {DEVICE}\n'

    def test_a_credentials_file_named_with_a_variable(
        self, fake, home, capsys, monkeypatch, tmp_path
    ):
        # The session reads $HOME/.aws/credentials expanded, so the old
        # keys are removed from that file.
        monkeypatch.setenv(
            'AWS_SHARED_CREDENTIALS_FILE', '$HOME/.aws/credentials'
        )
        monkeypatch.chdir(tmp_path)
        write(home, 'config', f'[profile dev]\nmfa_serial = {DEVICE}\n')
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 0
        assert run.out.endswith(
            "Removed the old keys for profile 'dev' from "
            '$HOME/.aws/credentials [dev].\n'
        )
        assert_stored(fake, DEVICE)
        assert read(home, 'credentials') == ''


class TestRemovalChecks:
    """The old keys are removed only from the section the session reads,
    once the daemon setting is where the session reads it; otherwise they stay,
    the command says so and exits 1."""

    def test_a_config_file_named_with_a_variable_keeps_the_keys(
        self, fake, home, capsys, monkeypatch, tmp_path
    ):
        # aws configure writes the daemon setting to a literal $HOME folder
        # under the working directory, as before, while the session reads the
        # real file: removing the keys would leave no credentials.
        monkeypatch.setenv('AWS_CONFIG_FILE', '$HOME/.aws/config')
        monkeypatch.chdir(tmp_path)
        write(home, 'config', '[profile dev]\nregion = us-west-2\n')
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 1
        assert run.out == STORED
        assert run.err == PREVIEW_LINE + (
            'Kept the keys in ~/.aws/credentials [dev]: '
            '$HOME/.aws/config doesn\'t have credential_daemon = keys.dev '
            "for profile 'dev', so the profile still uses them.\n"
        )
        assert read(home, 'credentials') == f'[dev]\n{OLD_PAIR}'
        assert read(home, 'config') == '[profile dev]\nregion = us-west-2\n'
        credentials = Session(profile='dev').get_credentials()
        assert credentials.access_key == 'AKIAOLD'

    def test_keys_written_in_capitals_are_reported_not_removed(
        self, fake, home, capsys
    ):
        old = (
            '[dev]\nAWS_ACCESS_KEY_ID = AKIAOLD\n'
            'Aws_Secret_Access_Key = oldsecret\n'
        )
        write(home, 'credentials', old)
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 1
        assert run.question == QUESTION_START + QUESTION_END
        assert run.out == STORED
        assert run.err == PREVIEW_LINE + (
            "The old keys in ~/.aws/credentials [dev] couldn't be removed: "
            "AWS_ACCESS_KEY_ID and Aws_Secret_Access_Key aren't in "
            "lowercase, so the AWS CLI can't remove the keys there. Remove "
            'them from that section yourself.\n'
        )
        assert read(home, 'credentials') == old

    def test_one_key_in_capitals_keeps_both(self, fake, home, capsys):
        # The writer would remove only the secret, and the profile would
        # be left with half a pair and no line saying so.
        old = '[dev]\nAWS_ACCESS_KEY_ID = AKIAOLD\naws_secret_access_key = s\n'
        write(home, 'credentials', old)
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 1
        assert run.question == QUESTION_START + QUESTION_END
        assert run.err == PREVIEW_LINE + (
            "The old keys in ~/.aws/credentials [dev] couldn't be removed: "
            "AWS_ACCESS_KEY_ID isn't in lowercase, so the AWS CLI can't "
            'remove the keys there. Remove them from that section '
            'yourself.\n'
        )
        assert read(home, 'credentials') == old

    @skip_if_header_ends_at_first_bracket
    def test_another_profiles_header_with_a_second_bracket_is_kept(
        self, fake, home, capsys
    ):
        # The session reads [dev]] as profile 'dev]'. The writer would
        # match it first for dev and remove that profile's keys.
        other = '[dev]]\naws_access_key_id = AKIAOTHER\n'
        write(home, 'credentials', f'{other}[dev]\n{OLD_PAIR}')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 1
        assert run.question == QUESTION_START + QUESTION_END
        assert run.err.endswith(
            "The old keys in ~/.aws/credentials [dev] couldn't be removed: "
            "the AWS CLI can't edit that section as it's written. Remove "
            'them from that section yourself.\n'
        )
        assert read(home, 'credentials') == f'{other}[dev]\n{OLD_PAIR}'

    def test_a_file_the_session_cant_read_again_keeps_the_keys(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')

        def answer(question, default):
            # Edited into something the session can't parse while the
            # question waits.
            (home / 'credentials').write_text(f'[dev]\n{OLD_PAIR}oops\n')
            return True

        run = configure(fake, capsys, answer=answer, **new_pair())
        assert run.rc == 1
        assert run.out == STORED
        assert run.err == PREVIEW_LINE + (
            'Kept the keys in ~/.aws/credentials [dev]: the AWS CLI '
            "couldn't read the files again (Unable to parse config file: "
            f"{home / 'credentials'}).\n"
        )
        assert read(home, 'credentials') == f'[dev]\n{OLD_PAIR}oops\n'

    def test_a_second_section_added_during_the_question_keeps_the_keys(
        self, fake, home, capsys
    ):
        # [profile default] added above [default] while the question
        # waits: the session reads [default], the last one, but the
        # customer is editing the profile, so the keys stay.
        write(home, 'config', f'[default]\n{OLD_PAIR}')

        def answer(question, default):
            (home / 'config').write_text(
                f'[profile default]\nregion = us-west-2\n[default]\n{OLD_PAIR}'
            )
            return True

        run = configure(
            fake, capsys, profile=None, answer=answer, **new_pair()
        )
        assert run.rc == 1
        assert run.question == (
            QUESTION_START
            + 'The keys for this profile in ~/.aws/config [default] will be '
            'removed.\n' + QUESTION_END
        )
        assert run.out == STORED
        assert run.err == PREVIEW_LINE + (
            'Kept the keys in ~/.aws/config [default]: ~/.aws/config now '
            "has two sections for profile 'default'.\n"
        )
        assert read(home, 'config') == (
            f'[profile default]\nregion = us-west-2\n[default]\n{OLD_PAIR}'
            'credential_storage = daemon\ncredential_daemon = keys.default\n'
        )
        assert read(home, 'credentials') == ''

    def test_a_second_default_section_doesnt_keep_credentials_file_keys(
        self, fake, home, capsys
    ):
        # [profile default] added above [default] while the question waits
        # doesn't make ~/.aws/credentials [default] any less the keys in
        # use, so they go.
        write(home, 'config', '[default]\nregion = us-west-2\n')
        write(home, 'credentials', f'[default]\n{OLD_PAIR}')

        def answer(question, default):
            (home / 'config').write_text(
                '[profile default]\nregion = us-west-2\n'
                '[default]\nregion = us-west-2\n'
            )
            return True

        run = configure(
            fake, capsys, profile=None, answer=answer, **new_pair()
        )
        assert run.rc == 0
        assert run.out == STORED + (
            "Removed the old keys for profile 'default' from "
            '~/.aws/credentials [default].\n'
        )
        assert read(home, 'credentials') == ''

    def test_a_credentials_file_named_with_a_variable(
        self, fake, home, capsys, monkeypatch, tmp_path
    ):
        # The session expands $HOME, and so does the removal: the keys go
        # from the file the session reads, and no literal $HOME folder is
        # made.
        work = tmp_path / 'work'
        work.mkdir()
        monkeypatch.chdir(work)
        monkeypatch.setenv(
            'AWS_SHARED_CREDENTIALS_FILE', '$HOME/.aws/credentials'
        )
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 0
        start = QUESTION_START.replace('~', '$HOME')
        assert (
            run.question
            == start
            + (
                'The keys for this profile in $HOME/.aws/credentials [dev] will '
                'be removed.\n'
            )
            + QUESTION_END
        )
        assert run.out == STORED + (
            "Removed the old keys for profile 'dev' from "
            '$HOME/.aws/credentials [dev].\n'
        )
        assert read(home, 'credentials') == ''
        assert list(work.iterdir()) == []
        assert DAEMON_SETTING in read(home, 'config')

    def test_another_profiles_quoted_section_is_never_edited(
        self, fake, home, capsys
    ):
        # The writer would match [my "dev"] for profile 'my dev'.
        victim = '[my "dev"]\naws_access_key_id = AKIAVICTIM\n'
        write(home, 'credentials', f'{victim}[my dev]\n{OLD_PAIR}')
        run = configure(
            fake, capsys, profile='my dev', answer=True, **new_pair()
        )
        assert run.rc == 1
        assert run.err.endswith(
            "The old keys in ~/.aws/credentials [my dev] couldn't be "
            "removed: the AWS CLI can't edit that section as it's written. "
            'Remove them from that section yourself.\n'
        )
        assert read(home, 'credentials') == f'{victim}[my dev]\n{OLD_PAIR}'

    def test_an_indented_header_is_kept_and_no_section_is_added(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'  [dev]\n{OLD_PAIR}')
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 1
        # The question doesn't say they'll be removed.
        assert run.question == QUESTION_START + QUESTION_END
        assert "can't edit that section" in run.err
        assert read(home, 'credentials') == f'  [dev]\n{OLD_PAIR}'

    @pytest.mark.parametrize(
        'wrapped',
        [
            # A line with no =, which the session can't parse once the
            # key's own line is gone.
            '  ZXIQoJb3JpZ2lu\n',
            # A line ending in ==, which the session would read as a
            # junk option.
            '  ZXIQoJb3JpZ2lu==\n',
            # After a blank line, still the token's next line.
            '\n  ZXIQoJb3JpZ2lu\n',
        ],
    )
    def test_a_wrapped_token_keeps_the_keys(self, fake, home, capsys, wrapped):
        # The writer removes only the token's own line and would leave the
        # rest of the token behind.
        old = f'[dev]\n{OLD_PAIR}aws_session_token = IQoJb3JpZ2lu\n{wrapped}'
        other = '[other]\nregion = us-west-2\n'
        write(home, 'credentials', old + other)
        run = configure(fake, capsys, answer=True, **new_pair())
        assert run.rc == 1
        # The question doesn't say they'll be removed.
        assert run.question == QUESTION_START + QUESTION_END
        assert run.err.endswith(
            "The old keys in ~/.aws/credentials [dev] couldn't be removed: "
            "the AWS CLI can't edit that section as it's written. Remove "
            'them from that section yourself.\n'
        )
        assert read(home, 'credentials') == old + other
        assert Session(profile='other').get_scoped_config() == {
            'region': 'us-west-2'
        }

    def test_one_file_for_both_variables_has_no_unused_keys_note(
        self, fake, home, capsys, monkeypatch
    ):
        # Its [default] is the profile's section in both files: the pair
        # removed from it isn't left anywhere.
        monkeypatch.setenv('AWS_CONFIG_FILE', '~/.aws/credentials')
        monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', '~/.aws/credentials')
        write(home, 'credentials', f'[default]\n{OLD_PAIR}')
        run = configure(fake, capsys, profile=None, answer=True, **new_pair())
        assert run.rc == 0
        assert run.out == STORED + (
            "Removed the old keys for profile 'default' from "
            '~/.aws/credentials [default].\n'
        )
        assert run.err == PREVIEW_LINE
        assert read(home, 'credentials') == (
            '[default]\ncredential_storage = daemon\n'
            'credential_daemon = keys.default\n'
        )

    def test_keys_the_edit_would_leave_are_reported(self, fake, home, capsys):
        # The writer's last check, on the edited contents as the session
        # reads them, catches an edit that would leave the keys.
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        run = configure(
            fake, capsys, answer=True, writer=NoEditWriter(), **new_pair()
        )
        assert run.rc == 1
        assert run.out == STORED
        assert run.err == PREVIEW_LINE + (
            "The old keys in ~/.aws/credentials [dev] couldn't be removed: "
            'aws_access_key_id and aws_secret_access_key are still there. '
            'Remove them from that section yourself.\n'
        )
        assert read(home, 'credentials') == f'[dev]\n{OLD_PAIR}'

    def test_a_source_profile_added_during_the_question_keeps_the_keys(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        admin = '[profile admin]\nrole_arn = a\nsource_profile = dev\n'

        def answer(question, default):
            # Another profile starts using dev's keys while the question
            # waits.
            (home / 'config').write_text(admin)
            return True

        run = configure(fake, capsys, answer=answer, **new_pair())
        assert run.rc == 1
        assert run.err == PREVIEW_LINE + (
            'Kept the keys in ~/.aws/credentials [dev]: they changed '
            'while aws configure ran.\n'
        )
        assert read(home, 'credentials') == f'[dev]\n{OLD_PAIR}'

    def test_a_pair_deleted_during_the_question_isnt_said_kept(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')

        def answer(question, default):
            # The pair is deleted while the question waits.
            (home / 'credentials').write_text('[dev]\n')
            return True

        run = configure(fake, capsys, answer=answer, **new_pair())
        assert run.rc == 1
        assert run.err == PREVIEW_LINE + (
            'Left ~/.aws/credentials [dev] as it is: the keys there were '
            'deleted or moved while aws configure ran.\n'
        )
        assert read(home, 'credentials') == '[dev]\n'

    def test_a_failed_removal_still_prints_the_notes_after_it(
        self, fake, home, capsys
    ):
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        write(home, 'config', f'[profile dev]\n{OLD_PAIR}')
        run = configure(
            fake, capsys, answer=True, writer=ReadOnlyWriter(), **new_pair()
        )
        assert run.rc == 1
        assert run.err.endswith(
            'Remove them from that section yourself.\n'
            'Note: ~/.aws/config [profile dev] still has aws_access_key_id '
            "and aws_secret_access_key, which the CLI doesn't use. Remove "
            'them if nothing else uses them.\n'
        )
