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
from awscli.customizations.credential_daemon.keys.outcomes import (
    KeysStoreError,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
)
from awscli.customizations.credential_daemon.plan import (
    Edit,
    PlanWriter,
    Stage,
)


class Step(enum.Enum):
    """A step of ``store_then_point``."""

    STORE = 'store'
    POINTER_WRITE = 'pointer write'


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
    ``store.DEFAULT_REGION``. Raises ``outcomes.KeysStoreError``."""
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


def store_then_point(store, writer, facts, action, typed):
    """For one profile, ``facts`` (``profile_keys.KeyFacts``): send the
    pair ``typed`` (``typed.Typed``) as ``action`` says, with the
    profile's region; then, for a ``Store``, write ``credential_daemon`` to
    the profile in the config file (``pointer_stage``) with ``writer``
    (``ConfigFileWriter``).
    Returns the ``Applied``. Removing the old keys from the files is left
    to the caller, after this returns ok."""
    key_id = typed.key_id
    if isinstance(action, Store) and action.key_id is not None:
        # Only a new secret was typed: it goes with the profile's current
        # key ID.
        key_id = action.key_id
    try:
        send(store, action, key_id, typed.secret, facts.region)
    except KeysStoreError as e:
        return Applied(Step.STORE, e)
    if isinstance(action, Store):
        try:
            PlanWriter(facts.paths, writer=writer).write(
                pointer_stage(facts, action.name)
            )
        except OSError as e:
            # Such as a read-only config file. The keys stay stored with no
            # profile naming them, as when aws configure's own write fails
            # after a store: the next store of this profile's keys replaces
            # them.
            return Applied(Step.POINTER_WRITE, e)
    return Applied()


def pointer_stage(facts, name):
    """The ``Stage`` that points ``facts``' profile at credential ``name``
    in the config file."""
    # aws configure's section for the profile: keys_action stores only when
    # that's the profile's one section, or it has none.
    return Stage(
        (
            Edit(
                CONFIG_FILE,
                profile_to_section(facts.profile),
                {CREDENTIAL_DAEMON_KEY: name},
            ),
        )
    )
