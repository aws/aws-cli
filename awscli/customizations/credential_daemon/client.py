# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon client the CLI's commands use."""

import logging

from botocore.credential_daemon.client import (
    CredentialDaemonClient as _BaseCredentialDaemonClient,
)
from botocore.credential_daemon.transport import (
    CONNECT_TIMEOUT,
    DEFAULT_TIMEOUT,
    SocketChecks,
)
from botocore.exceptions import (
    CredentialDaemonError,
    CredentialDaemonProtocolError,
)

from awscli.customizations.credential_daemon.messages import (
    cli_advice_added,
    required_progress_text,
)
from awscli.customizations.credential_daemon.model import (
    CredentialRow,
    LogoutResult,
)
from awscli.customizations.credential_daemon.names import CLI_TAGS

logger = logging.getLogger(__name__)


# How the CLI names itself to the daemon, as the creator.
CLIENT_NAME = 'aws-cli'


# The credential daemon gives up on a sign-in after 300 seconds.
SIGN_IN_TIMEOUT = 330
# A logout can wait 10 seconds for the user's write lock and hold it for up to
# 60, 30 of them on the SSO refresh and Logout calls.
LOGOUT_TIMEOUT = 75


# The method that starts a session for a stored credential.
LOGIN_METHOD = 'credential/login'


class CredentialDaemonClient(_BaseCredentialDaemonClient):
    """botocore's credential daemon client, with the calls the CLI's commands make."""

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
        """Return a ``CredentialRow`` per credential, with no secrets."""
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
        """Store static keys as credential ``name``, sealed by the daemon."""
        # Not credential/import, which drops mfa_serial without an error.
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
        """Sign a credential out, keeping its entry, and return a ``LogoutResult``."""
        return LogoutResult.from_reply(
            self._call(
                'credential/logout',
                {'credential': name},
                timeout=LOGOUT_TIMEOUT,
            )
        )

    def remove(self, name):
        """Delete a credential and everything it holds."""
        return self._call('credential/remove', {'credential': name})

    def login(self, name, on_progress=None):
        """Start a session for stored credential ``name``, such as an MFA session."""
        return self._call(
            LOGIN_METHOD,
            {'credential': name},
            on_progress=on_progress,
            timeout=SIGN_IN_TIMEOUT,
        )

    def list_accounts(self, name):
        """``credential/accounts``: the accounts credential ``name`` holds."""
        return self._call('credential/accounts', {'credential': name})

    def list_roles(self, name, account_id):
        """``credential/roles``: the roles credential ``name`` holds in an account."""
        return self._call(
            'credential/roles', {'credential': name, 'account_id': account_id}
        )

    def bootstrap(
        self, provider, name=None, on_progress=None, name_prefix=None
    ):
        """Run a whole sign-in in one call and return its result."""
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
        """Add what every credential/bootstrap sends: ``creator``."""
        # No tags: they'd make the daemon replace the credential's whole tag set.
        if self._creator is not None:
            params['creator'] = self._creator
        return params

    def tag(self, name, set_tags=None, unset=None):
        """Edit credential ``name``'s tags: add ``set_tags``, then remove ``unset``."""
        params = {'credential': name}
        if set_tags:
            params['set'] = dict(set_tags)
        if unset:
            params['unset'] = list(unset)
        return self._call('credential/tag', params)

    def mark_created_by_cli(self, name):
        """Add ``CLI_TAGS`` to credential ``name``, returning whether it worked."""
        try:
            self.tag(name, set_tags=CLI_TAGS)
        except CredentialDaemonError as e:
            # Logged, not raised, so a sign-in or store that succeeded still does.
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
    """A client for one command run, pinned to the socket its first call finds."""
    return CredentialDaemonClient(pin_socket=True)


def checked_https_url(url):
    """``url`` if it's https, else the sign-in fails."""
    if not url.lower().startswith('https://'):
        raise CredentialDaemonProtocolError(
            error_msg=(
                "The credential daemon sent a sign-in URL that isn't https, "
                'so it wasn\'t opened.'
            )
        )
    return url


def required_https_url(progress, key, error_msg):
    """``required_progress_text``, checked with ``checked_https_url``."""
    return checked_https_url(required_progress_text(progress, key, error_msg))
