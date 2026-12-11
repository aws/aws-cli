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

from awscli.customizations.configure.credential_daemon_keys import (
    refuse_invalid_storage,
)
from awscli.customizations.credential_daemon.advice import (
    sign_in_advice,
)
from awscli.customizations.credential_daemon.client import (
    daemon_down_is_configuration_error,
    required_progress_text,
)
from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    USE_FILES_HERE_HINT,
    profile_subject,
    unavailable_here_error,
)
from awscli.customizations.credential_daemon.model import (
    Source,
    find_credential_row,
)
from awscli.customizations.credential_daemon.names import is_cli_keys_row
from awscli.customizations.credential_daemon.storage.ask import (
    raise_if_refused,
)
from awscli.customizations.credential_daemon.storage.decide import decide
from awscli.customizations.credential_daemon.storage.lines import (
    command_arg,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    credential_daemon_name_in_use,
    credential_daemon_wins,
    new_profile_target,
    profile_or_default,
)
from awscli.customizations.credential_daemon.storage.values import (
    Storage,
)
from awscli.customizations.exceptions import (
    ConfigurationError,
    ParamValidationError,
)
from awscli.errorformat import write_error

LOG = logging.getLogger(__name__)

# The progress step the credential daemon sends to ask for an MFA code.
MFA_REQUIRED = 'mfa_required'
# The credential daemon's code for a login the customer didn't finish in
# time, such as a code typed after it stopped waiting.
AUTH_TIMEOUT = 'AUTH_TIMEOUT'


class CredentialDaemonMFALogin(CredentialDaemonCommandSupport):
    """Starts MFA sessions in the credential daemon, and keeps the files
    flow from writing temporary keys where they wouldn't be used."""

    def start(
        self,
        serial_number,
        update_profile_given,
        duration_given,
        get_mfa_token,
    ):
        """Start the MFA session for the command's profile in the
        credential daemon, and return the exit code. Return None when the
        profile doesn't use the credential daemon, or the env keys come
        first, for the files flow.

        ``serial_number`` is --serial-number, or None. ``get_mfa_token()``
        prompts for the code and returns None when none was typed. A
        refusal raises ``ParamValidationError`` for an option that doesn't
        apply, or ``ConfigurationError`` for the profile's or the
        credential daemon's state.
        """
        profile = profile_or_default(self._session.profile)
        name = self._credential_name(profile)
        if self._env_keys_win() or name is None:
            return None
        # --update-profile and --duration-seconds are refused, not
        # ignored. For example, with credential_daemon = keys.dev in
        # [profile dev], 'aws configure mfa-login --profile dev
        # --duration-seconds 3600' fails with no prompt. The credential
        # daemon serves the MFA session itself, for this profile, for the
        # length fixed when the keys were stored, so neither option can be
        # honored; ignoring one would leave a script believing it was.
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
            # For example, credential_daemon = login.dev, an aws login
            # session: the credential daemon's login would start that
            # sign-in, which this command doesn't show. The advice names
            # the command for the source the row says.
            raise ConfigurationError(_not_keys_message(profile, row, name))
        answer = _CodeAnswer(profile, serial_number, get_mfa_token)
        try:
            with daemon_down_is_configuration_error():
                self.client().login(name, on_progress=answer)
        except _NoCode:
            return 1
        except _OtherSignIn as e:
            # The row says access keys, so the advice is the one for keys,
            # whatever sign-in the credential daemon started.
            raise ConfigurationError(
                _not_keys_message(profile, row, name)
            ) from e
        except CredentialDaemonCredentialNotFoundError as e:
            # Removed since the listing.
            raise ConfigurationError(_not_found_message(profile, name)) from e
        except CredentialDaemonError as e:
            if e.code is None or e.code == AUTH_TIMEOUT:
                # Nothing started: the connection was lost, the reply
                # couldn't be read, or the code came too late.
                raise ConfigurationError(str(e)) from e
            # The credential daemon's own error, such as STS refusing the
            # code. As in the files flow, a failed GetSessionToken exits 1.
            write_error(sys.stderr, str(e))
            return 1
        if not answer.asked:
            # The keys were stored without an MFA device, so the credential
            # daemon returned at once with no STS call. For example, keys
            # stored by 'aws configure --profile dev' before mfa_serial was
            # set: setting mfa_serial now changes only the config, since the
            # device is fixed when the keys are stored.
            raise ConfigurationError(_no_device_message(profile, row, name))
        self._report_session(profile, name)
        return 0

    def refuse_shadowed_target(self, target):
        """Refuse to write the files flow's temporary keys to profile
        ``target`` when the profile uses the credential daemon. Raises
        ``ConfigurationError``; returns None to let the write go on."""
        # A profile that's in neither file can't name the credential daemon
        # or save credential_storage, so it's created as before. For
        # example, the prompted default '123456789012-dev' on a first run.
        # An invalid AWS_CREDENTIAL_STORAGE still refuses it, as aws
        # configure refuses keys typed for a new profile; nothing else is
        # read for it.
        if target not in self._session.available_profiles:
            raise_if_refused(decide(new_profile_target(target)))
            return
        try:
            wins = credential_daemon_wins(self._session, target)
        except InvalidConfigError as e:
            # A credential_daemon the credential provider refuses. For
            # example, [profile ci] with credential_daemon = keys.ci and
            # role_arn: every credential lookup for ci fails with this
            # error, so keys written there wouldn't be used either. It's
            # refused as the other targets that use the credential daemon
            # are.
            raise ConfigurationError(str(e)) from e
        if wins:
            # For example, with credential_daemon = keys.ci in [profile
            # ci], 'aws configure mfa-login --update-profile ci' fails
            # before any prompt and before the STS call: the credential
            # provider uses the credential daemon for ci, so temporary keys
            # in ~/.aws/credentials would never be used.
            raise ConfigurationError(
                _target_wins_message(target, self._credentials_file())
            )
        # An invalid AWS_CREDENTIAL_STORAGE or credential_storage, as aws
        # configure set refuses it (refuse_invalid_storage).
        decision = refuse_invalid_storage(self._session, target)
        if self._saves_daemon(decision):
            # For example, with credential_storage = daemon in [profile ci]
            # and no credential_daemon, the keys would work, but they'd be
            # plaintext on a profile the customer chose to keep out of
            # files.
            raise ConfigurationError(
                _target_saves_daemon_message(target, self._credentials_file())
            )

    def _credentials_file(self):
        # As the customer set it, so ~ shows as written.
        return strip_control_characters(
            self._session.get_config_variable('credentials_file')
        )

    def _saves_daemon(self, decision):
        """Whether ``decision``'s profile saves credential_storage =
        daemon, and AWS_CREDENTIAL_STORAGE doesn't say file."""
        if decision.target.sso_without_role_key is not None:
            # The credential daemon is never used for an SSO profile with
            # no account and no role, whatever it saves.
            return False
        if not decision.saved.says(Storage.DAEMON):
            return False
        # Only AWS_CREDENTIAL_STORAGE=file lets the keys in: that shell
        # keeps its credentials in files. For example, with
        # credential_storage = daemon in [profile ci],
        # 'AWS_CREDENTIAL_STORAGE=file aws configure mfa-login
        # --update-profile ci' writes the keys. Unset or daemon still
        # refuses. A valid variable alone, with nothing saved, refuses
        # nothing: it would refuse every files mfa-login in that shell.
        return not decision.env.says(Storage.FILE)

    def _env_keys_win(self):
        """Whether the credential provider uses AWS_ACCESS_KEY_ID before
        the profile, as it does unless --profile is given."""
        # For example, with AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY set
        # and credential_daemon = keys.dev in [default], 'aws configure
        # mfa-login' signs the STS call with the env keys, as before: an
        # MFA session in the credential daemon wouldn't be used in that
        # shell. AWS_PROFILE alone doesn't skip the env keys. The provider
        # checks only that AWS_ACCESS_KEY_ID isn't empty; the files flow's
        # lookup reports a missing AWS_SECRET_ACCESS_KEY.
        if self._session.instance_variables().get('profile') is not None:
            return False
        return bool(os.environ.get(EnvProvider.ACCESS_KEY))

    def _credential_name(self, profile):
        """The credential the credential provider would use for
        ``profile``, from its merged config, or None for the files flow."""
        try:
            config = self._session.get_scoped_config()
        except ProfileNotFound:
            # The files flow reports it, as it does today.
            return None
        # The scoped config is the profile's section as the provider reads
        # it; the reader also needs the sso-sessions, since an SSO
        # profile's check reads the one it names.
        loaded_config = {
            'profiles': {profile: config},
            'sso_sessions': self._session.full_config.get('sso_sessions', {}),
        }
        return credential_daemon_name_in_use(profile, loaded_config)

    def _report_session(self, profile, name):
        """Say that the MFA session started, and until when. The login's
        result has no expiry, so one credential/get asks for it; if that
        fails, the line has no expiry."""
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
    """Answers the credential daemon's ``mfa_required`` step with the code
    the customer types. ``asked`` says whether it was asked."""

    def __init__(self, profile, wanted_serial, get_mfa_token):
        self._profile = profile
        self._wanted_serial = wanted_serial
        self._get_mfa_token = get_mfa_token
        self.asked = False

    def __call__(self, progress):
        step = progress.get('type')
        if step != MFA_REQUIRED:
            # Another kind of sign-in. Raising closes the connection, which
            # cancels it, so the command doesn't wait on a step nobody sees.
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
            # The device is the one stored with the keys. For example,
            # keys stored with arn:aws:iam::111122223333:mfa/dev and
            # '--serial-number arn:aws:iam::111122223333:mfa/old' fail
            # before the code prompt, rather than sending a code for one
            # device to the other.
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
    """The credential daemon started a sign-in that isn't an MFA
    session."""

    def __init__(self, step):
        # The daemon's text, shown with --debug, without control
        # characters.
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
    # aws configure --profile dev stores the keys under the name the
    # profile has, and the device is fixed when they're stored, so it's
    # set first. For example, after keys.dev was removed from the
    # credential daemon by another tool.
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
    # The device is fixed when the keys are stored, so it's set first, then
    # aws configure replaces the keys with it.
    shown = strip_control_characters(profile)
    start = (
        f"The access keys for profile '{shown}' were stored without an MFA "
        "device, so there's no MFA session to start."
    )
    if not is_cli_keys_row(row):
        # aws configure refuses to replace keys another tool stored, so the
        # advice can't send the customer there. For example, keys.dev with
        # no created-by=aws-cli tag. A new profile gets the device from its
        # own mfa_serial, so that's set first.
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
    """``expires_at`` as the files flow shows an expiry, such as
    ``2026-11-27 06:00:00 UTC``, or None if it's missing or unreadable."""
    if not isinstance(expires_at, str) or not expires_at:
        return None
    try:
        when = parse(expires_at)
    except (ValueError, OverflowError):
        return None
    # No zone means UTC, as the credential daemon's times are.
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    try:
        return when.astimezone(datetime.timezone.utc).strftime(
            '%Y-%m-%d %H:%M:%S UTC'
        )
    except (ValueError, OverflowError):
        # Such as 9999-12-31T23:59:59-05:00, past the last date Python has.
        return None
