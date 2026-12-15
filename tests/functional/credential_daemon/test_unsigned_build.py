# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import contextlib
import os
import socket
import struct
import sys
import textwrap

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.credential_daemon import trust
from botocore.credential_daemon.transport import SocketChecks
from botocore.exceptions import CredentialDaemonUntrustedSocketError
from botocore.session import Session

from awscli.alias import AliasLoader
from awscli.customizations.configure.exportcreds import (
    ConfigureExportCredentialsCommand,
)
from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.testutils import BaseAWSHelpOutputTest, create_clidriver
from tests import mock
from tests.functional.credential_daemon.test_untrusted_socket import (
    COMMANDS,
    CONFIG,
    snapshot,
)
from tests.utils.credential_daemon import KIND_IAM_USER, KIND_LOGIN

FLAG = '--trust-unsigned-credential-daemon-build'
WARNING = (
    'warning: the credential daemon at /var/run/credsd/credsd.sock is an '
    "unsigned build; its code signature isn't checked. For everyday use, "
    "install the signed release with 'aws configure credential-daemon "
    "install'.\n"
)
NOT_SIGNED_ERROR = (
    "The credential daemon at /var/run/credsd/credsd.sock isn't the signed "
    "release. To install the signed release, run 'aws configure "
    "credential-daemon install'. To use this unsigned build anyway, run the "
    f'command again with {FLAG}.'
)
ELSEWHERE_ERROR_START = (
    f'{FLAG} only applies to the credential daemon at '
    '/var/run/credsd/credsd.sock. The daemon at '
)
RECURSION_VAR = ConfigureExportCredentialsCommand._RECURSION_VAR
UNTRUSTED_TAIL = "isn't trusted, so nothing was sent to it"
# errSecCSReqFailed: the peer's code doesn't meet the requirement.
UNSIGNED = -67050


@pytest.fixture
def fake(fake):
    fake.seed('login.dev', kind=KIND_LOGIN)
    fake.seed('keys.moving', kind=KIND_IAM_USER)
    fake.calls.clear()
    return fake


def _machine(supported):
    # A machine install has a release for, or one it hasn't.
    if sys.platform == 'darwin':
        return 'arm64' if supported else 'x86_64'
    return 'x86_64' if supported else 'armv7l'


@pytest.fixture(autouse=True)
def install_has_a_release():
    # The messages here include the install advice, as on every CI host.
    with mock.patch('platform.machine', return_value=_machine(True)):
        yield


@pytest.fixture
def aws_dir(sock_dir, monkeypatch):
    # A short HOME, so ~/.aws/credential-daemon.sock fits in sun_path.
    tmp_path = sock_dir
    monkeypatch.setenv('HOME', str(tmp_path))
    aws_dir = tmp_path / '.aws'
    aws_dir.mkdir()
    monkeypatch.setenv('AWS_CONFIG_FILE', str(aws_dir / 'config'))
    monkeypatch.setenv(
        'AWS_SHARED_CREDENTIALS_FILE', str(aws_dir / 'credentials')
    )
    monkeypatch.setenv('AWS_LOGIN_CACHE_DIRECTORY', str(tmp_path / 'login'))
    (aws_dir / 'config').write_text(textwrap.dedent(CONFIG))
    (aws_dir / 'credentials').write_text('')
    return aws_dir


@pytest.fixture
def browser():
    with (
        mock.patch('webbrowser.open_new_tab') as new_tab,
        mock.patch('webbrowser.open') as web_open,
        mock.patch(
            'awscli.customizations.login.credential_daemon.compat_input',
            return_value='code',
        ),
    ):
        yield [new_tab, web_open]


def _system_socket(path):
    # Makes ``path`` the system socket for every check that asks, with the
    # Linux owner rule on every OS: the fake isn't root's, even on macOS.
    paths = frozenset((os.path.realpath(path),))
    return [
        mock.patch(
            f'botocore.credential_daemon.{module}.system_socket_paths',
            return_value=paths,
        )
        for module in ('trust', 'transport')
    ] + [
        mock.patch(
            'botocore.credential_daemon.trust._system_socket_root_only',
            return_value=False,
        )
    ]


@contextlib.contextmanager
def _signature_status(status):
    # The macOS code signature check runs, and the peer gets ``status``.
    with (
        mock.patch(
            'botocore.credential_daemon.transport.checks_code_signature',
            return_value=True,
        ),
        mock.patch(
            'botocore.credential_daemon.codesign._peer_audit_token',
            return_value=bytes(32),
        ),
        mock.patch(
            'botocore.credential_daemon.codesign._code_signature_status',
            return_value=status,
        ) as checked,
    ):
        yield checked


@pytest.fixture
def macos():
    """macOS, with an unsigned peer."""
    with _signature_status(UNSIGNED) as checked:
        yield checked


@pytest.fixture
def macos_signed():
    """macOS, with the signed release as the peer."""
    with _signature_status(0) as checked:
        yield checked


@pytest.fixture
def at_system_socket(fake, monkeypatch):
    # AWS_CREDENTIAL_DAEMON_SOCKET names the fake, and the fake is the
    # system socket.
    monkeypatch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', fake.socket_path)
    patches = _system_socket(fake.socket_path)
    for patch in patches:
        patch.start()
    yield
    for patch in patches:
        patch.stop()


@pytest.fixture
def peer_spy():
    # check_peer runs only after a connect, so no call means nothing was
    # dialed.
    with mock.patch(
        'botocore.credential_daemon.transport.check_peer',
        wraps=trust.check_peer,
    ) as spy:
        yield spy


def aws(*args):
    return create_clidriver().main(list(args))


@pytest.mark.parametrize('command', COMMANDS)
def test_flag_uses_an_unsigned_build_at_the_system_socket(
    command, fake, aws_dir, browser, macos, at_system_socket, capsys
):
    aws(*COMMANDS[command][1], FLAG)
    err = capsys.readouterr().err
    assert fake.calls != []
    # Once per command, however many connections it makes.
    assert err.count(WARNING) == 1
    assert UNTRUSTED_TAIL not in err
    macos.assert_called()


@pytest.mark.parametrize('command', COMMANDS)
def test_flag_says_nothing_for_the_signed_release(
    command, fake, aws_dir, browser, macos_signed, at_system_socket, capsys
):
    aws(*COMMANDS[command][1], FLAG)
    err = capsys.readouterr().err
    assert fake.calls != []
    assert 'unsigned' not in err
    macos_signed.assert_called()


@pytest.mark.parametrize('command', COMMANDS)
def test_without_the_flag_an_unsigned_system_daemon_gets_nothing(
    command, fake, aws_dir, browser, macos, at_system_socket, capsys
):
    before = snapshot(aws_dir)
    rc, args = COMMANDS[command]
    assert aws(*args) == rc
    err = capsys.readouterr().err
    assert NOT_SIGNED_ERROR in err
    assert 'OSStatus' not in err
    assert fake.calls == []
    assert snapshot(aws_dir) == before
    for opened in browser:
        opened.assert_not_called()


@pytest.mark.parametrize(
    'source',
    ['env', 'config'],
)
def test_flag_isnt_read_from_the_environment_or_config(
    source,
    fake,
    aws_dir,
    browser,
    macos,
    at_system_socket,
    monkeypatch,
    capsys,
):
    if source == 'env':
        monkeypatch.setenv(
            'AWS_TRUST_UNSIGNED_CREDENTIAL_DAEMON_BUILD', 'true'
        )
    else:
        config = aws_dir / 'config'
        config.write_text(
            config.read_text().replace(
                '[profile dev]\n',
                '[profile dev]\n'
                'trust_unsigned_credential_daemon_build = true\n',
            )
        )
    aws('login', '--profile', 'dev')
    assert NOT_SIGNED_ERROR in capsys.readouterr().err
    assert fake.calls == []


@pytest.fixture(params=['env-var', 'link'])
def elsewhere(request, fake, aws_dir, monkeypatch):
    """The fake at a socket that isn't the system socket, named by
    AWS_CREDENTIAL_DAEMON_SOCKET or by ~/.aws/credential-daemon.sock;
    yields the path the error shows."""
    if request.param == 'env-var':
        monkeypatch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', fake.socket_path)
        # macOS's temporary folder is under a link (/var -> /private/var).
        yield trust.shown_socket(
            fake.socket_path, os.path.realpath(fake.socket_path)
        )
        return
    monkeypatch.delenv('AWS_CREDENTIAL_DAEMON_SOCKET', raising=False)
    link = aws_dir / 'credential-daemon.sock'
    link.symlink_to(fake.socket_path)
    yield f'{link} ({os.path.realpath(fake.socket_path)})'


@pytest.mark.parametrize('status', [UNSIGNED, 0], ids=['unsigned', 'signed'])
@pytest.mark.parametrize('command', COMMANDS)
def test_flag_is_refused_at_any_other_socket(
    command, status, fake, aws_dir, browser, elsewhere, peer_spy, capsys
):
    before = snapshot(aws_dir)
    with _signature_status(status):
        assert aws(*COMMANDS[command][1], FLAG) == COMMANDS[command][0]
    err = capsys.readouterr().err
    assert (
        f'{ELSEWHERE_ERROR_START}{elsewhere} must be the signed release.'
        in err
    )
    assert WARNING not in err
    assert fake.calls == []
    peer_spy.assert_not_called()
    assert snapshot(aws_dir) == before
    for opened in browser:
        opened.assert_not_called()


def test_a_link_to_the_system_socket_counts_as_the_system_socket(
    fake, aws_dir, browser, macos, monkeypatch, capsys
):
    # Discovery never dials the system socket itself: a link or the
    # variable leads there, and the resolved path is what's checked.
    monkeypatch.delenv('AWS_CREDENTIAL_DAEMON_SOCKET', raising=False)
    (aws_dir / 'credential-daemon.sock').symlink_to(fake.socket_path)
    patches = _system_socket(fake.socket_path)
    for patch in patches:
        patch.start()
    try:
        aws('login', '--profile', 'dev', FLAG)
    finally:
        for patch in patches:
            patch.stop()
    assert capsys.readouterr().err.count(WARNING) == 1
    assert fake.calls != []


@pytest.mark.skipif(os.geteuid() == 0, reason='the fake must not be root')
@pytest.mark.parametrize('command', COMMANDS)
def test_flag_still_needs_a_root_owned_system_socket(
    command, fake, aws_dir, browser, macos, at_system_socket, peer_spy, capsys
):
    # The folder and socket checks run with the flag: here the socket and
    # its folder are the caller's, not root's.
    with mock.patch(
        'botocore.credential_daemon.trust._system_socket_root_only',
        return_value=True,
    ):
        assert aws(*COMMANDS[command][1], FLAG) == COMMANDS[command][0]
    err = capsys.readouterr().err
    assert UNTRUSTED_TAIL in err
    assert 'not by root' in err
    assert WARNING not in err
    assert fake.calls == []
    peer_spy.assert_not_called()


@pytest.mark.skipif(os.geteuid() == 0, reason='the peer must not be root')
@pytest.mark.parametrize('command', COMMANDS)
def test_flag_still_needs_root_to_serve_the_system_socket(
    command, fake, aws_dir, browser, macos, at_system_socket, capsys
):
    # A listener the user runs: the path checks pass (as if root owned
    # them), but the peer is the caller, not root.
    path = os.path.realpath(fake.socket_path)
    with (
        mock.patch(
            'botocore.credential_daemon.trust._system_socket_root_only',
            return_value=True,
        ),
        mock.patch(
            'botocore.credential_daemon.transport.check_socket',
            return_value=(path, 0),
        ),
    ):
        assert aws(*COMMANDS[command][1], FLAG) == COMMANDS[command][0]
    err = capsys.readouterr().err
    assert f'runs as uid {os.geteuid()}, not as root' in err
    assert WARNING not in err
    assert fake.calls == []
    macos.assert_not_called()


@pytest.mark.parametrize(
    'status, reason',
    [
        (-1, 'couldn\'t be checked (OSStatus -1)'),
        (OSError(5, 'Input/output error'), 'couldn\'t be checked'),
    ],
    ids=['unknown-status', 'check-failed'],
)
def test_flag_doesnt_accept_a_signature_check_that_couldnt_run(
    status, reason, fake, aws_dir, browser, at_system_socket, capsys
):
    with (
        mock.patch(
            'botocore.credential_daemon.transport.checks_code_signature',
            return_value=True,
        ),
        mock.patch(
            'botocore.credential_daemon.codesign._peer_audit_token',
            return_value=bytes(32),
        ),
        mock.patch(
            'botocore.credential_daemon.codesign._code_signature_status',
            side_effect=[status] if isinstance(status, Exception) else None,
            return_value=status,
        ),
    ):
        assert aws('login', '--profile', 'dev', FLAG) == 253
    err = capsys.readouterr().err
    assert reason in err
    assert WARNING not in err
    assert fake.calls == []


@pytest.mark.parametrize('command', COMMANDS)
def test_flag_does_nothing_without_the_signature_check(
    command, fake, aws_dir, browser, monkeypatch, capsys
):
    # Linux: no code signature check, so the flag changes nothing, at any
    # socket.
    monkeypatch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', fake.socket_path)
    with mock.patch(
        'botocore.credential_daemon.transport.checks_code_signature',
        return_value=False,
    ):
        aws(*COMMANDS[command][1], FLAG)
    err = capsys.readouterr().err
    assert fake.calls != []
    assert 'unsigned' not in err
    assert UNTRUSTED_TAIL not in err


@pytest.mark.parametrize('flag', [[], [FLAG]], ids=['no-flag', 'flag'])
def test_credential_get_is_unchanged(
    flag, fake, aws_dir, macos, monkeypatch, capsys
):
    # The credential provider's credential/get skips the signature check,
    # at any socket, with or without the flag.
    monkeypatch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', fake.socket_path)
    # export-credentials records the profile in os.environ, which would
    # make a second run in this process see a loop.
    monkeypatch.delenv(RECURSION_VAR, raising=False)
    rc = aws(
        'configure', 'export-credentials', '--profile', 'signed-in', *flag
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert 'AccessKeyId' in captured.out
    assert captured.err == ''
    assert {method for method, _ in fake.calls} == {'credential/get'}
    macos.assert_not_called()


def test_peer_client_ignores_the_option(fake, macos):
    # PEER never runs the code signature check, so there's nothing to
    # accept or refuse.
    warn = mock.Mock()
    client = CredentialDaemonClient(
        socket_path=fake.socket_path,
        checks=SocketChecks.PEER,
        accept_unsigned_build=warn,
    )
    assert client.get_credentials('login.dev')
    warn.assert_not_called()


def test_each_connection_is_checked_again(
    fake, macos, at_system_socket, caplog
):
    # Nothing is kept between connections: each one checks the socket, the
    # peer and the signature, and tells the caller.
    warn = mock.Mock()
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, accept_unsigned_build=warn
    )
    with caplog.at_level('DEBUG', logger='botocore.credential_daemon'):
        client.list_credentials()
        client.list_credentials()
    assert macos.call_count == 2
    assert warn.call_count == 2
    assert caplog.text.count('and accepted an unsigned build.') == 2


def test_a_session_no_command_line_set_up_accepts_nothing(
    fake, macos, at_system_socket
):
    from awscli.customizations.credential_daemon.client import command_client

    with pytest.raises(CredentialDaemonUntrustedSocketError) as e:
        command_client(Session()).list_credentials()
    assert str(e.value) == NOT_SIGNED_ERROR


def test_a_stand_in_session_accepts_nothing():
    # Tests pass a mock.Mock() session, whose get_component returns a Mock.
    from awscli.customizations.credential_daemon.unsigned_build import (
        unsigned_build_warning,
    )

    assert unsigned_build_warning(mock.Mock()) is None


def test_storage_question_and_sign_in_warn_once(
    fake, aws_dir, macos, at_system_socket, capsys
):
    # The storage question's credential/list and the command's own calls
    # are separate clients and connections, but one command.
    from awscli.customizations.credential_daemon.client import command_client
    from awscli.customizations.credential_daemon.storage.ask import (
        CredentialStorage,
    )
    from awscli.customizations.credential_daemon.storage.values import (
        CredentialLocation,
        StorageContext,
    )
    from awscli.customizations.credential_daemon.unsigned_build import (
        resolve_unsigned_build,
    )

    session = Session()
    resolve_unsigned_build(
        session, mock.Mock(trust_unsigned_credential_daemon_build=True)
    )
    storage = CredentialStorage(
        session, is_tty=lambda: True, ask=mock.Mock(return_value=True)
    )
    choice = storage.choose(
        storage.decision_for('new-profile', StorageContext(may_ask=True))
    )
    command_client(session).list_credentials()
    assert choice.storage is CredentialLocation.DAEMON
    assert capsys.readouterr().err.count(WARNING) == 1
    assert [method for method, _ in fake.calls] == ['credential/list'] * 2


@pytest.mark.parametrize('status', [-67050, -67062, -67061, -67063], ids=str)
def test_flag_accepts_each_not_the_signed_release_status(
    status, fake, at_system_socket
):
    warn = mock.Mock()
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, accept_unsigned_build=warn
    )
    with _signature_status(status):
        client.list_credentials()
    warn.assert_called_once_with()


def test_flag_refuses_a_status_that_isnt_a_checked_unsigned_peer(
    fake, at_system_socket
):
    # errSecCSNoSuchCode: the check couldn't find the process.
    warn = mock.Mock()
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, accept_unsigned_build=warn
    )
    with _signature_status(-67065):
        with pytest.raises(CredentialDaemonUntrustedSocketError) as e:
            client.list_credentials()
    assert "couldn't be checked (OSStatus -67065)" in str(e.value)
    warn.assert_not_called()
    assert fake.calls == []


def _audit_token(euid, pid, ruid=None):
    # audit_token_t: euid is word 1, ruid word 3 and pid word 5.
    words = [0] * 8
    words[1], words[3], words[5] = euid, euid if ruid is None else ruid, pid
    return struct.pack('=8I', *words)


USER_UID = max(os.geteuid(), 501)


REFUSED_PEERS = {
    'a-user-launch-agent': (USER_UID, 4242, None, f'uid {USER_UID}, not as'),
    'another-user': (USER_UID + 1, 4242, None, f'uid {USER_UID + 1}, not'),
    'first-user-uid': (500, 4242, None, 'uid 500, not as root'),
    'another-system-account': (70, 4242, None, 'uid 70, not as root'),
    'setuid-root-exec': (0, 4242, USER_UID, f'uid {USER_UID}, not as root'),
    'launchd': (0, 1, None, 'launchd still holds it'),
}


@pytest.mark.parametrize(
    'euid, pid, ruid, reason', REFUSED_PEERS.values(), ids=REFUSED_PEERS
)
@pytest.mark.parametrize('flag', [[FLAG], []], ids=['flag', 'no-flag'])
def test_flag_refuses_a_peer_the_system_service_cant_be(
    euid,
    pid,
    ruid,
    reason,
    flag,
    fake,
    aws_dir,
    browser,
    macos,
    at_system_socket,
    capsys,
):
    # Without the flag too, so its advice isn't given where it can't work.
    with mock.patch(
        'botocore.credential_daemon.codesign._peer_audit_token',
        return_value=_audit_token(euid, pid, ruid),
    ):
        assert aws('login', '--profile', 'dev', *flag) == 253
    err = capsys.readouterr().err
    assert reason in err
    assert UNTRUSTED_TAIL in err
    assert WARNING not in err
    assert FLAG not in err
    assert fake.calls == []


@pytest.mark.parametrize('euid', [0, 206], ids=['root', 'credsd'])
def test_flag_accepts_a_system_service_peer(euid, fake, at_system_socket):
    warn = mock.Mock()
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, accept_unsigned_build=warn
    )
    with (
        _signature_status(UNSIGNED),
        mock.patch(
            'botocore.credential_daemon.codesign._peer_audit_token',
            return_value=_audit_token(euid, 4242),
        ),
        mock.patch('pwd.getpwnam', return_value=mock.Mock(pw_uid=206)),
    ):
        client.list_credentials()
    warn.assert_called_once_with()


def test_one_audit_token_read_per_connection(fake, at_system_socket):
    # The signature and the account checks are about the same process.
    client = CredentialDaemonClient(
        socket_path=fake.socket_path, accept_unsigned_build=mock.Mock()
    )
    with _signature_status(UNSIGNED):
        with mock.patch(
            'botocore.credential_daemon.codesign._peer_audit_token',
            return_value=_audit_token(0, 4242),
        ) as read:
            client.list_credentials()
    read.assert_called_once()


def test_an_alias_can_give_the_flag(
    fake, aws_dir, browser, macos, at_system_socket, capsys
):
    alias_dir = aws_dir / 'cli'
    alias_dir.mkdir()
    (alias_dir / 'alias').write_text(
        f'[toplevel]\nunsigned-login = login {FLAG}\n'
    )
    driver = create_clidriver()
    driver.alias_loader = AliasLoader(str(alias_dir / 'alias'))
    driver.main(['unsigned-login', '--profile', 'dev'])
    err = capsys.readouterr().err
    assert fake.calls != []
    assert err.count(WARNING) == 1
    assert UNTRUSTED_TAIL not in err


def test_an_alias_without_the_flag_accepts_nothing(
    fake, aws_dir, browser, macos, at_system_socket, capsys
):
    alias_dir = aws_dir / 'cli'
    alias_dir.mkdir()
    (alias_dir / 'alias').write_text('[toplevel]\nl = login\n')
    driver = create_clidriver()
    driver.alias_loader = AliasLoader(str(alias_dir / 'alias'))
    assert driver.main(['l', '--profile', 'dev']) == 253
    assert NOT_SIGNED_ERROR in capsys.readouterr().err
    assert fake.calls == []


# An Intel Mac would ask sysctl, which says arm64 on an Apple silicon runner.
@pytest.mark.skipif(sys.platform == 'darwin', reason='needs sysctl to lie')
def test_install_advice_left_out_where_install_has_no_release(
    fake, aws_dir, browser, macos, at_system_socket, capsys
):
    with mock.patch('platform.machine', return_value=_machine(False)):
        assert aws('login', '--profile', 'dev') == 253
        aws('login', '--profile', 'dev', FLAG)
    err = capsys.readouterr().err
    assert fake.calls != []
    assert NOT_SIGNED_ERROR.split(' To install')[0] in err
    assert 'credential-daemon install' not in err
    assert 'is an unsigned build' in err


def test_advice_is_added_once():
    from botocore.credential_daemon.discovery import SocketSituation
    from botocore.credential_daemon.transport import (
        UNSIGNED_BUILD_ONLY_AT_SYSTEM_SOCKET,
    )

    from awscli.customizations.credential_daemon.messages import (
        with_cli_advice,
    )

    error = CredentialDaemonUntrustedSocketError(
        error_msg=f'{UNSIGNED_BUILD_ONLY_AT_SYSTEM_SOCKET} The daemon at x.',
        situation=SocketSituation.UNSIGNED_BUILD_ELSEWHERE,
    )
    once = with_cli_advice(error)
    assert str(with_cli_advice(once)) == str(once)
    assert str(once).startswith(ELSEWHERE_ERROR_START)


def test_undecided_profile_with_the_flag_elsewhere_is_refused(
    fake, aws_dir, monkeypatch
):
    # The storage question's credential/list refuses too, rather than
    # keeping the credentials in files.
    from awscli.customizations.credential_daemon.storage.ask import (
        CredentialStorage,
    )
    from awscli.customizations.credential_daemon.storage.values import (
        StorageContext,
    )
    from awscli.customizations.credential_daemon.unsigned_build import (
        resolve_unsigned_build,
    )
    from awscli.customizations.exceptions import ConfigurationError

    monkeypatch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', fake.socket_path)
    session = Session()
    resolve_unsigned_build(
        session, mock.Mock(trust_unsigned_credential_daemon_build=True)
    )
    ask = mock.Mock(return_value=True)
    storage = CredentialStorage(session, is_tty=lambda: True, ask=ask)
    with _signature_status(0):
        with pytest.raises(ConfigurationError) as e:
            storage.choose(
                storage.decision_for(
                    'new-profile', StorageContext(may_ask=True)
                )
            )
    assert str(e.value).startswith(ELSEWHERE_ERROR_START)
    ask.assert_not_called()
    assert fake.calls == []


class TestHelp(BaseAWSHelpOutputTest):
    def test_global_options_list_the_flag(self):
        self.driver.main(['help'])
        self.assert_contains(FLAG)
        self.assert_contains('system socket')
