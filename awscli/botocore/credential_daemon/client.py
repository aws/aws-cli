# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon's methods."""

import logging
import threading
import time

from botocore.credential_daemon.discovery import default_socket_path
from botocore.credential_daemon.transport import (
    CONNECT_TIMEOUT,
    DEFAULT_TIMEOUT,
    MAX_MESSAGE_BYTES,
    MAX_REPLY_LINE_BYTES,
    SocketChecks,
    _Connection,
)

# One logger name for the package, as before the split, so --debug
# output is the same.
logger = logging.getLogger('botocore.credential_daemon')


class CredentialDaemonClient:
    """Calls the credential daemon's JSON-RPC API: ``credential/get``, and
    ``probe`` to check that it's there. A tool that makes other calls
    subclasses it and sends them with ``_call``.

    Each call opens its own connection, so one client can be shared between
    threads; the socket a thread last dialed is kept per thread, and a
    pinned socket is looked up once under a lock. Every call sends its one
    request and nothing else, as ``credential/get`` does in the SEP.
    Requests and responses are never logged, because they carry secrets.

    Each call has two timeouts, as in the SEP: ``connect_timeout`` (1
    second by default) for connecting, and ``timeout`` (5 seconds by
    default) for the whole call. A call that waits on the customer passes
    its own, longer ``timeout`` to ``_call``.

    Without ``socket_path``, the socket is looked up again on every call
    and never cached, so a refresh dials the daemon a new process would.
    One call uses one lookup. A command that makes several calls, such
    as a list and then a logout for each
    row, passes ``pin_socket=True``: the first lookup is kept for every
    later call, in every thread, so the command can't act on one daemon's
    rows in another daemon.

    Every connection is checked before anything is sent on it
    (``check_socket``, ``check_peer`` and, on macOS,
    ``check_code_signature``): who owns the socket and the folders above
    it, which user serves it, and on macOS that the process serving it is
    the signed credential daemon (the system socket must also be owned
    and served by root). A failure raises
    ``CredentialDaemonUntrustedSocketError`` and nothing is sent.
    ``checks`` picks the level (``SocketChecks``): ``FULL``, the default,
    for commands that send secrets or start sign-ins, runs every check;
    ``PEER``, for the credential provider's credential/get, runs all but
    the code signature check. With ``accept_unsigned_build``, a function,
    ``FULL`` on macOS accepts an unsigned build at the system socket and
    calls it, and refuses every other socket.
    """

    def __init__(
        self,
        socket_path=None,
        pin_socket=False,
        timeout=DEFAULT_TIMEOUT,
        connect_timeout=CONNECT_TIMEOUT,
        checks=SocketChecks.FULL,
        accept_unsigned_build=None,
    ):
        self._socket_path = socket_path
        self._accept_unsigned_build = accept_unsigned_build
        self._pin_socket = pin_socket
        self._checks = SocketChecks(checks)
        # The path this thread's last call dialed, for error messages.
        self._dialed = threading.local()
        # Guards pinning, so the first lookup is the one every thread keeps.
        self._pin_lock = threading.Lock()
        self._timeout = timeout
        self._connect_timeout = connect_timeout

    @property
    def socket_path(self):
        """The socket the last call dialed, or the one the next would.

        Before any call, it's advisory unless the socket is pinned: the
        next call looks the socket up again. A pinned client keeps this
        lookup for every call.
        """
        if self._socket_path is not None:
            return self._socket_path
        last_socket_path = getattr(self._dialed, 'socket_path', None)
        if last_socket_path is not None:
            return last_socket_path
        if self._pin_socket:
            return self._resolve_socket_path()
        return default_socket_path()

    def get_credentials(self, name, account_id=None, role_name=None):
        """Return short-lived credentials, refreshed by the credential daemon
        if needed.

        SSO credentials need the account and role. The credential daemon names
        the credential in ``credential``, in the request and the reply.
        """
        params = {'credential': name}
        if account_id is not None:
            params['account_id'] = account_id
        if role_name is not None:
            params['role_name'] = role_name
        return self._call(
            'credential/get', params, max_line_bytes=MAX_REPLY_LINE_BYTES
        )

    def _call(
        self,
        method,
        params=None,
        on_progress=None,
        timeout=None,
        max_line_bytes=MAX_MESSAGE_BYTES,
    ):
        logger.debug('Calling the credential daemon %s', method)
        # The call timeout covers connecting and the call. Calls that wait
        # on the customer pass their own, longer one.
        call_timeout = timeout or self._timeout
        deadline = time.monotonic() + call_timeout
        path = self._resolve_socket_path()
        with _Connection.open(
            path,
            min(self._connect_timeout, call_timeout),
            checks=self._checks,
            accept_unsigned_build=self._accept_unsigned_build,
        ) as connection:
            return connection.call(
                method,
                params,
                on_progress,
                deadline,
                call_timeout,
                max_line_bytes,
            )

    def probe(self):
        """Connect to the socket the next call would dial, and close the
        connection. Nothing is sent.

        A pinned client keeps that socket for its later calls. Raises what
        a call would if nothing answers there or a check fails.
        """
        path = self._resolve_socket_path()
        _Connection.open(
            path,
            min(self._connect_timeout, self._timeout),
            checks=self._checks,
            accept_unsigned_build=self._accept_unsigned_build,
        ).close()

    def _resolve_socket_path(self):
        if self._socket_path is not None:
            return self._socket_path
        if self._pin_socket:
            with self._pin_lock:
                if self._socket_path is None:
                    self._socket_path = default_socket_path()
                path = self._socket_path
        else:
            path = default_socket_path()
        self._dialed.socket_path = path
        return path
