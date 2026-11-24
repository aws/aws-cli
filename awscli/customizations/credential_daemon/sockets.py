# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The AWS credential daemon's own socket, which the CLI links
~/.aws/credential-daemon.sock to, and notes on socket discovery for the
CLI's commands to show."""

import os

from botocore.credential_daemon.config import DAEMON_SOCKET_ENV_VAR
from botocore.credential_daemon.discovery import (
    SHOWN_HOME_SOCKET,
    home_socket_path,
    socket_override,
)
from botocore.credential_daemon.host import Host
from botocore.credential_daemon.text import strip_control_characters
from botocore.credential_daemon.trust import (
    LINUX_OWN_SOCKET_PATH,
    OWN_SOCKET_DIR_NAME,
    OWN_SOCKET_FILE_NAME,
)

# The per-user data folder on macOS, relative to HOME, where the AWS
# credential daemon's signed package puts its per-user socket.
MACOS_USER_DATA_SUBPATH = os.path.join('Library', 'Application Support')


def own_socket_path(environ=None, platform=None):
    """The AWS credential daemon's own socket, which the link points at.

    Its per-user socket on macOS, under ``HOME`` (None if ``HOME`` isn't
    an absolute path), and its system socket on Linux. None where it
    doesn't run.
    """
    host = Host.current(environ, platform)
    if host.platform == 'darwin':
        home = host.home
        if home is None:
            return None
        return os.path.join(
            home,
            MACOS_USER_DATA_SUBPATH,
            OWN_SOCKET_DIR_NAME,
            OWN_SOCKET_FILE_NAME,
        )
    if host.platform.startswith('linux'):
        return LINUX_OWN_SOCKET_PATH
    return None


def _too_long(path, platform):
    """``(size, limit)`` when ``path`` is too long to dial, else None."""
    size = len(os.fsencode(path))
    limit = Host.current(platform=platform).sun_path_size()
    if size >= limit:
        return size, limit
    return None


def socket_discovery_notes(environ=None, platform=None):
    """Why socket discovery passed over a location the customer may have
    meant, one line each, for a CLI command to show.

    ``~/.aws/credential-daemon.sock`` skipped because HOME isn't absolute,
    or with a path too long to dial, and an ``AWS_CREDENTIAL_DAEMON_SOCKET``
    that isn't absolute. Nothing at ``~/.aws/credential-daemon.sock`` gets
    no note: the error then says what to do. This changes nothing about
    discovery: ``default_socket_path`` logs the same at debug, and the
    credential provider shows nothing.
    """
    host = Host.current(environ, platform)
    environ = host.environ
    notes = []
    override = socket_override(environ)
    if override:
        if os.path.isabs(override):
            return notes
        notes.append(
            f'{DAEMON_SOCKET_ENV_VAR} isn\'t an absolute path, so it was '
            f'ignored: {strip_control_characters(override)}'
        )
    if not host.runs_credential_daemon():
        return notes
    path = home_socket_path(environ)
    if path is None:
        notes.append(
            f'HOME isn\'t an absolute path, so {SHOWN_HOME_SOCKET} was '
            'skipped.'
        )
        return notes
    too_long = _too_long(path, host.platform)
    if too_long is not None:
        size, limit = too_long
        notes.append(
            f'The credential daemon socket path is {size} bytes, over the '
            f'limit of {limit - 1}, so it can\'t be dialed: '
            f'{strip_control_characters(path)}'
        )
    return notes
