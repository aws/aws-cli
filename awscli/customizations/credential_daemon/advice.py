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
import os
from dataclasses import dataclass

from botocore.configloader import raw_config_parse
from botocore.credential_daemon.text import strip_control_characters
from botocore.credential_daemon.transport import SocketChecks
from botocore.exceptions import (
    ConfigNotFound,
    ConfigParseError,
    CredentialDaemonCredentialNotFoundError,
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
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
from awscli.customizations.credential_daemon.storage.setting import env_raw
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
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
        return (
            f'{message}. '
            f'{sign_in_again_advice(self._profile_name, self._override())}'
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
            self._listed_source()[1],
            self._credential_name,
            self._override(),
        )

    def _override(self):
        # The provider's event names no session, so the credentials file
        # is the one the session reads when nothing sets it in the
        # session itself: AWS_SHARED_CREDENTIALS_FILE, else
        # ~/.aws/credentials, as botocore's credentials_file setting.
        return files_storage_override(
            os.environ.get(
                'AWS_SHARED_CREDENTIALS_FILE', '~/.aws/credentials'
            ),
            self._profile_name,
        )

    def _listed_source(self):
        """Whether the credential daemon's list worked, and the
        credential's source from it (None if its row is missing or has
        none). Only a failed credential/get asks."""
        try:
            rows = self._list_credentials()
        except CredentialDaemonError as e:
            logger.debug('No credential list for the advice: %s', e)
            return False, None
        row = find_credential_row(rows, self._credential_name)
        return True, None if row is None else row.source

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


def sign_in_advice(profile_name, source, credential_name, override=None):
    """How to get ``profile_name`` working again, by ``source``, the
    source in its credential's credential/list row (None when the row is
    missing or doesn't say). ``credential_name`` is the credential the
    profile names, and ``override`` its ``files_storage_override``.

    The provider's advice and the commands that refuse a credential use
    this one chain, so they name the same command for each source.
    """
    if source == Source.IAM_USER:
        return keys_advice(profile_name, override)
    if source == Source.SSO:
        return sso_advice(profile_name, credential_name)
    command = _SIGN_IN_COMMANDS.get(source)
    if command is not None:
        return (
            f'Run {command} --profile {command_arg(profile_name)} '
            'to sign in again.'
        )
    return sign_in_again_advice(profile_name, override)


def keys_advice(profile_name, override=None):
    """How to get a profile whose access keys the credential daemon holds
    working again.

    In this release aws configure stores keys in the credential daemon
    only for a profile without credential_daemon. For example, 'aws
    configure --profile dev' on a profile with credential_daemon =
    keys.dev writes ~/.aws/credentials,
    credential_daemon still wins, and the same error comes back. So the
    advice names only the two ways that work: files once credential_daemon
    is gone and credential_storage says file (``files_way``, with
    ``override``), or a new profile."""
    # Each command is quoted for the shell and has no quotes of its own
    # around it. For example, profile 'my dev' gets "run aws configure
    # --profile 'my dev' to enter its keys": inside the sentence's quotes
    # such a name couldn't be pasted. Words follow each command, not a
    # period, which would be pasted as part of the name.
    return (
        'To use files for it, remove credential_daemon from the profile'
        f'{files_way(profile_name, override)}. Or run aws configure '
        '--profile NEW-NAME to store them in a new profile.'
    )


@dataclass(frozen=True)
class FilesStorageOverride:
    """credential_storage = daemon set where ``aws configure set`` doesn't
    write: ``AWS_CREDENTIAL_STORAGE`` (``credentials_file`` None), or the
    profile's section of ``credentials_file``, the path as written."""

    credentials_file: str = None


def files_storage_override(credentials_file, profile_name):
    """The ``FilesStorageOverride`` for ``profile_name``, whose shared
    credentials file is ``credentials_file`` (as written), or None when
    ``aws configure set credential_storage file`` would make its next keys
    go to files."""
    if _env_says_daemon():
        return FilesStorageOverride()
    if env_raw() is not None:
        # AWS_CREDENTIAL_STORAGE=file wins over both files, so the keys go
        # to files whatever they say. An invalid value refuses aws
        # configure with its own message.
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


def files_way(profile_name, override=None):
    """The words after "remove credential_daemon from the profile" in
    advice that moves ``profile_name`` to files: what makes its next keys
    go to files, then the aws configure command that enters them.
    ``override`` is its ``files_storage_override``."""
    # Both settings below win over credential_storage in ~/.aws/config,
    # where aws configure set writes it, so that command would change
    # nothing and aws configure would store the keys in the credential
    # daemon again. The advice names the setting to change instead, as
    # the use-files hints do for AWS_CREDENTIAL_STORAGE. For example:
    #   AWS_CREDENTIAL_STORAGE=daemon: "... and run aws configure
    #     --profile dev with AWS_CREDENTIAL_STORAGE=file to enter its keys"
    #   ~/.aws/credentials [dev] with credential_storage = daemon: "...,
    #     set credential_storage = file in ~/.aws/credentials [dev], and
    #     then run aws configure --profile dev to enter its keys"
    enter = f'aws configure --profile {command_arg(profile_name)}'
    if override is None:
        return (
            f' and run {files_storage_command(profile_name)} and then '
            f'{enter} to enter its keys'
        )
    if override.credentials_file is None:
        return (
            f' and run {enter} with {CREDENTIAL_STORAGE_ENV_VAR}=file to '
            'enter its keys'
        )
    where = (
        f'{strip_control_characters(override.credentials_file)} '
        f'[{strip_control_characters(profile_name)}]'
    )
    return (
        f', set {CREDENTIAL_STORAGE} = file in {where}, and then run '
        f'{enter} to enter its keys'
    )


def files_storage_command(profile_name):
    """The command that makes ``profile_name``'s next keys go to files
    when nothing overrides ~/.aws/config (``files_way``)."""
    # Removing credential_daemon alone isn't enough. For example, with
    #   [profile dev]
    #   credential_storage = daemon
    # left in the config, 'aws configure --profile dev' stores the keys in
    # the credential daemon again, or says keys.dev is taken if it's still
    # there. So the advice sets credential_storage to file first.
    return (
        'aws configure set credential_storage file --profile '
        f'{command_arg(profile_name)}'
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


def sign_in_again_advice(profile_name, override=None):
    """Every way to sign in, for when nothing says which one the
    credential used.

    Only the ways that work in this release: aws login, or files once
    credential_daemon is gone and credential_storage says file
    (``files_way``, with ``override``). For example, a profile with
    credential_daemon = keys.gone that the credential daemon doesn't have:
    'aws configure --profile gone' alone writes ~/.aws/credentials and
    credential_daemon still wins, and aws sso login writes files only."""
    profile = command_arg(profile_name)
    return (
        f'Run aws login --profile {profile} to sign in again, or remove '
        f'credential_daemon from the profile'
        f'{files_way(profile_name, override)}.'
    )


def _env_says_daemon():
    """Whether ``AWS_CREDENTIAL_STORAGE`` says daemon. An invalid value
    doesn't: the profile's own setting isn't read here."""
    raw = env_raw()
    if raw is None:
        return False
    return parse_storage(raw, CREDENTIAL_STORAGE_ENV_VAR) is Storage.DAEMON
