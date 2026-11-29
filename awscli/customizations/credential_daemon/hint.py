# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A hint to install the credential daemon."""

import logging
import os
import sys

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
    Kind,
    Mode,
    Source,
)
from awscli.customizations.utils import uni_print
from awscli.utils import is_stderr_a_tty, is_stdin_a_tty

LOG = logging.getLogger(__name__)


def _in_terminal():
    return is_stdin_a_tty() and is_stderr_a_tty()


def print_session_install_hint(choice, cache_dir):
    """Once a sign-in has saved its session in ``cache_dir``, say how to
    install the credential daemon, if it isn't installed.

    ``choice`` is the sign-in's storage ``Choice``. Only files used because
    nothing chose otherwise count: a customer or admin who chose files gets
    nothing.
    """
    try:
        if (
            choice.source is not Source.DEFAULT
            or not _in_terminal()
            or not _install_hint_applies()
        ):
            return
        _print(
            lines.session_install_hint(
                display_path(cache_dir),
                only_link_missing=_only_the_link_is_missing(),
            )
        )
    except Exception as e:
        # A hint must never break the command.
        LOG.debug('Install hint failed: %s', e, exc_info=True)


def print_keys_install_hint(session, profile_name, path, choice=None):
    """Once aws configure has written long-term IAM access keys for
    ``profile_name`` to ``path``, say how to install the credential daemon,
    if it isn't installed.

    ``choice`` is the storage question's ``Choice`` for a new
    profile; other profiles use what they have. As for a session, only
    files used because nothing chose otherwise count.
    """
    try:
        # The new profile's choice, or the decision an existing profile
        # has; only its source is read.
        storage = choice
        if storage is None:
            # A refused decision raises here, and prints nothing.
            storage = raise_if_refused(
                decide_profile(
                    session, profile_name, mode=Mode(kind=Kind.STATIC_KEYS)
                )
            )
        if (
            storage.source not in (None, Source.DEFAULT)
            or not _in_terminal()
            or not _install_hint_applies()
        ):
            return
        _print(
            lines.keys_install_hint(
                profile_name,
                display_path(path),
                only_link_missing=_only_the_link_is_missing(),
            )
        )
    except Exception as e:
        # A hint must never break the command.
        LOG.debug('Install hint failed: %s', e, exc_info=True)


def _install_hint_applies():
    return install_supported() and not _credential_daemon_is_installed()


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
