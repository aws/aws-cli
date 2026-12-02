# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Checks ``aws configure set credential_storage`` before it writes."""

from botocore.credential_daemon.text import strip_control_characters

from awscli.customizations.credential_daemon.messages import refusal_error
from awscli.customizations.credential_daemon.storage.profiles import (
    refuse_shadowed_write,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    DAEMON,
    FILE,
    Refusal,
    parse_storage,
)
from awscli.customizations.exceptions import ParamValidationError

SSO_SESSION = 'sso-session'


def check_set_value(session, varname, value, profile=None, subsection=None):
    """Raise if ``aws configure set`` must not write ``value`` for
    ``varname``; return None to let it write.

    ``profile`` is the profile's name when the write goes to a profile in
    the config file, and ``subsection`` the ``(type, name)`` of an
    ``--sso-session`` or ``--services`` section. Only ``credential_storage``
    in a profile or an ``[sso-session]`` is checked.
    """
    if varname != CREDENTIAL_STORAGE:
        # aws configure set region us-west-2 --profile dev is never
        # checked here.
        return
    where = _where(profile, subsection)
    if where is None:
        # aws configure set plugins.credential_storage daemn, or the same
        # with --services s3-local: no command reads credential_storage
        # there, so it's written as typed, as before.
        return
    if isinstance(value, dict):
        # aws configure set credential_storage.mode daemon --profile dev
        # would write credential_storage as a nested section, which no
        # reader takes. The read path's message for that talks about an
        # indented line in the file, so set names the dotted name instead.
        (nested,) = value
        raise ParamValidationError(
            f'{CREDENTIAL_STORAGE} takes a single value, "{DAEMON}" or '
            f'"{FILE}", so {CREDENTIAL_STORAGE}.'
            f'{strip_control_characters(nested)} can\'t be set.'
        )
    storage = parse_storage(value, f'{CREDENTIAL_STORAGE} in {where}')
    if isinstance(storage, Refusal):
        # aws configure set credential_storage daemn --profile dev: without
        # this, the typo is saved and the next command that reads the
        # profile fails with the same message. The value is a parameter of
        # this command, so it's a parameter error (252), not the
        # configuration error (253) a saved typo gives. AWS_CREDENTIAL_STORAGE
        # isn't read: set saves the value for later, whatever the variable
        # says now.
        raise ParamValidationError(str(refusal_error(storage)))
    if profile is not None:
        # credential_storage = file under [dev] in ~/.aws/credentials, then
        # aws configure set credential_storage daemon --profile dev: the
        # credentials file wins, so the write would change nothing while
        # set says it worked. The same value in any case is fine.
        refuse_shadowed_write(session, profile, {CREDENTIAL_STORAGE: value})
    # A valid value (Daemon, " file ") is written as typed, as before.


def _where(profile, subsection):
    # The section as messages name it: profile "dev", as the read path
    # names a profile (setting.raw_setting), or sso-session "acme". Keep the
    # two in step.
    if profile is not None:
        return f'profile "{profile}"'
    if subsection is not None and subsection[0] == SSO_SESSION:
        return f'{SSO_SESSION} "{subsection[1]}"'
    return None
