# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon calls that store, replace and remove a profile's
access keys."""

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


class ReplaceApprovalNeeded(KeysStoreError):
    """The credential daemon holds a replace of the keys for the
    customer's approval. ``region`` is the region sent with them."""

    code = KeysErrorCode.REPLACE_APPROVAL

    def __init__(self, name, error, device, region):
        super().__init__(name, error, device)
        self.region = region


class StoreFailed(KeysStoreError):
    """The credential daemon refused the store, or failed it."""

    code = KeysErrorCode.STORE_FAILED


class KeysStore:
    """Stores access keys in the credential daemon through ``client``.
    Raises only ``KeysStoreError`` subclasses."""

    def __init__(self, client):
        self._client = client
        self._rows = None

    def rows(self):
        """The credential daemon's credentials (``model.CredentialRow``),
        listed once for the run."""
        if self._rows is None:
            try:
                self._rows = self._client.list_credentials()
            except DAEMON_UNAVAILABLE_ERRORS as e:
                raise KeysDaemonDown(None, e) from e
            except CredentialDaemonError as e:
                raise StoreFailed(None, e) from e
        return self._rows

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
            # refused rather than replaced: replacing it can need the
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

    def replace(self, name, key_id, secret, region=None, device=None):
        """Store a pair over credential ``name``, which holds the CLI's
        keys, with the MFA ``device`` (None for none). ``region`` None is
        ``DEFAULT_REGION``."""
        region = region or DEFAULT_REGION
        try:
            # A bootstrap over a name that exists. The credential daemon
            # replaces it at once when STS names the same IAM user for the
            # new keys as for the stored ones, with the same region and
            # device: rotating alice's keys in [profile dev] just works.
            # It asks the customer to approve a replace with another IAM
            # user's keys, with another region or device, or over keys
            # stored before it recorded whose they are, since then the
            # profile would serve someone else's identity. The CLI doesn't
            # check the user itself: that would be a second STS call to
            # repeat the credential daemon's own check. It approves only
            # the same request again, so the run after the approval must
            # send the same keys, region and device.
            self._client.store_keys(
                name, key_id, secret, region, mfa_serial=device
            )
        except CredentialDaemonApprovalRequiredError as e:
            raise ReplaceApprovalNeeded(name, e, device, region) from e
        except DAEMON_UNAVAILABLE_ERRORS as e:
            raise KeysDaemonDown(name, e, device) from e
        except CredentialDaemonError as e:
            raise StoreFailed(name, e, device) from e
        # Tagged again, which changes nothing for a credential that keeps
        # its tags. It keeps the next rotation possible if keys.dev was
        # removed just before the bootstrap, which then stored it new and
        # untagged.
        mark_created_by_cli(
            self._client, name, done='Replaced the keys', clears=None
        )


class Removal(enum.Enum):
    """What ``remove_cli_keys`` did."""

    REMOVED = 'removed'
    # The credential daemon has no credential of that name.
    MISSING = 'missing'
    # It isn't the CLI's keys, so it stays.
    KEPT = 'kept'


def remove_cli_keys(client, name):
    """Remove credential ``name`` with ``client`` if it holds access keys
    the CLI stored (``names.is_cli_keys_row``), and return the
    ``Removal``. Raises the client's errors."""
    row = find_credential_row(client.list_credentials(), name)
    if row is None:
        return Removal.MISSING
    if not is_cli_keys_row(row):
        # For example, login.dev, another tool's keys.dev, or keys.dev
        # left untagged by a store interrupted before credential/tag: the
        # CLI doesn't own them, so it doesn't delete them.
        return Removal.KEPT
    client.remove(name)
    return Removal.REMOVED
