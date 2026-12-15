# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import socket
import sys
from argparse import Namespace

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonUnsupportedPlatformError,
)
from botocore.session import Session

from awscli.customizations.configure.credential_daemon_keys import (
    KeysImport,
)
from awscli.customizations.configure.importer import ConfigureImportCommand
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.errorhandler import construct_cli_error_handlers_chain
from tests import mock
from tests.functional.credential_daemon.keys_helpers import (
    assert_keys_not_stored,
    assert_keys_stored,
)
from tests.utils.credential_daemon import KIND_IAM_USER, KIND_LOGIN
from tests.utils.credential_daemon.skips import skip_if_root
from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT

GLOBALS = Namespace(region=None, endpoint_url=None, verify_ssl=None)
DEV_ID = 'AKIAIOSFODNN7EXAMPLE'
DEV_SECRET = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
CI_ID = 'AKIAI44QH8DHBEXAMPLE'
CI_SECRET = 'je7MtGbClwBF/2Zp9Utk/h3yCo8nvbEXAMPLEKEY'
KEYS = {
    'dev': (DEV_ID, DEV_SECRET),
    'ci': (CI_ID, CI_SECRET),
    'tmp': ('ASIAIOSFODNN7EXAMPLE', DEV_SECRET),
}
OLD_PAIR = 'aws_access_key_id = AKIAOLD\naws_secret_access_key = oldsecret\n'
DAEMON_SETTING = 'credential_daemon = keys.dev\n'
DEVICE = 'arn:aws:iam::111122223333:mfa/dev'
STORED_DEV = "Stored the keys for profile 'dev' in the credential daemon.\n"
REPLACED_DEV = (
    "Replaced the keys for profile 'dev' in the credential daemon.\n"
)
CI_IN_FILES = (
    f'[ci]\naws_access_key_id = {CI_ID}\naws_secret_access_key = {CI_SECRET}\n'
)
DEV_IN_FILES = f'[dev]\naws_access_key_id = {DEV_ID}\naws_secret_access_key = {DEV_SECRET}\n'


@pytest.fixture(autouse=True)
def no_metadata(monkeypatch):
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')


@pytest.fixture
def home(home_aws_dir):
    # Not readable by others, so there's no permissions warning.
    (home_aws_dir / 'credentials').chmod(0o600)
    return home_aws_dir


def write(home, name, text):
    (home / name).write_text(text)


def read(home, name):
    return (home / name).read_text()


def csv(*users):
    return 'User name,Access key ID,Secret access key\n' + ''.join(
        f'{user},{",".join(KEYS[user])}\n' for user in users
    )


class Run:
    def __init__(self, rc, out, err):
        self.rc = rc
        self.out = out
        self.err = err


def import_csv(
    fake, capsys, *users, environ=None, args=(), tty=False, text=None
):
    """aws configure import against the fake, with the CLI's error
    handling: the exit code, stdout and stderr. The storage question
    fails the test if it's asked."""
    capsys.readouterr()
    session = Session()
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
    )
    storage = CredentialStorage(
        session,
        credential_daemon_client=client,
        environ=environ if environ is not None else {},
        is_tty=lambda: tty,
        ask=mock.Mock(side_effect=AssertionError('asked')),
    )
    command = ConfigureImportCommand(
        session,
        out_stream=sys.stdout,
        keys=KeysImport(session, storage=storage, client=client),
    )
    try:
        rc = command(['--csv', text or csv(*users), *args], GLOBALS)
    except Exception as e:
        rc = construct_cli_error_handlers_chain(session).handle_exception(
            e, stdout=sys.stdout, stderr=sys.stderr
        )
    out = capsys.readouterr()
    for secret in (DEV_SECRET, CI_SECRET):
        assert secret not in out.out + out.err
    return Run(rc, out.out, out.err)


def error(message):
    return f'\naws: [ERROR]: An error occurred (Configuration): {message}\n'


def bootstraps(fake):
    return [p for m, p in fake.calls if m == 'credential/bootstrap']


def removal_waits(fake, name='keys.dev'):
    # What aws configure import prints when the credential daemon holds the
    # remove of name for approval, as it holds every remove.
    (request_id,) = fake.approval_requests()
    return (
        f'To remove {name} from the credential daemon, approve it:\n'
        f'  sudo creds request approve {request_id}\n'
        f'{name} stays in the credential daemon until you approve. No '
        'profile uses it.\n'
    )


def stored_keys(fake, name='keys.dev'):
    secrets = fake.credential(name).secrets
    return (secrets['access_key_id'], secrets['secret_access_key'])


@pytest.mark.fake_only
class TestFiles:
    def test_nothing_saved_writes_files_as_before(self, fake, home, capsys):
        run = import_csv(fake, capsys, 'dev', 'ci')
        assert (run.rc, run.out, run.err) == (
            0,
            'Successfully imported 2 profile(s)\n',
            '',
        )
        assert read(home, 'credentials') == DEV_IN_FILES + CI_IN_FILES
        assert read(home, 'config') == ''
        assert fake.calls == []

    def test_nothing_is_asked_in_a_terminal(self, fake, home, capsys):
        # aws configure asks the storage question for a profile with
        # nothing set; aws configure import never does.
        run = import_csv(fake, capsys, 'dev', tty=True)
        assert (run.rc, run.out) == (0, 'Successfully imported 1 profile(s)\n')
        assert read(home, 'credentials') == DEV_IN_FILES
        assert bootstraps(fake) == []

    def test_file_storage_writes_files(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\ncredential_storage = file\n')
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 0
        assert read(home, 'credentials') == DEV_IN_FILES
        assert fake.calls == []


class TestStore:
    def test_a_daemon_profile_is_stored_and_the_rest_go_to_files(
        self, fake, home, capsys
    ):
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        run = import_csv(fake, capsys, 'dev', 'ci')
        assert (run.rc, run.err) == (0, '')
        assert run.out == (STORED_DEV + 'Successfully imported 2 profile(s)\n')
        assert_keys_stored(fake, (DEV_ID, DEV_SECRET))
        assert fake.credential('keys.dev').kind == KIND_IAM_USER
        assert fake.credential('keys.dev').tags == CLI_TAGS
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = daemon\n' + DAEMON_SETTING
        )
        assert read(home, 'credentials') == CI_IN_FILES

    def test_the_variable_stores_every_row(self, fake, home, capsys):
        run = import_csv(
            fake,
            capsys,
            'dev',
            'ci',
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
        )
        assert run.rc == 0
        assert run.out == (
            STORED_DEV
            + "Stored the keys for profile 'ci' in the credential daemon.\n"
            + 'Successfully imported 2 profile(s)\n'
        )
        assert_keys_stored(fake, (CI_ID, CI_SECRET), 'keys.ci')
        assert read(home, 'config') == (
            '[profile dev]\n' + DAEMON_SETTING + '[profile ci]\n'
            'credential_daemon = keys.ci\n'
        )
        assert read(home, 'credentials') == ''

    def test_the_prefix_names_the_profile(self, fake, home, capsys):
        write(
            home, 'config', '[profile test-dev]\ncredential_storage = daemon\n'
        )
        run = import_csv(
            fake, capsys, 'dev', args=('--profile-prefix', 'test-')
        )
        assert run.rc == 0
        assert run.out.startswith(
            "Stored the keys for profile 'test-dev' in the credential daemon."
        )
        assert_keys_stored(fake, (DEV_ID, DEV_SECRET), 'keys.test-dev')

    @pytest.mark.fake_only
    def test_the_profiles_region_goes_with_the_keys(self, fake, home, capsys):
        write(
            home,
            'config',
            '[profile dev]\nregion = us-west-2\ncredential_storage = daemon\n',
        )
        import_csv(fake, capsys, 'dev')
        assert bootstraps(fake)[0]['provider']['region'] == 'us-west-2'

    @pytest.mark.fake_only
    def test_without_a_region_the_default_one(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        import_csv(fake, capsys, 'dev')
        assert bootstraps(fake)[0]['provider']['region'] == 'us-east-1'

    def test_the_old_keys_are_removed(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        write(home, 'credentials', '[dev]\n' + OLD_PAIR)
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 0
        assert run.out == (
            STORED_DEV + "Removed the old keys for profile 'dev' from "
            '~/.aws/credentials [dev].\n'
            + 'Successfully imported 1 profile(s)\n'
        )
        assert read(home, 'credentials') == ''

    def test_old_keys_another_profile_uses_are_removed(
        self, fake, home, capsys
    ):
        write(
            home,
            'config',
            '[profile dev]\ncredential_storage = daemon\n'
            '[profile admin]\n'
            'role_arn = arn:aws:iam::111122223333:role/Admin\n'
            'source_profile = dev\n',
        )
        write(home, 'credentials', '[dev]\n' + OLD_PAIR)
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 0
        assert run.out == (
            STORED_DEV + "Removed the old keys for profile 'dev' from "
            '~/.aws/credentials [dev].\n'
            "Profile 'admin' uses these keys through source_profile and now "
            'gets them from the credential daemon too.\n'
            + 'Successfully imported 1 profile(s)\n'
        )
        assert run.err == ''
        assert read(home, 'credentials') == ''

    @pytest.mark.fake_only
    def test_with_an_mfa_device(self, fake, home, capsys):
        write(
            home,
            'config',
            f'[profile dev]\nmfa_serial = {DEVICE}\n'
            'credential_storage = daemon\n',
        )
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 0
        assert run.out == (
            "Stored the keys for profile 'dev' in the credential daemon "
            f'with MFA device {DEVICE}.\n'
            'To start an MFA session: aws configure mfa-login --profile dev\n'
            'Successfully imported 1 profile(s)\n'
        )
        assert fake.credential('keys.dev').mfa_serial == DEVICE

    @pytest.mark.fake_only
    def test_temporary_keys_stay_in_files_with_a_note(
        self, fake, home, capsys
    ):
        write(home, 'config', '[profile tmp]\ncredential_storage = daemon\n')
        run = import_csv(fake, capsys, 'tmp')
        assert run.rc == 0
        assert run.err == (
            "Note: The credential daemon doesn't store temporary keys, so "
            "they're in ~/.aws/credentials.\n"
        )
        assert 'ASIAIOSFODNN7EXAMPLE' in read(home, 'credentials')
        assert bootstraps(fake) == []

    def test_an_old_session_token_goes_with_the_old_keys(
        self, fake, home, capsys
    ):
        # aws configure import leaves a token in the section when it
        # writes files; a store removes it with the old pair.
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        write(
            home,
            'credentials',
            '[dev]\n' + OLD_PAIR + 'aws_session_token = oldtoken\n',
        )
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 0
        assert_keys_stored(fake, (DEV_ID, DEV_SECRET))
        assert read(home, 'credentials') == ''

    @pytest.mark.fake_only
    def test_daemon_down_writes_nothing(self, fake, home, capsys):
        fake.stop()
        run = import_csv(
            fake,
            capsys,
            'dev',
            'ci',
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
        )
        assert run.rc == 253
        assert 'Then try again.' in run.err
        assert 'Successfully imported' not in run.out
        assert read(home, 'config') == ''
        assert read(home, 'credentials') == ''


class TestRefused:
    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'header, user, target',
        [
            ('profile  ci', 'ci', 'profile ci'),
            ('profile default', 'default', 'default'),
        ],
    )
    def test_a_daemon_setting_in_a_section_aws_configure_does_not_write(
        self, fake, home, capsys, header, user, target
    ):
        # Refused as aws configure refuses it, so the next aws configure
        # for the profile doesn't hide the daemon setting either.
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        config = f'[{header}]\ncredential_daemon = keys.ci\n'
        write(home, 'config', config)
        rows = (
            'User name,Access key ID,Secret access key\n'
            f'{user},{DEV_ID},{DEV_SECRET}\n'
        )
        run = import_csv(fake, capsys, text=rows)
        assert run.rc == 253
        assert run.err == error(
            f"Not imported: Profile '{user}' is in ~/.aws/config "
            f'[{header}], but aws configure writes it to [{target}], which '
            f'would then be the only section used. Rename [{header}] to '
            f'[{target}], then run the command again.\nNothing was imported.'
        )
        assert read(home, 'config') == config
        assert read(home, 'credentials') == ''
        assert bootstraps(fake) == []

    @pytest.mark.fake_only
    def test_a_sign_in_refuses_the_whole_csv(self, fake, home, capsys):
        fake.seed('login.dev', kind=KIND_LOGIN, tags=CLI_TAGS)
        write(home, 'config', '[profile dev]\ncredential_daemon = login.dev\n')
        run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 253
        assert run.err == error(
            "Not imported: Profile 'dev' signs in through the credential "
            'daemon (credential_daemon = login.dev), and access keys can\'t '
            'replace a sign-in. To use keys for it, remove credential_daemon '
            'from the profile, then run this command again.\n'
            'Nothing was imported.'
        )
        assert run.out == ''
        assert read(home, 'credentials') == ''
        assert bootstraps(fake) == []

    def test_each_refused_row_is_named(self, fake, home, capsys):
        fake.seed('login.dev', kind=KIND_LOGIN, tags=CLI_TAGS)
        fake.seed('login.ci', kind=KIND_LOGIN, tags=CLI_TAGS)
        write(
            home,
            'config',
            '[profile dev]\ncredential_daemon = login.dev\n'
            '[profile ci]\ncredential_daemon = login.ci\n',
        )
        run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 253
        assert run.err.count('Not imported: Profile') == 2
        assert "'ci' signs in" in run.err

    @pytest.mark.fake_only
    def test_the_same_profile_twice(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        run = import_csv(fake, capsys, 'dev', 'dev')
        assert run.rc == 253
        assert run.err == error(
            "Not imported: Profile 'dev' is in the CSV more than once. Keep "
            'one row for it, then run this command again.\n'
            'Nothing was imported.'
        )
        assert bootstraps(fake) == []

    @pytest.mark.fake_only
    def test_the_same_profile_twice_once_for_files(self, fake, home, capsys):
        # A long-term pair would be stored and dev set to name it, and the
        # temporary pair written to files, where nothing uses it.
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        rows = (
            'User name,Access key ID,Secret access key\n'
            f'dev,{DEV_ID},{DEV_SECRET}\n'
            f'dev,ASIAIOSFODNN7EXAMPLE,{CI_SECRET}\n'
        )
        run = import_csv(fake, capsys, text=rows)
        assert run.rc == 253
        assert "Profile 'dev' is in the CSV more than once." in run.err
        assert bootstraps(fake) == []
        assert read(home, 'credentials') == ''

    def test_the_same_profile_twice_in_files_is_as_before(
        self, fake, home, capsys
    ):
        run = import_csv(fake, capsys, 'dev', 'dev')
        assert run.rc == 0
        assert run.out == 'Successfully imported 2 profile(s)\n'

    @pytest.mark.fake_only
    def test_two_profiles_sharing_a_credential(self, fake, home, capsys):
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(
            home,
            'config',
            '[profile dev]\n'
            + DAEMON_SETTING
            + '[profile ci]\n'
            + DAEMON_SETTING,
        )
        run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 253
        assert (
            "Not imported: Profiles 'dev' and 'ci' in the CSV use the same "
            "credential, 'keys.dev'"
        ) in run.err
        assert bootstraps(fake) == []

    @pytest.mark.fake_only
    def test_a_name_another_profile_uses_isnt_a_failed_store(
        self, fake, home, capsys
    ):
        # Decided before anything is sent, so the message doesn't say the
        # keys may not have been stored.
        write(home, 'config', '[profile ci]\n' + DAEMON_SETTING)
        run = import_csv(
            fake,
            capsys,
            'dev',
            'ci',
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
        )
        assert run.rc == 253
        assert run.err == error(
            "Not imported: Profile 'ci' already uses the name 'keys.dev' in "
            'the credential daemon. Use another profile name.\n'
            'Nothing was imported.'
        )
        assert bootstraps(fake) == []

    def test_a_shadowed_move_back(self, fake, home, capsys):
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, 'config', '[profile dev]\ncredential_storage = file\n')
        write(home, 'credentials', '[dev]\n' + DAEMON_SETTING)
        run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 253
        assert run.err.startswith(error('Not imported: ')[:-1])
        assert 'Nothing was imported.' in run.err
        assert read(home, 'credentials') == '[dev]\n' + DAEMON_SETTING

    def test_where_it_doesnt_run(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\n' + DAEMON_SETTING)
        unsupported = CredentialDaemonUnsupportedPlatformError(
            error_msg='Not here.'
        )
        with mock.patch.object(
            CredentialDaemonClient,
            'list_credentials',
            side_effect=unsupported,
        ):
            run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 253
        assert run.err.startswith(
            error(
                "The credential daemon isn't available on this platform, so "
                "profile 'dev'"
            )[:-1]
        )
        assert read(home, 'credentials') == ''


class TestReplace:
    CONFIG = '[profile dev]\nregion = us-west-2\n' + DAEMON_SETTING

    @pytest.fixture(autouse=True)
    def given(self, fake, home):
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, 'config', self.CONFIG)

    def test_the_replace_waits_for_approval_then_replaces(
        self, fake, home, capsys
    ):
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 253
        assert run.err.endswith(
            "Not imported: 'dev'. After you approve, run this command again "
            'with a CSV of only the rows not imported.\n'
        )
        assert_keys_not_stored(fake, (DEV_ID, DEV_SECRET))
        fake.approve()
        run = import_csv(fake, capsys, 'dev')
        assert (run.rc, run.err) == (0, '')
        assert run.out == (
            REPLACED_DEV + 'Successfully imported 1 profile(s)\n'
        )
        assert_keys_stored(fake, (DEV_ID, DEV_SECRET))
        assert read(home, 'config') == self.CONFIG
        assert read(home, 'credentials') == ''

    def test_replaces_go_before_new_stores(self, fake, home, capsys):
        write(
            home,
            'config',
            self.CONFIG + '[profile ci]\ncredential_storage = daemon\n',
        )
        # ci is first in the CSV, but dev's replace runs first, so its
        # wait for approval leaves ci not stored yet.
        run = import_csv(fake, capsys, 'ci', 'dev')
        assert run.rc == 253
        assert "Not imported: 'dev' and 'ci'." in run.err
        assert fake.credential('keys.ci') is None
        fake.approve()
        run = import_csv(fake, capsys, 'ci', 'dev')
        assert run.rc == 0
        assert run.out == (
            REPLACED_DEV
            + "Stored the keys for profile 'ci' in the credential daemon.\n"
            + 'Successfully imported 2 profile(s)\n'
        )

    @pytest.mark.fake_only
    def test_a_missing_credential_is_stored_under_the_name(
        self, fake, home, capsys
    ):
        fake._credentials.pop('keys.dev')
        write(home, 'credentials', '[dev]\n' + OLD_PAIR)
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 0
        assert run.out == STORED_DEV + 'Successfully imported 1 profile(s)\n'
        assert run.err == (
            'Note: ~/.aws/credentials [dev] still has aws_access_key_id and '
            "aws_secret_access_key, which the CLI doesn't use. Remove them "
            'if nothing else uses them.\n'
        )
        assert stored_keys(fake) == (DEV_ID, DEV_SECRET)


class TestStopped:
    def test_rows_before_a_failed_store_stay_done(self, fake, home, capsys):
        write(
            home,
            'config',
            '[profile dev]\ncredential_storage = daemon\n'
            '[profile ci]\ncredential_storage = daemon\n',
        )
        write(home, 'credentials', '[dev]\n' + OLD_PAIR)
        real = CredentialDaemonClient.store_keys

        def store_keys(client, name, *args, **kwargs):
            if name == 'keys.ci':
                raise CredentialDaemonError(error_msg='Disk full.')
            return real(client, name, *args, **kwargs)

        with mock.patch.object(
            CredentialDaemonClient, 'store_keys', store_keys
        ):
            run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 253
        assert run.out == (
            STORED_DEV + "Removed the old keys for profile 'dev' from "
            '~/.aws/credentials [dev].\n'
        )
        assert run.err == error(
            "Disk full. The keys for profile 'ci' may not have been stored "
            "in the credential daemon. Imported: 'dev'. Not imported: 'ci'. "
            'Fix that, then run this command again with a CSV of only the '
            'rows not imported.'
        )
        assert_keys_stored(fake, (DEV_ID, DEV_SECRET))
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = daemon\n'
            + DAEMON_SETTING
            + '[profile ci]\ncredential_storage = daemon\n'
        )
        assert read(home, 'credentials') == ''

    def test_file_rows_are_not_written_after_a_stop(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        with mock.patch.object(
            CredentialDaemonClient,
            'store_keys',
            side_effect=CredentialDaemonError(error_msg='Disk full.'),
        ):
            run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 253
        assert "Not imported: 'dev' and 'ci'." in run.err
        assert read(home, 'credentials') == ''

    @skip_if_root('root writes read-only files')
    def test_a_failed_daemon_setting_write_names_the_step(
        self, fake, home, capsys
    ):
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        (home / 'config').chmod(0o400)
        try:
            run = import_csv(fake, capsys, 'dev', 'ci')
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 253
        assert run.err.startswith(
            error(
                "The keys for profile 'dev' are in the credential daemon, "
                "but the profile doesn't use them: its credential_daemon "
                "setting couldn't be saved. "
            )[:-1]
        )
        assert "Not imported: 'dev' and 'ci'." in run.err
        assert_keys_stored(fake, (DEV_ID, DEV_SECRET))
        assert read(home, 'credentials') == ''


class TestMoveBackToFiles:
    CONFIG = '[profile dev]\n' + DAEMON_SETTING + 'credential_storage = file\n'

    @pytest.fixture(autouse=True)
    def given(self, fake, home):
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, 'config', self.CONFIG)

    def test_the_keys_go_to_files_and_the_old_copy_is_removed_once_approved(
        self, fake, home, capsys
    ):
        run = import_csv(fake, capsys, 'dev', 'ci')
        assert (run.rc, run.err) == (1, removal_waits(fake))
        assert run.out == (
            "Moved profile 'dev' to files: its keys are in "
            '~/.aws/credentials.\n'
            'Successfully imported 2 profile(s)\n'
        )
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = file\n'
        )
        assert read(home, 'credentials') == DEV_IN_FILES + CI_IN_FILES
        fake.approve()
        assert fake.credential('keys.dev') is None

    def test_another_profile_that_names_it_keeps_it(self, fake, home, capsys):
        write(home, 'config', self.CONFIG + '[profile qa]\n' + DAEMON_SETTING)
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 0
        assert run.err == (
            "Note: keys.dev stays in the credential daemon: profile 'qa' "
            'still uses it.\n'
        )
        assert fake.credential('keys.dev') is not None

    @pytest.mark.fake_only
    def test_a_daemon_that_is_down_keeps_the_move_and_exits_0(
        self, fake, home, capsys
    ):
        fake.stop()
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 0
        assert 'Note: no credential daemon is running at ' in run.err
        assert run.out.startswith("Moved profile 'dev' to files")
        assert run.out.endswith('Successfully imported 1 profile(s)\n')
        assert read(home, 'credentials') == DEV_IN_FILES


class TestStoredRowsExitCode:
    def test_old_keys_that_cant_be_removed_exit_1(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        # The writer matches key names in lowercase only.
        old = '[dev]\nAWS_ACCESS_KEY_ID = AKIAOLD\naws_secret_access_key = x\n'
        write(home, 'credentials', old)
        run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 1
        assert run.out.endswith('Successfully imported 2 profile(s)\n')
        assert "The old keys in ~/.aws/credentials [dev] couldn't be " in (
            run.err
        )
        assert_keys_stored(fake, (DEV_ID, DEV_SECRET))
        assert read(home, 'credentials') == old + CI_IN_FILES

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'header, user',
        [
            ('profile default', 'default'),
            ('profile  ci', 'ci'),
            ('profiles ci', 'ci'),
            ('profile "my dev"', 'my dev'),
        ],
    )
    @pytest.mark.parametrize('old', ['', OLD_PAIR])
    def test_a_section_aws_configure_would_not_edit_keeps_files(
        self, fake, home, capsys, header, user, old
    ):
        # As for aws configure: a daemon setting in this section would be
        # hidden by the one aws configure adds at the profile's next run, so
        # the keys go to the files as before, even with the storage set to
        # daemon.
        config = (
            f'[{header}]\nregion = us-west-2\ncredential_storage = daemon\n'
        )
        write(home, 'config', config)
        if old:
            write(home, 'credentials', f'[{user}]\n{old}')
        rows = (
            'User name,Access key ID,Secret access key\n'
            f'{user},{DEV_ID},{DEV_SECRET}\n'
        )
        run = import_csv(fake, capsys, text=rows)
        assert run.rc == 0
        assert run.out == 'Successfully imported 1 profile(s)\n'
        assert fake.calls == []
        assert read(home, 'config') == config
        assert read(home, 'credentials') == (
            f'[{user}]\naws_access_key_id = {DEV_ID}\n'
            f'aws_secret_access_key = {DEV_SECRET}\n'
        )


class TestFilesFailAfterStores:
    @skip_if_root('root writes read-only files')
    def test_a_failed_file_write_names_what_was_done(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        (home / 'credentials').chmod(0o400)
        try:
            run = import_csv(fake, capsys, 'dev', 'ci')
        finally:
            (home / 'credentials').chmod(0o600)
        assert run.rc == 253
        assert run.out == STORED_DEV
        assert run.err.endswith(
            "Imported: 'dev'. Not imported: 'ci'. Fix that, then run this "
            'command again with a CSV of only the rows not imported.\n'
        )
        assert_keys_stored(fake, (DEV_ID, DEV_SECRET))

    @skip_if_root('root writes read-only files')
    def test_a_csv_that_only_writes_files_fails_as_before(
        self, fake, home, capsys
    ):
        (home / 'credentials').chmod(0o400)
        try:
            with pytest.raises(PermissionError):
                ConfigureImportCommand(Session())(
                    ['--csv', csv('dev')], GLOBALS
                )
        finally:
            (home / 'credentials').chmod(0o600)

    def test_a_move_back_before_the_failed_write_is_done(
        self, fake, home, capsys
    ):
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(
            home,
            'config',
            '[profile dev]\n' + DAEMON_SETTING + 'credential_storage = file\n',
        )
        real = ConfigFileWriter.update_config

        def update_config(writer, values, path, *args, **kwargs):
            if values.get('__section__') == 'ci':
                raise OSError('No space left on device')
            return real(writer, values, path, *args, **kwargs)

        with mock.patch.object(
            ConfigFileWriter, 'update_config', update_config
        ):
            run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 253
        assert run.out.startswith("Moved profile 'dev' to files")
        assert run.err.endswith(
            "No space left on device. Imported: 'dev'. Not imported: 'ci'. "
            'Fix that, then run this command again with a CSV of only the '
            'rows not imported.\n'
        )
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = file\n'
        )
        assert removal_waits(fake) in run.err


class TestMoveBackChecks:
    CONFIG = '[profile dev]\n' + DAEMON_SETTING + 'credential_storage = file\n'

    @pytest.fixture(autouse=True)
    def given(self, fake, home):
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, 'config', self.CONFIG)

    def test_keys_written_where_the_session_doesnt_read_keep_the_copy(
        self, fake, home, capsys, monkeypatch, tmp_path
    ):
        # The upstream write expands ~ only, so a literal $HOME folder
        # gets the keys while the session reads the real file.
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(
            'AWS_SHARED_CREDENTIALS_FILE', '$HOME/.aws/credentials'
        )
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 1
        assert run.err == (
            "Profile 'dev' still uses keys.dev in the credential daemon, "
            f"which keeps it: {home}/credentials [dev] doesn't have the keys "
            f'from the CSV, which went to {tmp_path}/$HOME/.aws/credentials. '
            'Remove them from that file, and set AWS_SHARED_CREDENTIALS_FILE '
            'to a path with no environment variables. To move it to files, '
            'run aws configure --profile dev.\n'
        )
        assert fake.credential('keys.dev') is not None
        assert read(home, 'config') == self.CONFIG

    def test_a_temporary_key_id_is_refused(self, fake, home, capsys):
        write(
            home,
            'config',
            '[profile tmp]\n' + DAEMON_SETTING + 'credential_storage = file\n',
        )
        run = import_csv(fake, capsys, 'tmp')
        assert run.rc == 253
        assert run.err == error(
            "Not imported: Profile 'tmp' can't move to files with a "
            'temporary access key ID from the CSV, which has no session '
            'token for it. To move it to files, run aws configure --profile '
            'tmp.\nNothing was imported.'
        )
        assert fake.credential('keys.dev') is not None
        assert read(home, 'credentials') == ''

    def test_an_old_session_token_keeps_the_copy(self, fake, home, capsys):
        write(home, 'credentials', '[dev]\naws_session_token = oldtoken\n')
        run = import_csv(fake, capsys, 'dev')
        assert run.rc == 1
        assert (
            '~/.aws/credentials [dev] also has an old session token, which '
            'would be sent with the new keys. Remove it from there.'
        ) in run.err
        assert run.err.endswith(
            "The new keys are in the files. Once that's fixed, remove "
            'credential_daemon = keys.dev from ~/.aws/config yourself; '
            'keys.dev stays in the credential daemon.\n'
        )
        assert fake.credential('keys.dev') is not None
        assert read(home, 'config') == self.CONFIG

    @skip_if_root('root writes read-only files')
    def test_a_config_that_cant_be_written_keeps_the_copy(
        self, fake, home, capsys
    ):
        (home / 'config').chmod(0o400)
        try:
            run = import_csv(fake, capsys, 'dev')
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 1
        assert run.err.startswith(
            "Profile 'dev' still uses keys.dev in the credential daemon, "
            'which keeps it: '
        )
        assert run.err.endswith(
            "The new keys are in the files. Once that's fixed, remove "
            'credential_daemon = keys.dev from ~/.aws/config yourself; '
            'keys.dev stays in the credential daemon.\n'
        )
        assert fake.credential('keys.dev') is not None
        assert read(home, 'credentials') == DEV_IN_FILES

    def test_two_profiles_moving_off_one_credential_remove_it(
        self, fake, home, capsys
    ):
        write(
            home,
            'config',
            self.CONFIG
            + '[profile ci]\n'
            + DAEMON_SETTING
            + 'credential_storage = file\n',
        )
        run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 1
        # dev moves first, while ci still names it.
        assert run.err == (
            "Note: keys.dev stays in the credential daemon: profile 'ci' "
            'still uses it.\n' + removal_waits(fake)
        )
        assert run.out.endswith(
            "Moved profile 'ci' to files: its keys are in "
            '~/.aws/credentials.\n'
            'Successfully imported 2 profile(s)\n'
        )

    def test_a_daemon_setting_the_write_leaves_keeps_the_shared_credential(
        self, fake, home, capsys
    ):
        # The writer matches key names in lowercase only, so dev's daemon
        # setting stays: ci's move must not remove what dev still uses.
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        config = (
            '[profile dev]\nCREDENTIAL_DAEMON = keys.dev\n'
            'credential_storage = file\n'
            '[profile ci]\n' + DAEMON_SETTING + 'credential_storage = file\n'
        )
        write(home, 'config', config)
        run = import_csv(fake, capsys, 'dev', 'ci')
        assert run.rc == 1
        assert fake.credential('keys.dev') is not None
        assert 'credential/remove' not in [m for m, _ in fake.calls]
        assert "profile 'dev' still uses it" in run.err

    def test_the_default_profiles_own_section_loses_the_daemon_setting(
        self, fake, home, capsys
    ):
        fake.seed('keys.default', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(
            home,
            'config',
            '[profile default]\nregion = us-west-2\n'
            'credential_daemon = keys.default\ncredential_storage = file\n',
        )
        rows = (
            'User name,Access key ID,Secret access key\n'
            f'default,{DEV_ID},{DEV_SECRET}\n'
        )
        run = import_csv(fake, capsys, text=rows)
        assert (run.rc, run.err) == (1, removal_waits(fake, 'keys.default'))
        assert read(home, 'config') == (
            '[profile default]\nregion = us-west-2\n'
            'credential_storage = file\n'
        )
        assert fake.credential('keys.default') is not None
