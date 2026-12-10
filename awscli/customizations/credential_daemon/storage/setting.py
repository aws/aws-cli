# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Reads the credential_storage setting: ``AWS_CREDENTIAL_STORAGE`` and
``credential_storage`` in the section that holds the answer. The only
reader of either."""

import os
from dataclasses import dataclass

from botocore.configloader import raw_config_parse
from botocore.exceptions import ConfigNotFound, ConfigParseError

from awscli.customizations.credential_daemon.storage.lines import (
    section_where,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
    SectionKind,
    Storage,
    parse_storage,
)

# Where full_config keeps each kind of section: profiles from both files,
# sso-sessions from the config file.
_SECTIONS_BY_KIND = {
    SectionKind.PROFILE: 'profiles',
    SectionKind.SSO_SESSION: 'sso_sessions',
}


def env_raw(environ=None):
    """``AWS_CREDENTIAL_STORAGE`` as set in ``environ`` (default
    ``os.environ``), or None when it's unset, empty or blank."""
    if environ is None:
        environ = os.environ
    value = environ.get(CREDENTIAL_STORAGE_ENV_VAR)
    # An empty or blank variable is unset.
    if not value or not value.strip():
        return None
    return value


def raw_setting(session, section, environ=None):
    """``(env_raw, saved_raw, where)`` for ``section``: the variable
    (``env_raw``); ``credential_storage`` in the section, as read from both
    files for a profile and from the config file for an sso-session, or
    None if it isn't there; and the section as error messages name it,
    such as ``profile "dev"``."""
    sections = session.full_config.get(_SECTIONS_BY_KIND[section.kind], {})
    config = sections.get(section.name, {})
    where = section_where(section)
    return env_raw(environ), config.get(CREDENTIAL_STORAGE), where


@dataclass(frozen=True)
class FilesStorageOverride:
    """credential_storage = daemon set where ``aws configure set`` doesn't
    write: ``AWS_CREDENTIAL_STORAGE`` (``credentials_file`` None), or the
    profile's section of ``credentials_file``, the path as written."""

    credentials_file: str = None


def files_storage_override(credentials_file, profile_name, environ=None):
    """The ``FilesStorageOverride`` for ``profile_name``, whose shared
    credentials file is ``credentials_file`` (as written), with
    ``AWS_CREDENTIAL_STORAGE`` read from ``environ`` (default
    ``os.environ``); or None when ``aws configure set credential_storage
    file`` would make its next keys go to files."""
    raw = env_raw(environ)
    if raw is not None:
        # The variable wins over both files. daemon is the override;
        # file sends the keys to files whatever the files say, and an
        # invalid value refuses aws configure with its own message.
        if parse_storage(raw, CREDENTIAL_STORAGE_ENV_VAR) is Storage.DAEMON:
            return FilesStorageOverride()
        return None
    try:
        section = raw_config_parse(
            credentials_file, parse_subsections=False
        ).get(profile_name, {})
    except (ConfigNotFound, ConfigParseError, UnicodeDecodeError):
        # Nothing the advice can name: the file's own error shows at the
        # next command that reads it.
        return None
    if CREDENTIAL_STORAGE not in section:
        return None
    value = section[CREDENTIAL_STORAGE]
    if isinstance(value, str) and (
        parse_storage(value, CREDENTIAL_STORAGE) is Storage.FILE
    ):
        return None
    # Anything but file there wins over ~/.aws/config too. For example,
    # credential_storage = dameon in ~/.aws/credentials [dev] makes aws
    # configure refuse the profile whatever the config file says, so the
    # advice names that section as for daemon.
    return FilesStorageOverride(credentials_file)
