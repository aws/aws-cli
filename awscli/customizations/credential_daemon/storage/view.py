# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A profile's settings as tools read them from the loaded config."""

from dataclasses import dataclass

from botocore.credential_daemon.config import (
    CREDENTIAL_DAEMON_KEY,
    credential_daemon_value,
    credential_name_in_use,
    is_sso_profile,
)
from botocore.credential_daemon.text import strip_control_characters
from botocore.credentials import load_sso_profile_config
from botocore.exceptions import InvalidConfigError

from awscli.customizations.credential_daemon.storage.values import (
    ConfigSectionKind,
)


@dataclass(frozen=True)
class BrokenCredentialDaemonSetting:
    """A ``credential_daemon`` that tools refuse with a config error."""

    text: object
    message: str


@dataclass(frozen=True)
class CredentialDaemonSetting:
    """A profile's ``credential_daemon``, as read by the provider."""

    present: bool
    name: str = None
    error: BrokenCredentialDaemonSetting = None


class ProfileView:
    """The profiles and sso-sessions of one loaded config, shaped like
    ``Session.full_config``, as tools read them."""

    def __init__(self, loaded_config):
        self._loaded = loaded_config

    @classmethod
    def of(cls, session):
        """The view of the config ``session`` loaded."""
        return cls(session.full_config)

    @property
    def profiles(self):
        """Each profile's settings by name."""
        return self._loaded.get('profiles', {})

    def profile(self, name):
        """``name``'s settings, or {} without the profile."""
        return self.profiles.get(name, {})

    def section_values(self, section):
        """The settings of ``section`` (a ``ConfigSection``), or {}."""
        if section.kind is ConfigSectionKind.SSO_SESSION:
            return self._loaded.get('sso_sessions', {}).get(section.name, {})
        return self.profile(section.name)

    def daemon_value(self, name):
        """``name``'s ``credential_daemon`` as written, or None, for
        cleanup; ``daemon_setting`` says which credential tools use."""
        return credential_daemon_value(name, self.profile(name))

    def daemon_setting(self, name):
        """The ``CredentialDaemonSetting`` for ``name``."""
        config = self.profile(name)
        if CREDENTIAL_DAEMON_KEY not in config:
            return CredentialDaemonSetting(present=False)
        try:
            credential = credential_name_in_use(name, config)
            if credential is not None and is_sso_profile(config):
                # Run after the name, as the provider does.
                _sso_profile_config(name, config, self._loaded)
        except InvalidConfigError as e:
            # Tools refuse the profile, so it names nothing a command can use.
            value = config[CREDENTIAL_DAEMON_KEY]
            text = value if isinstance(value, str) else None
            return CredentialDaemonSetting(
                present=True,
                error=BrokenCredentialDaemonSetting(text, str(e)),
            )
        return CredentialDaemonSetting(present=True, name=credential)

    def daemon_name_in_use(self, name):
        """The credential the provider uses for ``name``, or None; raises
        ``InvalidConfigError`` where the provider refuses the profile."""
        daemon_setting = self.daemon_setting(name)
        if daemon_setting.error is not None:
            raise InvalidConfigError(error_msg=daemon_setting.error.message)
        return daemon_setting.name

    def naming(self, credential, exclude=()):
        """The sorted profiles not in ``exclude`` whose ``credential_daemon``,
        as tools read it, names ``credential``."""
        return sorted(
            other
            for other in self.profiles
            if other not in exclude
            and self.daemon_setting(other).name == credential
        )


def _sso_profile_config(profile_name, config, loaded_config):
    try:
        return load_sso_profile_config(loaded_config, profile_name)
    except TypeError:
        if isinstance(config.get('sso_session'), str):
            raise
        # An indented line after sso_session makes the value a dict.
        shown = strip_control_characters(profile_name)
        raise InvalidConfigError(
            error_msg=(
                f'The sso_session in profile "{shown}" is not a single '
                f'value. Put the name on the same line, with no indented '
                f'lines after it.'
            )
        )
