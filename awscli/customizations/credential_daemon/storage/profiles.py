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

from awscli.customizations.credential_daemon.storage.decide import (
    StorageTarget,
    decide,
)
from awscli.customizations.credential_daemon.storage.setting import (
    raw_setting,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    Mode,
    Section,
    SectionKind,
    normalize,
)
from awscli.customizations.exceptions import ConfigurationError

# The keys that say where a profile's credentials are. Read from both
# files like every other profile key, so the credentials file's value wins.
# The commands write them to the config file only (refuse_shadowed_write).
CREDENTIAL_LOCATION_KEYS = (CREDENTIAL_DAEMON_KEY, CREDENTIAL_STORAGE)


def answer_section(profile_name, config):
    """The section that holds ``profile_name``'s credential_storage answer:
    the profile itself. ``config`` is the profile's config, for profiles
    whose answer is kept in another section."""
    return Section(SectionKind.PROFILE, profile_name)


def read_target(session, profile_name, environ=None):
    """The ``StorageTarget`` for ``profile_name`` (None is the default
    profile): what its storage decision reads, from both files and
    ``environ`` (default ``os.environ``)."""
    profile_name = profile_or_default(profile_name)
    config = profile_config(session, profile_name)
    section = answer_section(profile_name, config)
    env_raw, saved_raw, where = raw_setting(session, section, environ)
    sso_key = None
    if is_sso_profile_without_role(config):
        sso_key = _sso_without_role_key(config)
    return StorageTarget(
        profile=profile_name,
        answer_section=section,
        env_raw=env_raw,
        saved_raw=saved_raw,
        where=where,
        own_key=CREDENTIAL_DAEMON_KEY in config,
        sso_without_role_key=sso_key,
    )


def _sso_without_role_key(config):
    # The key the reason names: [profile ci] with sso_session = acme says
    # "has sso_session", and one with only sso_start_url says that.
    if 'sso_session' in config:
        return 'sso_session'
    return 'sso_start_url'


def decide_profile(session, profile_name, environ=None, mode=Mode()):
    """The ``Decision`` for ``profile_name``'s credentials, without asking
    (``decide``). A refusal is in the decision, not raised
    (``messages.raise_if_refused``)."""
    return decide(read_target(session, profile_name, environ), mode)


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


def refuse_shadowed_writes(session, plan, pointers=None):
    """``refuse_shadowed_write`` for every profile a command will write:
    ``plan``'s profile with its ``profile_values``, and each profile in
    ``pointers``, which maps a profile to the ``credential_daemon`` values
    the command writes there too (None removes the key). Call it before
    the command changes anything."""
    # A storage answer and the command's own credential_daemon writes are
    # checked together, before anything is sent or written. For example,
    # aws login --profile dev that moves dev back to files writes
    # credential_storage = file (a new no) and removes credential_daemon.
    # With credential_daemon = login.dev under [dev] in ~/.aws/credentials,
    # it fails before the browser opens: the credentials file would keep
    # dev in the credential daemon while the command said it had moved.
    writes = {plan.profile: dict(plan.profile_values)}
    for profile_name, values in (pointers or {}).items():
        writes.setdefault(profile_name, {}).update(values)
    for profile_name, values in writes.items():
        refuse_shadowed_write(session, profile_name, values)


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
        and normalize(old) == normalize(new)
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
