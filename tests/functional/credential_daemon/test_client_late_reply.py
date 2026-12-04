# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import json
import socket
import threading
import time

import pytest

if not hasattr(socket, 'AF_UNIX'):
    pytest.skip(
        'The credential daemon uses Unix sockets', allow_module_level=True
    )

from botocore.credential_daemon import transport
from botocore.credential_daemon.transport import (
    LATE_LINE_TIMEOUT,
    _Connection,
)
from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonProtocolError,
    CredentialDaemonTimeoutError,
)

from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from tests import mock
from tests.functional.credential_daemon.test_client import (
    aws_login,
    finishes_within,
)
from tests.utils.credential_daemon import FakeCredentialDaemon

SIGN_IN_TIMEOUT = 0.3
NOTIFICATION = (
    b'{"jsonrpc":"2.0","method":"notifications/progress",'
    b'"params":{"type":"authorize_code"}}\n'
)


def auth_timeout_reply(**extra):
    error = {
        'code': -32000,
        'message': 'The sign-in timed out',
        'data': dict(extra, code='AUTH_TIMEOUT'),
    }
    reply = {'jsonrpc': '2.0', 'id': 1, 'error': error}
    return json.dumps(reply, separators=(',', ':')).encode() + b'\n'


def serve(path, script):
    """Read the bootstrap request, run ``script(connection)``, then hold
    the connection open until the client closes it."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)

    def run():
        connection, _ = server.accept()
        with connection, connection.makefile('rb') as reader:
            reader.readline()
            script(connection)
            connection.settimeout(5)
            try:
                reader.read()
            except OSError:
                pass
        server.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def late_bootstrap(path, slow_paste):
    client = CredentialDaemonClient(socket_path=path, timeout=5)
    with mock.patch(
        'awscli.customizations.credential_daemon.client.SIGN_IN_TIMEOUT',
        SIGN_IN_TIMEOUT,
    ):
        error, elapsed = finishes_within(
            5,
            lambda: client.bootstrap(
                aws_login(remote=True), name='dev', on_progress=slow_paste
            ),
        )
    assert elapsed < 3, f'took {elapsed:.2f}s'
    return error


def paste_after_deadline(before_paste=None):
    def slow_paste(progress):
        if progress['type'] == 'authorize_code':
            if before_paste is not None:
                before_paste()
            time.sleep(SIGN_IN_TIMEOUT + 0.2)
            return {'selection': 'abc123'}

    return slow_paste


def test_reply_read_with_the_notification_is_shown(sock_dir):
    # aws login --remote: the credential daemon's AUTH_TIMEOUT comes right
    # behind the authorize_code notification, so one read takes both, and
    # the reply waits in the client while the customer pastes past the
    # deadline. The CLI shows the credential daemon's error, not "didn't
    # respond".
    path = str(sock_dir / 'credsd.sock')
    serve(
        path,
        lambda connection: connection.sendall(
            NOTIFICATION + auth_timeout_reply()
        ),
    )
    error = late_bootstrap(path, paste_after_deadline())
    assert not isinstance(error, CredentialDaemonTimeoutError), str(error)
    assert isinstance(error, CredentialDaemonError), repr(error)
    assert error.code == 'AUTH_TIMEOUT'


def test_reply_in_two_writes_is_shown(sock_dir):
    # The reply's first part is waiting when the deadline passes; the rest
    # comes right after the client reads it.
    path = str(sock_dir / 'credsd.sock')
    reply = auth_timeout_reply()
    in_paste = threading.Event()
    first_sent = threading.Event()
    drained = threading.Event()

    def script(connection):
        connection.sendall(NOTIFICATION)
        in_paste.wait(5)
        connection.sendall(reply[:20])
        first_sent.set()
        drained.wait(5)
        connection.sendall(reply[20:])

    serve(path, script)
    real_drain_once = _Connection._drain_once

    def drain_once(self):
        found = real_drain_once(self)
        drained.set()
        return found

    def before_paste():
        in_paste.set()
        first_sent.wait(5)

    with mock.patch.object(_Connection, '_drain_once', drain_once):
        error = late_bootstrap(path, paste_after_deadline(before_paste))
    assert getattr(error, 'code', None) == 'AUTH_TIMEOUT', repr(error)


def test_reply_longer_than_one_read_is_shown(sock_dir):
    # The whole reply is waiting when the deadline passes, but it's longer
    # than one read. Reads are made small, so the reply fits in a small
    # socket buffer, such as macOS's.
    path = str(sock_dir / 'credsd.sock')
    reply = auth_timeout_reply(detail='x' * 3000)
    in_paste = threading.Event()
    sent = threading.Event()

    def script(connection):
        connection.sendall(NOTIFICATION)
        in_paste.wait(5)
        connection.sendall(reply)
        sent.set()

    def before_paste():
        in_paste.set()
        sent.wait(5)

    serve(path, script)
    with mock.patch.object(transport, '_READ_SIZE', 1024):
        error = late_bootstrap(path, paste_after_deadline(before_paste))
    assert getattr(error, 'code', None) == 'AUTH_TIMEOUT', repr(error)


def test_reply_started_before_the_paste_is_shown(sock_dir):
    # One read takes the notification and the reply's start; the rest
    # comes while the customer pastes past the deadline.
    path = str(sock_dir / 'credsd.sock')
    reply = auth_timeout_reply()
    in_paste = threading.Event()

    def script(connection):
        connection.sendall(NOTIFICATION + reply[:20])
        in_paste.wait(5)
        connection.sendall(reply[20:])

    serve(path, script)
    error = late_bootstrap(path, paste_after_deadline(in_paste.set))
    assert getattr(error, 'code', None) == 'AUTH_TIMEOUT', repr(error)


def test_a_late_line_never_finished_times_out_within_the_bound(sock_dir):
    # A started line that never ends gets LATE_LINE_TIMEOUT more, no more.
    path = str(sock_dir / 'credsd.sock')
    in_paste = threading.Event()

    def script(connection):
        connection.sendall(NOTIFICATION)
        in_paste.wait(5)
        connection.sendall(b'{"jsonrpc":"2.0"')

    serve(path, script)
    started = time.monotonic()
    error = late_bootstrap(path, paste_after_deadline(in_paste.set))
    elapsed = time.monotonic() - started
    assert isinstance(error, CredentialDaemonTimeoutError), repr(error)
    assert elapsed < SIGN_IN_TIMEOUT + 0.2 + LATE_LINE_TIMEOUT + 0.5


def test_only_one_late_line_gets_more_time(sock_dir):
    # After the late line (a notification), the next one gets no more
    # time, so a daemon that keeps sending can't hold the call open.
    path = str(sock_dir / 'credsd.sock')
    in_paste = threading.Event()

    def script(connection):
        connection.sendall(NOTIFICATION)
        in_paste.wait(5)
        connection.sendall(NOTIFICATION[:10])
        # The rest comes after the deadline, with the start of another
        # line that never ends.
        time.sleep(SIGN_IN_TIMEOUT + 0.4)
        connection.sendall(NOTIFICATION[10:] + b'{"jsonrpc"')

    serve(path, script)
    started = time.monotonic()
    error = late_bootstrap(path, paste_after_deadline(in_paste.set))
    elapsed = time.monotonic() - started
    assert isinstance(error, CredentialDaemonTimeoutError), repr(error)
    # A second late line would hold it until about 1.7 s.
    assert elapsed < SIGN_IN_TIMEOUT + 0.4 + 0.5


@pytest.mark.parametrize(
    'answer', [None, {'selection': 'abc123'}], ids=['no-answer', 'answer']
)
def test_daemon_closing_after_the_deadline_isnt_a_timeout(answer):
    # The credential daemon stops (a crash or a restart) while the customer
    # is still in the browser past the deadline. The CLI says it closed the
    # connection, as it does before the deadline, not that it didn't
    # respond.
    with FakeCredentialDaemon(signin='manual') as fake:

        def slow_customer(progress):
            time.sleep(SIGN_IN_TIMEOUT + 0.2)
            fake.stop()
            return answer

        error = late_bootstrap(fake.socket_path, slow_customer)
    assert isinstance(error, CredentialDaemonProtocolError), repr(error)
    assert 'closed the connection before' in str(error)
