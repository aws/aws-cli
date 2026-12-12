# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import os
import re
import socket

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.exceptions import (
    ConfigParseError,
    CredentialDaemonNotRunningError,
    CredentialDaemonUnsupportedPlatformError,
)

from awscli.customizations.credential_daemon.names import (
    CLI_TAGS,
    tagged_credential_name,
)
from awscli.testutils import create_clidriver
from tests import mock
from tests.utils.credential_daemon import (
    DEFAULT_IAM_USER_PRINCIPAL,
    KIND_IAM_USER,
    KIND_LOGIN,
)
from tests.utils.credential_daemon.skips import skip_if_root

MIGRATE = 'awscli.customizations.configure.credential_daemon_migrate'
COMMAND = 'awscli.customizations.configure.migratecreds'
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
WARNING = (
    'Programs using these profiles get temporary credentials instead of '
    'the keys. Some SDKs and tools that read ~/.aws/credentials directly '
    "can't use them after this.\n"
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
DELETION_APPLY = 'awscli.customizations.credential_daemon.keys.deletion.apply'
NAME_THEM = 'Name the profiles to move: add --profile NAME or --all.'


def role_user(name):
    """A profile that assumes a role with ci's keys."""
    return (
        f'[profile {name}]\n'
        f'role_arn = arn:aws:iam::111122223333:role/{name}\n'
        'source_profile = ci\n'
    )


@pytest.fixture(autouse=True)
def no_metadata(monkeypatch):
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')


@pytest.fixture
def home(home_aws_dir, daemon_env):
    (home_aws_dir / 'credentials').chmod(0o600)
    return home_aws_dir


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


class Picker:
    """Stands in for the list the customer picks profiles from: records
    the rows it shows, then unchecks ``uncheck`` (or raises ``raises``)."""

    def __init__(self, uncheck=(), raises=None):
        self.uncheck = set(uncheck)
        self.raises = raises
        self.shown = None
        self.message = None

    def __call__(self, message, items, display_format=None):
        self.message = message
        self.shown = [display_format(item) for item in items]
        if self.raises is not None:
            raise self.raises
        return [item for item in items if item.profile not in self.uncheck]


def migrate(capsys, *args, profile='ci', tty=False, answer=True, picker=None):
    """aws configure migrate-to-credential-daemon, with a terminal when
    ``tty``, answering ``answer`` (or raising it) at the question, and
    ``picker`` (a ``Picker``) at the list."""
    capsys.readouterr()
    ask = mock.Mock()
    if callable(answer) or isinstance(answer, BaseException):
        ask.side_effect = answer
    else:
        ask.return_value = answer
    picker = picker or Picker(raises=AssertionError('no list expected'))
    argv = ['configure', 'migrate-to-credential-daemon', *args]
    if profile is not None:
        argv += ['--profile', profile]
    with mock.patch(f'{MIGRATE}.in_a_terminal', return_value=tty):
        with mock.patch(f'{MIGRATE}.yes_no_choice', ask):
            with mock.patch(f'{COMMAND}.multiselect_choice', picker):
                rc = create_clidriver().main(argv)
    out = capsys.readouterr()
    for secret in (CI_SECRET, OTHER_SECRET):
        assert secret not in out.out + out.err
    return Run(rc, out.out, out.err, ask.call_args_list)


def deletion_apply():
    from awscli.customizations.credential_daemon.keys import deletion

    return deletion.apply


def stored(fake, name='keys.ci'):
    credential = fake.credential(name)
    if credential is None:
        return None
    secrets = credential.secrets
    return (secrets['access_key_id'], secrets['secret_access_key'])


def methods(fake):
    return [method for method, _ in fake.calls]


class TestMove:
    def test_pair_in_credentials_section_in_config(self, fake, home, capsys):
        write(home, '[profile ci]\nregion = eu-west-1\n', f'[ci]\n{PAIR}')
        run = migrate(capsys, tty=True)
        assert run.rc == 0
        assert run.out == PLAN_REMOVE + WARNING + MOVED + REMOVED
        assert run.err.startswith(PREVIEW)
        assert run.asked == [mock.call('Continue? [Y/n] ', default=True)]
        assert stored(fake) == (CI_ID, CI_SECRET)
        assert fake.credential('keys.ci').kind == KIND_IAM_USER
        assert fake.credential('keys.ci').tags == CLI_TAGS
        assert read(home, 'config') == (
            '[profile ci]\nregion = eu-west-1\n' + POINTER
        )
        assert read(home, 'credentials') == ''

    def test_region_goes_with_the_keys(self, fake, home, capsys):
        write(home, '[profile ci]\nregion = eu-west-1\n', f'[ci]\n{PAIR}')
        migrate(capsys, '--yes')
        (bootstrap,) = (
            p for m, p in fake.calls if m == 'credential/bootstrap'
        )
        assert bootstrap['provider']['region'] == 'eu-west-1'

    def test_no_changes_nothing(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = migrate(capsys, tty=True, answer=False)
        assert run.rc == 0
        assert run.out.endswith(WARNING + 'Nothing was moved.\n')
        assert snapshot(home) == before
        assert fake.credential('keys.ci') is None

    def test_no_terminal_without_yes(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = migrate(capsys)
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
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert run.err.startswith(PREVIEW)
        assert run.out == PLAN_REMOVE + WARNING + MOVED + REMOVED
        assert run.asked == []
        assert read(home, 'config') == '[profile ci]\n' + POINTER

    def test_pair_in_the_config_file(self, fake, home, capsys):
        write(home, f'[profile ci]\nregion = us-west-2\n{PAIR}', '')
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert run.out.endswith(
            MOVED + "Removed the old keys for profile 'ci' from "
            '~/.aws/config [profile ci].\n'
        )
        assert read(home, 'config') == (
            '[profile ci]\nregion = us-west-2\n' + POINTER
        )
        assert stored(fake) == (CI_ID, CI_SECRET)

    def test_default_profile(self, fake, home, capsys):
        write(home, '[default]\nregion = us-west-2\n', f'[default]\n{PAIR}')
        run = migrate(capsys, '--yes', profile='default')
        assert run.rc == 0
        assert read(home, 'config') == (
            '[default]\nregion = us-west-2\n'
            'credential_daemon = keys.default\n'
        )
        assert read(home, 'credentials') == ''
        assert stored(fake, 'keys.default') == (CI_ID, CI_SECRET)

    def test_second_pair_in_config_stays(self, fake, home, capsys):
        write(home, f'[profile ci]\n{OTHER_PAIR}', f'[ci]\n{PAIR}')
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert run.out.endswith(MOVED + REMOVED)
        assert (
            'Note: ~/.aws/config [profile ci] still has aws_access_key_id '
            "and aws_secret_access_key, which the CLI doesn't use."
        ) in run.err
        assert read(home, 'config') == f'[profile ci]\n{OTHER_PAIR}{POINTER}'
        assert stored(fake) == (CI_ID, CI_SECRET)

    def test_source_profile_user_is_named_and_the_keys_go(
        self, fake, home, capsys
    ):
        config = f'[profile ci]\n{role_user("dev")}'
        write(home, config, f'[ci]\n{PAIR}')
        run = migrate(capsys, '--yes')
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
        assert stored(fake) == (CI_ID, CI_SECRET)

    def test_two_source_profile_users_are_named(self, fake, home, capsys):
        config = f'[profile ci]\n{role_user("admin")}{role_user("ops")}'
        write(home, config, f'[ci]\n{PAIR}')
        run = migrate(capsys, '--yes')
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
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert 'source_profile' not in run.out + run.err
        assert run.out.endswith(MOVED + REMOVED)
        assert read(home, 'credentials') == ''

    def test_source_profile_user_and_a_second_pair(self, fake, home, capsys):
        # The used pair goes; the shadowed pair in the config file stays,
        # with keys' note.
        config = f'[profile ci]\n{OTHER_PAIR}{role_user("dev")}'
        write(home, config, f'[ci]\n{PAIR}')
        run = migrate(capsys, '--yes')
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
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert "they stay in ~/.aws/credentials [ci]" in run.out
        assert 'source_profile' not in run.out + run.err
        assert read(home, 'credentials') == credentials

    def test_same_pair_in_another_profile_isnt_touched(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}[ci2]\n{PAIR}')
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert read(home, 'credentials') == f'[ci2]\n{PAIR}'

    def test_profile_only_in_credentials(self, fake, home, capsys):
        write(home, '', f'[ci]\n{PAIR}')
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert run.out == (
            PLAN_REMOVE + ADDED_LINE + WARNING + MOVED_ADDED + REMOVED
        )
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == ''

    def test_default_with_no_config_file(self, fake, home, capsys):
        os.remove(home / 'config')
        write(home, credentials=f'[default]\n{PAIR}')
        run = migrate(capsys, '--yes', profile='default')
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
        run = migrate(capsys, '--yes')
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
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert (
            '  ci: keys move into the credential daemon; they stay in '
            "~/.aws/credentials [ci]: the AWS CLI can't edit that section.\n"
        ) in run.out
        assert run.out.endswith(MOVED)
        assert "Note: The old keys stay in ~/.aws/credentials [ci]" in run.err
        assert read(home, 'credentials') == credentials
        assert stored(fake) == (CI_ID, CI_SECRET)

    def test_ctrl_d_at_the_question_is_ctrl_c(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = migrate(capsys, tty=True, answer=EOFError)
        assert run.rc == 130
        assert snapshot(home) == before
        assert fake.credential('keys.ci') is None


class TestNothingToMove:
    def test_only_a_session_token(self, fake, home, capsys):
        write(home, '', '[ci]\naws_session_token = token\n')
        run = migrate(capsys)
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' has no access keys in ~/.aws/config or "
            '~/.aws/credentials.\n'
        )
        assert fake.calls == []

    def test_already_in_the_daemon(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n' + POINTER, '')
        run = migrate(capsys)
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' already uses the credential daemon (keys.ci).\n"
        )

    def test_already_with_a_pair_left(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n' + POINTER, f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = migrate(capsys, '--yes')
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
        run = migrate(capsys)
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' signs in through the credential daemon "
            '(login.ci); it has no keys to move.\n'
        )


class TestNotMoved:
    """Each refuses with nothing stored or written, and exits 253."""

    def check(self, fake, home, capsys, *args, profile='ci'):
        before = snapshot(home)
        run = migrate(capsys, '--yes', *args, profile=profile)
        assert run.rc == 253, run.err
        assert snapshot(home) == before
        assert [m for m in methods(fake) if m != 'credential/list'] == []
        return run.error

    def test_a_file_that_cant_be_parsed_when_the_keys_are_read(
        self, fake, home, capsys
    ):
        # The CLI parses both files when it starts, so this is a file
        # edited after that: the keys read raises.
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        with mock.patch(
            f'{MIGRATE}.profile_keys.read',
            side_effect=ConfigParseError(path='~/.aws/credentials'),
        ):
            error = self.check(fake, home, capsys)
        assert error == (
            'Unable to parse config file: ~/.aws/credentials. Nothing was '
            'moved.'
        )
        assert fake.calls == []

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
        assert fake.calls == []

    def test_role_arn_with_a_stray_pair(self, fake, home, capsys):
        write(
            home,
            '[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/Dev\n'
            'source_profile = ci\n',
            f'[dev]\n{PAIR}',
        )
        assert self.check(fake, home, capsys, profile='dev') == (
            "Profile 'dev' uses role_arn, so the AWS CLI doesn't use its "
            'keys. Nothing was moved.'
        )

    def test_role_arn_in_credentials(self, fake, home, capsys):
        write(
            home,
            '',
            f'[ci]\nrole_arn = arn:aws:iam::111122223333:role/Ci\n{PAIR}',
        )
        assert 'uses role_arn' in self.check(fake, home, capsys)

    def test_credential_process(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\ncredential_process = /bin/true\n',
            f'[ci]\n{PAIR}',
        )
        assert 'uses credential_process' in self.check(fake, home, capsys)

    def test_sso_with_account_and_role(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\nsso_session = acme\nsso_account_id = 111122223333\n'
            'sso_role_name = Dev\n[sso-session acme]\n'
            'sso_start_url = https://acme.awsapps.com/start\n'
            'sso_region = us-east-1\n',
            f'[ci]\n{PAIR}',
        )
        assert 'uses sso_session' in self.check(fake, home, capsys)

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
        assert fake.calls == []

    def test_login_session(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\nlogin_session = arn:aws:iam::111122223333:user/ci\n',
            f'[ci]\n{PAIR}',
        )
        assert 'uses login_session' in self.check(fake, home, capsys)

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
        assert fake.calls == []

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
        run = migrate(capsys)
        assert run.rc == 253
        assert run.error == (
            'Nothing was moved. To move without a question, add --yes.'
        )
        assert snapshot(home) == before

    def test_no_such_profile(self, fake, home, capsys):
        # The CLI itself stops at a --profile that's in neither file,
        # before the command runs.
        before = snapshot(home)
        run = migrate(capsys, '--yes')
        assert run.rc == 253
        assert run.err.strip() == (
            'aws: [ERROR]: The config profile (ci) could not be found'
        )
        assert snapshot(home) == before
        assert fake.calls == []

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
        run = migrate(capsys, '--yes', profile=None)
        assert run.rc == 252
        assert run.error == NAME_THEM
        assert snapshot(home) == before
        assert fake.calls == []

    def test_aws_profile_doesnt_name_one(
        self, fake, home, capsys, monkeypatch
    ):
        monkeypatch.setenv('AWS_PROFILE', 'ci')
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = migrate(capsys, '--yes', profile=None)
        assert run.rc == 252
        assert run.error == NAME_THEM
        assert snapshot(home) == before
        assert fake.calls == []


class TestDaemon:
    def test_daemon_not_running(self, home, capsys, monkeypatch):
        monkeypatch.setenv(
            'AWS_CREDENTIAL_DAEMON_SOCKET', str(home / 'missing.sock')
        )
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = migrate(capsys, '--yes')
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
            run = migrate(capsys, '--yes')
        assert run.rc == 253
        assert "isn't available on this platform" in run.err
        assert run.error.endswith('Nothing was moved.')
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
        run = migrate(capsys, '--yes')
        assert run.rc == 253
        assert len(fake.approval_requests()) == 1
        assert (
            '  keys.ci is already in the credential daemon from an earlier '
            'run; it will be replaced (the credential daemon may ask you to '
            'approve).\n'
        ) in run.out
        assert run.err.rstrip().endswith(
            'Nothing was moved. After you approve, run this command again.'
        )
        assert snapshot(home) == before
        assert stored(fake) != (CI_ID, CI_SECRET)

    def test_after_approving(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        migrate(capsys, '--yes')
        fake.approve()
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert run.out.endswith(MOVED + REMOVED)
        assert stored(fake) == (CI_ID, CI_SECRET)
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == ''

    def test_same_users_leftover_moves_without_approval(
        self, fake, home, capsys
    ):
        self.leftover(fake)
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert (
            '  keys.ci is already in the credential daemon from an earlier '
            'run; it will be replaced'
        ) in run.out
        assert run.out.endswith(MOVED + REMOVED)
        assert not fake.approval_requests()
        assert stored(fake) == (CI_ID, CI_SECRET)
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == ''

    def test_read_back_fails(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        fake.fail_next('credential/get', 'STS_ERROR', 'InvalidClientTokenId')
        run = migrate(capsys, '--yes')
        assert run.rc == 253
        assert run.error == (
            "The credential daemon couldn't get credentials with the keys of "
            "profile 'ci' (InvalidClientTokenId (STS_ERROR)). Nothing was "
            'moved.'
        )
        assert snapshot(home) == before
        assert fake.credential('keys.ci') is None

    def test_read_back_fails_and_undo_waits(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        fake.fail_next('credential/get', 'STS_ERROR', 'InvalidClientTokenId')
        fake.need_approval_next('credential/remove', 'remove keys.ci')
        run = migrate(capsys, '--yes')
        assert run.rc == 253
        assert run.error.endswith(
            'Nothing was moved. keys.ci may still be in the credential '
            'daemon; no profile names it.'
        )
        assert snapshot(home) == before
        assert fake.credential('keys.ci').tags == CLI_TAGS

    def test_config_not_utf8_at_the_pointer_write(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            # The config file is edited while the question waits.
            (home / 'config').write_bytes(b'[profile ci]\n# \xff\n')
            return True

        run = migrate(capsys, tty=True, answer=edit)
        assert run.rc == 253
        assert run.error.endswith('Nothing was moved.')
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        assert fake.credential('keys.ci') is None

    @skip_if_root('root ignores file permissions')
    def test_config_not_writable(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        (home / 'config').chmod(0o400)
        try:
            run = migrate(capsys, '--yes')
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 253
        assert run.error.endswith('Nothing was moved.')
        assert read(home, 'config') == '[profile ci]\n'
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        assert fake.credential('keys.ci') is None

    @skip_if_root('root ignores file permissions')
    def test_credentials_not_writable(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        (home / 'credentials').chmod(0o400)
        try:
            run = migrate(capsys, '--yes')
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
        assert stored(fake) == (CI_ID, CI_SECRET)

    def test_a_pair_edited_after_the_plan_stays(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            # The secret is changed in the file while the question waits.
            write(home, credentials=f'[ci]\n{PAIR}'.replace(CI_SECRET, 'x'))
            return True

        run = migrate(capsys, tty=True, answer=edit)
        assert run.rc == 1
        assert (
            'Kept the old keys in ~/.aws/credentials [ci]: they changed '
            'while this command ran.'
        ) in run.err
        assert run.out.endswith(MOVED)
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert stored(fake) == (CI_ID, CI_SECRET)

    def test_a_source_profile_user_added_while_asked_keeps_the_keys(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            # Another profile starts using ci's keys while the question
            # waits: the question didn't name it, so the keys stay.
            write(home, config=f'[profile ci]\n{role_user("dev")}')
            return True

        run = migrate(capsys, tty=True, answer=edit)
        assert run.rc == 1
        assert (
            'Kept the old keys in ~/.aws/credentials [ci]: they changed '
            'while this command ran.'
        ) in run.err
        assert "Profile 'dev'" not in run.out
        assert stored(fake) == (CI_ID, CI_SECRET)
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'

    def test_ctrl_c_before_the_removal(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        with mock.patch(
            'awscli.customizations.credential_daemon.keys.deletion.apply',
            side_effect=KeyboardInterrupt,
        ):
            run = migrate(capsys, '--yes')
        assert run.rc == 130
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        # Running it again keeps the pair, with a note.
        run = migrate(capsys, '--yes')
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' already uses the credential daemon (keys.ci).\n"
        )
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'


CI2_ID = 'AKIAIOSFODNN7EXAMPL2'
TOKEN_ID = 'ASIAIOSFODNN7EXAMPLE'
CI2_PAIR = PAIR.replace(CI_ID, CI2_ID)
TWO = "Move 2 profiles into the credential daemon?\n"
CI2_REMOVE = (
    '  ci2: keys move into the credential daemon and are removed from '
    '~/.aws/credentials [ci2].\n'
)
CI_REMOVE = (
    '  ci: keys move into the credential daemon and are removed from '
    '~/.aws/credentials [ci].\n'
)
MOVED_CI2 = "Moved profile 'ci2' to the credential daemon.\n"
REMOVED_CI2 = (
    "Removed the old keys for profile 'ci2' from ~/.aws/credentials [ci2].\n"
)
DEV_ROLE = (
    "Not moved: Profile 'dev' uses role_arn, so the AWS CLI doesn't use "
    'its keys.\n'
)
NOTHING_TO_MOVE = (
    'No profile has access keys in ~/.aws/config or ~/.aws/credentials to '
    'move.\n'
)


def two_profiles(home, config='', credentials=''):
    """ci and ci2, each with a pair in ~/.aws/credentials and a section
    in ~/.aws/config, plus ``config`` and ``credentials``."""
    write(
        home,
        '[profile ci]\n[profile ci2]\n' + config,
        f'[ci]\n{PAIR}[ci2]\n{CI2_PAIR}' + credentials,
    )


def moved(home, *profiles):
    config = read(home, 'config')
    return [p for p in profiles if f'credential_daemon = keys.{p}\n' in config]


class TestAll:
    def test_moves_every_profile(self, fake, home, capsys):
        # A source_profile user with a stray pair of its own isn't moved;
        # an SSO profile with no keys says nothing.
        two_profiles(
            home,
            role_user('dev') + '[profile sso1]\nsso_session = acme\n',
            f'[dev]\n{OTHER_PAIR}',
        )
        run = migrate(capsys, '--all', profile=None, tty=True)
        assert run.rc == 0
        assert run.out == (
            DEV_ROLE
            + TWO
            + CI_REMOVE
            + "  Profile 'dev' uses these keys through source_profile and "
            'will get them from the credential daemon too.\n'
            + CI2_REMOVE
            + WARNING
            + MOVED
            + REMOVED
            + "Profile 'dev' uses these keys through source_profile and now "
            'gets them from the credential daemon too.\n'
            + MOVED_CI2
            + REMOVED_CI2
            + 'Moved 2 profiles.\n'
        )
        assert run.asked == [mock.call('Continue? [Y/n] ', default=True)]
        assert run.err.count(PREVIEW) == 1
        assert 'sso1' not in run.out + run.err
        assert stored(fake) == (CI_ID, CI_SECRET)
        assert stored(fake, 'keys.ci2') == (CI2_ID, CI_SECRET)
        assert read(home, 'credentials') == f'[dev]\n{OTHER_PAIR}'
        assert fake.credential('keys.dev') is None

    def test_temporary_keys_dont_fail_the_run(self, fake, home, capsys):
        two_profiles(
            home,
            credentials=(
                f'[tok]\naws_access_key_id = {TOKEN_ID}\n'
                f'aws_secret_access_key = {CI_SECRET}\n'
                'aws_session_token = token\n'
            ),
        )
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert run.out.startswith(
            "Not moved: Profile 'tok' has temporary keys (an ASIA key ID or "
            'a session token); the credential daemon stores only long-term '
            'keys.\n'
        )
        assert run.out.endswith('Moved 2 profiles.\n')
        assert moved(home, 'ci', 'ci2', 'tok') == ['ci', 'ci2']

    def test_credential_storage_file_doesnt_fail_the_run(
        self, fake, home, capsys
    ):
        two_profiles(
            home,
            '[profile nope]\ncredential_storage = file\n',
            f'[nope]\n{OTHER_PAIR}',
        )
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert (
            "Not moved: Profile 'nope' has credential_storage = file, so its "
            'keys stay in files.'
        ) in run.out
        assert moved(home, 'ci', 'ci2', 'nope') == ['ci', 'ci2']
        assert f'[nope]\n{OTHER_PAIR}' in read(home, 'credentials')

    def test_a_split_pair_fails_the_run(self, fake, home, capsys):
        two_profiles(
            home,
            f'[profile split]\naws_access_key_id = {OTHER_ID}\n',
            f'[split]\naws_secret_access_key = {OTHER_SECRET}\n',
        )
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.err.startswith(PREVIEW)
        assert run.err.endswith(
            "Not moved: Profile 'split' has parts of an access key pair in "
            '~/.aws/credentials [split] and ~/.aws/config [profile split], so '
            "the AWS CLI can't use them as a pair. Put both keys in one "
            'section, then run this command again.\n'
        )
        assert run.out.startswith(TWO)
        assert run.out.endswith('Moved 2 profiles.\n')
        assert moved(home, 'ci', 'ci2', 'split') == ['ci', 'ci2']

    def test_profiles_to_fix_come_first(self, fake, home, capsys):
        two_profiles(
            home,
            role_user('dev') + '[profile split]\naws_access_key_id = x\n',
            f'[dev]\n{OTHER_PAIR}[split]\naws_secret_access_key = y\n',
        )
        run = migrate(capsys, '--all', '--yes', profile=None, answer=False)
        # dev is fine as it is (stdout); split needs fixing (stderr), and
        # prints first.
        assert run.out.startswith(DEV_ROLE)
        assert "Not moved: Profile 'split'" in run.err
        assert run.rc == 253

    def test_no_keys_and_a_typo_say_nothing(self, fake, home, capsys):
        two_profiles(home, '[profile typo]\ncredential_storage = daemn\n')
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert 'typo' not in run.out + run.err
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']

    def test_nothing_to_move(self, fake, home, capsys):
        write(
            home,
            role_user('dev') + '[profile sso1]\nsso_session = acme\n',
            '',
        )
        before = snapshot(home)
        run = migrate(capsys, '--all', profile=None, tty=True)
        assert run.rc == 0
        assert run.out == NOTHING_TO_MOVE
        assert run.err == ''
        assert run.asked == []
        assert fake.calls == []
        assert snapshot(home) == before

    def test_only_profiles_already_moved(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n' + POINTER, '')
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert run.out == NOTHING_TO_MOVE
        assert fake.calls == []

    def test_a_pair_left_after_a_move_keeps_its_note(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n' + POINTER, f'[ci]\n{PAIR}')
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' already uses the credential daemon (keys.ci).\n"
        )
        assert '~/.aws/credentials [ci] still has' in run.err
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'

    def test_a_pointer_to_a_sign_in_with_keys(self, fake, home, capsys):
        fake.seed('login.ci', kind=KIND_LOGIN)
        two_profiles(
            home,
            '[profile web]\ncredential_daemon = login.ci\n',
            f'[web]\n{OTHER_PAIR}',
        )
        run = migrate(capsys, '--all', '--yes', profile=None)
        # web works through its pointer, so it doesn't fail the run.
        assert run.rc == 0
        assert run.out.startswith(
            "Not moved: Profile 'web' signs in through the credential daemon "
            "(credential_daemon = login.ci), and access keys can't replace a "
            'sign-in. To use keys for it, remove credential_daemon from the '
            'profile, then run this command again.\n' + TWO
        )
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert f'[web]\n{OTHER_PAIR}' in read(home, 'credentials')

    @pytest.mark.parametrize(
        'recorded', [OTHER_IAM_USER, None], ids=['another-user', 'no-record']
    )
    def test_a_leftover_waits_and_the_rest_move(
        self, fake, home, capsys, recorded
    ):
        # keys.ci2 is another IAM user's, or has no record of whose it is,
        # so its replace waits for approval.
        fake.seed(
            'keys.ci2',
            kind=KIND_IAM_USER,
            principal=recorded,
            tags=CLI_TAGS,
        )
        two_profiles(home)
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.out.endswith(MOVED + REMOVED + 'Moved 1 profile.\n')
        assert "Not moved: profile 'ci2': " in run.err
        assert run.err.rstrip().endswith(
            'After you approve, run this command again.'
        )
        assert 'Nothing was moved' not in run.err
        assert moved(home, 'ci', 'ci2') == ['ci']
        # The replace went first, so ci's store didn't wait for it.
        stores = [
            p['credential']
            for m, p in fake.calls
            if m == 'credential/bootstrap'
        ]
        assert stores == ['keys.ci2', 'keys.ci']
        # After the approval, the same run moves ci2 and says nothing
        # about ci.
        fake.approve()
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert "'ci'" not in run.out
        assert run.out.endswith(MOVED_CI2 + REMOVED_CI2 + 'Moved 1 profile.\n')
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert read(home, 'credentials') == ''

    def test_a_same_user_leftover_moves_with_the_rest(
        self, fake, home, capsys
    ):
        fake.seed(
            'keys.ci2',
            kind=KIND_IAM_USER,
            principal=DEFAULT_IAM_USER_PRINCIPAL,
            tags=CLI_TAGS,
        )
        two_profiles(home)
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert run.out.endswith('Moved 2 profiles.\n')
        assert not fake.approval_requests()
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert stored(fake, 'keys.ci2') == (CI2_ID, CI_SECRET)
        assert read(home, 'credentials') == ''

    def test_daemon_stops_mid_run(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\n[profile ci2]\n[profile ci3]\n',
            f'[ci]\n{PAIR}[ci2]\n{CI2_PAIR}[ci3]\n{OTHER_PAIR}',
        )
        real = deletion_apply()

        def stop_after(*args, **kwargs):
            real(*args, **kwargs)
            fake.stop()

        with mock.patch(DELETION_APPLY, side_effect=stop_after):
            run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.out.endswith(MOVED + REMOVED + 'Moved 1 profile.\n')
        (ci2, ci3) = run.err.strip().splitlines()[-2:]
        assert ci2.startswith("Not moved: profile 'ci2': ")
        assert 'Nothing was moved' not in ci2
        assert ci3 == (
            "Not moved: profile 'ci3' (the credential daemon stopped "
            'answering).'
        )
        assert moved(home, 'ci', 'ci2', 'ci3') == ['ci']
        assert f'[ci2]\n{CI2_PAIR}[ci3]\n{OTHER_PAIR}' == read(
            home, 'credentials'
        )

    def test_a_removal_that_fails_exits_1(self, fake, home, capsys):
        two_profiles(home)
        real = deletion_apply()
        calls = []

        def fail_first(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise OSError('Read-only file system')
            return real(*args, **kwargs)

        with mock.patch(DELETION_APPLY, side_effect=fail_first):
            run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 1
        assert run.out.endswith(
            MOVED_CI2 + REMOVED_CI2 + 'Moved 2 profiles.\n'
        )
        assert "couldn't be removed" in run.err
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'

    def test_a_read_back_that_fails_doesnt_stop_the_run(
        self, fake, home, capsys
    ):
        two_profiles(home)
        fake.fail_next('credential/get', 'STS_ERROR', 'InvalidClientTokenId')
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert (
            "Not moved: profile 'ci': The credential daemon couldn't get "
            "credentials with the keys of profile 'ci' (InvalidClientTokenId "
            '(STS_ERROR)).\n'
        ) in run.err
        assert run.out.endswith(MOVED_CI2 + REMOVED_CI2 + 'Moved 1 profile.\n')
        assert moved(home, 'ci', 'ci2') == ['ci2']
        assert fake.credential('keys.ci') is None
        assert f'[ci]\n{PAIR}' in read(home, 'credentials')

    def read_back_unavailable(self, undo_fails):
        # Patches for a first read-back that can't reach the credential
        # daemon, and an undo after it that can't either when
        # ``undo_fails``.
        down = CredentialDaemonNotRunningError(error_msg='no socket')
        patches = [
            mock.patch(
                'botocore.credential_daemon.client.CredentialDaemonClient.'
                'get_credentials',
                side_effect=[down, None, None],
            )
        ]
        if undo_fails:
            patches.append(
                mock.patch(f'{MIGRATE}.remove_cli_keys', side_effect=down)
            )
        return patches

    def test_daemon_gone_at_the_read_back_stops_the_run(
        self, fake, home, capsys
    ):
        two_profiles(home)
        patches = self.read_back_unavailable(undo_fails=True)
        with patches[0], patches[1]:
            run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.err.strip().splitlines()[-1] == (
            "Not moved: profile 'ci2' (the credential daemon stopped "
            'answering).'
        )
        assert run.out.endswith('Nothing was moved.\n')
        assert moved(home, 'ci', 'ci2') == []
        assert read(home, 'credentials') == f'[ci]\n{PAIR}[ci2]\n{CI2_PAIR}'

    def test_a_read_back_alone_unreachable_doesnt_stop_the_run(
        self, fake, home, capsys
    ):
        # The undo still reaches the credential daemon, so the next
        # profile is tried.
        two_profiles(home)
        (patch,) = self.read_back_unavailable(undo_fails=False)
        with patch:
            run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert 'stopped answering' not in run.err
        assert run.out.endswith(MOVED_CI2 + REMOVED_CI2 + 'Moved 1 profile.\n')
        assert fake.credential('keys.ci') is None

    def test_daemon_stops_at_the_last_profile(self, fake, home, capsys):
        two_profiles(home)
        real = deletion_apply()

        def stop_after(*args, **kwargs):
            real(*args, **kwargs)
            fake.stop()

        with mock.patch(DELETION_APPLY, side_effect=stop_after):
            run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert (
            run.err.strip()
            .splitlines()[-1]
            .startswith(
                "Not moved: profile 'ci2': The credential daemon isn't running"
            )
        )
        assert 'stopped answering' not in run.err
        assert run.out.endswith(MOVED + REMOVED + 'Moved 1 profile.\n')

    @skip_if_root('root ignores file permissions')
    def test_config_not_writable_stops_the_run(self, fake, home, capsys):
        two_profiles(home)
        (home / 'config').chmod(0o400)
        try:
            run = migrate(capsys, '--all', '--yes', profile=None)
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 253
        lines = run.err.strip().splitlines()
        assert lines[-2].startswith("Not moved: profile 'ci': ")
        assert lines[-1] == (
            "Not moved: profile 'ci2' (~/.aws/config couldn't be written)."
        )
        assert run.out.endswith('Nothing was moved.\n')
        assert read(home, 'credentials') == f'[ci]\n{PAIR}[ci2]\n{CI2_PAIR}'
        assert fake.credential('keys.ci') is None
        # ci2 wasn't tried.
        assert fake.credential('keys.ci2') is None

    def test_ctrl_c_during_the_moves(self, fake, home, capsys):
        two_profiles(home)
        real = deletion_apply()
        calls = []

        def stop_second(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(*args, **kwargs)

        with mock.patch(DELETION_APPLY, side_effect=stop_second):
            run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 130
        assert 'Moved 2 profiles' not in run.out
        # ci's move stands; ci2 is pointed at its keys, which stay.
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert read(home, 'credentials') == f'[ci2]\n{CI2_PAIR}'

    def test_a_broken_pointer_fails_the_run(self, fake, home, capsys):
        two_profiles(home, '[profile bad]\ncredential_daemon = my keys\n')
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.err.count('Not moved: The credential_daemon "my keys"') == 1
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']

    def test_two_profiles_with_one_credential_name(self, fake, home, capsys):
        # me@corp's keys go to keys.me-corp-<hash>; a profile named that
        # would share it.
        name = tagged_credential_name('keys.', 'me@corp')
        other = name[len('keys.') :]
        write(
            home,
            '',
            f'[me@corp]\n{PAIR}[{other}]\n{OTHER_PAIR}',
        )
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert (
            f"Not moved: Profile '{other}' would store its keys as {name}, "
            "which profile 'me@corp' uses in this run.\n"
        ) in run.err
        assert stored(fake, name) == (CI_ID, CI_SECRET)
        assert f'[{other}]\n{OTHER_PAIR}' in read(home, 'credentials')

    def test_ctrl_c_at_the_question(self, fake, home, capsys):
        two_profiles(home)
        before = snapshot(home)
        run = migrate(
            capsys, '--all', profile=None, tty=True, answer=KeyboardInterrupt
        )
        assert run.rc == 130
        assert snapshot(home) == before
        assert fake.credential('keys.ci') is None

    def test_no_terminal_without_yes(self, fake, home, capsys):
        two_profiles(home)
        before = snapshot(home)
        run = migrate(capsys, '--all', profile=None)
        assert run.rc == 253
        assert run.error == (
            'Nothing was moved. To move without a question, add --yes.'
        )
        assert snapshot(home) == before

    def test_answering_no(self, fake, home, capsys):
        two_profiles(home)
        before = snapshot(home)
        run = migrate(capsys, '--all', profile=None, tty=True, answer=False)
        assert run.rc == 0
        assert run.out.endswith(WARNING + 'Nothing was moved.\n')
        assert snapshot(home) == before

    def test_with_profile(self, fake, home, capsys):
        two_profiles(home)
        before = snapshot(home)
        run = migrate(capsys, '--all', '--yes')
        assert run.rc == 252
        assert run.error == 'Use --all or --profile, not both.'
        assert snapshot(home) == before
        assert fake.calls == []

    def test_aws_profile_is_ignored(self, fake, home, capsys, monkeypatch):
        monkeypatch.setenv('AWS_PROFILE', 'ci')
        two_profiles(home)
        run = migrate(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']


class TestPicker:
    def setup_three(self, home, config='', credentials=''):
        write(
            home,
            f'[profile legacy]\n{OTHER_PAIR}' + config,
            f'[ci]\n{PAIR}[ci2]\n{CI2_PAIR}' + credentials,
        )

    def test_pick_profiles(self, fake, home, capsys):
        self.setup_three(home)
        picker = Picker(uncheck={'legacy'})
        run = migrate(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 0
        assert picker.message == (
            'These profiles have access keys in plaintext files'
        )
        assert picker.shown == [
            'legacy   ~/.aws/config [profile legacy]',
            'ci       ~/.aws/credentials [ci]',
            'ci2      ~/.aws/credentials [ci2]',
        ]
        assert run.out.startswith(TWO + CI_REMOVE)
        assert run.out.endswith('Moved 2 profiles.\n')
        # The notice goes before the list, once.
        assert run.err.count(PREVIEW) == 1
        assert moved(home, 'ci', 'ci2', 'legacy') == ['ci', 'ci2']
        assert read(home, 'config').startswith(
            f'[profile legacy]\n{OTHER_PAIR}'
        )

    def test_uncheck_every_profile(self, fake, home, capsys):
        self.setup_three(home)
        before = snapshot(home)
        picker = Picker(uncheck={'legacy', 'ci', 'ci2'})
        run = migrate(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 0
        assert run.out == 'Nothing was moved.\n'
        assert run.asked == []
        assert snapshot(home) == before
        assert fake.credential('keys.ci') is None

    def test_ctrl_c_in_the_list(self, fake, home, capsys):
        self.setup_three(home)
        before = snapshot(home)
        picker = Picker(raises=KeyboardInterrupt)
        run = migrate(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 130
        assert snapshot(home) == before

    def test_input_that_ends_in_the_list_is_ctrl_c(self, fake, home, capsys):
        self.setup_three(home)
        before = snapshot(home)
        picker = Picker(raises=EOFError)
        run = migrate(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 130
        assert snapshot(home) == before

    def test_no_terminal(self, fake, home, capsys):
        self.setup_three(home)
        before = snapshot(home)
        run = migrate(capsys, profile=None)
        assert run.rc == 252
        assert run.error == NAME_THEM
        assert snapshot(home) == before
        assert fake.calls == []

    def test_yes_in_a_terminal(self, fake, home, capsys):
        self.setup_three(home)
        before = snapshot(home)
        run = migrate(capsys, '--yes', profile=None, tty=True)
        assert run.rc == 252
        assert run.error == NAME_THEM
        assert snapshot(home) == before
        assert fake.calls == []

    def test_profiles_that_cant_move_arent_listed(self, fake, home, capsys):
        self.setup_three(
            home,
            '[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/dev\n'
            'credential_source = Environment\n',
            f'[dev]\n{OTHER_PAIR}',
        )
        picker = Picker()
        run = migrate(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 0
        assert [row.split()[0] for row in picker.shown] == [
            'legacy',
            'ci',
            'ci2',
        ]
        # The reason prints after the list, before the plan.
        assert run.out.startswith(
            DEV_ROLE + "Move 3 profiles into the credential daemon?\n"
        )
        assert moved(home, 'ci', 'ci2', 'legacy', 'dev') == [
            'ci',
            'ci2',
            'legacy',
        ]

    def test_a_profile_to_fix_fails_after_unchecking_all(
        self, fake, home, capsys
    ):
        self.setup_three(
            home,
            '[profile split]\naws_access_key_id = x\n',
            '[split]\naws_secret_access_key = y\n',
        )
        picker = Picker(uncheck={'legacy', 'ci', 'ci2'})
        run = migrate(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 253
        assert "Not moved: Profile 'split'" in run.err
        assert run.out == 'Nothing was moved.\n'

    def test_a_profile_to_fix_fails_after_answering_no(
        self, fake, home, capsys
    ):
        self.setup_three(
            home,
            '[profile split]\naws_access_key_id = x\n',
            '[split]\naws_secret_access_key = y\n',
        )
        before = snapshot(home)
        run = migrate(
            capsys, profile=None, tty=True, picker=Picker(), answer=False
        )
        assert run.rc == 253
        assert run.out.endswith(WARNING + 'Nothing was moved.\n')
        assert snapshot(home) == before

    def test_nothing_movable_opens_no_list(self, fake, home, capsys):
        write(
            home,
            '[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/dev\n'
            'credential_source = Environment\n',
            f'[dev]\n{OTHER_PAIR}',
        )
        run = migrate(capsys, profile=None, tty=True)
        assert run.rc == 0
        assert run.out == DEV_ROLE

    def test_one_profile_of_a_shared_name_can_be_picked(
        self, fake, home, capsys
    ):
        name = tagged_credential_name('keys.', 'me@corp')
        other = name[len('keys.') :]
        write(home, '', f'[me@corp]\n{PAIR}[{other}]\n{OTHER_PAIR}')
        picker = Picker(uncheck={'me@corp'})
        run = migrate(capsys, profile=None, tty=True, picker=picker)
        assert len(picker.shown) == 2
        assert run.rc == 0
        assert 'uses in this run' not in run.err
        assert stored(fake, name) == (OTHER_ID, OTHER_SECRET)
        assert f'[me@corp]\n{PAIR}' in read(home, 'credentials')

    def test_nothing_to_move_opens_no_list(self, fake, home, capsys):
        write(home, role_user('dev'), '')
        run = migrate(capsys, profile=None, tty=True)
        assert run.rc == 0
        assert run.out == NOTHING_TO_MOVE
        assert run.err == ''
        assert fake.calls == []

    def test_one_profile_still_opens_the_list(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        picker = Picker()
        run = migrate(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 0
        assert picker.shown == ['ci   ~/.aws/credentials [ci]']
        assert run.out == (
            PLAN_REMOVE + WARNING + MOVED + REMOVED + 'Moved 1 profile.\n'
        )
        assert moved(home, 'ci') == ['ci']


class TestHelp:
    def test_help_names_the_command(self, capsys):
        from tests.functional.credential_daemon.login_helpers import (
            rendered_help,
        )

        text = rendered_help('configure', 'migrate-to-credential-daemon')
        assert 'migrate-to-credential-daemon' in text
        assert '--yes' in text
