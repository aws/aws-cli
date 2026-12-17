# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import os
import re
import socket
import stat
import sys
from argparse import Namespace

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.exceptions import (
    ConfigParseError,
    CredentialDaemonProtocolError,
    CredentialDaemonUnsupportedPlatformError,
)
from botocore.session import Session

from awscli.customizations.configure.credential_daemon_secure_credentials import (
    KeysSecureCredentials,
)
from awscli.customizations.configure.securecredentials import (
    ConfigureSecureCredentialsCommand,
)
from awscli.customizations.credential_daemon.keys.store import KeysStore
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.errorhandler import construct_cli_error_handlers_chain
from awscli.testutils import create_clidriver
from tests import mock
from tests.utils.credential_daemon import (
    DEFAULT_IAM_USER_PRINCIPAL,
    KIND_IAM_USER,
    KIND_LOGIN,
    FakeCredentialDaemon,
)
from tests.utils.credential_daemon.skips import skip_if_root

pytestmark = pytest.mark.usefixtures('no_metadata')

SECURE_CREDENTIALS_MODULE = (
    'awscli.customizations.configure.credential_daemon_secure_credentials'
)
CI_ID = 'AKIAIOSFODNN7EXAMPLE'
CI_SECRET = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
OTHER_ID = 'AKIAI44QH8DHBEXAMPLE'
OTHER_SECRET = 'je7MtGbClwBF/2Zp9Utk/h3yCo8nvbEXAMPLEKEY'
PAIR = f'aws_access_key_id = {CI_ID}\naws_secret_access_key = {CI_SECRET}\n'
OTHER_PAIR = (
    f'aws_access_key_id = {OTHER_ID}\n'
    f'aws_secret_access_key = {OTHER_SECRET}\n'
)
DEVICE = 'arn:aws:iam::111122223333:mfa/ci'
OTHER_IAM_USER = 'arn:aws:iam::123456789012:user/bob'

PREVIEW = 'Note: The credential daemon support in this build is a developer'
PLAN_REMOVE = (
    "Move profile 'ci' into the credential daemon?\n"
    '  ci: keys move into the credential daemon and are removed from '
    '~/.aws/credentials [ci].\n'
)
ADDED_LINE = (
    '  ci: a [profile ci] section is added to ~/.aws/config to point it at '
    'the credential daemon.\n'
)
CHANGE = (
    'Programs will get temporary credentials, so some things stop working '
    '(IAM calls without MFA, long presigned URLs).\n'
)
WARNING = (
    f"{CHANGE}Older AWS SDKs can't use this profile (see docs for a "
    'workaround).\n'
)
WARNING_MANY = (
    f"{CHANGE}Older AWS SDKs can't use these profiles (see docs for a "
    'workaround).\n'
)
MOVED = "Moved profile 'ci' to the credential daemon.\n"
MOVED_ADDED = (
    "Moved profile 'ci' to the credential daemon (added [profile ci] to "
    '~/.aws/config).\n'
)
REMOVED = (
    "Removed the old keys for profile 'ci' from ~/.aws/credentials [ci].\n"
)
POINTER = 'credential_daemon = keys.ci\n'
# After a failed check or pointer write, the stored keys stay, as with
# aws configure; the next run replaces them.
NOT_USED = (
    "The keys for profile 'ci' are in the credential daemon, but the "
    "profile doesn't use them: "
)
FIX = 'Fix that, then run this command again.'


def role_user(name):
    """A profile that assumes a role with ci's keys."""
    return (
        f'[profile {name}]\n'
        f'role_arn = arn:aws:iam::111122223333:role/{name}\n'
        'source_profile = ci\n'
    )


@pytest.fixture
def home(home_0600, daemon_env):
    return home_0600


def write(home, config=None, credentials=None):
    if config is not None:
        (home / 'config').write_text(config)
    if credentials is not None:
        (home / 'credentials').write_text(credentials)


def read(home, name):
    return (home / name).read_text()


def snapshot(home):
    return {p.name: p.read_bytes() for p in home.iterdir() if p.is_file()}


class Run:
    def __init__(self, rc, out, err, asked):
        self.rc = rc
        self.out = out
        self.err = err
        self.asked = asked

    @property
    def error(self):
        """The error message, without the CLI's prefix."""
        return re.sub(
            r'^aws: \[ERROR\]: An error occurred \(\w+\): ',
            '',
            self.err.strip().splitlines()[-1],
        )


def secure_credentials(capsys, *args, profile='ci', tty=False, answer=True):
    """aws configure secure-credentials, with a terminal when
    ``tty``, answering ``answer`` (or raising it) at the question."""
    capsys.readouterr()
    ask = mock.Mock()
    if callable(answer) or isinstance(answer, BaseException):
        ask.side_effect = answer
    else:
        ask.return_value = answer
    session = Session(profile=profile)
    command = ConfigureSecureCredentialsCommand(
        session,
        keys=KeysSecureCredentials(session, in_terminal=lambda: tty, ask=ask),
    )
    try:
        rc = command(list(args), Namespace(profile=profile))
    except BaseException as e:
        rc = construct_cli_error_handlers_chain(session).handle_exception(
            e, stdout=sys.stdout, stderr=sys.stderr
        )
    out = capsys.readouterr()
    for secret in (CI_SECRET, OTHER_SECRET):
        assert secret not in out.out + out.err
    return Run(rc, out.out, out.err, ask.call_args_list)


def on_the_fake(fake):
    """Whether ``fake`` is the fake, which hands back the keys it was
    given and records each call."""
    return isinstance(fake, FakeCredentialDaemon)


def stored(fake, name='keys.ci'):
    """The pair the fake keeps under ``name``, or None."""
    credential = fake.credential(name)
    if credential is None:
        return None
    secrets = credential.secrets
    return (secrets['access_key_id'], secrets['secret_access_key'])


def assert_stored(fake, pair, name='keys.ci'):
    """``pair`` is stored under ``name`` as IAM user keys. A real
    credential daemon hands back only session credentials for them, which
    show the IAM user but not which of the test's pairs was stored."""
    credential = fake.credential(name)
    assert credential is not None
    assert credential.kind == KIND_IAM_USER
    if on_the_fake(fake):
        assert stored(fake, name) == pair
        return
    material = credential.secrets
    assert material['access_key_id'].startswith('ASIA')
    assert material['session_token']
    # any(), so a failure doesn't print the material.
    assert not any(value == pair[1] for value in material.values())
    assert credential.principal == DEFAULT_IAM_USER_PRINCIPAL


def same_user_replace_waits(fake):
    """Whether a replace with the same IAM user's keys waits for approval.
    The fake skips the approval then, as the credential daemon is asked
    to; a real one asks for every replace today."""
    return not on_the_fake(fake)


def assert_replace_waited(run, home, before):
    """The run stopped at the credential daemon's approval for a replace,
    with the files as they were."""
    assert run.rc == 253
    assert run.err.rstrip().endswith(
        'Nothing was moved. After you approve, run this command again.'
    )
    assert snapshot(home) == before


def assert_no_approval_asked(fake):
    """Nothing waits for the customer's approval. A real credential
    daemon's approvals need the test box's approver, so only the fake's
    are checked; there a wait shows in the output."""
    if on_the_fake(fake):
        assert fake.approval_requests() == []


def methods(fake):
    return [method for method, _ in fake.calls]


def assert_not_called(fake, rows=()):
    """The command didn't call the credential daemon. Only the fake
    records calls; on a real one, its credentials are ``rows`` (their
    names), as the test left them."""
    if on_the_fake(fake):
        assert fake.calls == []
    else:
        assert credential_names(fake) == list(rows)


def credential_names(fake):
    return [row['credential'] for row in fake.list_rows()]


def credential_rows(fake):
    return [
        (row['credential'], row.get('source'), row.get('tags'))
        for row in fake.list_rows()
    ]


class TestMove:
    def test_pair_in_credentials_section_in_config(self, fake, home, capsys):
        write(home, '[profile ci]\nregion = eu-west-1\n', f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, tty=True)
        assert run.rc == 0
        assert run.out == PLAN_REMOVE + WARNING + MOVED + REMOVED
        assert run.err.startswith(PREVIEW)
        assert run.asked == [mock.call('Continue? [Y/n] ', default=True)]
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert fake.credential('keys.ci').kind == KIND_IAM_USER
        assert fake.credential('keys.ci').tags == CLI_TAGS
        assert read(home, 'config') == (
            '[profile ci]\nregion = eu-west-1\n' + POINTER
        )
        assert read(home, 'credentials') == ''

    # Fake-only: it reads the region the fake was sent.
    @pytest.mark.fake_only
    def test_region_goes_with_the_keys(self, fake, home, capsys):
        write(home, '[profile ci]\nregion = eu-west-1\n', f'[ci]\n{PAIR}')
        secure_credentials(capsys, '--yes')
        (bootstrap,) = (
            p for m, p in fake.calls if m == 'credential/bootstrap'
        )
        assert bootstrap['provider']['region'] == 'eu-west-1'

    def test_answering_no_changes_nothing(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys, tty=True, answer=False)
        assert run.rc == 0
        assert run.out.endswith(WARNING + 'Nothing was moved.\n')
        assert snapshot(home) == before
        assert fake.credential('keys.ci') is None

    def test_no_terminal_without_yes(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys)
        assert run.rc == 253
        assert run.out == PLAN_REMOVE + WARNING
        assert run.error == (
            'Nothing was moved. To move without a question, add --yes.'
        )
        assert run.asked == []
        assert snapshot(home) == before
        assert fake.credential('keys.ci') is None

    def test_no_terminal_with_yes(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.err.startswith(PREVIEW)
        assert run.out == PLAN_REMOVE + WARNING + MOVED + REMOVED
        assert run.asked == []
        assert read(home, 'config') == '[profile ci]\n' + POINTER

    def test_pair_in_the_config_file(self, fake, home, capsys):
        write(home, f'[profile ci]\nregion = us-west-2\n{PAIR}', '')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.out.endswith(
            MOVED + "Removed the old keys for profile 'ci' from "
            '~/.aws/config [profile ci].\n'
        )
        assert read(home, 'config') == (
            '[profile ci]\nregion = us-west-2\n' + POINTER
        )
        assert_stored(fake, (CI_ID, CI_SECRET))

    def test_default_profile(self, fake, home, capsys):
        write(home, '[default]\nregion = us-west-2\n', f'[default]\n{PAIR}')
        run = secure_credentials(capsys, '--yes', profile='default')
        assert run.rc == 0
        assert read(home, 'config') == (
            '[default]\nregion = us-west-2\n'
            'credential_daemon = keys.default\n'
        )
        assert read(home, 'credentials') == ''
        assert_stored(fake, (CI_ID, CI_SECRET), 'keys.default')

    def test_second_pair_in_config_stays(self, fake, home, capsys):
        write(home, f'[profile ci]\n{OTHER_PAIR}', f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.out.endswith(MOVED + REMOVED)
        assert (
            'Note: ~/.aws/config [profile ci] still has aws_access_key_id '
            "and aws_secret_access_key, which the CLI doesn't use."
        ) in run.err
        assert read(home, 'config') == f'[profile ci]\n{OTHER_PAIR}{POINTER}'
        assert_stored(fake, (CI_ID, CI_SECRET))

    def test_source_profile_user_is_named_and_the_keys_go(
        self, fake, home, capsys
    ):
        config = f'[profile ci]\n{role_user("dev")}'
        write(home, config, f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert (
            PLAN_REMOVE + "  Profile 'dev' uses these keys through "
            'source_profile and will get them from the credential daemon '
            'too.\n'
        ) in run.out
        assert run.out.endswith(
            MOVED + REMOVED + "Profile 'dev' uses these keys through "
            'source_profile and now gets them from the credential daemon '
            'too.\n'
        )
        assert read(home, 'credentials') == ''
        assert read(home, 'config') == f'[profile ci]\n{POINTER}' + (
            role_user('dev')
        )
        assert_stored(fake, (CI_ID, CI_SECRET))

    def test_two_source_profile_users_are_named(self, fake, home, capsys):
        config = f'[profile ci]\n{role_user("admin")}{role_user("ops")}'
        write(home, config, f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert (
            "  Profiles 'admin' and 'ops' use these keys through "
            'source_profile and will get them from the credential daemon '
            'too.\n'
        ) in run.out
        assert run.out.endswith(
            REMOVED + "Profiles 'admin' and 'ops' use these keys through "
            'source_profile and now get them from the credential daemon '
            'too.\n'
        )
        assert read(home, 'credentials') == ''

    @pytest.mark.parametrize(
        'other',
        [
            # botocore refuses credential_source next to source_profile,
            # so the profile doesn't use ci's keys.
            role_user('dev') + 'credential_source = Ec2InstanceMetadata\n',
            # botocore ignores source_profile without role_arn.
            '[profile dev]\nsource_profile = ci\n',
        ],
    )
    def test_a_profile_that_doesnt_use_the_keys_isnt_named(
        self, fake, home, capsys, other
    ):
        write(home, f'[profile ci]\n{other}', f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert 'source_profile' not in run.out + run.err
        assert run.out.endswith(MOVED + REMOVED)
        assert read(home, 'credentials') == ''

    def test_source_profile_user_and_a_second_pair(self, fake, home, capsys):
        # The used pair goes; the shadowed pair in the config file stays,
        # with keys' note.
        config = f'[profile ci]\n{OTHER_PAIR}{role_user("dev")}'
        write(home, config, f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert "Profile 'dev' uses these keys" in run.out
        assert (
            "Note: ~/.aws/config [profile ci] still has aws_access_key_id"
        ) in run.err
        assert read(home, 'credentials') == ''
        assert OTHER_ID in read(home, 'config')

    def test_source_profile_user_with_a_section_the_writer_cant_edit(
        self, fake, home, capsys
    ):
        # The keys stay, so the source_profile user isn't named: it keeps
        # using them from the files.
        credentials = (
            f'[ci]\nAWS_ACCESS_KEY_ID = {CI_ID}\n'
            f'aws_secret_access_key = {CI_SECRET}\n'
        )
        write(home, f'[profile ci]\n{role_user("dev")}', credentials)
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert "they stay in ~/.aws/credentials [ci]" in run.out
        assert 'source_profile' not in run.out + run.err
        assert read(home, 'credentials') == credentials

    def test_same_pair_in_another_profile_isnt_touched(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}[ci2]\n{PAIR}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert read(home, 'credentials') == f'[ci2]\n{PAIR}'

    def test_profile_only_in_credentials(self, fake, home, capsys):
        write(home, '', f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.out == (
            PLAN_REMOVE + ADDED_LINE + WARNING + MOVED_ADDED + REMOVED
        )
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == ''

    def test_the_rest_of_both_files_stays_as_it_was(self, fake, home, capsys):
        config = (
            '# work\n[profile a]\nregion = eu-west-1\n\n'
            '[profile b]\n# old\nregion = us-west-2\n'
        )
        others = f'\n[other]\n# rotated 2025\n{OTHER_PAIR}'
        write(home, config, f'# work keys\n[ci]\n{PAIR}{others}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert read(home, 'config') == f'{config}[profile ci]\n{POINTER}'
        assert read(home, 'credentials') == f'# work keys\n{others}'
        if os.name == 'posix':
            mode = stat.S_IMODE((home / 'credentials').stat().st_mode)
            assert mode == 0o600

    def test_default_with_no_config_file(self, fake, home, capsys):
        os.remove(home / 'config')
        write(home, credentials=f'[default]\n{PAIR}')
        run = secure_credentials(capsys, '--yes', profile='default')
        assert run.rc == 0
        assert (
            "Moved profile 'default' to the credential daemon (added "
            '[default] to ~/.aws/config).\n'
        ) in run.out
        assert read(home, 'config') == (
            '[default]\ncredential_daemon = keys.default\n'
        )

    def test_region_in_credentials_stays(self, fake, home, capsys):
        write(home, '', f'[ci]\n{PAIR}region = eu-west-1\n')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert read(home, 'credentials') == '[ci]\nregion = eu-west-1\n'

    def test_a_section_the_writer_cant_edit_keeps_the_keys(
        self, fake, home, capsys
    ):
        # The writer matches key names in lowercase only, so it can't
        # remove these: the plan says they stay, and the run exits 0.
        credentials = (
            f'[ci]\nAWS_ACCESS_KEY_ID = {CI_ID}\n'
            f'aws_secret_access_key = {CI_SECRET}\n'
        )
        write(home, '[profile ci]\n', credentials)
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert (
            '  ci: keys move into the credential daemon; they stay in '
            "~/.aws/credentials [ci]: the AWS CLI can't edit that section "
            "as it's written.\n"
        ) in run.out
        assert run.out.endswith(MOVED)
        assert "Note: The old keys stay in ~/.aws/credentials [ci]" in run.err
        assert read(home, 'credentials') == credentials
        assert_stored(fake, (CI_ID, CI_SECRET))

    def test_ctrl_d_at_the_question_is_ctrl_c(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys, tty=True, answer=EOFError)
        assert run.rc == 130
        assert snapshot(home) == before
        assert fake.credential('keys.ci') is None


class TestNothingToMove:
    def test_only_a_session_token(self, fake, home, capsys):
        write(home, '', '[ci]\naws_session_token = token\n')
        run = secure_credentials(capsys)
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' has no access keys in ~/.aws/config or "
            '~/.aws/credentials.\n'
        )
        assert_not_called(fake)

    def test_already_in_the_daemon(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n' + POINTER, '')
        run = secure_credentials(capsys)
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' already uses the credential daemon (keys.ci).\n"
        )

    def test_already_with_a_pair_left(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n' + POINTER, f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' already uses the credential daemon (keys.ci).\n"
        )
        assert (
            'Note: ~/.aws/credentials [ci] still has aws_access_key_id and '
            "aws_secret_access_key, which the CLI doesn't use. Remove them "
            'if nothing else uses them.'
        ) in run.err
        assert snapshot(home) == before

    def test_pointer_to_a_sign_in(self, fake, home, capsys):
        fake.seed('login.ci', kind=KIND_LOGIN)
        write(home, '[profile ci]\ncredential_daemon = login.ci\n', '')
        run = secure_credentials(capsys)
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' signs in through the credential daemon "
            '(login.ci); it has no keys to move.\n'
        )

    def test_pointer_to_keys_another_tool_stored(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER)
        write(home, '[profile ci]\n' + POINTER, '')
        before = snapshot(home)
        run = secure_credentials(capsys)
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' uses keys another tool stored in the credential "
            'daemon (keys.ci); it has no keys to move.\n'
        )
        assert snapshot(home) == before


class TestNotMoved:
    """Each refuses with nothing stored or written, and exits 253."""

    def check(self, fake, home, capsys, *args, profile='ci'):
        before = snapshot(home)
        rows = credential_rows(fake)
        run = secure_credentials(capsys, '--yes', *args, profile=profile)
        assert run.rc == 253, run.err
        assert snapshot(home) == before
        # Only the fake records calls; on any credential daemon, its
        # credentials are as they were.
        assert credential_rows(fake) == rows
        if on_the_fake(fake):
            assert [m for m in methods(fake) if m != 'credential/list'] == []
        return run.error

    def test_a_file_that_cant_be_parsed_when_the_keys_are_read(
        self, fake, home, capsys
    ):
        # The CLI parses both files when it starts, so this is a file
        # edited after that: the keys read raises.
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        with mock.patch(
            f'{SECURE_CREDENTIALS_MODULE}.profile_keys.read',
            side_effect=ConfigParseError(path='~/.aws/credentials'),
        ):
            error = self.check(fake, home, capsys)
        assert error == (
            'Unable to parse config file: ~/.aws/credentials. Nothing was '
            'moved.'
        )
        assert_not_called(fake)

    @pytest.mark.parametrize(
        'header, profile, target',
        [
            ('profile  ci', 'ci', 'profile ci'),
            ('profiles ci', 'ci', 'profile ci'),
            ('profile "my dev"', 'my dev', "profile 'my dev'"),
            ('profile default', 'default', 'default'),
        ],
    )
    def test_a_section_aws_configure_does_not_write(
        self, fake, home, capsys, header, profile, target
    ):
        # The pointer would go to aws configure's section, after this
        # one, and the session would read only that.
        write(
            home, f'[{header}]\nregion = eu-west-1\n', f'[{profile}]\n{PAIR}'
        )
        assert self.check(fake, home, capsys, profile=profile) == (
            f"Profile '{profile}' is in ~/.aws/config [{header}], but aws "
            f'configure writes it to [{target}], which would then be the '
            f'only section used. Rename [{header}] to [{target}], then run '
            'the command again. Nothing was moved.'
        )

    def test_temporary_keys(self, fake, home, capsys):
        write(
            home,
            '',
            '[ci]\naws_access_key_id = ASIAIOSFODNN7EXAMPLE\n'
            f'aws_secret_access_key = {CI_SECRET}\n'
            'aws_session_token = token\n',
        )
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has temporary keys (an ASIA key ID or a session "
            'token); the credential daemon stores only long-term keys. '
            'Nothing was moved.'
        )

    def test_pointer_to_nothing(self, fake, home, capsys):
        write(home, '[profile ci]\n' + POINTER, '')
        assert self.check(fake, home, capsys) == (
            'credential_daemon = keys.ci names nothing in the credential '
            'daemon, and there are no keys in files to move. Enter the keys '
            "with 'aws configure --profile ci'."
        )

    def test_pointer_to_a_sign_in_with_keys(self, fake, home, capsys):
        fake.seed('login.ci', kind=KIND_LOGIN)
        write(
            home,
            '[profile ci]\ncredential_daemon = login.ci\n',
            f'[ci]\n{PAIR}',
        )
        error = self.check(fake, home, capsys)
        assert error.startswith(
            "Profile 'ci' signs in through the credential daemon "
            '(credential_daemon = login.ci)'
        )
        assert error.endswith('Nothing was moved.')

    def test_broken_pointer_with_keys(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\ncredential_daemon = my keys\n',
            f'[ci]\n{PAIR}',
        )
        assert self.check(fake, home, capsys).startswith(
            'The credential_daemon "my keys" in profile "ci" is not valid.'
        )

    def test_broken_pointer_no_keys(self, fake, home, capsys):
        write(home, '[profile ci]\ncredential_daemon = my keys\n', '')
        assert self.check(fake, home, capsys).startswith(
            'The credential_daemon "my keys" in profile "ci" is not valid.'
        )
        assert_not_called(fake)

    def test_role_arn_with_a_stray_pair(self, fake, home, capsys):
        write(
            home,
            '[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/Dev\n'
            'source_profile = ci\n',
            f'[dev]\n{PAIR}',
        )
        assert self.check(fake, home, capsys, profile='dev') == (
            "Profile 'dev' has role_arn, so this command doesn't move its "
            'keys. Nothing was moved.'
        )

    def test_role_arn_whose_source_is_itself(self, fake, home, capsys):
        # botocore uses the profile's own keys as the source credentials,
        # so the message names only the setting.
        write(
            home,
            '[profile ci]\nrole_arn = arn:aws:iam::111122223333:role/Ci\n'
            'source_profile = ci\n',
            f'[ci]\n{PAIR}',
        )
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has role_arn, so this command doesn't move its "
            'keys. Nothing was moved.'
        )

    def test_role_arn_in_credentials(self, fake, home, capsys):
        write(
            home,
            '',
            f'[ci]\nrole_arn = arn:aws:iam::111122223333:role/Ci\n{PAIR}',
        )
        assert 'has role_arn' in self.check(fake, home, capsys)

    def test_credential_process(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\ncredential_process = /bin/true\n',
            f'[ci]\n{PAIR}',
        )
        assert 'has credential_process' in self.check(fake, home, capsys)

    def test_sso_with_account_and_role(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\nsso_session = acme\nsso_account_id = 111122223333\n'
            'sso_role_name = Dev\n[sso-session acme]\n'
            'sso_start_url = https://acme.awsapps.com/start\n'
            'sso_region = us-east-1\n',
            f'[ci]\n{PAIR}',
        )
        assert 'has sso_session' in self.check(fake, home, capsys)

    def test_sso_without_role(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\nsso_session = acme\n[sso-session acme]\n'
            'sso_start_url = https://acme.awsapps.com/start\n'
            'sso_region = us-east-1\n',
            f'[ci]\n{PAIR}',
        )
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has sso_session without an account or role, so "
            "the credential daemon can't serve its credentials. Nothing was "
            'moved.'
        )
        assert_not_called(fake)

    def test_login_session(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\nlogin_session = arn:aws:iam::111122223333:user/ci\n',
            f'[ci]\n{PAIR}',
        )
        # botocore uses the credentials file's pair before login_session,
        # so the message doesn't say the keys are unused.
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has login_session, so this command doesn't move "
            'its keys. Nothing was moved.'
        )

    def test_split_pair(self, fake, home, capsys):
        write(
            home,
            f'[profile ci]\naws_access_key_id = {CI_ID}\n',
            f'[ci]\naws_secret_access_key = {CI_SECRET}\n',
        )
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has parts of an access key pair in "
            '~/.aws/credentials [ci] and ~/.aws/config [profile ci], so the '
            "AWS CLI can't use them as a pair. Put both keys in one section, "
            'then run this command again.'
        )

    def test_a_lone_key_id_hides_a_pair_in_the_config(
        self, fake, home, capsys
    ):
        # botocore stops at the credentials file's key ID, so that's the
        # section to fix, not the whole pair in [profile ci].
        write(
            home,
            f'[profile ci]\n{PAIR}',
            f'[ci]\naws_access_key_id = {CI_ID}\n',
        )
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has no aws_secret_access_key in "
            "~/.aws/credentials [ci], so the AWS CLI can't use its keys. Add "
            'aws_secret_access_key there on a line of its own, not indented, '
            'then run this command again.'
        )

    def test_two_lone_key_ids(self, fake, home, capsys):
        # No secret in either file, so the section botocore stops at is the
        # one to fix, not both.
        write(
            home,
            f'[profile ci]\naws_access_key_id = {OTHER_ID}\n',
            f'[ci]\naws_access_key_id = {CI_ID}\n',
        )
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has no aws_secret_access_key in "
            "~/.aws/credentials [ci], so the AWS CLI can't use its keys. Add "
            'aws_secret_access_key there on a line of its own, not indented, '
            'then run this command again.'
        )

    def test_two_lone_secrets(self, fake, home, capsys):
        # No key ID in either file, so botocore uses neither section: the
        # credentials file's, read first, is the one to fix.
        write(
            home,
            f'[profile ci]\naws_secret_access_key = {CI_SECRET}\n',
            f'[ci]\naws_secret_access_key = {CI_SECRET}\n',
        )
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has no aws_access_key_id in "
            "~/.aws/credentials [ci], so the AWS CLI can't use its keys. Add "
            'aws_access_key_id there on a line of its own, not indented, '
            'then run this command again.'
        )

    @pytest.mark.parametrize(
        'section, missing',
        [
            (f'aws_access_key_id = {CI_ID}\n', 'aws_secret_access_key'),
            (
                f'aws_access_key_id = {CI_ID}\n'
                f'  aws_secret_access_key = {CI_SECRET}\n',
                'aws_secret_access_key',
            ),
            (f'aws_secret_access_key = {CI_SECRET}\n', 'aws_access_key_id'),
        ],
        ids=['lone-key-id', 'indented-secret', 'lone-secret'],
    )
    def test_half_a_pair(self, fake, home, capsys, section, missing):
        write(home, '[profile ci]\n', f'[ci]\n{section}')
        assert self.check(fake, home, capsys) == (
            f"Profile 'ci' has no {missing} in ~/.aws/credentials [ci], so "
            f"the AWS CLI can't use its keys. Add {missing} there on a line "
            'of its own, not indented, then run this command again.'
        )

    @pytest.mark.parametrize(
        'section, empty',
        [
            (
                f'aws_access_key_id = {CI_ID}\naws_secret_access_key =\n',
                'aws_secret_access_key',
            ),
            (
                'aws_access_key_id =\naws_secret_access_key =\n',
                'aws_access_key_id and aws_secret_access_key',
            ),
        ],
        ids=['secret', 'both'],
    )
    def test_empty_key(self, fake, home, capsys, section, empty):
        write(home, '[profile ci]\n', f'[ci]\n{section}')
        assert self.check(fake, home, capsys) == (
            f"Profile 'ci' has an empty {empty} in ~/.aws/credentials [ci]. "
            'Enter the keys there, then run this command again.'
        )
        assert_not_called(fake)

    @pytest.mark.parametrize('profile', ["it's", 'a"b', 'x\\y'])
    def test_a_section_the_cli_cant_read(self, fake, home, capsys, profile):
        write(home, '', f'[{profile}]\n{PAIR}')
        assert self.check(fake, home, capsys, profile=profile) == (
            "The AWS CLI can't read the section "
            f'[profile {profile}] this command would add to ~/.aws/config '
            f"for profile '{profile}'. Rename the profile, then run this "
            'command again.'
        )

    def test_two_config_sections(self, fake, home, capsys):
        write(
            home,
            '[default]\nregion = us-west-2\n[profile default]\n',
            f'[default]\n{PAIR}',
        )
        assert self.check(fake, home, capsys, profile='default') == (
            "~/.aws/config has two sections for profile 'default'. Fix the "
            'file, then run this command again.'
        )

    def test_credential_storage_file(self, fake, home, capsys):
        write(
            home, '[profile ci]\ncredential_storage = file\n', f'[ci]\n{PAIR}'
        )
        assert self.check(fake, home, capsys).startswith(
            "Profile 'ci' has credential_storage = file, so its keys stay in "
            'files.'
        )

    def test_invalid_credential_storage(self, fake, home, capsys):
        write(
            home, '[profile ci]\ncredential_storage = daemn\n', f'[ci]\n{PAIR}'
        )
        assert self.check(fake, home, capsys) == (
            'Invalid value "daemn" for credential_storage in profile "ci". '
            'Use "daemon" or "file".'
        )

    def test_storage_variable_file(self, fake, home, capsys, monkeypatch):
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'file')
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        assert self.check(fake, home, capsys) == (
            'AWS_CREDENTIAL_STORAGE=file is set. Unset it or set it to '
            'daemon, then run this command again.'
        )
        assert_not_called(fake)

    def test_storage_variable_typo(self, fake, home, capsys, monkeypatch):
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'deamon')
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        assert self.check(fake, home, capsys) == (
            'Invalid value "deamon" for AWS_CREDENTIAL_STORAGE. Use "daemon" '
            'or "file".'
        )

    def test_storage_variable_isnt_consent(
        self, fake, home, capsys, monkeypatch
    ):
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'daemon')
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys)
        assert run.rc == 253
        assert run.error == (
            'Nothing was moved. To move without a question, add --yes.'
        )
        assert snapshot(home) == before

    def test_no_such_profile(self, fake, home, capsys):
        # The CLI itself stops at a --profile that's in neither file,
        # before the command runs.
        before = snapshot(home)
        capsys.readouterr()
        argv = ['configure', 'secure-credentials', '--yes']
        rc = create_clidriver().main([*argv, '--profile', 'ci'])
        assert rc == 253
        assert capsys.readouterr().err.strip() == (
            'aws: [ERROR]: The config profile (ci) could not be found'
        )
        assert snapshot(home) == before
        assert_not_called(fake)

    def test_pointer_in_credentials_file(self, fake, home, capsys):
        # credential_daemon in ~/.aws/credentials [ci], naming nothing,
        # next to a pair: a pointer is set, so it's refused as a pointer to
        # a missing credential with keys, and nothing is written to either
        # file.
        write(home, '', f'[ci]\ncredential_daemon = keys.x\n{PAIR}')
        assert self.check(fake, home, capsys).startswith(
            'credential_daemon = keys.x names nothing in the credential '
            'daemon. Nothing was moved.'
        )

    def test_mfa_profile_isnt_moved_yet(self, fake, home, capsys):
        write(home, f'[profile ci]\nmfa_serial = {DEVICE}\n', f'[ci]\n{PAIR}')
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has mfa_serial, and this command can't move a "
            'profile with an MFA device yet. Nothing was moved. To store '
            'its keys with the device, run aws configure --profile ci and '
            'enter them.'
        )

    def test_replace_missing_isnt_done_yet(self, fake, home, capsys):
        write(home, '[profile ci]\n' + POINTER, f'[ci]\n{PAIR}')
        assert self.check(fake, home, capsys) == (
            'credential_daemon = keys.ci names nothing in the credential '
            'daemon. Nothing was moved. Remove credential_daemon from '
            "profile 'ci', then run this command again."
        )

    def test_name_held_by_another_tool(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER)
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        error = self.check(fake, home, capsys)
        assert error.startswith(
            "The credential daemon already has a credential named 'keys.ci'."
        )
        assert error.endswith('Nothing was moved.')

    def test_no_profile_named(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes', profile=None)
        assert run.rc == 252
        assert run.error == 'Add --profile NAME to name the profile to move.'
        assert snapshot(home) == before
        assert_not_called(fake)

    def test_aws_profile_doesnt_name_one(
        self, fake, home, capsys, monkeypatch
    ):
        monkeypatch.setenv('AWS_PROFILE', 'ci')
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes', profile=None)
        assert run.rc == 252
        assert run.error == 'Add --profile NAME to name the profile to move.'
        assert snapshot(home) == before
        assert_not_called(fake)


class TestDaemon:
    def test_daemon_not_running(self, home, capsys, monkeypatch):
        monkeypatch.setenv(
            'AWS_CREDENTIAL_DAEMON_SOCKET', str(home / 'missing.sock')
        )
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 253
        assert run.error.endswith('Then try again. Nothing was moved.')
        assert snapshot(home) == before

    def test_unsupported_platform(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        with mock.patch(
            'awscli.customizations.credential_daemon.client.'
            'CredentialDaemonClient.list_credentials',
            side_effect=CredentialDaemonUnsupportedPlatformError(
                error_msg='Not here.'
            ),
        ):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 253
        assert "isn't available on this platform" in run.err
        assert run.error.endswith('Nothing was moved.')
        assert snapshot(home) == before

    def test_daemon_error_listing_its_credentials(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        with mock.patch(
            'awscli.customizations.credential_daemon.client.'
            'CredentialDaemonClient.list_credentials',
            side_effect=CredentialDaemonProtocolError(
                error_msg='The reply was cut\x1b[2J short'
            ),
        ):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 253
        assert run.error == 'The reply was cut[2J short. Nothing was moved.'
        assert snapshot(home) == before

    def leftover(self, fake, principal=DEFAULT_IAM_USER_PRINCIPAL):
        """keys.ci as an earlier run left it, recording ``principal``."""
        fake.seed(
            'keys.ci', kind=KIND_IAM_USER, principal=principal, tags=CLI_TAGS
        )

    @pytest.mark.parametrize(
        'recorded', [OTHER_IAM_USER, None], ids=['another-user', 'no-record']
    )
    def test_leftover_waits_for_approval(self, fake, home, capsys, recorded):
        # The leftover is another IAM user's, or the credential daemon has
        # no record of whose it is.
        self.leftover(fake, recorded)
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 253
        assert len(fake.approval_requests()) == 1
        assert (
            '  keys.ci is already in the credential daemon, and no profile '
            'names it; it will be replaced, and the keys in it now are '
            'discarded (the credential daemon may ask you to approve).\n'
        ) in run.out
        assert run.err.rstrip().endswith(
            'Nothing was moved. After you approve, run this command again.'
        )
        assert snapshot(home) == before
        assert stored(fake) != (CI_ID, CI_SECRET)

    def test_after_approving(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        secure_credentials(capsys, '--yes')
        fake.approve()
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.out.endswith(MOVED + REMOVED)
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == ''

    def test_same_users_leftover(self, fake, home, capsys):
        self.leftover(fake)
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes')
        assert (
            '  keys.ci is already in the credential daemon, and no profile '
            'names it; it will be replaced'
        ) in run.out
        if same_user_replace_waits(fake):
            assert_replace_waited(run, home, before)
            return
        assert run.rc == 0
        assert run.out.endswith(MOVED + REMOVED)
        assert_no_approval_asked(fake)
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == ''

    # Fake-only: it makes the fake fail the read-back.
    @pytest.mark.fake_only
    def test_read_back_fails(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        fake.fail_next('credential/get', 'STS_ERROR', 'InvalidClientTokenId')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 253
        assert run.error == (
            f"{NOT_USED}the credential daemon couldn't get credentials with "
            f'them (InvalidClientTokenId (STS_ERROR)). {FIX}'
        )
        assert snapshot(home) == before
        assert_no_approval_asked(fake)
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert fake.credential('keys.ci').tags == CLI_TAGS

    # Fake-only: it makes the fake fail the read-back.
    @pytest.mark.fake_only
    def test_read_back_fails_then_a_rerun_replaces_the_leftover(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        fake.fail_next('credential/get', 'STS_ERROR', 'InvalidClientTokenId')
        assert secure_credentials(capsys, '--yes').rc == 253
        # The customer fixes the secret in the file and runs it again.
        write(home, credentials=f'[ci]\n{PAIR.replace(CI_SECRET, "fixed")}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert 'it will be replaced' in run.out
        assert run.out.endswith(MOVED + REMOVED)
        assert_no_approval_asked(fake)
        assert_stored(fake, (CI_ID, 'fixed'))
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == ''


class TestFilesAndInterrupts:
    def test_config_not_utf8_at_the_pointer_write(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            # The config file is edited while the question waits.
            (home / 'config').write_bytes(b'[profile ci]\n# \xff\n')
            return True

        run = secure_credentials(capsys, tty=True, answer=edit)
        assert run.rc == 253
        assert run.error.startswith(NOT_USED)
        assert run.error.endswith(FIX)
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert_no_approval_asked(fake)

    @skip_if_root('root ignores file permissions')
    def test_config_not_writable(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        (home / 'config').chmod(0o400)
        try:
            run = secure_credentials(capsys, '--yes')
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 253
        assert run.error.startswith(NOT_USED)
        assert run.error.endswith(FIX)
        assert read(home, 'config') == '[profile ci]\n'
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert_no_approval_asked(fake)

    @skip_if_root('root ignores file permissions')
    def test_config_not_writable_then_a_rerun_replaces_the_leftover(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        (home / 'config').chmod(0o400)
        try:
            assert secure_credentials(capsys, '--yes').rc == 253
        finally:
            (home / 'config').chmod(0o600)
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes')
        assert 'it will be replaced' in run.out
        if same_user_replace_waits(fake):
            assert_replace_waited(run, home, before)
            return
        assert run.rc == 0
        assert run.out.endswith(MOVED + REMOVED)
        assert_no_approval_asked(fake)
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == ''

    @skip_if_root('root ignores file permissions')
    def test_credentials_not_writable(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        (home / 'credentials').chmod(0o400)
        try:
            run = secure_credentials(capsys, '--yes')
        finally:
            (home / 'credentials').chmod(0o600)
        assert run.rc == 1
        assert run.out.endswith(MOVED)
        assert (
            "The old keys in ~/.aws/credentials [ci] couldn't be removed"
            in (run.err)
        )
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        # The profile names the keys, so they stay stored.
        assert_stored(fake, (CI_ID, CI_SECRET))

    def test_a_pair_edited_after_the_plan_stays(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            # The secret is changed in the file while the question waits.
            write(home, credentials=f'[ci]\n{PAIR}'.replace(CI_SECRET, 'x'))
            return True

        run = secure_credentials(capsys, tty=True, answer=edit)
        assert run.rc == 1
        assert (
            'Kept the old keys in ~/.aws/credentials [ci]: they changed '
            'while this command ran.'
        ) in run.err
        assert run.out.endswith(MOVED)
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert stored(fake) == (CI_ID, CI_SECRET)

    def test_a_pair_edited_while_the_plan_reads_the_daemon_stays(
        self, fake, home, capsys
    ):
        # The keys are rotated in the file between the read of the files
        # and the credential daemon's list.
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        rotated = f'[ci]\n{OTHER_PAIR}'
        real = KeysStore.rows

        def rotate(store):
            write(home, credentials=rotated)
            return real(store)

        with mock.patch.object(
            KeysStore, 'rows', autospec=True, side_effect=rotate
        ):
            run = secure_credentials(capsys, '--yes')
        assert run.rc != 0
        assert read(home, 'credentials') == rotated

    def test_a_source_profile_user_added_while_asked_keeps_the_keys(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            # Another profile starts using ci's keys while the question
            # waits: the question didn't name it, so the keys stay.
            write(home, config=f'[profile ci]\n{role_user("dev")}')
            return True

        run = secure_credentials(capsys, tty=True, answer=edit)
        assert run.rc == 1
        assert (
            'Kept the old keys in ~/.aws/credentials [ci]: they changed '
            'while this command ran.'
        ) in run.err
        assert "Profile 'dev'" not in run.out
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'

    def test_ctrl_c_at_the_read_back(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        with mock.patch(
            'botocore.credential_daemon.client.CredentialDaemonClient.'
            'get_credentials',
            side_effect=KeyboardInterrupt,
        ):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 130
        assert snapshot(home) == before
        assert fake.credential('keys.ci').tags == CLI_TAGS
        # Running it again replaces what the first run stored, then moves.
        run = secure_credentials(capsys, '--yes')
        if same_user_replace_waits(fake):
            assert_replace_waited(run, home, before)
            return
        assert run.rc == 0
        assert run.out.endswith(MOVED + REMOVED)
        assert_no_approval_asked(fake)
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert read(home, 'config') == '[profile ci]\n' + POINTER

    def test_ctrl_c_before_the_removal(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        with mock.patch(
            'awscli.customizations.credential_daemon.keys.deletion.apply',
            side_effect=KeyboardInterrupt,
        ):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 130
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        # Running it again keeps the pair, with a note.
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' already uses the credential daemon (keys.ci).\n"
        )
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'


class TestHelp:
    def test_help_names_the_command(self, capsys):
        from tests.functional.credential_daemon.login_helpers import (
            rendered_help,
        )

        text = rendered_help('configure', 'secure-credentials')
        assert 'secure-credentials' in text
        assert '--yes' in text
