# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon calls that store, replace and remove a profile's access keys."""

import enum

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
from awscli.customizations.credential_daemon.names import is_cli_keys_row

# The region for the daemon's STS calls when none is typed or configured.
DEFAULT_REGION = 'us-east-1'


class KeysStoreError(Exception):
    """A store of keys under credential ``name`` that didn't work."""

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
    """The credential daemon holds the store for the customer's approval."""

    code = KeysErrorCode.APPROVAL_NEEDED


class ReplaceApprovalNeeded(KeysStoreError):
    """The credential daemon holds a replace of the keys for approval."""

    code = KeysErrorCode.REPLACE_APPROVAL

    def __init__(self, name, error, device, region):
        super().__init__(name, error, device)
        self.region = region


class StoreFailed(KeysStoreError):
    """The credential daemon refused the store, or failed it."""

    code = KeysErrorCode.STORE_FAILED


class KeysStore:
    """Stores access keys in the credential daemon through ``client``."""

    def __init__(self, client):
        self._client = client
        self._rows = None

    def rows(self):
        """The credential daemon's credentials, listed once for the run."""
        if self._rows is None:
            try:
                self._rows = self._client.list_credentials()
            except DAEMON_UNAVAILABLE_ERRORS as e:
                raise KeysDaemonDown(None, e) from e
            except CredentialDaemonError as e:
                raise StoreFailed(None, e) from e
        return self._rows

    def ready(self):
        """Check that the credential daemon is there."""
        # Nothing to check: store_new finds an unavailable daemon first.

    def store_new(self, name, key_id, secret, region=None, device=None):
        """Store a pair under a name not in the daemon and tag it as the CLI's."""
        try:
            # A name already there is refused: replacing can need approval.
            if (
                find_credential_row(self._client.list_credentials(), name)
                is None
            ):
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
            raise StoreFailed(name, e, device) from e
        raise NameTaken(name, device=device)

    def replace(self, name, key_id, secret, region=None, device=None):
        """Store a pair over credential ``name``, which holds the CLI's keys."""
        region = region or DEFAULT_REGION
        try:
            # The daemon decides whether the replace needs approval.
            self._client.store_keys(
                name, key_id, secret, region, mfa_serial=device
            )
        except CredentialDaemonApprovalRequiredError as e:
            raise ReplaceApprovalNeeded(name, e, device, region) from e
        except DAEMON_UNAVAILABLE_ERRORS as e:
            raise KeysDaemonDown(name, e, device) from e
        except CredentialDaemonError as e:
            raise StoreFailed(name, e, device) from e
        # Tag again in case the credential was removed and stored new, untagged.
        mark_created_by_cli(
            self._client, name, done='Replaced the keys', clears=None
        )


class Removal(enum.Enum):
    """What ``remove_cli_keys`` did."""

    REMOVED = 'removed'
    MISSING = 'missing'
    KEPT = 'kept'


def remove_cli_keys(client, name):
    """Remove credential ``name`` if it holds access keys the CLI stored."""
    row = find_credential_row(client.list_credentials(), name)
    if row is None:
        return Removal.MISSING
    if not is_cli_keys_row(row):
        # The CLI doesn't own it, so it doesn't delete it.
        return Removal.KEPT
    client.remove(name)
    return Removal.REMOVED
