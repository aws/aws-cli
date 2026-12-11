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
    SectionKind,
)

ACCESS_KEY_ID_KEY = 'aws_access_key_id'
SECRET_ACCESS_KEY_KEY = 'aws_secret_access_key'
SESSION_TOKEN_KEY = 'aws_session_token'
MFA_SERIAL_KEY = 'mfa_serial'

# The session token names botocore reads next to the keys.
TOKEN_KEYS = (SESSION_TOKEN_KEY, 'aws_security_token')
# The order botocore reads them in: the first one there is the token, even
# an empty one.
TOKEN_READ_ORDER = ('aws_security_token', SESSION_TOKEN_KEY)
# Every piece of a pair of access keys that sits in a profile's section.
KEY_PIECES = (ACCESS_KEY_ID_KEY, SECRET_ACCESS_KEY_KEY, *TOKEN_KEYS)

# Settings that make botocore get the profile's credentials some other way
# than access keys in the files, before it reads those keys. An SSO profile
# counts only with an account or a role (``_other_sso_source``).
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


class PointerKind(enum.Enum):
    """What the credential a profile's ``credential_daemon`` names holds
    (``KeyFacts.pointer_kind``)."""

    # Access keys the CLI stored (``names.is_cli_keys_row``).
    KEYS = 'keys'
    # The credential daemon has no credential of that name.
    MISSING = 'missing'
    # Access keys another tool stored, or the CLI before it tagged them.
    OTHER_KEYS = 'other-keys'
    # Anything else, such as an aws login or SSO sign-in.
    SIGN_IN = 'sign-in'


class CredentialNames:
    """The credential daemon's credentials and the profiles that name
    them, read on first use: ``rows()`` lists the credential daemon's
    credentials (``model.CredentialRow``), once per run, and
    ``users(name)`` gives the other profiles whose ``credential_daemon``
    is ``name``."""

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
    """Pieces of access keys in one section of one file: ``file`` is
    ``CREDENTIALS_FILE`` or ``CONFIG_FILE``, ``section`` the header as
    written, without brackets (such as ``profile dev``), and ``values``
    the pieces there, by name, in ``KEY_PIECES`` order."""

    file: str
    section: str
    values: dict

    @property
    def names(self):
        return tuple(self.values)


@dataclass(frozen=True)
class KeyFacts:
    """A profile's sections, each file on its own (not merged): ``config``
    from the config file and ``credentials`` from the shared credentials
    file, each None when that file has no section for the profile.
    ``config_headers`` is how many config file sections name it, such as
    2 for both ``[default]`` and ``[profile default]``; ``config_section``
    is the header of the one that does, as written (such as
    ``profile dev``).

    ``files`` has each file (``CREDENTIALS_FILE``, ``CONFIG_FILE``) as the
    setting is written, so ``~`` shows, and ``paths`` the path the session
    reads for it, for the writer. ``source_users`` are the other profiles
    that name this one as their ``source_profile``. ``uneditable`` has the
    file of ``used_pair`` when aws configure's writer can't remove that
    pair as it's written (``ConfigFileWriter.remove_options``).
    ``names`` (``CredentialNames``) reads the credential daemon, only for
    the facts below that need it. ``sso_sessions`` are the config file's
    sso-sessions, by name.
    """

    profile: str
    config: dict = None
    credentials: dict = None
    config_headers: int = 0
    config_section: str = None
    files: dict = field(default_factory=dict)
    paths: dict = field(default_factory=dict)
    source_users: tuple = ()
    uneditable: frozenset = frozenset()
    names: CredentialNames = field(default=None, compare=False)
    sso_sessions: dict = field(default_factory=dict)

    @property
    def merged(self):
        """The profile as the session merges it: the credentials file's
        keys over the config file's."""
        return {**(self.config or {}), **(self.credentials or {})}

    @property
    def mfa_serial(self):
        """The profile's ``mfa_serial``, as written, from both files
        merged, or None."""
        # Read as botocore and aws configure mfa-login read it, so a
        # device in ~/.aws/credentials [dev] counts too.
        return self.merged.get(MFA_SERIAL_KEY)

    @property
    def region(self):
        """The profile's ``region``, as written, from both files merged,
        or None."""
        # Where the credential daemon makes its STS calls with keys stored
        # for the profile. Only the profile's own setting, not the
        # command's region or AWS_REGION, so aws configure and its import
        # store a profile's keys with the same region.
        region = self.merged.get('region')
        if not region or not isinstance(region, str):
            # An empty region, or one with an indented block under it.
            return None
        return region

    @property
    def pointer(self):
        """The profile's ``credential_daemon`` (``profiles.Pointer``), from
        both sections merged as the session merges them."""
        # The reader takes the full config, as the session loads it: an
        # SSO profile's check reads the sso-session it names, such as
        # [sso-session acme] for sso_session = acme.
        loaded_config = {
            'profiles': {self.profile: self.merged},
            'sso_sessions': self.sso_sessions,
        }
        return credential_daemon_name(self.profile, loaded_config)

    @property
    def keys_name(self):
        """The name the CLI stores the profile's access keys under, such
        as ``keys.dev``."""
        return tagged_credential_name(KEYS_TAG, self.profile)

    @property
    def name_row(self):
        """The credential daemon's row for ``keys_name``, or None."""
        return self.names.row(self.keys_name)

    @property
    def name_users(self):
        """The other profiles whose ``credential_daemon`` is
        ``keys_name``."""
        return self.names.users(self.keys_name)

    @property
    def pointer_kind(self):
        """The ``PointerKind`` of the credential the profile's valid
        ``credential_daemon`` names."""
        row = self.names.row(self.pointer.name)
        if row is None:
            return PointerKind.MISSING
        if is_cli_keys_row(row):
            return PointerKind.KEYS
        if row.source == Source.IAM_USER:
            return PointerKind.OTHER_KEYS
        return PointerKind.SIGN_IN

    @property
    def pointer_users(self):
        """The other profiles whose ``credential_daemon`` is the one this
        profile names."""
        return self.names.users(self.pointer.name)

    @property
    def other_source(self):
        """The setting that gives the profile its credentials some other
        way than access keys in the files, such as ``role_arn``, or
        None."""
        merged = self.merged
        for key in OTHER_SOURCE_KEYS:
            if key in merged:
                return key
        if _other_sso_source(merged):
            return next(key for key in _SSO_KEYS if key in merged)
        return None

    @property
    def signs_in_with_sso(self):
        """Whether the profile gets its credentials from SSO: an SSO
        profile with an account or a role."""
        # The SSO settings themselves, not other_source's first hit: with
        # credential_process next to them, credential_daemon still signs
        # the profile in through SSO.
        return _other_sso_source(self.merged)

    @property
    def used_pair(self):
        """The ``KeysAt`` botocore gets the profile's access keys from, or
        None: the credentials file's section when it has a key ID, else the
        config file's. With the token in that section, if any."""
        # A key ID without its secret fails in botocore (a partial
        # credentials error) rather than falling through, so it's no pair.
        at = self._key_id_section()
        if at is not None and SECRET_ACCESS_KEY_KEY in at.values:
            return at
        return None

    @property
    def key_section(self):
        """The profile's ``KeySection``: the key ID and token in the
        section botocore reads its keys from, the credentials file's when
        it has a key ID, else the config file's."""
        # Only that section's token counts. For example, with the pair in
        # ~/.aws/credentials [dev], aws_session_token = stale in
        # [profile dev] isn't read, so the keys are long-term.
        at = self._key_id_section()
        return KeySection.of(at.values if at is not None else {})

    def _key_id_section(self):
        # As botocore's providers read them: the shared credentials file
        # first, and only when it has no aws_access_key_id the config
        # file.
        return next(
            (at for at in self._pieces() if ACCESS_KEY_ID_KEY in at.values),
            None,
        )

    @property
    def unused_pieces(self):
        """Each ``KeysAt`` with pieces of keys that botocore doesn't use
        for the profile, such as a second pair in the config file, or a
        lone secret."""
        seen = [self.used_pair] if self.used_pair is not None else []
        unused = []
        for at in self._pieces():
            if not any(self._same_section(at, other) for other in seen):
                unused.append(at)
            seen.append(at)
        return tuple(unused)

    def _same_section(self, a, b):
        # One section of one file, read as both files' sections. For
        # example, with AWS_CONFIG_FILE and AWS_SHARED_CREDENTIALS_FILE
        # both ~/.aws/credentials, its [default] is the profile's section
        # in each, and the pair removed from it isn't left anywhere else.
        if a.section != b.section:
            return False
        if a.file == b.file:
            return True
        paths = [self.paths.get(at.file) for at in (a, b)]
        if None in paths:
            return False
        try:
            # Also a hard link, or another case on a filesystem that
            # ignores case, such as ~/.aws/Credentials on macOS.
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
    # An SSO profile with an account or a role gets its credentials from
    # SSO. One with neither is skipped, so its keys in the files are used.
    return any(
        key in config for key in _SSO_KEYS
    ) and not is_sso_profile_without_role(config)


@dataclass(frozen=True)
class KeySection:
    """The access key ID and session token a profile has before a
    command writes, from the one section botocore reads them from
    (``KeyFacts.key_section``); None for one it doesn't have."""

    key_id: object = None
    token: object = None

    @classmethod
    def of(cls, config):
        """The ``KeySection`` in one section's values, ``config``."""
        # The token under either name, as botocore reads it: for example,
        # aws_security_token = ... next to a long-term pair makes the
        # profile's keys temporary, so a new secret alone stays in the
        # files with the temporary-keys note.
        token = next(
            (config[name] for name in TOKEN_READ_ORDER if name in config),
            None,
        )
        return cls(config.get(ACCESS_KEY_ID_KEY), token)


def key_section(session, profile_name):
    """The ``KeySection`` for ``profile_name`` (None is the default
    profile), from the section botocore reads its keys from."""
    return read(session, profile_name).key_section


def read(session, profile_name, names=None):
    """The ``KeyFacts`` for ``profile_name`` (None is the default
    profile), with ``names`` (``CredentialNames``) for the facts that read
    the credential daemon."""
    profile_name = profile_or_default(profile_name)
    files = {
        variable: session.get_config_variable(variable)
        for variable in (CREDENTIALS_FILE, CONFIG_FILE)
    }
    paths = {variable: _path(shown) for variable, shown in files.items()}
    if profile_name not in session.available_profiles:
        # In neither file: nothing to read.
        return KeyFacts(
            profile_name,
            files=files,
            paths=paths,
            names=names,
        )
    return replace(_from_files(profile_name, files, paths), names=names)


def reread(facts):
    """``facts`` read again from the same files, as they are now: for a
    check after a command's own write, before it removes anything."""
    # Only what the checks compare is needed, so the writer's view of the
    # sections isn't read again.
    return _from_files(
        facts.profile, facts.files, facts.paths, check_writer=False
    )


def _from_files(profile_name, files, paths, check_writer=True):
    # Read from the settings as written: raw_config_parse expands them
    # itself, so the expanded paths would be expanded twice.
    config = _sections(files[CONFIG_FILE])
    credentials = _sections(files[CREDENTIALS_FILE])
    headers = config_sections(config, SectionKind.PROFILE, profile_name)
    loaded = build_profile_map(config)
    profiles = loaded['profiles']
    config_section = headers[0] if len(headers) == 1 else None
    facts = KeyFacts(
        profile_name,
        config=profiles.get(profile_name),
        credentials=credentials.get(profile_name),
        config_headers=len(headers),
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
    # The file whose section has the pair a store would remove (the used
    # pair, as deletion.plan removes it), if the writer would leave one of
    # its names or part of a value: a header it doesn't edit, a name not
    # in lowercase, a name on an indented line, or a value that goes on to
    # an indented line. The storage question then doesn't say they'll be
    # removed (deletion.removed_section).
    pair = facts.used_pair
    if pair is None:
        return frozenset()
    try:
        ConfigFileWriter().remove_options(
            pair.names,
            pair.section,
            facts.paths[pair.file],
            remove_empty_section=True,
            check_only=True,
        )
    except (OptionsNotRemovedError, OSError, UnicodeDecodeError):
        # Not removable as written, or not readable now: the removal says
        # why when it runs.
        return frozenset({pair.file})
    return frozenset()


def _source_users(profile_name, profiles, credentials):
    # Other profiles that reach this one's keys through source_profile,
    # from both files merged as the session merges them. For example,
    #   [profile admin]
    #   role_arn = arn:aws:iam::111122223333:role/Admin
    #   source_profile = dev
    # assumes its role with dev's keys. Only a profile botocore assumes a
    # role for with them counts (_assumes_a_role), so the storage question
    # doesn't name one that doesn't use the keys.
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
    # As AssumeRoleProvider decides: role_arn, and no web identity or
    # credential_daemon setting of its own, unless it's an SSO profile
    # without a role. For example, botocore ignores source_profile without
    # role_arn, and a profile with credential_daemon next to role_arn is
    # an error. credential_source next to source_profile is an error too.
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
    # The path as raw_config_parse reads it, for the writer, which doesn't
    # expand it: environment variables, then ~. For example,
    # AWS_SHARED_CREDENTIALS_FILE=$HOME/creds. The other order would
    # differ for a variable that holds ~, such as X='~' and $X/creds.
    return os.path.expanduser(os.path.expandvars(variable_value))


def _sections(path):
    # The file the session reads, parsed as the session parses it: the
    # setting as written, which raw_config_parse expands ($X, then ~) as
    # the session does, and an indented block under a key as a dict, not
    # a value.
    try:
        return raw_config_parse(path)
    except ConfigNotFound:
        return {}
