# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import dataclasses
import socket

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.exceptions import (
    ConfigParseError,
    CredentialDaemonUnsupportedPlatformError,
)
from botocore.session import Session

from awscli.customizations.configure.set import ConfigureSetCommand
from awscli.customizations.credential_daemon.advice import (
    keys_advice,
    sign_in_again_advice,
)
from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.keys import profile_keys
from awscli.customizations.credential_daemon.names import CLI_TAGS
from tests import mock
from tests.functional.credential_daemon.keys_helpers import (
    assert_keys_not_stored,
    assert_keys_stored,
    stored_keys,
)
from tests.functional.credential_daemon.test_configure_existing_profile import (  # noqa: E501
    DAEMON_SETTING,
    DEVICE,
    GLOBALS,
    NEW_ID,
    NEW_SECRET,
    NOT_STORED,
    OLD_PAIR,
    STORED,
    ReadOnlyWriter,
    bootstraps,
    configure,
    error,
    new_pair,
    no_metadata,  # noqa: F401
    read,
    write,
)
from tests.utils.credential_daemon import (
    DEFAULT_IAM_USER_PRINCIPAL,
    KIND_IAM_USER,
    KIND_LOGIN,
)
from tests.utils.credential_daemon.skips import (
    skip_if_header_ends_at_first_bracket,
    skip_if_root,
)

pytestmark = pytest.mark.usefixtures('no_metadata')


@pytest.fixture
def home(home_aws_dir):
    # Not readable by others, so there's no permissions warning.
    (home_aws_dir / 'credentials').chmod(0o600)
    return home_aws_dir


REPLACED = "Replaced the keys for profile 'dev' in the credential daemon.\n"
AGAIN = (
    'After you approve, run this command again with the same keys and '
    'region {}.'
)
OTHER_IAM_USER = 'arn:aws:iam::123456789012:user/bob'
MOVED = "Moved profile 'dev' to files: its keys are in ~/.aws/credentials.\n"
NEW_KEYS_IN_FILES = (
    f'[dev]\naws_access_key_id = {NEW_ID}\n'
    f'aws_secret_access_key = {NEW_SECRET}\n'
)


def removal_waits(fake, name='keys.dev'):
    # What aws configure prints when the credential daemon holds the remove
    # of name for approval, as it holds every remove.
    (request_id,) = fake.approval_requests()
    return (
        f'To remove {name} from the credential daemon, approve it:\n'
        f'  sudo creds request approve {request_id}\n'
        f'{name} stays in the credential daemon until you approve. No '
        'profile uses it.\n'
    )


def calls(fake, method):
    return [p for m, p in fake.calls if m == method]


def set_storage_file():
    rc = ConfigureSetCommand(Session(profile='dev'))(
        ['credential_storage', 'file'], GLOBALS
    )
    assert rc == 0


DAEMON_SETTING_SECTIONS = [
    # The section as written, the profile, and the section aws configure
    # writes to.
    ('profile  ci', 'ci', 'profile ci'),
    ('profiles ci', 'ci', 'profile ci'),
    ('profile "my dev"', 'my dev', "profile 'my dev'"),
    ('profile default', 'default', 'default'),
]


def section_refused(header, profile, target):
    return (
        f"Profile '{profile}' is in ~/.aws/config [{header}], but aws "
        f'configure writes it to [{target}], which would then be the only '
        f'section used. Rename [{header}] to [{target}], then run the '
        'command again.'
    )


class TestDaemonSettingInASectionAwsConfigureDoesNotWrite:
    """credential_daemon in a section aws configure doesn't write to: a
    replace is refused before anything is sent, as the config write would
    add aws configure's section after it and hide the daemon setting."""

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'header, profile, target', DAEMON_SETTING_SECTIONS
    )
    def test_a_replace_is_refused(
        self, fake, home, capsys, header, profile, target
    ):
        fake.seed(
            'keys.ci',
            kind=KIND_IAM_USER,
            tags=CLI_TAGS,
            principal=DEFAULT_IAM_USER_PRINCIPAL,
        )
        before = stored_keys(fake, 'keys.ci')
        config = (
            f'[{header}]\nregion = us-west-2\ncredential_daemon = keys.ci\n'
        )
        write(home, 'config', config)
        run = configure(fake, capsys, profile=profile, **new_pair())
        assert run.rc == 253
        assert run.out == ''
        assert run.err == error(section_refused(header, profile, target))
        assert stored_keys(fake, 'keys.ci') == before
        assert calls(fake, 'credential/bootstrap') == []
        assert read(home, 'config') == config
        assert read(home, 'credentials') == ''

    @pytest.mark.parametrize(
        'header, profile, target', DAEMON_SETTING_SECTIONS
    )
    def test_a_move_back_to_files_is_not_refused(
        self, fake, home, capsys, header, profile, target
    ):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(
            home,
            'config',
            f'[{header}]\ncredential_daemon = keys.ci\n'
            'credential_storage = file\n',
        )
        run = configure(fake, capsys, profile=profile, **new_pair())
        # Exit 1 only for the remove that waits for approval.
        assert run.rc == 1
        assert run.err == removal_waits(fake, 'keys.ci')
        assert 'credential_daemon' not in read(home, 'config')
        assert NEW_SECRET in read(home, 'credentials')
        assert fake.credential('keys.ci') is not None


class TestReplace:
    """A profile with credential_daemon = keys.dev, the CLI's keys, and
    daemon storage: aws configure replaces the keys there."""

    CONFIG = '[profile dev]\nregion = us-west-2\n' + DAEMON_SETTING

    @pytest.fixture(autouse=True)
    def given(self, fake, home):
        # The seed records a role, not the IAM user STS names for the new
        # keys, so a replace waits for approval.
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, 'config', self.CONFIG)

    def test_the_replace_waits_for_approval_and_writes_nothing(
        self, fake, home, capsys
    ):
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert run.question is None
        assert run.err.startswith(
            error(
                "approval required: replace existing credential 'keys.dev' "
            )[:-1]
        )
        assert f'iam-user (access key {NEW_ID})' in run.err
        assert run.err.endswith(f'\n{AGAIN.format("us-west-2")}\n')
        assert_keys_not_stored(fake, (NEW_ID, NEW_SECRET))
        assert read(home, 'config') == self.CONFIG
        assert read(home, 'credentials') == ''

    def test_the_approval_names_a_region_typed_on_this_run(
        self, fake, home, capsys
    ):
        # The typed region isn't saved while the replace waits, and the
        # credential daemon approves only the same region again.
        run = configure(fake, capsys, **new_pair(region='eu-west-1'))
        assert run.rc == 253
        assert run.err.endswith(f'\n{AGAIN.format("eu-west-1")}\n')
        assert read(home, 'config') == self.CONFIG
        fake.approve()
        # Enter at the region prompt sends us-west-2, another request.
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert run.err.endswith(f'\n{AGAIN.format("us-west-2")}\n')
        assert_keys_not_stored(fake, (NEW_ID, NEW_SECRET))
        run = configure(fake, capsys, **new_pair(region='eu-west-1'))
        assert run.rc == 0
        assert_keys_stored(fake, (NEW_ID, NEW_SECRET))

    def test_the_same_keys_after_approval_replace_them(
        self, fake, home, capsys
    ):
        configure(fake, capsys, **new_pair())
        fake.approve()
        run = configure(fake, capsys, **new_pair())
        assert (run.rc, run.out) == (0, REPLACED)
        assert_keys_stored(fake, (NEW_ID, NEW_SECRET))
        assert fake.credential('keys.dev').tags == CLI_TAGS
        assert read(home, 'config') == self.CONFIG
        assert read(home, 'credentials') == ''

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'recorded, new_user',
        [
            (DEFAULT_IAM_USER_PRINCIPAL, OTHER_IAM_USER),
            (None, DEFAULT_IAM_USER_PRINCIPAL),
        ],
        ids=['another-user', 'no-record'],
    )
    def test_the_replace_waits_for_approval_unless_the_same_user(
        self, fake, home, capsys, recorded, new_user
    ):
        # No record: keys stored before the credential daemon recorded
        # whose they are.
        fake.seed(
            'keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS, principal=recorded
        )
        fake.iam_user_principal = new_user
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert run.err.endswith(f'\n{AGAIN.format("us-west-2")}\n')
        assert len(fake.approval_requests()) == 1
        assert stored_keys(fake) != (NEW_ID, NEW_SECRET)
        assert read(home, 'config') == self.CONFIG

    def test_the_keys_advice_names_this_command(self, fake, home, capsys):
        assert keys_advice('dev') == (
            'Run aws configure --profile dev to enter its keys again. To use '
            'an MFA device with them, set mfa_serial first.'
        )

    @pytest.mark.fake_only
    def test_temporary_keys_are_refused(self, fake, home, capsys):
        run = configure(
            fake,
            capsys,
            aws_access_key_id='ASIAEXAMPLE',
            aws_secret_access_key=NEW_SECRET,
            aws_session_token='token',
        )
        assert run.rc == 253
        assert run.err == error(
            "Profile 'dev' uses keys in the credential daemon "
            "(credential_daemon = keys.dev), which doesn't take temporary "
            'keys. To keep them in files, run aws configure set '
            'credential_storage file --profile dev and then run this '
            'command again.'
        )
        assert bootstraps(fake) == []
        assert read(home, 'credentials') == ''

    def test_temporary_keys_name_storage_in_the_credentials_file(
        self, fake, home, capsys
    ):
        # aws configure set would write ~/.aws/config, which this section
        # overrides.
        write(home, 'credentials', '[dev]\ncredential_storage = daemon\n')
        run = configure(
            fake,
            capsys,
            aws_access_key_id='ASIAEXAMPLE',
            aws_secret_access_key=NEW_SECRET,
            aws_session_token='token',
        )
        assert run.rc == 253
        assert run.err.endswith(
            'To keep them in files, set credential_storage = file in '
            '~/.aws/credentials [dev], then run this command again.\n'
        )

    def test_another_profile_that_names_it_gets_the_new_keys(
        self, fake, home, capsys
    ):
        write(home, 'config', self.CONFIG + '[profile ci]\n' + DAEMON_SETTING)
        configure(fake, capsys, **new_pair())
        fake.approve()
        run = configure(fake, capsys, **new_pair())
        assert (run.rc, run.out) == (0, REPLACED)
        assert run.err == (
            "Note: profile 'ci' uses keys.dev too, so it gets these keys.\n"
        )

    def test_temporary_keys_under_the_variable_name_it(
        self, fake, home, capsys
    ):
        run = configure(
            fake,
            capsys,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            aws_access_key_id='ASIAEXAMPLE',
            aws_secret_access_key=NEW_SECRET,
            aws_session_token='token',
        )
        assert run.rc == 253
        assert run.err.endswith(
            'To keep them in files, run this command again with '
            'AWS_CREDENTIAL_STORAGE=file.\n'
        )

    @pytest.mark.parametrize(
        'values',
        [
            {'aws_secret_access_key': NEW_SECRET},
            {'aws_access_key_id': NEW_ID},
        ],
    )
    def test_one_key_is_refused(self, fake, home, capsys, values):
        run = configure(fake, capsys, **values)
        assert run.rc == 253
        assert run.err == error(
            "To store keys for profile 'dev' in the credential daemon, "
            'enter both the access key ID and the secret access key.'
        )
        assert read(home, 'credentials') == ''

    @pytest.mark.fake_only
    def test_daemon_down_writes_nothing(self, fake, home, capsys):
        fake.stop()
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert run.err.endswith(f' Then try again. {NOT_STORED}\n')
        assert read(home, 'config') == self.CONFIG
        assert read(home, 'credentials') == ''

    def test_where_it_doesnt_run_writes_nothing(self, fake, home, capsys):
        unsupported = CredentialDaemonUnsupportedPlatformError(
            error_msg='Not here.'
        )
        with mock.patch.object(
            CredentialDaemonClient,
            'list_credentials',
            side_effect=unsupported,
        ):
            run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        # The text other commands give there: it names the profile and
        # how to use files.
        assert run.err.startswith(
            error(
                "The credential daemon isn't available on this platform, so "
                "profile 'dev'"
            )[:-1]
        )
        assert NOT_STORED not in run.err
        assert read(home, 'credentials') == ''


class TestReplaceTheSameUsersKeys:
    """keys.dev records the IAM user STS names for the new keys, and its
    settings are the profile's."""

    # us-west-2 is also the region a real credential daemon's seed stores.
    CONFIG = TestReplace.CONFIG

    @pytest.fixture(autouse=True)
    def given(self, fake, home):
        fake.seed(
            'keys.dev',
            kind=KIND_IAM_USER,
            tags=CLI_TAGS,
            principal=DEFAULT_IAM_USER_PRINCIPAL,
        )
        write(home, 'config', self.CONFIG)

    def test_the_same_users_new_keys_replace_them_with_no_approval(
        self, fake, home, capsys
    ):
        # Rotation: STS names the user keys.dev records for the new keys.
        run = configure(fake, capsys, **new_pair())
        assert (run.rc, run.out) == (0, REPLACED)
        assert_keys_stored(fake, (NEW_ID, NEW_SECRET))
        assert fake.credential('keys.dev').tags == CLI_TAGS
        assert read(home, 'config') == self.CONFIG
        assert read(home, 'credentials') == ''

    def test_the_same_users_keys_with_another_region_wait_for_approval(
        self, fake, home, capsys
    ):
        # Stored with us-west-2, so its settings are on record.
        assert configure(fake, capsys, **new_pair()).rc == 0
        run = configure(fake, capsys, **new_pair(region='eu-west-1'))
        assert run.rc == 253
        assert run.err.endswith(f'\n{AGAIN.format("eu-west-1")}\n')
        assert len(fake.approval_requests()) == 1
        assert read(home, 'config') == self.CONFIG


@pytest.mark.fake_only
class TestReplaceWithDevice:
    def test_a_device_set_after_the_store_is_stored_with_new_keys(
        self, fake, home, capsys
    ):
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(
            home,
            'config',
            f'[profile dev]\nmfa_serial = {DEVICE}\n{DAEMON_SETTING}',
        )
        configure(fake, capsys, **new_pair())
        fake.approve()
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 0
        assert run.out == (
            "Replaced the keys for profile 'dev' in the credential daemon "
            f'with MFA device {DEVICE}.\n'
            'To start an MFA session: aws configure mfa-login --profile dev\n'
        )
        assert fake.credential('keys.dev').mfa_serial == DEVICE


class TestDaemonSettingToAMissingName:
    def test_the_keys_are_stored_under_that_name(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\n' + DAEMON_SETTING)
        run = configure(fake, capsys, **new_pair())
        assert (run.rc, run.out) == (0, STORED)
        assert_keys_stored(fake, (NEW_ID, NEW_SECRET))
        assert fake.credential('keys.dev').tags == CLI_TAGS
        assert read(home, 'config') == '[profile dev]\n' + DAEMON_SETTING
        assert read(home, 'credentials') == ''

    def test_old_keys_in_the_files_stay_with_a_note(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\n' + DAEMON_SETTING)
        write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
        run = configure(fake, capsys, **new_pair())
        assert (run.rc, run.out) == (0, STORED)
        assert run.err == (
            'Note: ~/.aws/credentials [dev] still has aws_access_key_id and '
            "aws_secret_access_key, which the CLI doesn't use. Remove them if "
            'nothing else uses them.\n'
        )
        assert read(home, 'credentials') == f'[dev]\n{OLD_PAIR}'

    def test_the_sign_in_again_advice_names_this_command(self):
        assert sign_in_again_advice('dev') == (
            'Run aws login --profile dev to sign in again, or run aws '
            'configure --profile dev to enter its keys again.'
        )


@pytest.mark.fake_only
class TestNotTheCLIsKeys:
    def test_a_sign_in_is_refused(self, fake, home, capsys):
        fake.seed('login.dev', kind=KIND_LOGIN, tags=CLI_TAGS)
        write(home, 'config', '[profile dev]\ncredential_daemon = login.dev\n')
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert run.err == error(
            "Profile 'dev' signs in through the credential daemon "
            "(credential_daemon = login.dev), and access keys can't replace "
            'a sign-in. To use keys for it, remove credential_daemon from '
            'the profile, then run this command again.'
        )
        assert bootstraps(fake) == []
        assert read(home, 'credentials') == ''

    def test_another_tools_keys_are_refused(self, fake, home, capsys):
        fake.seed('keys.dev', kind=KIND_IAM_USER)
        write(home, 'config', '[profile dev]\n' + DAEMON_SETTING)
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert run.err == error(
            "Profile 'dev' uses access keys that another tool stored in the "
            'credential daemon (credential_daemon = keys.dev), so the AWS '
            "CLI doesn't replace them. Replace them with that tool, or run "
            'aws configure --profile NEW-NAME to store the keys in a new '
            'profile.'
        )
        assert bootstraps(fake) == []


class TestMoveBackToFiles:
    """credential_storage = file on a profile with credential_daemon:
    aws configure moves it back to files."""

    @pytest.fixture(autouse=True)
    def given(self, fake, home):
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, 'config', '[profile dev]\n' + DAEMON_SETTING)
        set_storage_file()

    def test_the_keys_go_to_files_and_the_old_copy_is_removed_once_approved(
        self, fake, home, capsys
    ):
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 1
        assert run.out == MOVED
        assert run.err == removal_waits(fake)
        assert fake.credential('keys.dev') is not None
        fake.approve()
        assert fake.credential('keys.dev') is None
        assert bootstraps(fake) == []
        assert read(home, 'credentials') == NEW_KEYS_IN_FILES
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = file\n'
        )

    def test_temporary_keys_move_back_too(self, fake, home, capsys):
        run = configure(
            fake,
            capsys,
            aws_access_key_id='ASIAEXAMPLE',
            aws_secret_access_key=NEW_SECRET,
            aws_session_token='token',
        )
        assert run.rc == 1
        assert run.out == MOVED
        assert run.err == removal_waits(fake)
        assert 'aws_session_token = token' in read(home, 'credentials')
        assert DAEMON_SETTING not in read(home, 'config')

    @pytest.mark.fake_only
    def test_a_failed_removal_exits_1(self, fake, home, capsys):
        fake.fail_next('credential/remove', 'INTERNAL', 'busy')
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 1
        assert run.out == MOVED
        assert run.err == (
            "Couldn't remove keys.dev from the credential daemon: busy "
            "(INTERNAL). It's "
            'still there, and no profile uses it.\n'
        )

    @pytest.mark.fake_only
    def test_another_profile_that_names_it_keeps_it(self, fake, home, capsys):
        write(
            home,
            'config',
            '[profile dev]\ncredential_storage = file\n'
            + DAEMON_SETTING
            + '[profile ci]\n'
            + DAEMON_SETTING,
        )
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 0
        assert run.out == MOVED
        assert run.err == (
            "Note: keys.dev stays in the credential daemon: profile 'ci' "
            'still uses it.\n'
        )
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/list') == []

    def test_a_setting_tools_skip_doesnt_keep_it(self, fake, home, capsys):
        # [profile ci] has only sso_session, so tools skip its
        # credential_daemon and keys.dev has no other user.
        write(
            home,
            'config',
            '[profile dev]\ncredential_storage = file\n'
            + DAEMON_SETTING
            + '[profile ci]\nsso_session = acme\n'
            + DAEMON_SETTING
            + '[sso-session acme]\nsso_start_url = https://acme\n'
            'sso_region = us-east-1\n',
        )
        run = configure(fake, capsys, **new_pair())
        assert run.err == removal_waits(fake)
        fake.approve()
        assert fake.credential('keys.dev') is None

    @pytest.mark.fake_only
    def test_an_uninstalled_credential_daemon_keeps_it_and_exits_0(
        self, fake, home, capsys
    ):
        fake.stop()
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 0
        assert run.out == MOVED
        assert run.err.startswith('Note: no credential daemon is running at ')
        assert (
            "so its old copy of the keys for profile 'dev' wasn't cleared"
        ) in run.err
        assert read(home, 'credentials') == NEW_KEYS_IN_FILES
        assert DAEMON_SETTING not in read(home, 'config')
        assert fake.credential('keys.dev') is not None

    def test_where_it_doesnt_run_the_move_stands_and_exits_0(
        self, fake, home, capsys
    ):
        with mock.patch(
            'awscli.customizations.credential_daemon.command.'
            'credential_daemon_runs_here',
            return_value=False,
        ):
            run = configure(fake, capsys, **new_pair())
        assert run.rc == 0
        assert run.out == MOVED
        assert run.err.startswith(
            "warning: profile 'dev' moved to ~/.aws/credentials."
        )
        assert fake.credential('keys.dev') is not None

    @pytest.mark.fake_only
    def test_keys_written_where_the_session_doesnt_read_keep_the_copy(
        self, fake, home, capsys, monkeypatch, tmp_path
    ):
        # The write expands ~ only, so a literal $HOME folder under the
        # current one gets the keys while the session reads the real file.
        cwd = tmp_path / 'cwd'
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        monkeypatch.setenv(
            'AWS_SHARED_CREDENTIALS_FILE', '$HOME/.aws/credentials'
        )
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 1
        assert run.out == ''
        assert run.err == (
            "Profile 'dev' still uses keys.dev in the credential daemon, "
            f'which keeps it: {home}/credentials [dev] doesn\'t have the new '
            f'keys, which went to {cwd}/$HOME/.aws/credentials. Remove them '
            'from that file, and set AWS_SHARED_CREDENTIALS_FILE to a path '
            'with no environment variables. To move it to files, run aws '
            'configure --profile dev.\n'
        )
        assert (cwd / '$HOME' / '.aws' / 'credentials').read_text() == (
            NEW_KEYS_IN_FILES
        )
        assert read(home, 'config') == (
            '[profile dev]\n' + DAEMON_SETTING + 'credential_storage = file\n'
        )
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []

    @pytest.mark.fake_only
    def test_an_old_token_next_to_the_new_keys_keeps_the_copy(
        self, fake, home, capsys
    ):
        # aws configure removes an old aws_session_token, not the older
        # aws_security_token name, which the session would still send.
        write(home, 'credentials', '[dev]\naws_security_token = old\n')
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 1
        assert (
            "Profile 'dev' still uses keys.dev in the credential daemon, "
            'which keeps it: ~/.aws/credentials [dev] also has an old '
            'session token, which would be sent with the new keys. Remove it '
            "from there. The new keys are in the files. Once that's fixed, "
            'remove credential_daemon = keys.dev from ~/.aws/config '
            'yourself; keys.dev stays in the credential daemon.'
        ) in run.err
        assert DAEMON_SETTING in read(home, 'config')
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []

    @pytest.mark.fake_only
    def test_an_old_token_ahead_of_a_new_one_keeps_the_copy(
        self, fake, home, capsys
    ):
        # Temporary keys with a new aws_session_token: the session reads
        # aws_security_token first, so the old one would still be sent.
        write(home, 'credentials', '[dev]\naws_security_token = old\n')
        run = configure(
            fake,
            capsys,
            aws_access_key_id='ASIAEXAMPLE',
            aws_secret_access_key=NEW_SECRET,
            aws_session_token='new',
        )
        assert run.rc == 1
        assert (
            '~/.aws/credentials [dev] also has an old session token, which '
            'would be sent with the new keys.'
        ) in run.err
        assert DAEMON_SETTING in read(home, 'config')
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []

    @pytest.mark.fake_only
    def test_an_old_token_ahead_of_the_kept_one_keeps_the_copy(
        self, fake, home, capsys
    ):
        # No token typed: aws configure shows and keeps aws_session_token
        # only, but the session would send the old aws_security_token.
        write(
            home,
            'credentials',
            '[dev]\naws_security_token = old\naws_session_token = kept\n',
        )
        run = configure(
            fake,
            capsys,
            aws_access_key_id='ASIAEXAMPLE',
            aws_secret_access_key=NEW_SECRET,
        )
        assert run.rc == 1
        assert 'also has an old session token' in run.err
        assert DAEMON_SETTING in read(home, 'config')
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []

    def test_files_that_cant_be_read_again_keep_the_copy(
        self, fake, home, capsys
    ):
        # Such as a file edited into something the session can't parse
        # just after the write.
        with mock.patch.object(
            profile_keys, 'reread', side_effect=ConfigParseError(path='x')
        ):
            run = configure(fake, capsys, **new_pair())
        assert run.rc == 1
        assert run.err.startswith(
            "Profile 'dev' still uses keys.dev in the credential daemon, "
            "which keeps it: the AWS CLI couldn't read the files again"
        )
        assert run.err.endswith(
            "The new keys are in the files. Once that's fixed, remove "
            'credential_daemon = keys.dev from ~/.aws/config yourself; '
            'keys.dev stays in the credential daemon.\n'
        )
        assert DAEMON_SETTING in read(home, 'config')
        assert fake.credential('keys.dev') is not None

    @pytest.mark.fake_only
    def test_a_config_file_that_cant_be_written_keeps_the_copy(
        self, fake, home, capsys
    ):
        # The keys are in ~/.aws/credentials, but credential_daemon can't
        # be removed: running aws configure again with the same keys would
        # change nothing, so the message doesn't say to.
        run = configure(fake, capsys, writer=ReadOnlyWriter(), **new_pair())
        assert run.rc == 1
        assert run.err == (
            "Profile 'dev' still uses keys.dev in the credential daemon, "
            'which keeps it: [Errno 13] Permission denied. The new keys are '
            "in the files. Once that's fixed, remove credential_daemon = "
            'keys.dev from ~/.aws/config yourself; keys.dev stays in the '
            'credential daemon.\n'
        )
        assert read(home, 'credentials') == NEW_KEYS_IN_FILES
        assert DAEMON_SETTING in read(home, 'config')
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []

    @pytest.mark.fake_only
    @skip_if_root('root writes read-only files')
    def test_a_read_only_config_file_keeps_the_copy_and_exits_1(
        self, fake, home, capsys
    ):
        # aws configure's own config write fails after the keys went to
        # ~/.aws/credentials: running it again with the same keys changes
        # nothing, so the message says to remove credential_daemon instead.
        config = read(home, 'config')
        (home / 'config').chmod(0o444)
        try:
            run = configure(fake, capsys, **new_pair())
        finally:
            (home / 'config').chmod(0o644)
        assert run.rc == 1
        assert run.out == ''
        assert run.err == (
            "Profile 'dev' still uses keys.dev in the credential daemon, "
            'which keeps it: [Errno 13] Permission denied: '
            f"'{home / 'config'}'. The new keys are in the files. Once "
            "that's fixed, remove credential_daemon = keys.dev from "
            '~/.aws/config yourself; keys.dev stays in the credential '
            'daemon.\n'
        )
        assert read(home, 'credentials') == NEW_KEYS_IN_FILES
        assert read(home, 'config') == config
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []

    @pytest.mark.fake_only
    @skip_if_root('root writes read-only files')
    def test_a_read_only_config_file_names_a_token_left_too(
        self, fake, home, capsys
    ):
        # aws configure leaves aws_security_token next to the new keys, so
        # removing credential_daemon alone wouldn't give working keys: the
        # message names the token.
        write(home, 'credentials', '[dev]\naws_security_token = old\n')
        (home / 'config').chmod(0o444)
        try:
            run = configure(fake, capsys, **new_pair())
        finally:
            (home / 'config').chmod(0o644)
        assert run.rc == 1
        assert run.err.startswith(
            "Profile 'dev' still uses keys.dev in the credential daemon, "
            'which keeps it: '
        )
        assert '~/.aws/credentials [dev] also has an old' in run.err
        assert 'Permission denied' not in run.err
        assert DAEMON_SETTING in read(home, 'config')
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []

    def test_the_default_profile_in_profile_default_moves(
        self, fake, home, capsys
    ):
        fake.seed('keys.default', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(
            home,
            'config',
            '[profile default]\ncredential_storage = file\n'
            'credential_daemon = keys.default\n',
        )
        run = configure(fake, capsys, profile='default', **new_pair())
        assert run.rc == 1
        assert run.err == removal_waits(fake, 'keys.default')
        assert 'credential_daemon' not in read(home, 'config')
        assert fake.credential('keys.default') is not None

    @pytest.mark.fake_only
    def test_a_credentials_file_daemon_setting_is_refused_first(
        self, fake, home, capsys
    ):
        write(home, 'config', '[profile dev]\ncredential_storage = file\n')
        write(home, 'credentials', '[dev]\n' + DAEMON_SETTING)
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert 'sets credential_daemon in ~/.aws/credentials' in run.err
        assert read(home, 'credentials') == '[dev]\n' + DAEMON_SETTING
        assert fake.calls == []

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'values',
        [
            {'aws_secret_access_key': NEW_SECRET},
            # Temporary, but no secret: no usable pair in the files.
            {'aws_access_key_id': 'ASIAEXAMPLE', 'aws_session_token': 't'},
        ],
    )
    def test_one_key_is_refused(self, fake, home, capsys, values):
        run = configure(fake, capsys, **values)
        assert run.rc == 253
        assert run.err == error(
            "To move profile 'dev' to files, enter both the access key ID "
            'and the secret access key.'
        )
        assert read(home, 'credentials') == ''
        assert fake.calls == []

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'config',
        [
            # The session reads the key in any case; the writer doesn't
            # match it.
            '[profile dev]\ncredential_storage = file\n'
            'CREDENTIAL_DAEMON = keys.dev\n',
            # The writer edits the first header it matches.
            pytest.param(
                '[profile dev]]\nregion = x\n'
                '[profile dev]\ncredential_storage = file\n' + DAEMON_SETTING,
                marks=skip_if_header_ends_at_first_bracket,
            ),
        ],
    )
    def test_a_daemon_setting_the_write_leaves_keeps_the_credential(
        self, fake, home, capsys, config
    ):
        write(home, 'config', config)
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 1
        assert run.out == ''
        assert run.err == (
            "Profile 'dev' still uses the credential daemon: the AWS CLI "
            "couldn't remove credential_daemon = keys.dev from "
            '~/.aws/config. Remove that line yourself; keys.dev stays in the '
            'credential daemon, and the new keys are in the files.\n'
        )
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []

    @pytest.mark.fake_only
    def test_a_refused_daemon_setting_the_write_leaves_keeps_the_credential(
        self, fake, home, capsys
    ):
        # Such as credential_daemon = keys.dev next to a role_arn written by
        # something else between the question and the check.
        write(
            home,
            'config',
            '[profile dev]\ncredential_storage = file\n' + DAEMON_SETTING,
        )
        reread = profile_keys.reread

        def with_role_arn(facts):
            now = reread(facts)
            config = {
                **(now.config or {}),
                'credential_daemon': 'keys.dev',
                'role_arn': 'arn:aws:iam::111122223333:role/Admin',
            }
            return dataclasses.replace(now, config=config)

        with mock.patch.object(profile_keys, 'reread', with_role_arn):
            run = configure(fake, capsys, **new_pair())
        assert run.rc == 1
        assert "Profile 'dev' still uses the credential daemon" in run.err
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []


class TestMoveBackKeepsWhatIsntTheCLIs:
    @pytest.mark.parametrize(
        'name, kind, tags',
        [
            ('login.dev', KIND_LOGIN, CLI_TAGS),
            # Another tool's keys, or a store stopped before its tag.
            ('keys.dev', KIND_IAM_USER, None),
        ],
    )
    def test_it_stays_with_a_note(self, fake, home, capsys, name, kind, tags):
        fake.seed(name, kind=kind, tags=tags)
        write(
            home,
            'config',
            f'[profile dev]\ncredential_storage = file\ncredential_daemon = {name}\n',
        )
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 0
        assert run.out == (
            "Moved profile 'dev' to files: its keys are in "
            '~/.aws/credentials.\n'
        )
        assert run.err == f'Note: {name} stays in the credential daemon.\n'
        assert fake.credential(name) is not None
        assert read(home, 'credentials') == NEW_KEYS_IN_FILES


class TestTakenName:
    """A profile with no credential_daemon whose keys go to the credential
    daemon, while keys.dev is already there."""

    def test_the_clis_keys_left_after_a_move_are_replaced(
        self, fake, home, capsys
    ):
        # keys.dev stayed when its removal waited for an approval, and no
        # profile names it.
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, 'config', '[profile dev]\ncredential_storage = daemon\n')
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert run.err.endswith(f'\n{AGAIN.format("us-east-1")}\n')
        assert DAEMON_SETTING not in read(home, 'config')
        fake.approve()
        run = configure(fake, capsys, **new_pair())
        assert (run.rc, run.out) == (0, REPLACED)
        assert_keys_stored(fake, (NEW_ID, NEW_SECRET))
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = daemon\n' + DAEMON_SETTING
        )

    @pytest.mark.fake_only
    @pytest.mark.parametrize('stored', [True, False])
    def test_a_name_another_profile_uses_is_refused(
        self, fake, home, capsys, stored
    ):
        # Whether or not the credential daemon has it yet, storing it would
        # switch ci to dev's keys.
        if stored:
            fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, 'config', '[profile ci]\n' + DAEMON_SETTING)
        run = configure(
            fake,
            capsys,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            **new_pair(),
        )
        assert run.rc == 253
        if stored:
            taken = (
                "The credential daemon already has a credential named "
                "'keys.dev' (used by profile 'ci')."
            )
        else:
            taken = (
                "Profile 'ci' already uses the name 'keys.dev' in the "
                'credential daemon.'
            )
        assert run.err == error(f'{taken} Use another profile name.')
        assert bootstraps(fake) == []

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'skipped',
        ['sso_session = acme\n', 'role_arn = arn:aws:iam::1:role/x\n'],
        ids=['sso-without-role', 'role-arn'],
    )
    def test_a_setting_tools_skip_doesnt_take_the_name(
        self, fake, home, capsys, skipped
    ):
        # Tools never read ci's credential_daemon, so it doesn't use
        # keys.dev, and dev can store there.
        write(
            home,
            'config',
            '[profile ci]\n'
            + skipped
            + DAEMON_SETTING
            + '[sso-session acme]\nsso_start_url = https://acme\n'
            'sso_region = us-east-1\n',
        )
        run = configure(
            fake,
            capsys,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            **new_pair(),
        )
        assert run.rc == 0
        assert "Profile 'ci' already uses" not in run.err
        assert stored_keys(fake) == (NEW_ID, NEW_SECRET)

    @pytest.mark.parametrize(
        'kind, tags',
        [(KIND_IAM_USER, None), (KIND_LOGIN, CLI_TAGS)],
    )
    def test_anything_else_is_refused(self, fake, home, capsys, kind, tags):
        fake.seed('keys.dev', kind=kind, tags=tags)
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
