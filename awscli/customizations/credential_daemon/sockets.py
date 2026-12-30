# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon's own socket, and notes on socket discovery for the CLI."""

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
    shown_socket,
)

# The per-user data folder on macOS, relative to HOME, where the signed
# package puts its socket.
MACOS_USER_DATA_SUBPATH = os.path.join('Library', 'Application Support')


def own_socket_path(environ=None, platform=None):
    """The daemon's own socket, which the link points at; None where it doesn't run."""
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
    """``(size, limit, resolved)`` if ``path`` resolves too long to dial."""
    if not os.path.exists(path):
        return None
    resolved = os.path.realpath(path)
    size = len(os.fsencode(resolved))
    limit = Host.current(platform=platform).sun_path_size()
    if size >= limit:
        return size, limit, resolved
    return None


def socket_discovery_notes(environ=None, platform=None):
    """Why socket discovery passed over a location the customer may have meant."""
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
        size, limit, resolved = too_long
        notes.append(
            f'The credential daemon socket path is {size} bytes, over the '
            f'limit of {limit - 1}, so it can\'t be dialed: '
            f'{shown_socket(path, resolved)}'
        )
    return notes
