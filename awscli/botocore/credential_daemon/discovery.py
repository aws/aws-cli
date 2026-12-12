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

# One logger name for the package, as before the split, so --debug
# output is the same.
logger = logging.getLogger('botocore.credential_daemon')


# The one socket path the SDKs look at after the variable (SEP, Socket
# location): ~/.aws/credential-daemon.sock, usually a link to the daemon's own
# socket, which the tool that installs the daemon creates.
HOME_SOCKET_DIR_NAME = '.aws'
HOME_SOCKET_FILE_NAME = 'credential-daemon.sock'
# How messages show the path, with ~ and /. It's never opened.
SHOWN_HOME_SOCKET = f'~/{HOME_SOCKET_DIR_NAME}/{HOME_SOCKET_FILE_NAME}'


# What to do when no location applies, as the SEP's NOT_RUNNING remedy
# says it: install the credential daemon, link its socket, or point the
# variable at it.
NO_SOCKET_REMEDY = (
    'To use the credential daemon, install it, link its socket, or set '
    f'{DAEMON_SOCKET_ENV_VAR}.'
)
# What to do when a socket was dialed but the credential daemon didn't
# answer: the connect failed or timed out, or a call timed out. The SEP's
# Errors table says these must say how to start the daemon.
START_REMEDY = (
    'Start the credential daemon, or set '
    f'{DAEMON_SOCKET_ENV_VAR} to its socket.'
)


class SocketSituation(str, enum.Enum):
    """What a connection error found at the socket (its ``situation``), for
    a caller that adds its own advice. None is any other failure."""

    # No location applied, so nothing was dialed: there's nothing to start.
    # The message ends with NO_SOCKET_REMEDY.
    NO_SOCKET = 'no_socket'
    # ~/.aws/credential-daemon.sock is a link whose target is missing.
    DANGLING_LINK = 'dangling_link'
    # ~/.aws/credential-daemon.sock is a link to a socket nothing listens
    # on.
    LINK_NOT_ANSWERING = 'link_not_answering'
    # The process serving the socket isn't the signed credential daemon
    # (macOS).
    UNSIGNED_DAEMON = 'unsigned_daemon'


class HomeSocketPath(str):
    """``~/.aws/credential-daemon.sock`` as found by discovery (location 2).

    It's checked before it's dialed (``check_home_socket``), which a path
    from ``AWS_CREDENTIAL_DAEMON_SOCKET`` or a caller isn't.
    """


class NoSocketPath(str):
    """What discovery returns when no location applies. It's never dialed:
    a connect fails at once as not running, and says how to set the
    credential daemon up.

    Its value is the ``~/.aws/credential-daemon.sock`` path that wasn't
    there, or the empty string if ``HOME`` isn't an absolute path.
    """


def socket_override(environ=None):
    """The socket path ``AWS_CREDENTIAL_DAEMON_SOCKET`` names, or None if
    it's unset or empty. The one place that variable is read. It stays
    environment-only, not a session config variable: for example, nothing in
    ``~/.aws/config`` can point a program at another socket. Whether the
    path is absolute is for the caller: discovery ignores a relative one, and
    callers that explain why can say so.
    """
    return Host.current(environ).environ.get(DAEMON_SOCKET_ENV_VAR) or None


def default_socket_path(environ=None, platform=None):
    """Return the socket to dial, or None where the credential daemon doesn't
    run.

    The order matches the SDKs (SEP, Socket location), and nothing else is
    looked at:

    1. ``AWS_CREDENTIAL_DAEMON_SOCKET``, if it's an absolute path. An empty
       or relative value counts as unset.
    2. ``HOME/.aws/credential-daemon.sock``, if anything is there: a socket,
       a link, or a link whose target is missing. It's returned as a
       ``HomeSocketPath``, which the connection checks before dialing.
    3. Nothing: a ``NoSocketPath``, which fails as not running without a
       dial.

    ``HOME`` comes from ``environ``, never from the passwd entry, and an
    unset, empty or relative ``HOME`` skips step 2. If the dial fails, the
    caller doesn't try another location. Callers look the socket up on
    each fetch; nothing here caches it.
    """
    host = Host.current(environ, platform)
    environ = host.environ
    override = socket_override(environ)
    if override:
        # For example, AWS_CREDENTIAL_DAEMON_SOCKET=credsd.sock is ignored
        # as if unset, but =/run/x.sock with nothing there fails as not
        # running. A relative path would depend on the current folder, and
        # falling back after a set path fails would send names to a socket
        # the user didn't point at.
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
        # Something may be there that the process can't see, such as in
        # a ~/.aws it can't search: the connection's check reports it.
        pass
    logger.debug('Using %r -> %r', path, os.path.realpath(path))
    return HomeSocketPath(path)


def home_socket_path(environ=None):
    """``HOME/.aws/credential-daemon.sock``, or None if ``HOME`` isn't an
    absolute path."""
    home = Host.current(environ).home
    if home is None:
        return None
    return os.path.join(home, HOME_SOCKET_DIR_NAME, HOME_SOCKET_FILE_NAME)


def check_home_socket(path):
    """Check ``~/.aws/credential-daemon.sock`` before it's dialed
    (SEP, Socket location).

    Raises ``CredentialDaemonNotRunningError`` if nothing is there any more,
    or if it's a link whose target is missing; that error names the link
    and its target. Raises ``CredentialDaemonUntrustedSocketError`` if the
    link can't be looked at for another reason, such as a ~/.aws the
    caller can't search. A link to a socket that's there passes, and the
    dial then shows whether anything listens on it.
    """
    shown = strip_control_characters(path)
    # As in check_socket: only a missing link or folder is no socket. Any
    # other error, such as EACCES from a ~/.aws the caller can't search,
    # is UNTRUSTED_SOCKET (_unchecked).
    try:
        os.lstat(path)
    except OSError as e:
        raise _unchecked(shown, e) from e
    if os.path.islink(path):
        # A link whose target is gone is "not running". For example, with
        # ~/.aws/credential-daemon.sock pointing to /run/credsd/credsd.sock
        # and no daemon installed, commands say the link points to a socket
        # that isn't there. The later checks would also say not running,
        # but name only the missing target, not the link the customer set
        # up and can fix.
        try:
            os.stat(path)
        except (FileNotFoundError, NotADirectoryError) as e:
            raise _dangling_link(path) from e
        except OSError:
            # check_socket reports it, such as a folder on the way the
            # process can't search, or a link loop.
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
    # No location applies, so nothing is dialed (NoSocketPath).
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
    # A link to a socket nothing listens on: on macOS the per-user socket
    # file stays after an uninstall, so the link may be all that's left.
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
    # An OSError that kept ``what``, on the way to the socket, from being
    # resolved or looked at. Only a missing file or folder (ENOENT,
    # ENOTDIR) is no socket, so NOT_RUNNING. Any other error is
    # UNTRUSTED_SOCKET: for example EACCES from ~/.aws mode 700 owned by
    # another user, or a folder mode 000 above the socket, or ELOOP from a
    # link loop in a folder on the way. Why: "start the daemon" is the
    # wrong remedy, and a check that can't finish isn't trusted.
    if isinstance(error, (FileNotFoundError, NotADirectoryError)):
        return _not_running(shown, _os_error(error))
    return _untrusted(shown, f'{what} can\'t be checked: {_os_error(error)}')
