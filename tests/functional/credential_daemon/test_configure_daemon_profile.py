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
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.advice import (
    keys_advice,
    sign_in_again_advice,
)
from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.keys import profile_keys
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.credential_daemon.plan import PlanWriter
from awscli.customizations.credential_daemon.release import Releaser
from tests import mock
from tests.functional.credential_daemon.test_configure_existing_profile import (  # noqa: E501
    DEVICE,
    GLOBALS,
    NEW_ID,
    NEW_SECRET,
    NOT_STORED,
    OLD_PAIR,
    POINTER,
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
    ACTIVE,
    DEFAULT_IAM_USER_PRINCIPAL,
    KIND_IAM_USER,
    KIND_LOGIN,
)
from tests.utils.credential_daemon.skips import (
    skip_if_root,
)
from tests.utils.credential_daemon.writes import (
    counting,
    crash_after,
    crash_points,
    daemon_rows,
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
REMOVED_FROM_DAEMON = 'Removed keys.dev from the credential daemon.\n'
NEW_KEYS_IN_FILES = (
    f'[dev]\naws_access_key_id = {NEW_ID}\n'
    f'aws_secret_access_key = {NEW_SECRET}\n'
)


def stored_keys(fake, name='keys.dev'):
    credential = fake.credential(name)
    return (
        credential.secrets['access_key_id'],
        credential.secrets['secret_access_key'],
    )


def calls(fake, method):
    return [p for m, p in fake.calls if m == method]


def set_storage_file():
    rc = ConfigureSetCommand(Session(profile='dev'))(
        ['credential_storage', 'file'], GLOBALS
    )
    assert rc == 0


POINTER_SECTIONS = [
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


class TestPointerInASectionAwsConfigureDoesNotWrite:
    """credential_daemon in a section aws configure doesn't write to: a
    replace is refused before anything is sent, as the config write would
    add aws configure's section after it and hide the pointer."""

    @pytest.mark.parametrize('header, profile, target', POINTER_SECTIONS)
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

    @pytest.mark.parametrize('header, profile, target', POINTER_SECTIONS)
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
        assert run.rc == 0
        assert 'credential_daemon' not in read(home, 'config')
        assert NEW_SECRET in read(home, 'credentials')
        assert fake.credential('keys.ci') is None


class TestReplace:
    """A profile with credential_daemon = keys.dev, the CLI's keys, and
    daemon storage: aws configure replaces the keys there."""

    CONFIG = '[profile dev]\nregion = us-west-2\n' + POINTER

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
            error('Replacing keys.dev needs approval.\n  ')[:-1]
        )
        assert run.err.endswith(f'\n{AGAIN.format("us-west-2")}\n')
        assert stored_keys(fake) != (NEW_ID, NEW_SECRET)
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
        assert stored_keys(fake) != (NEW_ID, NEW_SECRET)
        run = configure(fake, capsys, **new_pair(region='eu-west-1'))
        assert run.rc == 0
        assert stored_keys(fake) == (NEW_ID, NEW_SECRET)

    def test_the_same_keys_after_approval_replace_them(
        self, fake, home, capsys
    ):
        configure(fake, capsys, **new_pair())
        fake.approve()
        run = configure(fake, capsys, **new_pair())
        assert (run.rc, run.out) == (0, REPLACED)
        assert stored_keys(fake) == (NEW_ID, NEW_SECRET)
        assert fake.credential('keys.dev').tags == CLI_TAGS
        assert read(home, 'config') == self.CONFIG
        assert read(home, 'credentials') == ''

    def test_the_same_users_new_keys_replace_them_with_no_approval(
        self, fake, home, capsys
    ):
        # Rotation: STS names the user keys.dev records for the new keys.
        fake.seed(
            'keys.dev',
            kind=KIND_IAM_USER,
            tags=CLI_TAGS,
            principal=DEFAULT_IAM_USER_PRINCIPAL,
        )
        run = configure(fake, capsys, **new_pair())
        assert (run.rc, run.out) == (0, REPLACED)
        assert not fake.approval_requests()
        assert stored_keys(fake) == (NEW_ID, NEW_SECRET)
        assert fake.credential('keys.dev').tags == CLI_TAGS
        assert read(home, 'config') == self.CONFIG
        assert read(home, 'credentials') == ''

    def test_the_same_users_keys_with_another_region_wait_for_approval(
        self, fake, home, capsys
    ):
        fake.seed(
            'keys.dev',
            kind=KIND_IAM_USER,
            tags=CLI_TAGS,
            principal=DEFAULT_IAM_USER_PRINCIPAL,
        )
        # Stored with us-west-2, so its settings are on record.
        assert configure(fake, capsys, **new_pair()).rc == 0
        run = configure(fake, capsys, **new_pair(region='eu-west-1'))
        assert run.rc == 253
        assert run.err.endswith(f'\n{AGAIN.format("eu-west-1")}\n')
        assert len(fake.approval_requests()) == 1
        assert read(home, 'config') == self.CONFIG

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
        write(home, 'config', self.CONFIG + '[profile ci]\n' + POINTER)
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


class TestReplaceWithDevice:
    def test_a_device_set_after_the_store_is_stored_with_new_keys(
        self, fake, home, capsys
    ):
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(
            home, 'config', f'[profile dev]\nmfa_serial = {DEVICE}\n{POINTER}'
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


class TestPointerToAMissingName:
    def test_the_keys_are_stored_under_that_name(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\n' + POINTER)
        run = configure(fake, capsys, **new_pair())
        assert (run.rc, run.out) == (0, STORED)
        assert stored_keys(fake) == (NEW_ID, NEW_SECRET)
        assert fake.credential('keys.dev').tags == CLI_TAGS
        assert read(home, 'config') == '[profile dev]\n' + POINTER
        assert read(home, 'credentials') == ''

    def test_old_keys_in_the_files_stay_with_a_note(self, fake, home, capsys):
        write(home, 'config', '[profile dev]\n' + POINTER)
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
        write(home, 'config', '[profile dev]\n' + POINTER)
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
        write(home, 'config', '[profile dev]\n' + POINTER)
        set_storage_file()

    def test_the_keys_go_to_files_and_the_old_copy_is_removed(
        self, fake, home, capsys
    ):
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 0
        assert run.out == MOVED + REMOVED_FROM_DAEMON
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
        assert run.rc == 0
        assert run.out == MOVED + REMOVED_FROM_DAEMON
        assert 'aws_session_token = token' in read(home, 'credentials')
        assert POINTER not in read(home, 'config')

    def test_the_removal_waits_for_approval_and_exits_1(
        self, fake, home, capsys
    ):
        fake.fail_next(
            'credential/remove',
            'APPROVAL_REQUIRED',
            'Removing keys.dev needs approval',
            challenge={'id': 'req-1'},
            remediation='Approve request req-1.',
        )
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 1
        assert run.out == MOVED
        assert run.err == (
            'To remove keys.dev from the credential daemon, approve it:\n'
            '  Approve request req-1.\n'
            'keys.dev stays in the credential daemon until you approve. No '
            'profile uses it.\n'
        )
        assert fake.credential('keys.dev') is not None
        assert read(home, 'credentials') == NEW_KEYS_IN_FILES
        assert POINTER not in read(home, 'config')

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

    def test_another_profile_that_names_it_keeps_it(self, fake, home, capsys):
        write(
            home,
            'config',
            '[profile dev]\ncredential_storage = file\n'
            + POINTER
            + '[profile ci]\n'
            + POINTER,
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

    def test_a_pointer_tools_skip_doesnt_keep_it(self, fake, home, capsys):
        # [profile ci] has only sso_session, so tools skip its
        # credential_daemon and keys.dev has no other user.
        write(
            home,
            'config',
            '[profile dev]\ncredential_storage = file\n'
            + POINTER
            + '[profile ci]\nsso_session = acme\n'
            + POINTER
            + '[sso-session acme]\nsso_start_url = https://acme\n'
            'sso_region = us-east-1\n',
        )
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 0
        assert 'still uses it' not in run.err
        assert fake.credential('keys.dev') is None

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
        assert POINTER not in read(home, 'config')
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
            '[profile dev]\n' + POINTER + 'credential_storage = file\n'
        )
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []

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
        assert POINTER in read(home, 'config')
        assert fake.credential('keys.dev') is not None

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
        assert POINTER in read(home, 'config')
        assert fake.credential('keys.dev') is not None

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
        assert POINTER in read(home, 'config')
        assert fake.credential('keys.dev') is not None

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
        assert POINTER in read(home, 'config')
        assert fake.credential('keys.dev') is not None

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
        assert POINTER in read(home, 'config')
        assert fake.credential('keys.dev') is not None
        assert calls(fake, 'credential/remove') == []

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
        assert POINTER in read(home, 'config')
        assert fake.credential('keys.dev') is not None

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
        assert run.rc == 0
        assert 'credential_daemon' not in read(home, 'config')
        assert fake.credential('keys.default') is None

    def test_a_credentials_file_pointer_is_refused_first(
        self, fake, home, capsys
    ):
        write(home, 'config', '[profile dev]\ncredential_storage = file\n')
        write(home, 'credentials', '[dev]\n' + POINTER)
        run = configure(fake, capsys, **new_pair())
        assert run.rc == 253
        assert 'sets credential_daemon in ~/.aws/credentials' in run.err
        assert read(home, 'credentials') == '[dev]\n' + POINTER
        assert fake.calls == []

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

    def test_a_pointer_the_write_leaves_keeps_the_credential(
        self, fake, home, capsys
    ):
        # The session reads the key in any case; the writer doesn't match
        # it.
        write(
            home,
            'config',
            '[profile dev]\ncredential_storage = file\n'
            'CREDENTIAL_DAEMON = keys.dev\n',
        )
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

    def test_a_refused_pointer_the_write_leaves_keeps_the_credential(
        self, fake, home, capsys
    ):
        # Such as credential_daemon = keys.dev next to a role_arn written by
        # something else between the question and the check.
        write(
            home,
            'config',
            '[profile dev]\ncredential_storage = file\n' + POINTER,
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
        assert POINTER not in read(home, 'config')
        fake.approve()
        run = configure(fake, capsys, **new_pair())
        assert (run.rc, run.out) == (0, REPLACED)
        assert stored_keys(fake) == (NEW_ID, NEW_SECRET)
        assert read(home, 'config') == (
            '[profile dev]\ncredential_storage = daemon\n' + POINTER
        )

    @pytest.mark.parametrize('stored', [True, False])
    def test_a_name_another_profile_uses_is_refused(
        self, fake, home, capsys, stored
    ):
        # Whether or not the credential daemon has it yet, storing it would
        # switch ci to dev's keys.
        if stored:
            fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, 'config', '[profile ci]\n' + POINTER)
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

    @pytest.mark.parametrize(
        'skipped',
        ['sso_session = acme\n', 'role_arn = arn:aws:iam::1:role/x\n'],
        ids=['sso-without-role', 'role-arn'],
    )
    def test_a_pointer_tools_skip_doesnt_take_the_name(
        self, fake, home, capsys, skipped
    ):
        # Tools never read ci's credential_daemon, so it doesn't use
        # keys.dev, and dev can store there.
        write(
            home,
            'config',
            '[profile ci]\n'
            + skipped
            + POINTER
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


# Each step of aws configure that a crash can come after: its own config
# writes, the writes of the credential daemon's edits, and the release of
# the credential the profile used before.
STEPS = (
    (ConfigFileWriter, 'update_config'),
    (PlanWriter, 'write'),
    (Releaser, 'release'),
)


def store_from_files(fake, home):
    # dev's keys move from ~/.aws/credentials to the credential daemon.
    write(home, 'credentials', f'[dev]\n{OLD_PAIR}')
    write(home, 'config', '[profile dev]\nregion = us-west-2\n')
    return dict(answer=True, **new_pair())


def move_back(fake, home):
    # dev's keys move from the credential daemon to ~/.aws/credentials.
    fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
    write(home, 'config', '[profile dev]\n' + POINTER)
    set_storage_file()
    return new_pair()


def old_keys_stay(state):
    # The keys were stored and dev pointed at them, so the retry finds
    # nothing to move: the old keys stay in ~/.aws/credentials, where dev
    # no longer reads them.
    (config, _), rows = state
    return (config, f'[dev]\n{OLD_PAIR}'), rows


def pointer_stays(state):
    # The new keys are in ~/.aws/credentials, and a retry with the same
    # keys changes nothing: dev still names keys.dev, which stays.
    (_, credentials), rows = state
    config = '[profile dev]\n' + POINTER + 'credential_storage = file\n'
    return (config, credentials), rows + [KEYS_DEV]


def old_copy_stays(state):
    # dev no longer names keys.dev, so the retry has nothing to remove.
    files, rows = state
    return files, rows + [KEYS_DEV]


KEYS_DEV = ('keys.dev', KIND_IAM_USER, ACTIVE)
RUNS = {
    'store': (store_from_files, [1, 1, 0]),
    'move-back': (move_back, [2, 1, 1]),
}
# What a retry after each crash leaves that one run doesn't. The retry
# reads only the config the crash left, so it can't tell an earlier run
# stopped part way.
LEFT = {
    'store-ConfigFileWriter.update_config-1': old_keys_stay,
    'move-back-ConfigFileWriter.update_config-1': pointer_stays,
    'move-back-ConfigFileWriter.update_config-2': pointer_stays,
    'move-back-PlanWriter.write-1': old_copy_stays,
}


def crash_id(run, point):
    owner, attribute, n = point
    return f'{run}-{owner.__name__}.{attribute}-{n}'


CRASHES = [
    pytest.param(run, point, id=crash_id(run, point))
    for run, (_, counts) in RUNS.items()
    for point in crash_points(STEPS, counts)
]


class TestCrashThenRetry:
    """aws configure, stopped after each step, such as by Ctrl-C, then run
    again."""

    def given(self, fake, home, run):
        fake.reset()
        for name in ('config', 'credentials'):
            write(home, name, '')
        return RUNS[run][0](fake, home)

    def files(self, home):
        return read(home, 'config'), read(home, 'credentials')

    @pytest.mark.parametrize('run', RUNS)
    def test_the_steps_of_a_run(self, fake, home, capsys, run):
        values = self.given(fake, home, run)
        with counting(STEPS) as counts:
            assert configure(fake, capsys, **values).rc == 0
        assert counts == RUNS[run][1]

    @pytest.mark.parametrize('run, point', CRASHES)
    def test_a_retry_after_a_crash_ends_as_one_run(
        self, fake, home, capsys, run, point
    ):
        values = self.given(fake, home, run)
        assert configure(fake, capsys, **values).rc == 0
        finished = self.files(home), daemon_rows(fake)
        values = self.given(fake, home, run)
        with crash_after(*point), pytest.raises(KeyboardInterrupt):
            configure(fake, capsys, **values)
        assert configure(fake, capsys, **values).rc == 0
        left = LEFT.get(crash_id(run, point), lambda state: state)
        assert (self.files(home), daemon_rows(fake)) == left(finished)
