# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import os
import shutil
import socket
import tempfile
import textwrap
import time
from argparse import Namespace

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.credentials import sso_role_credentials_cache_key
from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
    CredentialDaemonProtocolError,
    CredentialDaemonReauthRequiredError,
)
from botocore.session import Session
from botocore.utils import sso_registration_cache_key, sso_token_cache_key

from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.names import (
    CLI_TAGS,
    SSO_TAG,
    tagged_credential_name,
)
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.lines import (
    OLDER_SDKS_URL as URL,
)
from awscli.customizations.credential_daemon.storage.presence import (
    unavailable_error,
)
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.customizations.sso.credential_daemon import SSOSignIn
from awscli.customizations.sso.login import LoginCommand
from awscli.customizations.sso.storage_flow import SSOStorageFlow
from tests import mock
from tests.functional.credential_daemon.advice_helpers import cli_session
from tests.functional.credential_daemon.sso_helpers import (
    FLOW_FAILURES,
    START_HINT_TEXT,
    printed,
)
from tests.utils.credential_daemon import (
    ACTIVE,
    KIND_IAM_USER,
    KIND_LOGIN,
    KIND_SSO,
    NO_SESSION,
    FakeCredentialDaemon,
)
from tests.utils.credential_daemon.real import (
    assert_no_approval_requests,
    real_target,
)
from tests.utils.credential_daemon.skips import (
    skip_if_header_ends_at_first_bracket,
)
from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT

GLOBALS = Namespace(
    region=None, endpoint_url=None, verify_ssl=None, connect_timeout=None
)
LOGIN = 'awscli.customizations.sso.login'
PRESENCE = 'awscli.customizations.credential_daemon.storage.presence'
SSO_DAEMON = 'awscli.customizations.sso.credential_daemon'
SSO_UTILS = 'awscli.customizations.sso.utils'
ASK_MODULE = 'awscli.customizations.credential_daemon.storage.ask'

ACME = '''
    [sso-session acme]
    sso_start_url = https://acme.awsapps.com/start
    sso_region = us-east-1
'''
DEV = '''
    [profile dev]
    sso_session = acme
    sso_account_id = 111111111111
    sso_role_name = Dev
'''
DEV_IN_DAEMON = '''
    [profile dev]
    sso_session = acme
    sso_account_id = 111111111111
    sso_role_name = Dev
    credential_daemon = sso.acme
'''
PROD = '''
    [profile prod]
    sso_session = acme
    sso_account_id = 222222222222
    sso_role_name = Admin
'''
ADMIN = '''
    [profile admin]
    sso_session = acme
    role_arn = arn:aws:iam::222222222222:role/Admin
    source_profile = dev
'''
ACME_PAIRS = [
    {'account_id': '111111111111', 'role_name': 'Dev'},
    {'account_id': '222222222222', 'role_name': 'Admin'},
]
QUESTION = (
    "Store sso-session 'acme' (profiles: 'dev', 'prod') in the credential "
    "daemon instead of in ~/.aws?\nOlder AWS SDKs can't use these "
    "profiles: they don't read the credential daemon. For a workaround, "
    f'see {URL} [Y/n] '
)
DAEMON_LINE = 'Credentials are stored in the credential daemon.\n'
PORT_80_NOTE = (
    "Note: The credential daemon can't listen on port 80, so this sign-in "
    'uses files. To store it in the credential daemon, use a port from 1024 '
    'to 65535.\n'
)


def write_config(aws_dir, *configs):
    (aws_dir / 'config').write_text(
        ''.join(textwrap.dedent(config) for config in configs)
    )


def read_config(aws_dir):
    return (aws_dir / 'config').read_text()


def bootstraps(fake):
    return [
        params
        for method, params in fake.calls
        if method == 'credential/bootstrap'
    ]


# Keep the SSO token and role credential caches off the real ~/.aws.
@pytest.fixture(autouse=True)
def caches(tmp_path):
    token_dir = tmp_path / 'cache-home' / '.aws' / 'sso' / 'cache'
    creds_dir = tmp_path / 'cache-home' / '.aws' / 'cli' / 'cache'
    token_dir.mkdir(parents=True)
    creds_dir.mkdir(parents=True)
    with (
        mock.patch(f'{SSO_UTILS}.SSO_TOKEN_DIR', str(token_dir)),
        mock.patch(f'{SSO_UTILS}.AWS_CREDS_CACHE_DIR', str(creds_dir)),
    ):
        yield token_dir, creds_dir


@pytest.fixture
def browser():
    with mock.patch(
        f'{SSO_DAEMON}.open_browser_with_original_ld_path'
    ) as open_:
        yield open_


@pytest.fixture
def file_login():
    with mock.patch(f'{LOGIN}.do_sso_login') as login:
        yield login


def sso_login(
    fake,
    args=('--profile', 'dev'),
    tty=True,
    answer=None,
    environ=None,
    client=None,
    ask=None,
):
    """Run aws sso login; return the question mock and exit code."""
    args = list(args)
    profile = None
    if '--profile' in args:
        i = args.index('--profile')
        profile = args[i + 1]
        del args[i : i + 2]
    session = Session(profile=profile)
    if client is None:
        client = CredentialDaemonClient(
            socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
        )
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
    flow = SSOStorageFlow(
        session,
        storage=storage,
        sign_in=SSOSignIn(session, client=client),
    )
    rc = LoginCommand(session, storage_flow=flow)(args, GLOBALS)
    return ask, rc


def seed_acme(fake, tags=None, status=None):
    extra = {} if status is None else {'status': status}
    fake.seed(
        'sso.acme', kind=KIND_SSO, principal=None, tags=tags, **extra
    ).provider = {
        'start_url': 'https://acme.awsapps.com/start',
        'sso_region': 'us-east-1',
        'account_id': '111111111111',
        'role_name': 'Dev',
        'allowed_roles': [ACME_PAIRS[0]],
    }


class TestFirstSignIn:
    @pytest.mark.fake_only
    def test_yes_stores_the_session_and_sets_every_daemon_setting(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, PROD, ACME)
        ask, rc = sso_login(fake, answer=True)
        assert rc == 0
        assert ask.call_args[0][0] == QUESTION
        assert ask.call_args[1] == {'default': True}
        assert read_config(aws_dir) == textwrap.dedent(
            '''
            [profile dev]
            sso_session = acme
            sso_account_id = 111111111111
            sso_role_name = Dev
            credential_daemon = sso.acme

            [profile prod]
            sso_session = acme
            sso_account_id = 222222222222
            sso_role_name = Admin
            credential_daemon = sso.acme

            [sso-session acme]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            credential_storage = daemon
            '''
        )
        file_login.assert_not_called()
        [params] = bootstraps(fake)
        assert params['credential'] == 'sso.acme'
        assert params['provider'] == {
            'type': 'aws_idc_sso',
            'start_url': 'https://acme.awsapps.com/start',
            'sso_region': 'us-east-1',
            'allowed_roles': ACME_PAIRS,
            'account_id': '111111111111',
            'role_name': 'Dev',
        }
        assert fake.credential('sso.acme').kind == KIND_SSO
        assert fake.credential('sso.acme').tags == {'created-by': 'aws-cli'}
        url = browser.call_args[0][0]
        assert url.startswith(
            'https://oidc.us-east-1.credential-daemon.invalid/authorize?'
        )
        out = capsys.readouterr().out
        assert out.endswith(
            'Successfully logged into Start URL: '
            'https://acme.awsapps.com/start\n'
            f'{DAEMON_LINE}'
            "Profile 'prod' now gets its credentials from the credential "
            'daemon.\n'
        )
        assert url in out

    @pytest.mark.fake_only
    def test_no_signs_in_with_files_and_saves_file(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, PROD, ACME)
        ask, rc = sso_login(fake, answer=False)
        assert rc == 0
        assert ask.called
        file_login.assert_called_once()
        assert bootstraps(fake) == []
        config = read_config(aws_dir)
        assert config.endswith(
            'sso_region = us-east-1\ncredential_storage = file\n'
        )
        assert 'credential_daemon' not in config
        out = capsys.readouterr().out
        assert (
            'Credentials are stored in ~/.aws, in plaintext.\n'
            "Saved credential_storage = file for sso-session 'acme'. "
            'To use the credential daemon from the next sign-in: '
            'aws configure set credential_storage daemon --sso-session '
            'acme\n'
        ) in out

    def test_no_terminal_uses_files_and_saves_nothing(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, PROD, ACME)
        before = read_config(aws_dir)
        ask, rc = sso_login(fake, tty=False)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert read_config(aws_dir) == before
        assert 'credential daemon' not in capsys.readouterr().out

    @pytest.mark.parametrize(
        'stdin,stdout,stderr,asks',
        [
            # aws sso login > out.txt and aws sso login 2> err.txt.
            (True, False, True, True),
            (True, True, False, True),
            # aws sso login &> login.log: nobody sees the question.
            (True, False, False, False),
            (False, True, True, False),
        ],
    )
    def test_asks_only_where_a_person_sees_the_question(
        self, fake, aws_dir, browser, file_login, stdin, stdout, stderr, asks
    ):
        write_config(aws_dir, DEV, PROD, ACME)
        before = read_config(aws_dir)
        with (
            mock.patch(f'{ASK_MODULE}.is_stdin_a_tty', return_value=stdin),
            mock.patch(f'{ASK_MODULE}.is_a_tty', return_value=stdout),
            mock.patch(f'{ASK_MODULE}.is_stderr_a_tty', return_value=stderr),
        ):
            ask, rc = sso_login(fake, tty=None, answer=True)
        assert rc == 0
        assert ask.called is asks
        if asks:
            assert 'credential_storage = daemon' in read_config(aws_dir)
            return
        file_login.assert_called_once()
        if not real_target():
            assert bootstraps(fake) == []
        assert read_config(aws_dir) == before

    def test_a_long_list_is_cut_short(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        profiles = ''.join(
            f'[profile p{i}]\nsso_session = acme\n'
            f'sso_account_id = 11111111111{i}\nsso_role_name = Dev\n'
            for i in range(5)
        )
        write_config(aws_dir, profiles, ACME)
        ask, _ = sso_login(fake, args=('--profile', 'p0'), answer=True)
        assert ask.call_args[0][0].startswith(
            "Store sso-session 'acme' (profiles: 'p0', 'p1', 'p2' and 2 "
            'more) in'
        )
        assert (
            "Profiles 'p1', 'p2', 'p3' and 1 more now get their credentials "
            'from the credential daemon.\n'
        ) in capsys.readouterr().out


class TestLaterSignIns:
    def test_a_saved_daemon_signs_in_without_asking(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, PROD, ACME, 'credential_storage = daemon\n')
        ask, rc = sso_login(fake)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_not_called()
        assert read_config(aws_dir).count('credential_daemon = sso.acme') == 2
        assert 'Saved' not in capsys.readouterr().out

    @pytest.mark.fake_only
    def test_signing_in_again_needs_no_approval_and_keeps_the_pair(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, PROD, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        capsys.readouterr()
        ask, rc = sso_login(fake, args=('--profile', 'prod'))
        assert rc == 0
        second = bootstraps(fake)[1]['provider']
        assert 'account_id' not in second
        assert second['allowed_roles'] == ACME_PAIRS
        assert_no_approval_requests(fake)
        out = capsys.readouterr().out
        assert DAEMON_LINE in out
        assert ' now get' not in out

    def test_a_group_already_in_the_daemon_signs_in_there(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir, DEV, 'credential_daemon = sso.acme\n', PROD, ACME
        )
        fake.seed('sso.acme', kind=KIND_SSO, principal=None).provider = {
            'start_url': 'https://acme.awsapps.com/start',
            'sso_region': 'us-east-1',
            'account_id': '111111111111',
            'role_name': 'Dev',
            'allowed_roles': ACME_PAIRS,
        }
        ask, rc = sso_login(fake, args=('--profile', 'prod'))
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_not_called()
        config = read_config(aws_dir)
        assert config.count('credential_daemon = sso.acme') == 2
        assert 'credential_storage' not in config
        out = capsys.readouterr().out
        assert DAEMON_LINE in out
        assert ' now get' not in out

    def test_another_tools_session_isnt_tagged(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        seed_acme(fake)
        _, rc = sso_login(fake)
        assert rc == 0
        assert len(bootstraps(fake)) == 1
        assert fake.credential('sso.acme').tags == {}

    def test_the_clis_own_session_keeps_its_tag(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        seed_acme(fake, tags=CLI_TAGS)
        _, rc = sso_login(fake)
        assert rc == 0
        assert 'credential/tag' in [method for method, _ in fake.calls]
        assert fake.credential('sso.acme').tags == CLI_TAGS

    def test_a_changed_pair_list_needs_approval_and_saves_nothing(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        sso_login(fake)
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            PROD,
            ACME,
            'credential_storage = daemon\n',
        )
        before = read_config(aws_dir)
        with pytest.raises(ConfigurationError) as e:
            sso_login(fake)
        assert 'sudo creds request approve' in str(e.value)
        assert str(e.value).endswith(
            "Once it's approved, run this command again. No profile was "
            'changed.'
        )
        assert read_config(aws_dir) == before


class TestDaemonDown:
    def test_a_saved_daemon_fails_and_names_the_files_command(
        self, aws_dir, file_login, tmp_path
    ):
        write_config(aws_dir, DEV, PROD, ACME, 'credential_storage = daemon\n')
        with FakeCredentialDaemon() as fake:
            client = CredentialDaemonClient(
                socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
            )
        with pytest.raises(ConfigurationError) as e:
            sso_login(fake, client=client)
        message = str(e.value)
        assert START_HINT_TEXT in message
        assert message.endswith(
            'Then try again, or to use files: aws configure set '
            'credential_storage file --sso-session acme'
        )
        file_login.assert_not_called()

    def stopped_client(self):
        with FakeCredentialDaemon() as fake:
            client = CredentialDaemonClient(
                socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
            )
        return fake, client

    def test_a_group_in_the_daemon_names_the_files_command(
        self, aws_dir, file_login
    ):
        write_config(aws_dir, DEV, 'credential_daemon = sso.acme\n', ACME)
        fake, client = self.stopped_client()
        with pytest.raises(ConfigurationError) as e:
            sso_login(fake, client=client)
        assert str(e.value).endswith(
            'or to use files: aws configure set credential_storage file '
            '--sso-session acme'
        )

    @pytest.mark.parametrize(
        'stops_at',
        [
            pytest.param('list_credentials', id='check'),
            pytest.param('bootstrap', id='sign-in'),
        ],
    )
    def test_stopping_after_the_ready_check_names_the_files_command(
        self, fake, aws_dir, browser, file_login, stops_at
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        stopped = CredentialDaemonNotRunningError(
            error_msg='The credential daemon stopped.'
        )
        with mock.patch.object(
            CredentialDaemonClient, stops_at, side_effect=stopped
        ):
            with pytest.raises(ConfigurationError) as e:
                sso_login(fake)
        assert str(e.value).endswith(
            'or to use files: aws configure set credential_storage file '
            '--sso-session acme'
        )

    def test_the_variable_names_no_files_command(self, aws_dir, file_login):
        write_config(aws_dir, DEV, ACME)
        fake, client = self.stopped_client()
        with pytest.raises(ConfigurationError) as e:
            sso_login(
                fake,
                client=client,
                environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            )
        assert str(e.value).endswith('Then try again.')

    @pytest.mark.fake_only
    def test_where_it_doesnt_run_the_session_is_named(
        self, fake, aws_dir, file_login
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        with mock.patch(
            'awscli.customizations.credential_daemon.command.'
            'credential_daemon_runs_here',
            return_value=False,
        ):
            with pytest.raises(ConfigurationError) as e:
                sso_login(fake)
        message = str(e.value)
        assert "sso-session 'acme'" in message
        assert message.endswith(
            'To use files for it: aws configure set credential_storage file '
            '--sso-session acme'
        )
        assert fake.calls == []
        file_login.assert_not_called()


class TestFlows:
    @pytest.fixture
    def config(self, aws_dir):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        return aws_dir

    def flow(self, fake):
        provider = bootstraps(fake)[-1]['provider']
        return {
            key: provider[key]
            for key in ('remote', 'callback_port')
            if key in provider
        }

    @pytest.mark.fake_only
    def test_authorization_code_by_default(
        self, fake, config, browser, file_login, capsys
    ):
        sso_login(fake)
        assert self.flow(fake) == {}
        browser.assert_called_once()
        assert "run this command again with the '--use-device-code'" in (
            capsys.readouterr().out
        )

    @pytest.mark.fake_only
    def test_no_browser_prints_the_url_only(
        self, fake, config, browser, file_login, capsys
    ):
        sso_login(fake, args=('--profile', 'dev', '--no-browser'))
        assert self.flow(fake) == {}
        browser.assert_not_called()
        out = capsys.readouterr().out
        assert 'Browser will not be automatically opened.' in out
        assert (
            'https://oidc.us-east-1.credential-daemon.invalid/authorize?'
            in out
        )

    def test_a_bare_device_url_gets_no_autofill_line(
        self, fake, config, browser, file_login, capsys
    ):
        sso_login(
            fake,
            args=('--profile', 'dev', '--use-device-code', '--no-browser'),
        )
        out = capsys.readouterr().out
        assert 'Then enter the code:' in out
        assert 'autofill' not in out

    def test_a_daemon_that_ignores_remote_is_refused(
        self, fake, config, browser, file_login
    ):
        with mock.patch(f'{SSO_DAEMON}.flow_fields', return_value={}):
            with pytest.raises(CredentialDaemonProtocolError) as e:
                sso_login(fake, args=('--profile', 'dev', '--use-device-code'))
        assert "doesn't support --use-device-code" in str(e.value)
        browser.assert_not_called()
        assert 'credential_daemon' not in read_config(config)

    @pytest.mark.fake_only
    def test_use_device_code_sends_remote(
        self, fake, config, browser, file_login, capsys
    ):
        sso_login(fake, args=('--profile', 'dev', '--use-device-code'))
        assert self.flow(fake) == {'remote': True}
        out = capsys.readouterr().out
        assert 'MOCK-CODE' in out
        browser.assert_called_once_with(
            'https://device.sso.us-east-1.credential-daemon.invalid/'
        )

    @pytest.mark.fake_only
    def test_redirect_port_sends_callback_port(
        self, fake, config, browser, file_login
    ):
        port = _free_port()
        sso_login(fake, args=('--profile', 'dev', '--redirect-port', port))
        assert self.flow(fake) == {'callback_port': int(port)}

    @pytest.mark.fake_only
    def test_device_code_with_a_redirect_port_sends_no_port(
        self, fake, config, browser, file_login
    ):
        sso_login(
            fake,
            args=(
                '--profile',
                'dev',
                '--use-device-code',
                '--redirect-port',
                '80',
            ),
        )
        assert self.flow(fake) == {'remote': True}

    @pytest.mark.fake_only
    def test_a_port_below_1024_is_refused_before_anything(
        self, fake, config, browser, file_login
    ):
        before = read_config(config)
        with pytest.raises(ParamValidationError) as e:
            sso_login(fake, args=('--profile', 'dev', '--redirect-port', '80'))
        assert '--redirect-port must be between 1024 and 65535' in str(e.value)
        assert fake.calls == []
        file_login.assert_not_called()
        assert read_config(config) == before

    @pytest.mark.fake_only
    def test_a_port_below_1024_isnt_asked_about(
        self, fake, aws_dir, file_login
    ):
        write_config(aws_dir, DEV, ACME)
        before = read_config(aws_dir)
        ask, rc = sso_login(
            fake, args=('--profile', 'dev', '--redirect-port', '80')
        )
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert read_config(aws_dir) == before
        assert fake.calls == []

    def test_a_port_below_1024_says_why_it_uses_files(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, ACME)
        seen = []
        file_login.side_effect = lambda *a, **k: seen.append(
            capsys.readouterr().err
        )
        _, rc = sso_login(
            fake, args=('--profile', 'dev', '--redirect-port', '80')
        )
        assert rc == 0
        assert seen == [PORT_80_NOTE]

    @pytest.mark.parametrize(
        'saved, environ',
        [
            pytest.param('credential_storage = file\n', {}, id='saved file'),
            pytest.param('', {'AWS_CREDENTIAL_STORAGE': 'file'}, id='env'),
        ],
    )
    def test_no_note_when_files_were_chosen(
        self, fake, aws_dir, file_login, capsys, saved, environ
    ):
        write_config(aws_dir, DEV, ACME, saved)
        _, rc = sso_login(
            fake,
            args=('--profile', 'dev', '--redirect-port', '80'),
            environ=environ,
        )
        assert rc == 0
        assert 'note:' not in capsys.readouterr().err

    def test_no_note_without_a_socket(self, aws_dir, file_login, capsys):
        write_config(aws_dir, DEV, ACME)
        with FakeCredentialDaemon() as fake:
            client = CredentialDaemonClient(
                socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
            )
        _, rc = sso_login(
            fake,
            args=('--profile', 'dev', '--redirect-port', '80'),
            client=client,
        )
        assert rc == 0
        file_login.assert_called_once()
        assert PORT_80_NOTE not in capsys.readouterr().err

    @pytest.mark.parametrize('hung', [False, True], ids=['stopped', 'hung'])
    def test_note_with_a_stopped_or_hung_credential_daemon(
        self, aws_dir, file_login, capsys, hung
    ):
        # The note checks the socket file, so no daemon call is made.
        write_config(aws_dir, DEV, ACME)
        folder = tempfile.mkdtemp(prefix='pn')
        path = os.path.join(folder, 'd.sock')
        server = socket.socket(socket.AF_UNIX)
        try:
            server.bind(path)
            if hung:
                server.listen(8)
            else:
                server.close()
            client = CredentialDaemonClient(
                socket_path=path, timeout=SCRIPTED_CALL_TIMEOUT
            )
            check = mock.patch(
                f'{PRESENCE}.unavailable_error', wraps=unavailable_error
            )
            with check as checked:
                start = time.monotonic()
                _, rc = sso_login(
                    None,
                    args=('--profile', 'dev', '--redirect-port', '80'),
                    client=client,
                )
                elapsed = time.monotonic() - start
        finally:
            server.close()
            shutil.rmtree(folder, ignore_errors=True)
        assert rc == 0
        file_login.assert_called_once()
        assert PORT_80_NOTE in capsys.readouterr().err
        checked.assert_not_called()
        # Well under the call timeout; a hung daemon would wait it out.
        assert elapsed < SCRIPTED_CALL_TIMEOUT / 2

    @pytest.mark.fake_only
    def test_no_note_without_a_terminal(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, ACME)
        _, rc = sso_login(
            fake, args=('--profile', 'dev', '--redirect-port', '80'), tty=False
        )
        assert rc == 0
        assert PORT_80_NOTE not in capsys.readouterr().err
        assert fake.calls == []

    def test_no_note_with_the_device_code(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, ACME)
        ask, rc = sso_login(
            fake,
            args=(
                '--profile',
                'dev',
                '--use-device-code',
                '--redirect-port',
                '80',
            ),
            answer=False,
        )
        assert rc == 0
        ask.assert_called_once()
        assert PORT_80_NOTE not in capsys.readouterr().err

    @pytest.mark.fake_only
    @pytest.mark.parametrize('reason, message', FLOW_FAILURES)
    def test_flow_failures_name_the_device_code_flag(
        self, fake, config, browser, file_login, reason, message
    ):
        before = read_config(config)
        fake.fail_auth_code_sign_in(reason)
        with pytest.raises(CredentialDaemonError) as e:
            sso_login(fake)
        assert printed(e.value) == (f'\naws: [ERROR]: {message}\n', 255)
        assert e.value.data['reason'] == reason
        assert len(bootstraps(fake)) == 1
        assert read_config(config) == before
        file_login.assert_not_called()

    @pytest.mark.fake_only
    def test_another_sign_in_failure_is_shown_as_it_came(
        self, fake, config, browser, file_login
    ):
        fake.fail_next('credential/bootstrap', 'INTERNAL', 'Storage is locked')
        with pytest.raises(CredentialDaemonError) as e:
            sso_login(fake)
        assert 'device code' not in str(e.value)
        assert printed(e.value) == (
            '\naws: [ERROR]: Storage is locked (INTERNAL)\n',
            255,
        )


class TestVanityStartUrl:
    @pytest.mark.fake_only
    def test_the_daemon_gets_the_resolved_url_and_region(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            DEV,
            '''
            [sso-session acme]
            sso_start_url = https://sso.acme.com
            sso_region = us-east-1
            credential_storage = daemon
            ''',
        )
        with mock.patch(
            f'{LOGIN}.resolve_start_url',
            return_value=(
                'https://d-1234567890.portal.us-west-2.app.aws',
                'us-west-2',
            ),
        ):
            sso_login(fake)
        provider = bootstraps(fake)[0]['provider']
        assert provider['start_url'] == (
            'https://d-1234567890.portal.us-west-2.app.aws'
        )
        assert provider['sso_region'] == 'us-west-2'
        config = read_config(aws_dir)
        assert 'credential_daemon = sso.acme' in config
        assert 'sso_start_url = https://sso.acme.com' in config
        assert 'sso_region = us-west-2' in config
        assert 'SSO region updated to us-west-2' in capsys.readouterr().out


class TestSessionTarget:
    def test_sso_session_lists_and_sets_every_daemon_setting(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, PROD, ACME)
        ask, rc = sso_login(fake, args=('--sso-session', 'acme'), answer=True)
        assert rc == 0
        assert ask.call_args[0][0] == QUESTION
        out = capsys.readouterr().out
        assert (
            "Profiles 'dev', 'prod' now get their credentials from the "
            'credential daemon.\n' in out
        )


class TestSessionProfiles:
    @pytest.mark.fake_only
    def test_a_role_arn_profile_follows_the_session_and_gets_no_daemon_setting(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, ADMIN, ACME)
        ask, rc = sso_login(fake, args=('--profile', 'admin'), answer=True)
        assert rc == 0
        assert ask.call_args[0][0].startswith(
            "Store sso-session 'acme' (profiles: 'dev') in"
        )
        config = read_config(aws_dir)
        assert config.count('credential_daemon') == 1
        assert 'source_profile = dev\n\n' in config
        provider = bootstraps(fake)[0]['provider']
        assert (provider['account_id'], provider['role_name']) == (
            '111111111111',
            'Dev',
        )
        assert "Profile 'dev' now gets its credentials from the" in (
            capsys.readouterr().out
        )

    @pytest.mark.fake_only
    def test_a_malformed_pair_gets_no_question_and_no_daemon_setting(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(aws_dir, DEV, PROD.replace('222222222222', '2222'), ACME)
        ask, rc = sso_login(fake, answer=True)
        assert rc == 0
        assert ask.call_args[0][0].startswith(
            "Store sso-session 'acme' (profiles: 'dev') in"
        )
        assert read_config(aws_dir).count('credential_daemon') == 1
        assert bootstraps(fake)[0]['provider']['allowed_roles'] == [
            ACME_PAIRS[0]
        ]

    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    def test_a_profile_whose_section_cant_be_written_is_left_out(
        self, fake, aws_dir, browser, file_login
    ):
        # The config writer can't find this section header.
        write_config(
            aws_dir,
            '[profile dev]q]\nsso_session = acme\n'
            'sso_account_id = 333333333333\nsso_role_name = Q\n',
            PROD,
            ACME,
            'credential_storage = daemon\n',
        )
        _, rc = sso_login(fake, args=('--profile', 'prod'))
        assert rc == 0
        config = read_config(aws_dir)
        assert config.count('credential_daemon = sso.acme') == 1
        assert config.index('credential_daemon') > config.index(
            '[profile prod]'
        )
        assert bootstraps(fake)[0]['provider']['allowed_roles'] == [
            ACME_PAIRS[1]
        ]

    @pytest.mark.fake_only
    def test_a_profile_naming_another_credential_keeps_it(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = login.dev\n',
            PROD,
            ACME,
            'credential_storage = daemon\n',
        )
        sso_login(fake, args=('--profile', 'prod'))
        config = read_config(aws_dir)
        assert 'credential_daemon = login.dev' in config
        assert config.count('credential_daemon = sso.acme') == 1
        assert bootstraps(fake)[0]['provider']['allowed_roles'] == [
            ACME_PAIRS[1]
        ]
        assert "Signed out" not in capsys.readouterr().out

    def test_a_broken_daemon_setting_on_the_signer_gets_a_note(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = my keys\n',
            PROD,
            ACME,
            'credential_storage = daemon\n',
        )
        sso_login(fake)
        config = read_config(aws_dir)
        assert 'credential_daemon = my keys' in config
        err = capsys.readouterr().err
        assert err.startswith(
            "Note: profile 'dev' doesn't use this sign-in: The "
            'credential_daemon "my keys" in profile "dev" is not valid.'
        )

    def test_the_profiles_own_answer_is_ignored_with_a_warning(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            DEV,
            'credential_storage = file\n',
            ACME,
            'credential_storage = daemon\n',
        )
        sso_login(fake)
        file_login.assert_not_called()
        assert (
            "warning: credential_storage in profile 'dev' is ignored by aws "
            'sso login, because the profile uses '
            "sso-session 'acme'.\n"
        ) in capsys.readouterr().err

    def test_the_same_answer_on_the_profile_gets_no_warning(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            DEV,
            'credential_storage = daemon\n',
            ACME,
            'credential_storage = daemon\n',
        )
        sso_login(fake)
        assert 'warning' not in capsys.readouterr().err


class TestSectionsAsWritten:
    @pytest.mark.parametrize(
        'header, name',
        [('[profile "my p"]', 'my p'), ('[profile default]', 'default')],
    )
    def test_a_session_profile_gets_its_daemon_setting_in_place(
        self, fake, aws_dir, browser, file_login, header, name
    ):
        other = (
            f'{header}\nsso_session = acme\n'
            'sso_account_id = 222222222222\nsso_role_name = Admin\n'
        )
        write_config(aws_dir, DEV, other, ACME)
        _, rc = sso_login(fake, answer=True)
        assert rc == 0
        config = read_config(aws_dir)
        assert config.count('[') == 3
        assert config.index('credential_daemon', config.index(header)) < (
            config.index('[sso-session acme]')
        )
        profiles = cli_session().full_config['profiles']
        assert profiles[name]['credential_daemon'] == 'sso.acme'
        assert profiles[name]['sso_role_name'] == 'Admin'

    def test_a_quoted_session_is_updated_in_place(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(
            aws_dir,
            DEV.replace('sso_session = acme', 'sso_session = my s'),
            ACME.replace('[sso-session acme]', '[sso-session "my s"]'),
        )
        _, rc = sso_login(fake, answer=True)
        assert rc == 0
        config = read_config(aws_dir)
        assert config.count('[') == 2
        assert config.rstrip().endswith('credential_storage = daemon')
        full = cli_session().full_config
        assert full['sso_sessions']['my s']['credential_storage'] == 'daemon'
        assert full['profiles']['dev']['credential_daemon'] == (
            tagged_credential_name(SSO_TAG, 'my s')
        )

    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    @pytest.mark.parametrize(
        'args',
        [('--profile', 'dev'), ('--sso-session', 'a]b')],
        ids=['profile', 'sso-session'],
    )
    def test_a_session_whose_name_has_a_bracket_uses_files(
        self, fake, aws_dir, browser, file_login, args
    ):
        # The config writer ends a section header at the first "]".
        write_config(
            aws_dir,
            DEV.replace('sso_session = acme', 'sso_session = a]b'),
            ACME.replace('[sso-session acme]', '[sso-session "a]b"]'),
        )
        before = read_config(aws_dir)
        ask, rc = sso_login(fake, args=args, answer=True)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert bootstraps(fake) == []
        assert read_config(aws_dir) == before

    def test_a_config_that_no_longer_parses_fails_the_write(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, ACME)

        def edit(*args, **kwargs):
            with open(aws_dir / 'config', 'a') as f:
                f.write('[profile dev]\n')

        file_login.side_effect = edit
        _, rc = sso_login(fake, answer=False)
        assert rc == 1
        assert 'Unable to parse config file' in capsys.readouterr().err


class TestEmptyAllowedRoles:
    @pytest.fixture
    def config(self, aws_dir):
        write_config(aws_dir, ADMIN, ACME, 'credential_storage = daemon\n')
        return aws_dir

    def test_a_stored_credential_with_an_empty_list(
        self, fake, config, browser, file_login
    ):
        fake.seed('sso.acme', kind=KIND_SSO, principal=None).provider = {
            'start_url': 'https://acme.awsapps.com/start',
            'sso_region': 'us-east-1',
            'account_id': '111111111111',
            'role_name': 'Dev',
            'allowed_roles': [],
        }
        before = read_config(config)
        _, rc = sso_login(fake, args=('--profile', 'admin'))
        assert rc == 0
        provider = bootstraps(fake)[0]['provider']
        assert provider['allowed_roles'] == []
        assert 'account_id' not in provider
        assert read_config(config) == before

    @pytest.mark.fake_only
    def test_a_new_credential_with_one_role(
        self, fake, config, browser, file_login
    ):
        fake.roles = [fake.roles[0]]
        before = read_config(config)
        _, rc = sso_login(fake, args=('--profile', 'admin'))
        assert rc == 0
        provider = bootstraps(fake)[0]['provider']
        assert provider['allowed_roles'] == []
        assert 'account_id' not in provider
        stored = fake.credential('sso.acme').provider
        assert (stored['account_id'], stored['role_name']) == (
            fake.roles[0]['account_id'],
            fake.roles[0]['role_name'],
        )
        assert read_config(config) == before

    def test_a_new_credential_with_several_accounts_is_refused(
        self, fake, config, browser, file_login
    ):
        before = read_config(config)
        with pytest.raises(ConfigurationError) as e:
            sso_login(fake, args=('--profile', 'admin'))
        assert str(e.value).endswith(
            'Set sso_account_id and sso_role_name in the profile and sign '
            "in again, or run 'aws configure sso'."
        )
        assert read_config(config) == before


class TestAnotherKind:
    @pytest.mark.fake_only
    def test_a_credential_of_another_kind_is_refused_before_the_browser(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            ACME,
            'credential_storage = daemon\n',
        )
        fake.seed('sso.acme', kind=KIND_LOGIN)
        before = read_config(aws_dir)
        with pytest.raises(ConfigurationError) as e:
            sso_login(fake)
        assert str(e.value) == (
            "Profile 'dev' has credential_daemon = sso.acme, which isn't an "
            'SSO session, so nothing was signed in. To use files for it: aws '
            'configure set credential_storage file --sso-session acme'
        )
        assert bootstraps(fake) == []
        browser.assert_not_called()
        assert read_config(aws_dir) == before
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            ACME,
            'credential_storage = file\n',
        )
        _, rc = sso_login(fake)
        assert rc == 0
        file_login.assert_called_once()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert fake.credential('sso.acme').kind == KIND_LOGIN


class TestLeftoverCredentialProcess:
    def test_a_named_profile_with_credential_process_gets_a_warning(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            DEV,
            PROD,
            'credential_process = /bin/echo {}\n',
            ACME,
            'credential_storage = daemon\n',
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert "'prod'" in capsys.readouterr().err


class TestCredentialsFile:
    @pytest.mark.fake_only
    def test_a_daemon_setting_in_the_credentials_file_is_kept(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(aws_dir, DEV, PROD, ACME, 'credential_storage = daemon\n')
        (aws_dir / 'credentials').write_text(
            '[prod]\ncredential_daemon = login.prod\n'
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert read_config(aws_dir).count('credential_daemon') == 1
        assert bootstraps(fake)[0]['provider']['allowed_roles'] == [
            ACME_PAIRS[0]
        ]


class TestAnotherKindAfterTheQuestion:
    @pytest.mark.fake_only
    def test_a_yes_over_another_kind_is_refused_and_saves_nothing(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(aws_dir, DEV, ACME)
        fake.seed('sso.acme', kind=KIND_LOGIN)
        before = read_config(aws_dir)
        with pytest.raises(ConfigurationError) as e:
            sso_login(fake, answer=True)
        assert str(e.value).startswith("The credential 'sso.acme' in the ")
        assert bootstraps(fake) == []
        browser.assert_not_called()
        assert read_config(aws_dir) == before


class TestFailedWrite:
    @pytest.mark.fake_only
    def test_no_write_lines_after_a_failed_write(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, PROD, ACME)
        with mock.patch(
            'awscli.customizations.configure.writer.ConfigFileWriter.'
            'update_config',
            side_effect=OSError('disk full'),
        ):
            _, rc = sso_login(fake, answer=True)
        assert rc == 1
        captured = capsys.readouterr()
        assert "the config file wasn't updated: disk full." in captured.err
        assert (
            'Sign in again to finish. The new session was signed out of the '
            'credential daemon.\n'
        ) in captured.err
        assert ('credential/logout', {'credential': 'sso.acme'}) in fake.calls
        assert DAEMON_LINE not in captured.out
        assert ' now get' not in captured.out
        assert 'Saved' not in captured.out

    @pytest.mark.fake_only
    def test_a_written_daemon_setting_keeps_the_new_credential(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, PROD, ACME)
        original = ConfigFileWriter.update_config
        calls = []

        def update_config(values, path):
            calls.append(values)
            if len(calls) == 3:
                raise OSError('disk full')
            original(ConfigFileWriter(), values, path)

        with mock.patch(
            'awscli.customizations.configure.writer.ConfigFileWriter.'
            'update_config',
            side_effect=update_config,
        ):
            _, rc = sso_login(fake, answer=True)
        assert rc == 1
        assert read_config(aws_dir).count('credential_daemon = sso.acme') == 1
        assert ('credential/logout', {'credential': 'sso.acme'}) not in (
            fake.calls
        )
        captured = capsys.readouterr()
        assert 'signed out' not in captured.err
        assert DAEMON_LINE in captured.out

    def test_a_credential_in_use_isnt_signed_out(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        seed_acme(fake, tags=CLI_TAGS)
        with mock.patch(
            'awscli.customizations.configure.writer.ConfigFileWriter.'
            'update_config',
            side_effect=OSError('disk full'),
        ):
            _, rc = sso_login(fake)
        assert rc == 1
        assert ('credential/logout', {'credential': 'sso.acme'}) not in (
            fake.calls
        )
        assert DAEMON_LINE in capsys.readouterr().out

    @pytest.mark.parametrize(
        'tags, signed_out',
        [
            pytest.param(CLI_TAGS, True, id='the CLI stored it'),
            pytest.param(None, False, id='another tool stored it'),
        ],
    )
    def test_an_ended_session_is_signed_out_only_if_the_cli_stored_it(
        self, fake, aws_dir, browser, file_login, capsys, tags, signed_out
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        seed_acme(fake, tags=tags, status=NO_SESSION)
        with mock.patch(
            'awscli.customizations.configure.writer.ConfigFileWriter.'
            'update_config',
            side_effect=OSError('disk full'),
        ):
            _, rc = sso_login(fake)
        assert rc == 1
        logout = ('credential/logout', {'credential': 'sso.acme'})
        assert (logout in fake.calls) is signed_out

    @pytest.mark.fake_only
    def test_a_session_already_gone_isnt_said_to_be_left(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        fake.fail_next('credential/logout', 'CREDENTIAL_NOT_FOUND', 'gone')
        with mock.patch(
            'awscli.customizations.configure.writer.ConfigFileWriter.'
            'update_config',
            side_effect=OSError('disk full'),
        ):
            _, rc = sso_login(fake)
        assert rc == 1
        captured = capsys.readouterr()
        assert 'still in the credential daemon' not in captured.err
        assert DAEMON_LINE not in captured.out


class TestAfterTheSessionEnds:
    def ended(self, fake, monkeypatch, profile):
        monkeypatch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', fake.socket_path)
        monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
        with pytest.raises(CredentialDaemonReauthRequiredError) as e:
            cli_session(profile=profile).get_credentials()
        return str(e.value)

    @pytest.mark.fake_only
    @pytest.mark.parametrize('profile', ['dev', 'prod'])
    def test_names_aws_sso_login_for_a_session_it_stored(
        self, fake, aws_dir, browser, file_login, monkeypatch, profile
    ):
        write_config(aws_dir, DEV, PROD, ACME)
        _, rc = sso_login(fake, answer=True)
        assert rc == 0
        fake.expire('sso.acme')
        assert self.ended(fake, monkeypatch, profile).startswith(
            f"Session for profile '{profile}' has ended. Run aws sso login "
            f'--profile {profile} to sign in again.'
        )

    def test_another_tools_session_names_that_tool(
        self, fake, aws_dir, monkeypatch
    ):
        fake.seed('sso.acme', kind=KIND_SSO, principal=None, status=NO_SESSION)
        write_config(aws_dir, DEV_IN_DAEMON, ACME)
        assert self.ended(fake, monkeypatch, 'dev').startswith(
            "Session for profile 'dev' has ended. Sign in again with the "
            "tool that stored credential 'sso.acme', or remove "
            'credential_daemon from the profile and run aws sso login '
            '--profile dev to sign in.'
        )


OLD = '''
    [profile old]
    sso_start_url = https://acme.awsapps.com/start
    sso_region = us-east-1
    sso_account_id = 111111111111
    sso_role_name = Dev
'''
OLD2 = '''
    [profile old2]
    sso_start_url = https://acme.awsapps.com/start
    sso_region = us-east-1
    sso_account_id = 222222222222
    sso_role_name = Admin
'''
TOK = '''
    [profile tok]
    sso_start_url = https://acme.awsapps.com/start
    sso_region = us-east-1
'''
LEGACY_NAME = 'sso.acme.awsapps.com-start-66ae158b'


def legacy_reader_changed(profile):
    return f"Changed credential_storage for profile '{profile}' to file.\n"


LEGACY_URL = 'https://acme.awsapps.com/start'
LEGACY_QUESTION = (
    'Store the SSO sign-in for https://acme.awsapps.com/start (profiles: '
    "'old', 'old2') in the credential daemon instead of in ~/.aws?\n"
    "Older AWS SDKs can't use these profiles: they don't read the "
    f'credential daemon. For a workaround, see {URL} [Y/n] '
)


class TestLegacyGroups:
    def old_login(self, fake, **kwargs):
        return sso_login(fake, args=('--profile', 'old'), **kwargs)

    @pytest.mark.fake_only
    def test_yes_stores_the_group_and_changes_the_other_profile(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, OLD, OLD2)
        ask, rc = self.old_login(fake, answer=True)
        assert rc == 0
        assert ask.call_args[0][0] == LEGACY_QUESTION
        file_login.assert_not_called()
        assert read_config(aws_dir) == textwrap.dedent(
            f'''
            [profile old]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            sso_account_id = 111111111111
            sso_role_name = Dev
            credential_storage = daemon
            credential_daemon = {LEGACY_NAME}

            [profile old2]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            sso_account_id = 222222222222
            sso_role_name = Admin
            credential_storage = daemon
            credential_daemon = {LEGACY_NAME}
            '''
        )
        request = bootstraps(fake)[0]
        assert request['credential'] == LEGACY_NAME
        provider = request['provider']
        assert provider['remote'] is True
        assert provider['start_url'] == LEGACY_URL
        assert provider['allowed_roles'] == ACME_PAIRS
        out = capsys.readouterr().out
        assert (
            "Changed credential_storage for profile 'old2' to daemon.\n"
            in (out)
        )
        assert (
            "Profile 'old2' now gets its credentials from the credential "
            'daemon.\n'
        ) in out

    def test_no_saves_file_on_every_profile(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, OLD, OLD2)
        _, rc = self.old_login(fake, answer=False)
        assert rc == 0
        file_login.assert_called_once()
        assert read_config(aws_dir).count('credential_storage = file') == 2
        out = capsys.readouterr().out
        assert (
            "Saved credential_storage = file for profile 'old'. To use the "
            'credential daemon from the next sign-in: aws configure set '
            'credential_storage daemon --profile old\n'
        ) in out
        assert (
            "Changed credential_storage for profile 'old2' to file.\n" in out
        )

    def test_the_profile_signing_in_wins(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            OLD,
            'credential_storage = daemon\n',
            OLD2,
            'credential_storage = file\n',
        )
        ask, rc = self.old_login(fake)
        assert rc == 0
        ask.assert_not_called()
        config = read_config(aws_dir)
        assert 'credential_storage = file' not in config
        assert config.count(f'credential_daemon = {LEGACY_NAME}') == 2
        assert (
            "Changed credential_storage for profile 'old2' to daemon.\n"
            in (capsys.readouterr().out)
        )

    def test_with_no_answer_a_member_that_says_file_follows_the_group(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            OLD,
            f'credential_daemon = {LEGACY_NAME}\n',
            OLD2,
            'credential_storage = file\n',
        )
        ask, rc = self.old_login(fake)
        assert rc == 0
        ask.assert_not_called()
        config = read_config(aws_dir)
        assert config.count('credential_storage = daemon') == 1
        assert 'credential_storage = file' not in config
        assert (
            "Changed credential_storage for profile 'old2' to daemon.\n"
            in (capsys.readouterr().out)
        )

    def test_an_invalid_value_on_another_profile_is_overwritten(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            OLD,
            'credential_storage = daemon\n',
            OLD2,
            'credential_storage = deamon\n',
        )
        _, rc = self.old_login(fake)
        assert rc == 0
        assert 'deamon' not in read_config(aws_dir)

    @pytest.mark.fake_only
    def test_an_invalid_value_on_the_profile_signing_in_is_refused(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(aws_dir, OLD, 'credential_storage = deamon\n', OLD2)
        before = read_config(aws_dir)
        with pytest.raises(ConfigurationError) as e:
            self.old_login(fake)
        assert 'credential_storage in profile "old"' in str(e.value)
        assert read_config(aws_dir) == before
        assert fake.calls == []

    def test_the_variable_saves_and_copies_nothing(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(aws_dir, OLD, OLD2)
        _, rc = self.old_login(
            fake, environ={'AWS_CREDENTIAL_STORAGE': 'daemon'}
        )
        assert rc == 0
        config = read_config(aws_dir)
        assert 'credential_storage' not in config
        assert config.count(f'credential_daemon = {LEGACY_NAME}') == 2

    @pytest.mark.fake_only
    def test_a_profile_that_reads_the_token_keeps_the_group_on_files(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            OLD,
            'credential_storage = daemon\n',
            '''
            [profile tok]
            sso_start_url = https://acme.awsapps.com/start
            sso_region = us-east-1
            ''',
        )
        ask, rc = self.old_login(fake)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert bootstraps(fake) == []
        out = capsys.readouterr().out
        assert (
            "Signed in with files: profile 'tok' on the SSO sign-in for "
            'https://acme.awsapps.com/start reads the SSO token from '
            "~/.aws/sso/cache, which the credential daemon doesn't serve.\n"
        ) in out
        assert legacy_reader_changed('old') in out
        assert "Changed credential_storage for profile 'tok' to file.\n" in out
        assert read_config(aws_dir).count('credential_storage = file') == 2

    def test_through_old_each_daemon_member_is_changed_to_file(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir,
            OLD,
            'credential_storage = daemon\n',
            OLD2,
            'credential_storage = daemon\n',
            TOK,
        )
        _, rc = self.old_login(fake)
        assert rc == 0
        out = capsys.readouterr().out
        assert (
            legacy_reader_changed('old') + legacy_reader_changed('old2')
        ) in out
        assert out.count('Changed credential_storage') == 3
        assert "Changed credential_storage for profile 'tok' to file.\n" in out

    @pytest.mark.fake_only
    def test_a_members_answer_in_the_credentials_file_is_refused_first(
        self, fake, aws_dir, browser, file_login
    ):
        # old2's daemon is in ~/.aws/credentials, which wins over a change in config,
        # so nothing is signed in or written.
        from awscli.customizations.credential_daemon.storage.profiles import (
            ShadowedWriteError,
        )

        write_config(aws_dir, OLD, OLD2)
        (aws_dir / 'credentials').write_text(
            '[old2]\ncredential_storage = daemon\n'
        )
        before = read_config(aws_dir)
        with pytest.raises(ShadowedWriteError) as e:
            self.old_login(fake, answer=False)
        assert str(e.value).startswith(
            "Profile 'old2' sets credential_storage in "
        )
        assert 'credentials' in str(e.value)
        file_login.assert_not_called()
        browser.assert_not_called()
        assert bootstraps(fake) == []
        assert read_config(aws_dir) == before

    @pytest.mark.parametrize('tty', [True, False])
    def test_signing_in_through_the_token_reader_moves_the_group_out(
        self, fake, aws_dir, browser, file_login, capsys, tty
    ):
        fake.seed(LEGACY_NAME, kind=KIND_SSO, principal=None, tags=CLI_TAGS)
        write_config(
            aws_dir,
            OLD,
            'credential_storage = daemon\n',
            f'credential_daemon = {LEGACY_NAME}\n',
            OLD2,
            'credential_storage = daemon\n',
            f'credential_daemon = {LEGACY_NAME}\n',
            TOK,
        )
        ask, rc = sso_login(fake, args=('--profile', 'tok'), tty=tty)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert bootstraps(fake) == []
        config = read_config(aws_dir)
        assert 'credential_daemon' not in config
        assert 'credential_storage = daemon' not in config
        assert config.count('credential_storage = file') == 2
        assert config.endswith(textwrap.dedent(TOK))
        assert ('credential/logout', {'credential': LEGACY_NAME}) in (
            fake.calls
        )
        out = capsys.readouterr().out
        assert (
            "Signed in with files: profile 'tok' on the SSO sign-in for "
            'https://acme.awsapps.com/start reads the SSO token from '
            "~/.aws/sso/cache, which the credential daemon doesn't serve.\n"
            + legacy_reader_changed('old')
            + legacy_reader_changed('old2')
            + 'Moved the SSO sign-in for https://acme.awsapps.com/start out of '
            'the credential daemon'
        ) in out

    @pytest.mark.parametrize(
        'tok_says, environ',
        [
            pytest.param('credential_storage = file\n', {}, id='tok file'),
            pytest.param('', {'AWS_CREDENTIAL_STORAGE': 'daemon'}, id='env'),
        ],
    )
    def test_through_the_token_reader_a_daemon_member_is_changed_once(
        self, fake, aws_dir, browser, file_login, capsys, tok_says, environ
    ):
        write_config(aws_dir, OLD, 'credential_storage = daemon\n', TOK)
        with open(aws_dir / 'config', 'a') as f:
            f.write(tok_says)
        _, rc = sso_login(fake, args=('--profile', 'tok'), environ=environ)
        assert rc == 0
        config = read_config(aws_dir)
        assert 'credential_storage = daemon' not in config
        out = capsys.readouterr().out
        assert out.count(legacy_reader_changed('old')) == 1
        assert out.count('Changed credential_storage') == 1

    def test_signing_in_through_the_token_reader_changes_only_daemon(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(aws_dir, OLD, OLD2, 'credential_storage = file\n', TOK)
        before = read_config(aws_dir)
        _, rc = sso_login(fake, args=('--profile', 'tok'))
        assert rc == 0
        assert read_config(aws_dir) == before
        assert 'Changed credential_storage' not in capsys.readouterr().out

    def test_a_failed_write_leaves_the_daemon_setting_for_the_next_sign_in(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        fake.seed(LEGACY_NAME, kind=KIND_SSO, principal=None, tags=CLI_TAGS)
        write_config(
            aws_dir,
            OLD,
            'credential_storage = daemon\n',
            f'credential_daemon = {LEGACY_NAME}\n',
            TOK,
            OLD2,
            'credential_storage = daemon\n',
        )
        update = ConfigFileWriter.update_config
        calls = []

        def fail_second(writer, values, path):
            calls.append(values['__section__'])
            if len(calls) == 2:
                raise OSError('disk full')
            return update(writer, values, path)

        with mock.patch.object(
            ConfigFileWriter,
            'update_config',
            autospec=True,
            side_effect=fail_second,
        ):
            _, rc = sso_login(fake, args=('--profile', 'tok'), tty=False)
        assert rc == 1
        assert calls == ['profile old2', 'profile old']
        assert f'credential_daemon = {LEGACY_NAME}' in read_config(aws_dir)
        assert ('credential/logout', {'credential': LEGACY_NAME}) not in (
            fake.calls
        )
        _, rc = sso_login(fake, args=('--profile', 'tok'), tty=False)
        assert rc == 0
        assert 'credential_daemon' not in read_config(aws_dir)
        assert ('credential/logout', {'credential': LEGACY_NAME}) in (
            fake.calls
        )

    @pytest.mark.fake_only
    def test_a_session_on_the_same_url_is_another_credential(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(
            aws_dir,
            OLD,
            'credential_storage = daemon\n',
            DEV,
            ACME,
            'credential_storage = daemon\n',
        )
        self.old_login(fake)
        sso_login(fake)
        assert [b['credential'] for b in bootstraps(fake)] == [
            LEGACY_NAME,
            'sso.acme',
        ]
        config = read_config(aws_dir)
        assert f'credential_daemon = {LEGACY_NAME}' in config
        assert 'credential_daemon = sso.acme' in config

    def test_another_start_url_is_another_group(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(
            aws_dir,
            OLD,
            'credential_storage = daemon\n',
            OLD2.replace('/start', '/start/'),
        )
        _, rc = self.old_login(fake)
        assert rc == 0
        config = read_config(aws_dir)
        assert config.count('credential_daemon') == 1
        assert config.count('credential_storage') == 1

    def test_the_token_file_is_moved_in(
        self, fake, aws_dir, browser, file_login, caches, capsys
    ):
        token_dir, creds_dir = caches
        token = token_dir / f'{sso_token_cache_key(LEGACY_URL)}.json'
        token.write_text('{}')
        registration = token_dir / (
            sso_registration_cache_key(LEGACY_URL, 'us-east-1', None, None)
            + '.json'
        )
        registration.write_text('{}')
        role = creds_dir / (
            sso_role_credentials_cache_key(
                '111111111111', 'Dev', start_url=LEGACY_URL
            )
            + '.json'
        )
        role.write_text('{}')
        write_config(aws_dir, OLD, 'credential_storage = daemon\n')
        _, rc = self.old_login(fake)
        assert rc == 0
        assert not token.exists()
        assert not registration.exists()
        assert not role.exists()
        assert (
            'Moved the SSO sign-in for https://acme.awsapps.com/start into the '
            'credential daemon and deleted its files in '
        ) in capsys.readouterr().out

    @pytest.mark.fake_only
    def test_a_redirect_port_is_ignored_with_the_device_code(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(aws_dir, OLD, 'credential_storage = daemon\n')
        _, rc = sso_login(
            fake, args=('--profile', 'old', '--redirect-port', '80')
        )
        assert rc == 0
        provider = bootstraps(fake)[0]['provider']
        assert provider['remote'] is True
        assert 'callback_port' not in provider

    @pytest.mark.fake_only
    @skip_if_header_ends_at_first_bracket
    def test_a_signer_whose_name_has_a_bracket_uses_files(
        self, fake, aws_dir, browser, file_login
    ):
        # [profile old]x] can't be found by the config writer, so it signs in with files.
        write_config(
            aws_dir, OLD.replace('[profile old]', '[profile old]x]'), OLD2
        )
        before = read_config(aws_dir)
        ask, rc = sso_login(fake, args=('--profile', 'old]x'), answer=True)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert bootstraps(fake) == []
        assert read_config(aws_dir) == before

    @pytest.mark.parametrize('spaced', ['old', 'old2'])
    def test_a_header_with_a_space_is_written_in_place(
        self, fake, aws_dir, browser, file_login, spaced
    ):
        from botocore.configloader import load_config

        header = f'[profile {spaced}]'
        text = (OLD + OLD2).replace(header, header[:-1] + ' ]')
        write_config(aws_dir, text)
        _, rc = self.old_login(fake, answer=True)
        assert rc == 0
        written = read_config(aws_dir)
        assert header not in written
        assert written.count('[profile ') == 2
        config = load_config(str(aws_dir / 'config'))['profiles']
        assert config['old']['sso_account_id'] == '111111111111'
        assert config['old2']['sso_account_id'] == '222222222222'
        assert config['old']['credential_daemon'] == LEGACY_NAME
        assert config['old2']['credential_daemon'] == LEGACY_NAME

    @pytest.mark.fake_only
    def test_another_region_needs_the_daemons_approval(
        self, fake, aws_dir, browser, file_login
    ):
        # A region different from the stored one needs approval: exit 253, nothing written.
        write_config(
            aws_dir,
            OLD,
            'credential_storage = daemon\n',
            OLD2.replace('us-east-1', 'us-west-2'),
        )
        self.old_login(fake)
        before = read_config(aws_dir)
        with pytest.raises(ConfigurationError) as e:
            sso_login(fake, args=('--profile', 'old2'))
        assert 'No profile was changed.' in str(e.value)
        assert len(bootstraps(fake)) == 2
        assert read_config(aws_dir) == before


def _free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return str(probe.getsockname()[1])


SCOPES = (
    'sso_registration_scopes = sso:account:access,codewhisperer:completions\n'
)
SCOPES_NOTE = (
    "Signed in with files: sso-session 'acme' sets sso_registration_scopes, "
    "which the credential daemon doesn't support.\n"
)
SCOPES_CHANGED = (
    "Changed credential_storage for sso-session 'acme' to file. To use the "
    'credential daemon after removing sso_registration_scopes: aws configure '
    'set credential_storage daemon --sso-session acme\n'
)


MOVED_OUT = (
    "Moved sso-session 'acme' out of the credential daemon and into "
    '~/.aws/sso/cache.\n'
)


def assert_moved_out_for_good(fake, aws_dir, file_login, capsys, reason):
    fake.seed('sso.acme', kind=KIND_SSO, principal=None, tags=CLI_TAGS)
    daemon_setting = 'credential_daemon = sso.acme\n'
    write_config(
        aws_dir,
        DEV,
        daemon_setting,
        PROD,
        daemon_setting,
        *(() if reason else (CI,)),
        ACME,
        reason or '',
        'credential_storage = daemon\n',
    )
    _, rc = sso_login(fake, tty=False)
    assert rc == 0
    file_login.assert_called_once()
    assert bootstraps(fake) == []
    config = read_config(aws_dir)
    assert 'credential_daemon' not in config
    assert config.endswith('credential_storage = file\n')
    assert ('credential/logout', {'credential': 'sso.acme'}) in fake.calls
    note, changed = (
        (SCOPES_NOTE, SCOPES_CHANGED)
        if reason
        else (TOKEN_READER_NOTE, TOKEN_READER_CHANGED)
    )
    out = capsys.readouterr().out
    assert note + changed in out
    assert MOVED_OUT in out
    fake.calls.clear()
    _, rc = sso_login(fake, tty=False)
    assert rc == 0
    assert file_login.call_count == 2
    assert read_config(aws_dir) == config
    assert fake.calls == []
    out = capsys.readouterr().out
    assert 'Changed' not in out
    assert 'Moved' not in out


class TestScopes:
    @pytest.mark.fake_only
    def test_a_saved_daemon_signs_in_with_files_and_is_changed(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(
            aws_dir, DEV, PROD, ACME, SCOPES, 'credential_storage = daemon\n'
        )
        ask, rc = sso_login(fake, tty=False)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert bootstraps(fake) == []
        config = read_config(aws_dir)
        assert config.endswith(SCOPES + 'credential_storage = file\n')
        assert 'credential_daemon' not in config
        assert (SCOPES_NOTE + SCOPES_CHANGED) in capsys.readouterr().out

    @pytest.mark.fake_only
    def test_a_saved_daemon_is_changed_under_the_variable_too(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(
            aws_dir, DEV, ACME, SCOPES, 'credential_storage = daemon\n'
        )
        _, rc = sso_login(
            fake, tty=False, environ={'AWS_CREDENTIAL_STORAGE': 'daemon'}
        )
        assert rc == 0
        assert fake.calls == []
        assert read_config(aws_dir).endswith('credential_storage = file\n')
        assert (SCOPES_NOTE + SCOPES_CHANGED) in capsys.readouterr().out

    def test_the_variable_saves_nothing(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, ACME, SCOPES)
        before = read_config(aws_dir)
        _, rc = sso_login(
            fake, tty=False, environ={'AWS_CREDENTIAL_STORAGE': 'daemon'}
        )
        assert rc == 0
        file_login.assert_called_once()
        assert read_config(aws_dir) == before
        out = capsys.readouterr().out
        assert SCOPES_NOTE in out
        assert 'Changed' not in out

    def test_no_answer_isnt_asked(self, fake, aws_dir, file_login, capsys):
        write_config(aws_dir, DEV, ACME, SCOPES)
        before = read_config(aws_dir)
        ask, rc = sso_login(fake, tty=True)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert read_config(aws_dir) == before

    def test_no_answer_and_no_terminal_says_nothing(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, ACME, SCOPES)
        sso_login(fake, tty=False)
        assert 'credential daemon' not in capsys.readouterr().out

    def test_a_daemon_that_is_down_doesnt_matter(
        self, aws_dir, file_login, capsys
    ):
        write_config(
            aws_dir, DEV, ACME, SCOPES, 'credential_storage = daemon\n'
        )
        with FakeCredentialDaemon() as fake:
            client = CredentialDaemonClient(
                socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
            )
        _, rc = sso_login(fake, client=client)
        assert rc == 0
        file_login.assert_called_once()

    def test_named_profiles_are_moved_out(
        self, fake, aws_dir, file_login, capsys
    ):
        assert_moved_out_for_good(fake, aws_dir, file_login, capsys, SCOPES)


CI = '''
    [profile ci]
    sso_session = acme
'''
TOKEN_READER_NOTE = (
    "Signed in with files: profile 'ci' on sso-session 'acme' reads the SSO "
    "token from ~/.aws/sso/cache, which the credential daemon doesn't "
    'serve.\n'
)
TOKEN_READER_CHANGED = (
    "Changed credential_storage for sso-session 'acme' to file.\n"
)
SCOPES_READER_CHANGED = (
    "Changed credential_storage for sso-session 'acme' to file. To use the "
    'credential daemon after removing sso_registration_scopes and once no '
    'profile on it reads the SSO token: aws configure set '
    'credential_storage daemon --sso-session acme\n'
)


class TestTokenReader:
    @pytest.mark.fake_only
    def test_a_saved_daemon_signs_in_with_files_and_is_changed(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, CI, ACME, 'credential_storage = daemon\n')
        ask, rc = sso_login(fake, tty=False)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert fake.calls == []
        config = read_config(aws_dir)
        assert config.endswith('credential_storage = file\n')
        assert 'credential_daemon' not in config
        out = capsys.readouterr().out
        assert (TOKEN_READER_NOTE + TOKEN_READER_CHANGED) in out

    @pytest.mark.fake_only
    def test_the_variable_saves_nothing(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, CI, ACME)
        before = read_config(aws_dir)
        _, rc = sso_login(
            fake, tty=False, environ={'AWS_CREDENTIAL_STORAGE': 'daemon'}
        )
        assert rc == 0
        file_login.assert_called_once()
        assert fake.calls == []
        assert read_config(aws_dir) == before
        out = capsys.readouterr().out
        assert TOKEN_READER_NOTE in out
        assert 'Changed' not in out

    @pytest.mark.fake_only
    def test_the_variable_and_a_saved_daemon(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, CI, ACME, 'credential_storage = daemon\n')
        _, rc = sso_login(
            fake, tty=False, environ={'AWS_CREDENTIAL_STORAGE': 'daemon'}
        )
        assert rc == 0
        assert fake.calls == []
        assert read_config(aws_dir).endswith('credential_storage = file\n')
        out = capsys.readouterr().out
        assert (TOKEN_READER_NOTE + TOKEN_READER_CHANGED) in out

    @pytest.mark.fake_only
    def test_no_answer_isnt_asked(self, fake, aws_dir, file_login, capsys):
        write_config(aws_dir, DEV, CI, ACME)
        before = read_config(aws_dir)
        ask, rc = sso_login(fake, tty=True)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert fake.calls == []
        assert read_config(aws_dir) == before

    def test_no_answer_and_no_terminal_says_nothing(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, CI, ACME)
        sso_login(fake, tty=False)
        assert 'credential daemon' not in capsys.readouterr().out

    def test_scopes_too_print_only_the_scopes_note(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(
            aws_dir, DEV, CI, ACME, SCOPES, 'credential_storage = daemon\n'
        )
        _, rc = sso_login(fake, tty=False)
        assert rc == 0
        out = capsys.readouterr().out
        assert (SCOPES_NOTE + SCOPES_READER_CHANGED) in out
        assert TOKEN_READER_NOTE not in out

    def test_named_profiles_are_moved_out(
        self, fake, aws_dir, file_login, capsys
    ):
        assert_moved_out_for_good(fake, aws_dir, file_login, capsys, None)

    @pytest.mark.fake_only
    def test_signing_in_through_the_reader_with_no_answer_isnt_asked(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, DEV, CI, ACME)
        before = read_config(aws_dir)
        ask, rc = sso_login(fake, args=('--profile', 'ci'), tty=True)
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert fake.calls == []
        assert read_config(aws_dir) == before
        assert 'without an account or role' not in capsys.readouterr().err

    @pytest.mark.fake_only
    def test_signing_in_through_the_reader_under_the_variable(
        self, fake, aws_dir, file_login, capsys
    ):
        # Not refused: the session signs in with files.
        write_config(aws_dir, DEV, CI, ACME)
        before = read_config(aws_dir)
        _, rc = sso_login(
            fake,
            args=('--profile', 'ci'),
            tty=False,
            environ={'AWS_CREDENTIAL_STORAGE': 'daemon'},
        )
        assert rc == 0
        file_login.assert_called_once()
        assert fake.calls == []
        assert read_config(aws_dir) == before
        out = capsys.readouterr().out
        assert TOKEN_READER_NOTE in out
        assert 'Changed' not in out

    def test_signing_in_through_a_second_reader_names_it(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(
            aws_dir,
            DEV,
            '[profile cd]\nsso_session = acme\n',
            CI,
            ACME,
            'credential_storage = daemon\n',
        )
        _, rc = sso_login(fake, args=('--profile', 'ci'), tty=False)
        assert rc == 0
        assert (TOKEN_READER_NOTE + TOKEN_READER_CHANGED) in (
            capsys.readouterr().out
        )

    def test_signing_in_through_the_reader_with_scopes(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(
            aws_dir, DEV, CI, ACME, SCOPES, 'credential_storage = daemon\n'
        )
        _, rc = sso_login(fake, args=('--profile', 'ci'), tty=False)
        assert rc == 0
        file_login.assert_called_once()
        assert read_config(aws_dir).endswith('credential_storage = file\n')
        out = capsys.readouterr().out
        assert (SCOPES_NOTE + SCOPES_READER_CHANGED) in out
        assert TOKEN_READER_NOTE not in out


class TestMoveToFiles:
    @pytest.fixture
    def in_daemon(self, fake, aws_dir):
        fake.seed('sso.acme', kind=KIND_SSO, principal=None, tags=CLI_TAGS)
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            PROD,
            'credential_daemon = sso.acme\n',
            ACME,
        )

    def test_a_saved_file_moves_the_session_out(
        self, fake, aws_dir, in_daemon, file_login, capsys
    ):
        with open(aws_dir / 'config', 'a') as f:
            f.write('credential_storage = file\n')
        _, rc = sso_login(fake)
        assert rc == 0
        file_login.assert_called_once()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert ('credential/logout', {'credential': 'sso.acme'}) in fake.calls
        assert MOVED_OUT in capsys.readouterr().out

    def test_the_variable_moves_it_out_for_good(
        self, fake, aws_dir, in_daemon, file_login, capsys
    ):
        _, rc = sso_login(
            fake, tty=False, environ={'AWS_CREDENTIAL_STORAGE': 'file'}
        )
        assert rc == 0
        config = read_config(aws_dir)
        assert 'credential_daemon' not in config
        assert 'credential_storage' not in config
        assert MOVED_OUT in capsys.readouterr().out

    def test_a_named_profile_with_a_malformed_pair_moves_out_too(
        self, fake, aws_dir, file_login, capsys
    ):
        fake.seed('sso.acme', kind=KIND_SSO, principal=None, tags=CLI_TAGS)
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            PROD.replace('222222222222', '2222'),
            'credential_daemon = sso.acme\n',
            ACME,
            'credential_storage = file\n',
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert 'credential_daemon' not in read_config(aws_dir)
        assert ('credential/logout', {'credential': 'sso.acme'}) in fake.calls
        assert MOVED_OUT in capsys.readouterr().out

    def test_signing_in_through_the_reader_moves_the_session_out(
        self, fake, aws_dir, file_login, capsys
    ):
        # The session follows the reader whichever profile signs in.
        fake.seed('sso.acme', kind=KIND_SSO, principal=None, tags=CLI_TAGS)
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            CI,
            ACME,
            'credential_storage = daemon\n',
        )
        ask, rc = sso_login(fake, args=('--profile', 'ci'))
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert bootstraps(fake) == []
        config = read_config(aws_dir)
        assert config.endswith('credential_storage = file\n')
        assert 'credential_daemon' not in config
        assert ('credential/logout', {'credential': 'sso.acme'}) in fake.calls
        out, err = capsys.readouterr()
        assert (TOKEN_READER_NOTE + TOKEN_READER_CHANGED + MOVED_OUT) in out
        assert 'without an account or role' not in err

    def test_a_credential_another_profile_names_is_kept(
        self, fake, aws_dir, in_daemon, file_login, capsys
    ):
        with open(aws_dir / 'config', 'a') as f:
            f.write(
                'credential_storage = file\n'
                '[profile ext]\ncredential_daemon = sso.acme\n'
            )
        _, rc = sso_login(fake)
        assert rc == 0
        assert ('credential/logout', {'credential': 'sso.acme'}) not in (
            fake.calls
        )
        config = read_config(aws_dir)
        assert config.count('credential_daemon = sso.acme') == 1
        out = capsys.readouterr().out
        assert out.endswith(
            "Signed in to sso-session 'acme' with files. Kept credential "
            "'sso.acme' in the credential daemon, because 'ext' still uses "
            'it.\n'
        )
        assert 'Moved' not in out

    def test_a_stopped_daemon_exits_1_and_names_the_credential(
        self, fake, aws_dir, in_daemon, file_login, sock_dir, capsys
    ):
        with open(aws_dir / 'config', 'a') as f:
            f.write('credential_storage = file\n')
        path = str(sock_dir / 'stopped.sock')
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        server.close()
        client = CredentialDaemonClient(
            socket_path=path, timeout=SCRIPTED_CALL_TIMEOUT
        )
        _, rc = sso_login(fake, client=client)
        assert rc == 1
        assert 'credential_daemon' not in read_config(aws_dir)
        err = capsys.readouterr().err
        assert (
            "Moved sso-session 'acme' to ~/.aws/sso/cache, but the copy in "
            "the credential daemon wasn't cleared: "
        ) in err
        assert "It's still there as credential 'sso.acme'." in err
        assert "'aws sso logout' to sign it out." in err

    def test_no_daemon_here_is_a_note(
        self, fake, aws_dir, in_daemon, file_login, sock_dir, capsys
    ):
        with open(aws_dir / 'config', 'a') as f:
            f.write('credential_storage = file\n')
        client = CredentialDaemonClient(
            socket_path=str(sock_dir / 'none.sock'),
            timeout=SCRIPTED_CALL_TIMEOUT,
        )
        printed_before = []
        with mock.patch.object(
            LoginCommand,
            '_after_sign_in',
            side_effect=lambda *args: printed_before.append(
                capsys.readouterr().err
            ),
        ):
            _, rc = sso_login(fake, client=client)
        assert rc == 0
        assert 'credential_daemon' not in read_config(aws_dir)
        assert 'Note: no credential daemon' not in printed_before[0]
        err = capsys.readouterr().err
        assert err.startswith('Note: no credential daemon is running at ')
        assert "clear credential 'sso.acme' there." in err

    def test_sso_that_didnt_end_the_session_warns(
        self, fake, aws_dir, in_daemon, file_login, capsys
    ):
        with open(aws_dir / 'config', 'a') as f:
            f.write('credential_storage = file\n')
        fake.set_sso_logout('failed')
        _, rc = sso_login(fake)
        assert rc == 0
        captured = capsys.readouterr()
        assert MOVED_OUT in captured.out
        assert (
            "warning: signed out of 'sso.acme' in the credential daemon, but "
            "SSO didn't end its session, which may still be live."
        ) in captured.err

    def test_a_credential_already_gone_still_moves_out(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            ACME,
            'credential_storage = file\n',
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert 'credential_daemon' not in read_config(aws_dir)
        assert MOVED_OUT in capsys.readouterr().out

    @pytest.mark.fake_only
    def test_another_kind_of_credential_isnt_signed_out(
        self, fake, aws_dir, file_login, capsys
    ):
        fake.seed('sso.acme', kind=KIND_LOGIN)
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            ACME,
            'credential_storage = file\n',
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert ('credential/logout', {'credential': 'sso.acme'}) not in (
            fake.calls
        )
        assert 'credential_daemon' not in read_config(aws_dir)
        out = capsys.readouterr().out
        assert out.endswith(
            "Signed in to sso-session 'acme' with files. Kept credential "
            "'sso.acme' in the credential daemon: it isn't an SSO session.\n"
        )
        assert 'Moved' not in out

    def test_another_tools_session_isnt_signed_out(
        self, fake, aws_dir, file_login, capsys
    ):
        fake.seed('sso.acme', kind=KIND_SSO, principal=None)
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            ACME,
            'credential_storage = file\n',
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert ('credential/logout', {'credential': 'sso.acme'}) not in (
            fake.calls
        )
        assert fake.credential('sso.acme').status == 'active'
        assert 'credential_daemon' not in read_config(aws_dir)
        out = capsys.readouterr().out
        assert out.endswith(
            "Signed in to sso-session 'acme' with files. Kept credential "
            "'sso.acme' in the credential daemon: it isn't tagged as created "
            'by the AWS CLI.\n'
        )
        assert 'Moved' not in out

    def test_a_daemon_setting_tools_ignore_doesnt_keep_it(
        self, fake, aws_dir, file_login, capsys
    ):
        fake.seed('sso.acme', kind=KIND_SSO, principal=None, tags=CLI_TAGS)
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            CI,
            'credential_daemon = sso.acme\n',
            ACME,
        )
        _, rc = sso_login(fake, tty=False)
        assert rc == 0
        assert ('credential/logout', {'credential': 'sso.acme'}) in fake.calls
        assert 'Kept credential' not in capsys.readouterr().err

    def test_where_the_daemon_doesnt_run_it_warns(
        self, fake, aws_dir, in_daemon, file_login, capsys
    ):
        printed_before = []
        with open(aws_dir / 'config', 'a') as f:
            f.write('credential_storage = file\n')
        with mock.patch(
            'awscli.customizations.credential_daemon.command.'
            'credential_daemon_runs_here',
            return_value=False,
        ):
            with mock.patch.object(
                LoginCommand,
                '_after_sign_in',
                side_effect=lambda *args: printed_before.append(
                    capsys.readouterr().err
                ),
            ):
                _, rc = sso_login(fake)
        assert rc == 0
        assert 'credential_daemon' not in read_config(aws_dir)
        assert "can't be cleared" not in printed_before[0]
        assert ("can't be cleared on this platform") in (
            capsys.readouterr().err
        )
        assert ('credential/logout', {'credential': 'sso.acme'}) not in (
            fake.calls
        )

    def test_a_failed_write_is_finished_by_the_next_sign_in(
        self, fake, aws_dir, in_daemon, file_login, capsys
    ):
        with open(aws_dir / 'config', 'a') as f:
            f.write('credential_storage = file\n')
        with mock.patch(
            'awscli.customizations.configure.writer.ConfigFileWriter.'
            'update_config',
            side_effect=OSError('disk full'),
        ):
            _, rc = sso_login(fake)
        assert rc == 1
        assert ('credential/logout', {'credential': 'sso.acme'}) not in (
            fake.calls
        )
        captured = capsys.readouterr()
        assert 'Sign in again to finish.' in captured.err
        assert 'aws sso logout' not in captured.err
        assert 'Moved' not in captured.out
        assert read_config(aws_dir).count('credential_daemon = sso.acme') == 2
        _, rc = sso_login(fake)
        assert rc == 0
        assert ('credential/logout', {'credential': 'sso.acme'}) in fake.calls
        assert 'credential_daemon' not in read_config(aws_dir)


class TestNoSessionProfiles:
    @pytest.mark.fake_only
    def test_a_session_no_profile_could_use_isnt_asked(
        self, fake, aws_dir, file_login, capsys
    ):
        write_config(aws_dir, ADMIN, ACME)
        before = read_config(aws_dir)
        ask, rc = sso_login(fake, args=('--profile', 'admin'))
        assert rc == 0
        ask.assert_not_called()
        file_login.assert_called_once()
        assert fake.calls == []
        assert read_config(aws_dir) == before
        assert 'credential daemon' not in capsys.readouterr().out

    @pytest.mark.fake_only
    def test_a_saved_daemon_still_wins(
        self, fake, aws_dir, browser, file_login
    ):
        write_config(aws_dir, ADMIN, ACME, 'credential_storage = daemon\n')
        fake.roles = [fake.roles[0]]
        _, rc = sso_login(fake, args=('--profile', 'admin'))
        assert rc == 0
        file_login.assert_not_called()
        assert bootstraps(fake)[0]['provider']['allowed_roles'] == []


def token_file(token_dir):
    path = token_dir / f'{sso_token_cache_key(None, "acme")}.json'
    path.write_text(json.dumps({'accessToken': 'tok', 'region': 'us-east-1'}))
    return path


def registration_file(token_dir, scopes=None):
    key = sso_registration_cache_key(
        'https://acme.awsapps.com/start', 'us-east-1', scopes, 'acme'
    )
    path = token_dir / f'{key}.json'
    path.write_text(json.dumps({'clientId': 'id', 'clientSecret': 'secret'}))
    return path


def role_file(creds_dir, account_id, role_name, session_name='acme'):
    key = sso_role_credentials_cache_key(
        account_id, role_name, session_name=session_name
    )
    path = creds_dir / f'{key}.json'
    path.write_text(json.dumps({'ProviderType': 'sso'}))
    return path


MOVED_IN = (
    "Moved sso-session 'acme' into the credential daemon and deleted its "
    'files in ~/.aws/sso/cache and cached role credentials in '
    '~/.aws/cli/cache.\n'
)


class TestMoveToDaemon:
    @pytest.fixture
    def files(self, caches, tmp_path, monkeypatch):
        token_dir, creds_dir = caches
        monkeypatch.setenv('HOME', str(tmp_path / 'cache-home'))
        return {
            'token': token_file(token_dir),
            'registration': registration_file(token_dir),
            'dev': role_file(creds_dir, '111111111111', 'Dev'),
            'prod': role_file(creds_dir, '222222222222', 'Admin'),
        }

    def test_a_yes_deletes_the_file_sign_ins_files(
        self, fake, aws_dir, browser, files, capsys
    ):
        write_config(aws_dir, DEV, PROD, ACME)
        _, rc = sso_login(fake, answer=True)
        assert rc == 0
        for path in files.values():
            assert not path.exists()
        out = capsys.readouterr().out
        assert MOVED_IN in out
        assert out.index(DAEMON_LINE) < out.index(MOVED_IN)

    def test_a_saved_daemon_with_daemon_settings_deletes_them_too(
        self, fake, aws_dir, browser, files, capsys
    ):
        fake.seed('sso.acme', kind=KIND_SSO, principal=None).provider = {
            'start_url': 'https://acme.awsapps.com/start',
            'sso_region': 'us-east-1',
            'account_id': '111111111111',
            'role_name': 'Dev',
            'allowed_roles': [ACME_PAIRS[0]],
        }
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            ACME,
            'credential_storage = daemon\n',
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert not files['token'].exists()
        assert not files['dev'].exists()
        assert files['prod'].exists()
        assert "Moved sso-session 'acme' into the credential daemon" in (
            capsys.readouterr().out
        )

    def test_the_variable_moves_in_too(
        self, fake, aws_dir, browser, files, capsys
    ):
        write_config(aws_dir, DEV, ACME)
        _, rc = sso_login(
            fake, tty=False, environ={'AWS_CREDENTIAL_STORAGE': 'daemon'}
        )
        assert rc == 0
        assert not files['token'].exists()

    def test_a_no_deletes_nothing(
        self, fake, aws_dir, file_login, files, capsys
    ):
        write_config(aws_dir, DEV, PROD, ACME)
        _, rc = sso_login(fake, answer=False)
        assert rc == 0
        for path in files.values():
            assert path.exists()
        assert 'Moved' not in capsys.readouterr().out

    def test_files_left_without_a_token_are_deleted(
        self, fake, aws_dir, browser, caches, capsys
    ):
        # As after aws sso logout, which keeps the registration.
        token_dir, creds_dir = caches
        registration = registration_file(token_dir)
        role = role_file(creds_dir, '111111111111', 'Dev')
        write_config(aws_dir, DEV, ACME)
        _, rc = sso_login(fake, answer=True)
        assert rc == 0
        assert not registration.exists()
        assert not role.exists()
        assert "Moved sso-session 'acme' into the credential daemon" in (
            capsys.readouterr().out
        )

    def test_no_files_no_move(self, fake, aws_dir, browser, caches, capsys):
        write_config(aws_dir, DEV, ACME)
        _, rc = sso_login(fake, answer=True)
        assert rc == 0
        assert 'Moved' not in capsys.readouterr().out

    def test_the_registration_is_named_with_the_sessions_scopes(
        self, fake, aws_dir, browser, caches
    ):
        token_dir, _ = caches
        token_file(token_dir)
        named = registration_file(token_dir, ['sso:account:access'])
        unscoped = registration_file(token_dir)
        write_config(
            aws_dir,
            DEV,
            ACME,
            'sso_registration_scopes = sso:account:access\n',
        )
        _, rc = sso_login(fake, answer=True)
        assert rc == 0
        assert not named.exists()
        assert unscoped.exists()

    def test_another_sessions_files_stay(self, fake, aws_dir, browser, caches):
        token_dir, creds_dir = caches
        token_file(token_dir)
        other = token_dir / f'{sso_token_cache_key(None, "other")}.json'
        other.write_text('{"accessToken": "x"}')
        other_role = role_file(
            creds_dir, '111111111111', 'Dev', session_name='other'
        )
        write_config(aws_dir, DEV, ACME)
        _, rc = sso_login(fake, answer=True)
        assert rc == 0
        assert other.exists()
        assert other_role.exists()

    def test_a_symlink_is_removed_not_followed(
        self, fake, aws_dir, browser, caches, tmp_path
    ):
        token_dir, _ = caches
        target = tmp_path / 'elsewhere.json'
        target.write_text('keep me')
        link = token_dir / f'{sso_token_cache_key(None, "acme")}.json'
        link.symlink_to(target)
        write_config(aws_dir, DEV, ACME)
        _, rc = sso_login(fake, answer=True)
        assert rc == 0
        assert not os.path.lexists(link)
        assert target.read_text() == 'keep me'

    def test_a_file_that_cant_be_deleted_exits_1(
        self, fake, aws_dir, browser, caches, capsys
    ):
        token_dir, creds_dir = caches
        # A cache folder the CLI can't change.
        stuck = token_file(token_dir)
        role = role_file(creds_dir, '111111111111', 'Dev')
        write_config(aws_dir, DEV, ACME)
        if os.geteuid() == 0:
            pytest.skip('root can delete in a read-only folder')
        token_dir.chmod(0o500)
        try:
            _, rc = sso_login(fake, answer=True)
        finally:
            token_dir.chmod(0o700)
        assert rc == 1
        assert stuck.exists()
        assert not role.exists()
        assert 'credential_daemon = sso.acme' in read_config(aws_dir)
        captured = capsys.readouterr()
        assert (
            "Couldn't delete the SSO token file for sso-session 'acme': "
        ) in captured.err
        assert (
            "Couldn't delete the SSO token file for sso-session 'acme': "
            f"Permission denied. It's still at {stuck}, in plaintext. Delete "
            'it by hand.\n'
        ) in captured.err
        assert captured.out.endswith(
            "Moved sso-session 'acme' into the credential daemon and deleted "
            f'its cached role credentials in {creds_dir}.\n'
        )

    def test_the_token_stays_when_another_file_couldnt_be_deleted(
        self, fake, aws_dir, browser, caches, capsys
    ):
        if os.geteuid() == 0:
            pytest.skip('root can delete in a read-only folder')
        token_dir, creds_dir = caches
        token = token_file(token_dir)
        role = role_file(creds_dir, '111111111111', 'Dev')
        write_config(aws_dir, DEV, ACME)
        creds_dir.chmod(0o500)
        try:
            _, rc = sso_login(fake, answer=True)
        finally:
            creds_dir.chmod(0o700)
        assert rc == 1
        assert role.exists()
        assert token.exists()
        assert (
            "Kept the SSO token file for sso-session 'acme', so the next "
            'sign-in deletes what was left.\n'
        ) in capsys.readouterr().err
        _, rc = sso_login(fake)
        assert rc == 0
        assert not role.exists()
        assert not token.exists()

    def test_the_moved_line_names_only_what_was_deleted(
        self, fake, aws_dir, browser, caches, capsys
    ):
        if os.geteuid() == 0:
            pytest.skip('root can delete in a read-only folder')
        token_dir, creds_dir = caches
        token = token_file(token_dir)
        registration = registration_file(token_dir)
        role_file(creds_dir, '111111111111', 'Dev')
        write_config(aws_dir, DEV, ACME)
        creds_dir.chmod(0o500)
        try:
            _, rc = sso_login(fake, answer=True)
        finally:
            creds_dir.chmod(0o700)
        assert rc == 1
        assert token.exists()
        assert not registration.exists()
        assert capsys.readouterr().out.endswith(
            "Moved sso-session 'acme' into the credential daemon and deleted "
            f'its SSO client registration in {token_dir}.\n'
        )

    @skip_if_header_ends_at_first_bracket
    def test_a_profile_left_on_files_keeps_the_token(
        self, fake, aws_dir, browser, caches, capsys
    ):
        token_dir, creds_dir = caches
        token = token_file(token_dir)
        registration = registration_file(token_dir)
        prod = role_file(creds_dir, '222222222222', 'Admin')
        write_config(
            aws_dir,
            DEV.replace('[profile dev]', '[profile dev]q]'),
            PROD,
            ACME,
        )
        _, rc = sso_login(fake, args=('--profile', 'prod'), answer=True)
        assert rc == 0
        assert token.exists()
        assert registration.exists()
        assert not prod.exists()
        captured = capsys.readouterr()
        assert (
            'Kept the SSO token file and client registration for '
            f"sso-session 'acme' in {token_dir}, because 'dev]q' still uses "
            'them.\n'
        ) in captured.err
        assert (
            "Moved sso-session 'acme' into the credential daemon and deleted "
            f'its cached role credentials in {creds_dir}.\n'
        ) in captured.out

    @skip_if_header_ends_at_first_bracket
    def test_a_kept_registration_alone_is_no_move(
        self, fake, aws_dir, browser, caches, capsys
    ):
        token_dir, _ = caches
        registration = registration_file(token_dir)
        write_config(
            aws_dir,
            DEV.replace('[profile dev]', '[profile dev]q]'),
            PROD,
            ACME,
        )
        _, rc = sso_login(fake, args=('--profile', 'prod'), answer=True)
        assert rc == 0
        assert registration.exists()
        captured = capsys.readouterr()
        assert 'Kept the SSO token file' not in captured.err
        assert 'Moved' not in captured.out

    @skip_if_header_ends_at_first_bracket
    def test_no_kept_note_without_a_token(
        self, fake, aws_dir, browser, caches, capsys
    ):
        _, creds_dir = caches
        prod = role_file(creds_dir, '222222222222', 'Admin')
        write_config(
            aws_dir,
            DEV.replace('[profile dev]', '[profile dev]q]'),
            PROD,
            ACME,
        )
        _, rc = sso_login(fake, args=('--profile', 'prod'), answer=True)
        assert rc == 0
        assert not prod.exists()
        captured = capsys.readouterr()
        assert 'Kept the SSO token file' not in captured.err
        assert "Moved sso-session 'acme' into the credential daemon" in (
            captured.out
        )

    @skip_if_header_ends_at_first_bracket
    def test_each_sign_in_says_the_token_is_kept(
        self, fake, aws_dir, browser, caches, capsys
    ):
        token_dir, _ = caches
        token_file(token_dir)
        write_config(
            aws_dir,
            DEV.replace('[profile dev]', '[profile dev]q]'),
            PROD,
            ACME,
        )
        sso_login(fake, args=('--profile', 'prod'), answer=True)
        capsys.readouterr()
        _, rc = sso_login(fake, args=('--profile', 'prod'))
        assert rc == 0
        captured = capsys.readouterr()
        assert 'Kept the SSO token file' in captured.err
        assert 'Moved' not in captured.out

    @skip_if_header_ends_at_first_bracket
    def test_role_credentials_a_kept_profile_shares_stay(
        self, fake, aws_dir, browser, caches, capsys
    ):
        token_dir, creds_dir = caches
        token_file(token_dir)
        shared = role_file(creds_dir, '222222222222', 'Admin')
        write_config(
            aws_dir,
            PROD.replace('[profile prod]', '[profile dev]q]'),
            PROD,
            ACME,
        )
        _, rc = sso_login(fake, args=('--profile', 'prod'), answer=True)
        assert rc == 0
        assert shared.exists()
        assert (
            f"Kept the cached role credentials in {creds_dir} that 'dev]q' "
            'uses too.\n'
        ) in capsys.readouterr().err

    def test_a_failed_write_deletes_nothing(
        self, fake, aws_dir, browser, files, capsys
    ):
        write_config(aws_dir, DEV, ACME)
        with mock.patch(
            'awscli.customizations.configure.writer.ConfigFileWriter.'
            'update_config',
            side_effect=OSError('disk full'),
        ):
            _, rc = sso_login(fake, answer=True)
        assert rc == 1
        for path in files.values():
            assert path.exists()
        assert 'Moved' not in capsys.readouterr().out


DEV_ON_LOGIN = textwrap.dedent(DEV) + 'credential_daemon = login.dev\n'
SIGNED_OUT_BEFORE = (
    "Signed out of credential 'login.dev', which profile 'dev' used "
    'before.\n'
)
REMOVED_DAEMON_SETTING = (
    "Removed credential_daemon from profile 'dev'; it now uses the SSO "
    'sign-in.\n'
)


REMOVE_DAEMON_SETTING_QUESTION = (
    "\nProfile 'dev' gets its credentials from the credential daemon "
    "(login.dev). Remove credential_daemon so 'dev' uses this SSO sign-in? "
    '(y/n): '
)
KEPT_DAEMON_SETTING_WARNING = (
    "warning: Profile 'dev' still gets its credentials from the credential "
    'daemon (login.dev), not from this SSO sign-in. To use the SSO sign-in, '
    "remove credential_daemon from profile 'dev', or run this command again "
    'and choose to remove it.\n'
)
# login.dev isn't an SSO session, so dev fails with its SSO pair.
KEPT_DAEMON_SETTING_FAILS_WARNING = (
    "warning: Profile 'dev' will fail until you remove credential_daemon or "
    'every setting that starts with sso_ from it, because its credential in '
    "the credential daemon (login.dev) isn't an SSO session. To use the SSO "
    "sign-in, remove credential_daemon from profile 'dev', or run this "
    'command again and choose to remove it.\n'
)


class TestReplaceAnotherCredential:
    def seed_login_dev(self, fake, kind=KIND_LOGIN, tags=None):
        from awscli.customizations.credential_daemon.names import CLI_TAGS

        fake.seed(
            'login.dev',
            kind=kind,
            tags=CLI_TAGS if tags is None else tags,
        )

    @pytest.mark.fake_only
    def test_the_old_credential_is_signed_out(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        self.seed_login_dev(fake)
        write_config(
            aws_dir, DEV_ON_LOGIN, PROD, ACME, 'credential_storage = daemon\n'
        )
        _, rc = sso_login(fake)
        assert rc == 0
        config = read_config(aws_dir)
        assert 'login.dev' not in config
        assert config.count('credential_daemon = sso.acme') == 2
        assert bootstraps(fake)[0]['provider']['allowed_roles'] == ACME_PAIRS
        assert fake.credential('login.dev').status == NO_SESSION
        out = capsys.readouterr().out
        assert out.endswith(SIGNED_OUT_BEFORE)
        assert (
            "Profile 'prod' now gets its credentials from the credential "
            'daemon.\n'
        ) in out

    def test_the_session_is_asked_with_the_signer_listed(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        self.seed_login_dev(fake)
        write_config(aws_dir, DEV_ON_LOGIN, PROD, ACME)
        ask, rc = sso_login(fake, answer=True)
        assert rc == 0
        assert ask.call_args[0][0] == QUESTION
        assert 'credential_daemon = login.dev' not in read_config(aws_dir)
        assert fake.credential('login.dev').status == NO_SESSION

    @pytest.mark.fake_only
    def test_a_no_removes_the_daemon_setting_and_keeps_the_old_credential(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        # login.dev isn't signed out: the customer said no.
        self.seed_login_dev(fake)
        write_config(aws_dir, DEV_ON_LOGIN, PROD, ACME)
        ask, rc = sso_login(fake, answer=False)
        assert rc == 0
        ask.assert_called_once()
        file_login.assert_called_once()
        config = read_config(aws_dir)
        assert 'credential_daemon' not in config
        assert config.startswith(textwrap.dedent(DEV))
        assert fake.credential('login.dev').status == ACTIVE
        assert [m for m, _ in fake.calls if m == 'credential/logout'] == []
        out = capsys.readouterr().out
        assert out.count(REMOVED_DAEMON_SETTING) == 1
        assert 'Signed out' not in out

    @pytest.mark.parametrize(
        'saved, environ',
        [
            pytest.param('credential_storage = file\n', {}, id='saved file'),
            pytest.param('', {'AWS_CREDENTIAL_STORAGE': 'file'}, id='env'),
        ],
    )
    def test_files_without_a_question_also_remove_it(
        self, fake, aws_dir, browser, file_login, capsys, saved, environ
    ):
        self.seed_login_dev(fake)
        write_config(aws_dir, DEV_ON_LOGIN, ACME, saved)
        ask, rc = sso_login(fake, environ=environ)
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert fake.credential('login.dev').status == ACTIVE
        assert REMOVED_DAEMON_SETTING in capsys.readouterr().out

    def test_no_terminal_removes_it_too(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        # With no terminal the sign-in uses files and the daemon setting goes.
        self.seed_login_dev(fake)
        write_config(aws_dir, DEV_ON_LOGIN, ACME)
        ask, rc = sso_login(fake, tty=False)
        assert rc == 0
        ask.assert_not_called()
        config = read_config(aws_dir)
        assert 'credential_daemon' not in config
        assert 'credential_storage' not in config
        assert fake.credential('login.dev').status == ACTIVE
        assert REMOVED_DAEMON_SETTING in capsys.readouterr().out

    def stopped_client(self):
        with FakeCredentialDaemon() as fake:
            client = CredentialDaemonClient(
                socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
            )
        return client

    def not_asked(self, fake, answer, how, capsys):
        """Returns what was printed before the browser."""
        seen = []
        file_login = mock.patch(
            f'{LOGIN}.do_sso_login',
            side_effect=lambda *a, **k: seen.append(capsys.readouterr()),
        )
        args = ('--profile', 'dev')
        client = None
        if how == 'stopped':
            client = self.stopped_client()
        else:
            args += ('--redirect-port', '80')
        with file_login as login:
            ask, rc = sso_login(fake, args=args, answer=answer, client=client)
        login.assert_called_once()
        return ask, rc, seen

    @pytest.mark.parametrize('how', ['stopped', 'port'])
    def test_not_asked_a_yes_removes_the_daemon_setting(
        self, fake, aws_dir, capsys, how
    ):
        self.seed_login_dev(fake)
        write_config(aws_dir, DEV_ON_LOGIN, ACME)
        ask, rc, seen = self.not_asked(fake, True, how, capsys)
        assert rc == 0
        ask.assert_called_once_with(REMOVE_DAEMON_SETTING_QUESTION)
        assert len(seen) == 1
        config = read_config(aws_dir)
        assert 'credential_daemon' not in config
        assert 'credential_storage' not in config
        assert fake.credential('login.dev').status == ACTIVE
        captured = capsys.readouterr()
        assert captured.out.count(REMOVED_DAEMON_SETTING) == 1
        assert 'warning:' not in captured.err

    @pytest.mark.fake_only
    @pytest.mark.parametrize('how', ['stopped', 'port'])
    def test_not_asked_a_no_keeps_the_daemon_setting(
        self, fake, aws_dir, capsys, how
    ):
        self.seed_login_dev(fake)
        write_config(aws_dir, DEV_ON_LOGIN, ACME)
        before = read_config(aws_dir)
        ask, rc, _ = self.not_asked(fake, False, how, capsys)
        assert rc == 0
        ask.assert_called_once_with(REMOVE_DAEMON_SETTING_QUESTION)
        assert read_config(aws_dir) == before
        assert fake.credential('login.dev').status == ACTIVE
        assert [m for m, _ in fake.calls if m == 'credential/logout'] == []
        captured = capsys.readouterr()
        assert 'Removed credential_daemon' not in captured.out
        # A stopped daemon can't list, so the kind is unknown.
        warning = {
            'stopped': KEPT_DAEMON_SETTING_WARNING,
            'port': KEPT_DAEMON_SETTING_FAILS_WARNING,
        }[how]
        assert captured.err.endswith(warning)

    @pytest.mark.fake_only
    def test_a_no_for_an_unlisted_credential_keeps_the_warning(
        self, fake, aws_dir, capsys
    ):
        # The daemon doesn't have login.dev, so its kind is unknown.
        write_config(aws_dir, DEV_ON_LOGIN, ACME)
        ask, rc, _ = self.not_asked(fake, False, 'port', capsys)
        assert rc == 0
        ask.assert_called_once_with(REMOVE_DAEMON_SETTING_QUESTION)
        assert capsys.readouterr().err.endswith(KEPT_DAEMON_SETTING_WARNING)

    @pytest.mark.fake_only
    def test_a_no_keeps_another_sso_session_with_its_warning(
        self, fake, aws_dir, capsys
    ):
        fake.seed('sso.other', kind=KIND_SSO)
        write_config(
            aws_dir,
            textwrap.dedent(DEV) + 'credential_daemon = sso.other\n',
            ACME,
        )
        ask, rc, _ = self.not_asked(fake, False, 'port', capsys)
        assert rc == 0
        ask.assert_called_once_with(
            REMOVE_DAEMON_SETTING_QUESTION.replace('login.dev', 'sso.other')
        )
        assert capsys.readouterr().err.endswith(
            KEPT_DAEMON_SETTING_WARNING.replace('login.dev', 'sso.other')
        )

    def test_ctrl_d_at_the_question_stops_before_anything(
        self, fake, aws_dir, file_login
    ):
        self.seed_login_dev(fake)
        write_config(aws_dir, DEV_ON_LOGIN, ACME)
        before = read_config(aws_dir)
        session = Session(profile='dev')
        storage = CredentialStorage(
            session,
            credential_daemon_client=self.stopped_client(),
            environ={},
            is_tty=lambda: True,
            ask=mock.Mock(side_effect=EOFError),
        )
        flow = SSOStorageFlow(session, storage=storage)
        with pytest.raises(KeyboardInterrupt):
            LoginCommand(session, storage_flow=flow)([], GLOBALS)
        file_login.assert_not_called()
        assert read_config(aws_dir) == before

    def test_the_port_note_comes_before_the_question(
        self, fake, aws_dir, capsys
    ):
        self.seed_login_dev(fake)
        write_config(aws_dir, DEV_ON_LOGIN, ACME)
        order = []
        ask = mock.Mock(
            side_effect=lambda prompt: order.extend(
                [capsys.readouterr().err, prompt]
            )
            or True
        )
        session = Session(profile='dev')
        client = CredentialDaemonClient(
            socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
        )
        storage = CredentialStorage(
            session,
            credential_daemon_client=client,
            environ={},
            is_tty=lambda: True,
            ask=ask,
        )
        flow = SSOStorageFlow(
            session,
            storage=storage,
            sign_in=SSOSignIn(session, client=client),
        )
        with mock.patch(f'{LOGIN}.do_sso_login'):
            rc = LoginCommand(session, storage_flow=flow)(
                ['--redirect-port', '80'], GLOBALS
            )
        assert rc == 0
        assert order == [PORT_80_NOTE, REMOVE_DAEMON_SETTING_QUESTION]

    def test_no_terminal_is_not_asked_and_removes_it(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        self.seed_login_dev(fake)
        write_config(aws_dir, DEV_ON_LOGIN, ACME)
        ask, rc = sso_login(
            fake,
            args=('--profile', 'dev', '--redirect-port', '80'),
            tty=False,
            client=self.stopped_client(),
        )
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert REMOVED_DAEMON_SETTING in capsys.readouterr().out

    @pytest.mark.parametrize(
        'how',
        [
            'answer yes',
            'answer no',
            'saved daemon',
            'variable',
            'stopped',
            'no terminal',
            'default profile',
            'listed',
        ],
    )
    def test_a_daemon_setting_in_the_credentials_file_is_refused_first(
        self, fake, aws_dir, browser, file_login, how
    ):
        # "stopped" is the run that asks "Remove credential_daemon?" for a
        # setting in the config file.
        profile = 'default' if how == 'default profile' else 'dev'
        if how == 'listed':
            self.seed_login_dev(fake)
        saved = (
            'credential_storage = daemon\n' if how == 'saved daemon' else ''
        )
        header = '[default]' if profile == 'default' else '[profile dev]'
        write_config(
            aws_dir, DEV.replace('[profile dev]', header), ACME, saved
        )
        (aws_dir / 'credentials').write_text(
            f'[{profile}]\ncredential_daemon = login.dev\n'
        )
        before = read_config(aws_dir)
        stopped = how in ('stopped', 'no terminal')
        ask = mock.Mock(return_value=how != 'answer no')
        with pytest.raises(ConfigurationError) as e:
            sso_login(
                fake,
                args=() if profile == 'default' else ('--profile', 'dev'),
                ask=ask,
                tty=how != 'no terminal',
                environ=(
                    {'AWS_CREDENTIAL_STORAGE': 'file'}
                    if how == 'variable'
                    else None
                ),
                client=self.stopped_client() if stopped else None,
            )
        path = os.environ['AWS_SHARED_CREDENTIALS_FILE']
        used = (
            f'credential daemon (login.dev, set by credential_daemon in '
            f'{path} [{profile}])'
        )
        if how == 'listed':
            head = (
                "Profile 'dev' would fail with this SSO sign-in, because its "
                f"credential in the {used} isn't an SSO session"
            )
        else:
            head = f"Profile '{profile}' gets its credentials from the {used}"
        assert str(e.value) == (
            f"{head}, so aws sso login didn't sign in. Nothing was changed. "
            'To use the SSO sign-in, remove credential_daemon from profile '
            f"'{profile}' and run this command again, or sign in with another "
            'profile.'
        )
        ask.assert_not_called()
        file_login.assert_not_called()
        browser.assert_not_called()
        assert fake.credential('sso.acme') is None
        assert read_config(aws_dir) == before
        if how == 'listed':
            assert fake.credential('login.dev').status == ACTIVE

    def test_the_sessions_own_name_in_the_credentials_file_signs_in(
        self, fake, aws_dir, browser, file_login
    ):
        # Nothing to remove: the sign-in keeps the name.
        write_config(aws_dir, DEV, ACME, 'credential_storage = daemon\n')
        (aws_dir / 'credentials').write_text(
            '[dev]\ncredential_daemon = sso.acme\n'
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert fake.credential('sso.acme') is not None

    def test_a_no_keeps_another_profiles_daemon_setting(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        # dev2 still names login.dev, which stays signed in.
        self.seed_login_dev(fake)
        write_config(
            aws_dir,
            DEV_ON_LOGIN,
            '[profile dev2]\ncredential_daemon = login.dev\n',
            ACME,
        )
        _, rc = sso_login(fake, answer=False)
        assert rc == 0
        config = read_config(aws_dir)
        assert config.count('credential_daemon = login.dev') == 1
        assert config.endswith(
            '[profile dev2]\ncredential_daemon = login.dev\n'
            + textwrap.dedent(ACME)
            + 'credential_storage = file\n'
        )
        assert fake.credential('login.dev').status == ACTIVE
        assert capsys.readouterr().out.count(REMOVED_DAEMON_SETTING) == 1

    def test_files_with_the_sessions_own_daemon_setting_move_it_out(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        fake.seed('sso.acme', kind=KIND_SSO, principal=None, tags=CLI_TAGS)
        write_config(
            aws_dir,
            DEV,
            'credential_daemon = sso.acme\n',
            PROD,
            ACME,
            'credential_storage = file\n',
        )
        ask, rc = sso_login(fake, answer=False)
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert ('credential/logout', {'credential': 'sso.acme'}) in (
            fake.calls
        )
        out = capsys.readouterr().out
        assert 'Removed credential_daemon' not in out
        assert MOVED_OUT in out

    def test_one_another_profile_names_is_kept(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        self.seed_login_dev(fake)
        write_config(
            aws_dir,
            DEV_ON_LOGIN,
            '[profile dev2]\ncredential_daemon = login.dev\n',
            ACME,
            'credential_storage = daemon\n',
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert fake.credential('login.dev').status == ACTIVE
        assert 'credential_daemon = sso.acme' in read_config(aws_dir)
        captured = capsys.readouterr()
        assert 'Signed out' not in captured.out
        assert captured.err.endswith(
            "Kept credential 'login.dev' in the credential daemon, because "
            "'dev2' still uses it.\n"
        )

    def test_access_keys_are_kept(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        # The daemon has no sign-in to clear for keys.
        self.seed_login_dev(fake, kind=KIND_IAM_USER)
        write_config(
            aws_dir, DEV_ON_LOGIN, ACME, 'credential_storage = daemon\n'
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert fake.credential('login.dev') is not None
        assert capsys.readouterr().err.endswith(
            "Kept credential 'login.dev' in the credential daemon: it isn't "
            "a sign-in, and the CLI doesn't remove it.\n"
        )

    @pytest.mark.parametrize(
        'tags, tail',
        [
            (None, ' aws sso logout signs it out.'),
            ({}, ''),
        ],
    )
    def test_another_sso_session_is_kept(
        self, fake, aws_dir, browser, file_login, capsys, tags, tail
    ):
        self.seed_login_dev(fake, kind=KIND_SSO, tags=tags)
        write_config(
            aws_dir, DEV_ON_LOGIN, ACME, 'credential_storage = daemon\n'
        )
        _, rc = sso_login(fake)
        assert rc == 0
        assert fake.credential('login.dev').status == ACTIVE
        assert capsys.readouterr().err.endswith(
            "Kept credential 'login.dev' in the credential daemon: it's "
            f'another SSO session.{tail}\n'
        )

    def test_one_already_gone_says_nothing(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        write_config(
            aws_dir, DEV_ON_LOGIN, ACME, 'credential_storage = daemon\n'
        )
        _, rc = sso_login(fake)
        assert rc == 0
        captured = capsys.readouterr()
        assert 'Signed out' not in captured.out
        assert 'login.dev' not in captured.err

    @pytest.mark.fake_only
    def test_a_failed_sign_out_exits_1_and_names_it(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        self.seed_login_dev(fake)
        write_config(
            aws_dir, DEV_ON_LOGIN, ACME, 'credential_storage = daemon\n'
        )
        fake.fail_next('credential/logout', 'INTERNAL', 'Storage is locked')
        _, rc = sso_login(fake)
        assert rc == 1
        assert 'credential_daemon = sso.acme' in read_config(aws_dir)
        assert fake.credential('login.dev').status == ACTIVE
        assert capsys.readouterr().err.endswith(
            "Profile 'dev' no longer uses credential 'login.dev', but it "
            "wasn't signed out: Storage is locked (INTERNAL). Run "
            "'aws logout --all' to sign it out.\n"
        )

    def test_the_profile_is_written_last_so_a_failed_write_retries(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        self.seed_login_dev(fake)
        write_config(
            aws_dir, DEV_ON_LOGIN, PROD, ACME, 'credential_storage = daemon\n'
        )
        _, rc = self.sign_in_with_failing_writer(fake, fail_at=2)
        assert rc == 1
        assert fake.credential('login.dev').status == ACTIVE
        err = capsys.readouterr().err
        assert (
            "Written so far: profile 'prod'. Sign in again to finish." in err
        )
        assert 'aws logout --all' not in err
        assert 'credential_daemon = login.dev' in read_config(aws_dir)
        _, rc = sso_login(fake)
        assert rc == 0
        assert fake.credential('login.dev').status == NO_SESSION

    @pytest.mark.fake_only
    def test_an_untagged_credential_left_signed_in_names_no_command(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        # aws logout --all signs out only what the CLI tagged.
        self.seed_login_dev(fake, tags={})
        write_config(
            aws_dir, DEV_ON_LOGIN, ACME, 'credential_storage = daemon\n'
        )
        fake.fail_next('credential/logout', 'INTERNAL', 'Storage is locked')
        _, rc = sso_login(fake)
        assert rc == 1
        assert capsys.readouterr().err.endswith(
            "Profile 'dev' no longer uses credential 'login.dev', but it "
            "wasn't signed out: Storage is locked (INTERNAL).\n"
        )

    @pytest.mark.parametrize(
        'kind, tags, note',
        [
            (
                KIND_LOGIN,
                None,
                "Credential 'login.dev' is still in the credential daemon "
                "and no profile uses it. To sign it out, run 'aws logout "
                "--all'.",
            ),
            (
                KIND_LOGIN,
                {},
                "Credential 'login.dev' is still in the credential daemon "
                'and no profile uses it.',
            ),
            (KIND_IAM_USER, None, None),
            (KIND_SSO, None, None),
        ],
    )
    def test_the_note_after_a_write_that_wrote_the_profile(
        self, fake, aws_dir, kind, tags, note
    ):
        # aws configure sso writes the profile first, so the step never runs.
        from awscli.customizations.credential_daemon.storage.values import (
            ConfigSection,
            ConfigSectionKind,
        )
        from awscli.customizations.sso.credential_daemon import (
            SignOutReplaced,
        )

        self.seed_login_dev(fake, kind=kind, tags=tags)
        write_config(aws_dir, DEV, ACME)
        session = Session()
        client = CredentialDaemonClient(
            socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
        )
        step = SignOutReplaced(session, 'dev', 'login.dev', client=client)
        dev = ConfigSection(ConfigSectionKind.PROFILE, 'dev')
        assert step.write_failed_note([dev]) == note
        assert step.write_failed_note([]) is None

    def test_a_write_that_fails_before_the_profile_says_sign_in_again(
        self, fake, aws_dir, browser, file_login, capsys
    ):
        self.seed_login_dev(fake)
        write_config(
            aws_dir, DEV_ON_LOGIN, PROD, ACME, 'credential_storage = daemon\n'
        )
        _, rc = self.sign_in_with_failing_writer(fake, fail_at=1)
        assert rc == 1
        err = capsys.readouterr().err
        assert 'Nothing was written. Sign in again to finish.' in err
        assert "aws logout --all" not in err

    def sign_in_with_failing_writer(self, fake, fail_at):
        from awscli.customizations.configure.writer import ConfigFileWriter

        real = ConfigFileWriter()
        calls = []

        def update_config(values, path):
            calls.append(values['__section__'])
            if len(calls) == fail_at:
                raise OSError(28, 'No space left on device')
            real.update_config(values, path)

        writer = mock.Mock(update_config=update_config)
        session = Session(profile='dev')
        client = CredentialDaemonClient(
            socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
        )
        flow = SSOStorageFlow(
            session,
            storage=CredentialStorage(
                session,
                credential_daemon_client=client,
                environ={},
                is_tty=lambda: True,
                ask=mock.Mock(),
            ),
            sign_in=SSOSignIn(session, client=client),
            config_writer=writer,
        )
        rc = LoginCommand(session, storage_flow=flow)([], GLOBALS)
        return flow, rc


OLD_ON_LOGIN = textwrap.dedent(OLD) + 'credential_daemon = login.old\n'
OLD_REMOVE_DAEMON_SETTING_QUESTION = (
    "\nProfile 'old' gets its credentials from the credential daemon "
    "(login.old). Remove credential_daemon so 'old' uses this SSO sign-in? "
    '(y/n): '
)
OLD_REMOVED_DAEMON_SETTING = (
    "Removed credential_daemon from profile 'old'; it now uses the SSO "
    'sign-in.\n'
)
OLD_KEPT_DAEMON_SETTING_WARNING = KEPT_DAEMON_SETTING_FAILS_WARNING.replace(
    "'dev'", "'old'"
).replace('login.dev', 'login.old')
LEGACY_READER_NOTE = (
    "Signed in with files: profile 'tok' on the SSO sign-in for "
    'https://acme.awsapps.com/start reads the SSO token from '
    "~/.aws/sso/cache, which the credential daemon doesn't serve.\n"
)

# A session its config keeps on files, with the signer's credential_daemon
# naming another credential.
FORCED_FILES = {
    'scopes': (
        (DEV_ON_LOGIN, ACME, SCOPES),
        'dev',
        'login.dev',
        REMOVE_DAEMON_SETTING_QUESTION,
        REMOVED_DAEMON_SETTING,
        KEPT_DAEMON_SETTING_FAILS_WARNING,
        SCOPES_NOTE,
    ),
    'token reader': (
        (DEV_ON_LOGIN, CI, ACME),
        'dev',
        'login.dev',
        REMOVE_DAEMON_SETTING_QUESTION,
        REMOVED_DAEMON_SETTING,
        KEPT_DAEMON_SETTING_FAILS_WARNING,
        TOKEN_READER_NOTE,
    ),
    'legacy token reader': (
        (OLD_ON_LOGIN, TOK),
        'old',
        'login.old',
        OLD_REMOVE_DAEMON_SETTING_QUESTION,
        OLD_REMOVED_DAEMON_SETTING,
        OLD_KEPT_DAEMON_SETTING_WARNING,
        LEGACY_READER_NOTE,
    ),
}


def signs_in(note):
    assert note.startswith('Signed in with files: ')
    return 'Signs in with files: ' + note[len('Signed in with files: ') :]


class TestForcedFilesReplaceAnotherCredential:
    def seed_case(self, fake, aws_dir, case):
        from awscli.customizations.credential_daemon.names import CLI_TAGS

        configs, signer, old, *_ = FORCED_FILES[case]
        fake.seed(old, kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(aws_dir, *configs)
        return signer, old

    def sign_in(self, fake, signer, capsys, answer=None, **kwargs):
        seen = []
        login = mock.patch(
            f'{LOGIN}.do_sso_login',
            side_effect=lambda *a, **k: seen.append(capsys.readouterr()),
        )
        with login as file_login:
            ask, rc = sso_login(
                fake, args=('--profile', signer), answer=answer, **kwargs
            )
        file_login.assert_called_once()
        return ask, rc, seen

    @pytest.mark.fake_only
    @pytest.mark.parametrize('case', list(FORCED_FILES))
    def test_a_yes_removes_the_daemon_setting(
        self, fake, aws_dir, capsys, case
    ):
        signer, old = self.seed_case(fake, aws_dir, case)
        _, _, question, removed, _, _ = FORCED_FILES[case][1:]
        ask, rc, seen = self.sign_in(fake, signer, capsys, answer=True)
        assert rc == 0
        ask.assert_called_once_with(question)
        assert len(seen) == 1
        config = read_config(aws_dir)
        assert 'credential_daemon' not in config
        assert 'credential_storage' not in config
        assert bootstraps(fake) == []
        assert fake.credential(old).status == ACTIVE
        captured = capsys.readouterr()
        assert captured.out.count(removed) == 1
        assert 'warning:' not in captured.err

    @pytest.mark.fake_only
    @pytest.mark.parametrize('case', list(FORCED_FILES))
    def test_a_no_keeps_the_daemon_setting(self, fake, aws_dir, capsys, case):
        signer, old = self.seed_case(fake, aws_dir, case)
        _, _, question, _, kept, _ = FORCED_FILES[case][1:]
        before = read_config(aws_dir)
        ask, rc, _ = self.sign_in(fake, signer, capsys, answer=False)
        assert rc == 0
        ask.assert_called_once_with(question)
        assert read_config(aws_dir) == before
        assert fake.credential(old).status == ACTIVE
        assert [m for m, _ in fake.calls if m == 'credential/logout'] == []
        captured = capsys.readouterr()
        assert 'Removed credential_daemon' not in captured.out
        assert captured.err.endswith(kept)

    @pytest.mark.parametrize('case', list(FORCED_FILES))
    @pytest.mark.parametrize('stdout_tty', [True, False])
    def test_the_files_note_comes_before_the_question(
        self, fake, aws_dir, capsys, case, stdout_tty
    ):
        # The note prints first, on the question's stream (stderr when
        # stdout is redirected), and not again after the sign-in.
        signer, _ = self.seed_case(fake, aws_dir, case)
        question, removed, note = (
            FORCED_FILES[case][3],
            FORCED_FILES[case][4],
            FORCED_FILES[case][6],
        )
        order = []

        def ask(prompt):
            out, err = capsys.readouterr()
            order.extend([out if stdout_tty else err, prompt])
            assert 'with files' not in (err if stdout_tty else out)
            return True

        with (
            mock.patch(f'{LOGIN}.do_sso_login'),
            mock.patch(f'{ASK_MODULE}.is_a_tty', return_value=stdout_tty),
        ):
            session = Session(profile=signer)
            client = CredentialDaemonClient(
                socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
            )
            storage = CredentialStorage(
                session,
                credential_daemon_client=client,
                environ={},
                is_tty=lambda: True,
                ask=ask,
            )
            flow = SSOStorageFlow(
                session,
                storage=storage,
                sign_in=SSOSignIn(session, client=client),
            )
            rc = LoginCommand(session, storage_flow=flow)([], GLOBALS)
        assert rc == 0
        assert order == [signs_in(note), question]
        out = capsys.readouterr().out
        assert 'with files' not in out
        assert removed in out

    @pytest.mark.parametrize('case', list(FORCED_FILES))
    def test_no_terminal_removes_it(self, fake, aws_dir, capsys, case):
        signer, old = self.seed_case(fake, aws_dir, case)
        removed = FORCED_FILES[case][4]
        ask, rc, _ = self.sign_in(fake, signer, capsys, tty=False)
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert fake.credential(old).status == ACTIVE
        assert capsys.readouterr().out.count(removed) == 1

    @pytest.mark.parametrize(
        'case, saved, environ',
        [
            pytest.param(
                'scopes',
                'credential_storage = file\n',
                {},
                id='scopes saved file',
            ),
            pytest.param(
                'token reader',
                'credential_storage = file\n',
                {},
                id='token reader saved file',
            ),
            pytest.param(
                'scopes',
                '',
                {'AWS_CREDENTIAL_STORAGE': 'file'},
                id='scopes env file',
            ),
            pytest.param(
                'legacy token reader',
                '',
                {'AWS_CREDENTIAL_STORAGE': 'file'},
                id='legacy env file',
            ),
        ],
    )
    def test_files_the_customer_chose_remove_it_without_asking(
        self, fake, aws_dir, capsys, case, saved, environ
    ):
        signer, old = self.seed_case(fake, aws_dir, case)
        if saved:
            with open(aws_dir / 'config', 'a') as f:
                f.write(saved)
        removed = FORCED_FILES[case][4]
        ask, rc, _ = self.sign_in(fake, signer, capsys, environ=environ)
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert fake.credential(old).status == ACTIVE
        assert capsys.readouterr().out.count(removed) == 1

    def test_a_legacy_saved_file_removes_it_without_asking(
        self, fake, aws_dir, capsys
    ):
        from awscli.customizations.credential_daemon.names import CLI_TAGS

        fake.seed('login.old', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(aws_dir, OLD_ON_LOGIN, 'credential_storage = file\n', TOK)
        ask, rc, _ = self.sign_in(fake, 'old', capsys)
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert capsys.readouterr().out.count(OLD_REMOVED_DAEMON_SETTING) == 1


class TestForcedFilesReplaceSavedAnswers:
    def seed(self, fake, aws_dir, *configs):
        from awscli.customizations.credential_daemon.names import CLI_TAGS

        fake.seed('login.dev', kind=KIND_LOGIN, tags=CLI_TAGS)
        write_config(aws_dir, DEV_ON_LOGIN, ACME, SCOPES, *configs)

    def test_a_no_with_a_saved_daemon_keeps_the_daemon_setting_and_saves_file(
        self, fake, aws_dir, file_login, capsys
    ):
        # The session's daemon still changes to file; only dev's daemon
        # setting stays.
        self.seed(fake, aws_dir, 'credential_storage = daemon\n')
        with mock.patch(f'{ASK_MODULE}.is_a_tty', return_value=True):
            ask, rc = sso_login(fake, answer=False)
        assert rc == 0
        ask.assert_called_once_with(REMOVE_DAEMON_SETTING_QUESTION)
        config = read_config(aws_dir)
        assert 'credential_daemon = login.dev' in config
        assert config.endswith(SCOPES + 'credential_storage = file\n')
        captured = capsys.readouterr()
        assert captured.out.count(signs_in(SCOPES_NOTE)) == 1
        assert SCOPES_NOTE not in captured.out
        assert SCOPES_CHANGED in captured.out
        assert captured.err.endswith(KEPT_DAEMON_SETTING_FAILS_WARNING)

    def test_the_variable_saying_daemon_is_asked_and_saves_nothing(
        self, fake, aws_dir, file_login, capsys
    ):
        self.seed(fake, aws_dir)
        ask, rc = sso_login(
            fake, answer=True, environ={'AWS_CREDENTIAL_STORAGE': 'daemon'}
        )
        assert rc == 0
        ask.assert_called_once_with(REMOVE_DAEMON_SETTING_QUESTION)
        config = read_config(aws_dir)
        assert 'credential_daemon' not in config
        assert 'credential_storage' not in config

    def test_a_saved_file_under_the_variable_saying_daemon_isnt_asked(
        self, fake, aws_dir, file_login, capsys
    ):
        self.seed(fake, aws_dir, 'credential_storage = file\n')
        ask, rc = sso_login(fake, environ={'AWS_CREDENTIAL_STORAGE': 'daemon'})
        assert rc == 0
        ask.assert_not_called()
        assert 'credential_daemon' not in read_config(aws_dir)
        assert REMOVED_DAEMON_SETTING in capsys.readouterr().out

    def test_an_invalid_saved_value_is_asked(
        self, fake, aws_dir, file_login, capsys
    ):
        self.seed(fake, aws_dir, 'credential_storage = flie\n')
        ask, rc = sso_login(fake, answer=True)
        assert rc == 0
        ask.assert_called_once_with(REMOVE_DAEMON_SETTING_QUESTION)
