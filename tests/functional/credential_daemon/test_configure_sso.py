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

from botocore.exceptions import CredentialDaemonError
from botocore.session import Session
from botocore.utils import sso_token_cache_key

from awscli.customizations.configure.sso_commands import ConfigureSSOCommand
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.credential_daemon.plan import PlanWriter
from awscli.customizations.credential_daemon.release import Releaser
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.sso.credential_daemon import SSOSignIn
from awscli.customizations.sso.storage_flow import SSOStorageFlow
from tests import mock
from tests.functional.credential_daemon.sso_helpers import (
    FLOW_FAILURES,
    printed,
)
from tests.functional.credential_daemon.test_sso_login import (
    ACME,
    DEV,
    bootstraps,
    read_config,
    sso_login,
    write_config,
)
from tests.utils.credential_daemon import (
    ACTIVE,
    KIND_LOGIN,
    KIND_SSO,
    NO_SESSION,
    FakeCredentialDaemon,
)
from tests.utils.credential_daemon.skips import (
    skip_if_header_ends_at_first_bracket,
)
from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT
from tests.utils.credential_daemon.writes import (
    counting,
    crash_after,
    daemon_rows,
    failing_writes,
)

SSO_UTILS = 'awscli.customizations.sso.utils'

ARGS = Namespace(no_browser=False, use_device_code=False, redirect_port=None)
GLOBALS = Namespace(
    region=None, endpoint_url=None, verify_ssl=None, connect_timeout=None
)
# What each prompt gets, by its text. A new session gets the start URL,
# region and scopes; the profile is named admin.
ANSWERS = {
    'SSO session name': 'acme',
    'SSO start URL': 'https://acme.awsapps.com/start',
    'SSO region': 'us-east-1',
    'SSO registration scopes': 'sso:account:access',
    'Default client Region': 'us-west-2',
    'CLI default output format (json if not specified)': 'json',
    'Profile name': 'admin',
    'SSO account ID': '222222222222',
    'SSO role name': 'Admin',
}
NEW_SESSION_QUESTION = (
    "Store sso-session 'acme' (profiles: the new profile) in the credential "
    'daemon instead of in ~/.aws? [Y/n] '
)
DAEMON_LINE = 'Credentials are stored in the credential daemon.\n'


@pytest.fixture(autouse=True)
def caches(tmp_path):
    token_dir = tmp_path / 'sso-cache'
    creds_dir = tmp_path / 'cli-cache'
    token_dir.mkdir()
    creds_dir.mkdir()
    with (
        mock.patch(f'{SSO_UTILS}.SSO_TOKEN_DIR', str(token_dir)),
        mock.patch(f'{SSO_UTILS}.AWS_CREDS_CACHE_DIR', str(creds_dir)),
    ):
        yield token_dir, creds_dir


@pytest.fixture
def browser():
    with mock.patch(
        'awscli.customizations.sso.credential_daemon.'
        'open_browser_with_original_ld_path'
    ) as open_:
        yield open_


def pick(account_id='555555555555', role_name='ReadOnly'):
    """The command's selector, picking this account and role."""

    def selector(items, display_format=None):
        for item in items:
            if isinstance(item, dict) and item['accountId'] == account_id:
                return item
            if item == role_name:
                return item
        raise AssertionError(f'Not offered: {account_id} {role_name}')

    return mock.Mock(side_effect=selector)


class SpyWriter(ConfigFileWriter):
    """The config writer, recording each section it edits and with what,
    under ``__section__``."""

    def __init__(self):
        super().__init__()
        self.writes = []

    def render_sections(self, lines, edits):
        for header, values in edits.items():
            self.writes.append(dict(values, __section__=header))
        return super().render_sections(lines, edits)


def configure_sso(
    fake,
    answer=True,
    answers=None,
    profile=None,
    tty=True,
    environ=None,
    sso_login=None,
    file_pair=('111111111111', 'Files'),
    args=(),
    client=None,
    ask=None,
    selector=None,
):
    """Run aws configure sso against ``fake``. Returns the storage question
    mock, the exit code, the command's writer, the prompter and the file
    sign-in mock."""
    session = Session(profile=profile)
    if client is None:
        client = CredentialDaemonClient(
            socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
        )
    values = dict(ANSWERS, **(answers or {}))
    prompter = mock.Mock()

    def get_value(current, text, **kwargs):
        value = values[text] if text in values else current
        if isinstance(value, BaseException):
            raise value
        return value

    prompter.get_value.side_effect = get_value
    if ask is None:
        ask = mock.Mock(return_value=answer)
    storage = CredentialStorage(
        session,
        credential_daemon_client=client,
        environ=environ if environ is not None else {},
        is_tty=lambda: tty,
        ask=ask,
    )
    writer = SpyWriter()
    flow = SSOStorageFlow(
        session,
        storage=storage,
        sign_in=SSOSignIn(session, client=client),
        config_writer=writer,
    )
    sso_login = sso_login or mock.Mock(return_value={'accessToken': 'token'})
    command = ConfigureSSOCommand(
        session,
        prompter=prompter,
        selector=selector or pick(),
        config_writer=writer,
        sso_login=sso_login,
        storage_flow=flow,
    )
    # A sign-in with files lists the accounts and roles with the token;
    # that's upstream's, so it's left out here.
    with mock.patch.object(
        ConfigureSSOCommand,
        '_choose_account_and_role',
        side_effect=lambda token, args: (
            command._new_profile_config_values.update(
                sso_account_id=file_pair[0], sso_role_name=file_pair[1]
            )
            or file_pair
        ),
    ):
        rc = command(list(args), GLOBALS)
    return ask, rc, writer, prompter, sso_login


# dev's pair, for a session whose lists name it.
DEV_ROLE = {
    'account_id': '111111111111',
    'account_name': 'sandbox',
    'role_name': 'Dev',
}


def listings(fake):
    return [
        (method, params)
        for method, params in fake.calls
        if method in ('credential/accounts', 'credential/roles')
    ]


def profile_write(writer, name='admin'):
    header = 'default' if name == 'default' else f'profile {name}'
    return [w for w in writer.writes if w['__section__'] == header]


class TestNewSession:
    def test_yes_signs_in_with_the_pickers_and_points_the_profile(
        self, fake, aws_dir, browser, capsys
    ):
        ask, rc, writer, _, file_login = configure_sso(fake)
        assert rc == 0
        # Asked after the session prompts, before the browser.
        assert ask.call_args[0][0] == NEW_SESSION_QUESTION
        file_login.assert_not_called()
        provider = bootstraps(fake)[0]['provider']
        assert provider['select_account_and_role'] is True
        assert 'account_id' not in provider
        assert provider['allowed_roles'] == []
        assert read_config(aws_dir) == textwrap.dedent(
            '''\
            [profile admin]
            sso_session = acme
            sso_account_id = 555555555555
            sso_role_name = ReadOnly
            region = us-west-2
            output = json
            credential_daemon = sso.acme
            [sso-session acme]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            sso_registration_scopes = sso:account:access
            credential_storage = daemon
            '''
        )
        # The pointer rides in upstream's profile write, and the answer in
        # its session write: nothing else is written.
        assert [w['__section__'] for w in writer.writes] == [
            'profile admin',
            'sso-session acme',
        ]
        assert profile_write(writer)[0]['credential_daemon'] == 'sso.acme'
        out = capsys.readouterr().out
        assert 'Using the account ID 555555555555\n' in out
        assert 'Using the role name "ReadOnly"\n' in out
        assert DAEMON_LINE in out
        assert 'Pointed profiles' not in out

    def test_a_pair_the_daemon_picked_itself_isnt_typed(
        self, fake, aws_dir, browser, capsys
    ):
        # The only account and role: the credential daemon picks them and
        # says which, so nothing is asked, and the lines are the files
        # flow's.
        fake.roles = [{'account_id': '555555555555', 'role_name': 'ReadOnly'}]
        _, rc, _, prompter, _ = configure_sso(fake)
        assert rc == 0
        texts = [c.args[1] for c in prompter.get_value.call_args_list]
        assert 'SSO account ID' not in texts
        assert 'SSO role name' not in texts
        out = capsys.readouterr().out
        assert (
            'The only AWS account available to you is: 555555555555\n'
            'Using the account ID 555555555555\n'
            'The only role available to you is: ReadOnly\n'
            'Using the role name "ReadOnly"\n'
        ) in out
        config = read_config(aws_dir)
        assert 'sso_account_id = 555555555555' in config
        assert 'sso_role_name = ReadOnly' in config

    def test_no_signs_in_with_files_and_saves_file(
        self, fake, aws_dir, browser, capsys
    ):
        ask, rc, writer, _, file_login = configure_sso(fake, answer=False)
        assert rc == 0
        file_login.assert_called_once()
        assert bootstraps(fake) == []
        config = read_config(aws_dir)
        assert 'credential_daemon' not in config
        assert config.endswith('credential_storage = file\n')
        assert [w['__section__'] for w in writer.writes] == [
            'profile admin',
            'sso-session acme',
        ]
        assert (
            "Saved credential_storage = file for sso-session 'acme'. To use "
            'the credential daemon from the next sign-in: aws configure set '
            'credential_storage daemon --sso-session acme\n'
        ) in capsys.readouterr().out

    def test_no_terminal_isnt_asked_and_uses_files(
        self, fake, aws_dir, browser
    ):
        ask, rc, _, _, file_login = configure_sso(fake, tty=False)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert 'credential_storage' not in read_config(aws_dir)

    def test_extra_scopes_use_files_without_asking(
        self, fake, aws_dir, browser, capsys
    ):
        ask, rc, _, _, file_login = configure_sso(
            fake,
            answers={
                'SSO registration scopes': (
                    'sso:account:access,codewhisperer:completions'
                )
            },
        )
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert 'credential_daemon' not in read_config(aws_dir)

    def test_the_variable_wins_without_asking(self, fake, aws_dir, browser):
        ask, rc, _, _, file_login = configure_sso(
            fake, environ={'AWS_CREDENTIAL_STORAGE': 'daemon'}
        )
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_not_called()
        config = read_config(aws_dir)
        assert 'credential_daemon = sso.acme' in config
        # The variable's answer isn't saved.
        assert 'credential_storage' not in config


class TestExistingSession:
    def test_an_unanswered_session_lists_its_profiles_and_the_new_one(
        self, fake, aws_dir, browser, capsys
    ):
        write_config(aws_dir, DEV, ACME)
        ask, rc, writer, _, _ = configure_sso(fake)
        assert rc == 0
        assert ask.call_args[0][0] == (
            "Store sso-session 'acme' (profiles: 'dev' and the new profile) "
            'in the credential daemon instead of in ~/.aws? [Y/n] '
        )
        config = read_config(aws_dir)
        assert config.count('credential_daemon = sso.acme') == 2
        # dev's pair is allowed; the new profile's is the one picked.
        assert bootstraps(fake)[0]['provider']['allowed_roles'] == [
            {'account_id': '111111111111', 'role_name': 'Dev'}
        ]
        # dev is pointed by the rest of the write, after upstream's two.
        assert [w['__section__'] for w in writer.writes] == [
            'profile admin',
            'sso-session acme',
            'profile dev',
        ]
        assert (
            "Pointed profiles 'dev' at the credential daemon.\n"
            in capsys.readouterr().out
        )

    def test_a_session_with_only_role_arn_profiles_is_asked(
        self, fake, aws_dir, browser
    ):
        # aws sso login wouldn't ask (no profile could read the
        # credential), but the new profile will.
        write_config(
            aws_dir,
            '''
            [profile ra]
            sso_session = acme
            role_arn = arn:aws:iam::222222222222:role/Admin
            source_profile = dev
            ''',
            ACME,
        )
        ask, rc, _, _, _ = configure_sso(fake)
        assert rc == 0
        assert ask.call_args[0][0] == NEW_SESSION_QUESTION
        assert 'credential_daemon = sso.acme' in read_config(aws_dir)

    def test_a_session_in_the_daemon_picks_from_its_lists(
        self, fake, aws_dir, browser, capsys
    ):
        # The credential daemon already has sso.acme, so signing in again
        # asks nothing: the account and role are picked from its lists
        # first, with the same pickers as for files.
        fake.roles.append(DEV_ROLE)
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        capsys.readouterr()
        ask, rc, _, prompter, _ = configure_sso(
            fake, selector=pick('111111111111', 'Dev')
        )
        assert rc == 0
        ask.assert_not_called()
        assert listings(fake) == [
            ('credential/accounts', {'credential': 'sso.acme'}),
            (
                'credential/roles',
                {'credential': 'sso.acme', 'account_id': '111111111111'},
            ),
        ]
        # Listed before the browser, and the pick joins allowed_roles.
        methods = [m for m, _ in fake.calls]
        assert methods.index('credential/roles') < max(
            i for i, m in enumerate(methods) if m == 'credential/bootstrap'
        )
        provider = bootstraps(fake)[1]['provider']
        assert 'account_id' not in provider
        assert provider['allowed_roles'] == [
            {'account_id': '111111111111', 'role_name': 'Dev'}
        ]
        texts = [c.args[1] for c in prompter.get_value.call_args_list]
        assert 'SSO account ID' not in texts
        assert 'SSO role name' not in texts
        out = capsys.readouterr().out
        assert 'There are 3 AWS accounts available to you.\n' in out
        assert 'Using the account ID 111111111111\n' in out
        assert 'needs your approval' not in out
        config = read_config(aws_dir)
        assert config.count('credential_daemon = sso.acme') == 2
        assert 'sso_role_name = Dev' in config

    def test_a_pick_the_session_doesnt_serve_needs_approval(
        self, fake, aws_dir, browser, capsys
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        before = read_config(aws_dir)
        capsys.readouterr()
        with pytest.raises(ConfigurationError) as e:
            configure_sso(fake)
        assert 'No profile was changed.' in str(e.value)
        assert (
            'The credential daemon needs your approval to serve role '
            '"ReadOnly" in account 555555555555 from this session.\n'
        ) in capsys.readouterr().out
        assert bootstraps(fake)[1]['provider']['allowed_roles'] == [
            {'account_id': '111111111111', 'role_name': 'Dev'},
            {'account_id': '555555555555', 'role_name': 'ReadOnly'},
        ]
        assert read_config(aws_dir) == before

    def test_a_stopped_daemon_fails_before_the_browser(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        fake.stop()
        before = read_config(aws_dir)
        with pytest.raises(ConfigurationError) as e:
            configure_sso(fake)
        assert str(e.value).endswith(
            'or to use files: aws configure set credential_storage file '
            '--sso-session acme'
        )
        browser.assert_not_called()
        assert read_config(aws_dir) == before

    def test_a_token_file_left_by_files_is_moved_in(
        self, fake, aws_dir, browser, caches, capsys
    ):
        token_dir, _ = caches
        token = token_dir / f'{sso_token_cache_key(None, "acme")}.json'
        token.write_text('{}')
        write_config(aws_dir, ACME)
        _, rc, _, _, _ = configure_sso(fake)
        assert rc == 0
        assert not token.exists()
        assert "Moved sso-session 'acme' into the credential daemon" in (
            capsys.readouterr().out
        )

    def test_a_saved_file_with_pointers_moves_out(
        self, fake, aws_dir, browser, capsys
    ):
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            ACME,
            'credential_storage = file\n',
        )
        _, rc, _, _, file_login = configure_sso(fake)
        assert rc == 0
        file_login.assert_called_once()
        assert 'credential_daemon' not in read_config(aws_dir)


class TestQuotedProfileHeader:
    """aws configure sso for [profile "my p"]: the pointer goes in the
    command's own write of the profile, as upstream writes it, and tools
    read the profile with it."""

    @pytest.mark.parametrize(
        'existing',
        [
            'region = us-east-2\n',
            'sso_session = acme\nsso_account_id = 111111111111\n'
            'sso_role_name = Dev\n',
        ],
        ids=['no sso keys', 'on the session'],
    )
    def test_the_profile_is_pointed(self, fake, aws_dir, browser, existing):
        from botocore.configloader import load_config

        write_config(aws_dir, '[profile "my p"]\n' + existing, ACME)
        _, rc, writer, _, _ = configure_sso(
            fake, answers={'Profile name': 'my p'}
        )
        assert rc == 0
        profile = load_config(str(aws_dir / 'config'))['profiles']['my p']
        assert profile['sso_session'] == 'acme'
        assert profile['credential_daemon'] == 'sso.acme'


class TestNamesWithABracket:
    """The config writer finds a section by its header up to the first
    "]" (sso.facts.session_writable)."""

    @skip_if_header_ends_at_first_bracket
    def test_a_session_named_with_a_bracket_signs_in_with_files(
        self, fake, aws_dir, browser
    ):
        # [sso-session a]b] can't be updated in place, so aws configure
        # sso signs in with files, as before, without asking.
        ask, rc, _, _, sso_login = configure_sso(
            fake, answers={'SSO session name': 'a]b'}
        )
        assert rc == 0
        ask.assert_not_called()
        sso_login.assert_called_once()
        assert bootstraps(fake) == []

    @skip_if_header_ends_at_first_bracket
    def test_a_new_profile_named_with_a_bracket_is_pointed(
        self, fake, aws_dir, browser
    ):
        # The command writes the profile it adds itself, so dev]q gets its
        # pointer in that write, as any new profile does.
        from botocore.configloader import load_config

        write_config(aws_dir, ACME)
        _, rc, _, _, _ = configure_sso(fake, answers={'Profile name': 'dev]q'})
        assert rc == 0
        profile = load_config(str(aws_dir / 'config'))['profiles']['dev]q']
        assert profile['credential_daemon'] == 'sso.acme'


class TestReplace:
    def test_a_profile_naming_another_credential_replaces_it(
        self, fake, aws_dir, browser, capsys
    ):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(
            aws_dir,
            '''
            [profile admin]
            credential_daemon = login.admin
            ''',
            ACME,
            'credential_storage = daemon\n',
        )
        _, rc, writer, _, _ = configure_sso(fake, profile='admin')
        assert rc == 0
        assert profile_write(writer)[0]['credential_daemon'] == 'sso.acme'
        assert 'login.admin' not in read_config(aws_dir)
        assert fake.credential('login.admin').status == NO_SESSION
        assert capsys.readouterr().out.endswith(
            "Signed out of the session that profile 'admin' used before.\n"
            'To use this profile, specify the profile name using --profile, '
            'as shown:\n\naws sts get-caller-identity --profile admin\n'
        )

    def test_a_no_removes_the_pointer_and_keeps_the_old_credential(
        self, fake, aws_dir, browser, capsys
    ):
        # With files, admin's pointer is removed in the command's own
        # profile write, so admin reads the files this sign-in writes.
        # login.admin isn't signed out.
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(
            aws_dir,
            '''
            [profile admin]
            credential_daemon = login.admin
            ''',
            ACME,
        )
        ask, rc, writer, _, file_login = configure_sso(
            fake, answer=False, profile='admin'
        )
        assert rc == 0
        ask.assert_called_once()
        file_login.assert_called_once()
        assert profile_write(writer)[0]['credential_daemon'] is None
        assert 'credential_daemon' not in read_config(aws_dir)
        assert fake.credential('login.admin').status == ACTIVE
        assert [m for m, _ in fake.calls if m == 'credential/logout'] == []
        out = capsys.readouterr().out
        assert (
            out.count(
                "Removed credential_daemon from profile 'admin'; it now uses "
                'the SSO sign-in.\n'
            )
            == 1
        )
        assert 'Signed out' not in out


ADMIN_ON_LOGIN = '''
[profile admin]
credential_daemon = login.admin
'''
REMOVE_ADMIN_POINTER_QUESTION = (
    "\nProfile 'admin' gets its credentials from the credential daemon "
    "(login.admin). Remove credential_daemon so 'admin' uses this SSO "
    'sign-in? (y/n): '
)
KEPT_ADMIN_POINTER_WARNING = (
    "warning: Profile 'admin' still gets its credentials from the "
    'credential daemon (login.admin), not from this SSO sign-in. To use the '
    "SSO sign-in, remove credential_daemon from profile 'admin', or run "
    'this command again and choose to remove it.\n'
)
REMOVED_ADMIN_POINTER = (
    "Removed credential_daemon from profile 'admin'; it now uses the SSO "
    'sign-in.\n'
)
PORT_80_NOTE = (
    "note: The credential daemon can't listen on port 80, so this sign-in "
    'uses files. To store it in the credential daemon, use a port from 1024 '
    'to 65535.\n'
)


def stopped_client():
    with FakeCredentialDaemon() as fake:
        client = CredentialDaemonClient(
            socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
        )
    return client


class TestNotAskedReplace:
    """aws configure sso with files and no storage question, in a
    terminal, for a profile whose credential_daemon names another
    credential: asked before its pointer is removed."""

    def run(self, fake, capsys, answer, how, profile):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        # What the file sign-in saw: the questions asked before it.
        seen = []
        ask_calls = []

        def file_sign_in(*a, **k):
            seen.append(capsys.readouterr())
            ask_calls.append(len(ask.mock_calls))
            return {'accessToken': 'token'}

        client = None
        args = ()
        if how == 'stopped':
            client = stopped_client()
        else:
            args = ('--redirect-port', '80')
        ask = mock.Mock(return_value=answer)
        _, rc, writer, _, login = configure_sso(
            fake,
            ask=ask,
            profile=profile,
            args=args,
            client=client,
            sso_login=mock.Mock(side_effect=file_sign_in),
        )
        login.assert_called_once()
        return ask, rc, writer, seen[0], ask_calls[0]

    @pytest.mark.parametrize('how', ['stopped', 'port'])
    def test_with_profile_a_yes_before_the_browser_removes_it(
        self, fake, aws_dir, browser, capsys, how
    ):
        write_config(aws_dir, ADMIN_ON_LOGIN, ACME)
        ask, rc, writer, _, asked_before = self.run(
            fake, capsys, True, how, 'admin'
        )
        assert rc == 0
        ask.assert_called_once_with(REMOVE_ADMIN_POINTER_QUESTION)
        assert asked_before == 1
        assert profile_write(writer)[0]['credential_daemon'] is None
        assert 'credential_daemon' not in read_config(aws_dir)
        assert fake.credential('login.admin').status == ACTIVE
        assert capsys.readouterr().out.count(REMOVED_ADMIN_POINTER) == 1

    @pytest.mark.parametrize('how', ['stopped', 'port'])
    def test_with_profile_a_no_keeps_it(
        self, fake, aws_dir, browser, capsys, how
    ):
        write_config(aws_dir, ADMIN_ON_LOGIN, ACME)
        ask, rc, writer, _, asked_before = self.run(
            fake, capsys, False, how, 'admin'
        )
        assert rc == 0
        ask.assert_called_once_with(REMOVE_ADMIN_POINTER_QUESTION)
        assert asked_before == 1
        assert 'credential_daemon' not in profile_write(writer)[0]
        config = read_config(aws_dir)
        assert config.count('credential_daemon = login.admin') == 1
        # The rest of the profile is written as for files.
        assert 'sso_session = acme' in config
        assert fake.credential('login.admin').status == ACTIVE
        captured = capsys.readouterr()
        assert 'Removed credential_daemon' not in captured.out
        assert KEPT_ADMIN_POINTER_WARNING in captured.err

    @pytest.mark.parametrize('answer', [True, False])
    def test_a_typed_profile_is_asked_once_it_is_named(
        self, fake, aws_dir, browser, capsys, answer
    ):
        # The profile name is asked after the browser, so that's when.
        write_config(aws_dir, ADMIN_ON_LOGIN, ACME)
        ask, rc, _, _, asked_before = self.run(
            fake, capsys, answer, 'stopped', None
        )
        assert rc == 0
        assert asked_before == 0
        ask.assert_called_once_with(REMOVE_ADMIN_POINTER_QUESTION)
        config = read_config(aws_dir)
        assert ('credential_daemon = login.admin' in config) is not answer

    def test_with_profile_on_another_session_is_asked_before_the_browser(
        self, fake, aws_dir, browser, capsys
    ):
        # admin has no account or role yet, so tools skip its pointer
        # today; once written it has both, and acme's sign-in would
        # replace login.admin, so it's asked before the browser.
        write_config(
            aws_dir,
            ADMIN_ON_LOGIN,
            'sso_session = other\n',
            ACME,
        )
        ask, rc, _, _, asked_before = self.run(
            fake, capsys, True, 'stopped', 'admin'
        )
        assert rc == 0
        assert asked_before == 1
        ask.assert_called_once_with(REMOVE_ADMIN_POINTER_QUESTION)
        assert 'login.admin' not in read_config(aws_dir)

    def test_the_port_note_comes_before_the_question(
        self, fake, aws_dir, browser, capsys
    ):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(aws_dir, ADMIN_ON_LOGIN, ACME)
        order = []
        ask = mock.Mock(
            side_effect=lambda prompt: order.extend(
                [capsys.readouterr().err, prompt]
            )
            or True
        )
        _, rc, _, _, _ = configure_sso(
            fake, ask=ask, profile='admin', args=('--redirect-port', '80')
        )
        assert rc == 0
        assert order == [PORT_80_NOTE, REMOVE_ADMIN_POINTER_QUESTION]

    def test_no_terminal_removes_it_without_asking(
        self, fake, aws_dir, browser, capsys
    ):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(aws_dir, ADMIN_ON_LOGIN, ACME)
        ask, rc, _, _, _ = configure_sso(
            fake, profile='admin', tty=False, client=stopped_client()
        )
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert REMOVED_ADMIN_POINTER in capsys.readouterr().out


CONFIGURE_SCOPES = (
    'sso_registration_scopes = sso:account:access,codewhisperer:completions\n'
)
CONFIGURE_CI = '''
[profile ci]
sso_session = acme
'''
FORCED_FILES_NOTES = {
    'scopes': (
        "Signed in with files: sso-session 'acme' sets "
        "sso_registration_scopes, which the credential daemon doesn't "
        'support.\n'
    ),
    'token reader': (
        "Signed in with files: profile 'ci' on sso-session 'acme' reads the "
        "SSO token from ~/.aws/sso/cache, which the credential daemon "
        "doesn't serve.\n"
    ),
}


class TestForcedFilesReplace:
    """aws configure sso for a profile whose credential_daemon names
    another credential, on a session its config keeps on files (extra
    registration scopes, or a profile that reads its token): asked before
    the pointer is removed, as when the credential daemon is stopped."""

    def write(self, fake, aws_dir, case, saved=''):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        if case == 'scopes':
            write_config(
                aws_dir, ADMIN_ON_LOGIN, ACME, CONFIGURE_SCOPES, saved
            )
        else:
            write_config(aws_dir, ADMIN_ON_LOGIN, CONFIGURE_CI, ACME, saved)

    def run(self, fake, capsys, answer, profile, **kwargs):
        # What the file sign-in saw: how many questions came before it.
        ask_calls = []
        ask = mock.Mock(return_value=answer)

        def file_sign_in(*a, **k):
            ask_calls.append(len(ask.mock_calls))
            return {'accessToken': 'token'}

        _, rc, writer, _, login = configure_sso(
            fake,
            ask=ask,
            profile=profile,
            sso_login=mock.Mock(side_effect=file_sign_in),
            **kwargs,
        )
        login.assert_called_once()
        return ask, rc, writer, ask_calls[0]

    @pytest.mark.parametrize('case', list(FORCED_FILES_NOTES))
    @pytest.mark.parametrize(
        'profile, asked_before',
        [
            pytest.param('admin', 1, id='--profile'),
            pytest.param(None, 0, id='typed'),
        ],
    )
    def test_a_yes_removes_it(
        self, fake, aws_dir, browser, capsys, case, profile, asked_before
    ):
        self.write(fake, aws_dir, case)
        ask, rc, writer, before = self.run(fake, capsys, True, profile)
        assert rc == 0
        # With --profile before the browser; a typed name once it's named.
        assert before == asked_before
        ask.assert_called_once_with(REMOVE_ADMIN_POINTER_QUESTION)
        assert profile_write(writer)[0]['credential_daemon'] is None
        assert 'credential_daemon' not in read_config(aws_dir)
        assert fake.credential('login.admin').status == ACTIVE
        captured = capsys.readouterr()
        assert captured.out.count(REMOVED_ADMIN_POINTER) == 1
        assert 'warning:' not in captured.err

    @pytest.mark.parametrize('case', list(FORCED_FILES_NOTES))
    @pytest.mark.parametrize('profile', ['admin', None])
    def test_a_no_keeps_it(
        self, fake, aws_dir, browser, capsys, case, profile
    ):
        self.write(fake, aws_dir, case)
        ask, rc, writer, _ = self.run(fake, capsys, False, profile)
        assert rc == 0
        ask.assert_called_once_with(REMOVE_ADMIN_POINTER_QUESTION)
        assert 'credential_daemon' not in profile_write(writer)[0]
        assert (
            read_config(aws_dir).count('credential_daemon = login.admin') == 1
        )
        assert fake.credential('login.admin').status == ACTIVE
        assert [m for m, _ in fake.calls if m == 'credential/logout'] == []
        captured = capsys.readouterr()
        assert 'Removed credential_daemon' not in captured.out
        assert KEPT_ADMIN_POINTER_WARNING in captured.err

    @pytest.mark.parametrize('case', list(FORCED_FILES_NOTES))
    @pytest.mark.parametrize('profile', ['admin', None])
    def test_the_files_note_comes_before_the_question(
        self, fake, aws_dir, browser, capsys, case, profile
    ):
        self.write(fake, aws_dir, case)
        order = []

        def ask(prompt):
            order.extend([capsys.readouterr().out, prompt])
            return True

        _, rc, _, _, _ = configure_sso(
            fake, ask=mock.Mock(side_effect=ask), profile=profile
        )
        assert rc == 0
        note = FORCED_FILES_NOTES[case]
        if profile is not None:
            # Asked before the browser, so it says what the sign-in does.
            # Without --profile it's asked after, and says what it did.
            note = note.replace('Signed in with files', 'Signs in with files')
            assert note.startswith('Signs in with files: ')
        assert order[-2].endswith(note)
        assert order[-1] == REMOVE_ADMIN_POINTER_QUESTION
        out = capsys.readouterr().out
        assert 'with files' not in out
        assert REMOVED_ADMIN_POINTER in out

    @pytest.mark.parametrize('case', list(FORCED_FILES_NOTES))
    def test_no_terminal_removes_it_without_asking(
        self, fake, aws_dir, browser, capsys, case
    ):
        self.write(fake, aws_dir, case)
        ask, rc, _, _ = self.run(fake, capsys, None, 'admin', tty=False)
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert capsys.readouterr().out.count(REMOVED_ADMIN_POINTER) == 1

    @pytest.mark.parametrize('case', list(FORCED_FILES_NOTES))
    @pytest.mark.parametrize(
        'saved, environ',
        [
            pytest.param('credential_storage = file\n', {}, id='saved'),
            pytest.param('', {'AWS_CREDENTIAL_STORAGE': 'file'}, id='env'),
        ],
    )
    def test_files_the_customer_chose_remove_it_without_asking(
        self, fake, aws_dir, browser, capsys, case, saved, environ
    ):
        self.write(fake, aws_dir, case, saved)
        ask, rc, _, _ = self.run(fake, capsys, None, 'admin', environ=environ)
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert capsys.readouterr().out.count(REMOVED_ADMIN_POINTER) == 1


class TestForcedFilesReplaceEdges:
    def test_a_profile_that_stops_reading_the_token_gets_no_note(
        self, fake, aws_dir, browser, capsys
    ):
        # admin is acme's only token reader until this command gives it an
        # account and a role, so acme still signs in with files, and admin
        # is asked about login.admin; the note, read for admin as written,
        # has no reader to name.
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(aws_dir, ADMIN_ON_LOGIN, 'sso_session = acme\n', ACME)
        order = []

        def ask(prompt):
            order.extend([capsys.readouterr().out, prompt])
            return True

        _, rc, _, _, _ = configure_sso(
            fake, ask=mock.Mock(side_effect=ask), profile='admin'
        )
        assert rc == 0
        assert order[-1] == REMOVE_ADMIN_POINTER_QUESTION
        assert 'with files' not in order[-2]
        assert 'credential_daemon' not in read_config(aws_dir)

    def test_the_last_token_reader_given_a_role_changes_nothing_else(
        self, fake, aws_dir, browser, capsys
    ):
        # ci is acme's only token reader until this command gives it an
        # account and a role. acme still signs in with files this time, but
        # nothing reads its token any more, so its saved daemon stays, dev
        # keeps credential_daemon = sso.acme, and sso.acme stays signed in:
        # the next sign-in uses the credential daemon again.
        fake.seed('sso.acme', kind=KIND_SSO, principal=None)
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            CONFIGURE_CI,
            ACME,
            'credential_storage = daemon\n',
        )
        _, rc, _, _, _ = configure_sso(fake, profile='ci', tty=False)
        assert rc == 0
        config = read_config(aws_dir)
        assert config.endswith('credential_storage = daemon\n')
        assert config.count('credential_daemon = sso.acme') == 1
        assert ('credential/logout', {'credential': 'sso.acme'}) not in (
            fake.calls
        )
        out = capsys.readouterr().out
        assert 'Changed' not in out
        assert 'Moved' not in out

    def test_a_typed_legacy_profile_that_saved_file_isnt_asked(
        self, fake, aws_dir, browser, capsys
    ):
        # tok reads the start URL's token, so the group uses files; admin,
        # named at the prompt, already saved file, so nothing asks.
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(
            aws_dir,
            ADMIN_ON_LOGIN,
            'credential_storage = file\n',
            '''
            [profile tok]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            ''',
        )
        ask, rc, _, _, _ = configure_sso(fake, answers=LEGACY_ANSWERS)
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert capsys.readouterr().out.count(REMOVED_ADMIN_POINTER) == 1


class TestRedirectPortNote:
    def test_a_port_below_1024_says_why_it_uses_files(
        self, fake, aws_dir, browser, capsys
    ):
        seen = []
        ask, rc, _, _, _ = configure_sso(
            fake,
            args=('--redirect-port', '80'),
            sso_login=mock.Mock(
                side_effect=lambda *a, **k: seen.append(
                    capsys.readouterr().err
                )
                or {'accessToken': 'token'}
            ),
        )
        assert rc == 0
        ask.assert_not_called()
        # Before the browser.
        assert seen == [PORT_80_NOTE]

    @pytest.mark.parametrize(
        'saved, environ, client',
        [
            pytest.param(
                'credential_storage = file\n', {}, None, id='saved file'
            ),
            pytest.param(
                '', {'AWS_CREDENTIAL_STORAGE': 'file'}, None, id='env'
            ),
            pytest.param('', {}, 'stopped', id='no daemon'),
        ],
    )
    def test_no_note_when_no_question_would_be_asked(
        self, fake, aws_dir, browser, capsys, saved, environ, client
    ):
        write_config(aws_dir, ACME, saved)
        _, rc, _, _, _ = configure_sso(
            fake,
            args=('--redirect-port', '80'),
            environ=environ,
            client=stopped_client() if client else None,
        )
        assert rc == 0
        assert "can't listen on port" not in capsys.readouterr().err

    def test_no_note_with_the_device_code(
        self, fake, aws_dir, browser, capsys
    ):
        ask, rc, _, _, _ = configure_sso(
            fake,
            answer=False,
            args=('--use-device-code', '--redirect-port', '80'),
        )
        assert rc == 0
        ask.assert_called_once()
        assert "can't listen on port" not in capsys.readouterr().err

    def test_a_session_in_the_daemon_still_refuses_the_port(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, ACME, 'credential_storage = daemon\n')
        with pytest.raises(ParamValidationError) as e:
            configure_sso(fake, args=('--redirect-port', '80'))
        assert '--redirect-port must be between 1024 and 65535' in str(e.value)


class TestStopsAndFailures:
    def test_a_run_stopped_after_the_sign_in_removes_the_credential_it_made(
        self, fake, aws_dir, browser
    ):
        # Nothing names it yet, so it's removed: a run again starts over,
        # with the pickers.
        with pytest.raises(KeyboardInterrupt):
            configure_sso(
                fake, answers={'Default client Region': KeyboardInterrupt()}
            )
        assert fake.credential('sso.acme') is None
        assert read_config(aws_dir) == ''

    def test_a_stopped_run_keeps_a_credential_that_was_there(
        self, fake, aws_dir, browser
    ):
        fake.roles.append(DEV_ROLE)
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        with pytest.raises(KeyboardInterrupt):
            configure_sso(
                fake,
                answers={'Default client Region': KeyboardInterrupt()},
                selector=pick('111111111111', 'Dev'),
            )
        assert fake.credential('sso.acme') is not None

    def test_a_shadowed_profile_is_refused_before_the_browser(
        self, fake, aws_dir, browser
    ):
        from awscli.customizations.credential_daemon.storage.profiles import (
            ShadowedWriteError,
        )

        write_config(aws_dir, ACME, 'credential_storage = daemon\n')
        (aws_dir / 'credentials').write_text(
            '[admin]\ncredential_daemon = login.admin\n'
        )
        with pytest.raises(ShadowedWriteError):
            configure_sso(fake, profile='admin')
        assert bootstraps(fake) == []
        browser.assert_not_called()

    def test_a_failed_sign_out_exits_1(self, fake, aws_dir, browser, capsys):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(
            aws_dir,
            '''
            [profile admin]
            credential_daemon = login.admin
            ''',
            ACME,
            'credential_storage = daemon\n',
        )
        fake.fail_next('credential/logout', 'INTERNAL', 'Storage is locked')
        _, rc, _, _, _ = configure_sso(fake, profile='admin')
        assert rc == 1
        assert 'credential_daemon = sso.acme' in read_config(aws_dir)

    def test_a_failed_write_leaves_the_config_as_it_was(
        self, fake, aws_dir, browser, capsys
    ):
        # The command's own sections and dev's pointer are one write: a
        # full disk leaves all of it out.
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        before = read_config(aws_dir)
        with failing_writes():
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 1
        assert read_config(aws_dir) == before
        captured = capsys.readouterr()
        assert (
            "Signed in, but the config file wasn't updated: [Errno 28] No "
            'space left on device. Nothing was written. Sign in again to '
            'finish.\n'
        ) in captured.err
        # Nothing says how to use a profile the write didn't finish.
        assert '--profile' not in captured.out

    def test_a_failed_own_write_removes_the_credential_it_made(
        self, fake, aws_dir, browser, capsys
    ):
        # The run didn't finish, so the credential it made is removed, and
        # the next run starts over.
        before = read_config(aws_dir)
        with failing_writes():
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 1
        assert fake.credential('sso.acme') is None
        assert read_config(aws_dir) == before
        captured = capsys.readouterr()
        assert (
            "Signed in, but the config file wasn't updated: [Errno 28] No "
            'space left on device. Nothing was written. Sign in again to '
            'finish.\n'
        ) in captured.err
        assert 'which no profile uses' not in captured.err
        # The credential is gone, and the profile isn't written.
        assert DAEMON_LINE not in captured.out
        assert '--profile admin' not in captured.out
        _, rc, _, _, _ = configure_sso(fake)
        assert rc == 0
        assert 'credential_daemon = sso.acme' in read_config(aws_dir)
        assert fake.credential('sso.acme') is not None

    def test_a_failed_own_write_keeps_a_credential_that_was_there(
        self, fake, aws_dir, browser, capsys
    ):
        # Another run made sso.acme, so this one keeps it, and says where
        # the credentials are.
        fake.roles.append(DEV_ROLE)
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        capsys.readouterr()
        with failing_writes():
            _, rc, _, _, _ = configure_sso(
                fake, selector=pick('111111111111', 'Dev')
            )
        assert rc == 1
        assert fake.credential('sso.acme') is not None
        captured = capsys.readouterr()
        assert 'Nothing was written. Sign in again to finish.\n' in (
            captured.err
        )
        assert DAEMON_LINE in captured.out
        assert '--profile admin' not in captured.out

    def test_a_failed_removal_after_a_failed_write_says_unused(
        self, fake, aws_dir, browser, capsys
    ):
        # Nothing names sso.acme after a write that failed, so the note
        # about the credential left says no profile uses it.
        fake.fail_next('credential/logout', 'INTERNAL', 'Storage is locked')
        with failing_writes():
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 1
        assert fake.credential('sso.acme') is not None
        err = capsys.readouterr().err
        assert (
            "The credential daemon still holds credential 'sso.acme', which "
            'no profile uses: Storage is locked (INTERNAL).\n'
        ) in err

    def test_a_failed_write_with_files_fails_as_upstream(
        self, fake, aws_dir, browser, sock_dir
    ):
        # No credential daemon here, so the sign-in uses files, and a write
        # that fails raises as it does without the credential daemon.
        client = CredentialDaemonClient(
            socket_path=str(sock_dir / 'none.sock'),
            timeout=SCRIPTED_CALL_TIMEOUT,
        )
        before = read_config(aws_dir)
        with failing_writes():
            with pytest.raises(OSError):
                configure_sso(fake, client=client, tty=False)
        assert read_config(aws_dir) == before

    def test_a_failed_write_keeps_the_replaced_credential(
        self, fake, aws_dir, browser, capsys
    ):
        # admin still names login.admin, so the next run replaces it.
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(
            aws_dir, ADMIN_ON_LOGIN, ACME, 'credential_storage = daemon\n'
        )
        with failing_writes():
            _, rc, _, _, _ = configure_sso(fake, profile='admin')
        assert rc == 1
        assert 'credential_daemon = login.admin' in read_config(aws_dir)
        assert fake.credential('login.admin').status == ACTIVE
        assert fake.credential('sso.acme') is None
        err = capsys.readouterr().err
        assert 'Nothing was written. Sign in again to finish.\n' in err
        assert 'no profile uses it' not in err
        _, rc, _, _, _ = configure_sso(fake, profile='admin')
        assert rc == 0
        assert 'credential_daemon = sso.acme' in read_config(aws_dir)
        assert ('credential/logout', {'credential': 'login.admin'}) in (
            fake.calls
        )

    @pytest.mark.parametrize('reason, message', FLOW_FAILURES)
    def test_flow_failures_name_the_device_code_flag(
        self, fake, aws_dir, browser, reason, message
    ):
        fake.fail_auth_code_sign_in(reason)
        with pytest.raises(CredentialDaemonError) as e:
            configure_sso(fake)
        # Printed as upstream's sign-in failures are: no "(...)" label,
        # exit 255.
        assert printed(e.value) == (f'\naws: [ERROR]: {message}\n', 255)
        assert e.value.data['reason'] == reason
        assert len(bootstraps(fake)) == 1
        assert read_config(aws_dir) == ''

    def test_another_sign_in_failure_is_shown_as_it_came(
        self, fake, aws_dir, browser
    ):
        fake.fail_next('credential/bootstrap', 'INTERNAL', 'Storage is locked')
        with pytest.raises(CredentialDaemonError) as e:
            configure_sso(fake)
        assert 'device code' not in str(e.value)
        assert printed(e.value) == (
            '\naws: [ERROR]: Storage is locked (INTERNAL)\n',
            255,
        )

    def test_typed_values_dont_default_to_another_profiles(
        self, fake, aws_dir, browser
    ):
        # Without --profile, [default] isn't the profile being added.
        fake.fail_listing('accounts', 'listing_refused')
        write_config(
            aws_dir,
            '''
            [default]
            sso_account_id = 999999999999
            sso_role_name = Other
            ''',
            DEV,
            ACME,
            'credential_storage = daemon\n',
        )
        sso_login(fake, args=('--profile', 'dev'))
        _, rc, _, prompter, _ = configure_sso(
            fake,
            answers={'SSO account ID': '111111111111', 'SSO role name': 'Dev'},
        )
        assert rc == 0
        currents = {
            c.args[1]: c.args[0] for c in prompter.get_value.call_args_list
        }
        assert currents['SSO account ID'] is None
        assert currents['SSO role name'] is None

    def test_an_existing_vanity_session_sends_the_portal_url(
        self, fake, aws_dir, browser
    ):
        write_config(
            aws_dir,
            '''
            [sso-session acme]
            sso_start_url = https://sso.acme.com
            sso_region = us-east-1
            ''',
        )
        with mock.patch(
            'awscli.customizations.configure.credential_daemon_sso.'
            'resolve_start_url',
            return_value=(
                'https://d-1234567890.portal.us-west-2.app.aws',
                'us-west-2',
            ),
        ):
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 0
        provider = bootstraps(fake)[0]['provider']
        assert provider['start_url'] == (
            'https://d-1234567890.portal.us-west-2.app.aws'
        )
        assert provider['sso_region'] == 'us-west-2'
        # The credential keeps the session's name.
        assert bootstraps(fake)[0]['credential'] == 'sso.acme'


class TestListingFailures:
    def test_a_refused_account_listing_asks_for_both(
        self, fake, aws_dir, browser, capsys
    ):
        fake.fail_listing('accounts', 'listing_refused')
        _, rc, _, prompter, _ = configure_sso(fake)
        assert rc == 0
        texts = [c.args[1] for c in prompter.get_value.call_args_list]
        assert texts.index('SSO account ID') < texts.index('SSO role name')
        out = capsys.readouterr().out
        assert (
            'IAM Identity Center refused to list your AWS accounts: '
            'ForbiddenException: No access. Enter the account ID.\n'
            'Using the account ID 222222222222\n'
            'Enter the role name in account 222222222222.\n'
            'Using the role name "Admin"\n'
        ) in out
        assert [
            p['selection']
            for m, p in fake.calls
            if m == 'credential/bootstrap/respond'
        ] == ['<redacted>', '<redacted>']
        config = read_config(aws_dir)
        assert 'sso_account_id = 222222222222' in config
        assert 'credential_daemon = sso.acme' in config

    def test_a_failed_role_listing_asks_for_the_role_only(
        self, fake, aws_dir, browser, capsys
    ):
        fake.fail_listing('roles', 'listing_unavailable')
        _, rc, _, prompter, _ = configure_sso(
            fake, answers={'SSO role name': 'Ops'}
        )
        assert rc == 0
        texts = [c.args[1] for c in prompter.get_value.call_args_list]
        assert 'SSO account ID' not in texts
        assert (
            "IAM Identity Center couldn't list your roles: "
            'TooManyRequestsException: Rate exceeded. Enter the role name in '
            'account 555555555555.\n'
        ) in capsys.readouterr().out
        assert 'sso_role_name = Ops' in read_config(aws_dir)

    def test_the_only_account_then_a_failed_role_listing(
        self, fake, aws_dir, browser, capsys
    ):
        fake.roles = [{'account_id': '555555555555', 'role_name': 'Admin'}]
        fake.fail_listing('roles', 'listing_unavailable')
        _, rc, _, _, _ = configure_sso(fake, answers={'SSO role name': 'Ops'})
        assert rc == 0
        out = capsys.readouterr().out
        assert (
            "IAM Identity Center couldn't list your roles: "
            'TooManyRequestsException: Rate exceeded. Enter the role name.\n'
        ) in out
        assert 'The only AWS account available to you is: 555555555555' in out
        config = read_config(aws_dir)
        assert 'sso_account_id = 555555555555' in config
        assert 'sso_role_name = Ops' in config

    def test_a_malformed_answer_isnt_sent(self, fake, aws_dir, browser):
        # The prompt's validator would ask again; past it, the CLI refuses
        # it before the credential daemon, which would end the sign-in.
        fake.fail_listing('accounts', 'listing_refused')
        with pytest.raises(ParamValidationError) as e:
            configure_sso(fake, answers={'SSO account ID': '1234'})
        assert str(e.value) == (
            "The account ID you entered isn't valid. An account ID is 12 "
            'digits.'
        )
        assert 'credential/bootstrap/respond' not in [m for m, _ in fake.calls]
        assert fake.credential('sso.acme') is None
        assert read_config(aws_dir) == ''

    def test_a_refused_token_saves_nothing(self, fake, aws_dir, browser):
        fake.fail_listing('accounts', 'token_refused')
        with pytest.raises(CredentialDaemonError) as e:
            configure_sso(fake)
        assert e.value.code == 'REAUTH_REQUIRED'
        assert fake.credential('sso.acme') is None
        assert read_config(aws_dir) == ''

    def test_no_terminal_says_why_and_saves_nothing(
        self, fake, aws_dir, browser
    ):
        # credential_storage is already set, so the command asks nothing
        # before the sign-in; the only question is the account ID.
        write_config(aws_dir, ACME, 'credential_storage = daemon\n')
        before = read_config(aws_dir)
        fake.fail_listing('accounts', 'listing_refused')
        with pytest.raises(ConfigurationError) as e:
            configure_sso(fake, tty=False)
        assert "There's no terminal to enter the account ID in." in str(
            e.value
        )
        # No answer went back, and the credential daemon stores nothing
        # for a sign-in whose question wasn't answered.
        assert 'credential/bootstrap/respond' not in [m for m, _ in fake.calls]
        assert fake.credential('sso.acme') is None
        assert read_config(aws_dir) == before


class TestExistingSessionListings:
    def test_an_ended_session_signs_in_first(
        self, fake, aws_dir, browser, capsys
    ):
        # A week later, say: there's no token to list with, so the sign-in
        # comes first. A pick it serves needs nothing more.
        fake.roles.append(DEV_ROLE)
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        fake.expire('sso.acme')
        capsys.readouterr()
        _, rc, _, _, _ = configure_sso(
            fake, selector=pick('111111111111', 'Dev')
        )
        assert rc == 0
        assert len(bootstraps(fake)) == 2
        assert (
            'Your session in the credential daemon has ended. Sign in again, '
            'then choose the account and role.\n'
        ) in capsys.readouterr().out
        assert read_config(aws_dir).count('credential_daemon = sso.acme') == 2

    def test_an_ended_session_and_a_new_pick_sign_in_again(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        fake.expire('sso.acme')
        before = read_config(aws_dir)
        with pytest.raises(ConfigurationError) as e:
            configure_sso(fake)
        assert 'No profile was changed.' in str(e.value)
        first, second = bootstraps(fake)[1:]
        assert first['provider']['allowed_roles'] == [
            {'account_id': '111111111111', 'role_name': 'Dev'}
        ]
        assert second['provider']['allowed_roles'][-1] == {
            'account_id': '555555555555',
            'role_name': 'ReadOnly',
        }
        assert read_config(aws_dir) == before

    def test_a_failed_account_listing_types_both(
        self, fake, aws_dir, browser, capsys
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        fake.fail_listing('accounts', 'listing_unavailable')
        capsys.readouterr()
        _, rc, _, _, _ = configure_sso(
            fake,
            answers={'SSO account ID': '111111111111', 'SSO role name': 'Dev'},
        )
        assert rc == 0
        assert (
            "IAM Identity Center couldn't list your AWS accounts: "
            'TooManyRequestsException: Rate exceeded. Enter the account ID.\n'
        ) in capsys.readouterr().out
        assert bootstraps(fake)[1]['provider']['allowed_roles'] == [
            {'account_id': '111111111111', 'role_name': 'Dev'}
        ]

    def test_a_failed_role_listing_types_the_role(
        self, fake, aws_dir, browser, capsys
    ):
        fake.roles.append(DEV_ROLE)
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        fake.fail_listing('roles', 'listing_refused')
        _, rc, _, prompter, _ = configure_sso(
            fake,
            answers={'SSO role name': 'Dev'},
            selector=pick('111111111111', 'Dev'),
        )
        assert rc == 0
        texts = [c.args[1] for c in prompter.get_value.call_args_list]
        assert texts.count('SSO account ID') == 0
        assert texts.count('SSO role name') == 1
        assert (
            'IAM Identity Center refused to list your roles: '
            'ForbiddenException: No access. Enter the role name in account '
            '111111111111.\n'
        ) in capsys.readouterr().out
        assert bootstraps(fake)[1]['provider']['allowed_roles'] == [
            {'account_id': '111111111111', 'role_name': 'Dev'}
        ]


LEGACY_ANSWERS = {'SSO session name': None}
LEGACY_NAME = 'sso.acme.awsapps.com-start-66ae158b'


class TestLegacyFormat:
    """No session name: the profile joins the legacy profiles on its start
    URL, and the answer is on the profiles."""

    def test_the_question_names_the_group_and_the_answer_goes_on_the_profile(
        self, fake, aws_dir, browser, capsys
    ):
        write_config(
            aws_dir,
            '''
            [profile old]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            sso_account_id = 111111111111
            sso_role_name = Dev
            ''',
        )
        ask, rc, writer, _, file_login = configure_sso(
            fake, answers=LEGACY_ANSWERS
        )
        assert rc == 0
        assert ask.call_args[0][0] == (
            'Store the SSO sign-in for https://acme.awsapps.com/start '
            "(profiles: 'old' and the new profile) in the credential daemon "
            'instead of in ~/.aws? [Y/n] '
        )
        file_login.assert_not_called()
        assert bootstraps(fake)[0]['provider']['remote'] is True
        # The new profile's answer and pointer go with its own values.
        admin = profile_write(writer)[0]
        assert admin['credential_storage'] == 'daemon'
        assert admin['credential_daemon'] == LEGACY_NAME
        assert admin['sso_start_url'] == 'https://acme.awsapps.com/start'
        assert [w['__section__'] for w in writer.writes] == [
            'profile admin',
            'profile old',
        ]
        config = read_config(aws_dir)
        assert config.count('credential_storage = daemon') == 2
        assert config.count(f'credential_daemon = {LEGACY_NAME}') == 2
        out = capsys.readouterr().out
        assert "Changed credential_storage for profile 'old' to daemon.\n" in (
            out
        )

    def test_no_signs_in_with_files_and_saves_file_on_the_profile(
        self, fake, aws_dir, browser
    ):
        ask, rc, writer, _, file_login = configure_sso(
            fake, answer=False, answers=LEGACY_ANSWERS
        )
        assert rc == 0
        ask.assert_called_once()
        file_login.assert_called_once()
        assert profile_write(writer)[0]['credential_storage'] == 'file'
        assert 'credential_daemon' not in read_config(aws_dir)

    def test_an_existing_member_named_at_the_prompt_is_changed_to_match(
        self, fake, aws_dir, browser, capsys
    ):
        # old is in the credential daemon, so the group signs in there
        # without asking; old2, named at the profile prompt, said file and
        # is changed, so it doesn't move the group back.
        write_config(
            aws_dir,
            f"""
            [profile old]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            sso_account_id = 111111111111
            sso_role_name = Dev
            credential_daemon = {LEGACY_NAME}

            [profile old2]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            sso_account_id = 222222222222
            sso_role_name = Admin
            credential_storage = file
            """,
        )
        ask, rc, writer, _, _ = configure_sso(
            fake,
            answers=dict(
                LEGACY_ANSWERS,
                **{
                    'Profile name': 'old2',
                    'SSO account ID': '222222222222',
                    'SSO role name': 'Admin',
                },
            ),
        )
        assert rc == 0
        ask.assert_not_called()
        old2 = profile_write(writer, 'old2')[0]
        assert old2['credential_storage'] == 'daemon'
        assert old2['credential_daemon'] == LEGACY_NAME
        assert (
            "Changed credential_storage for profile 'old2' to daemon.\n"
            in (capsys.readouterr().out)
        )

    def test_a_stopped_daemon_names_no_profile_before_it_has_a_name(
        self, fake, aws_dir, browser
    ):
        write_config(
            aws_dir,
            f"""
            [profile old]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            sso_account_id = 111111111111
            sso_role_name = Dev
            credential_daemon = {LEGACY_NAME}
            """,
        )
        fake.stop()
        with pytest.raises(ConfigurationError) as e:
            configure_sso(fake, answers=LEGACY_ANSWERS)
        assert '--profile None' not in str(e.value)
        browser.assert_not_called()


# Each step of a command that a crash can come after: its config write,
# then its release of the credential the profile used before.
STEPS = ((PlanWriter, 'write'), (Releaser, 'release'))


class TestCrashThenRetry:
    """aws configure sso for admin, replacing login.admin, stopped after
    each step, such as by Ctrl-C, then run again."""

    def given(self, fake, aws_dir):
        fake.reset()
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(
            aws_dir, ADMIN_ON_LOGIN, ACME, 'credential_storage = daemon\n'
        )

    def finished(self, fake, aws_dir):
        self.given(fake, aws_dir)
        _, rc, _, _, _ = configure_sso(fake, profile='admin')
        assert rc == 0
        return read_config(aws_dir), daemon_rows(fake)

    def test_a_run_writes_once_then_releases_once(
        self, fake, aws_dir, browser
    ):
        self.given(fake, aws_dir)
        with counting(STEPS) as counts:
            configure_sso(fake, profile='admin')
        assert counts == [1, 1]

    def test_a_crash_after_the_write_leaves_the_old_credential_signed_in(
        self, fake, aws_dir, browser
    ):
        # The config no longer names login.admin, so the retry has nothing
        # to replace: login.admin stays signed in until aws logout --all.
        config, rows = self.finished(fake, aws_dir)
        self.given(fake, aws_dir)
        with crash_after(PlanWriter, 'write', 1):
            with pytest.raises(KeyboardInterrupt):
                configure_sso(fake, profile='admin')
        assert read_config(aws_dir) == config
        _, rc, _, _, _ = configure_sso(fake, profile='admin')
        assert rc == 0
        assert read_config(aws_dir) == config
        assert daemon_rows(fake) == [
            (name, kind, ACTIVE if name == 'login.admin' else status)
            for name, kind, status in rows
        ]

    def test_a_crash_after_the_release_ends_as_one_run(
        self, fake, aws_dir, browser
    ):
        config, rows = self.finished(fake, aws_dir)
        self.given(fake, aws_dir)
        with crash_after(Releaser, 'release', 1):
            with pytest.raises(KeyboardInterrupt):
                configure_sso(fake, profile='admin')
        # sso.acme is stored now, so signing in to it again asks for the
        # credential daemon's approval, as any second run does.
        with pytest.raises(ConfigurationError):
            configure_sso(fake, profile='admin')
        fake.approve()
        _, rc, _, _, _ = configure_sso(fake, profile='admin')
        assert rc == 0
        assert read_config(aws_dir) == config
        assert daemon_rows(fake) == rows
