# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Reads the credential_storage setting: ``AWS_CREDENTIAL_STORAGE`` and
``credential_storage`` in the section that holds the answer. The only
reader of either.

The CLI also registers ``StorageSettingProvider`` as the session's
``credential_storage`` variable, as it does for its other settings. That
value is the raw setting of the session's profile, not where credentials
go: commands get that from ``decide``."""

import os

from botocore.configprovider import (
    BaseProvider,
    ChainProvider,
    EnvironmentProvider,
)

from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
)


class _NonBlankEnvironmentProvider(EnvironmentProvider):
    def provide(self):
        value = super().provide()
        # An empty or blank variable is unset.
        if not value or not value.strip():
            return None
        return value


class _SectionProvider(BaseProvider):
    # credential_storage in the section from both files, so the
    # credentials file's value wins, like every other profile key. A
    # missing section is None, not ProfileNotFound: aws login --profile new
    # reads it before the profile is written.
    def __init__(self, session, section=None):
        self._session = session
        self._section = section

    def provide(self):
        name = self._section_name()
        config = self._session.full_config.get('profiles', {}).get(name, {})
        return config.get(CREDENTIAL_STORAGE)

    def _section_name(self):
        if self._section is not None:
            return self._section.name
        # As profiles.profile_or_default: no profile is the default one.
        name = self._session.get_config_variable('profile')
        return 'default' if name is None else name


def _env_step(environ):
    if environ is None:
        environ = os.environ
    return _NonBlankEnvironmentProvider(
        name=CREDENTIAL_STORAGE_ENV_VAR, env=environ
    )


class StorageSettingProvider(ChainProvider):
    """credential_storage, read the way the CLI reads its other settings:
    ``AWS_CREDENTIAL_STORAGE`` in ``environ`` (default ``os.environ``)
    first, then ``credential_storage`` in ``section``, or in the session's
    profile when ``section`` is None."""

    def __init__(self, session, section=None, environ=None):
        self._env = _env_step(environ)
        self._saved = _SectionProvider(session, section)
        super().__init__(providers=[self._env, self._saved])

    def env_value(self):
        """The variable, or None when it's unset, empty or blank."""
        return self._env.provide()

    def saved_value(self):
        """``credential_storage`` in the section, or None."""
        return self._saved.provide()


def env_raw(environ=None):
    """``AWS_CREDENTIAL_STORAGE`` as set in ``environ`` (default
    ``os.environ``), or None when it's unset, empty or blank."""
    # A second reader, for the credential provider's error advice, which
    # botocore asks for with no session. For example, on Windows, with
    # credential_daemon in profile dev and AWS_CREDENTIAL_STORAGE=daemon,
    # aws s3 ls --profile dev fails and the advice says to run again with
    # AWS_CREDENTIAL_STORAGE=file. It uses the chain's env step, so both
    # readers apply the same blank rule, and skips the profile step, which
    # the advice never reads.
    return _env_step(environ).provide()


def raw_setting(session, section, environ=None):
    """``(env_raw, saved_raw, where)`` for ``section``: the variable, with
    the same blank rule as ``env_raw``, ``credential_storage`` in the
    section as read from both files, or None if it isn't there, and the
    section as error messages name it, such as ``profile "dev"``."""
    provider = StorageSettingProvider(session, section, environ)
    where = f'profile "{section.name}"'
    return provider.env_value(), provider.saved_value(), where
