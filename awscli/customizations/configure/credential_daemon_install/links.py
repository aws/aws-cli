# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Creating, checking and removing the ``~/.aws/credential-daemon.sock`` link."""

import errno
import json
import os
import secrets
import stat

from botocore.credential_daemon.discovery import (
    HOME_SOCKET_DIR_NAME,
    HOME_SOCKET_FILE_NAME,
    SHOWN_HOME_SOCKET,
    check_home_socket,
    home_socket_path,
)
from botocore.credential_daemon.text import strip_control_characters
from botocore.credential_daemon.transport import probe_socket
from botocore.credential_daemon.trust import check_socket_folders
from botocore.exceptions import CredentialDaemonError

from awscli.customizations.configure.credential_daemon_install.release import (
    CREDENTIAL_DAEMON_PRODUCT,
)
from awscli.customizations.credential_daemon.messages import (
    LINK_COMMAND,
    LINK_REMOVE_COMMAND,
    cli_advice_added,
)
from awscli.customizations.exceptions import ConfigurationError


def link_problem(link, target, uid, check_folder=False):
    """Why ``link`` isn't one to remove ('missing', 'elsewhere', ...), or None."""
    if check_folder:
        try:
            folder = os.stat(os.path.dirname(link))
        except FileNotFoundError:
            return 'missing'
        except OSError:
            return 'unsafe'
        if (
            not stat.S_ISDIR(folder.st_mode)
            or folder.st_uid != uid
            or folder.st_mode & 0o022
        ):
            return 'unsafe_folder'
    try:
        entry = os.lstat(link)
    except FileNotFoundError:
        return 'missing'
    except OSError:
        return 'unsafe'
    if not stat.S_ISLNK(entry.st_mode):
        return 'not_link'
    if entry.st_uid != uid:
        return 'unsafe'
    try:
        if os.readlink(link) != target:
            return 'elsewhere'
    except OSError:
        return 'unsafe'
    return None


def remove_own_link(
    link, target, uid, check_folder=False, remedy=LINK_REMOVE_COMMAND
):
    """Remove ``uid``'s link to ``target``; ``(removed, line)``, or None if absent."""
    shown = strip_control_characters(link)
    later = f' To remove it, run: {remedy}' if remedy else ''
    problem = link_problem(link, target, uid, check_folder=check_folder)
    if problem == 'missing':
        return None
    if problem == 'elsewhere':
        return left_elsewhere(link)
    if problem == 'not_link':
        return left_not_link(link)
    if problem == 'unsafe_folder':
        return (
            False,
            f'Left {shown}: another user can change its folder, so it '
            f'wasn\'t removed as root.{later}\n',
        )
    if problem is not None:
        return (
            False,
            f'Left {shown}: the CLI couldn\'t check it, so it wasn\'t '
            f'removed.{later}\n',
        )
    try:
        os.unlink(link)
    except FileNotFoundError:
        return None
    except OSError as e:
        return False, f'Left {shown}: {strip_control_characters(str(e))}.\n'
    return True, f'Removed {shown}.\n'


def left_elsewhere(link):
    return (
        False,
        f'Left {strip_control_characters(link)}: it doesn\'t point to '
        f'{CREDENTIAL_DAEMON_PRODUCT}\'s socket.\n',
    )


def left_not_link(link):
    return (
        False,
        f'Left {strip_control_characters(link)}: it isn\'t a link to '
        f'{CREDENTIAL_DAEMON_PRODUCT}\'s socket.\n',
    )


def unlink_as_user(path, uid, gid):
    """Unlink ``path`` as ``uid`` in a child process; raises OSError if it fails."""
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            os.unlink(path)
            code = 0
        except BaseException:
            pass
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    if os.waitstatus_to_exitcode(status) != 0:
        raise OSError(errno.EPERM, f'couldn\'t remove {path} as uid {uid}')


def link_as_user(entry, target):
    """Link in ``entry``'s home as that user, in a child that drops privileges."""
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.close(read_fd)
            # Uncaught on purpose: if it can't run as the user, the child
            # exits 1 before touching their home.
            if os.geteuid() == 0:
                os.initgroups(entry.pw_name, entry.pw_gid)
                os.setgid(entry.pw_gid)
                os.setuid(entry.pw_uid)
            if entry.pw_uid != os.getuid() or entry.pw_uid != os.geteuid():
                raise OSError(errno.EPERM, 'couldn\'t run as the user')
            try:
                link, replaced = _create_users_link(entry.pw_dir, target)
                result = {'link': link, 'replaced': replaced}
            except (CredentialDaemonError, ConfigurationError, OSError) as e:
                result = {'error': link_error(e)}
            data = json.dumps(result).encode('utf-8')
            while data:
                data = data[os.write(write_fd, data) :]
            code = 0
        except BaseException:
            pass
        finally:
            os._exit(code)
    os.close(write_fd)
    chunks = []
    try:
        with os.fdopen(read_fd, 'rb') as reply:
            chunks.append(reply.read(_LINK_AS_REPLY_BYTES))
    finally:
        _, status = os.waitpid(pid, 0)
    try:
        result = json.loads(b''.join(chunks).decode('utf-8'))
    except ValueError:
        result = None
    if os.waitstatus_to_exitcode(status) != 0 or not isinstance(result, dict):
        raise OSError(errno.EPERM, f'couldn\'t link as uid {entry.pw_uid}')
    if isinstance(result.get('link'), str):
        replaced = result.get('replaced')
        return result['link'], replaced if isinstance(replaced, str) else None
    raise ConfigurationError(str(result.get('error', 'unknown error')))


_LINK_AS_REPLY_BYTES = 64 * 1024


def _probe_socket(target):
    # The checks' errors, in the words the CLI's commands use for them.
    with cli_advice_added():
        probe_socket(target)


def _check_home_socket(link):
    with cli_advice_added():
        check_home_socket(link)


def _check_socket_folders(target):
    with cli_advice_added():
        check_socket_folders(target)


def _create_users_link(home, target):
    """Link as ``link`` does, run as the user in ``link_as_user``'s child."""
    environ = {'HOME': home}
    replaced = replaced_entry(environ, target)
    return create_home_link(target, environ, remedy=None), replaced


def create_home_link(
    target, environ=None, check_target=True, remedy=LINK_COMMAND
):
    """Point the home link at ``target`` and return its path; refuse a non-link."""
    link = home_socket_path(environ)
    if link is None:
        raise ConfigurationError(
            f'HOME isn\'t an absolute path, so there\'s no '
            f'~/{HOME_SOCKET_DIR_NAME} to link in.'
        )
    shown = strip_control_characters(link)
    folder = os.path.dirname(link)
    if not os.path.lexists(folder):
        os.makedirs(folder)
    if os.path.lexists(link):
        mode = os.lstat(link).st_mode
        if not (stat.S_ISLNK(mode) or stat.S_ISSOCK(mode)):
            # Install prints its own remedy, once: who runs link, and how,
            # differs (as the user, or not at all for root's under sudo).
            then = f', then run: {remedy}' if remedy else ' first'
            raise ConfigurationError(
                f'{shown} is there and isn\'t a link or a socket, so it was '
                f'left. Remove it{then}.'
            )
    if check_target:
        _probe_socket(target)
    else:
        # The socket and its peer are checked when the link is used; the
        # folders a socket could be replaced in are checked now.
        _check_socket_folders(target)
    tmp = os.path.join(
        folder,
        f'.{HOME_SOCKET_FILE_NAME}.{os.getpid()}.{secrets.token_hex(4)}',
    )
    os.symlink(target, tmp)
    try:
        if hasattr(os, 'lchmod'):
            # macOS gives links 0755; the mode means nothing, but 0600
            # doesn't look writable by others.
            try:
                os.lchmod(tmp, 0o600)
            except (OSError, NotImplementedError):
                pass
        os.replace(tmp, link)
    except BaseException:
        os.unlink(tmp)
        raise
    if check_target:
        try:
            _check_home_socket(link)
        except BaseException:
            if os.path.islink(link) and os.readlink(link) == target:
                os.unlink(link)
            raise
    return shown


def replaced_entry(environ, target):
    """What linking to ``target`` would replace, as a phrase, or None."""
    link = home_socket_path(environ)
    if link is None:
        return None
    try:
        mode = os.lstat(link).st_mode
        if stat.S_ISSOCK(mode):
            return 'it was a socket'
        previous = os.readlink(link) if stat.S_ISLNK(mode) else None
    except OSError:
        return None
    if previous is None or previous == target:
        return None
    return f'it pointed to {strip_control_characters(previous)}'


def replaced_line(link, replaced):
    """The line saying what the link replaced, or ''."""
    if replaced is None:
        return ''
    return f'Replaced {strip_control_characters(link)} ({replaced}).\n'


def remove_home_link(environ=None):
    """Remove the home link; the path removed, or None if absent."""
    link = home_socket_path(environ)
    if link is None:
        raise ConfigurationError(
            f'HOME isn\'t an absolute path, so there\'s no '
            f'{SHOWN_HOME_SOCKET} to remove.'
        )
    if not os.path.lexists(link):
        return None
    shown = strip_control_characters(link)
    if not os.path.islink(link):
        raise ConfigurationError(f'{shown} isn\'t a link, so it was left.')
    os.unlink(link)
    return shown


def link_error(error):
    # The checks' errors end with a period; an OSError doesn't.
    if isinstance(error, OSError):
        return f'{strip_control_characters(str(error))}.'
    return str(error)


def shown_link(environ):
    path = home_socket_path(environ)
    if path is None:
        return SHOWN_HOME_SOCKET
    return strip_control_characters(path)
