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
    Kind,
    Mode,
    Section,
    SectionKind,
    SessionGroup,
    SSOSessionProfiles,
    StartUrlGroup,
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
    url = config.get('sso_start_url')
    # A legacy profile, with sso_start_url and no sso_session, signs in
    # with every other legacy profile on the same start URL, as written:
    # upstream keys their token file by that string, so
    # https://acme.awsapps.com/start and https://acme.awsapps.com/start/
    # are two groups.
    if 'sso_session' not in config and isinstance(url, str) and url.strip():
        return StartUrlGroup(url)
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


def sso_session_profiles(
    loaded_config, group, signer=None, adds_profile=False, written=None
):
    """The ``SSOSessionProfiles`` of ``group`` among the profiles of
    ``loaded_config`` (the full config, as from ``Session.full_config``,
    profiles in file order), for a sign-in through the profile ``signer``.
    The only place that turns the profiles' pointers into those facts.
    ``adds_profile`` says the command is about to add a profile to the
    group (``SSOSessionProfiles.adds_profile``). ``written`` is a profile the
    command writes itself, such as the one aws configure sso adds."""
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
    member_storage = []
    profiles = loaded_config.get('profiles', {})
    for name, config in profiles.items():
        if sso_group(config) != group:
            continue
        if ']' not in name:
            # For a legacy group, whose profiles each hold the answer: what
            # each one says now, so the sign-in can make them agree. Not
            # [profile dev]q], whose section the config writer can't find
            # (below).
            member_storage.append((name, config.get(CREDENTIAL_STORAGE)))
        if _reads_token(config):
            # It reads the session's access token itself, whatever its
            # name and pointer say.
            token_readers.append(name)
            continue
        if ']' in name and name != written:
            # The config writer finds a section by its header up to the
            # first "]", so it can't find [profile dev]q]: a write for it
            # would land in [profile dev], or in a new section. Such a
            # profile is left out of the group's sign-in: no pointer, no
            # role, not listed. Without a pointer it keeps reading the
            # group's token file, which a move into the credential daemon
            # then keeps. Not the profile aws configure sso adds, such as
            # dev]q: its pointer goes in the command's own write.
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
    return SSOSessionProfiles(
        eligible=tuple(eligible),
        in_daemon=tuple(in_daemon),
        refused_pointed=tuple(refused_pointed),
        signer_replaces=signer_replaces,
        token_readers=tuple(token_readers),
        kept_on_files=tuple(kept_on_files),
        member_storage=tuple(member_storage),
        adds_profile=adds_profile,
    )


def _broken_signer(profile_name, loaded_config, written=None):
    # The signing profile's broken credential_daemon, for a note; not one
    # the sign-in leaves out by its name, such as [profile dev]q].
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
    session,
    profile_name,
    environ=None,
    mode=Mode(),
    sso_session=None,
    adds_profile=False,
    session_config=None,
    start_url=None,
):
    """The ``StorageTarget`` for ``profile_name`` (None is the default
    profile): what its storage decision for a command with ``mode`` reads,
    from both files and ``environ`` (default ``os.environ``).

    ``sso_session`` names the sso-session an SSO sign-in is for, such as
    ``aws sso login --sso-session acme``: the target is then the session,
    with no signing profile (``profile`` is None). ``start_url`` does the
    same for the legacy profiles on it, for aws configure sso, whose
    ``profile_name`` (``--profile``, or None) holds the answer if it has
    one. For aws configure sso, ``adds_profile`` says the command adds a
    profile to the group, and ``session_config`` holds the group's
    settings as just entered (``sso_start_url``, ``sso_region``,
    ``sso_registration_scopes``), over any in the config file.
    """
    if sso_session is not None:
        return _group_target(
            session,
            SessionGroup(sso_session),
            environ,
            adds_profile,
            session_config,
        )
    if start_url is not None:
        return _group_target(
            session,
            StartUrlGroup(start_url),
            environ,
            adds_profile,
            session_config,
            answer_profile=profile_name,
        )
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
        # A profile with no role keeps its own credentials in files. One
        # with role_arn follows its session's answer instead.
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
    session, group, environ, adds_profile=False, overlay=None, **answer
):
    # aws sso login --sso-session acme signs the session in whichever
    # profile is selected, so no profile signs: the question lists every
    # profile on the session, and the sign-in points each one. So does aws
    # configure sso, asked before the profile it adds has a name.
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
        ),
        extra_scopes=_extra_scopes(config),
        **_session_settings(config),
    )


def _group_answer(session, group, environ, answer_profile=None):
    # A session's answer is its own section's. A legacy group's is on its
    # profiles: before aws configure sso has named the profile it adds,
    # it's --profile's, if given; without it, only the variable can say.
    section = group.answer_section(answer_profile)
    if section.kind is SectionKind.PROFILE and answer_profile is None:
        return section, (variable_raw(environ), None, '')
    return section, raw_setting(session, section, environ)


def _with_session_settings(loaded_config, group, settings):
    # The pointer reader's SSO check reads a profile's sso-session, which
    # aws configure sso writes too: for example, a new [sso-session acme]
    # with the start URL and region just entered. Its profiles are read
    # with it as it will be written, so a profile on acme with
    # credential_daemon isn't refused for a session that isn't in the file
    # yet.
    if not isinstance(group, SessionGroup) or not settings:
        return loaded_config
    sso_sessions = dict(loaded_config.get('sso_sessions', {}))
    sso_sessions[group.name] = {
        **sso_sessions.get(group.name, {}),
        **settings,
    }
    return {**loaded_config, 'sso_sessions': sso_sessions}


def with_new_profile(target, loaded_config, name, values):
    """``target``, a group target with no signing profile (aws configure
    sso's before the browser), for the profile ``name`` that the command
    writes with ``values`` (such as its ``sso_session``, ``sso_account_id``
    and ``sso_role_name``) over its config in ``loaded_config`` (the full
    config, as from ``Session.full_config``). The session profiles are
    read again with ``name`` as the signing profile, by the one rule
    ``sso_session_profiles`` has; every other fact is the target's."""
    # For example, aws configure sso --profile dev on acme, where dev has
    # credential_daemon = login.dev: dev is now eligible and replaces
    # login.dev, as aws sso login --profile dev would.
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
    # A legacy group's answer is the profile's own, so for the new profile
    # it's written with the profile.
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
    # The group's settings, with ``overlay`` (aws configure sso's
    # just-entered ones) over them: a session's from its [sso-session]
    # section; a legacy group's start URL, and the region of ``profile``
    # (the config of the profile signing in), which names its client
    # registration. {} outside a group.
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
    # What names the client registration a file sign-in of the session
    # cached, as upstream reads it: the raw start URL (not a vanity URL's
    # target), the region, and the scopes as parse_sso_registration_scopes
    # splits them, or None with no key.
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
    # The key the reason names: [profile ci] with sso_session = acme says
    # "has sso_session", and one with only sso_start_url says that.
    if 'sso_session' in config:
        return 'sso_session'
    return 'sso_start_url'


def decide_profile(
    session,
    profile_name,
    environ=None,
    mode=Mode(),
    sso_session=None,
    **session_facts,
):
    """The ``Decision`` for ``profile_name``'s credentials, or for
    ``sso_session``'s (``read_target``, which takes ``session_facts``:
    ``adds_profile``, ``session_config`` and ``start_url``), without
    asking (``decide``). A refusal is in the decision, not raised
    (``messages.raise_if_refused``)."""
    target = read_target(
        session, profile_name, environ, mode, sso_session, **session_facts
    )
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
