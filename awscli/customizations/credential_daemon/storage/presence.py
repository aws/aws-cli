# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Whether the credential daemon runs here and can be used now."""

import logging
import os
import socket
from dataclasses import dataclass
from enum import Enum

from botocore.credential_daemon.discovery import (
    HomeSocketPath,
    SocketSituation,
    default_socket_path,
    socket_override,
)
from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
    CredentialDaemonTimeoutError,
    CredentialDaemonUntrustedSocketError,
)

from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.sockets import (
    socket_discovery_notes,
)
from awscli.customizations.credential_daemon.unsigned_build import (
    unsigned_build_warning,
)
from awscli.customizations.exceptions import ConfigurationError

LOG = logging.getLogger('awscli.customizations.credential_daemon.storage')


def unavailable_error(client):
    """None if the daemon answers a credential/list on ``client``, else the error."""
    try:
        client.list_credentials()
    except CredentialDaemonError as e:
        LOG.debug('The credential daemon isn\'t available: %s', e)
        return e
    return None


class Presence(Enum):
    """Whether a credential daemon is here."""

    RUNNING = 'running'
    # Something is at the socket but didn't answer, or failed: a stopped,
    # hung or broken credential daemon.
    STOPPED = 'stopped'
    # Nothing is at the socket (``credential_daemon_absent``).
    ABSENT = 'absent'
    # It doesn't run on this platform, such as Windows.
    UNSUPPORTED_PLATFORM = 'unsupported-platform'
    # The CLI didn't trust what's at the socket, and sent nothing.
    UNTRUSTED = 'untrusted'

    @property
    def absent(self):
        """Whether this machine has no credential daemon to use."""
        return self in (Presence.ABSENT, Presence.UNSUPPORTED_PLATFORM)


def detect_presence(error, socket_path):
    """The ``Presence`` shown by the last call's ``error`` and the socket path."""
    if not credential_daemon_runs_here():
        return Presence.UNSUPPORTED_PLATFORM
    if error is None:
        return Presence.RUNNING
    if isinstance(error, CredentialDaemonUntrustedSocketError):
        return Presence.UNTRUSTED
    if not isinstance(error, CredentialDaemonNotRunningError) or isinstance(
        error, CredentialDaemonTimeoutError
    ):
        return Presence.STOPPED
    if socket_path_present(socket_path):
        return Presence.STOPPED
    return Presence.ABSENT


def credential_daemon_absent(error, socket_path):
    """Whether ``error`` means this machine has no credential daemon."""
    return detect_presence(error, socket_path).absent


def socket_path_present(socket_path):
    """Whether anything is at ``socket_path``."""
    if not socket_path:
        return False
    # The home link is followed, so a link to nothing counts as no daemon.
    # Any other path counts if anything is there, a link to nothing too.
    check = os.stat if isinstance(socket_path, HomeSocketPath) else os.lstat
    try:
        check(socket_path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def credential_daemon_runs_here():
    """Whether the credential daemon runs on this platform."""
    return hasattr(socket, 'AF_UNIX') and (
        default_socket_path(environ={}) is not None
    )


@dataclass(frozen=True)
class Availability:
    """What the storage question needs to know about the credential daemon."""

    # Whether it answered a credential/list.
    available: bool
    # Whether the socket discovery notes go before the question.
    discovery_notes: bool = False
    # Why an installed credential daemon can't be used, said once per
    # command; else None.
    unusable: object = None
    # AWS_CREDENTIAL_DAEMON_SOCKET, when ``unusable`` is a failure at the
    # socket it names; else None.
    named_socket: object = None


class DaemonAvailability:
    """Whether the credential daemon can be used now, asked once per command."""

    def __init__(self, session, client=None):
        self._session = session
        self._client = client
        self._available = None
        # Why the last check failed, and the socket it dialed.
        self._unavailable = None
        self._notes_given = False

    def available(self):
        """Whether the credential daemon answers a credential/list."""
        if self._available is None and (
            self._client is None and not credential_daemon_runs_here()
        ):
            # Nothing to ask about, and nothing to say.
            self._available = False
        if self._available is None:
            client = self._client
            if client is None:
                client = CredentialDaemonClient(
                    accept_unsigned_build=unsigned_build_warning(self._session)
                )
            error = unavailable_error(client)
            if (
                getattr(error, 'situation', None)
                is SocketSituation.UNSIGNED_BUILD_ELSEWHERE
            ):
                # The option, not the socket, is wrong: refuse, as every
                # other call that sends a secret does.
                raise ConfigurationError(str(error)) from error
            self._available = error is None
            if error is not None:
                self._unavailable = (
                    error,
                    getattr(client, "socket_path", None),
                )
        return self._available

    def check(self):
        """``available()`` as an ``Availability`` for the storage question."""
        available = self.available()
        variable = self._socket_variable()
        silent = not available and self._installed_but_silent()
        installed = available or silent or self._named_socket_failed(variable)
        unusable = None
        named_socket = None
        if not available and installed:
            unusable, _ = self._unavailable
            # Once per command.
            self._unavailable = None
            if not silent:
                named_socket = variable
        return Availability(
            available=available,
            discovery_notes=installed or variable is not None,
            unusable=unusable,
            named_socket=named_socket,
        )

    def notes(self):
        """The socket discovery notes, the first time they're asked for."""
        if self._notes_given or self._client is not None:
            return []
        self._notes_given = True
        return socket_discovery_notes()

    def socket_present(self):
        """Whether a daemon socket is here, without calling the daemon."""
        if self._available:
            return True
        if self._client is not None:
            return socket_path_present(
                getattr(self._client, 'socket_path', None)
            )
        if not credential_daemon_runs_here():
            return False
        return socket_path_present(default_socket_path())

    def _socket_variable(self):
        """AWS_CREDENTIAL_DAEMON_SOCKET, or None."""
        if not credential_daemon_runs_here():
            return None
        return socket_override()

    def _named_socket_failed(self, variable):
        # Only an absolute AWS_CREDENTIAL_DAEMON_SOCKET is dialed.
        return (
            variable is not None
            and os.path.isabs(variable)
            and self._unavailable is not None
        )

    def _installed_but_silent(self):
        if self._unavailable is None:
            return False
        return not detect_presence(*self._unavailable).absent
