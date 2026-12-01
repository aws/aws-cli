# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import re
import socket
import sys
import textwrap
from argparse import Namespace

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.exceptions import CredentialDaemonError
from botocore.session import Session

from awscli.customizations.configure.configure import ConfigureCommand
from awscli.customizations.configure.credential_daemon_keys import (
    KeysImport,
    TypedKeys,
)
from awscli.customizations.configure.importer import ConfigureImportCommand
from awscli.customizations.configure.set import ConfigureSetCommand
from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.errorhandler import construct_cli_error_handlers_chain
from awscli.testutils import create_clidriver
from tests import mock
from tests.functional.credential_daemon.advice_helpers import cli_session
from tests.utils.credential_daemon import KIND_IAM_USER, KIND_SSO
from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT

GLOBALS = Namespace(
    region=None, endpoint_url=None, verify_ssl=None, connect_timeout=None
)
NEW_ID = 'AKIAI44QH8DHBEXAMPLE'
NEW_SECRET = 'je7MtGbClwBF/2Zp9Utk/h3yCo8nvbEXAMPLEKEY'
ACME = (
    '[sso-session acme]\n'
    'sso_start_url = https://acme.awsapps.com/start\n'
    'sso_region = us-east-1\n'
)
DEV = (
    '[profile dev]\n'
    'sso_session = acme\n'
    'sso_account_id = 111111111111\n'
    'sso_role_name = Dev\n'
    'credential_daemon = sso.acme\n'
)
DEV_ON_FILES = DEV + 'credential_storage = file\n'
# A legacy SSO profile, with the start URL in the profile.
LEGACY_DEV = (
    '[profile dev]\n'
    'sso_start_url = https://acme.awsapps.com/start\n'
    'sso_region = us-east-1\n'
    'sso_account_id = 111111111111\n'
    'sso_role_name = Dev\n'
    'credential_daemon = sso.acme\n'
)
WRITES = ('credential/bootstrap', 'credential/tag', 'credential/delete')
MFA_INPUT = 'awscli.customizations.configure.mfalogin.compat_input'

# sso.acme in the credential daemon; sso.acme missing; credential_storage =
# file next to the pointer.
# credential_process next to the SSO settings: credential_daemon still signs
# the profile in through SSO.
WITH_PROCESS = DEV + 'credential_process = /bin/false\n'
# Another profile's keys.
OTHER_KEYS = DEV.replace('sso.acme', 'keys.ci')
STATES = [
    pytest.param(DEV, True, id='listed'),
    pytest.param(DEV, False, id='missing'),
    pytest.param(DEV_ON_FILES, True, id='credential_storage file'),
    pytest.param(LEGACY_DEV, False, id='legacy missing'),
    pytest.param(WITH_PROCESS, True, id='credential_process listed'),
    pytest.param(WITH_PROCESS, False, id='credential_process missing'),
    pytest.param(OTHER_KEYS, False, id='another profile keys'),
]


@pytest.fixture(autouse=True)
def no_metadata(monkeypatch):
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')


@pytest.fixture
def home(home_aws_dir):
    # Not readable by others, so there's no permissions warning.
    (home_aws_dir / 'credentials').chmod(0o600)
    return home_aws_dir


def given(fake, home, profile, listed):
    (home / 'config').write_text(profile + ACME)
    if listed:
        fake.seed('sso.acme', kind=KIND_SSO)
    return fake.list_rows()


def read(home, name):
    return (home / name).read_text()


def storage(session, fake, ask):
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
    )
    return client, CredentialStorage(
        session,
        credential_daemon_client=client,
        environ={},
        is_tty=lambda: True,
        ask=ask,
    )


def run(session, command, args):
    try:
        return command(args, GLOBALS)
    except Exception as e:
        return construct_cli_error_handlers_chain(session).handle_exception(
            e, stdout=sys.stdout, stderr=sys.stderr
        )


class Prompter:
    def get_value(self, current_value, config_name, prompt_text=''):
        return {
            'aws_access_key_id': NEW_ID,
            'aws_secret_access_key': NEW_SECRET,
        }.get(config_name)


def configure(fake, ask):
    session = Session(profile='dev')
    client, store = storage(session, fake, ask)
    command = ConfigureCommand(
        session,
        prompter=Prompter(),
        keys=TypedKeys(session, storage=store, client=client),
    )
    with mock.patch(
        'awscli.customizations.configure.configure.maybe_prompt_agent_toolkit'
    ):
        return run(session, command, [])


def configure_set(fake, ask):
    session = Session(profile='dev')
    rc = run(
        session, ConfigureSetCommand(session), ['aws_access_key_id', NEW_ID]
    )
    if rc:
        return rc
    return run(
        session,
        ConfigureSetCommand(session),
        ['aws_secret_access_key', NEW_SECRET],
    )


def configure_import(fake, ask):
    session = Session()
    client, store = storage(session, fake, ask)
    command = ConfigureImportCommand(
        session,
        out_stream=sys.stdout,
        keys=KeysImport(session, storage=store, client=client),
    )
    text = (
        'User name,Access key ID,Secret access key\n'
        f'dev,{NEW_ID},{NEW_SECRET}\n'
    )
    return run(session, command, ['--csv', text])


class TestKeysForAnSsoProfile:
    """Keys typed for an SSO profile with an account and a role go to the
    files, as before, when its credential_daemon names something other than
    its own keys. The pointer and the sign-in stay, and nothing is said."""

    @pytest.mark.parametrize('profile,listed', STATES)
    @pytest.mark.parametrize(
        'command', [configure, configure_set, configure_import]
    )
    def test_the_keys_go_to_the_files(
        self, fake, home, capsys, daemon_env, profile, listed, command
    ):
        rows = given(fake, home, profile, listed)
        ask = mock.Mock(side_effect=AssertionError('asked'))
        capsys.readouterr()
        rc = command(fake, ask)
        out = capsys.readouterr()
        assert rc == 0
        assert out.err == ''
        assert 'credential daemon' not in out.out
        assert read(home, 'config') == profile + ACME
        assert read(home, 'credentials') == (
            f'[dev]\naws_access_key_id = {NEW_ID}\n'
            f'aws_secret_access_key = {NEW_SECRET}\n'
        )
        assert [m for m, _ in fake.calls if m in WRITES] == []
        assert fake.list_rows() == rows
        if not listed:
            return
        # The profile still signs in through sso.acme: the keys in the
        # files aren't used while credential_daemon is there.
        fake.calls.clear()
        credentials = cli_session(profile='dev').get_credentials()
        frozen = credentials.get_frozen_credentials()
        assert credentials.method == 'credential-daemon'
        assert frozen.access_key != NEW_ID
        [get] = [p for m, p in fake.calls if m == 'credential/get']
        assert (get['credential'], get['account_id'], get['role_name']) == (
            'sso.acme',
            '111111111111',
            'Dev',
        )

    def test_a_missing_sign_in_still_wins_over_the_keys(
        self, fake, home, daemon_env
    ):
        # With sso.acme missing, the provider still uses credential_daemon
        # and fails, rather than falling back to the keys in the files.
        given(fake, home, DEV, False)
        configure(fake, mock.Mock(side_effect=AssertionError('asked')))
        assert NEW_SECRET in read(home, 'credentials')
        with pytest.raises(CredentialDaemonError):
            cli_session(profile='dev').get_credentials()

    def test_its_own_keys_are_replaced_as_before(
        self, fake, home, capsys, daemon_env
    ):
        # credential_daemon = keys.dev names the profile's own keys, so
        # aws configure replaces them in the credential daemon, which asks
        # for an approval first, rather than writing the files.
        profile = DEV.replace('sso.acme', 'keys.dev')
        (home / 'config').write_text(profile + ACME)
        fake.seed('keys.dev', kind=KIND_IAM_USER, tags=CLI_TAGS)
        capsys.readouterr()
        rc = configure(fake, mock.Mock(side_effect=AssertionError('asked')))
        assert rc == 253
        assert 'Replacing keys.dev needs approval.' in capsys.readouterr().err
        assert read(home, 'credentials') == ''
        assert read(home, 'config') == profile + ACME


class TestMfaLoginOnAnSsoProfile:
    """aws configure mfa-login on an SSO profile pointed at its sign-in is
    refused: the credential daemon starts MFA sessions only for access
    keys. Run as before, it would call GetSessionToken with the SSO role's
    credentials, which STS refuses."""

    def mfa_login(self, capsys):
        capsys.readouterr()
        with mock.patch(MFA_INPUT, side_effect=['123456']) as typed:
            rc = create_clidriver().main(
                ['configure', 'mfa-login', '--profile', 'dev']
            )
        err = capsys.readouterr().err.strip()
        message = re.sub(
            r'^aws: \[ERROR\]: An error occurred \(\w+\): ', '', err
        )
        return rc, typed, message

    @pytest.mark.parametrize('profile', [DEV, DEV_ON_FILES])
    def test_a_listed_sign_in_is_refused(
        self, fake, home, capsys, daemon_env, profile
    ):
        given(fake, home, profile, True)
        rc, typed, message = self.mfa_login(capsys)
        assert rc == 253
        typed.assert_not_called()
        assert message.startswith(
            'mfa-login starts MFA sessions only for access keys in the '
            'credential daemon. '
        )
        assert 'aws sso login' in message
        assert read(home, 'config') == profile + ACME
        assert read(home, 'credentials') == ''
        assert [m for m, _ in fake.calls if m == 'credential/login'] == []

    def test_a_missing_sign_in_is_refused(
        self, fake, home, capsys, daemon_env
    ):
        given(fake, home, DEV, False)
        rc, typed, message = self.mfa_login(capsys)
        assert rc == 253
        typed.assert_not_called()
        assert message.startswith(
            "The credential daemon has no credential named 'sso.acme' for "
            "profile 'dev'."
        )
        assert read(home, 'config') == DEV + ACME
        assert read(home, 'credentials') == ''
