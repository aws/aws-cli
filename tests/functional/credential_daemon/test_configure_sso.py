# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import os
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
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.lines import (
    OLDER_SDKS_URL as URL,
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
    DEV_IN_DAEMON,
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
from tests.utils.credential_daemon.real import assert_no_approval_requests
from tests.utils.credential_daemon.skips import (
    skip_if_header_ends_at_first_bracket,
)
from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT

SSO_UTILS = 'awscli.customizations.sso.utils'
ASK_MODULE = 'awscli.customizations.credential_daemon.storage.ask'

ARGS = Namespace(no_browser=False, use_device_code=False, redirect_port=None)
GLOBALS = Namespace(
    region=None, endpoint_url=None, verify_ssl=None, connect_timeout=None
)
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
    "daemon instead of in ~/.aws?\nOlder AWS SDKs can't use this profile: "
    f"they don't read the credential daemon. For a workaround, see {URL} "
    '[Y/n] '
)
DAEMON_LINE = 'Credentials are stored in the credential daemon.\n'
RESOLVE = (
    'awscli.customizations.configure.credential_daemon_sso.resolve_start_url'
)
VANITY_SESSION = '''
[sso-session acme]
sso_start_url = https://sso.acme.com
sso_region = us-east-1
'''
PORTAL = ('https://d-1234567890.portal.us-west-2.app.aws', 'us-west-2')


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
    def selector(items, display_format=None):
        for item in items:
            if isinstance(item, dict) and item['accountId'] == account_id:
                return item
            if item == role_name:
                return item
        raise AssertionError(f'Not offered: {account_id} {role_name}')

    return mock.Mock(side_effect=selector)


class SpyWriter(ConfigFileWriter):
    def __init__(self):
        super().__init__()
        self.writes = []

    def update_config(self, new_values, config_filename):
        self.writes.append(dict(new_values))
        super().update_config(new_values, config_filename)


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
    # tty=None: the CLI's own terminal check.
    terminal = {} if tty is None else {'is_tty': lambda: tty}
    storage = CredentialStorage(
        session,
        credential_daemon_client=client,
        environ=environ if environ is not None else {},
        ask=ask,
        **terminal,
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


def fail_write(section):
    real = SpyWriter.update_config

    def update_config(self, new_values, config_filename):
        if new_values['__section__'] == section:
            raise OSError(28, 'No space left on device')
        real(self, new_values, config_filename)

    return mock.patch.object(SpyWriter, 'update_config', update_config)


DEV_ROLE = {
    'account_id': '111111111111',
    'account_name': 'sandbox',
    'role_name': 'Dev',
}


def removes(fake):
    return [
        params
        for method, params in fake.calls
        if method == 'credential/remove'
    ]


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
    @pytest.mark.fake_only
    def test_yes_signs_in_with_the_pickers_and_sets_the_daemon_setting(
        self, fake, aws_dir, browser, capsys
    ):
        ask, rc, writer, _, file_login = configure_sso(fake)
        assert rc == 0
        assert ask.call_args[0][0] == NEW_SESSION_QUESTION
        file_login.assert_not_called()
        provider = bootstraps(fake)[0]['provider']
        # No pair, so the credential daemon offers what it can list.
        assert 'account_id' not in provider
        assert 'role_name' not in provider
        assert 'select_account_and_role' not in provider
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
        assert [w['__section__'] for w in writer.writes] == [
            'profile admin',
            'sso-session acme',
        ]
        assert profile_write(writer)[0]['credential_daemon'] == 'sso.acme'
        out = capsys.readouterr().out
        assert 'Using the account ID 555555555555\n' in out
        assert 'Using the role name "ReadOnly"\n' in out
        assert DAEMON_LINE in out
        assert ' now get' not in out

    @pytest.mark.fake_only
    def test_the_only_account_with_several_roles(
        self, fake, aws_dir, browser, capsys
    ):
        fake.roles = [
            {'account_id': '555555555555', 'role_name': 'Admin'},
            {'account_id': '555555555555', 'role_name': 'ReadOnly'},
        ]
        _, rc, _, _, _ = configure_sso(fake, selector=pick())
        assert rc == 0
        # The daemon names the account it picked only in the result, so
        # the account lines follow the role's.
        assert (
            'There are 2 roles available to you.\n'
            'Using the role name "ReadOnly"\n'
            'The only AWS account available to you is: 555555555555\n'
            'Using the account ID 555555555555\n'
        ) in capsys.readouterr().out
        config = read_config(aws_dir)
        assert 'sso_account_id = 555555555555' in config
        assert 'sso_role_name = ReadOnly' in config

    @pytest.mark.fake_only
    def test_a_pair_the_daemon_picked_itself_isnt_typed(
        self, fake, aws_dir, browser, capsys
    ):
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

    @pytest.mark.fake_only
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
        assert 'credential_storage' not in config

    @pytest.mark.fake_only
    def test_the_next_sign_in_needs_no_approval(
        self, fake, aws_dir, browser, capsys
    ):
        # The sign-in stored no allowed_roles; aws sso login now sends the
        # new profile's pair, which the credential serves already.
        _, rc, _, _, _ = configure_sso(fake)
        assert rc == 0
        _, rc = sso_login(fake, args=('--profile', 'admin'))
        assert rc == 0
        assert bootstraps(fake)[-1]['provider']['allowed_roles'] == [
            {'account_id': '555555555555', 'role_name': 'ReadOnly'}
        ]
        assert_no_approval_requests(fake)
        assert 'approval' not in capsys.readouterr().out


class TestExistingSession:
    @pytest.mark.fake_only
    def test_an_unanswered_session_lists_its_profiles_and_the_new_one(
        self, fake, aws_dir, browser, capsys
    ):
        write_config(aws_dir, DEV, ACME)
        ask, rc, writer, _, _ = configure_sso(fake)
        assert rc == 0
        assert ask.call_args[0][0] == (
            "Store sso-session 'acme' (profiles: 'dev' and the new profile) "
            "in the credential daemon instead of in ~/.aws?\nOlder "
            "AWS SDKs can't use these profiles: they don't read the "
            f'credential daemon. For a workaround, see {URL} [Y/n] '
        )
        config = read_config(aws_dir)
        assert config.count('credential_daemon = sso.acme') == 2
        assert bootstraps(fake)[0]['provider']['allowed_roles'] == [
            {'account_id': '111111111111', 'role_name': 'Dev'}
        ]
        assert [w['__section__'] for w in writer.writes] == [
            'profile admin',
            'sso-session acme',
            'profile dev',
        ]
        assert (
            "Profile 'dev' now gets its credentials from the credential "
            'daemon.\n' in capsys.readouterr().out
        )

    def test_a_session_with_only_role_arn_profiles_is_asked(
        self, fake, aws_dir, browser
    ):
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

    @pytest.mark.fake_only
    def test_a_session_in_the_daemon_picks_from_its_lists(
        self, fake, aws_dir, browser, capsys
    ):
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
        # Dev is served already, so the sso login's sign-in is the only one.
        assert len(bootstraps(fake)) == 1
        browser.assert_called_once()
        texts = [c.args[1] for c in prompter.get_value.call_args_list]
        assert 'SSO account ID' not in texts
        assert 'SSO role name' not in texts
        out = capsys.readouterr().out
        assert 'There are 3 AWS accounts available to you.\n' in out
        assert 'Using the account ID 111111111111\n' in out
        assert 'your approval' not in out
        config = read_config(aws_dir)
        assert config.count('credential_daemon = sso.acme') == 2
        assert 'sso_role_name = Dev' in config

    @pytest.mark.fake_only
    def test_configure_sso_twice_signs_in_once(
        self, fake, aws_dir, browser, capsys
    ):
        # As files reuse the cached token, a pick the session serves
        # already doesn't open the browser again.
        write_config(aws_dir, ACME, 'credential_storage = daemon\n')
        configure_sso(fake, selector=pick())
        assert len(bootstraps(fake)) == 1
        browser.reset_mock()
        capsys.readouterr()
        _, rc, _, _, _ = configure_sso(
            fake, answers={'Profile name': 'again'}, selector=pick()
        )
        assert rc == 0
        assert len(bootstraps(fake)) == 1
        browser.assert_not_called()
        assert 'your approval' not in capsys.readouterr().out
        config = read_config(aws_dir)
        assert config.count('credential_daemon = sso.acme') == 2
        assert '[profile again]' in config

    @pytest.mark.fake_only
    def test_a_new_session_named_like_a_stored_one_signs_in(
        self, fake, aws_dir, browser
    ):
        # Files sign a new sso-session in even with a token cached.
        write_config(aws_dir, ACME, 'credential_storage = daemon\n')
        configure_sso(fake, selector=pick())
        write_config(aws_dir, '')
        _, rc, _, _, _ = configure_sso(
            fake, answers={'Profile name': 'again'}, selector=pick()
        )
        assert rc == 0
        assert len(bootstraps(fake)) == 2

    @pytest.mark.fake_only
    def test_a_pick_the_session_doesnt_serve_needs_approval(
        self, fake, aws_dir, browser, capsys
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        before = read_config(aws_dir)
        capsys.readouterr()
        with pytest.raises(ConfigurationError) as e:
            configure_sso(fake)
        assert str(e.value).endswith(
            "Once it's approved, run this command again with the same account "
            'and role. No profile was changed.'
        )
        assert (
            'The credential daemon may need your approval to serve role '
            '"ReadOnly" in account 555555555555 from this session.\n'
        ) in capsys.readouterr().out
        provider = bootstraps(fake)[1]['provider']
        assert 'account_id' not in provider
        assert provider['allowed_roles'] == [
            {'account_id': '111111111111', 'role_name': 'Dev'},
            {'account_id': '555555555555', 'role_name': 'ReadOnly'},
        ]
        assert read_config(aws_dir) == before

    def test_the_approved_pick_is_applied_by_the_rerun(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        with pytest.raises(ConfigurationError):
            configure_sso(fake)
        fake.approve()
        _, rc, _, _, _ = configure_sso(fake)
        assert rc == 0
        assert 'sso_role_name = ReadOnly' in read_config(aws_dir)

    @pytest.mark.fake_only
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

    def test_a_saved_file_with_daemon_settings_moves_out(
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

    def test_a_member_given_by_profile_isnt_called_new(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, DEV, ACME)
        ask, rc, _, _, _ = configure_sso(fake, profile='dev')
        assert rc == 0
        assert ask.call_args[0][0] == (
            "Store sso-session 'acme' (profiles: 'dev') in the credential "
            "daemon instead of in ~/.aws?\nOlder AWS SDKs can't use this "
            "profile: they don't read the credential daemon. For a "
            f'workaround, see {URL} [Y/n] '
        )

    def test_a_profile_given_by_profile_that_isnt_a_member_is_new(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, DEV, ACME)
        ask, rc, _, _, _ = configure_sso(fake, profile='admin')
        assert rc == 0
        assert ask.call_args[0][0] == (
            "Store sso-session 'acme' (profiles: 'dev' and the new profile) "
            "in the credential daemon instead of in ~/.aws?\nOlder "
            "AWS SDKs can't use these profiles: they don't read the "
            f'credential daemon. For a workaround, see {URL} [Y/n] '
        )

    @pytest.mark.fake_only
    def test_a_new_sign_in_leaves_out_the_old_pair_of_the_profile(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, DEV, OPS, ACME)
        _, rc, _, _, _ = configure_sso(fake, profile='dev')
        assert rc == 0
        assert bootstraps(fake)[0]['provider']['allowed_roles'] == [
            {'account_id': '333333333333', 'role_name': 'Ops'}
        ]

    @pytest.mark.fake_only
    def test_a_new_pick_leaves_out_the_old_pair_of_the_profile(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, DEV, OPS, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        # dev no longer reads the credential, so its pair isn't in use.
        write_config(
            aws_dir,
            DEV,
            OPS,
            'credential_daemon = sso.acme\n',
            ACME,
            'credential_storage = daemon\n',
        )
        # The pick isn't served yet, and the fake refuses the approval.
        with pytest.raises(ConfigurationError, match='No profile was changed'):
            configure_sso(fake, profile='dev')
        assert bootstraps(fake)[1]['provider']['allowed_roles'] == [
            {'account_id': '333333333333', 'role_name': 'Ops'},
            {'account_id': '555555555555', 'role_name': 'ReadOnly'},
        ]

    @pytest.mark.fake_only
    def test_a_profile_reading_the_credential_loses_its_old_pair(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, DEV, OPS, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        with pytest.raises(ConfigurationError, match='No profile was changed'):
            configure_sso(fake, profile='dev')
        assert bootstraps(fake)[1]['provider']['allowed_roles'] == [
            {'account_id': '333333333333', 'role_name': 'Ops'},
            {'account_id': '555555555555', 'role_name': 'ReadOnly'},
        ]


OPS = '''
    [profile ops]
    sso_session = acme
    sso_account_id = 333333333333
    sso_role_name = Ops
'''


class TestQuotedProfileHeader:
    @pytest.mark.parametrize(
        'existing',
        [
            'region = us-east-2\n',
            'sso_session = acme\nsso_account_id = 111111111111\n'
            'sso_role_name = Dev\n',
        ],
        ids=['no sso keys', 'on the session'],
    )
    def test_the_profile_gets_the_daemon_setting(
        self, fake, aws_dir, browser, existing
    ):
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
    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    def test_a_session_named_with_a_bracket_signs_in_with_files(
        self, fake, aws_dir, browser
    ):
        # [sso-session a]b] can't be updated in place, so it signs in with files.
        ask, rc, _, _, sso_login = configure_sso(
            fake, answers={'SSO session name': 'a]b'}
        )
        assert rc == 0
        ask.assert_not_called()
        sso_login.assert_called_once()
        assert bootstraps(fake) == []

    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    @pytest.mark.parametrize(
        'profile, signs_in',
        [
            pytest.param('admin', False, id='--profile'),
            pytest.param(None, True, id='typed'),
        ],
    )
    def test_a_profile_with_a_daemon_setting_is_refused(
        self, fake, aws_dir, browser, profile, signs_in
    ):
        # With files as before, nothing asks about admin's login.admin.
        write_config(aws_dir, ADMIN_ON_LOGIN)
        before = read_config(aws_dir)
        file_login = mock.Mock(return_value={'accessToken': 'token'})
        with pytest.raises(ConfigurationError) as e:
            configure_sso(
                fake,
                answers={'SSO session name': 'a]b'},
                profile=profile,
                sso_login=file_login,
            )
        assert str(e.value) == ADMIN_DAEMON_SETTING_REFUSAL
        assert file_login.called is signs_in
        assert read_config(aws_dir) == before

    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    @pytest.mark.parametrize('role_less', ['', 'sso_session = other\n'])
    def test_a_listed_non_sso_credential_would_fail(
        self, fake, aws_dir, browser, role_less
    ):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(aws_dir, ADMIN_ON_LOGIN, role_less, ACME)
        with pytest.raises(ConfigurationError) as e:
            configure_sso(
                fake, answers={'SSO session name': 'a]b'}, profile='admin'
            )
        assert str(e.value) == ADMIN_DAEMON_SETTING_FAILS_REFUSAL

    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    def test_the_refusal_names_the_credentials_file(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, '[profile admin]\nregion = us-east-1\n')
        (aws_dir / 'credentials').write_text(
            '[admin]\ncredential_daemon = login.admin\n'
        )
        with pytest.raises(ConfigurationError) as e:
            configure_sso(
                fake, answers={'SSO session name': 'a]b'}, profile='admin'
            )
        path = os.environ['AWS_SHARED_CREDENTIALS_FILE']
        assert str(e.value) == ADMIN_DAEMON_SETTING_REFUSAL.replace(
            '(login.admin)',
            f'(login.admin, set by credential_daemon in {path} [admin])',
        )

    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    @pytest.mark.parametrize('value', ['a b', ''])
    def test_an_invalid_daemon_setting_gets_the_botocore_error(
        self, fake, aws_dir, browser, value
    ):
        write_config(
            aws_dir, f'[profile admin]\ncredential_daemon = {value}\n'
        )
        before = read_config(aws_dir)
        file_login = mock.Mock(return_value={'accessToken': 'token'})
        with pytest.raises(ConfigurationError, match='is not valid'):
            configure_sso(
                fake,
                answers={'SSO session name': 'a]b'},
                profile='admin',
                sso_login=file_login,
            )
        file_login.assert_not_called()
        assert read_config(aws_dir) == before

    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    @pytest.mark.parametrize('role_less', ['', 'sso_session = other\n'])
    def test_a_daemon_setting_next_to_role_arn_gets_the_botocore_error(
        self, fake, aws_dir, browser, role_less
    ):
        # Tools skip a role-less SSO profile's checks, but not with the pair.
        write_config(
            aws_dir,
            ADMIN_ON_LOGIN,
            role_less,
            'role_arn = arn:aws:iam::111122223333:role/R\n',
        )
        before = read_config(aws_dir)
        file_login = mock.Mock(return_value={'accessToken': 'token'})
        with pytest.raises(ConfigurationError, match='both credential_daemon'):
            configure_sso(
                fake,
                answers={'SSO session name': 'a]b'},
                profile='admin',
                sso_login=file_login,
            )
        file_login.assert_not_called()
        assert read_config(aws_dir) == before

    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    def test_a_role_less_profile_is_refused_too(self, fake, aws_dir, browser):
        # Tools skip credential_daemon now, but not once the pair is written.
        write_config(aws_dir, ADMIN_ON_LOGIN, 'sso_session = other\n', ACME)
        with pytest.raises(ConfigurationError) as e:
            configure_sso(
                fake, answers={'SSO session name': 'a]b'}, profile='admin'
            )
        assert str(e.value) == ADMIN_DAEMON_SETTING_REFUSAL.replace(
            'gets its credentials from the credential daemon (login.admin)',
            'would get its credentials from the credential daemon '
            "(login.admin) once this sign-in's account and role are added",
        )

    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    def test_a_profile_without_a_daemon_setting_is_written(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, '[profile admin]\nregion = us-east-1\n')
        _, rc, _, _, _ = configure_sso(
            fake, answers={'SSO session name': 'a]b'}, profile='admin'
        )
        assert rc == 0
        assert 'sso_account_id = 111111111111' in read_config(aws_dir)

    @skip_if_header_ends_at_first_bracket
    def test_a_new_profile_named_with_a_bracket_gets_the_daemon_setting(
        self, fake, aws_dir, browser
    ):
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
            "Signed out of credential 'login.admin', which profile 'admin' "
            'used before.\n'
            'To use this profile, specify the profile name using --profile, '
            'as shown:\n\naws sts get-caller-identity --profile admin\n'
        )

    @pytest.mark.fake_only
    def test_a_no_removes_the_daemon_setting_and_keeps_the_old_credential(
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
REMOVE_ADMIN_DAEMON_SETTING_QUESTION = (
    "\nProfile 'admin' gets its credentials from the credential daemon "
    "(login.admin). Remove credential_daemon so 'admin' uses this SSO "
    'sign-in? (y/n): '
)
KEPT_ADMIN_DAEMON_SETTING_REFUSAL = (
    "Profile 'admin' still gets its credentials from the credential daemon "
    "(login.admin), so aws configure sso didn't add this SSO sign-in to it. "
    'No profile was changed. To use the SSO sign-in, run this command again '
    'and choose to remove credential_daemon, or use another profile name.'
)
ADMIN_DAEMON_SETTING_REFUSAL = (
    "Profile 'admin' gets its credentials from the credential daemon "
    "(login.admin), so aws configure sso didn't add this SSO sign-in to it. "
    "No profile was changed. To use the SSO sign-in, remove credential_daemon "
    "from profile 'admin' and run this command again, or use another profile "
    'name.'
)
# login.admin isn't an SSO session, so the pair would make admin fail.
KEPT_ADMIN_DAEMON_SETTING_FAILS_REFUSAL = (
    "Profile 'admin' would fail with this SSO sign-in, because its credential "
    "in the credential daemon (login.admin) isn't an SSO session, so aws "
    "configure sso didn't add this SSO sign-in to it. No profile was changed. "
    'To use the SSO sign-in, run this command again and choose to remove '
    'credential_daemon, or use another profile name.'
)
ADMIN_DAEMON_SETTING_FAILS_REFUSAL = (
    "Profile 'admin' would fail with this SSO sign-in, because its credential "
    "in the credential daemon (login.admin) isn't an SSO session, so aws "
    "configure sso didn't add this SSO sign-in to it. No profile was changed. "
    "To use the SSO sign-in, remove credential_daemon from profile 'admin' "
    'and run this command again, or use another profile name.'
)
REMOVED_ADMIN_DAEMON_SETTING = (
    "Removed credential_daemon from profile 'admin'; it now uses the SSO "
    'sign-in.\n'
)
PORT_80_NOTE = (
    "Note: The credential daemon can't listen on port 80, so this sign-in "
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
    def run(self, fake, capsys, answer, how, profile):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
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
        ask.assert_called_once_with(REMOVE_ADMIN_DAEMON_SETTING_QUESTION)
        assert asked_before == 1
        assert profile_write(writer)[0]['credential_daemon'] is None
        assert 'credential_daemon' not in read_config(aws_dir)
        assert fake.credential('login.admin').status == ACTIVE
        assert capsys.readouterr().out.count(REMOVED_ADMIN_DAEMON_SETTING) == 1

    @pytest.mark.parametrize('how', ['stopped', 'port'])
    def test_with_profile_a_no_is_refused_before_the_browser(
        self, fake, aws_dir, browser, how
    ):
        # The SSO pair next to login.admin would make admin fail.
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(aws_dir, ADMIN_ON_LOGIN, ACME)
        before = read_config(aws_dir)
        args = ('--redirect-port', '80') if how == 'port' else ()
        client = stopped_client() if how == 'stopped' else None
        ask = mock.Mock(return_value=False)
        file_login = mock.Mock(return_value={'accessToken': 'token'})
        with pytest.raises(ConfigurationError) as e:
            configure_sso(
                fake,
                ask=ask,
                profile='admin',
                args=args,
                client=client,
                sso_login=file_login,
            )
        # A stopped daemon can't list, so the kind is unknown.
        refusal = {
            'stopped': KEPT_ADMIN_DAEMON_SETTING_REFUSAL,
            'port': KEPT_ADMIN_DAEMON_SETTING_FAILS_REFUSAL,
        }[how]
        assert str(e.value) == refusal
        ask.assert_called_once_with(REMOVE_ADMIN_DAEMON_SETTING_QUESTION)
        file_login.assert_not_called()
        assert read_config(aws_dir) == before
        assert fake.credential('login.admin').status == ACTIVE

    @pytest.mark.fake_only
    def test_a_no_for_a_role_less_profile_says_it_would_use_the_daemon(
        self, fake, aws_dir, browser
    ):
        # Tools skip credential_daemon now, but not once the pair is written.
        fake.seed('sso.other', kind=KIND_SSO)
        write_config(
            aws_dir,
            '[profile admin]\ncredential_daemon = sso.other\n',
            'sso_session = acme\n',
            ACME,
        )
        ask = mock.Mock(return_value=False)
        with pytest.raises(ConfigurationError) as e:
            configure_sso(
                fake,
                ask=ask,
                profile='admin',
                args=('--redirect-port', '80'),
                sso_login=mock.Mock(return_value={'accessToken': 'token'}),
            )
        ask.assert_called_once_with(
            REMOVE_ADMIN_DAEMON_SETTING_QUESTION.replace(
                'login.admin', 'sso.other'
            )
        )
        assert str(e.value) == KEPT_ADMIN_DAEMON_SETTING_REFUSAL.replace(
            'still gets its credentials from the credential daemon '
            '(login.admin)',
            'would get its credentials from the credential daemon '
            "(sso.other) once this sign-in's account and role are added",
        )

    @pytest.mark.parametrize('profile', ['admin', None])
    def test_the_credentials_file_is_refused_without_asking(
        self, fake, aws_dir, browser, profile
    ):
        # A yes can't remove a setting in the credentials file, and a no
        # stops too. None: the profile is named after the sign-in.
        write_config(aws_dir, '[profile admin]\nregion = us-east-1\n', ACME)
        (aws_dir / 'credentials').write_text(
            '[admin]\ncredential_daemon = login.admin\n'
        )
        before = read_config(aws_dir)
        ask = mock.Mock(return_value=True)
        file_login = mock.Mock(return_value={'accessToken': 'token'})
        with pytest.raises(ConfigurationError) as e:
            configure_sso(
                fake,
                ask=ask,
                profile=profile,
                client=stopped_client(),
                sso_login=file_login,
            )
        path = os.environ['AWS_SHARED_CREDENTIALS_FILE']
        assert str(e.value) == ADMIN_DAEMON_SETTING_REFUSAL.replace(
            '(login.admin)',
            f'(login.admin, set by credential_daemon in {path} [admin])',
        )
        ask.assert_not_called()
        if profile is not None:
            file_login.assert_not_called()
        assert read_config(aws_dir) == before

    @pytest.mark.parametrize(
        'how',
        ['no terminal', 'saved file', 'variable', 'answer no', 'answer yes'],
    )
    def test_the_credentials_file_is_refused_on_every_path(
        self, fake, aws_dir, browser, how
    ):
        saved = 'credential_storage = file\n' if how == 'saved file' else ''
        write_config(
            aws_dir, '[profile admin]\nregion = us-east-1\n', ACME, saved
        )
        (aws_dir / 'credentials').write_text(
            '[admin]\ncredential_daemon = login.admin\n'
        )
        before = read_config(aws_dir)
        ask = mock.Mock(return_value=how != 'answer no')
        file_login = mock.Mock(return_value={'accessToken': 'token'})
        with pytest.raises(ConfigurationError) as e:
            configure_sso(
                fake,
                ask=ask,
                profile='admin',
                tty=how != 'no terminal',
                environ=(
                    {'AWS_CREDENTIAL_STORAGE': 'file'}
                    if how == 'variable'
                    else None
                ),
                sso_login=file_login,
            )
        path = os.environ['AWS_SHARED_CREDENTIALS_FILE']
        assert str(e.value) == ADMIN_DAEMON_SETTING_REFUSAL.replace(
            '(login.admin)',
            f'(login.admin, set by credential_daemon in {path} [admin])',
        )
        ask.assert_not_called()
        file_login.assert_not_called()
        browser.assert_not_called()
        assert fake.credential('sso.acme') is None
        assert read_config(aws_dir) == before

    def test_a_typed_profile_is_asked_once_it_is_named(
        self, fake, aws_dir, browser, capsys
    ):
        write_config(aws_dir, ADMIN_ON_LOGIN, ACME)
        ask, rc, _, _, asked_before = self.run(
            fake, capsys, True, 'stopped', None
        )
        assert rc == 0
        assert asked_before == 0
        ask.assert_called_once_with(REMOVE_ADMIN_DAEMON_SETTING_QUESTION)
        assert 'credential_daemon' not in read_config(aws_dir)

    def test_a_no_for_a_typed_profile_writes_nothing(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, ADMIN_ON_LOGIN, ACME)
        before = read_config(aws_dir)
        ask = mock.Mock(return_value=False)
        file_login = mock.Mock(return_value={'accessToken': 'token'})
        with pytest.raises(ConfigurationError) as e:
            configure_sso(
                fake, ask=ask, client=stopped_client(), sso_login=file_login
            )
        assert str(e.value) == KEPT_ADMIN_DAEMON_SETTING_REFUSAL
        ask.assert_called_once_with(REMOVE_ADMIN_DAEMON_SETTING_QUESTION)
        file_login.assert_called_once()
        assert read_config(aws_dir) == before

    def test_with_profile_on_another_session_is_asked_before_the_browser(
        self, fake, aws_dir, browser, capsys
    ):
        # admin has no account or role yet, but acme's sign-in would replace login.admin.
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
        ask.assert_called_once_with(REMOVE_ADMIN_DAEMON_SETTING_QUESTION)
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
        assert order == [PORT_80_NOTE, REMOVE_ADMIN_DAEMON_SETTING_QUESTION]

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
        assert REMOVED_ADMIN_DAEMON_SETTING in capsys.readouterr().out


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
    def write(self, fake, aws_dir, case, saved=''):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        if case == 'scopes':
            write_config(
                aws_dir, ADMIN_ON_LOGIN, ACME, CONFIGURE_SCOPES, saved
            )
        else:
            write_config(aws_dir, ADMIN_ON_LOGIN, CONFIGURE_CI, ACME, saved)

    def run(self, fake, capsys, answer, profile, **kwargs):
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
        assert before == asked_before
        ask.assert_called_once_with(REMOVE_ADMIN_DAEMON_SETTING_QUESTION)
        assert profile_write(writer)[0]['credential_daemon'] is None
        assert 'credential_daemon' not in read_config(aws_dir)
        assert fake.credential('login.admin').status == ACTIVE
        captured = capsys.readouterr()
        assert captured.out.count(REMOVED_ADMIN_DAEMON_SETTING) == 1
        assert 'warning:' not in captured.err

    @pytest.mark.fake_only
    @pytest.mark.parametrize('case', list(FORCED_FILES_NOTES))
    @pytest.mark.parametrize(
        'profile, signs_in',
        [
            pytest.param('admin', False, id='--profile'),
            pytest.param(None, True, id='typed'),
        ],
    )
    def test_a_no_is_refused(
        self, fake, aws_dir, browser, case, profile, signs_in
    ):
        self.write(fake, aws_dir, case)
        before = read_config(aws_dir)
        ask = mock.Mock(return_value=False)
        file_login = mock.Mock(return_value={'accessToken': 'token'})
        with pytest.raises(ConfigurationError) as e:
            configure_sso(fake, ask=ask, profile=profile, sso_login=file_login)
        assert str(e.value) == KEPT_ADMIN_DAEMON_SETTING_FAILS_REFUSAL
        ask.assert_called_once_with(REMOVE_ADMIN_DAEMON_SETTING_QUESTION)
        assert file_login.called is signs_in
        assert read_config(aws_dir) == before
        assert fake.credential('login.admin').status == ACTIVE
        assert [m for m, _ in fake.calls if m == 'credential/logout'] == []

    @pytest.mark.parametrize('case', list(FORCED_FILES_NOTES))
    @pytest.mark.parametrize('profile', ['admin', None])
    # With stdout redirected, the question is asked on stderr, so the note
    # goes there too.
    @pytest.mark.parametrize('stdout_tty', [True, False])
    def test_the_files_note_comes_before_the_question(
        self, fake, aws_dir, browser, capsys, case, profile, stdout_tty
    ):
        self.write(fake, aws_dir, case)
        order = []

        def ask(prompt):
            out, err = capsys.readouterr()
            order.extend([out if stdout_tty else err, prompt])
            assert 'with files' not in (err if stdout_tty else out)
            return True

        with mock.patch(f'{ASK_MODULE}.is_a_tty', return_value=stdout_tty):
            _, rc, _, _, _ = configure_sso(
                fake, ask=mock.Mock(side_effect=ask), profile=profile
            )
        assert rc == 0
        note = FORCED_FILES_NOTES[case]
        if profile is not None:
            note = note.replace('Signed in with files', 'Signs in with files')
            assert note.startswith('Signs in with files: ')
        assert order[-2].endswith(note)
        assert order[-1] == REMOVE_ADMIN_DAEMON_SETTING_QUESTION
        out = capsys.readouterr().out
        assert 'with files' not in out
        assert REMOVED_ADMIN_DAEMON_SETTING in out

    @pytest.mark.parametrize('case', list(FORCED_FILES_NOTES))
    def test_no_terminal_removes_it_without_asking(
        self, fake, aws_dir, browser, capsys, case
    ):
        self.write(fake, aws_dir, case)
        ask, rc, _, _ = self.run(fake, capsys, None, 'admin', tty=False)
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert capsys.readouterr().out.count(REMOVED_ADMIN_DAEMON_SETTING) == 1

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
        assert capsys.readouterr().out.count(REMOVED_ADMIN_DAEMON_SETTING) == 1


class TestForcedFilesReplaceEdges:
    def test_a_profile_that_stops_reading_the_token_gets_no_note(
        self, fake, aws_dir, browser, capsys
    ):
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
        assert order[-1] == REMOVE_ADMIN_DAEMON_SETTING_QUESTION
        assert 'with files' not in order[-2]
        assert 'credential_daemon' not in read_config(aws_dir)

    def test_the_last_token_reader_given_a_role_changes_nothing_else(
        self, fake, aws_dir, browser, capsys
    ):
        # acme signs in with files, but nothing reads its token, so dev keeps its daemon.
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
        assert capsys.readouterr().out.count(REMOVED_ADMIN_DAEMON_SETTING) == 1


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
    @pytest.mark.fake_only
    def test_a_run_stopped_after_the_sign_in_signs_out_the_credential_it_made(
        self, fake, aws_dir, browser
    ):
        with pytest.raises(KeyboardInterrupt):
            configure_sso(
                fake, answers={'Default client Region': KeyboardInterrupt()}
            )
        # credsd asks for approval before any remove, so it only signs out.
        assert fake.credential('sso.acme').status == NO_SESSION
        assert removes(fake) == []
        assert read_config(aws_dir) == ''

    @pytest.mark.fake_only
    @pytest.mark.skipif(
        not hasattr(os, 'geteuid') or os.geteuid() == 0,
        reason='Needs a file its owner cannot write',
    )
    def test_a_read_only_config_only_signs_the_new_credential_out(
        self, fake, aws_dir, browser, capsys
    ):
        (aws_dir / 'config').chmod(0o444)
        _, rc, _, _, _ = configure_sso(fake)
        assert rc == 1
        assert fake.credential('sso.acme').status == NO_SESSION
        assert removes(fake) == []
        err = capsys.readouterr().err
        assert 'Nothing was written.' in err
        assert 'approv' not in err

    @pytest.mark.fake_only
    def test_a_failed_sign_out_of_a_stopped_run_says_so(
        self, fake, aws_dir, browser, capsys
    ):
        fake.fail_next('credential/logout', 'INTERNAL', 'Storage is locked')
        with pytest.raises(KeyboardInterrupt):
            configure_sso(
                fake, answers={'Default client Region': KeyboardInterrupt()}
            )
        assert fake.credential('sso.acme').status == ACTIVE
        assert (
            "The credential daemon still holds credential 'sso.acme', which "
            'no profile uses: Storage is locked (INTERNAL).\n'
        ) in capsys.readouterr().err

    def test_a_run_stopped_during_the_writes_signs_out_the_credential(
        self, fake, aws_dir, browser
    ):
        def update_config(self, new_values, config_filename):
            raise KeyboardInterrupt()

        with mock.patch.object(SpyWriter, 'update_config', update_config):
            with pytest.raises(KeyboardInterrupt):
                configure_sso(fake)
        assert fake.credential('sso.acme').status == NO_SESSION

    @pytest.mark.fake_only
    def test_an_error_after_the_writes_signs_out_the_credential(
        self, fake, aws_dir, browser
    ):
        # The guard only signs out, so the written profile's next sign-in
        # fixes it.
        real = SSOStorageFlow.finish

        def finish(self, *args, **kwargs):
            real(self, *args, **kwargs)
            raise RuntimeError('Unexpected')

        with mock.patch.object(SSOStorageFlow, 'finish', finish):
            with pytest.raises(RuntimeError, match='Unexpected'):
                configure_sso(fake)
        assert '[profile admin]' in read_config(aws_dir)
        assert fake.credential('sso.acme').status == NO_SESSION
        assert removes(fake) == []

    def test_an_error_after_finish_keeps_the_credential(
        self, fake, aws_dir, browser
    ):
        with mock.patch.object(
            SSOStorageFlow, 'summary_lines', side_effect=RuntimeError('Late')
        ):
            with pytest.raises(RuntimeError, match='Late'):
                configure_sso(fake)
        assert '[profile admin]' in read_config(aws_dir)
        assert fake.credential('sso.acme').status == ACTIVE

    @pytest.mark.fake_only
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

    @pytest.mark.fake_only
    def test_a_shadowed_profile_is_refused_before_the_browser(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, ACME, 'credential_storage = daemon\n')
        (aws_dir / 'credentials').write_text(
            '[admin]\ncredential_daemon = login.admin\n'
        )
        with pytest.raises(ConfigurationError) as e:
            configure_sso(fake, profile='admin')
        assert str(e.value).startswith(
            "Profile 'admin' gets its credentials from the credential daemon "
            '(login.admin, set by credential_daemon in '
        )
        assert bootstraps(fake) == []
        browser.assert_not_called()

    @pytest.mark.fake_only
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

    def test_a_failed_write_names_the_commands_own_writes(
        self, fake, aws_dir, browser, capsys
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        with fail_write('profile dev'):
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 1
        captured = capsys.readouterr()
        assert (
            "Written so far: profile 'admin', sso-session 'acme'. Fix the "
            'problem and run aws configure sso again.'
        ) in captured.err
        assert '--profile' not in captured.out

    def test_a_failed_write_doesnt_count_an_own_profile_that_cant_use_it(
        self, fake, aws_dir, browser, capsys
    ):
        write_config(
            aws_dir,
            '[profile admin]\nrole_arn = arn:aws:iam::222222222222:role/A\n'
            'source_profile = dev\n',
            DEV,
            ACME,
            'credential_storage = daemon\n',
        )
        with fail_write('profile dev'):
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 1
        assert fake.credential('sso.acme').status == 'no_session'
        assert 'The new session was signed out' in capsys.readouterr().err

    @pytest.mark.fake_only
    def test_a_failed_profile_write_signs_out_the_credential_it_made(
        self, fake, aws_dir, browser, capsys
    ):
        with fail_write('profile admin'):
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 1
        assert fake.credential('sso.acme').status == NO_SESSION
        assert removes(fake) == []
        captured = capsys.readouterr()
        assert (
            "Signed in, but the config file wasn't updated: [Errno 28] No "
            'space left on device. Nothing was written. Fix the problem and '
            'run aws configure sso again. The new session was signed out of '
            'the credential daemon.\n'
        ) in captured.err
        assert DAEMON_LINE not in captured.out
        assert '--profile admin' not in captured.out

    @pytest.mark.fake_only
    def test_a_failed_session_write_keeps_the_credential_the_profile_names(
        self, fake, aws_dir, browser, capsys
    ):
        # As aws sso login: a written profile names it, so it stays.
        with fail_write('sso-session acme'):
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 1
        assert 'credential_daemon = sso.acme' in read_config(aws_dir)
        assert fake.credential('sso.acme').status == ACTIVE
        assert ('credential/logout', {'credential': 'sso.acme'}) not in (
            fake.calls
        )
        captured = capsys.readouterr()
        assert (
            "Written so far: profile 'admin'. Fix the problem and run aws "
            'configure sso again.\n'
        ) in captured.err
        assert '--profile admin' not in captured.out

    @pytest.mark.fake_only
    def test_a_failed_own_write_keeps_a_credential_that_was_there(
        self, fake, aws_dir, browser, capsys
    ):
        fake.roles.append(DEV_ROLE)
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        capsys.readouterr()
        with fail_write('profile admin'):
            _, rc, _, _, _ = configure_sso(
                fake, selector=pick('111111111111', 'Dev')
            )
        assert rc == 1
        assert fake.credential('sso.acme') is not None
        captured = capsys.readouterr()
        assert (
            'Nothing was written. Fix the problem and run aws configure sso '
            'again.\n'
        ) in captured.err
        assert DAEMON_LINE in captured.out
        assert '--profile admin' not in captured.out

    @pytest.mark.fake_only
    def test_a_failed_sign_out_after_a_failed_write_says_so(
        self, fake, aws_dir, browser, capsys
    ):
        fake.fail_next('credential/logout', 'INTERNAL', 'Storage is locked')
        with fail_write('profile admin'):
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 1
        assert fake.credential('sso.acme').status == ACTIVE
        assert removes(fake) == []
        assert (
            " The new session is still in the credential daemon as "
            "'sso.acme', because it couldn't be signed out: Storage is "
            'locked (INTERNAL).\n'
        ) in capsys.readouterr().err

    def test_a_failed_write_with_files_fails_as_upstream(
        self, fake, aws_dir, browser, sock_dir
    ):
        client = CredentialDaemonClient(
            socket_path=str(sock_dir / 'none.sock'),
            timeout=SCRIPTED_CALL_TIMEOUT,
        )
        with fail_write('profile admin'):
            with pytest.raises(OSError):
                configure_sso(fake, client=client, tty=False)

    def test_files_write_the_profile_under_upstreams_header(
        self, fake, aws_dir, browser, sock_dir
    ):
        write_config(aws_dir, '[profile default]\nregion = us-east-1\n')
        client = CredentialDaemonClient(
            socket_path=str(sock_dir / 'none.sock'),
            timeout=SCRIPTED_CALL_TIMEOUT,
        )
        _, rc, writer, _, _ = configure_sso(
            fake, profile='default', client=client, tty=False
        )
        assert rc == 0
        assert [w['__section__'] for w in writer.writes] == [
            'default',
            'sso-session acme',
        ]

    def test_files_report_a_failed_write_after_their_own(
        self, fake, aws_dir, browser, capsys
    ):
        # Only the command's own writes fail as upstream's do.
        write_config(aws_dir, DEV_IN_DAEMON, ACME)
        with fail_write('profile dev'):
            _, rc, _, _, _ = configure_sso(
                fake, environ={'AWS_CREDENTIAL_STORAGE': 'file'}
            )
        assert rc == 1
        assert (
            "Written so far: profile 'admin', sso-session 'acme'. Fix the "
            'problem and run aws configure sso again.'
        ) in capsys.readouterr().err

    @pytest.mark.fake_only
    def test_a_failed_profile_write_keeps_the_replaced_credential(
        self, fake, aws_dir, browser, capsys
    ):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(
            aws_dir, ADMIN_ON_LOGIN, ACME, 'credential_storage = daemon\n'
        )
        with fail_write('profile admin'):
            _, rc, _, _, _ = configure_sso(fake, profile='admin')
        assert rc == 1
        assert 'credential_daemon = login.admin' in read_config(aws_dir)
        assert fake.credential('login.admin').status == ACTIVE
        assert fake.credential('sso.acme').status == NO_SESSION
        assert removes(fake) == []
        err = capsys.readouterr().err
        # The profile's own write goes last, as in aws sso login.
        assert (
            "Written so far: sso-session 'acme'. Fix the problem and run "
            'aws configure sso again.'
        ) in err
        assert 'no profile uses it' not in err

    @pytest.mark.fake_only
    def test_a_failed_session_write_keeps_the_replaced_credential(
        self, fake, aws_dir, browser, capsys
    ):
        fake.seed('login.admin', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(
            aws_dir, ADMIN_ON_LOGIN, ACME, 'credential_storage = daemon\n'
        )
        with fail_write('sso-session acme'):
            _, rc, _, _, _ = configure_sso(fake, profile='admin')
        assert rc == 1
        assert 'credential_daemon = login.admin' in read_config(aws_dir)
        assert fake.credential('login.admin').status == ACTIVE
        assert ('credential/logout', {'credential': 'login.admin'}) not in (
            fake.calls
        )
        assert fake.credential('sso.acme').status == NO_SESSION
        assert removes(fake) == []
        err = capsys.readouterr().err
        assert (
            'Nothing was written. Fix the problem and run aws configure sso '
            'again.'
        ) in err
        assert 'no profile uses it' not in err

    @pytest.mark.fake_only
    @pytest.mark.parametrize('reason, message', FLOW_FAILURES)
    def test_flow_failures_name_the_device_code_flag(
        self, fake, aws_dir, browser, reason, message
    ):
        fake.fail_auth_code_sign_in(reason)
        with pytest.raises(CredentialDaemonError) as e:
            configure_sso(fake)
        assert printed(e.value) == (f'\naws: [ERROR]: {message}\n', 255)
        assert e.value.data['reason'] == reason
        assert len(bootstraps(fake)) == 1
        assert read_config(aws_dir) == ''

    @pytest.mark.fake_only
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

    @pytest.mark.fake_only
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

    @pytest.mark.fake_only
    def test_an_existing_vanity_session_sends_the_portal_url(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, VANITY_SESSION)
        with mock.patch(RESOLVE, return_value=PORTAL):
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 0
        provider = bootstraps(fake)[0]['provider']
        assert provider['start_url'] == (
            'https://d-1234567890.portal.us-west-2.app.aws'
        )
        assert provider['sso_region'] == 'us-west-2'
        assert bootstraps(fake)[0]['credential'] == 'sso.acme'

    @pytest.mark.fake_only
    def test_a_failed_vanity_resolution_fails_before_the_sign_in(
        self, fake, aws_dir, browser
    ):
        # As aws sso login does: sending the vanity URL would ask to
        # approve a start URL the daemon can't follow.
        write_config(aws_dir, VANITY_SESSION)
        with mock.patch(
            RESOLVE,
            side_effect=ConfigurationError(
                'Failed to resolve start URL: certificate verify failed'
            ),
        ):
            with pytest.raises(ConfigurationError, match='certificate'):
                configure_sso(fake)
        assert bootstraps(fake) == []
        assert read_config(aws_dir) == textwrap.dedent(VANITY_SESSION)

    @pytest.mark.fake_only
    def test_a_served_pick_doesnt_resolve_the_vanity_url(
        self, fake, aws_dir, browser
    ):
        fake.roles.append(DEV_ROLE)
        write_config(
            aws_dir, VANITY_SESSION, DEV, 'credential_daemon = sso.acme\n'
        )
        with mock.patch(
            'awscli.customizations.sso.login.resolve_start_url',
            return_value=PORTAL,
        ):
            sso_login(fake)
        with mock.patch(
            RESOLVE, side_effect=ConfigurationError('Failed to resolve')
        ) as resolve:
            _, rc, _, _, _ = configure_sso(
                fake, selector=pick('111111111111', 'Dev')
            )
        assert rc == 0
        resolve.assert_not_called()
        assert len(bootstraps(fake)) == 1

    def test_the_ca_bundle_reaches_the_vanity_resolution(
        self, fake, aws_dir, browser
    ):
        write_config(
            aws_dir, '[default]\nca_bundle = /certs/ca.pem\n', VANITY_SESSION
        )
        with mock.patch(RESOLVE, return_value=PORTAL) as resolve:
            _, rc, _, _, _ = configure_sso(fake)
        assert rc == 0
        assert resolve.call_args.kwargs['verify'] == '/certs/ca.pem'


class TestListingFailures:
    @pytest.mark.fake_only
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

    @pytest.mark.fake_only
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

    @pytest.mark.fake_only
    def test_the_only_account_then_a_failed_role_listing(
        self, fake, aws_dir, browser, capsys
    ):
        fake.roles = [{'account_id': '555555555555', 'role_name': 'Admin'}]
        fake.fail_listing('roles', 'listing_unavailable')
        _, rc, _, _, _ = configure_sso(fake, answers={'SSO role name': 'Ops'})
        assert rc == 0
        out = capsys.readouterr().out
        # Named before the role is asked, and once.
        assert (
            'The only AWS account available to you is: 555555555555\n'
            'Using the account ID 555555555555\n'
            "IAM Identity Center couldn't list your roles: "
            'TooManyRequestsException: Rate exceeded. Enter the role name in '
            'account 555555555555.\n'
            'Using the role name "Ops"\n'
        ) in out
        assert out.count('The only AWS account') == 1
        config = read_config(aws_dir)
        assert 'sso_account_id = 555555555555' in config
        assert 'sso_role_name = Ops' in config

    @pytest.mark.fake_only
    def test_a_malformed_answer_isnt_sent(self, fake, aws_dir, browser):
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

    @pytest.mark.fake_only
    def test_a_refused_token_saves_nothing(self, fake, aws_dir, browser):
        fake.fail_listing('accounts', 'token_refused')
        with pytest.raises(CredentialDaemonError) as e:
            configure_sso(fake)
        assert e.value.code == 'REAUTH_REQUIRED'
        assert fake.credential('sso.acme') is None
        assert read_config(aws_dir) == ''

    @pytest.mark.fake_only
    def test_no_terminal_says_why_and_saves_nothing(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, ACME, 'credential_storage = daemon\n')
        before = read_config(aws_dir)
        fake.fail_listing('accounts', 'listing_refused')
        with pytest.raises(ConfigurationError) as e:
            configure_sso(fake, tty=False)
        assert "There's no terminal to enter the account ID in." in str(
            e.value
        )
        assert 'credential/bootstrap/respond' not in [m for m, _ in fake.calls]
        assert fake.credential('sso.acme') is None
        assert read_config(aws_dir) == before

    @pytest.mark.fake_only
    @pytest.mark.parametrize(
        'stdin,stdout,stderr,typed',
        [
            # aws configure sso > out.txt: typed, as upstream prompts.
            (True, False, True, True),
            (True, True, False, True),
            # aws configure sso &> out.txt: nobody sees the prompt.
            (True, False, False, False),
            # stdin not a terminal.
            (False, True, True, False),
        ],
    )
    def test_the_pair_is_typed_when_a_person_can_answer(
        self, fake, aws_dir, browser, stdin, stdout, stderr, typed
    ):
        # The same terminal check as the storage question.
        write_config(aws_dir, ACME, 'credential_storage = daemon\n')
        fake.fail_listing('accounts', 'listing_refused')
        answers = {'SSO account ID': '111111111111', 'SSO role name': 'Dev'}
        before = read_config(aws_dir)
        with (
            mock.patch(f'{ASK_MODULE}.is_stdin_a_tty', return_value=stdin),
            mock.patch(f'{ASK_MODULE}.is_a_tty', return_value=stdout),
            mock.patch(f'{ASK_MODULE}.is_stderr_a_tty', return_value=stderr),
        ):
            if not typed:
                with pytest.raises(ConfigurationError, match='no terminal'):
                    configure_sso(fake, tty=None, answers=answers)
                assert fake.credential('sso.acme') is None
                assert read_config(aws_dir) == before
                return
            _, rc, _, prompter, _ = configure_sso(
                fake, tty=None, answers=answers
            )
        assert rc == 0
        asked = [c.args[1] for c in prompter.get_value.call_args_list]
        assert 'SSO account ID' in asked


class TestExistingSessionListings:
    @pytest.mark.fake_only
    def test_an_ended_session_signs_in_first(
        self, fake, aws_dir, browser, capsys
    ):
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

    @pytest.mark.fake_only
    def test_an_ended_session_keeps_the_profiles_pair_until_the_pick(
        self, fake, aws_dir, browser
    ):
        fake.roles += [
            DEV_ROLE,
            {'account_id': '333333333333', 'role_name': 'Ops'},
        ]
        write_config(
            aws_dir,
            DEV_IN_DAEMON,
            OPS,
            'credential_daemon = sso.acme\n',
            ACME,
            'credential_storage = daemon\n',
        )
        sso_login(fake, args=('--profile', 'ops'))
        fake.expire('sso.acme')
        _, rc, _, _, _ = configure_sso(
            fake, profile='dev', selector=pick('111111111111', 'Dev')
        )
        assert rc == 0
        assert bootstraps(fake)[1]['provider']['allowed_roles'] == [
            {'account_id': '111111111111', 'role_name': 'Dev'},
            {'account_id': '333333333333', 'role_name': 'Ops'},
        ]
        assert len(bootstraps(fake)) == 2

    @pytest.mark.fake_only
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

    @pytest.mark.fake_only
    def test_a_daemon_stopped_before_the_listing_says_how_to_use_files(
        self, fake, aws_dir, browser
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        real = CredentialDaemonClient.list_accounts

        def list_accounts(client, name):
            fake.stop()
            return real(client, name)

        with mock.patch.object(
            CredentialDaemonClient, 'list_accounts', list_accounts
        ):
            with pytest.raises(ConfigurationError) as e:
                configure_sso(fake)
        assert str(e.value).endswith(
            'or to use files: aws configure set credential_storage file '
            '--sso-session acme'
        )

    @pytest.mark.fake_only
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

    @pytest.mark.fake_only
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
    @pytest.mark.fake_only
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
            "instead of in ~/.aws?\nOlder AWS SDKs can't use these "
            "profiles: they don't read the credential daemon. For a "
            f'workaround, see {URL} [Y/n] '
        )
        file_login.assert_not_called()
        assert bootstraps(fake)[0]['provider']['remote'] is True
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

    @pytest.mark.fake_only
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
