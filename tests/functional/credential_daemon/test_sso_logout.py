# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import contextlib
import json
import os
import socket
from argparse import Namespace

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.exceptions import (
    CredentialDaemonConnectionError,
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
    CredentialDaemonRequestRejectedError,
    CredentialDaemonTimeoutError,
    EndpointConnectionError,
    InvalidConfigError,
)

from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.model import (
    CredentialRow,
    LogoutResult,
)
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.sso.logout import LogoutCommand
from tests import mock
from tests.functional.credential_daemon.sso_helpers import (
    START_HINT_TEXT,
)
from tests.utils.credential_daemon import (
    ACTIVE,
    KIND_IAM_USER,
    KIND_LOGIN,
    KIND_SSO,
    NO_SESSION,
    FakeCredentialDaemon,
)
from tests.utils.credential_daemon.timeouts import SCRIPTED_CALL_TIMEOUT

LOGOUT = 'awscli.customizations.sso.logout'
SSO_PROFILE = {
    'sso_session': 'acme',
    'sso_account_id': '111111111111',
    'sso_role_name': 'Admin',
    'credential_daemon': 'acme',
}
# An sso-session on files, which may still have a session in the credential
# daemon.
FILE_SSO_SESSION = {
    'x': {
        'sso_start_url': 'https://x.awsapps.com/start',
        'sso_region': 'us-east-1',
    }
}


def sso_profiles(*names):
    """admin, and a profile on an sso-session of each name that names its
    credential, as aws sso login leaves them."""
    profiles = {'admin': SSO_PROFILE}
    for name in names:
        profiles[f'on-{name}'] = {
            'sso_session': name,
            'sso_account_id': '111111111111',
            'sso_role_name': 'Admin',
            'credential_daemon': name,
        }
    return profiles


# Every test: the sweeps must never reach the real ~/.aws, whose path the
# sso commands read when they're imported.
@pytest.fixture(autouse=True)
def caches(tmp_path):
    token_dir = tmp_path / 'sso-cache'
    creds_dir = tmp_path / 'cli-cache'
    token_dir.mkdir()
    creds_dir.mkdir()
    with (
        mock.patch(f'{LOGOUT}.SSO_TOKEN_DIR', str(token_dir)),
        mock.patch(f'{LOGOUT}.AWS_CREDS_CACHE_DIR', str(creds_dir)),
    ):
        yield token_dir, creds_dir


def sso_logout(socket_path, profiles=None, client=None, sso_sessions=None):
    session = mock.Mock()
    if profiles is None:
        profiles = sso_profiles('globex', 'initech')
    session.full_config = {
        'profiles': profiles,
        'sso_sessions': sso_sessions or {},
    }
    session.get_config_variable.return_value = '/nonexistent/aws-file'
    command = LogoutCommand(
        session,
        credential_daemon_client=client
        or CredentialDaemonClient(
            socket_path=socket_path, timeout=SCRIPTED_CALL_TIMEOUT
        ),
    )
    return command._run_main(Namespace(), Namespace(verify_ssl=None))


def test_clears_the_clis_sso_sessions_whatever_their_names(
    fake, caches, capsys
):
    # The CLI's tags say which are its own, and the source which are SSO
    # sessions, whether or not the config still names them.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.seed('globex', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.seed('custom', tags=dict(CLI_TAGS, team='pay'), kind=KIND_SSO)
    fake.seed('login.odd', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.seed('theirs', kind=KIND_SSO, principal=None)
    fake.seed('other', tags={'created-by': 'another-tool'}, kind=KIND_SSO)
    assert sso_logout(fake.socket_path, sso_profiles('globex')) == 0
    assert ('credential/list', {'tags': CLI_TAGS}) in fake.calls
    for name in ('acme', 'globex', 'custom', 'login.odd'):
        assert fake.credential(name).status == NO_SESSION
    for name in ('theirs', 'other'):
        assert fake.credential(name).status == ACTIVE
        assert ('credential/logout', {'credential': name}) not in fake.calls
    assert capsys.readouterr().out == (
        'Signed out of 4 SSO sessions in the credential daemon.\n'
    )


def test_clears_expired_sso_sessions(fake, caches, capsys):
    # An expired session may still hold a refresh token.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.expire('acme')
    assert sso_logout(fake.socket_path) == 0
    assert ('credential/logout', {'credential': 'acme'}) in fake.calls
    assert fake.credential('acme').status == NO_SESSION
    assert 'Signed out of 1 SSO session in' in capsys.readouterr().out


def test_clears_credential_daemon_when_the_portal_cant_be_reached(
    fake, caches
):
    token_dir, _ = caches
    (token_dir / 'a.json').write_text(
        json.dumps({'accessToken': 'tok', 'region': 'us-east-1'})
    )
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    session = mock.Mock()
    session.full_config = {'profiles': {'admin': SSO_PROFILE}}
    session.get_config_variable.return_value = '/nonexistent/aws-file'
    session.create_client.return_value.logout.side_effect = (
        EndpointConnectionError(endpoint_url='https://portal.sso')
    )
    command = LogoutCommand(
        session,
        credential_daemon_client=CredentialDaemonClient(
            socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
        ),
    )
    with pytest.raises(EndpointConnectionError):
        command._run_main(Namespace(), Namespace(verify_ssl=None))
    assert fake.credential('acme').status == NO_SESSION


def test_leaves_other_credentials_alone(fake, caches, capsys):
    # Another tool's SSO session, and the CLI's aws login session.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.seed('theirs', kind=KIND_SSO, principal=None)
    fake.seed('dev', tags=CLI_TAGS, kind=KIND_LOGIN)
    sso_logout(fake.socket_path)
    assert fake.credential('acme').status == NO_SESSION
    assert fake.credential('theirs').status == ACTIVE
    assert fake.credential('dev').status == ACTIVE
    assert 'Signed out of 1 SSO session in' in capsys.readouterr().out


def test_doesnt_touch_an_aws_login_session(fake, caches):
    # The same list kind, and names or profiles that look like SSO: the
    # source decides.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.seed('dev', tags=CLI_TAGS, kind=KIND_LOGIN)
    fake.seed('ci', tags=CLI_TAGS, kind=KIND_IAM_USER)
    assert {row['kind'] for row in fake.list_rows()} == {'session_credentials'}
    profiles = sso_profiles('dev', 'ci')
    assert sso_logout(fake.socket_path, profiles) == 0
    assert fake.credential('acme').status == NO_SESSION
    assert fake.credential('dev').status == ACTIVE
    assert fake.credential('ci').status == ACTIVE
    cleared = [
        p['credential'] for m, p in fake.calls if m == 'credential/logout'
    ]
    assert cleared == ['acme']


def test_a_refused_logout_is_skipped(fake, caches, capsys):
    # The credential daemon refuses to sign it out
    # (LOGOUT_UNSUPPORTED_SOURCE), and the rest are still signed out.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.seed('globex', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
    )
    logout = client.logout

    def refuse_globex(name):
        if name == 'globex':
            raise CredentialDaemonRequestRejectedError(
                error_msg='no sign-in to log out of',
                code='LOGOUT_UNSUPPORTED_SOURCE',
            )
        return logout(name)

    client.logout = refuse_globex
    assert sso_logout(fake.socket_path, client=client) == 0
    assert fake.credential('acme').status == NO_SESSION
    assert fake.credential('globex').status == ACTIVE
    captured = capsys.readouterr()
    assert 'Signed out of 1 SSO session in' in captured.out
    assert captured.err == ''


def test_an_already_signed_out_session_isnt_counted(fake, caches, capsys):
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.seed('old', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    real_logout = CredentialDaemonClient.logout

    def logout(client, name):
        result = real_logout(client, name)
        return LogoutResult(False, 'none') if name == 'old' else result

    with mock.patch.object(CredentialDaemonClient, 'logout', logout):
        assert sso_logout(fake.socket_path, sso_profiles('old')) == 0
    assert 'Signed out of 1 SSO session in' in capsys.readouterr().out


def test_a_reply_without_signed_out_is_an_error(fake, caches, capsys):
    # As for aws logout, credsd always sends signed_out as true or false, so
    # a reply without it is one the CLI can't read, never a sign-out.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    real_call = CredentialDaemonClient._call

    def call(client, method, *args, **kwargs):
        result = real_call(client, method, *args, **kwargs)
        if method == 'credential/logout':
            result = {k: v for k, v in result.items() if k != 'signed_out'}
        return result

    with mock.patch.object(CredentialDaemonClient, '_call', call):
        assert sso_logout(fake.socket_path) != 0
    captured = capsys.readouterr()
    assert 'Signed out' not in captured.out
    assert 'Traceback' not in captured.err
    assert "sign-out reply the CLI can't read" in captured.err


def test_still_deletes_the_token_files(fake, caches):
    token_dir, creds_dir = caches
    (token_dir / 'token.json').write_text(json.dumps({'accessToken': 'x'}))
    (creds_dir / 'creds.json').write_text(json.dumps({'ProviderType': 'sso'}))
    sso_logout(fake.socket_path)
    assert list(token_dir.iterdir()) == []
    assert list(creds_dir.iterdir()) == []


def test_nothing_to_sign_out_of(fake, caches, capsys):
    fake.seed(
        'acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None, status=NO_SESSION
    )
    sso_logout(fake.socket_path)
    assert capsys.readouterr().out == ''
    assert [m for m, _ in fake.calls if m == 'credential/logout'] == []


def test_credential_daemon_not_running_with_a_credential_daemon_profile(
    caches, sock_dir, capsys
):
    path = str(sock_dir / 'missing.sock')
    rc = sso_logout(path, {'admin': SSO_PROFILE})
    assert rc == 1
    assert capsys.readouterr().err == (
        "SSO sessions in the credential daemon weren't cleared: "
        "The credential daemon isn't running: can't connect to "
        f"{path}: No such file or directory. "
        f"{START_HINT_TEXT} Then run 'aws sso logout' again.\n"
    )


def test_control_characters_are_stripped_from_the_socket_path(
    caches, sock_dir, capsys
):
    path = str(sock_dir / 'missing\x1b[2K.sock')
    assert sso_logout(path, {'admin': SSO_PROFILE}) == 1
    err = capsys.readouterr().err
    assert '\x1b' not in err
    assert f'to {sock_dir}/missing[2K.sock: No such file' in err
    assert err.endswith(
        f" {START_HINT_TEXT} Then run 'aws sso logout' again.\n"
    )


def test_credential_daemon_timeout_gets_the_start_hint(fake, caches, capsys):
    # The SEP counts a timeout as NOT_RUNNING.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    with mock.patch.object(
        CredentialDaemonClient,
        'list_credentials',
        side_effect=CredentialDaemonTimeoutError(
            error_msg='The credential daemon didn\'t respond in time.'
        ),
    ):
        rc = sso_logout(fake.socket_path, {'admin': SSO_PROFILE})
    assert rc == 1
    assert fake.credential('acme').status == ACTIVE
    assert capsys.readouterr().err == (
        "SSO sessions in the credential daemon weren't cleared: "
        "The credential daemon didn't respond in time. "
        f"{START_HINT_TEXT} Then run 'aws sso logout' again.\n"
    )


def test_credential_daemon_timeout_mid_way_gets_the_start_hint(
    fake, caches, capsys
):
    for name in ('acme', 'globex'):
        fake.seed(name, tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
    )
    logout = client.logout

    def slow_after_acme(name):
        if name != 'acme':
            raise CredentialDaemonTimeoutError(
                error_msg='The credential daemon didn\'t respond in time.'
            )
        return logout(name)

    client.logout = slow_after_acme
    rc = sso_logout(fake.socket_path, client=client)
    assert rc == 1
    assert capsys.readouterr().err == (
        "SSO session 'globex' in the credential daemon wasn't "
        "cleared: The credential daemon didn't respond in time. "
        f"{START_HINT_TEXT} Then run 'aws sso logout' again.\n"
    )


def test_clears_them_when_the_config_names_no_sso_session(
    fake, caches, capsys
):
    # Such as after the profiles were removed or moved back to files.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    assert sso_logout(fake.socket_path, {'dev': {'region': 'us-west-2'}}) == 0
    assert fake.credential('acme').status == NO_SESSION
    assert capsys.readouterr().out == (
        'Signed out of 1 SSO session in the credential daemon.\n'
    )


def test_credential_daemon_not_running_without_credential_daemon_profiles(
    caches, sock_dir, capsys
):
    rc = sso_logout(
        str(sock_dir / 'missing.sock'),
        {'admin': {'sso_session': 'x'}},
        sso_sessions=FILE_SSO_SESSION,
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('', '')


def test_doesnt_dial_where_the_credential_daemon_doesnt_run(caches, capsys):
    # Such as Windows, whatever AWS_CREDENTIAL_DAEMON_SOCKET says: nothing
    # looks the socket up.
    session = mock.Mock()
    session.full_config = {
        'profiles': {'admin': {'sso_session': 'x'}},
        'sso_sessions': FILE_SSO_SESSION,
    }
    session.get_config_variable.return_value = '/nonexistent/aws-file'
    command = LogoutCommand(session)
    with (
        mock.patch(
            'botocore.credential_daemon.host.Host.runs_credential_daemon',
            return_value=False,
        ),
        mock.patch(
            'botocore.credential_daemon.client.default_socket_path',
            side_effect=InvalidConfigError(error_msg='not a pipe'),
        ),
        mock.patch(
            'awscli.customizations.credential_daemon.command.command_client'
        ) as command_client,
    ):
        rc = command._run_main(Namespace(), Namespace(verify_ssl=None))
    assert rc == 0
    command_client.assert_not_called()
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('', '')


@pytest.mark.parametrize(
    'socket_error',
    [None, InvalidConfigError(error_msg='not a pipe')],
    ids=['no-socket-variable', 'invalid-socket-variable'],
)
def test_warns_about_daemon_sso_profiles_where_it_doesnt_run(
    caches, capsys, socket_error
):
    # A config copied from a Mac, as for aws logout --all: signing out
    # can't succeed here, so it's a warning and exit 0, with no dial,
    # whatever AWS_CREDENTIAL_DAEMON_SOCKET says.
    session = mock.Mock()
    session.full_config = {
        'profiles': {
            'admin': {'sso_session': 'x', 'credential_daemon': 'sso.x'},
            'legacy': {
                'sso_start_url': 'https://d-1.awsapps.com/start',
                'credential_daemon': 'sso.d-1',
            },
            'keys': {'credential_daemon': 'keys.keys'},
        },
        'sso_sessions': FILE_SSO_SESSION,
    }
    session.get_config_variable.return_value = '/nonexistent/aws-file'
    command = LogoutCommand(session)
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            mock.patch(
                'botocore.credential_daemon.host.Host.runs_credential_daemon',
                return_value=False,
            )
        )
        command_client = stack.enter_context(
            mock.patch(
                'awscli.customizations.credential_daemon.command.'
                'command_client'
            )
        )
        if socket_error is not None:
            stack.enter_context(
                mock.patch(
                    'botocore.credential_daemon.client.default_socket_path',
                    side_effect=socket_error,
                )
            )
        rc = command._run_main(Namespace(), Namespace(verify_ssl=None))
    assert rc == 0
    command_client.assert_not_called()
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == (
        '',
        "warning: profiles 'admin' and 'legacy' use the credential daemon, "
        "which isn't available on this platform; their credentials can't "
        "be cleared here.\n",
    )


def test_a_home_link_to_nothing_without_credential_daemon_profiles(
    caches, tmp_path, monkeypatch, capsys
):
    # What other users have after an uninstall, or a container that
    # mounts ~/.aws but not the socket.
    aws_dir = tmp_path / '.aws'
    aws_dir.mkdir(mode=0o700)
    (aws_dir / 'credential-daemon.sock').symlink_to(tmp_path / 'gone')
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('AWS_CREDENTIAL_DAEMON_SOCKET', raising=False)
    rc = sso_logout(
        None,
        {'admin': {'sso_session': 'x'}},
        sso_sessions=FILE_SSO_SESSION,
        client=CredentialDaemonClient(timeout=SCRIPTED_CALL_TIMEOUT),
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ('', '')


def test_a_failed_clear_names_the_session_left_and_keeps_going(
    fake, caches, capsys
):
    for name in ('acme', 'globex', 'initech'):
        fake.seed(name, tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
    )
    logout = client.logout

    def fail_on_globex(name):
        if name == 'globex':
            raise CredentialDaemonError(
                error_msg='The credential daemon is busy'
            )
        return logout(name)

    client.logout = fail_on_globex
    rc = sso_logout(fake.socket_path, client=client)
    assert rc == 1
    assert fake.credential('acme').status == NO_SESSION
    assert fake.credential('globex').status == ACTIVE
    assert fake.credential('initech').status == NO_SESSION
    captured = capsys.readouterr()
    assert captured.out == (
        'Signed out of 2 SSO sessions in the credential daemon.\n'
    )
    assert captured.err == (
        "SSO session 'globex' in the credential daemon wasn't "
        "cleared: The credential daemon is busy. Run 'aws sso logout' again.\n"
    )


def test_credential_daemon_gone_mid_way_names_every_session_left(
    fake, caches, capsys
):
    for name in ('acme', 'globex', 'initech'):
        fake.seed(name, tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
    )
    logout = client.logout
    calls = []

    def gone_after_acme(name):
        calls.append(name)
        if name != 'acme':
            raise CredentialDaemonNotRunningError(
                error_msg='The credential daemon isn\'t running.'
            )
        return logout(name)

    client.logout = gone_after_acme
    rc = sso_logout(fake.socket_path, client=client)
    assert rc == 1
    # Stops asking once the credential daemon is gone.
    assert calls == ['acme', 'globex']
    captured = capsys.readouterr()
    assert captured.out == (
        'Signed out of 1 SSO session in the credential daemon.\n'
    )
    assert captured.err == (
        "SSO sessions 'globex', 'initech' in the credential daemon "
        "weren't cleared: The credential daemon isn't running. "
        f"{START_HINT_TEXT} Then run 'aws sso logout' again.\n"
    )


def test_lists_with_the_commands_own_client(fake, caches):
    # The list has the same timeout as every other call, not a shorter one.
    client = CredentialDaemonClient(socket_path=fake.socket_path)
    with mock.patch.object(
        client, 'list_credentials', wraps=client.list_credentials
    ) as list_credentials:
        sso_logout(fake.socket_path, client=client)
    list_credentials.assert_called_once_with(tags=CLI_TAGS)


def test_a_hung_credential_daemon_without_credential_daemon_profiles_warns(
    fake, caches, capsys
):
    # Something is on the socket, so it may hold sessions no profile names,
    # as for aws logout --all: a warning, since no profile uses it.
    with mock.patch.object(
        CredentialDaemonClient,
        'list_credentials',
        side_effect=CredentialDaemonTimeoutError(
            error_msg='The credential daemon timed out'
        ),
    ):
        rc = sso_logout(
            fake.socket_path,
            {'admin': {'sso_session': 'x'}},
            sso_sessions=FILE_SSO_SESSION,
        )
    assert rc == 0
    assert capsys.readouterr().err == (
        "warning: SSO sessions in the credential daemon weren't checked: "
        'The credential daemon timed out. No profile uses it. '
        f"{START_HINT_TEXT} Then run 'aws sso logout' again to clear them.\n"
    )


def test_a_stopped_credential_daemon_without_credential_daemon_profiles_warns(
    caches, sock_dir, capsys
):
    # The socket file is still there, but nothing accepts on it.
    path = str(sock_dir / 's.sock')
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.close()
    rc = sso_logout(
        path, {'admin': {'sso_session': 'x'}}, sso_sessions=FILE_SSO_SESSION
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert err.startswith(
        "warning: SSO sessions in the credential daemon weren't checked: "
        "The credential daemon isn't running"
    )
    assert err.endswith("'aws sso logout' again to clear them.\n")


def test_a_stopped_credential_daemon_with_a_credential_daemon_profile_exits_1(
    caches, sock_dir, capsys
):
    path = str(sock_dir / 's.sock')
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.close()
    rc = sso_logout(path, {'admin': SSO_PROFILE})
    assert rc == 1
    assert capsys.readouterr().err.startswith(
        "SSO sessions in the credential daemon weren't cleared: "
        "The credential daemon isn't running"
    )


def test_only_an_sso_profile_in_the_daemon_makes_a_stopped_one_an_error(
    caches, sock_dir, capsys
):
    # An aws login profile in the credential daemon isn't aws sso logout's:
    # a stopped credential daemon is a warning, as with no profile.
    path = str(sock_dir / 's.sock')
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.close()
    rc = sso_logout(path, {'dev': {'credential_daemon': 'login.dev'}})
    assert rc == 0
    assert capsys.readouterr().err.startswith(
        "warning: SSO sessions in the credential daemon weren't checked: "
    )


def test_an_unknown_profile_fails_before_anything(fake, caches):
    # aws --profile typo sso logout: ProfileNotFound, exit 255, as any
    # command; no file is deleted and nothing is signed out.
    from botocore.exceptions import ProfileNotFound

    token_dir, _ = caches
    token = token_dir / 'token.json'
    token.write_text(json.dumps({'accessToken': 'x'}))
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    session = mock.Mock()
    session.full_config = {'profiles': {'admin': dict(SSO_PROFILE)}}
    session.get_scoped_config.side_effect = ProfileNotFound(profile='typo')
    command = LogoutCommand(
        session,
        credential_daemon_client=CredentialDaemonClient(
            socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
        ),
    )
    with pytest.raises(ProfileNotFound):
        command._run_main(Namespace(), Namespace(verify_ssl=None))
    assert token.exists()
    assert fake.calls == []
    assert fake.credential('acme').status == ACTIVE


def test_ctrl_c_in_the_file_sweep_signs_nothing_out(fake, caches):
    token_dir, _ = caches
    (token_dir / 'token.json').write_text(json.dumps({'accessToken': 'x'}))
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    with mock.patch(f'{LOGOUT}.os.remove', side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            sso_logout(fake.socket_path, {'admin': SSO_PROFILE})
    assert fake.credential('acme').status == ACTIVE


def test_the_config_is_not_changed(fake, caches):
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    session = mock.Mock()
    session.full_config = {'profiles': {'admin': dict(SSO_PROFILE)}}
    command = LogoutCommand(
        session,
        credential_daemon_client=CredentialDaemonClient(
            socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
        ),
    )
    with mock.patch(
        'awscli.customizations.configure.writer.ConfigFileWriter.update_config'
    ) as update:
        assert command._run_main(Namespace(), Namespace(verify_ssl=None)) == 0
    update.assert_not_called()
    assert fake.credential('acme').status == NO_SESSION


def test_a_hung_credential_daemon_with_a_credential_daemon_profile_exits_1(
    fake, caches, capsys
):
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    with mock.patch.object(
        CredentialDaemonClient,
        'list_credentials',
        side_effect=CredentialDaemonConnectionError(error_msg='timed out'),
    ):
        rc = sso_logout(fake.socket_path, {'admin': SSO_PROFILE})
    assert rc == 1
    assert fake.credential('acme').status == ACTIVE
    assert capsys.readouterr().err == (
        "SSO sessions in the credential daemon weren't cleared: timed out. "
        "Run 'aws sso logout' again.\n"
    )


def test_control_characters_are_stripped_from_names(fake, caches, capsys):
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, timeout=SCRIPTED_CALL_TIMEOUT
    )
    rows = [
        {
            'credential': 'acme\x1b[2K',
            'kind': 'session_credentials',
            'source': 'aws_idc_sso',
            'status': 'active',
            'tags': CLI_TAGS,
        }
    ]

    def fail(name):
        raise CredentialDaemonError(error_msg='The credential daemon is busy')

    client.logout = fail
    # No valid credential name has control characters, so the list is
    # patched in.
    with mock.patch.object(
        CredentialDaemonClient,
        'list_credentials',
        return_value=[CredentialRow.from_wire(row) for row in rows],
    ):
        rc = sso_logout(
            fake.socket_path, {'admin': SSO_PROFILE}, client=client
        )
    assert rc == 1
    assert capsys.readouterr().err == (
        "SSO session 'acme[2K' in the credential daemon wasn't "
        "cleared: The credential daemon is busy. Run 'aws sso logout' again.\n"
    )


def test_a_failed_list_is_a_warning_without_credential_daemon_profiles(
    fake, caches, capsys
):
    # The credential daemon may hold sessions no profile names, so it's a
    # warning, as for aws logout --all.
    fake.fail_next(
        'credential/list', 'INTERNAL', 'The credential daemon is busy'
    )
    rc = sso_logout(
        fake.socket_path,
        {'admin': {'sso_session': 'x'}},
        sso_sessions=FILE_SSO_SESSION,
    )
    assert rc == 0
    assert capsys.readouterr().err == (
        "warning: SSO sessions in the credential daemon weren't checked: "
        'The credential daemon is busy (INTERNAL). No profile uses it. Run '
        "'aws sso logout' again to clear them.\n"
    )


def test_a_failed_list_exits_1_with_a_credential_daemon_profile(
    fake, caches, capsys
):
    fake.fail_next(
        'credential/list', 'INTERNAL', 'The credential daemon is busy'
    )
    rc = sso_logout(fake.socket_path, {'admin': SSO_PROFILE})
    assert rc == 1
    assert capsys.readouterr().err == (
        "SSO sessions in the credential daemon weren't cleared: "
        'The credential daemon is busy (INTERNAL). Run '
        "'aws sso logout' again.\n"
    )


class _MalformedListCredentialDaemon(FakeCredentialDaemon):
    def _list(self, params):
        return {'credentials': None}


@pytest.mark.parametrize(
    'profiles, expected_rc, expected_err',
    [
        (
            {'admin': {'sso_session': 'x'}},
            0,
            "warning: SSO sessions in the credential daemon weren't checked: ",
        ),
        (
            {'admin': SSO_PROFILE},
            1,
            "SSO sessions in the credential daemon weren't cleared: ",
        ),
    ],
    ids=['no-daemon-profile', 'daemon-profile'],
)
def test_a_malformed_list_reply(
    caches, capsys, profiles, expected_rc, expected_err
):
    with _MalformedListCredentialDaemon() as fake:
        rc = sso_logout(
            fake.socket_path, profiles, sso_sessions=FILE_SSO_SESSION
        )
    assert rc == expected_rc
    assert capsys.readouterr().err.startswith(expected_err)


def test_with_a_hung_daemon_an_undeletable_file_still_raises(
    fake, caches, capsys
):
    # The file sweep is upstream's: a file it can't delete raises, as
    # before, once the credential daemon part has run.
    token_dir, _ = caches
    stuck = token_dir / 'stuck.json'
    stuck.write_text(json.dumps({'accessToken': 'x'}))
    hung = mock.patch.object(
        CredentialDaemonClient,
        'list_credentials',
        side_effect=CredentialDaemonTimeoutError(error_msg='Timed out.'),
    )
    undeletable = mock.patch(
        f'{LOGOUT}.os.remove',
        side_effect=PermissionError(13, 'Permission denied'),
    )
    with hung, undeletable, pytest.raises(PermissionError):
        sso_logout(
            fake.socket_path,
            {'admin': {'sso_session': 'x'}},
            sso_sessions=FILE_SSO_SESSION,
        )
    assert stuck.exists()
    err = capsys.readouterr().err
    assert "SSO sessions in the credential daemon weren't checked" in err


def test_with_a_hung_daemon_the_files_are_still_removed(fake, caches, capsys):
    token_dir, _ = caches
    token = token_dir / 'token.json'
    token.write_text(json.dumps({'accessToken': 'x'}))
    with mock.patch.object(
        CredentialDaemonClient,
        'list_credentials',
        side_effect=CredentialDaemonTimeoutError(error_msg='Timed out.'),
    ):
        rc = sso_logout(
            fake.socket_path,
            {'admin': {'sso_session': 'x'}},
            sso_sessions=FILE_SSO_SESSION,
        )
    assert rc == 0
    assert not token.exists()
    assert "weren't checked: Timed out." in capsys.readouterr().err


def test_config_that_doesnt_validate_is_a_warning(fake, caches, capsys):
    # credsd refuses credential/list until the caller's configuration
    # validates again, so the sessions are left, not "none found". No
    # profile uses the credential daemon, so it's a warning.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.set_config_invalid('bad tag key')
    rc = sso_logout(
        fake.socket_path,
        {'admin': {'sso_session': 'x'}},
        sso_sessions=FILE_SSO_SESSION,
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert err.startswith(
        "warning: SSO sessions in the credential daemon weren't checked: "
        'caller configuration does not validate: bad tag key; fix it, then '
        'run: creds revalidate (CONFIG_INVALID). No profile uses it.'
    )
    assert 'Traceback' not in err
    assert fake.credential('acme').status == ACTIVE


def test_unreadable_list_rows_are_skipped(fake, caches, capsys):
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    list_credentials = CredentialDaemonClient.list_credentials

    def with_unreadable_rows(client, tags=None):
        unreadable = [
            'not a row',
            {'kind': 'session_credentials', 'status': ACTIVE},
        ]
        return [
            *map(CredentialRow.from_wire, unreadable),
            *list_credentials(client, tags=tags),
        ]

    # The list goes through the command's client, the one sso_logout
    # makes.
    with mock.patch.object(
        CredentialDaemonClient, 'list_credentials', with_unreadable_rows
    ):
        rc = sso_logout(fake.socket_path, {'admin': SSO_PROFILE})
    assert rc == 0
    assert fake.credential('acme').status == NO_SESSION
    assert capsys.readouterr().err == ''


def test_an_undeletable_file_still_clears_credential_daemon(
    fake, caches, capsys
):
    # The file sweep's error is raised after the credential daemon is
    # cleared, as upstream raises it: it names the file.
    token_dir, _ = caches
    stuck = token_dir / 'stuck.json'
    stuck.write_text(json.dumps({'accessToken': 'x'}))
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)

    def deny_stuck(path):
        raise PermissionError(13, 'Permission denied', path)

    with mock.patch(f'{LOGOUT}.os.remove', side_effect=deny_stuck):
        with pytest.raises(PermissionError, match='stuck.json'):
            sso_logout(fake.socket_path, {'admin': SSO_PROFILE})
    assert stuck.exists()
    assert fake.credential('acme').status == NO_SESSION
    assert capsys.readouterr().out == (
        'Signed out of 1 SSO session in the credential daemon.\n'
    )


def test_a_session_removed_since_the_listing_isnt_counted(
    fake, caches, capsys
):
    # Not a failure, but this command didn't sign it out, so it isn't
    # counted, as in aws logout --all.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.seed('globex', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.fail_next('credential/logout', 'CREDENTIAL_NOT_FOUND')
    assert sso_logout(fake.socket_path) == 0
    assert fake.credential('globex').status == NO_SESSION
    captured = capsys.readouterr()
    assert captured.out == (
        'Signed out of 1 SSO session in the credential daemon.\n'
    )
    assert captured.err == ''


@pytest.mark.parametrize('source', ['unsupported', 'aws_roles_anywhere'])
def test_other_sources_are_left_alone(fake, caches, capsys, source):
    # Only SSO sessions are signed out, even with the CLI's tags.
    fake.seed('other', tags=CLI_TAGS, kind=source)
    assert sso_logout(fake.socket_path) == 0
    assert fake.credential('other').status == ACTIVE
    assert 'credential/logout' not in [m for m, _ in fake.calls]
    captured = capsys.readouterr()
    assert 'Signed out of' not in captured.out
    assert captured.err == ''


def test_stays_on_the_daemon_it_listed(caches):
    # The list and the clears all go to one daemon,
    # even if the lookup finds another socket partway through.
    with FakeCredentialDaemon() as listed, FakeCredentialDaemon() as other:
        listed.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
        other.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
        paths = [listed.socket_path]

        def lookup():
            path = paths[-1]
            paths.append(other.socket_path)
            return path

        session = mock.Mock()
        session.full_config = {'profiles': {'admin': SSO_PROFILE}}
        session.get_config_variable.return_value = '/nonexistent/aws-file'
        command = LogoutCommand(session)
        with mock.patch(
            'botocore.credential_daemon.client.default_socket_path', lookup
        ):
            code = command._run_main(Namespace(), Namespace(verify_ssl=None))
        assert code == 0
        assert listed.credential('acme').status == NO_SESSION
        assert other.credential('acme').status == ACTIVE
        assert other.calls == []


def test_clears_an_older_profiles_start_url_credential(fake, caches, capsys):
    # A move back to files dropped credential_daemon, but the clear failed,
    # and the CLI said to run aws sso logout.
    url = 'https://legacy.awsapps.com/start'
    name = 'sso.legacy.awsapps.com-start-1a2b3c4d'
    fake.seed(name, tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.seed('unnamed', kind=KIND_SSO, principal=None)
    profiles = {
        'old': {
            'sso_start_url': url,
            'sso_region': 'us-east-1',
            'sso_account_id': '111111111111',
            'sso_role_name': 'Admin',
        }
    }
    assert sso_logout(fake.socket_path, profiles) == 0
    assert fake.credential(name).status == NO_SESSION
    assert fake.credential('unnamed').status == ACTIVE
    assert capsys.readouterr().out == (
        'Signed out of 1 SSO session in the credential daemon.\n'
    )


@pytest.mark.parametrize('provider', ['ended', 'token_rejected'])
def test_no_warning_when_sso_took_the_sign_out(fake, caches, capsys, provider):
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    if provider != 'ended':
        fake.set_sso_logout(provider)
    assert sso_logout(fake.socket_path) == 0
    captured = capsys.readouterr()
    assert 'Signed out of 1 SSO session in' in captured.out
    assert captured.err == ''


def test_no_warning_for_a_local_only_sign_out(fake, caches, capsys):
    # credsd says local_only for an SSO credential with no token left.
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    with mock.patch.object(
        CredentialDaemonClient,
        'logout',
        return_value=LogoutResult(True, 'local_only'),
    ):
        assert sso_logout(fake.socket_path) == 0
    captured = capsys.readouterr()
    assert 'Signed out of 1 SSO session in' in captured.out
    assert captured.err == ''


def test_warns_when_sso_didnt_end_the_session(fake, caches, capsys):
    fake.seed('acme', tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.credential('acme').provider['start_url'] = (
        'https://acme.awsapps.com/start'
    )
    fake.set_sso_logout(
        'failed', access_token_expires_at='2026-11-19T18:00:00Z'
    )
    # Signed out here all the same, so the exit code is 0.
    assert sso_logout(fake.socket_path) == 0
    assert fake.credential('acme').status == NO_SESSION
    captured = capsys.readouterr()
    assert 'Signed out of 1 SSO session in' in captured.out
    assert captured.err == (
        "warning: signed out of 'acme' in the credential daemon, but SSO "
        "didn't end its session, which may still be live. To end it, sign "
        'out at https://acme.awsapps.com/start. The access token stays '
        'valid until 2026-11-19T18:00:00Z; the SSO session may last '
        'longer.\n'
    )


def test_warns_once_for_each_session_sso_didnt_end(fake, caches, capsys):
    for name in ('acme', 'globex'):
        fake.seed(name, tags=CLI_TAGS, kind=KIND_SSO, principal=None)
    fake.set_sso_logout('failed', access_token_expires_at=None)
    assert sso_logout(fake.socket_path) == 0
    captured = capsys.readouterr()
    assert 'Signed out of 2 SSO sessions in' in captured.out
    lines = captured.err.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("warning: signed out of 'acme' ")
    assert lines[1].startswith("warning: signed out of 'globex' ")
    assert 'access token' not in captured.err


def test_an_untrusted_socket_without_credential_daemon_profiles_warns(
    fake, caches, capsys
):
    fake.seed('acme', kind=KIND_SSO, principal=None)
    fake.calls.clear()
    with mock.patch(
        'botocore.credential_daemon.trust._peer_uid',
        return_value=os.geteuid() + 4242,
    ):
        rc = sso_logout(
            fake.socket_path,
            {'admin': {'sso_session': 'x'}},
            sso_sessions=FILE_SSO_SESSION,
        )
    # No profile uses the credential daemon, so it's a warning.
    assert rc == 0
    err = capsys.readouterr().err
    # Only the trust error, which says which check failed: running it
    # again gives the same answer.
    assert err.startswith(
        "warning: SSO sessions in the credential daemon weren't checked: "
    )
    assert f'runs as uid {os.geteuid() + 4242}' in err
    assert err.endswith('No profile uses it.\n')
    assert START_HINT_TEXT not in err
    assert fake.calls == []
