# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Store a profile's access keys in the credential daemon, then set the profile to name them."""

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
    """A step of ``store_then_set``."""

    STORE = 'store'
    CHECK = 'check'
    DAEMON_SETTING_WRITE = 'daemon setting write'


class CheckFailed(Exception):
    """Raised by a ``store_then_set`` check that failed, with the
    ``error`` that says why."""

    def __init__(self, error):
        super().__init__(error)
        self.error = error


@dataclass(frozen=True)
class Applied:
    """What ``store_then_set`` did; ``failed`` is None when every step worked."""

    failed: Step = None
    error: Exception = None

    @property
    def ok(self):
        return self.failed is None


def send(store, action, key_id, secret, region):
    """Send the keys to the daemon as a new store or a replace, per ``action``."""
    new = isinstance(action, Store) and not action.replaces
    if isinstance(action, Replace) and action.missing:
        # The named credential is gone: a plain store, with no approval.
        new = True
    store.ready()
    if new:
        store.store_new(action.name, key_id, secret, region, action.device)
    else:
        store.replace(action.name, key_id, secret, region, action.device)


def store_then_set(store, writer, facts, action, typed, check=None):
    """Send the typed keys, then for a ``Store`` set the profile to name them."""
    key_id = typed.key_id
    if isinstance(action, Store) and action.key_id is not None:
        # Only a new secret was typed: it goes with the current key ID.
        key_id = action.key_id
    try:
        send(store, action, key_id, typed.secret, facts.region)
    except KeysStoreError as e:
        return Applied(Step.STORE, e)
    if check is not None:
        # Before the daemon setting write, so a check that fails leaves no
        # profile naming keys that don't work.
        try:
            check()
        except CheckFailed as e:
            return Applied(Step.CHECK, e.error)
    if isinstance(action, Store):
        values = {
            '__section__': profile_to_section(facts.profile),
            CREDENTIAL_DAEMON_KEY: action.name,
        }
        try:
            writer.update_config(values, facts.paths[CONFIG_FILE])
        except OSError as e:
            # The keys stay stored with no profile naming them.
            return Applied(Step.DAEMON_SETTING_WRITE, e)
    return Applied()
