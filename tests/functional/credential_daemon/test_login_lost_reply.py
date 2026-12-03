# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import errno
import io
import socket

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.credential_daemon.transport import _Connection, _os_error
from botocore.exceptions import (
    CredentialDaemonConnectionError,
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
    CredentialDaemonProtocolError,
)

from awscli.compat import is_windows
from awscli.customizations.exceptions import ConfigurationError
from awscli.errorhandler import construct_cli_error_handlers_chain
from tests import mock
from tests.functional.credential_daemon.login_helpers import (
    login,
    read_config,
    write_config,
)
from tests.functional.credential_daemon.test_logout import logout
from tests.utils.credential_daemon import (
    ACTIVE,
    EXPIRED,
    NO_SESSION,
    FakeCredentialDaemon,
)

ALICE = 'login.123456789012-role-Admin'
REAL_CALL = _Connection.call


# The credential daemon stores the credential, then sends the
# credential/bootstrap reply. Each fault below is what the CLI's
# transport raises if that reply never reaches it, raised where the
# transport would raise it (in _receive, after the fake committed):
# - ctrl-c: the user presses Ctrl-C as the browser sign-in finishes; the
#   main thread is blocked in recv, so KeyboardInterrupt comes out of it.
# - reset: the connection is reset as the reply is sent
#   (transport.py, the OSError branch of _read_line).
# - deadline: the daemon's post-sign-in work finishes past the
#   SIGN_IN_TIMEOUT deadline (transport.py, _call_timed_out).
def ctrl_c(connection):
    return KeyboardInterrupt()


def reset(connection):
    error = ConnectionResetError(errno.ECONNRESET, 'Connection reset by peer')
    return CredentialDaemonConnectionError(
        error_msg=(
            f'Lost the connection to the credential daemon: '
            f'{_os_error(error)}'
        )
    )


def deadline(connection):
    return connection._call_timed_out()


FAULTS = [ctrl_c, reset, deadline]
FAULT_IDS = ['ctrl-c', 'reset', 'deadline']


def lose_bootstrap_reply(fault):
    """Drop the credential/bootstrap reply after the fake has stored the
    credential, raising ``fault(connection)`` instead. ``fault=None``
    passes it through (the harness control)."""

    def call(self, method, *args, **kwargs):
        if method == 'credential/bootstrap' and fault is not None:
            real_receive = self._receive

            def receive(deadline):
                message = real_receive(deadline)
                if 'id' in message:
                    raise fault(self)
                return message

            self._receive = receive
        return REAL_CALL(self, method, *args, **kwargs)

    return mock.patch.object(_Connection, 'call', call)


def login_losing_reply(fake, capsys, fault, **kwargs):
    """Run aws login with the bootstrap reply lost. Returns the exception
    it ended with and everything it showed the user."""
    raised = None
    with lose_bootstrap_reply(fault):
        try:
            login(fake, **kwargs)
        except BaseException as e:
            raised = e
    # Only the injected fault, as the CLI turns it, ends the run.
    assert raised is None or isinstance(
        raised, (KeyboardInterrupt, ConfigurationError, CredentialDaemonError)
    ), repr(raised)
    captured = capsys.readouterr()
    shown = captured.out + captured.err + (str(raised) if raised else '')
    return raised, shown


def assert_signed_out_or_told(fake, name, raised, shown):
    credential = fake.credential(name)
    signed_out = credential.status == NO_SESSION and not credential.secrets
    assert signed_out or name in shown, (
        f'{name!r} is still signed in to the credential daemon '
        f'(status {credential.status!r}, tags {credential.tags!r}) after '
        f'aws login failed with {type(raised).__name__}: {raised!s}; '
        f'the sign-in never finished and the user was not told: {shown!r}'
    )


@pytest.mark.parametrize('fault', FAULTS, ids=FAULT_IDS)
def test_lost_reply_by_identity_signs_out_or_tells(
    fake, aws_dir, browser, capsys, fault
):
    # A new profile signs in by identity; nothing had ALICE before.
    raised, shown = login_losing_reply(
        fake, capsys, fault, profile='new', storage_answer=True
    )
    assert raised is not None
    assert read_config(aws_dir) == ''
    assert_signed_out_or_told(fake, ALICE, raised, shown)


@pytest.mark.parametrize('fault', FAULTS, ids=FAULT_IDS)
def test_lost_reply_stored_name_signs_out_or_tells(
    fake, aws_dir, browser, capsys, fault
):
    # A stored name: 'shared', made with another tool and signed out,
    # named by dev and ci.
    fake.seed('shared', status=NO_SESSION)
    config = (
        '[profile dev]\ncredential_daemon = shared\n'
        '[profile ci]\ncredential_daemon = shared\n'
    )
    write_config(aws_dir, config)
    raised, shown = login_losing_reply(fake, capsys, fault, profile='dev')
    assert raised is not None
    assert read_config(aws_dir) == config
    assert_signed_out_or_told(fake, 'shared', raised, shown)


def test_logout_all_signs_out_session_left_by_lost_reply(
    fake, aws_dir, browser, capsys
):
    # aws login made ALICE, so aws logout --all signs it out.
    login_losing_reply(
        fake, capsys, ctrl_c, profile='new', storage_answer=True
    )
    rc = logout(fake, profiles={}, all_=True)
    assert rc == 0
    assert fake.credential(ALICE).status != ACTIVE, (
        f'{ALICE!r}, created by aws login, survived aws logout --all '
        f'(tags {fake.credential(ALICE).tags!r})'
    )


def test_control_reply_passed_through(fake, aws_dir, browser, capsys):
    # Control: the same harness with the reply delivered signs in.
    raised, _ = login_losing_reply(
        fake, capsys, None, profile='new', storage_answer=True
    )
    assert raised is None
    assert f'credential_daemon = {ALICE}' in read_config(aws_dir)
    assert fake.credential(ALICE).status == ACTIVE


def test_lost_reply_keeps_a_credential_signed_in_before(
    fake, aws_dir, browser, capsys
):
    # 'shared' was signed in before, so it's in use: a lost reply leaves
    # it alone.
    fake.seed('shared')
    config = '[profile dev]\ncredential_daemon = shared\n'
    write_config(aws_dir, config)
    login_losing_reply(fake, capsys, reset, profile='dev')
    assert fake.credential('shared').status == ACTIVE
    assert not [p for m, p in fake.calls if m == 'credential/logout']


def test_lost_reply_says_what_may_be_left_when_it_cant_check(
    fake, aws_dir, browser, capsys
):
    # The reply is lost and the credential daemon then refuses the list:
    # the CLI can't tell whether the sign-in stored a session, so it says
    # it may have, and how to sign it out.
    def reset_then_fail_list(connection):
        fake.fail_next('credential/list', 'INTERNAL_ERROR')
        return reset(connection)

    raised, shown = login_losing_reply(
        fake, capsys, reset_then_fail_list, profile='new', storage_answer=True
    )
    assert raised is not None
    assert (
        "If the credential daemon stored the new session for 'new' before "
        "the connection failed, it's still there"
    ) in shown
    assert "Run 'aws login --profile new' again to finish signing in." in (
        shown
    )


def test_refused_connection_doesnt_look_for_a_sign_in(
    fake, aws_dir, browser, capsys
):
    # Nothing was sent, so nothing is listed again or signed out.
    def refused(connection):
        return CredentialDaemonNotRunningError(error_msg='refused')

    with lose_bootstrap_reply(refused):
        with pytest.raises(ConfigurationError):
            login(fake, profile='new', storage_answer=True)
    methods = [m for m, _ in fake.calls]
    after = methods[methods.index('credential/bootstrap') + 1 :]
    assert 'credential/list' not in after
    assert 'credential/logout' not in after


class NonObjectResultCredentialDaemon(FakeCredentialDaemon):
    """Signs in as usual, then answers credential/bootstrap with a result
    that isn't an object, as a credential daemon of another version could."""

    def __init__(self, result, **kwargs):
        super().__init__(**kwargs)
        self.result = result

    def _bootstrap_login_by_identity(self, params, provider, interaction):
        super()._bootstrap_login_by_identity(params, provider, interaction)
        return self.result


@pytest.fixture
def odd_fake(request):
    if is_windows:
        pytest.skip('The fake credential daemon needs Unix sockets')
    with NonObjectResultCredentialDaemon(request.param) as fake:
        yield fake


@pytest.mark.parametrize(
    'odd_fake',
    [True, [ALICE], ALICE, 1],
    ids=['true', 'list', 'string', 'number'],
    indirect=True,
)
def test_non_object_bootstrap_result_is_a_protocol_error(
    odd_fake, aws_dir, browser
):
    # A result that isn't an object is refused as one without a valid
    # name and identity: a protocol error that says the profile wasn't
    # changed and what to do about the new session.
    with pytest.raises(Exception) as e:
        login(odd_fake, storage_answer=True)
    assert read_config(aws_dir) == ''
    # The fake did sign in and store the session before replying.
    assert odd_fake.credential(ALICE).status == 'active'
    rc = construct_cli_error_handlers_chain().handle_exception(
        e.value, stdout=io.StringIO(), stderr=io.StringIO()
    )
    assert isinstance(e.value, CredentialDaemonProtocolError), (
        f'aws login raised {type(e.value).__name__}: {e.value} '
        f'(exit {rc}) instead of the credential daemon protocol error; '
        f"'{ALICE}' is left {odd_fake.credential(ALICE).status} and the "
        'customer is not told'
    )
    message = str(e.value)
    assert "Profile 'dev' wasn't changed." in message
    assert message.endswith(
        "Remove the new session in the credential daemon if it's still "
        'there.'
    )


def test_ctrl_c_before_anything_was_stored_keeps_an_expired_credential(
    fake, aws_dir, browser, capsys
):
    # 'shared' is expired, but may still hold a refresh token 'ci' can
    # use. A Ctrl-C before the sign-in stored anything leaves it as it was.
    fake.seed('shared', status=EXPIRED)
    write_config(
        aws_dir,
        '[profile dev]\ncredential_daemon = shared\n'
        '[profile ci]\ncredential_daemon = shared\n',
    )

    def interrupted_before_the_reply(self, method, *args, **kwargs):
        if method == 'credential/bootstrap':
            raise KeyboardInterrupt
        return REAL_CALL(self, method, *args, **kwargs)

    with mock.patch.object(_Connection, 'call', interrupted_before_the_reply):
        with pytest.raises(KeyboardInterrupt):
            login(fake, profile='dev')
    assert fake.credential('shared').status == EXPIRED
    assert 'credential/logout' not in [m for m, _ in fake.calls]


def test_a_renewed_credential_another_profile_names_is_kept(
    fake, aws_dir, browser, capsys
):
    # While 'new' is in the browser, another terminal renews 'ops', which
    # 'b' names. A Ctrl-C in 'new' doesn't sign 'ops' out; it names it.
    ops = 'login.999999999999-role-Ops'
    fake.seed(ops, status=EXPIRED)
    write_config(aws_dir, f'[profile b]\ncredential_daemon = {ops}\n')

    def renew_then_interrupt(connection):
        fake.seed(ops)
        return KeyboardInterrupt()

    raised, shown = login_losing_reply(
        fake, capsys, renew_then_interrupt, profile='new', storage_answer=True
    )
    assert isinstance(raised, KeyboardInterrupt)
    assert fake.credential(ops).status == ACTIVE
    assert fake.credential(ALICE).status == ACTIVE
    assert (
        "The new session for 'new' may be in the credential daemon as "
        f"'{ALICE}' and '{ops}'"
    ) in shown


def test_a_credential_another_terminal_renewed_is_kept(
    fake, aws_dir, browser, capsys
):
    # 'dev' and 'ci' share 'shared', which is expired. While `aws login
    # --profile ci` is in the browser, another terminal's `aws login
    # --profile dev` renews it; then ci gets Ctrl-C. dev's session stays.
    fake.seed('shared', status=EXPIRED)
    write_config(
        aws_dir,
        '[profile dev]\ncredential_daemon = shared\n'
        '[profile ci]\ncredential_daemon = shared\n',
    )

    def renewed_then_interrupted(self, method, *args, **kwargs):
        if method == 'credential/bootstrap':
            fake.seed('shared')
            raise KeyboardInterrupt
        return REAL_CALL(self, method, *args, **kwargs)

    with mock.patch.object(_Connection, 'call', renewed_then_interrupted):
        with pytest.raises(KeyboardInterrupt):
            login(fake, profile='ci')
    assert fake.credential('shared').status == ACTIVE
    assert "may be in the credential daemon as 'shared'" in (
        capsys.readouterr().err
    )


def test_a_sign_out_after_a_lost_reply_is_said(fake, aws_dir, browser, capsys):
    raised, shown = login_losing_reply(
        fake, capsys, reset, profile='new', storage_answer=True
    )
    assert f"Signed out '{ALICE}', which this sign-in may have stored" in (
        shown
    )
