# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential_storage setting's name and values, the call context a
command decides with, the parse of one value, and what a command writes
for its answer. Nothing here reads files or the environment."""

from dataclasses import dataclass, field
from enum import Enum

CREDENTIAL_STORAGE = 'credential_storage'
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
    # Files, because the SSO session asks for registration scopes beyond
    # sso:account:access, for a tool that reads its access token from the
    # files.
    SCOPES = 'scopes'
    # Files, because a profile on the SSO session reads the session's
    # access token from the files itself.
    TOKEN_READER = 'token-reader'
    # Files, not asked: no profile in the SSO group could read the group's
    # credential from the credential daemon.
    NO_PEERS = 'no-peers'


class Kind(Enum):
    """What a storage question is about. Never written or shown."""

    SESSION = 'session'
    STATIC_KEYS = 'keys'
    # An SSO sign-in (aws sso login, aws configure sso), whose answer is
    # kept for every profile that shares the sign-in.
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


@dataclass(frozen=True)
class Refusal:
    """Why a storage decision refuses the command. Each kind has the facts
    its message names (``messages.refusal_error``)."""


@dataclass(frozen=True)
class NotOneValue(Refusal):
    """A value that isn't one line, such as an indented line after the
    key, read from ``where``."""

    where: str


@dataclass(frozen=True)
class InvalidValue(Refusal):
    """A value other than daemon or file: ``raw``, read from ``where``."""

    raw: str
    where: str


@dataclass(frozen=True)
class SSOWithoutRoleDaemon(Refusal):
    """AWS_CREDENTIAL_STORAGE=daemon, or credential_storage = daemon in
    the profile, for ``profile``, an SSO profile with no account and no
    role. ``key`` is the key the reason names, and ``source`` what said
    daemon: ``Source.ENV`` or ``Source.SAVED``."""

    profile: str
    key: str
    source: Source


def parse_storage(raw, where):
    """The ``Storage`` that ``raw``, a value read from ``where`` (such as
    ``AWS_CREDENTIAL_STORAGE`` or ``credential_storage in profile "dev"``),
    names, or a ``Refusal`` if it names none. Case and spaces around it
    don't count."""
    if not isinstance(raw, str):
        # An indented line after the key makes the value a dict.
        return NotOneValue(where)
    normalized = normalize(raw)
    if normalized not in (DAEMON, FILE):
        return InvalidValue(raw, where)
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
    sections, by ``Section``, such as
    ``{Section(SectionKind.SSO_SESSION, 'acme'): {'credential_storage':
    'daemon'}}`` for an sso-session's new answer.
    """

    profile: str
    profile_values: dict
    other_sections: dict = field(default_factory=dict)


def normalize(value):
    """A setting value as it's compared: without case or spaces around
    it."""
    return value.strip().lower()
