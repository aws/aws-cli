# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""One connection to the credential daemon: connect, check, send and read."""

import enum
import errno
import json
import logging
import socket
import time

from botocore.credential_daemon.codesign import (
    check_code_signature,
    checks_code_signature,
)
from botocore.credential_daemon.discovery import (
    START_REMEDY,
    HomeSocketPath,
    NoSocketPath,
    _connect_failed_situation,
    _no_socket,
    _not_running,
    check_home_socket,
)
from botocore.credential_daemon.host import Host
from botocore.credential_daemon.messages import UNSUPPORTED_PLATFORM_MESSAGE
from botocore.credential_daemon.protocol import _result_from_reply
from botocore.credential_daemon.text import (
    _os_error,
    _seconds,
    strip_control_characters,
)
from botocore.credential_daemon.trust import (
    check_peer,
    check_socket,
    shown_socket,
)
from botocore.exceptions import (
    CredentialDaemonConnectionLostError,
    CredentialDaemonNotRunningError,
    CredentialDaemonProtocolError,
    CredentialDaemonTimeoutError,
    CredentialDaemonUnsupportedPlatformError,
)

logger = logging.getLogger('botocore.credential_daemon')


MAX_MESSAGE_BYTES = 1024 * 1024
# The longest credential/get reply line, not counting the newline.
MAX_REPLY_LINE_BYTES = 64000
# The connect timeout covers connecting; the call timeout covers the whole call.
CONNECT_TIMEOUT = 1
DEFAULT_TIMEOUT = 5


_READ_SIZE = 64 * 1024

# What socket() fails with where the OS or a sandbox has no Unix sockets.
_NO_UNIX_SOCKETS = frozenset(
    getattr(errno, name)
    for name in (
        'EAFNOSUPPORT',
        'EPROTONOSUPPORT',
        'ESOCKTNOSUPPORT',
        'EPFNOSUPPORT',
    )
    if hasattr(errno, name)
)


class SocketChecks(enum.Enum):
    """How much a connection checks before anything is sent on it."""

    FULL = 'full'
    PEER = 'peer'


# What _Connection._receive decodes a line that isn't JSON to.
_NOT_JSON = object()


def probe_socket(path, timeout=CONNECT_TIMEOUT):
    """Connect to ``path`` with every check, then close without sending."""
    _Connection.open(path, timeout, checks=SocketChecks.FULL).close()


def _unix_socket(path):
    try:
        return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError as e:
        if e.errno in _NO_UNIX_SOCKETS:
            raise CredentialDaemonUnsupportedPlatformError(
                error_msg=UNSUPPORTED_PLATFORM_MESSAGE
            ) from e
        raise _not_running(strip_control_characters(path), _os_error(e)) from e


class _Connection:
    def __init__(self, sock, shown_path=None):
        self._sock = sock
        # The socket path, control characters removed, for error messages.
        self._shown_path = shown_path
        self._buffer = b''
        self._next_id = 0
        # Whether this call already read what was waiting after its deadline.
        self._drained = False
        # The current call's timeout (for errors) and longest line.
        self._call_timeout = DEFAULT_TIMEOUT
        self._max_line_bytes = MAX_MESSAGE_BYTES

    @classmethod
    def open(cls, path, timeout, checks=SocketChecks.FULL):
        checks = SocketChecks(checks)
        if path is None or not hasattr(socket, 'AF_UNIX'):
            raise CredentialDaemonUnsupportedPlatformError(
                error_msg=UNSUPPORTED_PLATFORM_MESSAGE
            )
        if isinstance(path, NoSocketPath):
            raise _no_socket(path)
        sock = _unix_socket(path)
        try:
            return cls._check_and_connect(sock, path, timeout, checks)
        except BaseException:
            sock.close()
            raise

    @classmethod
    def _check_and_connect(cls, sock, path, timeout, checks):
        via_home_socket = isinstance(path, HomeSocketPath)
        if via_home_socket:
            check_home_socket(path)
        requested = path
        path, owner = check_socket(path)
        dialed = shown_socket(requested, path)
        if Host.current().sun_path_overflow(path):
            raise CredentialDaemonNotRunningError(
                error_msg=(
                    'The credential daemon can\'t be reached: '
                    f'the socket path {dialed} is too long.'
                )
            )
        sock.settimeout(timeout)
        try:
            sock.connect(path)
        except socket.timeout as e:
            raise CredentialDaemonTimeoutError(
                error_msg=(
                    'The credential daemon didn\'t accept the '
                    f'connection on {dialed} within the '
                    f'{_seconds(timeout)} connect timeout. {START_REMEDY}'
                )
            ) from e
        except OSError as e:
            # Whatever the reason, a failed connect counts as not running.
            raise _not_running(
                dialed,
                _os_error(e),
                situation=_connect_failed_situation(
                    requested, via_home_socket
                ),
            ) from e
        # FULL checks the code signature at every socket on macOS, the system
        # socket too. PEER never does.
        signature = checks is SocketChecks.FULL and checks_code_signature()
        check_peer(sock, path, owner, given=requested)
        if signature:
            check_code_signature(sock, path, given=requested)
        also = ', and its code signature' if signature else ''
        logger.debug(
            'Checked %r: its folders, its owner and the user serving it%s.',
            path,
            also,
        )
        return cls(sock, dialed)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def close(self):
        self._sock.close()

    def call(
        self,
        method,
        params,
        on_progress,
        deadline,
        call_timeout=DEFAULT_TIMEOUT,
        max_line_bytes=MAX_MESSAGE_BYTES,
    ):
        self._next_id += 1
        request_id = self._next_id
        request = {'jsonrpc': '2.0', 'id': request_id, 'method': method}
        if params is not None:
            request['params'] = params
        self._drained = False
        self._call_timeout = call_timeout
        self._max_line_bytes = max_line_bytes
        self._send(request, deadline)
        while True:
            message = self._receive(deadline)
            if 'id' not in message and 'method' in message:
                # Past the deadline, only a reply counts: a daemon that
                # keeps sending notifications can't hold the call open.
                if time.monotonic() < deadline:
                    self._handle_notification(message, on_progress, deadline)
                continue
            return _result_from_reply(message)

    def _handle_notification(self, message, on_progress, deadline):
        if message.get('method') != 'notifications/progress':
            return
        progress = message.get('params')
        if not isinstance(progress, dict):
            raise CredentialDaemonProtocolError(
                error_msg=(
                    'The credential daemon sent a progress '
                    'message that can\'t be read.'
                )
            )
        if on_progress is None:
            return
        answer = on_progress(progress)
        if answer is not None:
            self._send(
                {
                    'jsonrpc': '2.0',
                    'method': 'credential/bootstrap/respond',
                    'params': answer,
                },
                deadline,
            )

    def _send(self, message, deadline):
        data = json.dumps(message, separators=(',', ':')).encode('utf-8')
        if len(data) > MAX_MESSAGE_BYTES:
            raise CredentialDaemonProtocolError(
                error_msg=(
                    'The request is too large to send to '
                    'the credential daemon.'
                )
            )
        # Sending waits only for the time left too, so a daemon that
        # stops reading can't hold the call past the deadline.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # The credential daemon may have answered while the client waited
            # on the customer. Send nothing, so the next read shows it.
            if b'\n' in self._buffer or self._drain_once():
                return
            raise self._call_timed_out()
        self._sock.settimeout(remaining)
        try:
            self._sock.sendall(data + b'\n')
        except socket.timeout as e:
            raise self._call_timed_out() from e
        except OSError as e:
            raise CredentialDaemonConnectionLostError(
                error_msg=(
                    'Lost the connection to the credential daemon: '
                    f'{_os_error(e)}'
                )
            ) from e

    def _call_timed_out(self):
        where = f' on {self._shown_path}' if self._shown_path else ''
        return CredentialDaemonTimeoutError(
            error_msg=(
                f'The credential daemon{where} didn\'t respond within the '
                f'{_seconds(self._call_timeout)} call timeout. '
                f'{START_REMEDY}'
            )
        )

    def _receive(self, deadline):
        line = self._read_line(deadline)
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            # The decode error holds the whole line, which can carry secrets,
            # so the protocol error is raised outside this block.
            message = _NOT_JSON
        del line
        if message is _NOT_JSON:
            raise CredentialDaemonProtocolError(
                error_msg=(
                    'The credential daemon sent a message '
                    'that isn\'t valid JSON.'
                )
            )
        if not isinstance(message, dict):
            raise CredentialDaemonProtocolError(
                error_msg=(
                    'The credential daemon sent a message '
                    'that isn\'t a JSON object.'
                )
            )
        return message

    def _read_line(self, deadline):
        # Each read waits only for the time left, so a daemon that sends a
        # byte at a time can't keep the call open past the deadline.
        limit = self._max_line_bytes
        while True:
            end = self._buffer.find(b'\n', 0, limit + 1)
            if end != -1:
                line = self._buffer[: end + 1]
                self._buffer = self._buffer[end + 1 :]
                return line
            if len(self._buffer) > limit:
                raise CredentialDaemonProtocolError(
                    error_msg=(
                        'The credential daemon sent a line over '
                        f'{limit:,} bytes.'
                    )
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Show an answer sent while the client waited on the customer,
                # once, so a daemon that keeps sending can't hold the call.
                if self._drain_once():
                    continue
                raise self._call_timed_out()
            self._sock.settimeout(remaining)
            try:
                # Never reads past the limit, so a daemon that sends no
                # newline can't make the client buffer without end.
                data = self._sock.recv(self._read_size())
            except socket.timeout as e:
                raise self._call_timed_out() from e
            except OSError as e:
                raise CredentialDaemonConnectionLostError(
                    error_msg=(
                        'Lost the connection to the credential daemon: '
                        f'{_os_error(e)}'
                    )
                ) from e
            if not data:
                raise CredentialDaemonProtocolError(
                    error_msg=(
                        'The credential daemon closed the connection before '
                        'it sent a whole line.'
                    )
                )
            self._buffer += data

    def _read_size(self):
        return max(
            1, min(_READ_SIZE, self._max_line_bytes + 1 - len(self._buffer))
        )

    def _drain_once(self):
        # After the deadline, reads what the daemon already sent, once.
        if self._drained:
            return False
        self._drained = True
        return self._read_waiting()

    def _read_waiting(self):
        self._sock.settimeout(0)
        try:
            data = self._sock.recv(self._read_size())
        except OSError:
            return False
        self._buffer += data
        return bool(data)
