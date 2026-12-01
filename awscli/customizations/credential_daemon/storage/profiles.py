# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Reads and writes of a profile's settings in the config files."""

import os
import re
import shlex
from dataclasses import dataclass, replace

from botocore.configloader import load_config, raw_config_parse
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

from awscli.customizations.configure import (
    get_section_header,
    profile_to_section,
)
from awscli.customizations.configure.writer import ConfigFileWriter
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
    SsoPeers,
    StartUrlGroup,
    normalize,
)
from awscli.customizations.exceptions import ConfigurationError


def answer_section(profile_name, config, kind=Kind.SESSION):
    """The section that holds ``profile_name``'s credential_storage answer
    for a command of ``kind``. ``config`` is the profile's config.

    For aws login and aws configure's keys, the profile itself. For an SSO
    sign-in, the section its group keeps the answer in, such as
    ``[sso-session acme]``; for a profile in no SSO group, the profile.
    """
    # aws login and aws configure keep the profile's own answer, even on
    # an SSO profile. For example, aws configure --profile dev writes keys
    # to [profile dev] with sso_session = acme, and tools then ignore them
    # for the SSO sign-in; the session's answer would move them and every
    # other profile on the session.
    if kind is Kind.SSO:
        group = sso_group(config)
        if group is not None:
            return group.answer_section(profile_name)
    return Section(SectionKind.PROFILE, profile_name)


def sso_group(config):
    """The ``SsoGroup`` the profile with ``config`` signs in with, or None
    for a profile that isn't in one. The one reader of which kind of SSO
    profile this is."""
    name = config.get('sso_session')
    # [profile dev] with sso_session = acme signs in through
    # [sso-session acme], even before that section exists: aws configure
    # sso writes it, and aws sso login refuses a session that isn't there
    # before anything is decided. An empty value, or a dict (an indented
    # line after the key), is in no group, as upstream treats it.
    if isinstance(name, str) and name.strip():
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


def sso_peers(
    loaded_config, group, signer=None, adds_profile=False, headers=None
):
    """The ``SsoPeers`` of ``group`` among the profiles of
    ``loaded_config`` (the full config, as from ``Session.full_config``,
    profiles in file order), for a sign-in through the profile ``signer``.
    The only place that turns the profiles' pointers into peer facts.
    ``adds_profile`` says the command is about to add a profile to the
    group (``SsoPeers.adds_profile``). ``headers`` are the config file's
    section headers (``config_headers``); by default, one plain header per
    profile."""
    profiles = loaded_config.get('profiles', {})
    if headers is None:
        headers = _plain_headers(profiles)
    # The group's name is made from its config, so a profile that points
    # at the group stores that same name: any other name is another
    # credential. For example, with [sso-session acme], sso.acme is the
    # group's and login.dev isn't.
    credential_name = group.credential_name()
    eligible = []
    in_daemon = []
    other_credential = []
    broken_signer = None
    signer_replaces = None
    token_readers = []
    kept_on_files = []
    member_storage = []
    for name, config in profiles.items():
        if sso_group(config) != group:
            continue
        if _addressable(name, headers):
            # For a legacy group, whose profiles each hold the answer: what
            # each one says now, so the sign-in can make them agree.
            member_storage.append((name, config.get(CREDENTIAL_STORAGE)))
        if _reads_token(config):
            # Such as [profile ci] with only sso_session = acme, a
            # CodeCatalyst profile: it gets no AWS credentials, and reads
            # the session's access token from ~/.aws/sso/cache itself. Its
            # name and pointer don't matter: it reads the token file
            # whatever they say.
            token_readers.append(name)
            pointer = credential_daemon_name(name, loaded_config)
            if name == signer and pointer.error is not None:
                # aws sso login --profile ci with credential_daemon = my
                # keys still gets the note about its broken value.
                broken_signer = (name, pointer.error)
            continue
        if not _addressable(name, headers):
            # The config writer finds a section by its header up to the
            # first "]", so a write for [profile dev]q] would land in
            # [profile dev], and one for [profile dev] could land in
            # [profile dev]q] above it. Such a profile is left out of the
            # group's sign-in: no pointer, no role, not listed. Without a
            # pointer it keeps reading the group's token file, which a move
            # into the credential daemon then keeps.
            if _can_use_group_credential(config) and (
                CREDENTIAL_DAEMON_KEY not in config
            ):
                kept_on_files.append(name)
            continue
        pointer = credential_daemon_name(name, loaded_config)
        if pointer.error is not None:
            # Left out of everything: it names nothing the credential
            # daemon can hold, and tools refuse the profile with a config
            # error until it's fixed. Only the signing profile gets a
            # note, since it's the one the customer asked about. For
            # example, credential_daemon = my keys, or sso.acme on a
            # profile with sso_account_id but no sso_role_name.
            if name == signer:
                broken_signer = (name, pointer.error)
            continue
        if not _can_use_group_credential(config):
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
        else:
            # Such as credential_daemon = login.dev: it keeps that
            # credential, and the group's sign-in doesn't change it.
            other_credential.append(name)
    return SsoPeers(
        eligible=tuple(eligible),
        in_daemon=tuple(in_daemon),
        other_credential=tuple(other_credential),
        credential_name=credential_name,
        signer_replaces=signer_replaces,
        broken_signer=broken_signer,
        token_readers=tuple(token_readers),
        kept_on_files=tuple(kept_on_files),
        member_storage=tuple(member_storage),
        adds_profile=adds_profile,
    )


def _reads_token(config):
    # No account and no role, as tools read it, and no role_arn: a
    # profile with role_arn, such as [profile admin] with source_profile =
    # dev, gets its credentials through its source profile, not the token.
    return is_sso_profile_without_role(config) and 'role_arn' not in config


# A section header as the config file's reader (configparser) sees it, on
# a stripped line.
_READER_HEADER = re.compile(r'\[(?P<header>.+)\]')


@dataclass(frozen=True)
class _Header:
    """One section header line: ``written``, the header as the config
    writer matches it (``[profile dev]``), or None when the writer sees
    none there; and ``section``, the ``(SectionKind, name)`` tools read it
    as, or None for another kind of section."""

    written: object
    section: object


def config_headers(session):
    """The section headers of the session's config file, in order, for
    ``section_addressable``; () when there's no file."""
    path = expanded_path(session, 'config_file')
    if not os.path.isfile(path):
        return ()
    with open(path, encoding='utf-8', errors='replace') as f:
        return tuple(
            header
            for header in (_header(line) for line in f)
            if header is not None
        )


def _header(line):
    if line.strip().startswith(('#', ';')):
        return None
    written = ConfigFileWriter.SECTION_REGEX.search(line)
    read = _READER_HEADER.match(line.strip())
    if written is None and read is None:
        return None
    return _Header(
        written=written.group(0) if written is not None else None,
        section=_read_section(read.group('header')) if read else None,
    )


def _read_section(header):
    # As botocore's build_profile_map: "default", or a "profile" or
    # "sso-session" header split as a shell splits it into two words.
    if header == 'default':
        return (SectionKind.PROFILE, 'default')
    for prefix, kind in (
        ('profile', SectionKind.PROFILE),
        ('sso-session', SectionKind.SSO_SESSION),
    ):
        if header.startswith(prefix):
            try:
                parts = shlex.split(header)
            except ValueError:
                return None
            if len(parts) == 2:
                return (kind, parts[1])
            return None
    return None


def _plain_headers(profiles_config):
    # The headers of a config file with one plain header per profile.
    return tuple(
        _header(f'[{profile_to_section(name)}]') for name in profiles_config
    )


def _writer_header(kind, name):
    if kind is SectionKind.SSO_SESSION:
        return get_section_header('sso-session', name)
    return profile_to_section(name)


def _writer_matches(written, header):
    # As ConfigFileWriter._matches_section: [profile dev], or with the
    # words after the first quoted, [profile "dev"].
    if written is None:
        return False
    if written == f'[{header}]':
        return True
    parts = header.split(' ')
    quoted = f'[{parts[0]} "{" ".join(parts[1:])}"]'
    return len(parts) > 1 and written == quoted


def section_addressable(kind, name, headers):
    """Whether the config writer's update of section ``kind`` ``name``
    changes exactly the section tools read as it, given the config file's
    ``headers`` (``config_headers``)."""
    # The writer finds a section by its own form of the header, up to the
    # first "]", and adds one at the end when there's none. Tools read
    # every header, and a later one with the same name replaces an earlier
    # one. So the headers the writer would update must be the ones tools
    # read as this section, and at most one. For example, these can't be
    # written: [profile dev]q] (a write for dev]q finds none and adds one;
    # one for dev finds [profile dev]q] first), [profile dev ] and
    # [profile "a b"] (the writer adds [profile dev] and [profile 'a b'],
    # which then replace them), and [profile default] (the writer writes
    # [default]).
    header = _writer_header(kind, name)
    written = [h for h in headers if _writer_matches(h.written, header)]
    read = [h for h in headers if h.section == (kind, name)]
    return written == read and len(read) <= 1


def _addressable(name, headers):
    """Whether the config writer can write profile ``name``'s section and
    no other."""
    return section_addressable(SectionKind.PROFILE, name, headers)


def _can_use_group_credential(config):
    # The rule tools use to read an SSO profile's credentials from the
    # credential daemon: an account and a role. A profile with role_arn,
    # such as [profile admin] with source_profile = dev, gets its
    # credentials through its source profile, and tools refuse
    # credential_daemon next to role_arn or web_identity_token_file. A
    # profile with only one of the account and the role gets no pointer
    # either: the sign-in still refreshes the group for it.
    if not all(key in config for key in SSO_ROLE_CONFIG_VARS):
        return False
    return not any(
        key in config for key in ('role_arn', 'web_identity_token_file')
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
    # Only an SSO sign-in reads the group: aws login and aws configure
    # keys decide on the profile alone.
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
    peers = None
    ignored = None
    if group is not None:
        peers = sso_peers(
            session.full_config,
            group,
            profile_name,
            headers=config_headers(session),
        )
    if section.kind is SectionKind.SSO_SESSION:
        # The session's answer wins for the sign-in, so the profile's own
        # is ignored, with a warning. For example, credential_storage =
        # file in [profile dev], with credential_storage = daemon in
        # [sso-session acme], signs dev in through the credential daemon.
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
        peers=peers,
        ignored_profile_raw=ignored,
        extra_scopes=_extra_scopes(_session_config(session, group, config)),
        **_session_settings(_session_config(session, group, config)),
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
        peers=sso_peers(
            _with_session_settings(session.full_config, group, overlay),
            group,
            adds_profile=adds_profile,
            headers=config_headers(session),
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
    # with the start URL and region just entered. The peers read it as it
    # will be written, so a profile on acme with credential_daemon isn't
    # refused for a session that isn't in the file yet.
    if not isinstance(group, SessionGroup) or not settings:
        return loaded_config
    sso_sessions = dict(loaded_config.get('sso_sessions', {}))
    sso_sessions[group.name] = {
        **sso_sessions.get(group.name, {}),
        **settings,
    }
    return {**loaded_config, 'sso_sessions': sso_sessions}


def with_new_profile(target, loaded_config, name, values, headers=None):
    """``target``, a group target with no signing profile (aws configure
    sso's before the browser), for the profile ``name`` that the command
    writes with ``values`` (such as its ``sso_session``, ``sso_account_id``
    and ``sso_role_name``) over its config in ``loaded_config`` (the full
    config, as from ``Session.full_config``). The peers are read again
    with ``name`` as the signing profile, by the one rule ``sso_peers``
    has; every other fact is the target's."""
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
        peers=sso_peers(overlaid, target.group, signer=name, headers=headers),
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
    # target), the region, and the scopes split as
    # parse_sso_registration_scopes splits them, or None with no key.
    if not config:
        return {}
    scopes = config.get('sso_registration_scopes')
    if isinstance(scopes, str):
        scopes = tuple(_split_scopes(scopes))
    elif scopes is not None:
        scopes = None
    return {
        'sso_start_url': _str_or_none(config.get('sso_start_url')),
        'sso_region': _str_or_none(config.get('sso_region')),
        'registration_scopes': scopes,
    }


def _str_or_none(value):
    return value if isinstance(value, str) else None


def _split_scopes(raw):
    # As upstream's parse_sso_registration_scopes: commas, spaces around
    # each, empty ones dropped. The storage code never imports the sso
    # commands, which import it.
    return [scope.strip() for scope in raw.split(',') if scope.strip()]


def _extra_scopes(config):
    # The session's sso_registration_scopes beyond sso:account:access
    # (_split_scopes).
    raw = config.get('sso_registration_scopes')
    if not isinstance(raw, str):
        return ()
    return tuple(
        scope
        for scope in _split_scopes(raw)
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


def refuse_shadowed_sections(session, sections):
    """``refuse_shadowed_write`` for every profile section in
    ``sections`` (``Section`` to the values a command writes there, None
    removing a key). Other sections, such as an sso-session, are skipped:
    the credentials file has none. Call it before the command changes
    anything, and again at the write."""
    for section, values in sections.items():
        if section.kind is SectionKind.PROFILE:
            refuse_shadowed_write(session, section.name, values)


def refuse_unwritable_sections(session, sections):
    """Refuse when the config writer can't update one of ``sections``
    (``Section``) without changing another section, or the wrong one
    (``section_addressable``). Call it before the command changes
    anything."""
    headers = config_headers(session)
    for section in sections:
        if not section_addressable(section.kind, section.name, headers):
            raise UnwritableSectionError(
                unwritable_section_message(session, section, headers)
            )


class UnwritableSectionError(ConfigurationError):
    """A section the config writer can't update safely
    (``refuse_unwritable_sections``)."""


def unwritable_section_message(session, section, headers):
    shown = strip_control_characters(section.name)
    label = (
        f"sso-session '{shown}'"
        if section.kind is SectionKind.SSO_SESSION
        else f"profile '{shown}'"
    )
    config_file = strip_control_characters(
        session.get_config_variable('config_file')
    )
    read = [h for h in headers if h.section == (section.kind, section.name)]
    if len(read) == 1 and ']' not in section.name:
        # Such as [profile "a b"], which the CLI writes as [profile 'a b']:
        # with the header written the CLI's way, it can be updated.
        header = strip_control_characters(
            _writer_header(section.kind, section.name)
        )
        fix = f'Write its section header as [{header}]'
    else:
        fix = 'Rename it, or remove the other section headers that match it'
    return (
        f"The CLI can't update {label} in {config_file}, because of how "
        f'its section header is written. {fix}, then run the command again.'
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
