# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Profile rules for the credential daemon: the key and credential names."""

import re

from botocore.credential_daemon.text import strip_control_characters
from botocore.exceptions import InvalidConfigError
from botocore.utils import SSO_ROLE_CONFIG_VARS

CREDENTIAL_DAEMON_KEY = 'credential_daemon'
CREDENTIAL_STORAGE_KEY = 'credential_storage'
# The keys that say where a profile's credentials are. They're read from
# both files like every other profile key, so the credentials file's value
# wins.
CREDENTIAL_LOCATION_KEYS = (CREDENTIAL_DAEMON_KEY, CREDENTIAL_STORAGE_KEY)

CREDENTIAL_NAME_MAX_LENGTH = 64


_VALID_NAME = re.compile(
    rf'(?!\.)[A-Za-z0-9._-]{{1,{CREDENTIAL_NAME_MAX_LENGTH}}}'
)


def is_valid_credential_name(name):
    """Whether the credential daemon accepts ``name`` as a credential name.

    A valid name has 1 to ``CREDENTIAL_NAME_MAX_LENGTH`` (64) of
    ``A-Z a-z 0-9 . _ -`` and doesn't start with ``.``. ``name`` can be
    any value, since it may come from the credential daemon's JSON or
    from a config value, and anything that isn't a string isn't valid.
    """
    return isinstance(name, str) and bool(_VALID_NAME.fullmatch(name))


def credential_daemon_value(profile_name, profile_config):
    """Return the profile's ``credential_daemon``, or None.

    Raises ``InvalidConfigError`` if it isn't a valid credential name. An
    indented line after the key makes the value a dict, not a string.
    """
    name = profile_config.get(CREDENTIAL_DAEMON_KEY)
    if name is None:
        return None
    # A bad value is a config error, as for any other bad profile key. For
    # example, `credential_daemon = my keys` makes every credential lookup
    # for the profile fail with this error. Ignoring the value would
    # quietly fall through to other credentials, which the profile asked
    # not to use.
    if not isinstance(name, str):
        raise InvalidConfigError(
            error_msg=(
                f'The {CREDENTIAL_DAEMON_KEY} in profile '
                f'"{strip_control_characters(profile_name)}" is '
                f'not a single value. Put the name on the same line, with '
                f'no indented lines after it.'
            )
        )
    if not is_valid_credential_name(name):
        raise InvalidConfigError(
            error_msg=(
                f'The {CREDENTIAL_DAEMON_KEY} '
                f'"{strip_control_characters(name)}" in profile '
                f'"{strip_control_characters(profile_name)}" is not valid. '
                f'Use 1 to {CREDENTIAL_NAME_MAX_LENGTH} letters, '
                f'digits, ".", "_" or "-", not starting with ".".'
            )
        )
    return name


def is_sso_profile(profile_config):
    """Whether a profile signs in with SSO (``sso_session`` or
    ``sso_start_url``)."""
    return 'sso_session' in profile_config or 'sso_start_url' in profile_config


def is_sso_profile_without_role(profile_config):
    """Whether a profile is an SSO profile with no account and no role.

    That's ``sso_session`` or ``sso_start_url`` with neither ``sso_account_id``
    nor ``sso_role_name``. For such a daemon profile, the credential daemon
    isn't called and the profile resolves as if it had no ``credential_daemon``
    (SEP rule 3).
    """
    return is_sso_profile(profile_config) and not any(
        key in profile_config for key in SSO_ROLE_CONFIG_VARS
    )


def get_credential_daemon_name(profile_name, profile_config):
    """Return the daemon credential a profile uses, or None.

    Raises ``InvalidConfigError`` if the name isn't valid, or if the profile
    also sets a key that gets credentials some other way. An SSO profile with
    no account and no role may set those keys, since the credential daemon
    isn't used for it.
    """
    name = credential_daemon_value(profile_name, profile_config)
    if name is None:
        return None
    if is_sso_profile_without_role(profile_config):
        return name
    shown = strip_control_characters(profile_name)
    # SEP rule 2. web_identity_token_file is checked first: it's a second
    # credential source, even next to role_arn.
    if 'web_identity_token_file' in profile_config:
        raise InvalidConfigError(
            error_msg=(
                f'The profile "{shown}" has two credential sources, '
                f'{CREDENTIAL_DAEMON_KEY} and web_identity_token_file. Remove '
                f'one.'
            )
        )
    if 'role_arn' in profile_config:
        raise InvalidConfigError(
            error_msg=(
                f'The profile "{shown}" contains both '
                f'{CREDENTIAL_DAEMON_KEY} and role_arn. To assume a role with '
                f'daemon credentials, set source_profile = '
                f'{shown} in a separate profile.'
            )
        )
    return name


def resolve_pointer(profile_name, profile_config):
    """Return the daemon credential the credential provider reads for a
    profile, or None.

    That's ``get_credential_daemon_name``, except for an SSO profile with
    no account and no role, which the provider skips: such as [profile ci]
    with only ``sso_session = acme`` and ``credential_daemon = sso.acme``.
    Raises ``InvalidConfigError`` as ``get_credential_daemon_name`` does.
    """
    name = get_credential_daemon_name(profile_name, profile_config)
    if name is None or is_sso_profile_without_role(profile_config):
        return None
    return name


DAEMON_SOCKET_ENV_VAR = 'AWS_CREDENTIAL_DAEMON_SOCKET'
