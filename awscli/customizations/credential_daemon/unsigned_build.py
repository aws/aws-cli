# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Reads --trust-unsigned-credential-daemon-build for one command."""

import sys

# The session component that holds the option for one command: an
# UnsignedBuildWarning, or None without it.
UNSIGNED_BUILD_COMPONENT = 'credential_daemon_unsigned_build'


def register_unsigned_build_option(event_emitter):
    event_emitter.register('session-initialized', resolve_unsigned_build)


def register_alias_unsigned_build_option(event_emitter):
    # An alias's own global options are parsed after the session starts.
    event_emitter.register('top-level-args-parsed', accept_from_alias)


def resolve_unsigned_build(session, parsed_args, **kwargs):
    # Only the command line sets it, for this command: no config file or
    # environment variable can.
    warning = _warning() if _given(parsed_args) else None
    session.register_component(UNSIGNED_BUILD_COMPONENT, warning)


def accept_from_alias(parsed_args, session, **kwargs):
    # An alias that expands to the option is the user typing it. Alias
    # options without it leave the command line's as they are.
    if _given(parsed_args):
        session.register_component(UNSIGNED_BUILD_COMPONENT, _warning())


def _given(parsed_args):
    return getattr(
        parsed_args, 'trust_unsigned_credential_daemon_build', False
    )


def _warning():
    return UnsignedBuildWarning()


class UnsignedBuildWarning:
    """Prints ``unsigned_build_warning_text`` to stderr the first time it's
    called, so a command that connects more than once warns once."""

    def __init__(self):
        self._warned = False

    def __call__(self):
        if self._warned:
            return
        self._warned = True
        # Imported only when used, so other commands skip the cost.
        from awscli.customizations.credential_daemon.messages import (
            unsigned_build_warning_text,
        )
        from awscli.customizations.utils import uni_print

        uni_print(unsigned_build_warning_text(), sys.stderr)


def unsigned_build_warning(session):
    """The command's ``UnsignedBuildWarning`` when it was given
    --trust-unsigned-credential-daemon-build, else None."""
    try:
        warning = session.get_component(UNSIGNED_BUILD_COMPONENT)
    except ValueError:
        # A session no command line set up, such as a plugin's.
        return None
    return warning if isinstance(warning, UnsignedBuildWarning) else None
