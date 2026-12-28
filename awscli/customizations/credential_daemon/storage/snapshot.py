# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The config and credentials files, read the way botocore reads them."""

from botocore.configloader import build_profile_map, raw_config_parse
from botocore.exceptions import ConfigNotFound

from awscli.customizations.credential_daemon.storage.values import (
    ConfigSectionKind,
)

CONFIG_FILE = 'config_file'
CREDENTIALS_FILE = 'credentials_file'


class ConfigSnapshot:
    """Both files, each parsed on first use and kept; ``files`` holds each
    path as the setting is written, which ``raw_config_parse`` expands."""

    def __init__(self, files):
        self.files = dict(files)
        self._sections = {}

    def _read(self, variable):
        if variable not in self._sections:
            self._sections[variable] = _file_sections(self.files.get(variable))
        return self._sections[variable]

    @property
    def config(self):
        """The config file's sections, with headers as written (such as
        ``profile dev``)."""
        return self._read(CONFIG_FILE)

    @property
    def credentials(self):
        """The credentials file's sections."""
        return self._read(CREDENTIALS_FILE)

    @property
    def config_profiles(self):
        """The config file alone, mapped as botocore maps it: ``profiles``
        and ``sso_sessions`` by name."""
        return build_profile_map(self.config)

    @property
    def loaded(self):
        """Both files merged as ``Session.full_config`` merges them: the
        credentials file's keys over the config file's profile."""
        loaded = build_profile_map(self.config)
        profiles = loaded['profiles']
        for name, values in self.credentials.items():
            profiles.setdefault(name, {}).update(values)
        return loaded

    def locate(self, kind, name):
        """The config file's headers botocore reads as ``name``'s section
        of ``kind``, in file order; botocore reads the last."""
        key = (
            'sso_sessions'
            if kind is ConfigSectionKind.SSO_SESSION
            else 'profiles'
        )
        return [
            section
            for section in self.config
            if name in build_profile_map({section: {}})[key]
        ]


def _file_sections(path):
    try:
        return raw_config_parse(path)
    except ConfigNotFound:
        return {}
