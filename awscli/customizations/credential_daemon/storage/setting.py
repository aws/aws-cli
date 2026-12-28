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
    parse_setting,
)
from awscli.customizations.credential_daemon.storage.view import ProfileView


def env_raw(environ=None):
    """``AWS_CREDENTIAL_STORAGE``, or None when it's unset, empty or blank."""
    if environ is None:
        environ = os.environ
    value = environ.get(CREDENTIAL_STORAGE_ENV_VAR)
    if not value or not value.strip():
        return None
    return value


def env_setting(environ=None):
    """``AWS_CREDENTIAL_STORAGE`` parsed (``values.parse_setting``)."""
    return parse_setting(env_raw(environ), CREDENTIAL_STORAGE_ENV_VAR)


def raw_setting(session, section, environ=None):
    """``(env_raw, saved_raw, where)`` for ``section``."""
    config = ProfileView.of(session).section_values(section)
    where = section_where(section)
    return env_raw(environ), config.get(CREDENTIAL_STORAGE), where
