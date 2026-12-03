# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""aws configure's part for the credential daemon."""

import sys

from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY
from botocore.exceptions import ConfigParseError

from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.keys import (
    deletion,
    profile_keys,
)
from awscli.customizations.credential_daemon.keys.actions import (
    KeepFiles,
    Refuse,
    Store,
    keys_action,
)
from awscli.customizations.credential_daemon.keys.store import (
    KeysStore,
    KeysStoreError,
)
from awscli.customizations.credential_daemon.keys.typed import (
    CONFIGURE,
    TypedKind,
    typed_from,
)
from awscli.customizations.credential_daemon.messages import (
    KEYS_CHANGED_REASON,
    UNEDITABLE_SECTION_REASON,
    keys_error,
    keys_kept_error,
    keys_not_removed_error,
    other_case_reason,
    pointer_not_read_reason,
    reread_failed_reason,
    still_there_reason,
    two_sections_reason,
)
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.lines import (
    keys_note,
    keys_where,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    profile_or_default,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.utils import uni_print


class TypedKeys(CredentialDaemonCommandSupport):
    """Stores the access keys typed for a profile in the credential daemon,
    if the profile's storage, the storage question or
    ``AWS_CREDENTIAL_STORAGE`` chooses it, and removes the old keys from
    the files."""

    def __init__(self, session, storage=None, client=None, writer=None):
        super().__init__(session, client)
        self._storage = storage or CredentialStorage(session)
        self._writer = writer or ConfigFileWriter()

    def save(self, profile_name, new_values, region):
        """Decide where the typed keys go, before any file is written.

        Returns None when aws configure writes the files as before, with
        nothing decided: no keys were typed, or the profile gets its
        credentials another way (``actions.keys_action``). Else a
        ``Saved``, whose ``values`` go into the profile's config write.
        When the keys went to the credential daemon (``Saved.name``), aws
        configure leaves them out of the files.
        """
        profile_name = profile_or_default(profile_name)
        # Only the kind is read here; aws configure's install hint builds
        # its own from the profile it read.
        typed = typed_from(
            CONFIGURE,
            new_values,
            profile_keys.key_section(self._session, profile_name),
        )
        if typed.kind is TypedKind.NONE:
            return None
        chosen = _Chosen(self._storage, profile_name)
        facts = profile_keys.read(self._session, profile_name)
        action = keys_action(facts, typed, chosen)
        if isinstance(action, Refuse):
            # Before anything is sent or written.
            raise ConfigurationError(keys_error(action, profile_name))
        if chosen.choice is None:
            return None
        saved = Saved(
            chosen.choice,
            self._storage.values_for_write(chosen.choice),
            facts=facts,
            action=action,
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
            # are removed only after the config write (after_write), so a
            # failure before then leaves them as they were.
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

    def after_write(self, saved):
        """After the config write: the old keys' removal, and what the
        customer is told. Returns the command's exit code."""
        if saved is None:
            return 0
        rc = 0
        if isinstance(saved.action, Store):
            uni_print(f'{self._storage.storage_line(saved.choice)}\n')
            rc = self._remove_old_keys(saved)
        elif isinstance(saved.action, KeepFiles):
            _print_note(saved.action.note)
        saved_line = self._storage.saved_line(saved.choice)
        if saved_line is not None:
            uni_print(f'{saved_line}\n')
        return rc

    def _remove_old_keys(self, saved):
        # The pointer is written, so the profile gets its credentials from
        # the credential daemon: the old keys can go. One step at a time,
        # each line after its step, so a failure says what's left and exits
        # 1, and the notes for what stays still print.
        facts, steps = saved.facts, list(saved.action.removals)
        kept = self._why_keep(saved)
        for index, step in enumerate(steps):
            if not isinstance(step, deletion.Delete):
                _print_note(step.note)
                continue
            where = keys_where(facts.files[step.file], step.section)
            if kept is not None:
                _print_error(keys_kept_error(where, kept))
                return _rest(steps[index + 1 :])
            try:
                deletion.apply(self._writer, facts, [step])
            except deletion.NotRemoved as e:
                _print_error(keys_not_removed_error(where, _not_removed(e)))
                return _rest(steps[index + 1 :])
            except (OSError, UnicodeDecodeError, ConfigParseError) as e:
                # Such as a read-only file: the keys are stored and the
                # profile points at them, so only the removal is left.
                _print_error(keys_not_removed_error(where, e))
                return _rest(steps[index + 1 :])
            uni_print(f'{keys_note(*step.note)}\n')
        return 0

    def _why_keep(self, saved):
        # Read the files again before removing anything. The pointer has
        # to be where the session reads it: with AWS_CONFIG_FILE set to
        # $HOME/.aws/config, aws configure writes to a literal $HOME
        # folder, the session reads the real file, and removing the old
        # keys would leave the profile with no credentials. And the keys
        # to remove are the ones the question named: an edit while it
        # waited, such as another profile now naming this one as its
        # source_profile, keeps them.
        facts, action = saved.facts, saved.action
        if not any(isinstance(s, deletion.Delete) for s in action.removals):
            return None
        try:
            now = profile_keys.reread(facts)
        except ConfigParseError as e:
            # Such as a file edited into something the session can't
            # parse while the question waited.
            return reread_failed_reason(e)
        config_file = facts.files[profile_keys.CONFIG_FILE]
        if now.pointer.name != action.name:
            return pointer_not_read_reason(
                config_file, action.name, facts.profile
            )
        removes_from_config = any(
            isinstance(s, deletion.Delete)
            and s.file == profile_keys.CONFIG_FILE
            for s in action.removals
        )
        if now.config_headers > 1 and removes_from_config:
            # The config file has a second section for the profile now,
            # which only an edit while the question waited can make: aws
            # configure keeps keys in files for a profile that had two, and
            # refuses the default profile's keys in [profile default]
            # alone. For example, [profile default] added above [default].
            # The session reads whichever section is last, so which one
            # holds the profile now depends on the file's order, and the
            # customer is editing that profile: the keys stay rather than
            # going from a section that may not be the one in use. Keys in
            # ~/.aws/credentials [default] aren't affected, so they can
            # still go.
            return two_sections_reason(config_file, facts.profile)
        if (now.used_pair, now.source_users) != (
            facts.used_pair,
            facts.source_users,
        ):
            return KEYS_CHANGED_REASON
        return None


def _not_removed(error):
    # The reason for a deletion.NotRemoved.
    if error.other_case:
        return other_case_reason(error.other_case)
    if error.still_there:
        return still_there_reason(error.still_there)
    return UNEDITABLE_SECTION_REASON


def _rest(steps):
    # After a removal that didn't work: the notes for the rest still
    # print, and the command exits 1.
    for step in steps:
        if isinstance(step, deletion.Keep):
            _print_note(step.note)
    return 1


def _print_error(message):
    uni_print(f'{message}\n', sys.stderr)


def _print_note(note):
    uni_print(f'{keys_note(*note)}\n', sys.stderr)


class _Chosen:
    """``decision_of`` for ``keys_action``: the profile's decision for the
    mode, then ``CredentialStorage.choose``, which asks the storage
    question when nothing decided. Keeps the ``choice``."""

    def __init__(self, storage, profile_name):
        self._storage = storage
        self._profile_name = profile_name
        self.choice = None

    def __call__(self, mode):
        decision = self._storage.decision_for(self._profile_name, mode)
        self.choice = self._storage.choose(decision)
        return self.choice


class Saved:
    """Where a profile's typed keys went: the storage ``choice``, its
    ``plan`` (``WritePlan``), the profile's ``facts`` and the ``action``
    (``actions.keys_action``), and the credential's ``name`` in the
    credential daemon, or None for files."""

    def __init__(self, choice, plan, name=None, facts=None, action=None):
        self.choice = choice
        self.plan = plan
        self.name = name
        self.facts = facts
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
