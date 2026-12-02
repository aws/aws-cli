# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a profile's config files say about its access keys."""

from dataclasses import dataclass, field

from botocore.configloader import build_profile_map, raw_config_parse
from botocore.exceptions import ConfigNotFound

from awscli.customizations.credential_daemon.storage.profiles import (
    credential_daemon_name,
    profile_config,
    profile_or_default,
)

ACCESS_KEY_ID_KEY = 'aws_access_key_id'
SECRET_ACCESS_KEY_KEY = 'aws_secret_access_key'
SESSION_TOKEN_KEY = 'aws_session_token'
MFA_SERIAL_KEY = 'mfa_serial'

# Settings that don't say where a profile's credentials come from: a
# profile with only these (and mfa_serial) in ~/.aws/config has no
# credentials yet. An allowlist, so a setting not listed here, such as
# role_arn, sso_session or an s3 block, means the profile has credentials
# from somewhere else.
NON_CREDENTIAL_KEYS = frozenset(
    {
        'region',
        'output',
        'cli_pager',
        'cli_binary_format',
        'cli_timestamp_format',
        'cli_auto_prompt',
        'cli_follow_urlparam',
        'retry_mode',
        'max_attempts',
        'ca_bundle',
        'parameter_validation',
        'tcp_keepalive',
    }
)


@dataclass(frozen=True)
class KeyFacts:
    """A profile's sections, each file on its own (not merged): ``config``
    from the config file and ``credentials`` from the shared credentials
    file, each None when that file has no section for the profile.
    ``in_session`` is whether the session knows the profile at all, and
    ``config_headers`` how many config file sections name it, such as 2
    for both ``[default]`` and ``[profile default]``; ``config_section`` is
    the header of the one that does, as written (such as ``profile dev``).
    ``sso_sessions`` are the config file's sso-sessions, by name.
    """

    profile: str
    in_session: bool
    config: dict = None
    credentials: dict = None
    config_headers: int = 0
    config_section: str = None
    sso_sessions: dict = field(default_factory=dict)

    @property
    def mfa_serial(self):
        """The config file's ``mfa_serial`` for the profile, as written,
        or None."""
        if self.config is None:
            return None
        return self.config.get(MFA_SERIAL_KEY)

    @property
    def pointer(self):
        """The profile's ``credential_daemon`` (``profiles.Pointer``), from
        both sections merged as the session merges them: the credentials
        file's keys over the config file's."""
        merged = {**(self.config or {}), **(self.credentials or {})}
        # The reader takes the full config, as the session loads it: an
        # SSO profile's check reads the sso-session it names, such as
        # [sso-session acme] for sso_session = acme.
        loaded_config = {
            'profiles': {self.profile: merged},
            'sso_sessions': self.sso_sessions,
        }
        return credential_daemon_name(self.profile, loaded_config)


@dataclass(frozen=True)
class KeySection:
    """The access key ID and session token a profile has before a
    command writes, from either file, as the session reads them; None for
    one it doesn't have."""

    key_id: object = None
    token: object = None

    @classmethod
    def of(cls, config):
        """The ``KeySection`` in a profile's merged ``config``."""
        return cls(
            config.get(ACCESS_KEY_ID_KEY), config.get(SESSION_TOKEN_KEY)
        )


def key_section(session, profile_name):
    """The ``KeySection`` for ``profile_name`` (None is the default
    profile), from the session's merged profiles: no file is read."""
    profile_name = profile_or_default(profile_name)
    return KeySection.of(profile_config(session, profile_name))


def read(session, profile_name):
    """The ``KeyFacts`` for ``profile_name`` (None is the default
    profile)."""
    profile_name = profile_or_default(profile_name)
    if profile_name not in session.available_profiles:
        # In neither file: nothing to read.
        return KeyFacts(profile_name, in_session=False)
    config = _sections(session, 'config_file')
    credentials = _sections(session, 'credentials_file')
    headers = [
        name
        for name in config
        if profile_name in build_profile_map({name: {}})['profiles']
    ]
    loaded = build_profile_map(config)
    return KeyFacts(
        profile_name,
        in_session=True,
        config=loaded['profiles'].get(profile_name),
        credentials=credentials.get(profile_name),
        config_headers=len(headers),
        config_section=headers[0] if len(headers) == 1 else None,
        sso_sessions=loaded['sso_sessions'],
    )


def _sections(session, variable):
    # The file the session reads, parsed as the session parses it: the
    # path with ~ and environment variables expanded, and an indented
    # block under a key as a dict, not a value. For example, with
    # AWS_SHARED_CREDENTIALS_FILE=$HOME/creds, the keys there make the
    # profile one that has keys, as they do for the session.
    try:
        return raw_config_parse(session.get_config_variable(variable))
    except ConfigNotFound:
        return {}
