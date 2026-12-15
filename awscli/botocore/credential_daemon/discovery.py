# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where the credential daemon's socket is."""

import enum
import logging
import os

from botocore.credential_daemon.config import DAEMON_SOCKET_ENV_VAR
from botocore.credential_daemon.host import Host
from botocore.credential_daemon.text import _os_error, strip_control_characters
from botocore.exceptions import (
    CredentialDaemonNotRunningError,
    CredentialDaemonUntrustedSocketError,
)

logger = logging.getLogger('botocore.credential_daemon')


# Usually a link to the daemon's own socket.
HOME_SOCKET_DIR_NAME = '.aws'
HOME_SOCKET_FILE_NAME = 'credential-daemon.sock'
# How messages show the path.
SHOWN_HOME_SOCKET = f'~/{HOME_SOCKET_DIR_NAME}/{HOME_SOCKET_FILE_NAME}'


# What to do when no location applies.
NO_SOCKET_REMEDY = (
    'To use the credential daemon, install it, link its socket, or set '
    f'{DAEMON_SOCKET_ENV_VAR}.'
)
# What to do when a socket was dialed but the daemon didn't answer.
START_REMEDY = (
    'Start the credential daemon, or set '
    f'{DAEMON_SOCKET_ENV_VAR} to its socket.'
)


class SocketSituation(str, enum.Enum):
    """What a connection error found at the socket, for callers that add advice."""

    # No location applied, so nothing was dialed.
    NO_SOCKET = 'no_socket'
    # The home socket is a link whose target is missing.
    DANGLING_LINK = 'dangling_link'
    # The home socket is a link to a socket nothing listens on.
    LINK_NOT_ANSWERING = 'link_not_answering'
    # The process serving the socket isn't the signed daemon (macOS).
    UNSIGNED_DAEMON = 'unsigned_daemon'
    # UNSIGNED_DAEMON at the macOS system socket, where a caller may
    # accept an unsigned build.
    UNSIGNED_SYSTEM_DAEMON = 'unsigned_system_daemon'
    # A caller accepts an unsigned build, but the socket isn't the macOS
    # system socket, so nothing was dialed.
    UNSIGNED_BUILD_ELSEWHERE = 'unsigned_build_elsewhere'


class HomeSocketPath(str):
    """``~/.aws/credential-daemon.sock`` as found by discovery."""


class NoSocketPath(str):
    """What discovery returns when no location applies."""


def socket_override(environ=None):
    """The path ``AWS_CREDENTIAL_DAEMON_SOCKET`` names, or None if unset or empty."""
    return Host.current(environ).environ.get(DAEMON_SOCKET_ENV_VAR) or None


def default_socket_path(environ=None, platform=None):
    """Return the socket to dial, or None where the daemon doesn't run."""
    host = Host.current(environ, platform)
    environ = host.environ
    override = socket_override(environ)
    if override:
        # A relative path depends on the cwd, so it counts as unset. An
        # absolute one is used alone: no fallback if it fails.
        if os.path.isabs(override):
            logger.debug(
                'Using the credential daemon socket from %s: %r',
                DAEMON_SOCKET_ENV_VAR,
                override,
            )
            return override
        logger.debug(
            'Ignored %s=%r: it isn\'t an absolute path, so it counts as '
            'unset.',
            DAEMON_SOCKET_ENV_VAR,
            override,
        )
    if not host.runs_credential_daemon():
        return None
    path = home_socket_path(environ)
    if path is None:
        logger.debug(
            'Skipped %s: HOME=%r isn\'t an absolute path.',
            SHOWN_HOME_SOCKET,
            environ.get('HOME'),
        )
        return NoSocketPath('')
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        logger.debug('Nothing is at %r, so no socket applies.', path)
        return NoSocketPath(path)
    except OSError:
        # Something may be there the process can't see; the connection's
        # check reports it.
        pass
    logger.debug('Using %r -> %r', path, os.path.realpath(path))
    return HomeSocketPath(path)


def home_socket_path(environ=None):
    """``HOME/.aws/credential-daemon.sock``, or None if ``HOME`` isn't absolute."""
    home = Host.current(environ).home
    if home is None:
        return None
    return os.path.join(home, HOME_SOCKET_DIR_NAME, HOME_SOCKET_FILE_NAME)


def check_home_socket(path):
    """Raise if nothing is at the home socket path, its link target is gone,
    or it can't be looked at."""
    shown = strip_control_characters(path)
    # Only a missing link or folder is no socket (_unchecked).
    try:
        os.lstat(path)
    except OSError as e:
        raise _unchecked(shown, e) from e
    if os.path.islink(path):
        # A dangling link gets its own message, naming the link the customer
        # set up and can fix.
        try:
            os.stat(path)
        except (FileNotFoundError, NotADirectoryError) as e:
            raise _dangling_link(path) from e
        except OSError:
            # check_socket reports it, such as a link loop.
            pass


def _dangling_link(path):
    try:
        target = os.readlink(path)
    except OSError:
        target = '?'
    return CredentialDaemonNotRunningError(
        error_msg=(
            'The credential daemon isn\'t running: '
            f'{strip_control_characters(path)} points to '
            f'{strip_control_characters(target)}, which isn\'t there.'
        ),
        situation=SocketSituation.DANGLING_LINK,
    )


def _no_socket(path):
    if path:
        where = f'there\'s no socket at {strip_control_characters(path)}'
    else:
        where = (
            f'HOME isn\'t an absolute path, so there\'s no '
            f'{SHOWN_HOME_SOCKET} to connect to'
        )
    return CredentialDaemonNotRunningError(
        error_msg=(
            f'The credential daemon isn\'t running: {where}. '
            f'{NO_SOCKET_REMEDY}'
        ),
        situation=SocketSituation.NO_SOCKET,
    )


def _connect_failed_situation(path, via_home_socket):
    # On macOS the per-user socket file stays after an uninstall, so the
    # link may be all that's left.
    if via_home_socket and os.path.islink(path):
        return SocketSituation.LINK_NOT_ANSWERING
    return None


def _untrusted(shown, reason, situation=None):
    return CredentialDaemonUntrustedSocketError(
        error_msg=(
            f'The credential daemon socket {shown} isn\'t trusted, so '
            f'nothing was sent to it: {reason}.'
        ),
        situation=situation,
    )


def _not_running(shown, reason):
    return CredentialDaemonNotRunningError(
        error_msg=(
            'The credential daemon isn\'t running: can\'t connect to '
            f'{shown}: {reason}. {START_REMEDY}'
        )
    )


def _unchecked(shown, error, what='it'):
    """The error for an OSError or ValueError that kept ``what``, on the
    way to the socket, from being resolved or looked at.

    Only a missing file or folder (``ENOENT``, ``ENOTDIR``) or a NUL in the
    path (``ValueError``, which can name no file) is no socket, so
    NOT_RUNNING. Any other error is UNTRUSTED_SOCKET: for example
    ``EACCES`` from ~/.aws mode 700 owned by another user, or ``ELOOP`` from
    a link loop in a folder on the way. "Start the daemon" is the wrong
    remedy there, and a check that can't finish isn't trusted.
    """
    if isinstance(error, ValueError):
        return _not_running(shown, str(error))
    if isinstance(error, (FileNotFoundError, NotADirectoryError)):
        return _not_running(shown, _os_error(error))
    return _untrusted(shown, f'{what} can\'t be checked: {_os_error(error)}')
