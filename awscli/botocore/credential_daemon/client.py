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

logger = logging.getLogger('botocore.credential_daemon')


class CredentialDaemonClient:
    """Calls the credential daemon's JSON-RPC API."""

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
        """The socket the last call dialed, or the one the next would."""
        if self._socket_path is not None:
            return self._socket_path
        last_socket_path = getattr(self._dialed, 'socket_path', None)
        if last_socket_path is not None:
            return last_socket_path
        if self._pin_socket:
            return self._resolve_socket_path()
        return default_socket_path()

    def get_credentials(self, name, account_id=None, role_name=None):
        """Return short-lived credentials for the credential called ``name``."""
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
        """Connect to the socket the next call would dial, then close it."""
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
