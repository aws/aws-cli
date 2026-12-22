# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a profile's config files say about its access keys."""

import enum
import os
from dataclasses import dataclass, field, replace

from botocore.configloader import build_profile_map, raw_config_parse
from botocore.credential_daemon.config import (
    CREDENTIAL_DAEMON_KEY,
    is_sso_profile_without_role,
)
from botocore.exceptions import ConfigNotFound

from awscli.customizations.configure.writer import (
    ConfigFileWriter,
    OptionsNotRemovedError,
)
from awscli.customizations.credential_daemon.model import (
    Source,
    find_credential_row,
)
from awscli.customizations.credential_daemon.names import (
    KEYS_TAG,
    is_cli_keys_row,
    tagged_credential_name,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    config_sections,
    credential_daemon_name,
    profile_or_default,
)
from awscli.customizations.credential_daemon.storage.values import (
    ConfigSectionKind,
)

ACCESS_KEY_ID_KEY = 'aws_access_key_id'
SECRET_ACCESS_KEY_KEY = 'aws_secret_access_key'
SESSION_TOKEN_KEY = 'aws_session_token'
MFA_SERIAL_KEY = 'mfa_serial'

TOKEN_KEYS = (SESSION_TOKEN_KEY, 'aws_security_token')
# The order botocore reads them in: the first one there is the token.
_TOKEN_READ_ORDER = ('aws_security_token', SESSION_TOKEN_KEY)
KEY_PIECES = (ACCESS_KEY_ID_KEY, SECRET_ACCESS_KEY_KEY, *TOKEN_KEYS)

# Settings that make botocore skip the keys in the files.
OTHER_SOURCE_KEYS = (
    'role_arn',
    'web_identity_token_file',
    'credential_source',
    'credential_process',
    'login_session',
)
_SSO_KEYS = ('sso_session', 'sso_start_url', 'sso_account_id', 'sso_role_name')

CREDENTIALS_FILE = 'credentials_file'
CONFIG_FILE = 'config_file'


class NamedCredentialKind(enum.Enum):
    """What the credential a profile's ``credential_daemon`` names holds."""

    KEYS = 'keys'
    MISSING = 'missing'
    OTHER_KEYS = 'other-keys'
    SIGN_IN = 'sign-in'


class CredentialNames:
    """The credential daemon's credentials and the profiles that name them."""

    def __init__(self, rows, users):
        self._rows = rows
        self._users = users

    def row(self, name):
        """The credential daemon's row for ``name``, or None."""
        return find_credential_row(self._rows(), name)

    def users(self, name):
        """The other profiles that name ``name``, sorted."""
        return tuple(self._users(name))


@dataclass(frozen=True)
class KeysAt:
    """Pieces of access keys in one section of one file."""

    file: str
    section: str
    values: dict

    @property
    def names(self):
        return tuple(self.values)


@dataclass(frozen=True)
class KeyFacts:
    """A profile's sections, each file on its own (not merged)."""

    profile: str
    config: dict = None
    credentials: dict = None
    config_headers: int = 0
    config_key_headers: int = 0
    config_section: str = None
    files: dict = field(default_factory=dict)
    paths: dict = field(default_factory=dict)
    source_users: tuple = ()
    uneditable: frozenset = frozenset()
    names: CredentialNames = field(default=None, compare=False)
    sso_sessions: dict = field(default_factory=dict)

    @property
    def merged(self):
        """The credentials file's keys over the config file's."""
        return {**(self.config or {}), **(self.credentials or {})}

    @property
    def mfa_serial(self):
        """The profile's ``mfa_serial`` from both files merged, or None."""
        return self.merged.get(MFA_SERIAL_KEY)

    @property
    def region(self):
        """The profile's ``region`` from both files merged, or None."""
        # Only the profile's own setting, not the command's region.
        region = self.merged.get('region')
        if not region or not isinstance(region, str):
            return None
        return region

    @property
    def daemon_setting(self):
        """The profile's ``credential_daemon`` from both sections merged."""
        # The reader takes the full config: an SSO check reads the sso-session.
        loaded_config = {
            'profiles': {self.profile: self.merged},
            'sso_sessions': self.sso_sessions,
        }
        return credential_daemon_name(self.profile, loaded_config)

    @property
    def keys_name(self):
        """The name the CLI stores the profile's access keys under."""
        return tagged_credential_name(KEYS_TAG, self.profile)

    @property
    def name_row(self):
        """The credential daemon's row for ``keys_name``, or None."""
        return self.names.row(self.keys_name)

    @property
    def name_users(self):
        """The other profiles whose ``credential_daemon`` is ``keys_name``."""
        return self.names.users(self.keys_name)

    @property
    def named_credential_kind(self):
        """The ``NamedCredentialKind`` of the credential the profile names."""
        row = self.names.row(self.daemon_setting.name)
        if row is None:
            return NamedCredentialKind.MISSING
        if is_cli_keys_row(row):
            return NamedCredentialKind.KEYS
        if row.source == Source.IAM_USER:
            return NamedCredentialKind.OTHER_KEYS
        return NamedCredentialKind.SIGN_IN

    @property
    def named_credential_users(self):
        """The other profiles that name the same credential."""
        return self.names.users(self.daemon_setting.name)

    @property
    def other_source(self):
        """The setting that gives the profile credentials other than the files' keys, or None."""
        merged = self.merged
        for key in OTHER_SOURCE_KEYS:
            if key in merged:
                return key
        if _other_sso_source(merged):
            return next(key for key in _SSO_KEYS if key in merged)
        return None

    @property
    def signs_in_with_sso(self):
        """Whether the profile gets its credentials from SSO."""
        # Not other_source: credential_process beside SSO doesn't change it.
        return _other_sso_source(self.merged)

    @property
    def used_pair(self):
        """The ``KeysAt`` botocore gets the profile's access keys from, or None."""
        # A key ID without its secret is a partial credentials error: no pair.
        at = self.key_id_at
        if at is not None and SECRET_ACCESS_KEY_KEY in at.values:
            return at
        return None

    @property
    def key_section(self):
        """The key ID and token in the section botocore reads its keys from."""
        # Only that section's token counts.
        at = self.key_id_at
        return KeySection.of(at.values if at is not None else {})

    @property
    def key_id_at(self):
        """The ``KeysAt`` with the key ID botocore reads, or None."""
        # The credentials file first, as botocore's providers read them.
        return next(
            (at for at in self._pieces() if ACCESS_KEY_ID_KEY in at.values),
            None,
        )

    @property
    def unused_pieces(self):
        """Each ``KeysAt`` with pieces of keys that botocore doesn't use."""
        seen = [self.used_pair] if self.used_pair is not None else []
        unused = []
        for at in self._pieces():
            if not any(self._same_section(at, other) for other in seen):
                unused.append(at)
            seen.append(at)
        return tuple(unused)

    def _same_section(self, a, b):
        # Both files can be the same file.
        if a.section != b.section:
            return False
        if a.file == b.file:
            return True
        paths = [self.paths.get(at.file) for at in (a, b)]
        if None in paths:
            return False
        try:
            # Also a hard link, or another case on a case-insensitive filesystem.
            return os.path.samefile(paths[0], paths[1])
        except OSError:
            return False

    def _pieces(self):
        # The credentials file first, as botocore reads it.
        found = []
        sections = (
            (CREDENTIALS_FILE, self.profile, self.credentials),
            (CONFIG_FILE, self.config_section, self.config),
        )
        for file, section, values in sections:
            pieces = {
                name: values[name]
                for name in KEY_PIECES
                if values is not None and name in values
            }
            if pieces:
                found.append(KeysAt(file, section, pieces))
        return found


def _other_sso_source(config):
    # An SSO profile with neither an account nor a role is skipped.
    return any(
        key in config for key in _SSO_KEYS
    ) and not is_sso_profile_without_role(config)


@dataclass(frozen=True)
class KeySection:
    """The access key ID and session token a profile has before a command writes."""

    key_id: object = None
    token: object = None

    @classmethod
    def of(cls, config):
        """The ``KeySection`` in one section's values."""
        name = read_token_name(config)
        token = None if name is None else config[name]
        return cls(config.get(ACCESS_KEY_ID_KEY), token)


def read_token_name(values):
    """The token name botocore reads in ``values``, or None if there's none."""
    return next((name for name in _TOKEN_READ_ORDER if name in values), None)


def key_section(session, profile_name):
    """The ``KeySection`` for ``profile_name`` (None is the default profile)."""
    return read(session, profile_name).key_section


def read(session, profile_name, names=None):
    """The ``KeyFacts`` for ``profile_name`` (None is the default profile)."""
    profile_name = profile_or_default(profile_name)
    files = {
        variable: session.get_config_variable(variable)
        for variable in (CREDENTIALS_FILE, CONFIG_FILE)
    }
    paths = {variable: _path(shown) for variable, shown in files.items()}
    if profile_name not in session.available_profiles:
        return KeyFacts(
            profile_name,
            files=files,
            paths=paths,
            names=names,
        )
    return replace(_from_files(profile_name, files, paths), names=names)


def reread(facts):
    """``facts`` read again from the same files, as they are now."""
    return _from_files(
        facts.profile, facts.files, facts.paths, check_writer=False
    )


def _from_files(profile_name, files, paths, check_writer=True):
    # Use the settings as written: raw_config_parse expands them itself.
    config = _sections(files[CONFIG_FILE])
    credentials = _sections(files[CREDENTIALS_FILE])
    headers = config_sections(config, ConfigSectionKind.PROFILE, profile_name)
    loaded = build_profile_map(config)
    profiles = loaded['profiles']
    config_section = headers[0] if len(headers) == 1 else None
    facts = KeyFacts(
        profile_name,
        config=profiles.get(profile_name),
        credentials=credentials.get(profile_name),
        config_headers=len(headers),
        config_key_headers=sum(
            1
            for header in headers
            if ACCESS_KEY_ID_KEY in config[header]
            or SECRET_ACCESS_KEY_KEY in config[header]
        ),
        config_section=config_section,
        files=files,
        paths=paths,
        source_users=_source_users(profile_name, profiles, credentials),
        sso_sessions=loaded['sso_sessions'],
    )
    if not check_writer:
        return facts
    return replace(facts, uneditable=_uneditable(facts))


def _uneditable(facts):
    # The file of the used pair, if the writer couldn't remove it as written.
    pair = facts.used_pair
    if pair is None:
        return frozenset()
    if pair.section is None:
        # Two config sections for the profile: no one section to edit.
        return frozenset({pair.file})
    try:
        ConfigFileWriter().remove_options(
            pair.names,
            pair.section,
            facts.paths[pair.file],
            remove_empty_section=True,
            check_only=True,
        )
    except (OptionsNotRemovedError, OSError, UnicodeDecodeError):
        return frozenset({pair.file})
    return frozenset()


def _source_users(profile_name, profiles, credentials):
    # Other profiles that assume a role with this one's keys.
    names = set(profiles) | set(credentials)
    users = []
    for name in names:
        values = {**profiles.get(name, {}), **credentials.get(name, {})}
        if (
            name != profile_name
            and values.get('source_profile') == profile_name
            and _assumes_a_role(values)
        ):
            users.append(name)
    return tuple(sorted(users))


def _assumes_a_role(values):
    # As AssumeRoleProvider decides.
    return (
        'role_arn' in values
        and 'web_identity_token_file' not in values
        and 'credential_source' not in values
        and (
            CREDENTIAL_DAEMON_KEY not in values
            or is_sso_profile_without_role(values)
        )
    )


def _path(variable_value):
    # Variables, then ~, as raw_config_parse does; the writer doesn't expand.
    return os.path.expanduser(os.path.expandvars(variable_value))


def _sections(path):
    try:
        return raw_config_parse(path)
    except ConfigNotFound:
        return {}
