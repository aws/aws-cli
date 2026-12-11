# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The config and credentials files as they are on disk, read the way
botocore reads them."""

from functools import cached_property

from botocore.configloader import build_profile_map, raw_config_parse
from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY
from botocore.exceptions import ConfigNotFound

from awscli.customizations.configure import (
    get_section_header,
    profile_to_section,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    credential_daemon_name,
)
from awscli.customizations.credential_daemon.storage.values import (
    SectionKind,
)

CONFIG_FILE = 'config_file'
CREDENTIALS_FILE = 'credentials_file'


class ConfigSnapshot:
    """Both files, each parsed on first use and then kept.

    ``files`` has each file (``CONFIG_FILE``, ``CREDENTIALS_FILE``) as the
    setting is written, which ``raw_config_parse`` expands ($X, then ~) as
    the session does. Take a new snapshot after a write to see it.
    """

    def __init__(self, files, loaded=None):
        self.files = dict(files)
        # The merged view already read, such as Session.full_config, or
        # None to read it from the files.
        self._given_loaded = loaded

    @classmethod
    def load(cls, session):
        """The files ``session`` reads, as they are now."""
        return cls(
            {
                variable: session.get_config_variable(variable)
                for variable in (CONFIG_FILE, CREDENTIALS_FILE)
            }
        )

    @classmethod
    def from_session(cls, session):
        """The files ``session`` reads, as it read them first: its
        ``full_config`` is the merged view. For checks before a command
        writes, which see what the rest of the command sees."""
        return cls(cls.load(session).files, loaded=session.full_config)

    @cached_property
    def config(self):
        """The config file's sections, as written (such as
        ``profile dev``), or {} with no file."""
        return _sections(self.files[CONFIG_FILE])

    @cached_property
    def credentials(self):
        """The credentials file's sections, or {} with no file."""
        return _sections(self.files[CREDENTIALS_FILE])

    @cached_property
    def config_profiles(self):
        """The config file alone, mapped as botocore maps it:
        ``profiles`` and ``sso_sessions`` by name."""
        return build_profile_map(self.config)

    @cached_property
    def loaded(self):
        """Both files merged as ``Session.full_config`` merges them: the
        credentials file's keys over the config file's profile."""
        if self._given_loaded is not None:
            return self._given_loaded
        loaded = build_profile_map(self.config)
        profiles = loaded['profiles']
        for name, values in self.credentials.items():
            profiles.setdefault(name, {}).update(values)
        return loaded

    def locate(self, kind, name):
        """The config file's section headers that botocore reads as
        ``name``'s section of ``kind`` (``SectionKind``), as written and
        in file order, such as ``['profile "my p"']`` for profile 'my p'.
        botocore reads the last."""
        key = 'sso_sessions' if kind is SectionKind.SSO_SESSION else 'profiles'
        return [
            section
            for section in self.config
            if name in build_profile_map({section: {}})[key]
        ]

    def write_header(self, kind, name):
        """The header to write ``name``'s section of ``kind`` under, so
        the writer updates the one botocore reads in place."""
        # For example, [profile "my p"] or [profile default] for a
        # profile, or [sso-session "my s"]: written as aws configure names
        # them, [profile 'my p'] or [default], the writer would add a
        # section, and botocore would read only the new one. With more
        # than one, it's the last, which botocore reads. The writer still
        # matches a decoy such as [profile "dev"] above [profile dev]
        # first, as with aws configure set. A section the file doesn't
        # have yet gets the name aws configure gives it.
        found = self.locate(kind, name)
        if found:
            return found[-1]
        if kind is SectionKind.SSO_SESSION:
            return get_section_header('sso-session', name)
        return profile_to_section(name)

    def resolve_ref(self, profile_name):
        """The ``Pointer`` for ``profile_name``, read as the credential
        provider reads it (``credential_daemon_name``)."""
        return credential_daemon_name(profile_name, self.loaded)

    def users_of(self, name, excluding=()):
        """The profiles that the credential provider sends to credential
        ``name``, sorted, other than those in ``excluding``."""
        return tuple(
            sorted(
                profile
                for profile in self.loaded['profiles']
                if profile not in excluding
                and self.resolve_ref(profile).name == name
            )
        )

    def profiles_naming(self, name, excluding=()):
        """The profiles whose ``credential_daemon`` is ``name`` as
        written, sorted, other than those in ``excluding``, whether or not
        the credential provider reads it."""
        return tuple(
            sorted(
                profile
                for profile, values in self.loaded['profiles'].items()
                if profile not in excluding
                and values.get(CREDENTIAL_DAEMON_KEY) == name
            )
        )


def _sections(path):
    try:
        return raw_config_parse(path)
    except ConfigNotFound:
        return {}
