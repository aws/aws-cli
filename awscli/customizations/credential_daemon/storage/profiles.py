# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Reads and writes of a profile's settings in the config files."""

import os
import re
from dataclasses import dataclass, replace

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
    env_raw as variable_raw,
)
from awscli.customizations.credential_daemon.storage.setting import (
    raw_setting,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    SSO_ACCOUNT_ACCESS_SCOPE,
    ConfigSection,
    ConfigSectionKind,
    SessionGroup,
    SSOSessionProfiles,
    StartUrlGroup,
    StorageContext,
    StorageQuestionKind,
    normalize,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.utils import parse_sso_registration_scopes

ACCOUNT_ID_FORM = re.compile(r'[0-9]{12}')
ROLE_NAME_FORM = re.compile(r'[A-Za-z0-9+=,.@_-]{1,64}')


def answer_section(profile_name, config, kind=StorageQuestionKind.SESSION):
    """The section holding ``profile_name``'s credential_storage answer."""
    # Only an SSO sign-in uses the group's answer.
    if kind is StorageQuestionKind.SSO:
        group = sso_group(config)
        if group is not None:
            return group.answer_section(profile_name)
    return ConfigSection(ConfigSectionKind.PROFILE, profile_name)


def sso_group(config):
    """The SSO group the profile signs in with, or None."""
    name = config.get('sso_session')
    # The group counts even before its section exists.
    if isinstance(name, str) and name.strip() and session_writable(name):
        return SessionGroup(name)
    url = config.get('sso_start_url')
    # Legacy profiles group by the start URL as written.
    if 'sso_session' not in config and isinstance(url, str) and url.strip():
        return StartUrlGroup(url)
    return None


def session_writable(name):
    """Whether the config writer can find ``[sso-session name]``."""
    # The writer finds a section by its header up to the first "]".
    return ']' not in name


@dataclass(frozen=True)
class BrokenCredentialDaemonSetting:
    """A ``credential_daemon`` that tools refuse with a config error."""

    text: object
    message: str


@dataclass(frozen=True)
class CredentialDaemonSetting:
    """A profile's ``credential_daemon``, as read by the provider."""

    present: bool
    name: str = None
    error: BrokenCredentialDaemonSetting = None


def credential_daemon_name(profile_name, loaded_config):
    """The ``CredentialDaemonSetting`` for ``profile_name``."""
    config = loaded_config.get('profiles', {}).get(profile_name, {})
    if CREDENTIAL_DAEMON_KEY not in config:
        return CredentialDaemonSetting(present=False)
    try:
        name = get_credential_daemon_name(profile_name, config)
        # Run after the name, as the provider does.
        uses_files = (
            is_sso_profile(config)
            and _sso_profile_config(profile_name, config, loaded_config)
            is None
        )
    except InvalidConfigError as e:
        # Tools refuse the profile, so it names nothing a command can use.
        value = config[CREDENTIAL_DAEMON_KEY]
        text = value if isinstance(value, str) else None
        return CredentialDaemonSetting(
            present=True, error=BrokenCredentialDaemonSetting(text, str(e))
        )
    # Tools skip credential_daemon on an SSO profile with no account and
    # no role.
    if uses_files:
        return CredentialDaemonSetting(present=True)
    return CredentialDaemonSetting(present=True, name=name)


def profiles_naming_in_use(loaded_config, name, exclude=()):
    """The sorted profiles not in ``exclude`` whose ``credential_daemon``,
    as tools read it, names ``name``."""
    return sorted(
        other
        for other in loaded_config.get('profiles', {})
        if other not in exclude
        and credential_daemon_name(other, loaded_config).name == name
    )


def _sso_profile_config(profile_name, config, loaded_config):
    try:
        return load_sso_profile_config(loaded_config, profile_name)
    except TypeError:
        if isinstance(config.get('sso_session'), str):
            raise
        # An indented line after sso_session makes the value a dict.
        shown = strip_control_characters(profile_name)
        raise InvalidConfigError(
            error_msg=(
                f'The sso_session in profile "{shown}" is not a single '
                f'value. Put the name on the same line, with no indented '
                f'lines after it.'
            )
        )


def sso_session_profiles(
    loaded_config,
    group,
    signer=None,
    adds_profile=False,
    written=None,
    configured_profile=None,
):
    """The ``SSOSessionProfiles`` of ``group``, for a sign-in through ``signer``."""
    credential_name = group.credential_name()
    eligible = []
    in_daemon = []
    refused_named = []
    signer_replaces = None
    token_readers = []
    kept_on_files = []
    member_storage = []
    profiles = loaded_config.get('profiles', {})
    for name, config in profiles.items():
        if sso_group(config) != group:
            continue
        if ']' not in name:
            # What each profile says now, for a legacy group.
            member_storage.append((name, config.get(CREDENTIAL_STORAGE)))
        if _reads_token(config):
            token_readers.append(name)
            continue
        if ']' in name and name != written:
            # The config writer can't find a section whose name has "]".
            # The added profile is kept; its own write sets its daemon setting.
            if _can_use_group_credential(config) and (
                CREDENTIAL_DAEMON_KEY not in config
            ):
                kept_on_files.append(name)
            continue
        daemon_setting = credential_daemon_name(name, loaded_config)
        if daemon_setting.error is not None:
            # Left out: tools refuse the profile.
            continue
        if not _can_use_group_credential(config):
            continue
        if not _has_role_pair(config):
            # The daemon refuses its pair, so it gets no daemon setting.
            if daemon_setting.name == credential_name:
                refused_named.append(name)
            continue
        if daemon_setting.name is None:
            eligible.append(name)
        elif daemon_setting.name == credential_name:
            eligible.append(name)
            in_daemon.append(name)
        elif name == signer:
            # The group's sign-in replaces the signer's daemon setting.
            eligible.append(name)
            signer_replaces = daemon_setting.name
        # Else it keeps its own credential.
    if configured_profile in eligible:
        # --profile names a member already, so no profile is added.
        adds_profile = False
    return SSOSessionProfiles(
        eligible=tuple(eligible),
        in_daemon=tuple(in_daemon),
        refused_named=tuple(refused_named),
        signer_replaces=signer_replaces,
        token_readers=tuple(token_readers),
        kept_on_files=tuple(kept_on_files),
        member_storage=tuple(member_storage),
        adds_profile=adds_profile,
        configured_profile=configured_profile,
    )


def _broken_signer(profile_name, loaded_config, written=None):
    # The signing profile's broken credential_daemon, for a note.
    config = loaded_config.get('profiles', {}).get(profile_name, {})
    left_out = ']' in profile_name and profile_name != written
    if left_out and not _reads_token(config):
        return None
    error = credential_daemon_name(profile_name, loaded_config).error
    return None if error is None else (profile_name, error)


def _reads_token(config):
    # A profile with role_arn gets credentials through its source profile.
    return is_sso_profile_without_role(config) and 'role_arn' not in config


def config_sections(config, kind, name):
    """The section names in ``config`` that botocore reads as ``name``."""
    key = (
        'sso_sessions' if kind is ConfigSectionKind.SSO_SESSION else 'profiles'
    )
    return [
        section
        for section in config
        if name in build_profile_map({section: {}})[key]
    ]


def _can_use_group_credential(config):
    # The rule tools use to read an SSO profile's credentials from the daemon.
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
    session,
    profile_name,
    environ=None,
    context=StorageContext(),
    sso_session=None,
    adds_profile=False,
    session_config=None,
    start_url=None,
    configured_profile=None,
):
    """The ``StorageTarget`` for ``profile_name``'s storage decision."""
    if sso_session is not None:
        return _group_target(
            session,
            SessionGroup(sso_session),
            environ,
            adds_profile,
            session_config,
            configured_profile,
        )
    if start_url is not None:
        return _group_target(
            session,
            StartUrlGroup(start_url),
            environ,
            adds_profile,
            session_config,
            configured_profile,
            answer_profile=profile_name,
        )
    profile_name = profile_or_default(profile_name)
    config = profile_config(session, profile_name)
    section = answer_section(profile_name, config, context.kind)
    env_raw, saved_raw, where = raw_setting(session, section, environ)
    # Only an SSO sign-in reads the group.
    group = (
        sso_group(config) if context.kind is StorageQuestionKind.SSO else None
    )
    sso_key = None
    if is_sso_profile_without_role(config) and not (
        group is not None and 'role_arn' in config
    ):
        # One with role_arn follows its session's answer instead.
        sso_key = _sso_without_role_key(config)
    session_profiles = None
    broken_signer = None
    ignored = None
    if group is not None:
        session_profiles = sso_session_profiles(
            session.full_config, group, profile_name
        )
        broken_signer = _broken_signer(profile_name, session.full_config)
    if section.kind is ConfigSectionKind.SSO_SESSION:
        # The session's answer wins over the profile's own.
        ignored = config.get(CREDENTIAL_STORAGE)
    group_config = _session_config(session, group, config)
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
        extra_scopes=_extra_scopes(group_config),
        **_session_settings(group_config),
    )


def _group_target(
    session,
    group,
    environ,
    adds_profile=False,
    overlay=None,
    configured_profile=None,
    **answer,
):
    config = _session_config(session, group, overlay=overlay)
    section, raw = _group_answer(session, group, environ, **answer)
    env, saved_raw, where = raw
    return StorageTarget(
        profile=None,
        answer_section=section,
        env_raw=env,
        saved_raw=saved_raw,
        where=where,
        own_key=False,
        group=group,
        session_profiles=sso_session_profiles(
            _with_session_settings(session.full_config, group, overlay),
            group,
            adds_profile=adds_profile,
            configured_profile=configured_profile,
        ),
        extra_scopes=_extra_scopes(config),
        **_session_settings(config),
    )


def _group_answer(session, group, environ, answer_profile=None):
    # A legacy group's answer is on its profiles, so without one only the
    # variable can say.
    section = group.answer_section(answer_profile)
    if section.kind is ConfigSectionKind.PROFILE and answer_profile is None:
        return section, (variable_raw(environ), None, '')
    return section, raw_setting(session, section, environ)


def _with_session_settings(loaded_config, group, settings):
    # Read the session as it will be written.
    if not isinstance(group, SessionGroup) or not settings:
        return loaded_config
    sso_sessions = dict(loaded_config.get('sso_sessions', {}))
    sso_sessions[group.name] = {
        **sso_sessions.get(group.name, {}),
        **settings,
    }
    return {**loaded_config, 'sso_sessions': sso_sessions}


def with_new_profile(target, loaded_config, name, values):
    """``target`` for the profile ``name`` the command writes with ``values``."""
    entered = {
        key: value
        for key, value in (
            ('sso_start_url', target.sso_start_url),
            ('sso_region', target.sso_region),
        )
        if value is not None
    }
    overlaid = _with_session_settings(loaded_config, target.group, entered)
    profiles = dict(overlaid.get('profiles', {}))
    profiles[name] = {**profiles.get(name, {}), **values}
    overlaid = {**overlaid, 'profiles': profiles}
    return replace(
        target,
        profile=name,
        answer_section=target.group.answer_section(name),
        session_profiles=sso_session_profiles(
            overlaid, target.group, signer=name, written=name
        ),
        broken_signer=_broken_signer(name, overlaid, written=name),
    )


def _session_config(session, group, profile=None, overlay=None):
    if group is None:
        return {}
    if isinstance(group, StartUrlGroup):
        config = {'sso_start_url': group.url}
        region = (profile or {}).get('sso_region')
        if region is not None:
            config['sso_region'] = region
    else:
        config = session.full_config.get('sso_sessions', {}).get(
            group.name, {}
        )
    return {**config, **(overlay or {})}


def _session_settings(config):
    # What names the client registration a file sign-in cached.
    if not config:
        return {}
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


def _extra_scopes(config):
    # The session's sso_registration_scopes beyond sso:account:access.
    raw = config.get('sso_registration_scopes')
    if not isinstance(raw, str):
        return ()
    return tuple(
        scope
        for scope in parse_sso_registration_scopes(raw)
        if scope != SSO_ACCOUNT_ACCESS_SCOPE
    )


def _sso_without_role_key(config):
    if 'sso_session' in config:
        return 'sso_session'
    return 'sso_start_url'


def decide_profile(
    session,
    profile_name,
    environ=None,
    context=StorageContext(),
    sso_session=None,
    **session_facts,
):
    """The ``StorageDecision`` for ``profile_name`` or ``sso_session``."""
    target = read_target(
        session, profile_name, environ, context, sso_session, **session_facts
    )
    return decide(target, context)


def credential_daemon_name_in_use(profile_name, loaded_config):
    """The credential the provider uses for ``profile_name``, or None."""
    daemon_setting = credential_daemon_name(profile_name, loaded_config)
    if daemon_setting.error is not None:
        raise InvalidConfigError(error_msg=daemon_setting.error.message)
    return daemon_setting.name


def credential_daemon_wins(session, profile_name):
    """Whether the provider gets ``profile_name``'s credentials from the daemon."""
    return (
        credential_daemon_name_in_use(profile_name, session.full_config)
        is not None
    )


def expanded_path(session, variable):
    """The path the session setting ``variable`` names, with ``~`` expanded."""
    return os.path.expanduser(session.get_config_variable(variable))


def profile_or_default(profile_name):
    """The profile's name, or ``default`` for None."""
    return 'default' if profile_name is None else profile_name


def profile_config(session, profile_name):
    return session.full_config.get('profiles', {}).get(profile_name, {})


def read_config_sections(path):
    """The sections of the file at ``path``, unmerged, or {} if there's none."""
    if not os.path.isfile(path):
        return {}
    return raw_config_parse(path, parse_subsections=False)


def credentials_file_profile(session, profile_name):
    """The profile's section in the credentials file alone, or {}."""
    return read_config_sections(
        expanded_path(session, 'credentials_file')
    ).get(profile_name, {})


def credentials_file_origin(session, profile_name):
    """A note naming the credentials file when it sets credential_daemon, else ''."""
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
    """Refuse a write the credentials file would override."""
    keys = [key for key in CREDENTIAL_LOCATION_KEYS if key in new_values]
    if not keys:
        return
    shadowing = credentials_file_profile(session, profile_name)
    for key in keys:
        if key in shadowing and not _same_value(
            key, shadowing[key], new_values[key]
        ):
            raise ShadowedWriteError(
                shadowed_write_message(session, profile_name, key)
            )


def refuse_shadowed_sections(session, sections):
    """``refuse_shadowed_write`` for every profile section in ``sections``."""
    for section, values in sections.items():
        if section.kind is ConfigSectionKind.PROFILE:
            refuse_shadowed_write(session, section.name, values)


class ShadowedWriteError(ConfigurationError):
    """A write the credentials file would override."""


def _same_value(key, old, new):
    if old == new:
        return True
    return (
        key == CREDENTIAL_STORAGE
        and isinstance(old, str)
        and isinstance(new, str)
        and normalize(old) == normalize(new)
    )


def shadowed_write_message(session, profile_name, key):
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
