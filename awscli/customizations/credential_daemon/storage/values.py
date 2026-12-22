# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential_storage setting's values and the types that carry them."""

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


class CredentialLocation(Enum):
    """Where a profile's credentials go."""

    DAEMON = DAEMON
    FILE = FILE


class StorageDecisionSource(Enum):
    """Where a storage decision came from."""

    ENV = 'env'
    SAVED = 'saved'
    NEW_ANSWER = 'answer'
    # No answer, but the profile is already in the credential daemon.
    PROFILE = 'profile'
    # No answer and no question.
    DEFAULT = 'default'
    # Files: an SSO profile with no account and no role.
    SSO_WITHOUT_ROLE = 'sso-without-role'
    # Files: the SSO session asks for extra registration scopes.
    SCOPES = 'scopes'
    # Files: a profile on the SSO session reads its token from the files.
    TOKEN_READER = 'token-reader'
    # Files, not asked: no profile in the SSO group could use the daemon.
    NO_SESSION_PROFILES = 'no-session-profiles'


class StorageQuestionKind(Enum):
    """What a storage question is about."""

    SESSION = 'session'
    STATIC_KEYS = 'keys'
    # An SSO sign-in; its answer is kept for every profile that shares it.
    SSO = 'sso'


class ConfigSectionKind(Enum):
    """The kind of config section a storage answer is read from."""

    PROFILE = 'profile'
    # An [sso-session acme] section, shared by its profiles.
    SSO_SESSION = 'sso-session'


@dataclass(frozen=True)
class ConfigSection:
    """A config section."""

    kind: ConfigSectionKind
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
        return ConfigSection(ConfigSectionKind.SSO_SESSION, self.name)


@dataclass(frozen=True)
class SSOSessionProfiles:
    """The profiles in an SSO group, in config file order."""

    # The profiles the group's credential is for.
    eligible: tuple = ()
    # The eligible profiles that already name the group's credential.
    in_daemon: tuple = ()
    # Profiles naming the group's credential whose account or role the
    # daemon refuses.
    refused_named: tuple = ()
    # The credential the signing profile names, or None.
    signer_replaces: object = None
    # Profiles with no account, role or role_arn.
    token_readers: tuple = ()
    # Profiles the sign-in can't set a daemon setting for, such as ones whose
    # section the config writer can't find.
    kept_on_files: tuple = ()
    # (profile, credential_storage as read, or None) for each addressable
    # profile, for a group with members_hold_answer.
    member_storage: tuple = ()
    # Whether the command is about to add a profile to the group.
    adds_profile: bool = False
    # The profile aws configure sso --profile names, or None.
    configured_profile: str = None


@dataclass(frozen=True)
class StartUrlGroup(SSOGroup):
    """The legacy profiles with this ``sso_start_url`` and no ``sso_session``."""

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
        return ConfigSection(ConfigSectionKind.PROFILE, profile_name)


@dataclass(frozen=True)
class StorageContext:
    """The command's call context; the defaults are a command that doesn't ask."""

    kind: StorageQuestionKind = StorageQuestionKind.SESSION
    may_ask: bool = False
    # The MFA device the keys are stored with, only shown.
    mfa_device: str = None
    # Where the keys a store removes from the files are, as the question names it.
    replaces_file_keys: str = None
    # Other profiles that use those keys through source_profile.
    source_users: tuple = ()


class StorageRefusalCode(Enum):
    """Why a storage decision refuses the command."""

    # A value that isn't one line.
    NOT_ONE_VALUE = 'not-one-value'
    # A value other than daemon or file.
    INVALID_VALUE = 'invalid-value'
    # Daemon for an SSO profile with no account and no role; the last arg
    # is the StorageDecisionSource that said daemon.
    SSO_WITHOUT_ROLE_DAEMON = 'sso-without-role-daemon'


@dataclass(frozen=True)
class StorageRefusal:
    """A refused decision: ``code`` and the facts its message names."""

    code: StorageRefusalCode
    args: tuple = ()


def parse_storage(raw, where):
    """The ``CredentialLocation`` ``raw`` names, or a ``StorageRefusal``."""
    if not isinstance(raw, str):
        # An indented line after the key makes the value a dict.
        return StorageRefusal(StorageRefusalCode.NOT_ONE_VALUE, (where,))
    normalized = normalize(raw)
    if normalized not in (DAEMON, FILE):
        return StorageRefusal(StorageRefusalCode.INVALID_VALUE, (raw, where))
    return CredentialLocation(normalized)


@dataclass(frozen=True)
class StorageSetting:
    """One storage setting: ``raw`` as read (None when unset), and the
    ``storage`` it names or the ``refusal`` for a value that names none."""

    raw: object = None
    storage: CredentialLocation = None
    refusal: StorageRefusal = None

    def says(self, storage):
        """Whether the setting names ``storage``."""
        return self.storage is storage


UNSET = StorageSetting()


def parse_setting(raw, where):
    """The ``StorageSetting`` for ``raw`` (``parse_storage``), or
    ``UNSET`` for None."""
    if raw is None:
        return UNSET
    parsed = parse_storage(raw, where)
    if isinstance(parsed, StorageRefusal):
        return StorageSetting(raw, refusal=parsed)
    return StorageSetting(raw, storage=parsed)


@dataclass(frozen=True)
class WritePlan:
    """The config values a storage answer adds to a command's write."""

    profile: str
    profile_values: dict
    other_sections: dict = field(default_factory=dict)


def normalize(value):
    """A setting value without case or surrounding spaces."""
    return value.strip().lower()
