# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Profile rules for the credential daemon: the key and credential names."""

import re

from botocore.credential_daemon.text import strip_control_characters
from botocore.exceptions import CredentialDaemonInvalidConfigError
from botocore.utils import SSO_ROLE_CONFIG_VARS

CREDENTIAL_DAEMON_KEY = 'credential_daemon'
CREDENTIAL_STORAGE_KEY = 'credential_storage'
# Read from both files like other profile keys, so the credentials file wins.
CREDENTIAL_LOCATION_KEYS = (CREDENTIAL_DAEMON_KEY, CREDENTIAL_STORAGE_KEY)

CREDENTIAL_NAME_MAX_LENGTH = 64


_VALID_NAME = re.compile(
    rf'(?!\.)[A-Za-z0-9._-]{{1,{CREDENTIAL_NAME_MAX_LENGTH}}}'
)


def is_valid_credential_name(name):
    """Whether ``name`` is 1 to 64 of ``A-Za-z0-9._-``, not starting with ``.``."""
    return isinstance(name, str) and bool(_VALID_NAME.fullmatch(name))


def credential_daemon_value(profile_name, profile_config):
    """Return the profile's ``credential_daemon``, or None."""
    name = profile_config.get(CREDENTIAL_DAEMON_KEY)
    if name is None:
        return None
    # An error, not a fall-through to other credentials. An indented line
    # after the key makes the value a dict.
    if not isinstance(name, str):
        raise CredentialDaemonInvalidConfigError(
            error_msg=(
                f'The {CREDENTIAL_DAEMON_KEY} in profile '
                f'"{strip_control_characters(profile_name)}" is '
                f'not a single value. Put the name on the same line, with '
                f'no indented lines after it.'
            )
        )
    if not is_valid_credential_name(name):
        raise CredentialDaemonInvalidConfigError(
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
    """Whether a profile is an SSO profile with no account and no role."""
    return is_sso_profile(profile_config) and not any(
        key in profile_config for key in SSO_ROLE_CONFIG_VARS
    )


def get_credential_daemon_name(profile_name, profile_config):
    """Return the daemon credential a profile uses, or None."""
    name = credential_daemon_value(profile_name, profile_config)
    if name is None:
        return None
    # The daemon isn't used for this profile, so its other keys are fine.
    if is_sso_profile_without_role(profile_config):
        return name
    shown = strip_control_characters(profile_name)
    # web_identity_token_file is checked first: it's a second credential
    # source, even next to role_arn.
    if 'web_identity_token_file' in profile_config:
        raise CredentialDaemonInvalidConfigError(
            error_msg=(
                f'The profile "{shown}" has two credential sources, '
                f'{CREDENTIAL_DAEMON_KEY} and web_identity_token_file. Remove '
                f'one.'
            )
        )
    if 'role_arn' in profile_config:
        raise CredentialDaemonInvalidConfigError(
            error_msg=(
                f'The profile "{shown}" contains both '
                f'{CREDENTIAL_DAEMON_KEY} and role_arn. To assume a role with '
                f'daemon credentials, set source_profile = '
                f'{shown} in a separate profile.'
            )
        )
    return name


def credential_name_in_use(profile_name, profile_config):
    """``get_credential_daemon_name``, except that an SSO profile with no
    account and no role names none, as the provider reads it."""
    name = get_credential_daemon_name(profile_name, profile_config)
    if name is None or is_sso_profile_without_role(profile_config):
        return None
    return name


DAEMON_SOCKET_ENV_VAR = 'AWS_CREDENTIAL_DAEMON_SOCKET'
