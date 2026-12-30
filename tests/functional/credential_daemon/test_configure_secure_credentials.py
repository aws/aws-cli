# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import errno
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
    CredentialDaemonNotRunningError,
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
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.client import command_client
from awscli.customizations.credential_daemon.keys import deletion
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
)
from awscli.customizations.credential_daemon.names import (
    CLI_TAGS,
    tagged_credential_name,
)
from awscli.customizations.credential_daemon.storage.lines import (
    OLDER_SDKS_URL,
)
from awscli.errorhandler import construct_cli_error_handlers_chain
from awscli.testutils import create_clidriver
from tests import mock
from tests.utils.credential_daemon import (
    DEFAULT_IAM_USER_PRINCIPAL,
    KIND_IAM_USER,
    KIND_LOGIN,
    SEED_REGION,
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
    'Programs will get temporary credentials instead of these keys, so IAM '
    'calls without MFA fail and presigned URLs expire with the temporary '
    'credentials.\n'
)
WARNING = (
    f"{CHANGE}Older AWS SDKs can't use this profile: they don't read the "
    f'credential daemon. For a workaround, see {OLDER_SDKS_URL}\n'
)
WARNING_MANY = (
    f"{CHANGE}Older AWS SDKs can't use these profiles: they don't read the "
    f'credential daemon. For a workaround, see {OLDER_SDKS_URL}\n'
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
# A seeded pair has the settings credsd's own seed stores.
SEED_REGION_LINE = f'region = {SEED_REGION}\n'
DELETION_APPLY = 'awscli.customizations.credential_daemon.keys.deletion.apply'
NAME_THEM = 'Name the profiles to move: add --profile NAME or --all.'
# After a failed check or pointer write, the stored keys stay, as with
# aws configure; the next run replaces them.
NOT_USED = (
    "The keys for profile 'ci' are in the credential daemon, but the "
    "profile doesn't use them: "
)
NOT_USED_IN_A_RUN = (
    "Its keys are in the credential daemon, but the profile doesn't use "
    'them: '
)
FIX = 'Fix that, then run this command again.'
REFUSED_KEYS = 'AWS refused them. '
CHECK_KEYS = (
    'Check the access key ID and secret access key in the files, then run '
    'this command again.'
)
NO_TERMINAL = (
    "The command asks before it moves keys, and it can't ask unless both "
    'input and output are a terminal. To move without a question, add '
    '--yes. Nothing was moved.'
)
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
    "Not moved: Profile 'dev': It has role_arn, so this command doesn't "
    'move its keys.\n'
)
NOTHING_TO_MOVE = (
    'No profile has access keys in ~/.aws/config or ~/.aws/credentials to '
    'move.\n'
)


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


class Tee:
    """Writes to ``stream``, and logs each write as ``(name, text)``."""

    def __init__(self, name, stream, writes):
        self._name = name
        self._stream = stream
        self._writes = writes

    def write(self, text):
        self._writes.append((self._name, text))
        return self._stream.write(text)

    def __getattr__(self, name):
        return getattr(self._stream, name)


class Picker:
    """Stands in for the list the customer picks profiles from: records
    the rows it shows, and logs ``('list', rows)`` to ``writes`` if given,
    then unchecks ``uncheck`` (or raises ``raises``)."""

    def __init__(self, uncheck=(), raises=None, writes=None):
        self.uncheck = set(uncheck)
        self.raises = raises
        self.writes = writes
        self.shown = None
        self.message = None

    def __call__(self, message, items, display_format=None):
        self.message = message
        self.shown = [display_format(item) for item in items]
        if self.writes is not None:
            self.writes.append(('list', self.shown))
        if self.raises is not None:
            raise self.raises
        return [item for item in items if item.profile not in self.uncheck]


def secure_credentials(
    capsys,
    *args,
    profile='ci',
    tty=False,
    answer=True,
    picker=None,
    client=None,
    writer=None,
):
    """aws configure secure-credentials, with a terminal when
    ``tty``, answering ``answer`` (or raising it) at the question, and
    ``picker`` (a ``Picker``) at the list; ``client`` and ``writer`` replace
    the command's own."""
    capsys.readouterr()
    ask = mock.Mock()
    if callable(answer) or isinstance(answer, BaseException):
        ask.side_effect = answer
    else:
        ask.return_value = answer
    picker = picker or Picker(raises=AssertionError('no list expected'))
    session = Session(profile=profile)
    command = ConfigureSecureCredentialsCommand(
        session,
        keys=KeysSecureCredentials(
            session,
            in_terminal=lambda: tty,
            ask=ask,
            client=client,
            writer=writer,
        ),
        picker=picker,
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


class Listing:
    """The command's client, with ``list_credentials`` done by
    ``on_list(client)``."""

    def __init__(self, on_list):
        self._client = command_client(Session())
        self._on_list = on_list

    def list_credentials(self):
        return self._on_list(self._client)

    def __getattr__(self, name):
        return getattr(self._client, name)


def failing_list(error):
    def on_list(client):
        raise error

    return Listing(on_list)


class Writer(ConfigFileWriter):
    """A writer whose ``update_config`` is ``update(writer, values,
    filename)``."""

    def __init__(self, update):
        super().__init__()
        self._update = update

    def update_config(self, values, filename, *args, **kwargs):
        return self._update(self, values, filename, *args, **kwargs)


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


def assert_replace_waited(run, home, before):
    """The run stopped at the credential daemon's approval for a replace,
    with the files as they were."""
    assert run.rc == 253
    assert run.err.rstrip().endswith(
        'After you approve, run this command again. Nothing was moved.'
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

    @pytest.mark.parametrize('value', ['', '  '], ids=['empty', 'blank'])
    def test_a_blank_storage_variable_is_unset(
        self, fake, home, capsys, monkeypatch, value
    ):
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', value)
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0, run.err
        assert read(home, 'config') == '[profile ci]\n' + POINTER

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
        assert run.error == NO_TERMINAL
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
        # The pair may be newer than the stored one, as after keys changed
        # mid-run, so there's no advice to remove it.
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n' + POINTER, f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' already uses the credential daemon (keys.ci).\n"
        )
        assert run.err == ''
        assert snapshot(home) == before

    def test_already_with_a_second_pair_in_config(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(
            home,
            f'[profile ci]\n{OTHER_PAIR}{POINTER}',
            f'[ci]\n{PAIR}',
        )
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.err == (
            'Note: ~/.aws/config [profile ci] still has aws_access_key_id '
            "and aws_secret_access_key, which the CLI doesn't use. Remove "
            'them if nothing else uses them.\n'
        )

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
            "Profile 'ci' has credential_daemon = keys.ci, which names "
            'nothing in the credential daemon, and there are no keys in '
            "files to move. Enter the keys with 'aws configure --profile "
            "ci'. Nothing was moved."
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
            'then run this command again. Nothing was moved.'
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
            'then run this command again. Nothing was moved.'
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
            'then run this command again. Nothing was moved.'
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
            'then run this command again. Nothing was moved.'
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
            'of its own, not indented, then run this command again. '
            'Nothing was moved.'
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
            'Enter the keys there, then run this command again. Nothing was '
            'moved.'
        )
        assert_not_called(fake)

    @pytest.mark.parametrize(
        'section, nested',
        [
            (
                f'aws_access_key_id =\n    x = y\n'
                f'aws_secret_access_key = {CI_SECRET}\n',
                'aws_access_key_id',
            ),
            (
                f'aws_access_key_id = {CI_ID}\n'
                'aws_secret_access_key =\n    x = y\n',
                'aws_secret_access_key',
            ),
            (
                'aws_access_key_id =\n    x = y\n'
                'aws_secret_access_key =\n    x = y\n',
                'aws_access_key_id and aws_secret_access_key',
            ),
        ],
        ids=['key-id', 'secret', 'both'],
    )
    def test_indented_lines_under_a_key(
        self, fake, home, capsys, section, nested
    ):
        write(home, '[profile ci]\n', f'[ci]\n{section}')
        assert self.check(fake, home, capsys) == (
            f"Profile 'ci' has indented lines under {nested} in "
            "~/.aws/credentials [ci], so the AWS CLI can't use its keys. Put "
            'each key on the same line as its name, remove the indented '
            'lines, then run this command again. Nothing was moved.'
        )
        assert_not_called(fake)

    @pytest.mark.parametrize(
        'section, nested',
        [
            (
                f'aws_access_key_id = {CI_ID}\n'
                f'aws_secret_access_key = {CI_SECRET}\n    x = y\n',
                'aws_secret_access_key',
            ),
            (
                f'aws_access_key_id = {CI_ID}\n    x = y\n'
                f'aws_secret_access_key = {CI_SECRET}\n',
                'aws_access_key_id',
            ),
        ],
        ids=['secret', 'key-id'],
    )
    def test_indented_lines_under_a_key_with_a_value(
        self, fake, home, capsys, section, nested
    ):
        # botocore reads the indented line as more of the key's value, so
        # a stored key would have two lines.
        write(home, '[profile ci]\n', f'[ci]\n{section}')
        assert self.check(fake, home, capsys) == (
            f"Profile 'ci' has indented lines under {nested} in "
            "~/.aws/credentials [ci], so the AWS CLI can't use its keys. "
            'Remove the indented lines, then run this command again. '
            'Nothing was moved.'
        )
        assert_not_called(fake)

    @pytest.mark.parametrize(
        'section, nested',
        [
            (f'{PAIR}aws_session_token =\n    x = y\n', 'aws_session_token'),
            (
                f'{PAIR}aws_security_token =\n    x = y\n'
                'aws_session_token = token\n',
                'aws_security_token',
            ),
        ],
        ids=['session-token', 'security-token'],
    )
    def test_indented_lines_under_the_token(
        self, fake, home, capsys, section, nested
    ):
        # A token put on its name's line would be refused as temporary, so
        # the advice is only to remove the indented lines.
        write(home, '[profile ci]\n', f'[ci]\n{section}')
        assert self.check(fake, home, capsys) == (
            f"Profile 'ci' has indented lines under {nested} in "
            "~/.aws/credentials [ci], so the AWS CLI can't use its keys. "
            'Remove the indented lines, then run this command again. '
            'Nothing was moved.'
        )
        assert_not_called(fake)

    @pytest.mark.parametrize(
        'section, nested, token',
        [
            (
                'aws_access_key_id =\n    x = y\n'
                'aws_secret_access_key =\n    x = y\n'
                'aws_session_token =\n    x = y\n',
                'aws_access_key_id, aws_secret_access_key and '
                'aws_session_token',
                'aws_session_token',
            ),
            (
                f'aws_access_key_id = {CI_ID}\n'
                'aws_secret_access_key =\n    x = y\n'
                'aws_security_token =\n    x = y\n',
                'aws_secret_access_key and aws_security_token',
                'aws_security_token',
            ),
        ],
        ids=['all-three', 'secret-and-token'],
    )
    def test_indented_lines_under_a_key_and_the_token(
        self, fake, home, capsys, section, nested, token
    ):
        write(home, '[profile ci]\n', f'[ci]\n{section}')
        assert self.check(fake, home, capsys) == (
            f"Profile 'ci' has indented lines under {nested} in "
            "~/.aws/credentials [ci], so the AWS CLI can't use its keys. Put "
            f'each key other than {token} on the same line as its name, '
            'remove the indented lines, then run this command again. '
            'Nothing was moved.'
        )
        assert_not_called(fake)

    def test_indented_lines_under_a_token_the_cli_doesnt_read(
        self, fake, home, capsys
    ):
        # The session reads aws_security_token first, so the indented
        # aws_session_token isn't the profile's token.
        write(
            home,
            '',
            f'[ci]\n{PAIR}aws_security_token = token\n'
            'aws_session_token =\n    x = y\n',
        )
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has temporary keys (an ASIA key ID or a session "
            'token); the credential daemon stores only long-term keys. '
            'Nothing was moved.'
        )

    @pytest.mark.parametrize('profile', ["it's", 'a"b', 'x\\y'])
    def test_a_section_the_cli_cant_read(self, fake, home, capsys, profile):
        write(home, '', f'[{profile}]\n{PAIR}')
        assert self.check(fake, home, capsys, profile=profile) == (
            f"Profile '{profile}' would get the section [profile {profile}] "
            "in ~/.aws/config, which the AWS CLI can't read. Rename the "
            'profile, then run this command again. Nothing was moved.'
        )

    @pytest.mark.parametrize(
        'config, credentials',
        [
            (f'[profile ci]\nregion = us-west-2\n  [profile y]\n{PAIR}', ''),
            (
                '[profile ci]\nregion = us-west-2\n  [profile y]\n',
                f'[ci]\n{PAIR}',
            ),
        ],
        ids=['keys-in-config', 'keys-in-credentials'],
    )
    def test_a_setting_that_wouldnt_read_back(
        self, fake, home, capsys, config, credentials
    ):
        # The writer adds credential_daemon above the indented header,
        # which botocore reads as the setting's next line.
        write(home, config, credentials)
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' can't have credential_daemon added in "
            "~/.aws/config: the setting wouldn't read back as written, as "
            "when an indented line follows the profile's settings. Fix the "
            'file, then run this command again. Nothing was moved.'
        )

    @skip_if_root('root ignores file permissions')
    def test_a_config_file_the_cli_cant_read(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        rows = credential_rows(fake)
        (home / 'config').chmod(0o000)
        try:
            run = secure_credentials(capsys, '--yes', profile='ci')
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 253, run.err
        assert 'Permission denied' in run.error
        assert run.error.endswith('Nothing was moved.')
        assert read(home, 'config') == '[profile ci]\n'
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        assert credential_rows(fake) == rows

    def test_two_config_sections(self, fake, home, capsys):
        write(
            home,
            '[default]\nregion = us-west-2\n[profile default]\n',
            f'[default]\n{PAIR}',
        )
        assert self.check(fake, home, capsys, profile='default') == (
            "Profile 'default' has two sections in ~/.aws/config. Fix the "
            'file, then run this command again. Nothing was moved.'
        )

    def test_two_config_sections_with_the_keys_in_the_second(
        self, fake, home, capsys
    ):
        write(
            home, f'[default]\nregion = us-west-2\n[profile default]\n{PAIR}'
        )
        assert self.check(fake, home, capsys, profile='default') == (
            "Profile 'default' has two sections in ~/.aws/config. Fix the "
            'file, then run this command again. Nothing was moved.'
        )

    @pytest.mark.parametrize(
        'later', ['[profile  ci]', '[profile "ci"]'], ids=['spaces', 'quoted']
    )
    @pytest.mark.parametrize('args', [(), ('--all',)], ids=['profile', 'all'])
    def test_keys_in_a_section_a_later_one_hides(
        self, fake, home, capsys, later, args
    ):
        write(home, f'[profile ci]\n{PAIR}{later}\nregion = us-west-2\n')
        profile = None if args else 'ci'
        error = self.check(fake, home, capsys, *args, profile=profile)
        two = 'has two sections in ~/.aws/config. Fix the file, then run '
        again = 'this command again.'
        assert error == (
            f"Not moved: Profile 'ci': It {two}{again}"
            if args
            else f"Profile 'ci' {two}{again} Nothing was moved."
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
            'Use "daemon" or "file". Nothing was moved.'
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
        assert run.error == NO_TERMINAL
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
            'aws: [ERROR]: The config profile (ci) could not be found. '
            'Nothing was moved.'
        )
        assert snapshot(home) == before
        assert_not_called(fake)

    def test_pointer_in_credentials_file(self, fake, home, capsys):
        # A credential_daemon setting in ~/.aws/credentials that names
        # nothing, next to a pair, is refused and nothing is written.
        write(home, '', f'[ci]\ncredential_daemon = keys.x\n{PAIR}')
        assert self.check(fake, home, capsys).startswith(
            "Profile 'ci' has credential_daemon = keys.x, which names "
            'nothing in the credential daemon. Remove credential_daemon '
            'from the profile, then run this command again. Nothing was '
            'moved.'
        )

    def test_mfa_profile_isnt_moved_yet(self, fake, home, capsys):
        write(home, f'[profile ci]\nmfa_serial = {DEVICE}\n', f'[ci]\n{PAIR}')
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has mfa_serial, and this command can't move a "
            'profile with an MFA device yet. Nothing was moved.'
        )

    def test_replace_missing_isnt_done_yet(self, fake, home, capsys):
        write(home, '[profile ci]\n' + POINTER, f'[ci]\n{PAIR}')
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' has credential_daemon = keys.ci, which names "
            'nothing in the credential daemon. Remove credential_daemon '
            'from the profile, then run this command again. Nothing was '
            'moved.'
        )

    def test_name_held_by_another_tool(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER)
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' would store its keys as 'keys.ci', but the "
            'credential daemon already has a credential with that name. '
            'Rename the profile, then run this command again. Nothing was '
            'moved.'
        )

    def test_name_used_by_another_profile(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\n[profile other]\ncredential_daemon = keys.ci\n',
            f'[ci]\n{PAIR}',
        )
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' would store its keys as 'keys.ci', which profile "
            "'other' already uses. Rename the profile, or remove "
            "credential_daemon from profile 'other', then run this command "
            'again. Nothing was moved.'
        )

    def test_name_stored_and_used_by_other_profiles(self, fake, home, capsys):
        # Their credential_daemon gets credentials with it, so the advice
        # is only to rename.
        fake.seed('keys.ci', kind=KIND_IAM_USER)
        write(
            home,
            '[profile ci]\n[profile a]\ncredential_daemon = keys.ci\n'
            '[profile b]\ncredential_daemon = keys.ci\n',
            f'[ci]\n{PAIR}',
        )
        assert self.check(fake, home, capsys) == (
            "Profile 'ci' would store its keys as 'keys.ci', which profiles "
            "'a' and 'b' already use. Rename the profile, then run this "
            'command again. Nothing was moved.'
        )

    def test_no_profile_named(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes', profile=None)
        assert run.rc == 252
        assert run.error == NAME_THEM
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
        assert run.error == NAME_THEM
        assert snapshot(home) == before
        assert_not_called(fake)


class TestMessages:
    @skip_if_root('root ignores file permissions')
    def test_config_unreadable_says_it_without_errno(self, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        (home / 'config').chmod(0o200)
        try:
            run = secure_credentials(capsys, '--yes')
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 253
        assert run.error == (
            "~/.aws/config couldn't be read (Permission denied). Nothing was "
            'moved.'
        )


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

    def test_daemon_not_running_with_all(self, home, capsys, monkeypatch):
        # The files alone decide the half pair, so its line still comes
        # before the error that stops the run.
        monkeypatch.setenv(
            'AWS_CREDENTIAL_DAEMON_SOCKET', str(home / 'missing.sock')
        )
        write(
            home,
            '[profile ci]\n[profile half]\n',
            f'[ci]\n{PAIR}[half]\naws_access_key_id = {CI_ID}\n',
        )
        before = snapshot(home)
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        half, error = run.err.split('\n', 1)
        assert half.startswith("Not moved: Profile 'half': It ")
        assert error.endswith('Then try again. Nothing was moved.\n')
        assert snapshot(home) == before

    def test_unsupported_platform(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        error = CredentialDaemonUnsupportedPlatformError(error_msg='Not here.')
        run = secure_credentials(capsys, '--yes', client=failing_list(error))
        assert run.rc == 253
        assert "isn't available on this platform" in run.err
        assert run.error.endswith('Nothing was moved.')
        assert snapshot(home) == before

    def test_daemon_error_listing_its_credentials(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        error = CredentialDaemonProtocolError(
            error_msg='The reply was cut\x1b[2J short'
        )
        run = secure_credentials(capsys, '--yes', client=failing_list(error))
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
            'uses it; it will be replaced, and the keys in it now are '
            'discarded (the credential daemon may ask you to approve).\n'
        ) in run.out
        assert run.err.rstrip().endswith(
            'After you approve, run this command again. Nothing was moved.'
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
        # The region the seeded keys have, so only the user decides.
        write(home, f'[profile ci]\n{SEED_REGION_LINE}', f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, '--yes')
        assert (
            '  keys.ci is already in the credential daemon, and no profile '
            'uses it; it will be replaced'
        ) in run.out
        # Same settings and user: neither credential daemon asks.
        assert run.rc == 0
        assert run.out.endswith(MOVED + REMOVED)
        assert_no_approval_asked(fake)
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert read(home, 'config') == (
            f'[profile ci]\n{SEED_REGION_LINE}{POINTER}'
        )
        assert read(home, 'credentials') == ''

    # Fake-only: it makes the fake fail the read-back.
    @pytest.mark.fake_only
    def test_read_back_fails(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        fake.fail_next(
            'credential/get', 'PROVIDER_REFUSED', 'InvalidClientTokenId'
        )
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 253
        assert run.error == (
            f'{NOT_USED}{REFUSED_KEYS}The credential daemon said: '
            f'InvalidClientTokenId. {CHECK_KEYS}'
        )
        assert snapshot(home) == before
        assert_no_approval_asked(fake)
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert fake.credential('keys.ci').tags == CLI_TAGS

    # Fake-only: it makes the fake fail the read-back.
    @pytest.mark.fake_only
    def test_read_back_that_cant_reach_aws_names_the_proxy(
        self, fake, home, capsys
    ):
        # The keys may be fine: the credential daemon's service can't reach
        # STS, such as behind a proxy only the shell knows.
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        before = snapshot(home)
        fake.fail_next('credential/get', 'PROVIDER_UNAVAILABLE', 'timed out')
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 253
        assert run.error == (
            f"{NOT_USED}The credential daemon couldn't get credentials from "
            'AWS. The credential daemon said: timed out. If you use a proxy, '
            'set HTTPS_PROXY (and AWS_CA_BUNDLE, if the proxy inspects TLS) '
            "in the credential daemon's service settings. Settings in your "
            f"shell don't reach it. {FIX}"
        )
        assert snapshot(home) == before
        assert_stored(fake, (CI_ID, CI_SECRET))

    # Fake-only: it makes the fake fail the read-back.
    @pytest.mark.fake_only
    def test_read_back_fails_then_a_rerun_replaces_the_leftover(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        fake.fail_next(
            'credential/get', 'PROVIDER_REFUSED', 'InvalidClientTokenId'
        )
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

    def test_a_key_id_with_a_same_line_comment(self, fake, home, capsys):
        # botocore keeps a same-line comment in the value, so the key ID
        # sent has spaces in it.
        write(
            home,
            '',
            f'[ci]\naws_access_key_id = {CI_ID} # old key\n'
            f'aws_secret_access_key = {CI_SECRET}\n',
        )
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes')
        if on_the_fake(fake):
            # The fake doesn't check the key ID's characters.
            assert run.rc == 0
            assert stored(fake) == (f'{CI_ID} # old key', CI_SECRET)
            return
        assert run.rc == 253
        assert run.error.startswith(
            'The credential daemon rejected the request: access_key_id'
        )
        assert run.error.endswith('Nothing was moved.')
        assert snapshot(home) == before
        assert credential_names(fake) == []


class TestFilesAndInterrupts:
    def test_config_not_utf8_while_asked(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            # The config file is edited while the question waits.
            (home / 'config').write_bytes(b'[profile ci]\n# \xff\n')
            return True

        run = secure_credentials(capsys, tty=True, answer=edit)
        assert run.rc == 253
        assert run.error.startswith('Unable to parse config file')
        assert run.error.endswith('Nothing was moved.')
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        assert fake.credential('keys.ci') is None

    def test_config_not_utf8_at_the_pointer_write(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            # The config file is edited during the read-back.
            (home / 'config').write_bytes(b'[profile ci]\n# \xff\n')

        with mock.patch(
            'botocore.credential_daemon.client.CredentialDaemonClient.'
            'get_credentials',
            side_effect=edit,
        ):
            run = secure_credentials(capsys, '--yes')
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
        assert run.error == (
            f"{NOT_USED}its credential_daemon setting couldn't be saved. "
            f"~/.aws/config couldn't be written (Permission denied). {FIX}"
        )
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
        run = secure_credentials(capsys, '--yes')
        assert 'it will be replaced' in run.out
        # The same keys again: neither credential daemon asks to approve.
        assert run.rc == 0
        assert run.out.endswith(MOVED + REMOVED)
        assert_no_approval_asked(fake)
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == ''

    def secure_credentials_with_a_full_disk(self, capsys):
        def fail(writer, values, filename, *args, **kwargs):
            # As a full disk does: after the writer empties the file.
            open(filename, 'w').close()
            raise OSError(errno.ENOSPC, 'No space left on device', filename)

        return secure_credentials(capsys, '--yes', writer=Writer(fail))

    def test_config_partly_written_keeps_the_only_copy(
        self, fake, home, capsys
    ):
        write(home, f'[profile ci]\n{PAIR}', '')
        run = self.secure_credentials_with_a_full_disk(capsys)
        assert run.rc == 253
        assert run.error == (
            "~/.aws/config couldn't be written (No space left on device). "
            'It may now be empty or partly written: check its other '
            'settings. keys.ci '
            "keeps the keys of profile 'ci'. To use them, make sure "
            '~/.aws/config has credential_daemon = keys.ci under '
            '[profile ci].'
        )
        assert read(home, 'config') == ''
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert_no_approval_asked(fake)

    def test_a_removal_cut_short_says_the_file_may_be_partly_written(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}[other]\n{OTHER_PAIR}')

        def fail(writer, facts, step):
            # As a full disk does: after the writer empties the file.
            open(home / 'credentials', 'w').close()
            raise OSError(errno.ENOSPC, 'No space left on device')

        with mock.patch(DELETION_APPLY, side_effect=fail):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 1
        assert run.err.endswith(
            "The old keys in ~/.aws/credentials [ci] couldn't be removed: "
            "~/.aws/credentials couldn't be written (No space left on "
            'device). It may now be empty or partly written: check its '
            'other settings. If the keys are still in that section, remove '
            'them yourself.\n'
        )
        assert_stored(fake, (CI_ID, CI_SECRET))

    def test_a_removal_that_cant_open_the_file_says_nothing_was_written(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def fail(writer, facts, step):
            raise OSError(errno.EACCES, 'Permission denied')

        with mock.patch(DELETION_APPLY, side_effect=fail):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 1
        assert 'may now be empty' not in run.err
        assert run.err.endswith(
            "The old keys in ~/.aws/credentials [ci] couldn't be removed: "
            "~/.aws/credentials couldn't be written (Permission denied). "
            'Remove them from that section yourself.\n'
        )

    def test_config_not_utf8_after_the_pointer_write_keeps_the_keys(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def update(writer, values, filename, *args, **kwargs):
            # Another program edits the file right after the write.
            ConfigFileWriter.update_config(writer, values, filename)
            with open(filename, 'ab') as f:
                f.write(b'# \xff\n')

        run = secure_credentials(capsys, '--yes', writer=Writer(update))
        assert run.rc == 1, run.err
        assert run.error.startswith(
            'Kept the keys in ~/.aws/credentials [ci]: the AWS CLI '
            "couldn't read the files again ("
        )
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'

    def test_config_written_then_failed_keeps_the_named_keys(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        real = ConfigFileWriter.update_config

        def fail(writer, values, filename, *args, **kwargs):
            # The whole file is written, then closing it fails.
            real(writer, values, filename, *args, **kwargs)
            raise OSError(errno.EIO, 'Input/output error', filename)

        run = secure_credentials(capsys, '--yes', writer=Writer(fail))
        assert run.rc == 253
        assert run.error == (
            "~/.aws/config couldn't be written (Input/output error). "
            'It may now be empty or partly written: check its other '
            'settings. keys.ci '
            "keeps the keys of profile 'ci'. To use them, make sure "
            '~/.aws/config has credential_daemon = keys.ci under '
            '[profile ci].'
        )
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        assert_stored(fake, (CI_ID, CI_SECRET))

    def test_config_left_unreadable_keeps_the_named_keys(
        self, fake, home, capsys
    ):
        # The failed write left a config file that doesn't parse, so the
        # keys may be only in the credential daemon.
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def fail(writer, values, filename, *args, **kwargs):
            with open(filename, 'w') as f:
                f.write('region = eu-west-1\n')
            raise OSError(errno.EIO, 'Input/output error', filename)

        run = secure_credentials(capsys, '--yes', writer=Writer(fail))
        assert run.rc == 253
        assert run.error == (
            "~/.aws/config couldn't be written (Input/output error). "
            'It may now be empty or partly written: check its other '
            'settings. keys.ci '
            "keeps the keys of profile 'ci'. To use them, make sure "
            '~/.aws/config has credential_daemon = keys.ci under '
            '[profile ci].'
        )
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        assert_stored(fake, (CI_ID, CI_SECRET))

    def test_config_cut_after_the_profile_section(self, fake, home, capsys):
        # The write stops after the profile's own section, so a re-read
        # can't tell; the error after opening the file says it.
        write(
            home,
            '[profile ci]\nregion = us-west-2\n[default]\nregion = a\n',
            f'[ci]\n{PAIR}',
        )

        def fail(writer, values, filename, *args, **kwargs):
            with open(filename, 'w') as f:
                f.write('[profile ci]\nregion = us-west-2\n')
            raise OSError(errno.EFBIG, 'File too large', filename)

        run = secure_credentials(capsys, '--yes', writer=Writer(fail))
        assert run.rc == 253
        assert 'It may now be empty or partly written' in run.error

    def test_config_partly_written_with_the_keys_in_credentials(
        self, fake, home, capsys
    ):
        # The emptied config file lost the profile's section and every
        # other profile's settings, so the message says so.
        write(
            home,
            '[default]\nregion = us-west-2\n[profile ci]\n',
            f'[ci]\n{PAIR}',
        )
        run = self.secure_credentials_with_a_full_disk(capsys)
        assert run.rc == 253
        assert run.error == (
            "~/.aws/config couldn't be written (No space left on device). "
            'It may now be empty or partly written: check its other '
            'settings. keys.ci '
            "keeps the keys of profile 'ci'. To use them, make sure "
            '~/.aws/config has credential_daemon = keys.ci under '
            '[profile ci].'
        )
        assert read(home, 'config') == ''
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert_no_approval_asked(fake)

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

    def test_a_pair_edited_while_asked_isnt_moved(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        edited = f'[ci]\n{PAIR}'.replace(CI_SECRET, 'x')

        def edit(*args, **kwargs):
            # The secret is changed in the file while the question waits.
            write(home, credentials=edited)
            return True

        run = secure_credentials(capsys, tty=True, answer=edit)
        assert run.rc == 253
        assert run.error == (
            "Profile 'ci' changed in the files while this command ran. "
            'Nothing was moved.'
        )
        assert read(home, 'config') == '[profile ci]\n'
        assert read(home, 'credentials') == edited
        assert fake.credential('keys.ci') is None

    @pytest.mark.parametrize(
        'edited',
        ['[profile default]\n', '[default]\n[profile default]\n'],
        ids=['header-renamed', 'header-added'],
    )
    def test_a_header_edited_while_asked_isnt_moved(
        self, fake, home, capsys, edited
    ):
        # The section's values stay the same: only which headers name the
        # profile changes, so a pointer could go to another section.
        write(home, '[default]\n', f'[default]\n{PAIR}')

        def edit(*args, **kwargs):
            write(home, config=edited)
            return True

        run = secure_credentials(
            capsys, tty=True, answer=edit, profile='default'
        )
        assert run.rc == 253
        assert run.error == (
            "Profile 'default' changed in the files while this command ran. "
            'Nothing was moved.'
        )
        assert read(home, 'config') == edited
        assert fake.credential('keys.default') is None

    def test_a_pair_rotated_while_the_plan_lists_isnt_moved(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        rotated = f'[ci]\n{OTHER_PAIR}'

        def rotate(client):
            # Between the plan's read of the files and the store.
            write(home, credentials=rotated)
            return client.list_credentials()

        run = secure_credentials(capsys, '--yes', client=Listing(rotate))
        assert run.rc == 253
        assert 'changed in the files while this command ran' in run.error
        assert read(home, 'credentials') == rotated
        assert fake.credential('keys.ci') is None

    def test_a_source_profile_user_added_while_asked_isnt_moved(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            # Another profile starts using ci's keys while the question
            # waits: the question didn't name it.
            write(home, config=f'[profile ci]\n{role_user("dev")}')
            return True

        run = secure_credentials(capsys, tty=True, answer=edit)
        assert run.rc == 253
        assert 'changed in the files while this command ran' in run.error
        assert fake.credential('keys.ci') is None
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'

    @pytest.mark.parametrize(
        'config',
        [
            f'[profile ci]\nmfa_serial = {DEVICE}\n',
            '[profile ci]\ncredential_storage = file\n',
            '[profile ci]\ncredential_process = /bin/false\n',
            '[profile ci]\nrole_arn = arn:aws:iam::111122223333:role/ci\n'
            'source_profile = dev\n',
        ],
        ids=['mfa_serial', 'credential_storage', 'credential_process', 'role'],
    )
    def test_a_setting_added_while_asked_isnt_moved(
        self, fake, home, capsys, config
    ):
        # The plan would have refused the profile as it is now.
        write(home, '', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            write(home, config=config)
            return True

        run = secure_credentials(capsys, tty=True, answer=edit)
        assert run.rc == 253
        assert run.error == (
            "Profile 'ci' changed in the files while this command ran. "
            'Nothing was moved.'
        )
        assert read(home, 'config') == config
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        assert fake.credential('keys.ci') is None

    def test_a_pair_edited_during_the_read_back_stays(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        edited = f'[ci]\n{PAIR}'.replace(CI_SECRET, 'x')

        def edit(*args, **kwargs):
            write(home, credentials=edited)

        with mock.patch(
            'botocore.credential_daemon.client.CredentialDaemonClient.'
            'get_credentials',
            side_effect=edit,
        ):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 1
        # The files hold the edited pair, not the stored one.
        assert (
            "Kept the keys in ~/.aws/credentials [ci]: they changed while "
            "this command ran, so they aren't the keys profile 'ci' now uses "
            'from the credential daemon. To use them instead, remove '
            "credential_daemon from profile 'ci', then run this command again."
        ) in run.err
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == edited
        assert_stored(fake, (CI_ID, CI_SECRET))

    def test_a_pair_deleted_during_the_read_back_gets_no_advice(
        self, fake, home, capsys
    ):
        # No keys are left in the section, so there's nothing to use
        # instead of the stored ones.
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            write(home, credentials='[ci]\n')

        with mock.patch(
            'botocore.credential_daemon.client.CredentialDaemonClient.'
            'get_credentials',
            side_effect=edit,
        ):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 1
        assert run.err.endswith(
            'Left ~/.aws/credentials [ci] as it is: the files changed while '
            'this command ran, and the profile uses the keys this command '
            'stored.\n'
        )
        assert 'remove credential_daemon' not in run.err

    def test_a_pair_moved_during_the_read_back_isnt_said_kept_there(
        self, fake, home, capsys
    ):
        # The section the plan named is empty now; the pair is in config.
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')

        def edit(*args, **kwargs):
            write(home, f'[profile ci]\n{PAIR}{POINTER}', '[ci]\n')

        with mock.patch(
            'botocore.credential_daemon.client.CredentialDaemonClient.'
            'get_credentials',
            side_effect=edit,
        ):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 1
        assert 'Kept the keys in' not in run.err
        assert run.err.endswith(
            'Left ~/.aws/credentials [ci] as it is: the files changed while '
            'this command ran, and the profile uses the keys this command '
            'stored.\n'
        )
        assert read(home, 'config') == f'[profile ci]\n{PAIR}{POINTER}'

    def test_a_source_profile_added_during_the_read_back_keeps_the_pair(
        self, fake, home, capsys
    ):
        # The pair is the one stored; only who uses the profile changed.
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        role = '[profile role]\nrole_arn = arn:aws:iam::123456789012:role/r\n'

        def edit(*args, **kwargs):
            config = read(home, 'config')
            write(home, config + role + 'source_profile = ci\n')

        with mock.patch(
            'botocore.credential_daemon.client.CredentialDaemonClient.'
            'get_credentials',
            side_effect=edit,
        ):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 1
        assert (
            'Kept the keys in ~/.aws/credentials [ci]: the files changed '
            'while this command ran, and the profile uses the keys this '
            'command stored.'
        ) in run.err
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
        # Running it again replaces what the first run stored with the same
        # keys, which neither credential daemon asks to approve, then moves.
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.out.endswith(MOVED + REMOVED)
        assert_no_approval_asked(fake)
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert read(home, 'config') == '[profile ci]\n' + POINTER

    def test_ctrl_c_before_the_removal(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        with mock.patch(DELETION_APPLY, side_effect=KeyboardInterrupt):
            run = secure_credentials(capsys, '--yes')
        assert run.rc == 130
        assert read(home, 'config') == '[profile ci]\n' + POINTER
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'
        # Running it again keeps the pair and adds no note.
        run = secure_credentials(capsys, '--yes')
        assert run.rc == 0
        assert run.err == ''
        assert run.out == (
            "Profile 'ci' already uses the credential daemon (keys.ci).\n"
        )
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'


class TestAll:
    def test_moves_every_profile(self, fake, home, capsys):
        # A source_profile user with a stray pair of its own isn't moved;
        # an SSO profile with no keys says nothing.
        two_profiles(
            home,
            role_user('dev') + '[profile sso1]\nsso_session = acme\n',
            f'[dev]\n{OTHER_PAIR}',
        )
        run = secure_credentials(capsys, '--all', profile=None, tty=True)
        assert run.rc == 0
        assert run.out == (
            DEV_ROLE
            + TWO
            + CI_REMOVE
            + "  Profile 'dev' uses these keys through source_profile and "
            'will get them from the credential daemon too.\n'
            + CI2_REMOVE
            + WARNING_MANY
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
        assert_stored(fake, (CI_ID, CI_SECRET))
        assert_stored(fake, (CI2_ID, CI_SECRET), 'keys.ci2')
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
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert run.out.startswith(
            "Not moved: Profile 'tok': It has temporary keys (an ASIA key ID "
            'or a session token); the credential daemon stores only '
            'long-term keys.\n'
        )
        assert run.out.endswith('Moved 2 profiles.\n')
        assert moved(home, 'ci', 'ci2', 'tok') == ['ci', 'ci2']

    def test_an_mfa_profile_doesnt_fail_the_run(self, fake, home, capsys):
        # It works as it is, and there's nothing to fix yet.
        two_profiles(
            home,
            '[profile mfa]\nmfa_serial = arn:aws:iam::111122223333:mfa/ci\n',
            f'[mfa]\n{OTHER_PAIR}',
        )
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert (
            "Not moved: Profile 'mfa': It has mfa_serial, and this command "
            "can't move a profile with an MFA device yet.\n"
        ) in run.out
        assert run.out.endswith('Moved 2 profiles.\n')

    def test_credential_storage_file_doesnt_fail_the_run(
        self, fake, home, capsys
    ):
        two_profiles(
            home,
            '[profile nope]\ncredential_storage = file\n',
            f'[nope]\n{OTHER_PAIR}',
        )
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert (
            "Not moved: Profile 'nope': It has credential_storage = file, so "
            'its keys stay in files.'
        ) in run.out
        assert moved(home, 'ci', 'ci2', 'nope') == ['ci', 'ci2']
        assert f'[nope]\n{OTHER_PAIR}' in read(home, 'credentials')

    def test_a_split_pair_fails_the_run(self, fake, home, capsys):
        two_profiles(
            home,
            f'[profile split]\naws_access_key_id = {OTHER_ID}\n',
            f'[split]\naws_secret_access_key = {OTHER_SECRET}\n',
        )
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.err.startswith(PREVIEW)
        assert run.err.endswith(
            "Not moved: Profile 'split': It has parts of an access key pair in "
            '~/.aws/credentials [split] and ~/.aws/config [profile split], so '
            "the AWS CLI can't use them as a pair. Put both keys in one "
            'section, then run this command again.\n'
        )
        assert run.out.startswith(TWO)
        assert run.out.endswith('Moved 2 profiles.\n')
        assert moved(home, 'ci', 'ci2', 'split') == ['ci', 'ci2']

    def test_a_nested_key_fails_only_its_profile(self, fake, home, capsys):
        two_profiles(
            home,
            '[profile bad]\n',
            f'[bad]\naws_access_key_id =\n    x = y\n'
            f'aws_secret_access_key = {OTHER_SECRET}\n',
        )
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.err.endswith(
            "Not moved: Profile 'bad': It has indented lines under "
            "aws_access_key_id in ~/.aws/credentials [bad], so the AWS CLI "
            "can't use its keys. Put each key on the same line as its name, "
            'remove the indented lines, then run this command again.\n'
        )
        assert run.out.endswith('Moved 2 profiles.\n')
        assert moved(home, 'ci', 'ci2', 'bad') == ['ci', 'ci2']

    def test_a_nested_token_fails_only_its_profile(self, fake, home, capsys):
        two_profiles(
            home,
            '[profile bad]\n',
            f'[bad]\n{OTHER_PAIR}aws_session_token =\n    x = y\n',
        )
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.err.endswith(
            "Not moved: Profile 'bad': It has indented lines under "
            "aws_session_token in ~/.aws/credentials [bad], so the AWS CLI "
            "can't use its keys. Remove the indented lines, then run this "
            'command again.\n'
        )
        assert run.out.endswith('Moved 2 profiles.\n')
        assert moved(home, 'ci', 'ci2', 'bad') == ['ci', 'ci2']

    def test_a_setting_that_wouldnt_read_back_fails_only_its_profile(
        self, fake, home, capsys
    ):
        two_profiles(
            home,
            '[profile bad]\nregion = us-west-2\n  [profile y]\n',
            f'[bad]\n{OTHER_PAIR}',
        )
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.err.endswith(
            "Not moved: Profile 'bad': It can't have credential_daemon "
            "added in ~/.aws/config: the setting wouldn't read back as "
            "written, as when an indented line follows the profile's "
            'settings. Fix the file, then run this command again.\n'
        )
        assert run.out.endswith('Moved 2 profiles.\n')
        assert moved(home, 'ci', 'ci2', 'bad') == ['ci', 'ci2']
        assert fake.credential('keys.bad') is None
        assert f'[bad]\n{OTHER_PAIR}' in read(home, 'credentials')

    def test_a_name_in_use_names_both_profiles(self, fake, home, capsys):
        # ci2's keys would go to the name profile 'other' already uses.
        two_profiles(home, '[profile other]\ncredential_daemon = keys.ci2\n')
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.err.endswith(
            "Not moved: Profile 'ci2': It would store its keys as 'keys.ci2', "
            "which profile 'other' already uses. Rename the profile, or "
            "remove credential_daemon from profile 'other', then run this "
            'command again.\n'
        )
        assert run.out.endswith('Moved 1 profile.\n')
        # 'other' keeps the only credential_daemon = keys.ci2.
        assert read(home, 'config').count('keys.ci2') == 1
        assert fake.credential('keys.ci2') is None
        assert f'[ci2]\n{CI2_PAIR}' in read(home, 'credentials')

    def test_a_setting_tools_skip_doesnt_hold_the_name(
        self, fake, home, capsys
    ):
        # Tools never read other's credential_daemon (an SSO profile with
        # no account and no role), so keys.ci2 is free.
        two_profiles(
            home,
            '[profile other]\nsso_session = acme\n'
            'credential_daemon = keys.ci2\n'
            '[sso-session acme]\nsso_start_url = https://acme\n'
            'sso_region = us-east-1\n',
        )
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert 'already uses' not in run.err
        assert run.out.endswith('Moved 2 profiles.\n')
        assert fake.credential('keys.ci2') is not None

    def test_profiles_to_fix_come_first(self, fake, home, capsys, monkeypatch):
        two_profiles(
            home,
            role_user('dev') + '[profile split]\naws_access_key_id = x\n',
            f'[dev]\n{OTHER_PAIR}[split]\naws_secret_access_key = y\n',
        )
        # The writes to both streams, in the order a terminal shows them.
        writes = []
        monkeypatch.setattr(sys, 'stdout', Tee('out', sys.stdout, writes))
        monkeypatch.setattr(sys, 'stderr', Tee('err', sys.stderr, writes))
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        # dev is fine as it is (stdout); split needs fixing (stderr), and
        # prints first.
        split = next(
            i for i, (_, text) in enumerate(writes) if "'split'" in text
        )
        assert writes[split][0] == 'err'
        assert split < writes.index(('out', DEV_ROLE))
        assert run.rc == 253

    def test_no_keys_and_a_typo_say_nothing(self, fake, home, capsys):
        two_profiles(home, '[profile typo]\ncredential_storage = daemn\n')
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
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
        run = secure_credentials(capsys, '--all', profile=None, tty=True)
        assert run.rc == 0
        assert run.out == NOTHING_TO_MOVE
        assert run.err == ''
        assert run.asked == []
        assert_not_called(fake)
        assert snapshot(home) == before

    def test_only_profiles_already_moved(self, fake, home, capsys):
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n' + POINTER, '')
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert run.out == NOTHING_TO_MOVE
        assert_not_called(fake, ['keys.ci'])

    def test_a_pair_left_after_a_move_gets_no_note(self, fake, home, capsys):
        # It may be newer than the stored pair, which the CLI can't read.
        fake.seed('keys.ci', kind=KIND_IAM_USER, tags=CLI_TAGS)
        write(home, '[profile ci]\n' + POINTER, f'[ci]\n{PAIR}')
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert run.out == (
            "Profile 'ci' already uses the credential daemon (keys.ci).\n"
        )
        assert run.err == ''
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'

    def test_a_pointer_to_a_sign_in_with_keys(self, fake, home, capsys):
        fake.seed('login.ci', kind=KIND_LOGIN)
        two_profiles(
            home,
            '[profile web]\ncredential_daemon = login.ci\n',
            f'[web]\n{OTHER_PAIR}',
        )
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        # web works through its pointer, so it doesn't fail the run.
        assert run.rc == 0
        assert run.out.startswith(
            "Not moved: Profile 'web': It signs in through the credential "
            "daemon "
            "(credential_daemon = login.ci), and access keys can't replace a "
            'sign-in. To use keys for it, remove credential_daemon from the '
            'profile, then run this command again.\n' + TWO
        )
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert f'[web]\n{OTHER_PAIR}' in read(home, 'credentials')

    @pytest.mark.parametrize(
        'recorded', [OTHER_IAM_USER, None], ids=['another-user', 'no-record']
    )
    def test_a_leftover_that_waits_stops_the_run(
        self, fake, home, capsys, recorded
    ):
        # keys.ci2's replace waits for approval, and a later store would
        # change the daemon's records, so ci isn't tried.
        fake.seed(
            'keys.ci2',
            kind=KIND_IAM_USER,
            principal=recorded,
            tags=CLI_TAGS,
        )
        two_profiles(home)
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.out.endswith('Nothing was moved.\n')
        assert "Not moved: Profile 'ci2': " in run.err
        assert run.err.endswith(
            "Not moved: Profile 'ci': Not tried while the replace above "
            'waits for approval. After you approve, run this command '
            'again.\n'
        )
        assert moved(home, 'ci', 'ci2') == []
        if on_the_fake(fake):
            stores = [
                p['credential']
                for m, p in fake.calls
                if m == 'credential/bootstrap'
            ]
            assert stores == ['keys.ci2']
        # After the approval, the same run moves both.
        fake.approve()
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 0
        assert run.out.endswith('Moved 2 profiles.\n')
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert read(home, 'credentials') == ''

    def test_a_same_user_leftover_and_the_rest(self, fake, home, capsys):
        fake.seed(
            'keys.ci2',
            kind=KIND_IAM_USER,
            principal=DEFAULT_IAM_USER_PRINCIPAL,
            tags=CLI_TAGS,
        )
        # ci2 has the region the seeded keys have, so only the user decides.
        two_profiles(home, SEED_REGION_LINE)
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        # Same settings and user: neither credential daemon asks.
        assert run.rc == 0
        assert run.out.endswith('Moved 2 profiles.\n')
        assert_no_approval_asked(fake)
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert_stored(fake, (CI2_ID, CI_SECRET), 'keys.ci2')
        assert read(home, 'credentials') == ''

    # Fake-only: it stops the fake mid-run.
    @pytest.mark.fake_only
    def test_daemon_stops_mid_run(self, fake, home, capsys):
        write(
            home,
            '[profile ci]\n[profile ci2]\n[profile ci3]\n',
            f'[ci]\n{PAIR}[ci2]\n{CI2_PAIR}[ci3]\n{OTHER_PAIR}',
        )
        real = deletion.apply

        def stop_after(*args, **kwargs):
            real(*args, **kwargs)
            fake.stop()

        with mock.patch(DELETION_APPLY, side_effect=stop_after):
            run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.out.endswith(MOVED + REMOVED + 'Moved 1 profile.\n')
        (ci2, ci3) = run.err.strip().splitlines()[-2:]
        assert ci2.startswith("Not moved: Profile 'ci2': ")
        assert 'Nothing was moved' not in ci2
        assert ci3 == (
            "Not moved: Profile 'ci3': The credential daemon stopped "
            'answering.'
        )
        assert moved(home, 'ci', 'ci2', 'ci3') == ['ci']
        assert f'[ci2]\n{CI2_PAIR}[ci3]\n{OTHER_PAIR}' == read(
            home, 'credentials'
        )

    def test_a_removal_that_fails_exits_1(self, fake, home, capsys):
        two_profiles(home)
        real = deletion.apply
        calls = []

        def fail_first(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                # A section the writer can't edit: later removals still can.
                raise deletion.NotRemoved()
            return real(*args, **kwargs)

        with mock.patch(DELETION_APPLY, side_effect=fail_first):
            run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 1
        assert run.out.endswith(
            MOVED_CI2 + REMOVED_CI2 + 'Moved 2 profiles.\n'
        )
        assert "couldn't be removed" in run.err
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert read(home, 'credentials') == f'[ci]\n{PAIR}'

    # Fake-only: it makes the fake fail the read-back.
    @pytest.mark.fake_only
    def test_a_read_back_that_fails_doesnt_stop_the_run(
        self, fake, home, capsys
    ):
        two_profiles(home)
        fake.fail_next(
            'credential/get', 'PROVIDER_REFUSED', 'InvalidClientTokenId'
        )
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert (
            f"Not moved: Profile 'ci': {NOT_USED_IN_A_RUN}{REFUSED_KEYS}The "
            f'credential daemon said: InvalidClientTokenId. {CHECK_KEYS}\n'
        ) in run.err
        assert run.out.endswith(MOVED_CI2 + REMOVED_CI2 + 'Moved 1 profile.\n')
        assert moved(home, 'ci', 'ci2') == ['ci2']
        assert fake.credential('keys.ci').tags == CLI_TAGS
        assert f'[ci]\n{PAIR}' in read(home, 'credentials')

    # Fake-only: it makes the fake fail the read-back.
    @pytest.mark.fake_only
    def test_keys_stored_for_no_moved_profile_dont_say_nothing_moved(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        fake.fail_next(
            'credential/get', 'PROVIDER_REFUSED', 'InvalidClientTokenId'
        )
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert f"Not moved: Profile 'ci': {NOT_USED_IN_A_RUN}" in run.err
        assert run.out.endswith('No profile was moved.\n')
        assert 'Nothing was moved.' not in run.out + run.err
        assert fake.credential('keys.ci').tags == CLI_TAGS

    def test_keys_stored_before_a_partly_written_config_say_so(
        self, fake, home, capsys
    ):
        write(home, f'[profile ci]\n{PAIR}', '')

        def fail(writer, values, filename, *args, **kwargs):
            # As a full disk does: after the writer empties the file.
            open(filename, 'w').close()
            raise OSError(errno.ENOSPC, 'No space left on device', filename)

        run = secure_credentials(
            capsys, '--all', '--yes', profile=None, writer=Writer(fail)
        )
        assert run.rc == 253
        assert 'may now be empty or partly written' in run.err
        assert run.out.endswith('No profile was moved.\n')
        assert_stored(fake, (CI_ID, CI_SECRET))

    # Fake-only: it makes the fake fail the store.
    @pytest.mark.fake_only
    def test_a_store_that_fails_alone_says_nothing_moved(
        self, fake, home, capsys
    ):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        fake.fail_next('credential/bootstrap', 'INTERNAL', 'Storage is locked')
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.out.endswith('Nothing was moved.\n')
        assert fake.credential('keys.ci') is None

    # Fake-only: it makes the fake fail the store.
    @pytest.mark.fake_only
    def test_a_store_that_fails_doesnt_stop_the_run(self, fake, home, capsys):
        two_profiles(home)
        fake.fail_next('credential/bootstrap', 'INTERNAL', 'Storage is locked')
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert "Not moved: Profile 'ci'" in run.err
        assert 'Storage is locked' in run.err
        assert run.out.endswith(MOVED_CI2 + REMOVED_CI2 + 'Moved 1 profile.\n')
        assert moved(home, 'ci', 'ci2') == ['ci2']
        assert fake.credential('keys.ci') is None
        assert f'[ci]\n{PAIR}' in read(home, 'credentials')

    def test_a_pair_edited_during_the_run_names_the_profile_once(
        self, fake, home, capsys
    ):
        two_profiles(home)
        edited = f'[ci]\n{PAIR}[ci2]\n' + CI2_PAIR.replace(CI_SECRET, 'x')

        def edit(*args, **kwargs):
            # ci2's secret changes during ci's read-back.
            write(home, credentials=edited)

        with mock.patch(
            'botocore.credential_daemon.client.CredentialDaemonClient.'
            'get_credentials',
            side_effect=edit,
        ):
            run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert (
            "Not moved: Profile 'ci2': It changed in the files while this "
            'command ran.\n'
        ) in run.err
        assert moved(home, 'ci', 'ci2') == ['ci']
        assert fake.credential('keys.ci2') is None

    def test_a_read_back_that_cant_reach_the_daemon_doesnt_stop_the_run(
        self, fake, home, capsys
    ):
        # Such as a slow STS reply: the next store finds out whether the
        # credential daemon is still there.
        two_profiles(home)
        down = CredentialDaemonNotRunningError(error_msg='no socket')
        with mock.patch(
            'botocore.credential_daemon.client.CredentialDaemonClient.'
            'get_credentials',
            side_effect=[down, None],
        ):
            run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert 'stopped answering' not in run.err
        # The daemon-down advice, as for a failed store, not key advice.
        assert (
            f"Not moved: Profile 'ci': {NOT_USED_IN_A_RUN}no socket Start "
            'the credential daemon'
        ) in run.err
        assert 'Then try again.\n' in run.err
        assert run.out.endswith(MOVED_CI2 + REMOVED_CI2 + 'Moved 1 profile.\n')
        assert_no_approval_asked(fake)
        assert_stored(fake, (CI_ID, CI_SECRET))

    # Fake-only: it stops the fake mid-run.
    @pytest.mark.fake_only
    def test_daemon_stops_at_the_last_profile(self, fake, home, capsys):
        two_profiles(home)
        real = deletion.apply

        def stop_after(*args, **kwargs):
            real(*args, **kwargs)
            fake.stop()

        with mock.patch(DELETION_APPLY, side_effect=stop_after):
            run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert (
            run.err.strip()
            .splitlines()[-1]
            .startswith(
                "Not moved: Profile 'ci2': The credential daemon isn't running"
            )
        )
        assert 'stopped answering' not in run.err
        assert run.out.endswith(MOVED + REMOVED + 'Moved 1 profile.\n')

    @skip_if_root('root ignores file permissions')
    def test_config_not_writable_stops_the_run(self, fake, home, capsys):
        two_profiles(home)
        (home / 'config').chmod(0o400)
        try:
            run = secure_credentials(capsys, '--all', '--yes', profile=None)
        finally:
            (home / 'config').chmod(0o600)
        assert run.rc == 253
        lines = run.err.strip().splitlines()
        assert lines[-2].startswith("Not moved: Profile 'ci': ")
        assert lines[-1] == (
            "Not moved: Profile 'ci2': ~/.aws/config couldn't be written."
        )
        # ci's keys stay stored, as the line above says.
        assert run.out.endswith('No profile was moved.\n')
        assert read(home, 'credentials') == f'[ci]\n{PAIR}[ci2]\n{CI2_PAIR}'
        assert fake.credential('keys.ci').tags == CLI_TAGS
        # ci2 wasn't tried.
        assert fake.credential('keys.ci2') is None

    @skip_if_root('root ignores file permissions')
    def test_credentials_not_writable_stops_the_run(self, fake, home, capsys):
        two_profiles(home)
        (home / 'credentials').chmod(0o400)
        try:
            run = secure_credentials(capsys, '--all', '--yes', profile=None)
        finally:
            (home / 'credentials').chmod(0o600)
        assert run.rc == 253
        lines = run.err.strip().splitlines()
        assert lines[-2].startswith(
            "The old keys in ~/.aws/credentials [ci] couldn't be removed"
        )
        assert lines[-1] == (
            "Not moved: Profile 'ci2': ~/.aws/credentials couldn't be "
            'written.'
        )
        assert run.out.endswith(MOVED + 'Moved 1 profile.\n')
        assert read(home, 'credentials') == f'[ci]\n{PAIR}[ci2]\n{CI2_PAIR}'
        # ci2 wasn't tried.
        assert fake.credential('keys.ci2') is None

    @skip_if_root('root ignores file permissions')
    def test_credentials_not_writable_doesnt_stop_a_config_pair(
        self, fake, home, capsys
    ):
        # ci2's keys are in ~/.aws/config, so its move never writes
        # ~/.aws/credentials.
        write(
            home, f'[profile ci]\n[profile ci2]\n{CI2_PAIR}', f'[ci]\n{PAIR}'
        )
        (home / 'credentials').chmod(0o400)
        try:
            run = secure_credentials(capsys, '--all', '--yes', profile=None)
        finally:
            (home / 'credentials').chmod(0o600)
        assert run.rc == 1
        assert "couldn't be removed" in run.err
        assert 'Not moved' not in run.err
        assert run.out.endswith('Moved 2 profiles.\n')
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert CI2_ID not in read(home, 'config')

    def test_config_removal_failed_stops_a_credentials_pair(
        self, fake, home, capsys
    ):
        # ci2's keys are in ~/.aws/credentials, but its pointer write goes
        # to ~/.aws/config, whose removal for ci failed.
        write(
            home, f'[profile ci]\n{PAIR}[profile ci2]\n', f'[ci2]\n{CI2_PAIR}'
        )
        real = deletion.apply

        def fail_in_config(writer, facts, step):
            if step.file == CONFIG_FILE:
                raise OSError(errno.EACCES, 'Permission denied')
            return real(writer, facts, step)

        with mock.patch(DELETION_APPLY, side_effect=fail_in_config):
            run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert run.err.strip().splitlines()[-1] == (
            "Not moved: Profile 'ci2': ~/.aws/config couldn't be written."
        )
        assert run.out.endswith(MOVED + 'Moved 1 profile.\n')
        assert fake.credential('keys.ci2') is None

    def test_ctrl_c_during_the_moves(self, fake, home, capsys):
        two_profiles(home)
        real = deletion.apply
        calls = []

        def stop_second(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(*args, **kwargs)

        with mock.patch(DELETION_APPLY, side_effect=stop_second):
            run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 130
        assert 'Moved 2 profiles' not in run.out
        # ci's move stands; ci2 is pointed at its keys, which stay.
        assert moved(home, 'ci', 'ci2') == ['ci', 'ci2']
        assert read(home, 'credentials') == f'[ci2]\n{CI2_PAIR}'

    def test_a_broken_pointer_fails_the_run(self, fake, home, capsys):
        two_profiles(home, '[profile bad]\ncredential_daemon = my keys\n')
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert (
            run.err.count(
                "Not moved: Profile 'bad': The credential_daemon \"my keys\""
            )
            == 1
        )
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
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
        assert run.rc == 253
        assert (
            f"Not moved: Profile '{other}': It would store its keys as '{name}', "
            "which profile 'me@corp' uses in this run.\n"
        ) in run.err
        assert_stored(fake, (CI_ID, CI_SECRET), name)
        assert f'[{other}]\n{OTHER_PAIR}' in read(home, 'credentials')

    def test_ctrl_c_at_the_question(self, fake, home, capsys):
        two_profiles(home)
        before = snapshot(home)
        run = secure_credentials(
            capsys, '--all', profile=None, tty=True, answer=KeyboardInterrupt
        )
        assert run.rc == 130
        assert snapshot(home) == before
        assert fake.credential('keys.ci') is None

    def test_no_terminal_without_yes(self, fake, home, capsys):
        two_profiles(home)
        before = snapshot(home)
        run = secure_credentials(capsys, '--all', profile=None)
        assert run.rc == 253
        assert run.error == NO_TERMINAL
        assert snapshot(home) == before

    def test_answering_no(self, fake, home, capsys):
        two_profiles(home)
        before = snapshot(home)
        run = secure_credentials(
            capsys, '--all', profile=None, tty=True, answer=False
        )
        assert run.rc == 0
        assert run.out.endswith(WARNING_MANY + 'Nothing was moved.\n')
        assert snapshot(home) == before

    def test_with_profile(self, fake, home, capsys):
        two_profiles(home)
        before = snapshot(home)
        run = secure_credentials(capsys, '--all', '--yes')
        assert run.rc == 252
        assert run.error == 'Use --all or --profile, not both.'
        assert snapshot(home) == before
        assert_not_called(fake)

    def test_aws_profile_is_ignored(self, fake, home, capsys, monkeypatch):
        monkeypatch.setenv('AWS_PROFILE', 'ci')
        two_profiles(home)
        run = secure_credentials(capsys, '--all', '--yes', profile=None)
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
        run = secure_credentials(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 0
        assert picker.message == (
            'These profiles have access keys in plaintext files'
        )
        assert picker.shown == [
            'legacy   ~/.aws/config [profile legacy]',
            'ci       ~/.aws/credentials [ci]',
            'ci2      ~/.aws/credentials [ci2]',
        ]
        assert run.out.startswith(WARNING_MANY + TWO + CI_REMOVE)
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
        run = secure_credentials(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 0
        assert run.out == WARNING_MANY + 'Nothing was moved.\n'
        assert run.asked == []
        assert snapshot(home) == before
        assert fake.credential('keys.ci') is None

    def test_ctrl_c_in_the_list(self, fake, home, capsys):
        self.setup_three(home)
        before = snapshot(home)
        picker = Picker(raises=KeyboardInterrupt)
        run = secure_credentials(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 130
        # The warnings already showed, before the list.
        assert run.out.startswith(WARNING_MANY)
        assert snapshot(home) == before

    def test_input_that_ends_in_the_list_is_ctrl_c(self, fake, home, capsys):
        self.setup_three(home)
        before = snapshot(home)
        picker = Picker(raises=EOFError)
        run = secure_credentials(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 130
        assert snapshot(home) == before

    def test_no_terminal(self, fake, home, capsys):
        self.setup_three(home)
        before = snapshot(home)
        run = secure_credentials(capsys, profile=None)
        assert run.rc == 252
        assert run.error == NAME_THEM
        assert snapshot(home) == before
        assert_not_called(fake)

    def test_yes_in_a_terminal(self, fake, home, capsys):
        self.setup_three(home)
        before = snapshot(home)
        run = secure_credentials(capsys, '--yes', profile=None, tty=True)
        assert run.rc == 252
        assert run.error == NAME_THEM
        assert snapshot(home) == before
        assert_not_called(fake)

    def test_profiles_that_cant_move_arent_listed(self, fake, home, capsys):
        self.setup_three(
            home,
            '[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/dev\n'
            'credential_source = Environment\n',
            f'[dev]\n{OTHER_PAIR}',
        )
        picker = Picker()
        run = secure_credentials(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 0
        assert [row.split()[0] for row in picker.shown] == [
            'legacy',
            'ci',
            'ci2',
        ]
        # The reason prints after the list, before the plan.
        assert run.out.startswith(
            WARNING_MANY
            + DEV_ROLE
            + "Move 3 profiles into the credential daemon?\n"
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
        run = secure_credentials(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 253
        assert "Not moved: Profile 'split'" in run.err
        assert run.out == WARNING_MANY + 'Nothing was moved.\n'

    def test_a_profile_to_fix_fails_after_answering_no(
        self, fake, home, capsys
    ):
        self.setup_three(
            home,
            '[profile split]\naws_access_key_id = x\n',
            '[split]\naws_secret_access_key = y\n',
        )
        before = snapshot(home)
        run = secure_credentials(
            capsys, profile=None, tty=True, picker=Picker(), answer=False
        )
        assert run.rc == 253
        assert run.out.startswith(WARNING_MANY)
        assert run.out.count(CHANGE) == 1
        assert run.out.endswith('Nothing was moved.\n')
        assert snapshot(home) == before

    def test_nothing_movable_opens_no_list(self, fake, home, capsys):
        write(
            home,
            '[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/dev\n'
            'credential_source = Environment\n',
            f'[dev]\n{OTHER_PAIR}',
        )
        run = secure_credentials(capsys, profile=None, tty=True)
        assert run.rc == 0
        assert run.out == DEV_ROLE + 'Nothing was moved.\n'

    def test_one_profile_of_a_shared_name_can_be_picked(
        self, fake, home, capsys
    ):
        name = tagged_credential_name('keys.', 'me@corp')
        other = name[len('keys.') :]
        write(home, '', f'[me@corp]\n{PAIR}[{other}]\n{OTHER_PAIR}')
        picker = Picker(uncheck={'me@corp'})
        run = secure_credentials(capsys, profile=None, tty=True, picker=picker)
        assert len(picker.shown) == 2
        assert run.rc == 0
        assert 'uses in this run' not in run.err
        assert_stored(fake, (OTHER_ID, OTHER_SECRET), name)
        assert f'[me@corp]\n{PAIR}' in read(home, 'credentials')

    def test_nothing_to_move_opens_no_list(self, fake, home, capsys):
        write(home, role_user('dev'), '')
        run = secure_credentials(capsys, profile=None, tty=True)
        assert run.rc == 0
        assert run.out == NOTHING_TO_MOVE
        assert run.err == ''
        assert_not_called(fake)

    def test_one_profile_still_opens_the_list(self, fake, home, capsys):
        write(home, '[profile ci]\n', f'[ci]\n{PAIR}')
        picker = Picker()
        run = secure_credentials(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 0
        assert picker.shown == ['ci   ~/.aws/credentials [ci]']
        # The list's one profile is "this profile".
        assert run.out == (
            WARNING + PLAN_REMOVE + MOVED + REMOVED + 'Moved 1 profile.\n'
        )
        assert moved(home, 'ci') == ['ci']

    def test_the_warnings_come_before_the_list(
        self, fake, home, capsys, monkeypatch
    ):
        self.setup_three(home)
        # The writes to stdout and the list, in the order a terminal shows
        # them.
        writes = []
        monkeypatch.setattr(sys, 'stdout', Tee('out', sys.stdout, writes))
        picker = Picker(uncheck={'legacy'}, writes=writes)
        run = secure_credentials(capsys, profile=None, tty=True, picker=picker)
        assert run.rc == 0
        listed = [kind for kind, _ in writes].index('list')
        assert ''.join(text for _, text in writes[:listed]) == WARNING_MANY
        # The plan doesn't say them again.
        assert run.out.count(CHANGE) == 1

    def test_without_the_list_the_plan_has_the_warnings(
        self, fake, home, capsys
    ):
        self.setup_three(home)
        run = secure_credentials(capsys, tty=True)
        assert run.rc == 0
        assert run.out.count(CHANGE) == 1
        assert run.out.index(PLAN_REMOVE) < run.out.index(WARNING)
