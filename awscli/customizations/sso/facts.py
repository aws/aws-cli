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
    """The profiles that sign in to SSO together: one sign-in and one
    credential for all of them. Each kind of group, such as
    ``SessionGroup`` or ``StartUrlGroup``, says how it's named."""

    # Whether each profile in the group holds its own copy of the answer.
    # No for [sso-session acme], which holds it for every profile on the
    # session.
    members_hold_answer = False
    # Whether the group signs in only with the device code flow. No for
    # [sso-session acme], which has a client registration of its own, as
    # the authorization code flow needs.
    device_code_only = False

    def credential_name(self):
        """The name the CLI gives the group's credential in the credential
        daemon, such as ``sso.acme``."""
        raise NotImplementedError

    def label(self):
        """The group as lines name it, such as ``sso-session 'acme'``."""
        raise NotImplementedError

    def answer_section(self, profile_name):
        """The section that holds the group's credential_storage answer
        when ``profile_name`` signs in."""
        raise NotImplementedError

    def cache_key(self):
        """The key of the group's token in ~/.aws/sso/cache, as upstream
        names the file."""
        raise NotImplementedError


@dataclass(frozen=True)
class SessionGroup(SSOGroup):
    """The profiles that sign in through ``[sso-session name]``: one SSO
    sign-in, one token, and one credential for all of them."""

    name: str

    @property
    def session_name(self):
        """The sso-session's name, which upstream's cache keys use."""
        return self.name

    def cache_key(self):
        """The key of the group's token in ~/.aws/sso/cache, as upstream
        names the file: from the session's name."""
        return sso_token_cache_key(None, session_name=self.name)

    def credential_name(self):
        """The name the CLI gives the group's credential in the credential
        daemon, such as ``sso.acme``."""
        return tagged_credential_name(SSO_TAG, self.name)

    def label(self):
        """The group as lines name it, such as ``sso-session 'acme'``."""
        return f"sso-session '{self.name}'"

    def answer_section(self, profile_name):
        """The section that holds the group's credential_storage answer,
        whichever profile signs in: the session's own."""
        return Section(SectionKind.SSO_SESSION, self.name)


@dataclass(frozen=True)
class StartUrlGroup(SSOGroup):
    """The legacy profiles that sign in at ``url``: each with that exact
    ``sso_start_url`` and no ``sso_session``. Like upstream's token file,
    one sign-in, one token, and one credential for all of them."""

    url: str
    # Whether each profile in the group holds its own copy of the answer.
    # Yes: there's no section for the group, so the profile signing in
    # holds it, and the sign-in copies it to the others.
    members_hold_answer = True
    # Whether the group signs in only with the device code flow. Yes: as
    # upstream, which signs legacy profiles in with a device code.
    device_code_only = True
    # No sso-session: upstream's cache keys use the start URL.
    session_name: ClassVar[object] = None

    def cache_key(self):
        """The key of the group's token in ~/.aws/sso/cache, as upstream
        names the file: from the start URL as written."""
        return sso_token_cache_key(self.url)

    def credential_name(self):
        """The name the CLI gives the group's credential in the credential
        daemon, such as ``sso.acme.awsapps.com-start-66ae158b``."""
        return start_url_credential_name(self.url)

    def label(self):
        """The group as lines name it, such as ``the SSO sign-in for
        https://acme.awsapps.com/start``."""
        return f'the SSO sign-in for {self.url}'

    def answer_section(self, profile_name):
        """The section that holds the group's credential_storage answer:
        the profile signing in."""
        return Section(SectionKind.PROFILE, profile_name)


@dataclass(frozen=True)
class SSOPeers:
    """The profiles in an SSO group, as one sign-in through ``signer``
    sees them (``sso_peers``). Profile names are in config file
    order."""

    # The profiles the group's credential is for: each gets
    # credential_daemon = credential_name when the group is in the
    # credential daemon.
    eligible: tuple = ()
    # The eligible profiles that already name the group's credential.
    in_daemon: tuple = ()
    # The credential the signing profile names, such as login.dev, which
    # the sign-in replaces with the group's (the profile is then eligible),
    # or with files removes from the profile, or None.
    signer_replaces: object = None
    # The name the group's credential has in the credential daemon.
    credential_name: str = None
    # (profile, profiles.BrokenPointer) when tools refuse the signing
    # profile's credential_daemon, such as credential_daemon = my keys;
    # else None.
    broken_signer: object = None
    # Profiles in the group that read the group's SSO access token from
    # the files themselves: no account, no role and no role_arn, such as
    # [profile ci] with only sso_session = acme.
    token_readers: tuple = ()
    # Profiles in the group that keep reading the group's SSO token from
    # the files when it's in the credential daemon, because the sign-in
    # can't point them there, such as [profile dev]q], whose section the
    # config writer can't find.
    kept_on_files: tuple = ()
    # (profile, its credential_storage as a StorageSetting) for each
    # profile in the group the config writer can address, in order: for a
    # group whose profiles each hold the answer (members_hold_answer).
    member_storage: tuple = ()
    # Whether the command is about to add a profile to the group, such as
    # aws configure sso before the new profile has a name: the group then
    # has a reader even when none of its profiles can get a pointer yet.
    adds_profile: bool = False


@dataclass(frozen=True)
class SSOFacts:
    """What an SSO sign-in's storage decision reads about its group
    (``StorageTarget.sso``), from ``read_sso_target``."""

    # The SSO group the sign-in is for (SSOGroup).
    group: SSOGroup
    # The profiles in that group (SSOPeers).
    peers: SSOPeers
    # For a sign-in whose answer is the group's, credential_storage in the
    # signing profile itself, which the sign-in ignores; else None.
    ignored_profile_raw: object = None
    # The registration scopes the group asks for beyond
    # sso:account:access, in order.
    extra_scopes: tuple = ()
    # The group's sso_start_url, sso_region and sso_registration_scopes
    # (split as upstream splits them; None when the key isn't there), as
    # written in its config. They name the client registration a file
    # sign-in cached.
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
):
    """The ``StorageTarget`` for an SSO sign-in through ``profile_name``
    (None is the default profile), with its group's facts in ``sso``
    (``SSOFacts``, or None for a profile in no group), from both files and
    ``environ`` (default ``os.environ``). The answer is the group's
    (``SSOGroup.answer_section``).

    ``sso_session`` names the sso-session the sign-in is for, such as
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
    group = sso_group(config)
    section = Section(SectionKind.PROFILE, profile_name)
    if group is not None:
        section = group.answer_section(profile_name)
    env_raw, saved_raw, where = raw_setting(session, section, environ)
    sso_key = None
    if not (group is not None and 'role_arn' in config):
        # A profile with no account and no role, such as [profile ci] with
        # only sso_session = acme, keeps its own credentials in files: aws
        # login --profile ci uses files. An SSO sign-in through ci follows
        # the session's rule for a profile that reads its token instead
        # (sso.rules), which comes first. Not one with role_arn: aws sso
        # login --profile admin, with sso_session = acme and role_arn,
        # signs in for the profiles admin's role reads from, so it follows
        # acme's answer, and is asked about acme when it has none.
        sso_key = sso_without_role_key(config)
    facts = None
    if group is not None:
        ignored = None
        if section.kind is SectionKind.SSO_SESSION:
            # The session's answer wins for the sign-in, so the profile's
            # own is ignored, with a warning. For example,
            # credential_storage = file in [profile dev], with
            # credential_storage = daemon in [sso-session acme], signs dev
            # in through the credential daemon.
            ignored = config.get(CREDENTIAL_STORAGE)
        facts = _facts(
            group,
            sso_peers(session.full_config, group, profile_name),
            _session_config(session, group, config),
            ignored,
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


def _facts(group, peers, config, ignored=None):
    return SSOFacts(
        group=group,
        peers=peers,
        ignored_profile_raw=ignored,
        extra_scopes=_extra_scopes(config),
        **_session_settings(config),
    )


def sso_group(config):
    """The SSO group (``SSOGroup``) the profile with ``config`` signs
    in with, or None for a profile that isn't in one."""
    name = config.get('sso_session')
    # [profile dev] with sso_session = acme signs in through
    # [sso-session acme], even before that section exists: aws configure
    # sso writes it, and aws sso login refuses a session that isn't there
    # before anything is decided. An empty value, or a dict (an indented
    # line after the key), is in no group, as upstream treats it.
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
    """Whether the config writer can find ``[sso-session name]`` to update
    it."""
    # It finds a section by its header up to the first "]", so a write for
    # [sso-session "a]b"] would add the section again, and the file would
    # no longer parse. Such a session signs in with files, as before, like
    # a peer such as [profile dev]q] (sso_peers).
    return ']' not in name


def sso_peers(
    loaded_config, group, signer=None, adds_profile=False, written=None
):
    """The ``SSOPeers`` of ``group`` among the profiles of
    ``loaded_config`` (the full config, as from ``Session.full_config``,
    profiles in file order), for a sign-in through the profile ``signer``.
    The only place that turns the profiles' pointers into peer facts.
    ``adds_profile`` says the command is about to add a profile to the
    group (``SSOPeers.adds_profile``). ``written`` is a profile the
    command writes itself, such as the one aws configure sso adds."""
    # The group's name is made from its config, so a profile that points
    # at the group stores that same name: any other name is another
    # credential. For example, with [sso-session acme], sso.acme is the
    # group's and login.dev isn't.
    credential_name = group.credential_name()
    eligible = []
    in_daemon = []
    broken_signer = None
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
        # Else it names another credential, such as credential_daemon =
        # login.dev: it keeps that credential, and the group's sign-in
        # doesn't change it.
    return SSOPeers(
        eligible=tuple(eligible),
        in_daemon=tuple(in_daemon),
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
        sso=_facts(
            group,
            sso_peers(
                _with_session_settings(session.full_config, group, overlay),
                group,
                adds_profile=adds_profile,
            ),
            config,
        ),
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


def with_new_profile(target, loaded_config, name, values):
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
    # A legacy group's answer is the profile's own, so for the new profile
    # it's written with the profile.
    return replace(
        target,
        profile=name,
        answer_section=group.answer_section(name),
        sso=replace(
            target.sso,
            peers=sso_peers(overlaid, group, signer=name, written=name),
        ),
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
