# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon client the CLI's commands use."""

import contextlib
import logging
import sys

from botocore.credential_daemon.client import (
    CredentialDaemonClient as _BaseCredentialDaemonClient,
)
from botocore.credential_daemon.text import strip_control_characters
from botocore.credential_daemon.transport import (
    CONNECT_TIMEOUT,
    DEFAULT_TIMEOUT,
    SocketChecks,
)
from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
    CredentialDaemonProtocolError,
    CredentialDaemonUnsupportedPlatformError,
    CredentialDaemonUntrustedSocketError,
)

from awscli.customizations.credential_daemon.messages import (
    daemon_down_message,
    not_tagged_warning,
    with_cli_advice,
)
from awscli.customizations.credential_daemon.model import (
    CredentialRow,
    LogoutResult,
)
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.utils import uni_print

logger = logging.getLogger(__name__)


# How the CLI names itself to the credential daemon, as the creator. The
# CLI never reads it back: credential/list rows don't carry it.
CLIENT_NAME = 'aws-cli'


# The credential daemon gives up on a sign-in after 300 seconds.
SIGN_IN_TIMEOUT = 330
# A logout waits up to 10 seconds for the user's write lock and holds it up
# to 60, with up to 30 of them spent on the SSO refresh and Logout calls.
LOGOUT_TIMEOUT = 75


# The method that starts a session for a stored credential, waiting on the
# customer.
LOGIN_METHOD = 'credential/login'


class CredentialDaemonClient(_BaseCredentialDaemonClient):
    """botocore's credential daemon client, with the calls the CLI's
    commands make: list, store, sign in, start an MFA session, sign out,
    remove and tag.

    Sign-in calls, which wait on the customer, use ``SIGN_IN_TIMEOUT`` for
    the whole call, and ``logout``, which can wait on SSO, uses
    ``LOGOUT_TIMEOUT``. A connection error says what to run about it, as
    ``with_cli_advice`` words it.

    ``bootstrap`` and ``store_keys`` send ``creator``, the tool's name, for
    a credential daemon that records which tool created the credential.
    Nothing here depends on it. ``creator`` is ``aws-cli`` unless a test
    sets another, or None to send none. They send no tags, so a credential
    they replace keeps its tags; callers add ``CLI_TAGS`` after a
    successful bootstrap with ``mark_created_by_cli``, which keeps the
    credential's other tags.
    """

    def __init__(
        self,
        socket_path=None,
        pin_socket=False,
        timeout=DEFAULT_TIMEOUT,
        creator=CLIENT_NAME,
        connect_timeout=CONNECT_TIMEOUT,
        checks=SocketChecks.FULL,
    ):
        super().__init__(
            socket_path=socket_path,
            pin_socket=pin_socket,
            timeout=timeout,
            connect_timeout=connect_timeout,
            checks=checks,
        )
        self._creator = creator

    def list_credentials(self, tags=None):
        """Return a ``CredentialRow`` per credential, with no secrets.

        Each row has the credential's ``source`` and ``tags``. With
        ``tags``, only credentials with every one of those tags are listed.
        """
        params = {'tags': dict(tags)} if tags else None
        result = self._call('credential/list', params)
        rows = result.get('credentials') if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise CredentialDaemonProtocolError(
                error_msg=(
                    'The credential daemon sent a credential '
                    'list the CLI can\'t read.'
                )
            )
        return [CredentialRow.from_wire(row) for row in rows]

    def store_keys(
        self,
        name,
        access_key_id,
        secret_access_key,
        region,
        mfa_serial=None,
    ):
        """Store static keys as credential ``name``, sealed by the
        credential daemon.

        This is ``credential/bootstrap`` with the ``aws_iam_user`` provider,
        for new keys and replaced ones alike. ``credential/import`` is not
        used: it drops ``mfa_serial`` without an error. ``region`` is where
        the credential daemon makes its STS calls with the keys; it's
        required. With ``mfa_serial``, the credential daemon stores the MFA
        device with the keys and serves only MFA sessions started with
        ``login``. Without it, the keys serve credentials with no MFA
        session.

        A new name is stored at once. Over a name that exists, the
        credential daemon replaces it at once when the new keys are the
        same IAM user's, with the same region and device; otherwise it
        asks for approval first (``APPROVAL_REQUIRED``) and approves only
        a request with exactly the same params, so the approved retry
        must send the same keys, region and device.
        """
        provider = {
            'type': 'aws_iam_user',
            'access_key_id': access_key_id,
            'secret_access_key': secret_access_key,
            'region': region,
        }
        if mfa_serial is not None:
            provider['mfa_serial'] = mfa_serial
        params = self._bootstrap_params(
            {'credential': name, 'provider': provider}
        )
        return self._call('credential/bootstrap', params)

    def logout(self, name):
        """Sign a credential out, keeping its entry, and return a
        ``LogoutResult``.

        The credential daemon deletes the credential's session. For SSO it
        first ends the session at SSO; if that fails, the local session is
        still deleted and ``provider`` is ``PROVIDER_FAILED``. Only sign-in
        credentials (aws login, SSO, web identity) can be signed out: the
        credential daemon refuses any other with
        ``LOGOUT_UNSUPPORTED_SOURCE`` (see ``is_logout_unsupported``).
        The call can wait on SSO, so it uses ``LOGOUT_TIMEOUT``.
        """
        return LogoutResult.from_reply(
            self._call(
                'credential/logout',
                {'credential': name},
                timeout=LOGOUT_TIMEOUT,
            )
        )

    def remove(self, name):
        """Delete a credential and everything it holds, such as access
        keys."""
        return self._call('credential/remove', {'credential': name})

    def login(self, name, on_progress=None):
        """Start a session for stored credential ``name``, such as an MFA
        session for access keys, and return the result.

        For access keys stored with an MFA device, the credential daemon
        sends ``mfa_required`` with the device's ``serial``, and
        ``on_progress`` answers with ``{'selection': code}``. The credential
        daemon then serves that MFA session until it expires. For keys
        without a device it returns at once, with no progress and no STS
        call. As in ``bootstrap``, if ``on_progress`` raises, the
        connection closes and the credential daemon stops the login.
        """
        return self._call(
            LOGIN_METHOD,
            {'credential': name},
            on_progress=on_progress,
            timeout=SIGN_IN_TIMEOUT,
        )

    def list_accounts(self, name):
        """``credential/accounts``: the AWS accounts SSO credential
        ``name``'s session holds, each ``{id, name, email, servable}``.
        ``servable`` says whether the credential serves a role in it
        today. The credential daemon renews the session's token itself."""
        return self._call('credential/accounts', {'credential': name})

    def list_roles(self, name, account_id):
        """``credential/roles``: the roles SSO credential ``name``'s
        session holds in ``account_id``, each ``{name, servable}``."""
        return self._call(
            'credential/roles', {'credential': name, 'account_id': account_id}
        )

    def bootstrap(
        self, provider, name=None, on_progress=None, name_prefix=None
    ):
        """Run a whole sign-in in one call and return its result.

        ``on_progress(progress)`` gets each progress message, such as
        ``authorize_url`` or ``authorize_code``. If it returns a dict, the
        dict is sent to the credential daemon as the answer. Closing the
        connection cancels the sign-in, so if ``on_progress`` raises, the
        credential daemon stops too. With ``name_prefix`` instead of ``name``,
        the credential daemon names the credential after who signs in and
        returns the name.
        """
        params = self._bootstrap_params({'provider': provider})
        if name is not None:
            params['credential'] = name
        if name_prefix is not None:
            params['name_prefix'] = name_prefix
        return self._call(
            'credential/bootstrap',
            params,
            on_progress=on_progress,
            timeout=SIGN_IN_TIMEOUT,
        )

    def _bootstrap_params(self, params):
        """Add what every credential/bootstrap sends: ``creator``.

        No ``tags``: with them, the credential daemon would replace the
        credential's whole tag set, dropping tags the customer added.
        Without them, a replaced credential keeps its tags.
        """
        if self._creator is not None:
            params['creator'] = self._creator
        return params

    def tag(self, name, set_tags=None, unset=None):
        """Edit credential ``name``'s tags with ``credential/tag``.

        ``set_tags`` are added, overwriting the value of a key the
        credential already has, then the ``unset`` keys are removed. Tags
        not named keep their values. Tag edits need no approval.
        """
        params = {'credential': name}
        if set_tags:
            params['set'] = dict(set_tags)
        if unset:
            params['unset'] = list(unset)
        return self._call('credential/tag', params)

    def mark_created_by_cli(self, name):
        """Add ``CLI_TAGS`` to credential ``name``, keeping its other tags.

        Returns whether it worked. A failure is logged, not raised, so a
        sign-in or store that already succeeded still does.
        """
        try:
            self.tag(name, set_tags=CLI_TAGS)
        except CredentialDaemonError as e:
            logger.debug(
                'Failed to tag a credential created-by=aws-cli: %s', e
            )
            return False
        return True

    def _call(self, *args, **kwargs):
        with cli_advice_added():
            return super()._call(*args, **kwargs)

    def probe(self):
        with cli_advice_added():
            super().probe()


def command_client():
    """A client for one command run.

    It keeps the socket its first call finds (``pin_socket``), so a command
    that lists and then changes credentials can't act on one daemon's rows
    in another daemon.
    """
    return CredentialDaemonClient(pin_socket=True)


# The errors a command reports as the credential daemon being unavailable:
# nothing answers on the socket (NOT_RUNNING, a timeout included), the
# CLI didn't trust what's there (UNTRUSTED_SOCKET) and sent nothing, or it
# doesn't run on this platform, such as Windows.
DAEMON_UNAVAILABLE_ERRORS = (
    CredentialDaemonNotRunningError,
    CredentialDaemonUntrustedSocketError,
    CredentialDaemonUnsupportedPlatformError,
)


@contextlib.contextmanager
def cli_advice_added():
    """Raise a connection error from botocore's client again, as
    ``with_cli_advice`` words it, with the same cause and traceback."""
    try:
        yield
    except CredentialDaemonError as e:
        advised = with_cli_advice(e)
        if advised is e:
            raise
        raise advised.with_traceback(e.__traceback__) from e.__cause__


def check_credential_daemon_ready(client, files_command=None):
    """Check that the credential daemon is there for ``client``'s next
    call, before a command asks for input or changes anything. Nothing is
    sent. An unavailable credential daemon is a ``ConfigurationError`` with
    ``daemon_down_message`` (with ``files_command``), as the command's own
    call would raise it, so the command fails before its first prompt
    rather than after it."""
    with daemon_down_is_configuration_error(files_command=files_command):
        client.probe()


@contextlib.contextmanager
def daemon_down_is_configuration_error(other_errors=False, files_command=None):
    """Turn an unavailable credential daemon (``DAEMON_UNAVAILABLE_ERRORS``)
    into a ``ConfigurationError`` with ``daemon_down_message`` (with
    ``files_command``), caused by the client's error. With
    ``other_errors``, any other credential daemon error is one too, with
    the error's own message. Anything else passes through."""
    try:
        yield
    except DAEMON_UNAVAILABLE_ERRORS as e:
        raise ConfigurationError(daemon_down_message(e, files_command)) from e
    except CredentialDaemonError as e:
        if not other_errors:
            raise
        raise ConfigurationError(str(e)) from e


def required_progress_text(progress, key, error_msg):
    """The text a credential daemon progress message sent under ``key``,
    with control characters removed. It fails the sign-in with
    ``error_msg`` if that's missing, not text, or empty once stripped."""
    value = progress.get(key)
    if not isinstance(value, str) or not strip_control_characters(value):
        raise CredentialDaemonProtocolError(error_msg=error_msg)
    return strip_control_characters(value)


def mark_created_by_cli(
    client, name, done='Signed in', clears='aws logout --all'
):
    """Tag credential ``name`` created-by=aws-cli after a bootstrap.

    The bootstrap sends no tags, so the credential keeps any it had, and
    this adds the CLI's. If the credential daemon doesn't tag it, the
    sign-in or store still worked, so this only warns: ``done`` says what
    worked, and ``clears`` names the command that signs out only tagged
    credentials, or is None when none does
    (``messages.not_tagged_warning``). Returns whether it was tagged.
    """
    if client.mark_created_by_cli(name):
        return True
    uni_print(f'{not_tagged_warning(name, done, clears)}\n', sys.stderr)
    return False
