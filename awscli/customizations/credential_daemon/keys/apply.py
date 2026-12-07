# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Store a profile's access keys in the credential daemon, then point the
profile at them."""

import enum
from dataclasses import dataclass

from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY

from awscli.customizations.configure import profile_to_section
from awscli.customizations.credential_daemon.keys.actions import (
    Replace,
    Store,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
)
from awscli.customizations.credential_daemon.keys.store import (
    KeysStoreError,
)


class Step(enum.Enum):
    """A step of ``store_then_point``."""

    STORE = 'store'
    CHECK = 'check'
    POINTER_WRITE = 'pointer write'


class CheckFailed(Exception):
    """Raised by a ``store_then_point`` check that failed, with the
    ``error`` that says why."""

    def __init__(self, error):
        super().__init__(error)
        self.error = error


@dataclass(frozen=True)
class Applied:
    """What ``store_then_point`` did: ``failed`` is the ``Step`` that
    didn't work, with its ``error``, or None when every step did. The
    steps before ``failed`` are done and stay done."""

    failed: Step = None
    error: Exception = None

    @property
    def ok(self):
        return self.failed is None


def send(store, action, key_id, secret, region):
    """Send ``key_id`` and ``secret`` with ``store`` (``store.KeysStore``)
    as ``action`` (``actions.Store`` or ``actions.Replace``) says: a new
    store, or a replace of the credential it names. ``region`` None is
    ``store.DEFAULT_REGION``. Raises ``store.KeysStoreError``."""
    new = isinstance(action, Store) and not action.replaces
    if isinstance(action, Replace) and action.missing:
        # credential_daemon names a credential the credential daemon
        # doesn't have, such as keys.dev after its removal: a plain store
        # under that name, with no approval.
        new = True
    store.ready()
    if new:
        store.store_new(action.name, key_id, secret, region, action.device)
    else:
        store.replace(action.name, key_id, secret, region, action.device)


def store_then_point(store, writer, facts, action, typed, check=None):
    """For one profile, ``facts`` (``profile_keys.KeyFacts``): send the
    pair ``typed`` (``typed.Typed``) as ``action`` says, with the
    profile's region; then, for a ``Store``, write ``credential_daemon`` to
    the profile in the config file with ``writer`` (``ConfigFileWriter``).
    Returns the ``Applied``. Removing the old keys from the files is left
    to the caller, after this returns ok.

    ``check``, when given, is called with no arguments after the send and
    before the pointer write. A ``CheckFailed`` it raises stops there, as
    ``Applied(Step.CHECK, error)`` with the ``CheckFailed``'s ``error``,
    and nothing is written. Undoing the send is left to the caller."""
    key_id = typed.key_id
    if isinstance(action, Store) and action.key_id is not None:
        # Only a new secret was typed: it goes with the profile's current
        # key ID.
        key_id = action.key_id
    try:
        send(store, action, key_id, typed.secret, facts.region)
    except KeysStoreError as e:
        return Applied(Step.STORE, e)
    if check is not None:
        # Between the send and the pointer write, so a check that fails
        # leaves no profile naming keys that don't work. For example,
        # aws configure migrate-to-credential-daemon asks the credential
        # daemon for credentials with the keys it just stored before the
        # profile is pointed at them and the plaintext copy is removed.
        try:
            check()
        except CheckFailed as e:
            return Applied(Step.CHECK, e.error)
    if isinstance(action, Store):
        values = {
            # The section as the config file has it, such as [profile
            # default] alone for the default profile: a new [default]
            # would hide it.
            '__section__': facts.config_section
            or profile_to_section(facts.profile),
            CREDENTIAL_DAEMON_KEY: action.name,
        }
        try:
            writer.update_config(values, facts.paths[CONFIG_FILE])
        except OSError as e:
            # Such as a read-only config file. The keys stay stored with no
            # profile naming them, as when aws configure's own write fails
            # after a store: the next store of this profile's keys replaces
            # them.
            return Applied(Step.POINTER_WRITE, e)
    return Applied()
