# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The CLI's advice on the credential provider's errors: the commands that
sign in again, store keys again, start the credential daemon, or use files
instead.

botocore's ``CredentialDaemonFetcher`` raises errors that name no command.
Before it raises one, it emits ``explain-credential-daemon-error``, and
``explain_error`` returns the error the CLI shows instead.
"""

import logging

from botocore.credential_daemon.text import strip_control_characters
from botocore.credential_daemon.transport import SocketChecks
from botocore.exceptions import (
    CredentialDaemonCredentialNotFoundError,
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
    CredentialDaemonProviderRefusedError,
    CredentialDaemonReauthRequiredError,
    CredentialDaemonUnsupportedPlatformError,
)

from awscli.customizations.credential_daemon.client import (
    CredentialDaemonClient,
)
from awscli.customizations.credential_daemon.messages import (
    USE_FILES_HERE_ENV_HINT,
    USE_FILES_HERE_HINT,
    command_arg,
    start_hint,
    unavailable_here_message,
    with_cli_advice,
)
from awscli.customizations.credential_daemon.model import (
    Source,
    find_credential_row,
)
from awscli.customizations.credential_daemon.names import is_cli_keys_row
from awscli.customizations.credential_daemon.storage.setting import env_raw
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE_ENV_VAR,
    Storage,
    parse_storage,
)

logger = logging.getLogger(__name__)

EXPLAIN_ERROR_EVENT = 'explain-credential-daemon-error'

# The command that signs in again, by the source in a credential/list row.
# Only aws login: in this release aws sso login writes its session to files
# only. For example, 'aws sso login --profile acme' on a profile with
# credential_daemon = sso.acme leaves the daemon credential as it was, and
# the next call fails the same way. SSO rows get sso_advice instead.
_SIGN_IN_COMMANDS = {
    Source.AWS_LOGIN: 'aws login',
}


def register_credential_daemon_advice(event_handlers):
    event_handlers.register(
        EXPLAIN_ERROR_EVENT,
        explain_error,
        unique_id='credential_daemon_advice',
    )


def explain_error(
    error,
    client,
    profile_name,
    credential_name,
    credential_origin='',
    **kwargs,
):
    """The error to raise instead of ``error``, from the credential
    provider's fetch for ``profile_name``, or None to raise it as it is."""
    return _Advice(
        client, profile_name, credential_name, credential_origin
    ).explain(error)


class _Advice:
    def __init__(
        self, client, profile_name, credential_name, credential_origin=''
    ):
        self._client = client
        self._profile_name = profile_name
        self._credential_name = credential_name
        # " (set by credential_daemon in ~/.aws/credentials [dev])" when the
        # credentials file set the name, else ''.
        self._credential_origin = credential_origin

    def explain(self, error):
        """Reword the errors a customer can fix, for this profile."""
        profile = self._shown_profile
        if isinstance(error, CredentialDaemonUnsupportedPlatformError):
            # Such as Windows: starting or installing the credential daemon
            # can't help, so only files can.
            hint = USE_FILES_HERE_HINT
            if _env_says_daemon():
                # The variable wins over the profile, so editing the profile
                # alone would be refused again at the next sign-in.
                hint = USE_FILES_HERE_ENV_HINT
            return type(error)(
                error_msg=unavailable_here_message(
                    f"profile '{profile}'", hint
                )
            )
        if isinstance(error, CredentialDaemonNotRunningError):
            # The new error's message holds the hint, so nothing adds
            # another.
            error = with_cli_advice(error)
            hint = start_hint(error)
            message = f'{error} {hint}' if hint else str(error)
            return type(error)(error_msg=message, hint='')
        reply = {
            'code': error.code,
            'data': error.data,
            'daemon_message': error.daemon_message,
        }
        if isinstance(error, CredentialDaemonReauthRequiredError):
            return type(error)(advice=self._reauth_message(), **reply)
        if isinstance(error, CredentialDaemonCredentialNotFoundError):
            return type(error)(
                credential_name=self._credential_name,
                credential_origin=self._credential_origin,
                advice=self._not_found_advice(),
                **reply,
            )
        if isinstance(error, CredentialDaemonProviderRefusedError):
            advice = self._refused_advice()
            if advice is not None:
                return type(error)(advice=advice, **reply)
        advised = with_cli_advice(error)
        return None if advised is error else advised

    @property
    def _shown_profile(self):
        # Profile names can hold control characters, so every message
        # shows the name without them.
        return strip_control_characters(self._profile_name)

    def _reauth_message(self):
        """The advice comes only from what the credential holds, as the
        credential daemon's row says it. When the row can't say, nothing is
        guessed from the profile's config."""
        profile = self._shown_profile
        list_worked, source = self._listed_source()
        if source == Source.IAM_USER:
            # The credential daemon asks again only for access keys stored
            # with an MFA device, when no MFA session is running: keys
            # without one get new credentials with no sign-in. For example,
            # keys stored with mfa_serial = arn:aws:iam::111122223333:mfa/dev
            # fail every call from the end of one MFA session until 'aws
            # configure mfa-login --profile dev' starts the next. The row's
            # source decides, not mfa_serial in the config, which can
            # disagree with the device the credential daemon stored.
            #
            # The name is quoted for the shell, as aws configure quotes it
            # when it stores the keys, and the command has no quotes of
            # its own around it. For example, profile 'my dev' gets "Run
            # aws configure mfa-login --profile 'my dev' to start one.":
            # inside the sentence's quotes, such a name couldn't be pasted.
            # Words follow the command, not a period: a trailing period
            # would be pasted as part of the name. The credential daemon's
            # text comes after the sentence.
            return (
                f"The MFA session for profile '{profile}' has ended or "
                "hasn't started. Run aws configure mfa-login --profile "
                f'{command_arg(self._profile_name)} to start one.'
            )
        if source == Source.SSO:
            return (
                f"Session for profile '{profile}' has ended. "
                f'{sso_advice(self._profile_name, self._credential_name)}'
            )
        command = _SIGN_IN_COMMANDS.get(source)
        if command is not None:
            return (
                f"Session for profile '{profile}' has ended. Run "
                f'{command} --profile {command_arg(self._profile_name)} '
                'to sign in again.'
            )
        # Nothing says what it holds, so it isn't called a session.
        message = f"The credential for profile '{profile}' can't be used"
        if not list_worked:
            message += (
                ', and the CLI couldn\'t ask the credential daemon how it '
                'was stored'
            )
        return f'{message}. {sign_in_again_advice(self._profile_name)}'

    def _refused_advice(self):
        """What to change when AWS refused the credential
        (``PROVIDER_REFUSED``), or None to keep botocore's message.

        Only access keys get advice: the credential daemon stores them
        without asking AWS, so a mistyped pair is first refused here. For
        example, keys.dev holding a secret access key with a typo fails
        every command with "The security token included in the request is
        invalid". For other sources, such as an SSO role the user doesn't
        hold, the credential daemon's message is the best guide, so
        botocore's message stands.
        """
        row = self._listed_row()[1]
        if row is None or row.source != Source.IAM_USER:
            return None
        profile = self._shown_profile
        return (
            f"AWS refused the access keys for profile '{profile}'. Check "
            'the access key ID and secret access key. '
            f'{sign_in_advice(self._profile_name, row, self._credential_name)}'
        )

    def _not_found_advice(self):
        """As for ``_reauth_message``: the row's source, if the credential
        daemon still lists one, or every way to sign in. When the credentials
        file set the name, it starts with the way out that file needs."""
        advice = self._sign_in_advice()
        if not self._credential_origin:
            return advice
        # For example, with credential_daemon = sso.old in ~/.aws/credentials,
        # signing in again stores 'sso.old' again, since the commands reuse
        # that name, and only removing the line points the profile at
        # another credential. The advice names that way first, then goes on
        # ("Sign in again ..." becomes "sign in again ...").
        return f'Remove it there, or {advice[0].lower()}{advice[1:]}'

    def _sign_in_advice(self):
        return sign_in_advice(
            self._profile_name,
            self._listed_row()[1],
            self._credential_name,
        )

    def _listed_source(self):
        """Whether the credential daemon's list worked, and the
        credential's source from it (None if its row is missing or has
        none). Only a failed credential/get asks."""
        list_worked, row = self._listed_row()
        return list_worked, None if row is None else row.source

    def _listed_row(self):
        """Whether the credential daemon's list worked, and the
        credential's row from it (None if it's missing)."""
        try:
            rows = self._list_credentials()
        except CredentialDaemonError as e:
            logger.debug('No credential list for the advice: %s', e)
            return False, None
        return True, find_credential_row(rows, self._credential_name)

    def _list_credentials(self):
        # botocore's provider client has no credential/list. List with a
        # CLI client made as the provider makes its own: the same checks,
        # and the socket looked up again, as every provider call does. A
        # client that can list, such as a test's, lists itself.
        lister = getattr(self._client, 'list_credentials', None)
        if lister is None:
            lister = CredentialDaemonClient(
                checks=SocketChecks.PEER
            ).list_credentials
        return lister()


def sign_in_advice(profile_name, row, credential_name):
    """How to get ``profile_name`` working again, by the source in
    ``row``, its credential's credential/list row (None when it's
    missing). ``credential_name`` is the credential the profile names.

    The provider's advice and the commands that refuse a credential use
    this one chain, so they name the same command for each source.
    """
    source = None if row is None else row.source
    if source == Source.IAM_USER and not is_cli_keys_row(row):
        # aws configure refuses to replace keys another tool stored, so
        # the advice can't send the customer there. For example, keys.dev
        # with no created-by=aws-cli tag.
        return other_keys_advice(credential_name)
    if source == Source.IAM_USER:
        return keys_advice(profile_name)
    if source == Source.SSO:
        return sso_advice(profile_name, credential_name)
    command = _SIGN_IN_COMMANDS.get(source)
    if command is not None:
        return (
            f'Run {command} --profile {command_arg(profile_name)} '
            'to sign in again.'
        )
    return sign_in_again_advice(profile_name)


def keys_advice(profile_name):
    """How to get a profile whose access keys the credential daemon holds
    working again: aws configure on it replaces the keys there, or moves
    them to files when its credential_storage says file."""
    # Each command is quoted for the shell and has no quotes of its own
    # around it. For example, profile 'my dev' gets "Run aws configure
    # --profile 'my dev' to enter its keys": inside the sentence's quotes
    # such a name couldn't be pasted. Words follow each command, not a
    # period, which would be pasted as part of the name. The MFA device
    # is fixed when the keys are stored, so it's set before they're
    # entered again.
    return (
        f'Run aws configure --profile {command_arg(profile_name)} to enter '
        'its keys again. To use an MFA device with them, set mfa_serial '
        'first.'
    )


def other_keys_advice(credential_name):
    """How to get a profile working again whose access keys another tool
    stored in the credential daemon as ``credential_name``: aws configure
    doesn't replace those, so it's that tool, or a new profile."""
    name = strip_control_characters(credential_name)
    return (
        f"Store the keys again with the tool that stored credential '{name}', "
        'or run aws configure --profile NEW-NAME to store them in a new '
        'profile.'
    )


def sso_advice(profile_name, credential_name):
    """How to get an SSO profile whose credential the credential daemon
    holds working again.

    In this release the CLI never stores an SSO credential in the
    credential daemon, so another tool made it, such as sso.acme behind a
    hand-written profile. aws sso login writes files only, so it helps only
    once credential_daemon is gone from the profile."""
    profile = command_arg(profile_name)
    name = strip_control_characters(credential_name)
    return (
        'Sign in again with the tool that stored credential '
        f"'{name}', or remove credential_daemon from the profile and "
        f'run aws sso login --profile {profile} to sign in.'
    )


def sign_in_again_advice(profile_name):
    """Every way to sign in, for when nothing says which one the
    credential used: aws login, or aws configure, which stores keys under
    the name the profile has, such as credential_daemon = keys.gone that
    the credential daemon doesn't have."""
    profile = command_arg(profile_name)
    return (
        f'Run aws login --profile {profile} to sign in again, or run aws '
        f'configure --profile {profile} to enter its keys again.'
    )


def _env_says_daemon():
    """Whether ``AWS_CREDENTIAL_STORAGE`` says daemon. An invalid value
    doesn't: the profile's own setting isn't read here."""
    raw = env_raw()
    if raw is None:
        return False
    return parse_storage(raw, CREDENTIAL_STORAGE_ENV_VAR) is Storage.DAEMON
