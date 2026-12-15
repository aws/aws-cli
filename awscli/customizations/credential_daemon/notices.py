# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The notes and warnings the credential daemon commands print on
stderr, worded in ``messages``."""

import sys

from awscli.customizations.credential_daemon.messages import (
    PREVIEW_NOTICE,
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


def warn_if_sso_session_live(name, result):
    """Warn when SSO didn't end the session signed out of ``name``."""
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
