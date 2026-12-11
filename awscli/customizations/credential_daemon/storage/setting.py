# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Reads the credential_storage setting."""

import os

from awscli.customizations.credential_daemon.storage.lines import (
    section_where,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
    ConfigSectionKind,
)

# Where full_config keeps each kind of section.
_SECTIONS_BY_KIND = {
    ConfigSectionKind.PROFILE: 'profiles',
    ConfigSectionKind.SSO_SESSION: 'sso_sessions',
}


def env_raw(environ=None):
    """``AWS_CREDENTIAL_STORAGE``, or None when it's unset, empty or blank."""
    if environ is None:
        environ = os.environ
    value = environ.get(CREDENTIAL_STORAGE_ENV_VAR)
    if not value or not value.strip():
        return None
    return value


def raw_setting(session, section, environ=None):
    """``(env_raw, saved_raw, where)`` for ``section``."""
    sections = session.full_config.get(_SECTIONS_BY_KIND[section.kind], {})
    config = sections.get(section.name, {})
    where = section_where(section)
    return env_raw(environ), config.get(CREDENTIAL_STORAGE), where
