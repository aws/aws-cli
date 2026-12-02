# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon calls that store a profile's access keys."""

from botocore.exceptions import (
    CredentialDaemonApprovalRequiredError,
    CredentialDaemonError,
)

from awscli.customizations.credential_daemon.messages import (
    DAEMON_UNAVAILABLE_ERRORS,
    KeysErrorCode,
    mark_created_by_cli,
)
from awscli.customizations.credential_daemon.model import (
    find_credential_row,
)

# Where the credential daemon makes its STS calls with the keys when no
# region is typed or configured: GetSessionToken's global endpoint.
DEFAULT_REGION = 'us-east-1'


class KeysStoreError(Exception):
    """A store of keys under credential ``name`` that didn't work.

    ``code`` is the ``messages.KeysErrorCode`` that ``messages.keys_error``
    turns into the message, ``error`` the credential daemon's error, if
    any, and ``device`` the MFA device sent with the keys, or None.
    """

    code = None

    def __init__(self, name, error=None, device=None):
        super().__init__(name)
        self.name = name
        self.error = error
        self.device = device


class KeysDaemonDown(KeysStoreError):
    """The credential daemon isn't there to answer."""

    code = KeysErrorCode.DAEMON_DOWN


class NameTaken(KeysStoreError):
    """The credential daemon already has a credential with the name."""

    code = KeysErrorCode.NAME_TAKEN


class ApprovalNeeded(KeysStoreError):
    """The credential daemon holds the store for the customer's
    approval."""

    code = KeysErrorCode.APPROVAL_NEEDED


class StoreFailed(KeysStoreError):
    """The credential daemon refused the store, or failed it."""

    code = KeysErrorCode.STORE_FAILED


class KeysStore:
    """Stores access keys in the credential daemon through ``client``.
    Raises only ``KeysStoreError`` subclasses."""

    def __init__(self, client):
        self._client = client

    def ready(self):
        """Check that the credential daemon is there, before a command
        writes anything for the keys."""
        # Nothing to check: store_new's first call finds an unavailable
        # credential daemon before anything is written.

    def store_new(self, name, key_id, secret, region=None, device=None):
        """Store a pair under ``name``, a name not in the credential daemon,
        with the MFA ``device`` (None for none), and tag it as the CLI's.
        ``region`` None is ``DEFAULT_REGION``."""
        try:
            # A name already there, such as one a deleted profile left, is
            # refused rather than replaced: replacing it needs the
            # customer's approval in the credential daemon.
            if (
                find_credential_row(self._client.list_credentials(), name)
                is None
            ):
                # The device is sent as the config has it, as aws
                # configure mfa-login sends mfa_serial to STS: the
                # credential daemon and STS check it, not the CLI.
                self._client.store_keys(
                    name,
                    key_id,
                    secret,
                    region or DEFAULT_REGION,
                    mfa_serial=device,
                )
                mark_created_by_cli(
                    self._client, name, done='Stored the keys', clears=None
                )
                return
        except CredentialDaemonApprovalRequiredError as e:
            # Stored by something else since the list.
            raise ApprovalNeeded(name, e, device) from e
        except DAEMON_UNAVAILABLE_ERRORS as e:
            raise KeysDaemonDown(name, e, device) from e
        except CredentialDaemonError as e:
            # Such as a refused store; the message may quote the daemon.
            raise StoreFailed(name, e, device) from e
        raise NameTaken(name, device=device)
