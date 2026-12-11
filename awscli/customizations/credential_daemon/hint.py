# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A hint to install the credential daemon."""

import logging
import os
import sys

from botocore.credential_daemon.codesign import checks_code_signature
from botocore.credential_daemon.discovery import (
    NoSocketPath,
    default_socket_path,
    socket_override,
)

from awscli.customizations.credential_daemon.messages import (
    display_path,
    raise_if_refused,
)
from awscli.customizations.credential_daemon.platform import (
    install_supported,
)
from awscli.customizations.credential_daemon.sockets import own_socket_path
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.presence import (
    socket_path_present,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    decide_profile,
)
from awscli.customizations.credential_daemon.storage.values import (
    StorageContext,
    StorageDecisionSource,
    StorageQuestionKind,
)
from awscli.customizations.utils import uni_print
from awscli.utils import is_stderr_a_tty, is_stdin_a_tty

LOG = logging.getLogger(__name__)


def _in_terminal():
    return is_stdin_a_tty() and is_stderr_a_tty()


def print_session_install_hint(choice, cache_dir):
    """Once a sign-in has saved its session in ``cache_dir``, say how to
    install or link the credential daemon, if it isn't installed.

    ``choice`` is the sign-in's storage ``Choice``. Only files used because
    nothing chose otherwise count: a customer or admin who chose files gets
    nothing.
    """
    try:
        if (
            choice.source is not StorageDecisionSource.DEFAULT
            or not _in_terminal()
        ):
            return
        step = _missing_step()
        if step is None:
            return
        _print(
            lines.session_install_hint(
                display_path(cache_dir),
                only_link_missing=step is _LINK,
            )
        )
    except Exception as e:
        # A hint must never break the command.
        LOG.debug('Install hint failed: %s', e, exc_info=True)


def print_keys_install_hint(session, profile_name, path, choice=None):
    """Once aws configure has written long-term IAM access keys for
    ``profile_name`` to ``path``, say how to install or link the credential
    daemon, if it isn't installed.

    ``choice`` is the ``Choice`` aws configure made for the keys, or None
    when it didn't read the profile's storage (such as for a role
    profile), which then uses what it has. As for a session, only files
    used because nothing chose otherwise count.
    """
    try:
        # aws configure's choice, or the decision the profile has; only
        # its source is read.
        storage = choice
        if storage is None:
            # A refused decision raises here, and prints nothing.
            storage = raise_if_refused(
                decide_profile(
                    session,
                    profile_name,
                    mode=StorageContext(kind=StorageQuestionKind.STATIC_KEYS),
                )
            )
        if (
            storage.source not in (None, StorageDecisionSource.DEFAULT)
            or not _in_terminal()
        ):
            return
        step = _missing_step()
        if step is None:
            return
        _print(
            lines.keys_install_hint(
                profile_name,
                display_path(path),
                only_link_missing=step is _LINK,
            )
        )
    except Exception as e:
        # A hint must never break the command.
        LOG.debug('Install hint failed: %s', e, exc_info=True)


_LINK = 'link'
_INSTALL = 'install'


def _missing_step():
    """The command this user still needs to use the credential daemon:
    ``_LINK``, ``_INSTALL``, or None when it's installed or neither command
    would help."""
    if _credential_daemon_is_installed():
        return None
    # On Linux, link is named even where install has no release: its
    # checks there don't need the signed release. For example, on Linux
    # armv7l, a credential daemon built from source and running at
    # /run/credsd/credsd.sock, with no ~/.aws/credential-daemon.sock, is
    # told to run link. On macOS, link checks the code signature, and the
    # signed release runs only where install has a release, so an Intel
    # Mac gets no note.
    if _only_the_link_is_missing() and (
        not checks_code_signature() or install_supported()
    ):
        return _LINK
    if install_supported():
        return _INSTALL
    return None


def _print(hint):
    uni_print(f'{hint}\n', sys.stderr)


def _credential_daemon_is_installed():
    """Whether anything is at the socket the CLI would dial. Something
    there that isn't running is covered by the messages that dial it."""
    path = default_socket_path()
    if not path or isinstance(path, NoSocketPath):
        return False
    # A link to nothing is what an uninstall leaves for other users, or a
    # container that mounts ~/.aws but not the socket.
    return socket_path_present(path)


def _only_the_link_is_missing():
    """Whether the credential daemon's own socket is there, which
    ``aws configure credential-daemon link`` links to, while the socket
    the CLI would dial isn't (``_credential_daemon_is_installed``).

    Not when AWS_CREDENTIAL_DAEMON_SOCKET is set to an absolute path: it
    wins over the link, so linking wouldn't help. A relative one counts as
    unset, as discovery ignores it.
    """
    override = socket_override()
    if override and os.path.isabs(override):
        return False
    # Only the path is looked at, as for the home link: nothing is dialed.
    # For example, a socket file a stopped credential daemon left still
    # names link, and link then says it isn't running and how to start it.
    return socket_path_present(own_socket_path())
