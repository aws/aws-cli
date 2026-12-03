# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""aws configure's part for the credential daemon."""

import sys

from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY

from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.keys import profile_keys
from awscli.customizations.credential_daemon.keys.actions import (
    KeepFiles,
    Refuse,
    Store,
    keys_action,
    keys_mode,
)
from awscli.customizations.credential_daemon.keys.store import (
    KeysStore,
    KeysStoreError,
)
from awscli.customizations.credential_daemon.keys.typed import TypedKind
from awscli.customizations.credential_daemon.messages import keys_error
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.lines import keys_note
from awscli.customizations.credential_daemon.storage.profiles import (
    profile_or_default,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.utils import uni_print


class TypedKeys(CredentialDaemonCommandSupport):
    """Stores the access keys typed for a profile in the credential daemon,
    if the profile's storage, the storage question or
    ``AWS_CREDENTIAL_STORAGE`` chooses it."""

    def __init__(self, session, storage=None, client=None):
        super().__init__(session, client)
        self._storage = storage or CredentialStorage(session)

    def save(self, profile_name, typed, region):
        """Decide where the typed keys go, before any file is written.

        ``typed`` (``typed.Typed``) is what the run typed, built once by
        aws configure. Returns None when aws configure writes the files as
        before, with nothing decided: no keys were typed, or the profile
        gets its credentials another way (``actions.keys_mode``). Else a
        ``Saved``, whose ``values`` go into the profile's config write.
        When the keys went to the credential daemon (``Saved.name``), aws
        configure leaves them out of the files.
        """
        profile_name = profile_or_default(profile_name)
        if typed.kind is TypedKind.NONE:
            return None
        facts = profile_keys.read(self._session, profile_name)
        choice = self._choice(profile_name, keys_mode(facts, typed))
        action = keys_action(facts, typed, choice)
        if isinstance(action, Refuse):
            # Before anything is sent or written.
            raise ConfigurationError(keys_error(action, profile_name))
        if choice is None:
            return None
        saved = Saved(
            choice, self._storage.values_for_write(choice), action=action
        )
        if isinstance(action, Store):
            # The keys are stored before the config write, and stay stored
            # if the store is interrupted or that write fails. For example,
            # Ctrl-C while the keys are sent, or a full disk after the
            # store, can leave keys.dev in the credential daemon with no
            # profile naming it; if aws configure --profile dev stores in
            # the credential daemon again, it says the name is taken and
            # to use another profile name. Not undone: only the normal
            # path is handled in this release. The old keys in the files
            # stay as they were.
            store = KeysStore(self.client())
            key_id = typed.key_id
            if action.key_id is not None:
                # Only a new secret was typed: it goes with the profile's
                # current key ID (actions._one_key).
                key_id = action.key_id
            try:
                store.ready()
                store.store_new(
                    action.name,
                    key_id,
                    typed.secret,
                    region,
                    action.device,
                )
            except KeysStoreError as e:
                raise ConfigurationError(keys_error(e, profile_name)) from e
            saved.name = action.name
        return saved

    def _choice(self, profile_name, mode):
        # The profile's storage for ``mode``: its decision, else the
        # storage question's answer. None when there's no mode, so nothing
        # is asked when the outcome doesn't depend on it.
        if mode is None:
            return None
        decision = self._storage.decision_for(profile_name, mode)
        return self._storage.choose(decision)

    def after_write(self, saved):
        """After the config write: what the customer is told."""
        if saved is None:
            return
        if isinstance(saved.action, Store):
            uni_print(f'{self._storage.storage_line(saved.choice)}\n')
            # The old keys stay in the files: a note for each section
            # that has some, such as ~/.aws/credentials [dev].
            for note in saved.action.notes:
                _print_note(note)
        elif isinstance(saved.action, KeepFiles):
            _print_note(saved.action.note)
        saved_line = self._storage.saved_line(saved.choice)
        if saved_line is not None:
            uni_print(f'{saved_line}\n')


def _print_note(note):
    uni_print(f'{keys_note(*note)}\n', sys.stderr)


class Saved:
    """Where a profile's typed keys went: the storage ``choice``, its
    ``plan`` (``WritePlan``), the ``action`` (``actions.keys_action``),
    and the credential's ``name`` in the credential daemon, or None for
    files."""

    def __init__(self, choice, plan, name=None, action=None):
        self.choice = choice
        self.plan = plan
        self.name = name
        self.action = action

    @property
    def values(self):
        """The config values to write with the profile: the plan's, and
        ``credential_daemon`` when the keys went to the credential
        daemon."""
        values = dict(self.plan.profile_values)
        if self.name is not None:
            values[CREDENTIAL_DAEMON_KEY] = self.name
        return values
