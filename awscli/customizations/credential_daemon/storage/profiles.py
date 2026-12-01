# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Reads and writes of a profile's settings in the config files."""

import os
import re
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
from botocore.utils import SSO_ROLE_CONFIG_VARS

from awscli.customizations.credential_daemon.storage.decide import (
    StorageTarget,
    decide,
)
from awscli.customizations.credential_daemon.storage.setting import (
    raw_setting,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    SSO_ACCOUNT_ACCESS_SCOPE,
    Kind,
    Mode,
    Section,
    SectionKind,
    SessionGroup,
    SSOSessionProfiles,
    normalize,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.utils import parse_sso_registration_scopes

# The forms the credential daemon takes for an account ID and role name.
ACCOUNT_ID_FORM = re.compile(r'[0-9]{12}')
ROLE_NAME_FORM = re.compile(r'[A-Za-z0-9+=,.@_-]{1,64}')


def answer_section(profile_name, config, kind=Kind.SESSION):
    """The section holding ``profile_name``'s credential_storage answer."""
    # aws login and aws configure keys use the profile's own answer, even
    # on an SSO profile.
    if kind is Kind.SSO:
        group = sso_group(config)
        if group is not None:
            return group.answer_section(profile_name)
    return Section(SectionKind.PROFILE, profile_name)


def sso_group(config):
    """The SSO group the profile signs in with, or None."""
    name = config.get('sso_session')
    # The group counts even before its section exists. An empty value or a
    # dict (an indented line after the key) is in no group.
    if isinstance(name, str) and name.strip() and session_writable(name):
        return SessionGroup(name)
    return None


def session_writable(name):
    """Whether the config writer can find ``[sso-session name]``."""
    # The writer finds a section by its header up to the first "]".
    return ']' not in name


@dataclass(frozen=True)
class BrokenPointer:
    """A ``credential_daemon`` that tools refuse with a config error."""

    text: object
    message: str


@dataclass(frozen=True)
class Pointer:
    """A profile's ``credential_daemon``, as read by the provider."""

    present: bool
    name: str = None
    error: BrokenPointer = None


def credential_daemon_name(profile_name, loaded_config):
    """The ``Pointer`` for ``profile_name``'s ``credential_daemon``."""
    config = loaded_config.get('profiles', {}).get(profile_name, {})
    if CREDENTIAL_DAEMON_KEY not in config:
        return Pointer(present=False)
    try:
        name = get_credential_daemon_name(profile_name, config)
        # The provider's SSO check, run after the name as it does.
        uses_files = (
            is_sso_profile(config)
            and _sso_profile_config(profile_name, config, loaded_config)
            is None
        )
    except InvalidConfigError as e:
        # Tools refuse the profile, so it names nothing a command can use.
        value = config[CREDENTIAL_DAEMON_KEY]
        text = value if isinstance(value, str) else None
        return Pointer(present=True, error=BrokenPointer(text, str(e)))
    # Tools skip credential_daemon on an SSO profile with no account and
    # no role.
    if uses_files:
        return Pointer(present=True)
    return Pointer(present=True, name=name)


def _sso_profile_config(profile_name, config, loaded_config):
    try:
        return load_sso_profile_config(loaded_config, profile_name)
    except TypeError:
        if isinstance(config.get('sso_session'), str):
            raise
        # An indented line after sso_session makes the value a dict, which
        # the provider fails on with a TypeError.
        shown = strip_control_characters(profile_name)
        raise InvalidConfigError(
            error_msg=(
                f'The sso_session in profile "{shown}" is not a single '
                f'value. Put the name on the same line, with no indented '
                f'lines after it.'
            )
        )


def sso_session_profiles(loaded_config, group, signer=None):
    """The ``SSOSessionProfiles`` of ``group`` among the profiles of
    ``loaded_config`` (the full config, as from ``Session.full_config``,
    profiles in file order), for a sign-in through the profile ``signer``
    (None for none). The only place that turns the profiles'
    pointers into those facts."""
    # The group's name is made from its config, so a profile that points
    # at the group stores that same name: any other name is another
    # credential. For example, with [sso-session acme], sso.acme is the
    # group's and login.dev isn't.
    credential_name = group.credential_name()
    eligible = []
    in_daemon = []
    refused_pointed = []
    signer_replaces = None
    token_readers = []
    kept_on_files = []
    profiles = loaded_config.get('profiles', {})
    for name, config in profiles.items():
        if sso_group(config) != group:
            continue
        if _reads_token(config):
            # It reads the session's access token itself, whatever its
            # name and pointer say.
            token_readers.append(name)
            continue
        if ']' in name:
            # The config writer finds a section by its header up to the
            # first "]", so it can't find [profile dev]q]: a write for it
            # would land in [profile dev], or in a new section. Such a
            # profile is left out of the group's sign-in: no pointer, no
            # role, not listed. Without a pointer it keeps reading the
            # group's token file, which a move into the credential daemon
            # then keeps.
            if _can_use_group_credential(config) and (
                CREDENTIAL_DAEMON_KEY not in config
            ):
                kept_on_files.append(name)
            continue
        pointer = credential_daemon_name(name, loaded_config)
        if pointer.error is not None:
            # Left out: tools refuse the profile.
            continue
        if not _can_use_group_credential(config):
            continue
        if not _has_role_pair(config):
            # The daemon refuses its pair, so it gets no pointer.
            if pointer.name == credential_name:
                refused_pointed.append(name)
            continue
        if pointer.name is None:
            eligible.append(name)
        elif pointer.name == credential_name:
            eligible.append(name)
            in_daemon.append(name)
        elif name == signer:
            # The profile signing in names another credential, such as
            # credential_daemon = login.dev on dev, and aws sso login
            # --profile dev asks for the group's sign-in: the sign-in
            # replaces it. Through the credential daemon, dev is pointed at
            # sso.acme in the same write, and login.dev is signed out once
            # that write worked, unless another profile still names it.
            # With files, dev's pointer is removed and login.dev is kept
            # (storage_flow.replace_credential). A profile that isn't
            # signing in keeps its own credential.
            eligible.append(name)
            signer_replaces = pointer.name
        # Else it names another credential, such as credential_daemon =
        # login.dev: it keeps that credential, and the group's sign-in
        # doesn't change it.
    return SSOSessionProfiles(
        eligible=tuple(eligible),
        in_daemon=tuple(in_daemon),
        refused_pointed=tuple(refused_pointed),
        signer_replaces=signer_replaces,
        token_readers=tuple(token_readers),
        kept_on_files=tuple(kept_on_files),
    )


def _broken_signer(profile_name, loaded_config):
    # The signing profile's broken credential_daemon, for a note.
    config = loaded_config.get('profiles', {}).get(profile_name, {})
    if ']' in profile_name and not _reads_token(config):
        return None
    error = credential_daemon_name(profile_name, loaded_config).error
    return None if error is None else (profile_name, error)


def _reads_token(config):
    # A profile with role_arn gets its credentials through its source
    # profile, not the token.
    return is_sso_profile_without_role(config) and 'role_arn' not in config


def config_sections(config, kind, name):
    """The section names in ``config`` that botocore reads as ``name``."""
    key = 'sso_sessions' if kind is SectionKind.SSO_SESSION else 'profiles'
    return [
        section
        for section in config
        if name in build_profile_map({section: {}})[key]
    ]


def _can_use_group_credential(config):
    # The rule tools use to read an SSO profile's credentials from the
    # credential daemon: an account and a role, and no role_arn or
    # web_identity_token_file.
    if not all(key in config for key in SSO_ROLE_CONFIG_VARS):
        return False
    return not any(
        key in config for key in ('role_arn', 'web_identity_token_file')
    )


def _has_role_pair(config):
    return is_role_pair(
        (config.get('sso_account_id'), config.get('sso_role_name'))
    )


def is_role_pair(pair):
    """Whether ``pair`` is an account ID and role name the daemon takes."""
    account_id, role_name = pair
    return (
        isinstance(account_id, str)
        and isinstance(role_name, str)
        and ACCOUNT_ID_FORM.fullmatch(account_id) is not None
        and ROLE_NAME_FORM.fullmatch(role_name) is not None
    )


def read_target(
    session, profile_name, environ=None, mode=Mode(), sso_session=None
):
    """The ``StorageTarget`` for ``profile_name``'s storage decision."""
    if sso_session is not None:
        return _session_target(session, sso_session, environ)
    profile_name = profile_or_default(profile_name)
    config = profile_config(session, profile_name)
    section = answer_section(profile_name, config, mode.kind)
    env_raw, saved_raw, where = raw_setting(session, section, environ)
    # Only an SSO sign-in reads the group.
    group = sso_group(config) if mode.kind is Kind.SSO else None
    sso_key = None
    if is_sso_profile_without_role(config) and not (
        group is not None and 'role_arn' in config
    ):
        # A profile with no account and no role, such as [profile ci] with
        # only sso_session = acme, keeps its own credentials in files: aws
        # login --profile ci uses files. An SSO sign-in through ci follows
        # the session's rule for a profile that reads its token instead
        # (decide.decide), which comes first. Not one with role_arn: aws
        # sso login --profile admin, with sso_session = acme and role_arn,
        # signs in for the profiles admin's role reads from, so it follows
        # acme's answer, and is asked about acme when it has none.
        sso_key = _sso_without_role_key(config)
    session_profiles = None
    broken_signer = None
    ignored = None
    if group is not None:
        session_profiles = sso_session_profiles(
            session.full_config, group, profile_name
        )
        broken_signer = _broken_signer(profile_name, session.full_config)
    if section.kind is SectionKind.SSO_SESSION:
        # The session's answer wins, so the profile's own is ignored, with
        # a warning.
        ignored = config.get(CREDENTIAL_STORAGE)
    return StorageTarget(
        profile=profile_name,
        answer_section=section,
        env_raw=env_raw,
        saved_raw=saved_raw,
        where=where,
        own_key=CREDENTIAL_DAEMON_KEY in config,
        sso_without_role_key=sso_key,
        group=group,
        session_profiles=session_profiles,
        broken_signer=broken_signer,
        ignored_profile_raw=ignored,
        extra_scopes=_extra_scopes(session, group),
        **_session_settings(session, group),
    )


def _session_target(session, sso_session, environ):
    # No profile signs a --sso-session sign-in; every profile on the
    # session is pointed.
    group = SessionGroup(sso_session)
    section = group.answer_section(None)
    env_raw, saved_raw, where = raw_setting(session, section, environ)
    return StorageTarget(
        profile=None,
        answer_section=section,
        env_raw=env_raw,
        saved_raw=saved_raw,
        where=where,
        own_key=False,
        group=group,
        session_profiles=sso_session_profiles(session.full_config, group),
        extra_scopes=_extra_scopes(session, group),
        **_session_settings(session, group),
    )


def _session_settings(session, group):
    # What names the client registration a file sign-in of the session
    # cached, as upstream reads it: the raw start URL (not a vanity URL's
    # target), the region, and the scopes as parse_sso_registration_scopes
    # splits them, or None with no key.
    if group is None:
        return {}
    config = session.full_config.get('sso_sessions', {}).get(group.name, {})
    scopes = config.get('sso_registration_scopes')
    if isinstance(scopes, str):
        scopes = tuple(parse_sso_registration_scopes(scopes))
    elif scopes is not None:
        scopes = None
    return {
        'sso_start_url': _str_or_none(config.get('sso_start_url')),
        'sso_region': _str_or_none(config.get('sso_region')),
        'registration_scopes': scopes,
    }


def _str_or_none(value):
    return value if isinstance(value, str) else None


def _extra_scopes(session, group):
    if group is None:
        return ()
    raw = (
        session.full_config.get('sso_sessions', {})
        .get(group.name, {})
        .get('sso_registration_scopes')
    )
    if not isinstance(raw, str):
        return ()
    return tuple(
        scope
        for scope in parse_sso_registration_scopes(raw)
        if scope != SSO_ACCOUNT_ACCESS_SCOPE
    )


def _sso_without_role_key(config):
    # The key the reason names: [profile ci] with sso_session = acme says
    # "has sso_session", and one with only sso_start_url says that.
    if 'sso_session' in config:
        return 'sso_session'
    return 'sso_start_url'


def decide_profile(
    session, profile_name, environ=None, mode=Mode(), sso_session=None
):
    """The ``Decision`` for ``profile_name`` or ``sso_session``."""
    target = read_target(session, profile_name, environ, mode, sso_session)
    return decide(target, mode)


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
        # The provider fails every lookup for the profile with this message.
        raise InvalidConfigError(error_msg=pointer.error.message)
    return pointer.name


def credential_daemon_wins(session, profile_name):
    """Whether the provider gets ``profile_name``'s credentials from the daemon."""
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
        # The credentials file would override this write, so the command
        # would say the credentials are in one place and use another.
        if key in shadowing and not _same_value(
            key, shadowing[key], new_values[key]
        ):
            raise ShadowedWriteError(
                shadowed_write_message(session, profile_name, key)
            )


def refuse_shadowed_sections(session, sections):
    """``refuse_shadowed_write`` for every profile section in ``sections``."""
    for section, values in sections.items():
        if section.kind is SectionKind.PROFILE:
            refuse_shadowed_write(session, section.name, values)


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
