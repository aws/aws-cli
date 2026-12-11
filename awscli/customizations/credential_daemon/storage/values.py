# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential_storage setting's name and values, the call context a
command decides with, the parse of one value, and what a command writes
for its answer. Nothing here reads files or the environment."""

from dataclasses import dataclass, field
from enum import Enum
from typing import ClassVar

from botocore.utils import sso_token_cache_key

from awscli.customizations.credential_daemon.names import (
    SSO_TAG,
    start_url_credential_name,
    tagged_credential_name,
)

CREDENTIAL_STORAGE = 'credential_storage'
# The registration scope every SSO sign-in gets; any other is extra.
SSO_ACCOUNT_ACCESS_SCOPE = 'sso:account:access'
CREDENTIAL_STORAGE_ENV_VAR = 'AWS_CREDENTIAL_STORAGE'
DAEMON = 'daemon'
FILE = 'file'


class Storage(Enum):
    """Where a profile's credentials go. Config files and messages use the
    setting's values, ``DAEMON`` and ``FILE`` (``.value``), never the
    member."""

    DAEMON = DAEMON
    FILE = FILE


class Source(Enum):
    """Where a storage decision came from."""

    ENV = 'env'
    SAVED = 'saved'
    NEW_ANSWER = 'answer'
    # No answer, but the profile is already in the credential daemon.
    PROFILE = 'profile'
    # No answer and no question: no terminal, or the credential daemon
    # isn't running.
    DEFAULT = 'default'
    # Files, because the profile is an SSO profile with no account and no
    # role, so the credential daemon is never used for it
    # (``sso_without_role_reason``).
    SSO_WITHOUT_ROLE = 'sso-without-role'
    # Files: the SSO session asks for extra registration scopes.
    SCOPES = 'scopes'
    # Files: a profile on the SSO session reads its token from the files.
    TOKEN_READER = 'token-reader'
    # Files, not asked: no profile in the SSO group could use the daemon.
    NO_SESSION_PROFILES = 'no-session-profiles'


class Kind(Enum):
    """What a storage question is about. Never written or shown."""

    SESSION = 'session'
    STATIC_KEYS = 'keys'
    # An SSO sign-in; its answer is kept for every profile that shares it.
    SSO = 'sso'


class SectionKind(Enum):
    """The kind of config section a storage answer is read from."""

    PROFILE = 'profile'
    # An [sso-session acme] section, which every profile on the session
    # shares.
    SSO_SESSION = 'sso-session'


@dataclass(frozen=True)
class Section:
    """A config section, such as ``Section(SectionKind.PROFILE, 'dev')``."""

    kind: SectionKind
    name: str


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
class Mode:
    """The command's call context. The defaults are a command that doesn't
    ask.

    ``mfa_device`` is the MFA device that access keys (``Kind.STATIC_KEYS``)
    are stored with, as the command found it, or None for none. It's only
    shown, in the storage question and the line after the store.

    ``replaces_file_keys`` is where the keys that a store in the
    credential daemon removes from the files are, as the question names
    it, such as ``~/.aws/credentials [dev]``, or None when it removes
    none. Only shown, in the question.

    ``source_users`` are the other profiles that use those keys through
    ``source_profile``, named in the question after them.
    """

    kind: Kind = Kind.SESSION
    may_ask: bool = False
    mfa_device: str = None
    replaces_file_keys: str = None
    source_users: tuple = ()


class RefusalCode(Enum):
    """Why a storage decision refuses the command."""

    # A value that isn't one line, such as an indented line after the key.
    NOT_ONE_VALUE = 'not-one-value'
    # A value other than daemon or file.
    INVALID_VALUE = 'invalid-value'
    # AWS_CREDENTIAL_STORAGE=daemon, or credential_storage = daemon in the
    # profile, for an SSO profile with no account and no role. Its args end
    # with the Source that said daemon: ENV or SAVED.
    SSO_WITHOUT_ROLE_DAEMON = 'sso-without-role-daemon'


@dataclass(frozen=True)
class Refusal:
    """A refused decision: ``code`` and the facts its message names
    (``messages.refusal_error``)."""

    code: RefusalCode
    args: tuple = ()


def parse_storage(raw, where):
    """The ``Storage`` that ``raw``, a value read from ``where`` (such as
    ``AWS_CREDENTIAL_STORAGE`` or ``credential_storage in profile "dev"``),
    names, or a ``Refusal`` if it names none. Case and spaces around it
    don't count."""
    if not isinstance(raw, str):
        # An indented line after the key makes the value a dict.
        return Refusal(RefusalCode.NOT_ONE_VALUE, (where,))
    normalized = normalize(raw)
    if normalized not in (DAEMON, FILE):
        return Refusal(RefusalCode.INVALID_VALUE, (raw, where))
    return Storage(normalized)


@dataclass(frozen=True)
class StorageSetting:
    """One credential_storage value, as read (``raw``, None when it isn't
    set) and as parsed: the ``Storage`` it names, or the ``Refusal`` for a
    value that names none."""

    raw: object = None
    storage: Storage = None
    refusal: Refusal = None

    def says(self, storage):
        """Whether the value names ``storage``."""
        return self.storage is storage

    def says_other_than(self, storage):
        """Whether the value is one line that doesn't name ``storage``,
        an invalid word included."""
        # Not a value that isn't one line, such as an indented line after
        # the key: there's no word in it to change.
        return isinstance(self.raw, str) and self.storage is not storage


UNSET = StorageSetting()


def parse_setting(raw, where):
    """The ``StorageSetting`` for ``raw``, read from ``where``
    (``parse_storage``), or ``UNSET`` when ``raw`` is None."""
    if raw is None:
        return UNSET
    parsed = parse_storage(raw, where)
    if isinstance(parsed, Refusal):
        return StorageSetting(raw, refusal=parsed)
    return StorageSetting(raw, storage=parsed)


@dataclass(frozen=True)
class WritePlan:
    """The config values a storage answer adds to a command's write
    (``ask.CredentialStorage.values_for_write``).

    ``profile_values`` go in the command's own write of ``profile``, such
    as ``{'credential_storage': 'file'}`` after a new no, or ``{}`` when
    nothing new was answered. ``other_sections`` are values for other
    sections, by ``Section``.
    """

    profile: str
    profile_values: dict
    other_sections: dict = field(default_factory=dict)


def normalize(value):
    """A setting value as it's compared: without case or spaces around
    it."""
    return value.strip().lower()
