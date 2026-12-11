# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The notes and warnings the credential daemon commands print on
stderr, worded in ``messages``."""

import sys

from awscli.customizations.credential_daemon.messages import (
    PREVIEW_NOTICE,
    copy_left_on_unsupported_platform_warning,
    copy_left_uninstalled_note,
    ignored_next_to_daemon_warning,
    sso_session_live_warning,
    unsupported_platform_warning,
)
from awscli.customizations.utils import uni_print


def print_notice(text):
    uni_print(text, sys.stderr)


def print_preview_notice():
    """Say on stderr, on its own line, that credential daemon support is a
    developer preview.

    The support may still change, so the customer hears it each time they
    choose to use the credential daemon:

    - when ``aws configure credential-daemon install`` starts, after its
      refusals and release checks;
    - before each question about where to store credentials (``aws
      login``, and ``aws configure`` entering a profile's keys).

    Nothing else prints it. For example, ``aws login`` with no terminal
    asks nothing and stores in files as before, so it says nothing new.
    """
    print_notice(f'{PREVIEW_NOTICE}\n')


def warn_copy_left_on_unsupported_platform(subject, where, name):
    """Warn that ``subject``, such as ``profile 'ci'``, moved to ``where``,
    but its copy in the credential daemon, credential ``name``, can't be
    cleared because the credential daemon doesn't run on this platform. A
    warning, not an error, as in ``warn_unsupported_platform``: running the
    command again can never help."""
    print_notice(
        f'{copy_left_on_unsupported_platform_warning(subject, where, name)}\n'
    )


def note_copy_left_uninstalled(
    socket_path, name, what="this profile's credential"
):
    """Say that the copy of ``what``, credential ``name``, wasn't cleared
    on a move back to files, because nothing is at ``socket_path``. A
    note, not an error: there's nothing here to clear it with.

    The credential daemon may run elsewhere, such as on the host of a
    container that mounts ``~/.aws``. The move back already took
    credential_daemon out of that shared config, so a command run there
    for this profile wouldn't reach the copy. The note names the
    credential instead.
    """
    print_notice(f'{copy_left_uninstalled_note(socket_path, name, what)}\n')


def warn_if_sso_session_live(name, result):
    """Warn when SSO didn't end the session that ``credential/logout``
    signed out of credential ``name``, so it may still be live.

    ``result`` is the ``LogoutResult``. The sign-out here still worked, so
    this changes no exit code. Nothing is printed for any other result.
    """
    warning = sso_session_live_warning(name, result)
    if warning is not None:
        print_notice(f'{warning}\n')


def warn_ignored_next_to_daemon(profile_name, what, ignored, used):
    """Warn that profile ``profile_name`` also has ``what``, which the
    AWS CLI ignores (``ignored``, such as ``it``) because credential_daemon
    wins, but older tools use (``used``, such as ``that line``)."""
    print_notice(
        f'{ignored_next_to_daemon_warning(profile_name, what, ignored, used)}'
        '\n'
    )


def warn_unsupported_platform(profiles):
    """Warn that ``profiles`` use the credential daemon, which doesn't run on
    this platform (such as a config copied from a Mac to Windows), so their
    credentials can't be cleared here. A warning, not an error: running the
    command again can never help."""
    print_notice(f'{unsupported_platform_warning(profiles)}\n')
