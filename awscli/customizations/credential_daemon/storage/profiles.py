# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Reads and writes of a profile's settings in the config files."""

import os

from botocore.configloader import load_config, raw_config_parse
from botocore.credential_daemon.config import (
    CREDENTIAL_DAEMON_KEY,
    is_sso_profile_without_role,
)
from botocore.credential_daemon.text import strip_control_characters
from botocore.exceptions import BotoCoreError, ConfigNotFound

from awscli.customizations.credential_daemon.storage.policy import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
    DecisionSource,
    Storage,
    StorageDecision,
    _normalize,
    decide_storage,
    sso_without_role_error,
)
from awscli.customizations.exceptions import ConfigurationError

# The keys that say where a profile's credentials are. Read from both
# files like every other profile key, so the credentials file's value wins.
# The commands write them to the config file only (refuse_shadowed_write).
CREDENTIAL_LOCATION_KEYS = (CREDENTIAL_DAEMON_KEY, CREDENTIAL_STORAGE)


def resolve_credential_storage(session, profile_name, environ=None):
    """Return ``daemon`` or ``file`` for the profile's own credentials
    (``resolve_own_storage``), or None if there's no answer yet.

    A ``profile_name`` of None is the default profile, as for the session
    with no profile selected.
    """
    storage = resolve_own_storage(
        session, profile_or_default(profile_name), environ
    ).storage
    return None if storage is None else storage.value


def resolve_own_storage(session, profile_name, environ=None):
    """``resolve_storage`` for the profile's own credentials, such as an
    aws login session or access keys.

    Raises ``ConfigurationError`` when ``AWS_CREDENTIAL_STORAGE=daemon``
    asks for the credential daemon for a profile it can't serve.
    """
    config = profile_config(session, profile_name)
    if not is_sso_profile_without_role(config):
        return resolve_storage(session, profile_name, environ)
    # An SSO profile with no account and no role, such as [profile ci]
    # with only sso_session = acme, keeps its own credentials in files.
    # Tools skip credential_daemon for it and use the keys in the files,
    # so keys stored in the daemon would never be used. So: files, never a
    # question, and AWS_CREDENTIAL_STORAGE=daemon is refused.
    if environ is None:
        environ = os.environ
    decision = decide_storage(
        environ.get(CREDENTIAL_STORAGE_ENV_VAR), None, None, False
    )
    if decision.storage is Storage.DAEMON:
        raise sso_without_role_error(profile_name, config)
    if decision.storage is Storage.FILE:
        return decision
    return StorageDecision(Storage.FILE, DecisionSource.SSO_WITHOUT_ROLE)


def resolve_storage(session, profile_name, environ=None):
    """The ``StorageDecision`` the profile's settings make, from
    ``AWS_CREDENTIAL_STORAGE`` or the profile's ``credential_storage``."""
    if environ is None:
        environ = os.environ
    env_value = environ.get(CREDENTIAL_STORAGE_ENV_VAR)
    # An empty or blank variable is unset, and a set one wins without the
    # profile being read.
    if env_value and env_value.strip():
        return decide_storage(env_value, None, None, False)
    section = profile_config(session, profile_name)
    where = f'profile "{profile_name}"'
    return decide_storage(None, section.get(CREDENTIAL_STORAGE), where, False)


def expanded_path(session, variable):
    """The path the session setting ``variable`` (``config_file`` or
    ``credentials_file``) names, with ``~`` expanded."""
    return os.path.expanduser(session.get_config_variable(variable))


def profile_or_default(profile_name):
    """The profile's name, or ``default`` for None.

    ``session.profile`` is None when no profile is selected, and the session
    then uses the default profile.
    """
    return 'default' if profile_name is None else profile_name


def profile_config(session, profile_name):
    return session.full_config.get('profiles', {}).get(profile_name, {})


def read_config_sections(path):
    """The sections of the config or credentials file at ``path``, as
    written (no profile merging), or {} if there's no file."""
    if not os.path.isfile(path):
        return {}
    return raw_config_parse(path, parse_subsections=False)


def credentials_file_profile(session, profile_name):
    """The profile's section in the credentials file alone, or {}."""
    return read_config_sections(
        expanded_path(session, 'credentials_file')
    ).get(profile_name, {})


def credentials_file_origin(session, profile_name):
    """Where the profile's credential name came from, for a message about a
    name that isn't there, when it's the credentials file: " (set by
    credential_daemon in ~/.aws/credentials [dev])", else ''.

    Removing the line from ~/.aws/config alone would change nothing, so the
    message says which file has it. The path is as the customer wrote it,
    without control characters.
    """
    if CREDENTIAL_DAEMON_KEY not in credentials_file_profile(
        session, profile_name
    ):
        return ''
    path = strip_control_characters(
        session.get_config_variable('credentials_file')
    )
    shown = strip_control_characters(profile_name)
    return f' (set by {CREDENTIAL_DAEMON_KEY} in {path} [{shown}])'


def refuse_shadowed_write(session, profile_name, new_values):
    """Refuse to write ``credential_daemon`` or ``credential_storage`` to
    the profile in the config file when the credentials file sets it to
    something else.

    The credentials file wins, so the write wouldn't change where the
    profile's credentials are, while the command would say it had. Call it
    before the command changes anything, with the values it will write,
    and again at the write. A value of None removes the key.
    """
    keys = [key for key in CREDENTIAL_LOCATION_KEYS if key in new_values]
    if not keys:
        return
    shadowing = credentials_file_profile(session, profile_name)
    for key in keys:
        # For example, with credential_storage = file under [dev] in
        # ~/.aws/credentials, aws configure set credential_storage daemon
        # --profile dev fails and changes nothing. A write the credentials
        # file overrides is harmless for a setting like region, but here
        # the command would say the credentials are in one place while the
        # next sign-in puts them in another.
        if key in shadowing and not _same_value(
            key, shadowing[key], new_values[key]
        ):
            raise ShadowedWriteError(
                shadowed_write_message(session, profile_name, key)
            )


class ShadowedWriteError(ConfigurationError):
    """A ``credential_daemon`` or ``credential_storage`` write the
    credentials file would override (``refuse_shadowed_write``)."""


def _same_value(key, old, new):
    if old == new:
        return True
    # credential_storage is read without case or spaces.
    return (
        key == CREDENTIAL_STORAGE
        and isinstance(old, str)
        and isinstance(new, str)
        and _normalize(old) == _normalize(new)
    )


def shadowed_write_message(session, profile_name, key):
    # The paths as the customer set them, so ~ shows as written.
    credentials_file = strip_control_characters(
        session.get_config_variable('credentials_file')
    )
    config_file = strip_control_characters(
        session.get_config_variable('config_file')
    )
    return (
        f"Profile '{strip_control_characters(profile_name)}' sets {key} "
        f'in {credentials_file}, which overrides {config_file}. Move it to '
        f'{config_file}, then run the command again.'
    )
