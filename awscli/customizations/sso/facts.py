# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The SSO facts a sign-in's storage decision reads: its group, the
group's profiles and the group's settings."""

from dataclasses import dataclass, replace
from typing import ClassVar

from botocore.credential_daemon.config import (
    CREDENTIAL_DAEMON_KEY,
    is_sso_profile_without_role,
)
from botocore.utils import SSO_ROLE_CONFIG_VARS, sso_token_cache_key

from awscli.customizations.credential_daemon.names import (
    SSO_TAG,
    start_url_credential_name,
    tagged_credential_name,
)
from awscli.customizations.credential_daemon.storage.decide import (
    StorageTarget,
)
from awscli.customizations.credential_daemon.storage.lines import (
    section_where,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    credential_daemon_name,
    is_role_pair,
    profile_config,
    profile_or_default,
    sso_without_role_key,
)
from awscli.customizations.credential_daemon.storage.setting import (
    env_raw as variable_raw,
)
from awscli.customizations.credential_daemon.storage.setting import (
    raw_setting,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    Section,
    SectionKind,
    parse_setting,
)
from awscli.customizations.utils import parse_sso_registration_scopes

# The registration scope every SSO sign-in gets; any other is extra.
SSO_ACCOUNT_ACCESS_SCOPE = 'sso:account:access'


class SSOGroup:
    """The profiles that sign in to SSO together."""

    # Whether each profile in the group holds its own copy of the answer.
    members_hold_answer = False
    # Whether the group signs in only with the device code flow.
    device_code_only = False

    def credential_name(self):
        """The group's credential name, such as ``sso.acme``."""
        raise NotImplementedError

    def label(self):
        """The group as lines name it."""
        raise NotImplementedError

    def answer_section(self, profile_name):
        """The section that holds the group's credential_storage."""
        raise NotImplementedError

    def cache_key(self):
        """The key of the group's token file in the SSO cache."""
        raise NotImplementedError


@dataclass(frozen=True)
class SessionGroup(SSOGroup):
    """The profiles that sign in through ``[sso-session name]``."""

    name: str

    @property
    def session_name(self):
        """The sso-session's name."""
        return self.name

    def cache_key(self):
        """The key of the group's token file: from the session's name."""
        return sso_token_cache_key(None, session_name=self.name)

    def credential_name(self):
        """The group's credential name, such as ``sso.acme``."""
        return tagged_credential_name(SSO_TAG, self.name)

    def label(self):
        """The group as lines name it."""
        return f"sso-session '{self.name}'"

    def answer_section(self, profile_name):
        """The session's own section."""
        return Section(SectionKind.SSO_SESSION, self.name)


@dataclass(frozen=True)
class StartUrlGroup(SSOGroup):
    """The legacy profiles with this exact ``sso_start_url`` and no
    ``sso_session``."""

    url: str
    # There's no section for the group, so each profile holds the answer.
    members_hold_answer = True
    # As upstream, legacy profiles sign in with a device code.
    device_code_only = True
    # No sso-session: the cache key uses the start URL.
    session_name: ClassVar[object] = None

    def cache_key(self):
        """The key of the group's token in ~/.aws/sso/cache."""
        return sso_token_cache_key(self.url)

    def credential_name(self):
        """The name of the group's credential in the credential daemon."""
        return start_url_credential_name(self.url)

    def label(self):
        """The group as lines name it."""
        return f'the SSO sign-in for {self.url}'

    def answer_section(self, profile_name):
        """The profile signing in holds the answer."""
        return Section(SectionKind.PROFILE, profile_name)


@dataclass(frozen=True)
class SSOSessionProfiles:
    """The profiles in an SSO group, in config file order."""

    # The profiles the group's credential is for.
    eligible: tuple = ()
    # The eligible profiles that already name the group's credential.
    in_daemon: tuple = ()
    # Profiles naming the group's credential whose account or role the
    # daemon refuses.
    refused_pointed: tuple = ()
    # The credential the signing profile names, or None.
    signer_replaces: object = None
    # Profiles with no account, role or role_arn, which read the token
    # from the files.
    token_readers: tuple = ()
    # Profiles the sign-in can't point at the credential daemon, such as
    # [profile dev]q], whose section the config writer can't find.
    kept_on_files: tuple = ()
    # (profile, its credential_storage as a StorageSetting) for each
    # addressable profile, for a group with members_hold_answer.
    member_storage: tuple = ()
    # Whether the command is about to add a profile to the group, which
    # then has a reader even before any profile has a pointer.
    adds_profile: bool = False
    # The profile aws configure sso --profile names, or None.
    configured_profile: str = None


@dataclass(frozen=True)
class SSOFacts:
    """What an SSO sign-in's storage decision reads about its group
    (``StorageTarget.sso``), from ``read_sso_target``."""

    # The SSO group the sign-in is for (SSOGroup).
    group: SSOGroup
    # The profiles in that group (SSOSessionProfiles).
    session_profiles: SSOSessionProfiles
    # (profile, profiles.BrokenPointer) when tools refuse the signing
    # profile's credential_daemon; else None.
    broken_signer: object = None
    # credential_storage in the signing profile, which an SSO sign-in
    # ignores; else None.
    ignored_profile_raw: object = None
    # Registration scopes beyond sso:account:access, in order.
    extra_scopes: tuple = ()
    # The group's start URL, region and registration scopes as written in
    # its config.
    start_url: object = None
    region: object = None
    registration_scopes: object = None


def read_sso_target(
    session,
    profile_name,
    environ=None,
    sso_session=None,
    adds_profile=False,
    session_config=None,
    start_url=None,
    configured_profile=None,
):
    """The ``StorageTarget`` for an SSO sign-in through ``profile_name``,
    with its group's facts in ``sso`` (None for a profile in no group).

    ``sso_session`` or ``start_url`` makes the target an SSO group with no
    signing profile. ``adds_profile``, ``session_config`` and
    ``configured_profile`` are for aws configure sso.
    """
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
    group = sso_group(config)
    section = Section(SectionKind.PROFILE, profile_name)
    if group is not None:
        section = group.answer_section(profile_name)
    env_raw, saved_raw, where = raw_setting(session, section, environ)
    sso_key = None
    if not (group is not None and 'role_arn' in config):
        # A profile with no role keeps its own credentials in files. One
        # with role_arn follows its session's answer instead.
        sso_key = sso_without_role_key(config)
    facts = None
    if group is not None:
        ignored = None
        if section.kind is SectionKind.SSO_SESSION:
            # The session's answer wins, so the profile's own is ignored,
            # with a warning.
            ignored = config.get(CREDENTIAL_STORAGE)
        facts = _facts(
            group,
            sso_session_profiles(session.full_config, group, profile_name),
            _session_config(session, group, config),
            ignored,
            _broken_signer(profile_name, session.full_config),
        )
    return StorageTarget(
        profile=profile_name,
        answer_section=section,
        env_raw=env_raw,
        saved_raw=saved_raw,
        where=where,
        own_key=CREDENTIAL_DAEMON_KEY in config,
        sso_without_role_key=sso_key,
        sso=facts,
    )


def _facts(group, session_profiles, config, ignored=None, broken=None):
    return SSOFacts(
        group=group,
        session_profiles=session_profiles,
        broken_signer=broken,
        ignored_profile_raw=ignored,
        extra_scopes=_extra_scopes(config),
        **_session_settings(config),
    )


def sso_group(config):
    """The SSO group the profile signs in with, or None."""
    name = config.get('sso_session')
    # The group counts even before its section exists. An empty value or a
    # dict (an indented line after the key) is in no group.
    if isinstance(name, str) and name.strip() and session_writable(name):
        return SessionGroup(name)
    url = config.get('sso_start_url')
    # Legacy profiles group by the start URL as written: upstream keys the
    # token file by that string.
    if 'sso_session' not in config and isinstance(url, str) and url.strip():
        return StartUrlGroup(url)
    return None


def session_writable(name):
    """Whether the config writer can find ``[sso-session name]``."""
    # The writer finds a section by its header up to the first "]".
    return ']' not in name


def sso_session_profiles(
    loaded_config,
    group,
    signer=None,
    adds_profile=False,
    written=None,
    configured_profile=None,
):
    """The ``SSOSessionProfiles`` of ``group``, for a sign-in through ``signer``.

    ``adds_profile``: the command is adding a profile to the group.
    ``written``: a profile the command writes itself.
    ``configured_profile``: the profile aws configure sso --profile names.
    """
    # A profile that points at the group stores the group's own name; any
    # other name is another credential.
    credential_name = group.credential_name()
    eligible = []
    in_daemon = []
    refused_pointed = []
    signer_replaces = None
    token_readers = []
    kept_on_files = []
    member_storage = []
    profiles = loaded_config.get('profiles', {})
    for name, config in profiles.items():
        if sso_group(config) != group:
            continue
        if ']' not in name:
            # For a legacy group: what each profile says now. Not names the
            # config writer can't find (below).
            member_storage.append(
                (
                    name,
                    parse_setting(
                        config.get(CREDENTIAL_STORAGE),
                        f'{CREDENTIAL_STORAGE} in '
                        f'{section_where(Section(SectionKind.PROFILE, name))}',
                    ),
                )
            )
        if _reads_token(config):
            # It reads the session's access token itself, whatever its
            # name and pointer say.
            token_readers.append(name)
            continue
        if ']' in name and name != written:
            # The config writer can't find a section whose name has "]", so
            # the profile is left out of the sign-in. Not the profile the
            # command adds: its pointer goes in the command's own write.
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
            # The signing profile's own pointer is replaced by the group's
            # sign-in.
            eligible.append(name)
            signer_replaces = pointer.name
        # Else it keeps its own credential.
    if configured_profile in eligible:
        # --profile names a member already, so no profile is added.
        adds_profile = False
    return SSOSessionProfiles(
        eligible=tuple(eligible),
        in_daemon=tuple(in_daemon),
        refused_pointed=tuple(refused_pointed),
        signer_replaces=signer_replaces,
        token_readers=tuple(token_readers),
        kept_on_files=tuple(kept_on_files),
        member_storage=tuple(member_storage),
        adds_profile=adds_profile,
        configured_profile=configured_profile,
    )


def _broken_signer(profile_name, loaded_config, written=None):
    # The signing profile's broken credential_daemon, for a note; not one
    # the sign-in leaves out by its name.
    config = loaded_config.get('profiles', {}).get(profile_name, {})
    left_out = ']' in profile_name and profile_name != written
    if left_out and not _reads_token(config):
        return None
    error = credential_daemon_name(profile_name, loaded_config).error
    return None if error is None else (profile_name, error)


def _reads_token(config):
    # A profile with role_arn gets its credentials through its source
    # profile, not the token.
    return is_sso_profile_without_role(config) and 'role_arn' not in config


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


def _group_target(
    session,
    group,
    environ,
    adds_profile=False,
    overlay=None,
    configured_profile=None,
    **answer,
):
    # No profile signs: the sign-in points every profile on the group.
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
        sso=_facts(
            group,
            sso_session_profiles(
                _with_session_settings(session.full_config, group, overlay),
                group,
                adds_profile=adds_profile,
                configured_profile=configured_profile,
            ),
            config,
        ),
    )


def _group_answer(session, group, environ, answer_profile=None):
    # A session's answer is its own section's; a legacy group's is on its
    # profiles, so without a profile only the variable can say.
    section = group.answer_section(answer_profile)
    if section.kind is SectionKind.PROFILE and answer_profile is None:
        return section, (variable_raw(environ), None, '')
    return section, raw_setting(session, section, environ)


def _with_session_settings(loaded_config, group, settings):
    # Read the session as it will be written, so a profile on a session
    # not in the file yet isn't refused.
    if not isinstance(group, SessionGroup) or not settings:
        return loaded_config
    sso_sessions = dict(loaded_config.get('sso_sessions', {}))
    sso_sessions[group.name] = {
        **sso_sessions.get(group.name, {}),
        **settings,
    }
    return {**loaded_config, 'sso_sessions': sso_sessions}


def with_new_profile(target, loaded_config, name, values):
    """``target`` for the profile ``name`` that the command writes with ``values``."""
    entered = {
        key: value
        for key, value in (
            ('sso_start_url', target.sso.start_url),
            ('sso_region', target.sso.region),
        )
        if value is not None
    }
    group = target.sso.group
    overlaid = _with_session_settings(loaded_config, group, entered)
    profiles = dict(overlaid.get('profiles', {}))
    profiles[name] = {**profiles.get(name, {}), **values}
    overlaid = {**overlaid, 'profiles': profiles}
    # A legacy group's answer is written with the profile.
    return replace(
        target,
        profile=name,
        answer_section=group.answer_section(name),
        sso=replace(
            target.sso,
            session_profiles=sso_session_profiles(
                overlaid, group, signer=name, written=name
            ),
            broken_signer=_broken_signer(name, overlaid, written=name),
        ),
    )


def _session_config(session, group, profile=None, overlay=None):
    # The group's settings, with ``overlay`` over them; {} outside a group.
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
    # What names the client registration a file sign-in cached, as upstream
    # reads it.
    if not config:
        return {}
    scopes = config.get('sso_registration_scopes')
    if isinstance(scopes, str):
        scopes = tuple(parse_sso_registration_scopes(scopes))
    elif scopes is not None:
        scopes = None
    return {
        'start_url': _str_or_none(config.get('sso_start_url')),
        'region': _str_or_none(config.get('sso_region')),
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
