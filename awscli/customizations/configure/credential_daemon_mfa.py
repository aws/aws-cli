# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon's part of ``aws configure mfa-login``."""

import datetime
import logging
import os
import sys

from botocore.credential_daemon.text import strip_control_characters
from botocore.credentials import EnvProvider
from botocore.exceptions import (
    CredentialDaemonCredentialNotFoundError,
    CredentialDaemonError,
    InvalidConfigError,
    ProfileNotFound,
)
from dateutil.parser import parse

from awscli.customizations.credential_daemon.advice import (
    sign_in_advice,
)
from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    USE_FILES_HERE_HINT,
    daemon_down_is_configuration_error,
    profile_subject,
    required_progress_text,
    unavailable_here_error,
)
from awscli.customizations.credential_daemon.model import (
    Source,
    find_credential_row,
)
from awscli.customizations.credential_daemon.names import is_cli_keys_row
from awscli.customizations.credential_daemon.storage.lines import (
    command_arg,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    profile_or_default,
    read_target,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
    CredentialLocation,
    parse_storage,
)
from awscli.customizations.credential_daemon.storage.view import ProfileView
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.errorformat import write_error

LOG = logging.getLogger(__name__)

MFA_REQUIRED = 'mfa_required'
AUTH_TIMEOUT = 'AUTH_TIMEOUT'


class CredentialDaemonMFALogin(CredentialDaemonCommandSupport):
    """Starts MFA sessions in the credential daemon."""

    def start(
        self,
        serial_number,
        update_profile_given,
        duration_given,
        get_mfa_token,
    ):
        """Return the exit code, or None to leave the profile to the files flow."""
        profile = profile_or_default(self._session.profile)
        name = self._credential_name(profile)
        if self._env_keys_win() or name is None:
            return None
        # The daemon fixes the session's place and length, so neither can be
        # honored; refuse rather than ignore.
        for option, given in (
            ('--update-profile', update_profile_given),
            ('--duration-seconds', duration_given),
        ):
            if given:
                raise ParamValidationError(
                    _option_refused_message(option, profile)
                )
        self.require_daemon(
            unavailable=lambda: unavailable_here_error(
                profile_subject(profile), USE_FILES_HERE_HINT
            )
        )
        with daemon_down_is_configuration_error(other_errors=True):
            rows = self.client().list_credentials()
        row = find_credential_row(rows, name)
        if row is None:
            raise ConfigurationError(_not_found_message(profile, name))
        if row.source != Source.IAM_USER:
            raise ConfigurationError(_not_keys_message(profile, row, name))
        answer = _CodeAnswer(profile, serial_number, get_mfa_token)
        try:
            with daemon_down_is_configuration_error():
                self.client().login(name, on_progress=answer)
        except _NoCode:
            return 1
        except _OtherSignIn as e:
            raise ConfigurationError(
                _not_keys_message(profile, row, name)
            ) from e
        except CredentialDaemonCredentialNotFoundError as e:
            # Removed since the listing.
            raise ConfigurationError(_not_found_message(profile, name)) from e
        except CredentialDaemonError as e:
            if e.code is None or e.code == AUTH_TIMEOUT:
                # Nothing started: connection lost, bad reply, or late code.
                raise ConfigurationError(str(e)) from e
            # The daemon's own error, such as STS refusing the code.
            write_error(sys.stderr, str(e))
            return 1
        if not answer.asked:
            # Keys stored without an MFA device: the login returned with no
            # code asked.
            raise ConfigurationError(_no_device_message(profile, row, name))
        self._report_session(profile, name)
        return 0

    def refuse_shadowed_target(self, target):
        """Raise ``ConfigurationError`` if the files flow's keys wouldn't be used."""
        if target not in self._session.available_profiles:
            return
        try:
            wins = (
                ProfileView.of(self._session).daemon_name_in_use(target)
                is not None
            )
        except InvalidConfigError as e:
            # The provider refuses this profile, so keys written there
            # wouldn't be used either.
            raise ConfigurationError(str(e)) from e
        if wins:
            raise ConfigurationError(
                _target_wins_message(target, self._credentials_file())
            )
        if self._saves_daemon(target):
            # The keys would work, but as plaintext on a profile kept out of
            # files.
            raise ConfigurationError(
                _target_saves_daemon_message(target, self._credentials_file())
            )

    def _credentials_file(self):
        return strip_control_characters(
            self._session.get_config_variable('credentials_file')
        )

    def _saves_daemon(self, target):
        """Whether ``target`` saves credential_storage = daemon, and
        AWS_CREDENTIAL_STORAGE doesn't say file."""
        facts = read_target(self._session, target)
        if facts.sso_without_role_key is not None:
            # The daemon is never used for an SSO profile with no role.
            return False
        if facts.saved_raw is None:
            return False
        saved = parse_storage(facts.saved_raw, CREDENTIAL_STORAGE)
        if saved is not CredentialLocation.DAEMON:
            return False
        # Only AWS_CREDENTIAL_STORAGE=file lets the keys in.
        if facts.env_raw is None:
            return True
        return parse_storage(
            facts.env_raw, CREDENTIAL_STORAGE_ENV_VAR
        ) is not (CredentialLocation.FILE)

    def _env_keys_win(self):
        """Whether the provider uses AWS_ACCESS_KEY_ID before the profile."""
        if self._session.instance_variables().get('profile') is not None:
            return False
        return bool(os.environ.get(EnvProvider.ACCESS_KEY))

    def _credential_name(self, profile):
        """The credential the provider would use for ``profile``, or None."""
        try:
            config = self._session.get_scoped_config()
        except ProfileNotFound:
            return None
        # An SSO profile's check also reads the sso-sessions it names.
        loaded_config = {
            'profiles': {profile: config},
            'sso_sessions': self._session.full_config.get('sso_sessions', {}),
        }
        return ProfileView(loaded_config).daemon_name_in_use(profile)

    def _report_session(self, profile, name):
        """Say the MFA session started, with its expiry when known."""
        shown = strip_control_characters(profile)
        message = (
            f"MFA session started for profile '{shown}' in the "
            f'{CREDENTIAL_DAEMON}.'
        )
        expires_at = self._session_expiry(name)
        if expires_at is not None:
            message += f' It expires at {expires_at}.'
        sys.stdout.write(f'{message}\n')

    def _session_expiry(self, name):
        try:
            result = self.client().get_credentials(name)
        except CredentialDaemonError as e:
            LOG.debug('No expiry for the new MFA session: %s', e)
            return None
        if not isinstance(result, dict):
            return None
        return _format_expiry(result.get('expires_at'))


class _CodeAnswer:
    """Answers the ``mfa_required`` step with the typed code."""

    def __init__(self, profile, wanted_serial, get_mfa_token):
        self._profile = profile
        self._wanted_serial = wanted_serial
        self._get_mfa_token = get_mfa_token
        self.asked = False

    def __call__(self, progress):
        step = progress.get('type')
        if step != MFA_REQUIRED:
            # Raising closes the connection, which cancels the sign-in.
            raise _OtherSignIn(step)
        self.asked = True
        serial = required_progress_text(
            progress,
            'serial',
            'The credential daemon asked for an MFA code without naming '
            'the MFA device.',
        )
        wanted = self._wanted_serial
        if wanted is not None and wanted != progress.get('serial'):
            raise ParamValidationError(
                _serial_mismatch_message(self._profile, serial)
            )
        code = self._get_mfa_token()
        if not code:
            raise _NoCode()
        return {'selection': code}


class _NoCode(Exception):
    """No MFA code was typed. ``get_mfa_token`` already said so."""


class _OtherSignIn(Exception):
    """The daemon started a sign-in that isn't an MFA session."""

    def __init__(self, step):
        super().__init__(strip_control_characters(str(step)))
        self.step = step


def _option_refused_message(option, profile):
    shown = strip_control_characters(profile)
    return (
        f"{option} doesn't apply to profile '{shown}': its MFA session "
        f'stays in the {CREDENTIAL_DAEMON}, which sets where it goes and '
        'how long it lasts.'
    )


def _not_found_message(profile, name):
    shown = strip_control_characters(profile)
    return (
        f'The {CREDENTIAL_DAEMON} has no credential named '
        f"'{strip_control_characters(name)}' for profile '{shown}'. To "
        'store its keys there with an MFA device, run aws configure set '
        'mfa_serial DEVICE-ARN --profile '
        f'{command_arg(profile)}, then aws configure --profile '
        f'{command_arg(profile)} to enter its keys.'
    )


def _not_keys_message(profile, row, name):
    advice = sign_in_advice(profile, row, name)
    return (
        'mfa-login starts MFA sessions only for access keys in the '
        f'{CREDENTIAL_DAEMON}. {advice}'
    )


def _no_device_message(profile, row, name):
    shown = strip_control_characters(profile)
    start = (
        f"The access keys for profile '{shown}' were stored without an MFA "
        "device, so there's no MFA session to start."
    )
    if not is_cli_keys_row(row):
        # aws configure refuses to replace keys another tool stored.
        return (
            f'{start} To use MFA, store them again with an MFA device using '
            'the tool that stored credential '
            f"'{strip_control_characters(name)}', or run aws configure set "
            'mfa_serial DEVICE-ARN --profile NEW-NAME, then aws configure '
            '--profile NEW-NAME to store them in a new profile.'
        )
    return (
        f'{start} To use MFA, run aws configure set mfa_serial DEVICE-ARN '
        f'--profile {command_arg(profile)}, then aws configure --profile '
        f'{command_arg(profile)} to enter its keys again.'
    )


def _serial_mismatch_message(profile, serial):
    shown = strip_control_characters(profile)
    return (
        "--serial-number doesn't match the MFA device stored with the keys "
        f"for profile '{shown}' ({serial}). Leave it out to use that device."
    )


def _target_wins_message(target, credentials_file):
    shown = strip_control_characters(target)
    return (
        f"Profile '{shown}' uses the {CREDENTIAL_DAEMON} "
        f'(credential_daemon), so keys written to {credentials_file} '
        "wouldn't be used."
    )


def _target_saves_daemon_message(target, credentials_file):
    shown = strip_control_characters(target)
    return (
        f"Profile '{shown}' is set to keep its credentials in the "
        f'{CREDENTIAL_DAEMON} (credential_storage = daemon), so mfa-login '
        f"won't write keys to {credentials_file} for it."
    )


def _format_expiry(expires_at):
    """``expires_at`` as ``2026-11-27 06:00:00 UTC``, or None if unreadable."""
    if not isinstance(expires_at, str) or not expires_at:
        return None
    try:
        when = parse(expires_at)
    except (ValueError, OverflowError):
        return None
    # No zone means UTC.
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    try:
        return when.astimezone(datetime.timezone.utc).strftime(
            '%Y-%m-%d %H:%M:%S UTC'
        )
    except (ValueError, OverflowError):
        # Past the last date Python has.
        return None
