# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Reads and writes of a profile's settings in the config files."""

import os
from dataclasses import dataclass

from botocore.configloader import (
    build_profile_map,
    load_config,
    raw_config_parse,
)
from botocore.credential_daemon.config import (
    CREDENTIAL_DAEMON_KEY,
    CREDENTIAL_LOCATION_KEYS,
    get_credential_daemon_name,
    is_sso_profile,
    is_sso_profile_without_role,
)
from botocore.credential_daemon.text import strip_control_characters
from botocore.credentials import load_sso_profile_config
from botocore.exceptions import (
    BotoCoreError,
    ConfigNotFound,
    InvalidConfigError,
)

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


def answer_section(profile_name, config):
    """The section that holds ``profile_name``'s credential_storage answer:
    the profile itself. ``config`` is the profile's config, for profiles
    whose answer is kept in another section."""
    return Section(SectionKind.PROFILE, profile_name)


@dataclass(frozen=True)
class BrokenPointer:
    """A ``credential_daemon`` that tools refuse with a config error, such
    as ``credential_daemon = my keys``, or one next to role_arn.

    ``text`` is the value as read, or None when it isn't one line.
    ``message`` is the config error tools show for it.
    """

    text: object
    message: str


@dataclass(frozen=True)
class Pointer:
    """A profile's ``credential_daemon``, as ``credential_daemon_name``
    reads it.

    ``present`` is whether the key is in the profile's config at all.
    ``name`` is the credential the profile uses, or None when it uses none
    or tools refuse the profile. ``error`` is a ``BrokenPointer`` when
    tools refuse it, else None.
    """

    present: bool
    name: str = None
    error: BrokenPointer = None


def credential_daemon_name(profile_name, loaded_config):
    """The ``Pointer`` for ``profile_name``'s ``credential_daemon``, read
    as the credential provider reads it. ``loaded_config`` is the full
    config, as from ``Session.full_config``, since an SSO profile's checks
    read its sso-session. The one reader of a profile's own pointer for
    the storage code. Never raises."""
    config = loaded_config.get('profiles', {}).get(profile_name, {})
    if CREDENTIAL_DAEMON_KEY not in config:
        return Pointer(present=False)
    try:
        name = get_credential_daemon_name(profile_name, config)
        # The provider's SSO check, run after the name as it does. It
        # returns None for an SSO profile with no account and no role.
        uses_files = (
            is_sso_profile(config)
            and _sso_profile_config(profile_name, config, loaded_config)
            is None
        )
    except InvalidConfigError as e:
        # Tools refuse the profile with this error, so it names nothing a
        # command can use or clear. For example, credential_daemon = my
        # keys, credential_daemon next to role_arn, or an SSO profile with
        # sso_session = acme and sso_account_id but no sso_role_name.
        value = config[CREDENTIAL_DAEMON_KEY]
        text = value if isinstance(value, str) else None
        return Pointer(present=True, error=BrokenPointer(text, str(e)))
    # Tools skip credential_daemon on an SSO profile with no account and
    # no role, such as [profile ci] with only sso_session = acme, and use
    # the files instead, so it names no credential.
    if uses_files:
        return Pointer(present=True)
    return Pointer(present=True, name=name)


def _sso_profile_config(profile_name, config, loaded_config):
    try:
        return load_sso_profile_config(loaded_config, profile_name)
    except TypeError:
        if isinstance(config.get('sso_session'), str):
            raise
        # An indented line after sso_session, as in "sso_session =" then
        # "  acme = x", makes the value a dict. The provider looks it up as
        # an sso-session name and fails with a TypeError, so tools can't
        # use the profile. The reader never raises, so it refuses the
        # profile with a config error instead.
        shown = strip_control_characters(profile_name)
        raise InvalidConfigError(
            error_msg=(
                f'The sso_session in profile "{shown}" is not a single '
                f'value. Put the name on the same line, with no indented '
                f'lines after it.'
            )
        )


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


def credential_daemon_name_in_use(profile_name, loaded_config):
    """The credential daemon credential the credential provider uses for
    ``profile_name``, or None when the provider doesn't call the credential
    daemon for it, as ``credential_daemon_name`` reads it from the full
    ``loaded_config``.

    Raises ``InvalidConfigError`` for a ``credential_daemon`` the provider
    refuses, with the provider's message.
    """
    pointer = credential_daemon_name(profile_name, loaded_config)
    if pointer.error is not None:
        # The provider fails every credential lookup for the profile with
        # this message, so the command fails with it too. For example,
        # credential_daemon = keys.ci next to role_arn in [profile ci].
        raise InvalidConfigError(error_msg=pointer.error.message)
    return pointer.name


def credential_daemon_wins(session, profile_name):
    """Whether the credential provider gets ``profile_name``'s credentials
    from the credential daemon, whatever else the profile sets, so
    credentials a command writes to the files for it would never be used
    (``credential_daemon_name_in_use``)."""
    return (
        credential_daemon_name_in_use(profile_name, session.full_config)
        is not None
    )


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


def refuse_split_profile(session, profile_name):
    """Refuse a profile that more than one section of the config file
    names, such as both [default] and [profile default], when a write
    wouldn't reach the one the session reads.

    The session reads only the last of them. A write goes to [default]
    for the default profile, and to the first [profile <name>] for
    another, so a write that moves a profile's session could land where
    nothing reads it. Call it before the command changes anything.
    """
    headers = [
        name
        for name in read_config_sections(expanded_path(session, 'config_file'))
        if profile_name in build_profile_map({name: {}})['profiles']
    ]
    if len(headers) < 2:
        return
    if headers[-1] == 'default':
        # [profile default] and then [default]: the write goes to
        # [default], which is the section the session reads. aws login and
        # aws configure make this layout themselves when [profile default]
        # was the only section, so it isn't refused.
        return
    config_file = strip_control_characters(
        session.get_config_variable('config_file')
    )
    shown = ' and '.join(
        f'[{strip_control_characters(name)}]' for name in headers
    )
    raise ConfigurationError(
        f"Profile '{strip_control_characters(profile_name)}' is set in "
        f'more than one section of {config_file}: {shown}. Only the last '
        'one is used. Merge them into one section, then run the command '
        'again.'
    )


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
        # For example, with credential_daemon = login.dev under [dev] in
        # ~/.aws/credentials and credential_storage = file in the config
        # file, aws login --profile dev would remove credential_daemon from
        # the config file only, so it fails and changes nothing. A write the
        # credentials file overrides is harmless for a setting like region,
        # but here the command would say the credentials are in one place
        # while the next sign-in puts them in another.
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
