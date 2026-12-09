# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Checks on who put the credential daemon's socket there, before sending."""

import os
import socket
import stat
import struct
import sys

from botocore.credential_daemon.discovery import (
    _not_running,
    _unchecked,
    _untrusted,
)
from botocore.credential_daemon.host import Host
from botocore.credential_daemon.text import _os_error, strip_control_characters
from botocore.exceptions import CredentialDaemonNotRunningError

# The credential daemon's own system socket paths on Linux and macOS.
OWN_SOCKET_DIR_NAME = 'credsd'
OWN_SOCKET_FILE_NAME = 'credsd.sock'
LINUX_OWN_SOCKET_PATH = os.path.join(
    '/run', OWN_SOCKET_DIR_NAME, OWN_SOCKET_FILE_NAME
)
MACOS_OWN_SOCKET_PATH = os.path.join(
    '/var/run', OWN_SOCKET_DIR_NAME, OWN_SOCKET_FILE_NAME
)

# A user namespace shows every uid it doesn't map as this one. It never counts
# as the caller, root or the socket's owner.
OVERFLOW_UID = 65534
_OVERFLOW_EUID_REASON = (
    f'you\'re running as uid {OVERFLOW_UID}, which a user namespace also '
    'shows for users it doesn\'t map, so the socket\'s owner can\'t be checked'
)
# macOS SOL_LOCAL and LOCAL_PEERCRED from <sys/un.h>, and sizeof(struct xucred).
_SOL_LOCAL = 0
_LOCAL_PEERCRED = 1
_XUCRED_SIZE = 76
# The struct xucred cr_version this layout is for.
_XUCRED_VERSION = 0


def shown_socket(given, resolved):
    """The socket path for a message: as given, then the resolved path if it differs."""
    shown = strip_control_characters(given)
    if resolved == given:
        return shown
    return f'{shown} ({strip_control_characters(resolved)})'


def system_socket_paths(platform=None):
    """The credential daemon's resolved system socket paths, trusted by where they are."""
    if platform is None:
        platform = sys.platform
    if platform == 'darwin':
        # Only /var/run is resolved, not the credsd folder in it: the daemon
        # group can write there, so a link must not name another socket.
        folder, name = os.path.split(MACOS_OWN_SOCKET_PATH)
        run, credsd = os.path.split(folder)
        return frozenset((os.path.join(os.path.realpath(run), credsd, name),))
    if platform.startswith('linux'):
        return frozenset((os.path.realpath(LINUX_OWN_SOCKET_PATH),))
    return frozenset()


def check_socket(path):
    """Check who can have put the socket at ``path`` there, before dialing."""
    shown = strip_control_characters(path)
    # No socket is not-running whoever the caller is, not a trust error
    # (_unchecked).
    try:
        canon = os.path.realpath(path)
        sock_st = os.lstat(canon)
    except (OSError, ValueError) as e:
        raise _unchecked(shown, e) from e
    shown = shown_socket(path, canon)
    if stat.S_ISLNK(sock_st.st_mode):
        # A link realpath couldn't resolve (a loop such as d.sock ->
        # d.sock), or one swapped in after it: not trusted.
        raise _untrusted(shown, 'it\'s a link that can\'t be resolved')
    if not stat.S_ISSOCK(sock_st.st_mode):
        raise _not_running(shown, 'it isn\'t a socket')
    if not (sys.platform.startswith('linux') or sys.platform == 'darwin'):
        raise _untrusted(shown, 'it can\'t be checked on this platform')
    euid = Host.current().effective_uid()
    if euid == OVERFLOW_UID:
        raise _untrusted(shown, _OVERFLOW_EUID_REASON)
    owner = sock_st.st_uid
    if canon in system_socket_paths():
        if owner == OVERFLOW_UID:
            raise _untrusted(
                shown,
                f'the socket is owned by uid {OVERFLOW_UID}, which a user '
                'namespace also shows for users it doesn\'t map',
            )
        root_only = _system_socket_root_only()
        if root_only and owner != 0:
            raise _untrusted(
                shown, f'the socket is owned by uid {owner}, not by root'
            )
        folder = os.path.dirname(canon)
        folder_st = _lstat_folder(shown, folder)
        allowed = (0,) if root_only else (0, owner)
        if folder_st.st_uid == OVERFLOW_UID or folder_st.st_uid not in allowed:
            by = 'root' if root_only else 'root or the socket\'s owner'
            raise _untrusted(
                shown,
                f'its folder {strip_control_characters(folder)} is owned '
                f'by uid {folder_st.st_uid}, not by {by}',
            )
        if folder_st.st_mode & 0o022:
            raise _untrusted(
                shown,
                f'its folder {strip_control_characters(folder)} is '
                'writable by other users (mode '
                f'{stat.S_IMODE(folder_st.st_mode):04o}). Run \'chmod go-w '
                f'{strip_control_characters(folder)}\' as root',
            )
        return canon, owner
    _check_folders(shown, os.path.dirname(canon), euid)
    if owner not in (0, euid):
        raise _untrusted(
            shown,
            f'the socket is owned by uid {owner}, not by you or root',
        )
    return canon, owner


def _system_socket_root_only():
    # On macOS /private/var/run is group-writable, so only root may own the
    # system socket and its folder. On Linux systemd gives them to the daemon.
    return sys.platform == 'darwin'


def check_socket_folders(path):
    """Check the folders on the way to ``path``, not the socket file or the peer."""
    shown = strip_control_characters(path)
    if not (sys.platform.startswith('linux') or sys.platform == 'darwin'):
        raise _untrusted(shown, 'it can\'t be checked on this platform')
    euid = Host.current().effective_uid()
    if euid == OVERFLOW_UID:
        raise _untrusted(shown, _OVERFLOW_EUID_REASON)
    try:
        canon = os.path.realpath(path)
    except (OSError, ValueError) as e:
        raise _unchecked(shown, e) from e
    shown = shown_socket(path, canon)
    _check_folders(shown, os.path.dirname(canon), euid, missing_ok=True)


def _check_folders(shown, canon_dir, euid, missing_ok=False):
    # Every folder from / down to canon_dir, not following links. With
    # missing_ok, only a missing folder (not running) ends the walk.
    folder = '/'
    for name in [''] + [part for part in canon_dir.split('/') if part]:
        folder = os.path.join(folder, name)
        try:
            st = _lstat_folder(shown, folder)
        except CredentialDaemonNotRunningError:
            if missing_ok:
                return
            raise
        _check_folder(shown, folder, st, euid)


def _lstat_folder(shown, folder):
    # A folder that's gone means no socket; one that can't be checked isn't
    # trusted.
    try:
        st = os.lstat(folder)
    except OSError as e:
        raise _unchecked(
            shown, e, f'the folder {strip_control_characters(folder)}'
        ) from e
    # The path was resolved first, so a link here was swapped in after realpath.
    # A link's owner and mode say nothing about where it leads.
    if not stat.S_ISDIR(st.st_mode):
        raise _untrusted(
            shown, f'{strip_control_characters(folder)} isn\'t a folder'
        )
    return st


def _check_folder(shown, folder, st, euid):
    folder_shown = strip_control_characters(folder)
    if st.st_uid not in (0, euid):
        raise _untrusted(
            shown,
            f'the folder {folder_shown} is owned by uid {st.st_uid}, not by '
            'you or root',
        )
    if st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
        # The fix ends the message: go-w, not g-w, since others may write too.
        # Only root can change a folder root owns, so the hint says so.
        as_root = ' as root' if st.st_uid == 0 and euid != 0 else ''
        raise _untrusted(
            shown,
            f'the folder {folder_shown} is writable by other users (mode '
            f'{stat.S_IMODE(st.st_mode):04o}). Run \'chmod go-w '
            f'{folder_shown}\'{as_root}, or move the socket to a folder only '
            'you can write to',
        )


def check_peer(sock, path, owner, given=None):
    """Check which user set up the connected socket ``sock``."""
    shown = shown_socket(path if given is None else given, path)
    try:
        uid = _peer_uid(sock)
    except (OSError, ValueError, struct.error) as e:
        reason = _os_error(e) if isinstance(e, OSError) else str(e)
        raise _untrusted(
            shown, f'the user serving it couldn\'t be identified: {reason}'
        ) from e
    # At the macOS system socket only root passes: launchd's peer is always uid
    # 0, and a process in the daemon group could swap the folder for its own.
    if _system_socket_root_only() and path in system_socket_paths():
        if uid != 0:
            raise _untrusted(
                shown, f'the process serving it runs as uid {uid}, not as root'
            )
        return
    allowed = {Host.current().effective_uid(), 0, owner} - {OVERFLOW_UID}
    if uid not in allowed:
        raise _untrusted(
            shown,
            f'the process serving it runs as uid {uid}, not as you, root or '
            'the socket\'s owner',
        )


def _peer_uid(sock):
    """The uid of the process on the other end of the connected ``sock``."""
    if sys.platform.startswith('linux'):
        # struct ucred: pid_t, then uid_t and gid_t, which are unsigned.
        raw = sock.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('iII')
        )
        _pid, uid, _gid = struct.unpack('iII', raw)
        return uid
    if sys.platform == 'darwin':
        raw = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED_SIZE)
        version, uid = struct.unpack_from('=II', raw)
        # Another layout could put something else where cr_uid is.
        if version != _XUCRED_VERSION:
            raise ValueError(f'unknown xucred version {version}')
        return uid
    raise OSError('no peer credentials on this platform')
