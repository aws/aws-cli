# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import contextlib
import errno
import os
import socket
from unittest import mock

import botocore.credential_daemon.host
import botocore.credential_daemon.transport


class _SocketModule:
    """``socket`` that records each socket the daemon client makes."""

    def __init__(self, error_number=None):
        self._error_number = error_number
        self.made = []

    def socket(self, family, kind):
        if self._error_number is not None:
            self.made.append((family, kind))
            number = self._error_number
            raise OSError(number, os.strerror(number))
        sock = socket.socket(family, kind)
        self.made.append(sock)
        return sock

    def __getattr__(self, name):
        return getattr(socket, name)


@contextlib.contextmanager
def _patched(module):
    with mock.patch.object(
        botocore.credential_daemon.transport, 'socket', module
    ):
        yield module


def no_unix_sockets(error_number):
    """Make the daemon client's ``socket.socket`` fail with ``error_number``."""
    return _patched(_SocketModule(error_number))


def recorded_sockets():
    """Record the sockets the daemon client makes in ``.made``."""
    return _patched(_SocketModule())


@contextlib.contextmanager
def unsupported_platform(cause):
    """Make the daemon client raise its unsupported-platform error."""
    if cause == 'no-unix-sockets':
        with no_unix_sockets(errno.EAFNOSUPPORT):
            yield
    else:
        with mock.patch.object(
            botocore.credential_daemon.host.os, 'geteuid', side_effect=OSError
        ):
            yield
