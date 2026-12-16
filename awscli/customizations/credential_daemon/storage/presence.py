# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Whether the credential daemon runs here and can be used now, and why
it can't be used. Whether it can be installed is in ``platform``."""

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

# One logger name for the package, as before the split, so --debug
# output is the same.
LOG = logging.getLogger('awscli.customizations.credential_daemon.storage')


def unavailable_error(client):
    """None if the credential daemon answers a credential/list on
    ``client``, else the error."""
    try:
        client.list_credentials()
    except CredentialDaemonError as e:
        LOG.debug('The credential daemon isn\'t available: %s', e)
        return e
    return None


class Presence(Enum):
    """Whether a credential daemon is here (``detect_presence``)."""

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
    """The ``Presence`` that what's already known shows: ``error`` is what
    the last call to the credential daemon at ``socket_path`` raised, or
    None if it answered. Nothing is sent; only the socket path is looked
    at."""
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
    """Whether ``error`` means this machine has no credential daemon:
    nothing answered and the socket path isn't there at all, or it's
    ``~/.aws/credential-daemon.sock`` and links to nothing.

    A link to nothing is what's left for other users after an uninstall,
    or in a container that mounts ``~/.aws`` but not the socket. Any other
    failure means something is at the socket: a timeout means something
    is listening, and a refused connection on a socket that's still there
    is a credential daemon that's stopped.

    No socket path at all, or a platform the credential daemon doesn't run
    on, means it's absent too, even with AWS_CREDENTIAL_DAEMON_SOCKET set.
    """
    return detect_presence(error, socket_path).absent


def socket_path_present(socket_path):
    """Whether anything is at ``socket_path``.

    ``~/.aws/credential-daemon.sock`` counts only if its target is there.
    A target the CLI can't reach, such as one in a folder it can't search,
    counts: something is there that the CLI can't use.
    """
    if not socket_path:
        return False
    # The home link is followed, so a link to nothing counts as no
    # daemon. Counting it would make every move back on such a machine
    # report the old copy as not cleared, and logout --all warn on every
    # run, for a daemon that isn't there. Any other path counts if
    # anything is there, a link to nothing too.
    check = os.stat if isinstance(socket_path, HomeSocketPath) else os.lstat
    try:
        check(socket_path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def credential_daemon_runs_here():
    """Whether the credential daemon runs on this platform (macOS or Linux,
    with Unix sockets). Where it doesn't, such as Windows, commands behave
    as an AWS CLI without credential daemon support, whatever
    AWS_CREDENTIAL_DAEMON_SOCKET says, and a profile that uses it is
    refused."""
    return hasattr(socket, 'AF_UNIX') and (
        default_socket_path(environ={}) is not None
    )


@dataclass(frozen=True)
class Availability:
    """What the storage question needs to know about the credential daemon
    (``DaemonAvailability.check``)."""

    # Whether it answered a credential/list.
    available: bool
    # Whether the socket discovery notes go before the question: the
    # credential daemon is installed, or AWS_CREDENTIAL_DAEMON_SOCKET is
    # set.
    discovery_notes: bool = False
    # Why an installed credential daemon can't be used, said once per
    # command; else None.
    unusable: object = None
    # AWS_CREDENTIAL_DAEMON_SOCKET, when ``unusable`` is a failure at the
    # socket it names; else None.
    named_socket: object = None


class DaemonAvailability:
    """Whether the credential daemon can be used now, for one command: it's
    asked once, and what it said is kept.

    ``client`` is a ``CredentialDaemonClient`` to ask instead of the one
    socket discovery finds (tests). Without it, the client accepts an
    unsigned build as ``session``'s command line says, and the command
    fails if that can't apply here.
    """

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
            # As an AWS CLI without credential daemon support: nothing to
            # ask about, and nothing to say.
            self._available = False
        if self._available is None:
            client = self._client
            if client is None:
                # The call timeout every other command's call has.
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
        """``available()``, for the storage question, as an
        ``Availability``: whether the discovery notes go first, and why an
        installed credential daemon can't be used, which is given once per
        command. A machine without the credential daemon gets neither,
        unless AWS_CREDENTIAL_DAEMON_SOCKET is set: the customer chose a
        socket, so they're told why it isn't used."""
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
        """The socket discovery notes, the first time they're asked for in
        a command, else none. Discovery reads os.environ, so the notes do
        too."""
        # A DaemonAvailability given a client (tests) doesn't look the
        # socket up.
        if self._notes_given or self._client is not None:
            return []
        self._notes_given = True
        return socket_discovery_notes()

    def socket_present(self):
        """Whether a credential daemon's socket is here, from the file
        system: a reminder to switch doesn't call the credential daemon,
        which could wait for the call timeout. A stopped credential
        daemon counts."""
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
        """AWS_CREDENTIAL_DAEMON_SOCKET, or None if it's unset or empty, or
        the credential daemon doesn't run here."""
        if not credential_daemon_runs_here():
            return None
        return socket_override()

    def _named_socket_failed(self, variable):
        # An absolute AWS_CREDENTIAL_DAEMON_SOCKET is the socket dialed,
        # so the failure names it, even with nothing there. A relative one
        # is ignored, and its discovery note says so.
        return (
            variable is not None
            and os.path.isabs(variable)
            and self._unavailable is not None
        )

    def _installed_but_silent(self):
        # A machine without the credential daemon sees the same output as
        # an AWS CLI without credential daemon support.
        if self._unavailable is None:
            return False
        return not detect_presence(*self._unavailable).absent
