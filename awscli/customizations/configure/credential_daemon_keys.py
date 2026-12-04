# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""aws configure's part for the credential daemon."""

import dataclasses
import os
import sys

from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY
from botocore.exceptions import (
    ConfigParseError,
    CredentialDaemonApprovalRequiredError,
    CredentialDaemonUnsupportedPlatformError,
)

from awscli.customizations.configure import profile_to_section
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.keys import (
    apply,
    deletion,
    profile_keys,
)
from awscli.customizations.credential_daemon.keys.actions import (
    KeepFiles,
    Refuse,
    Replace,
    Store,
    ToFiles,
    keys_action,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    ACCESS_KEY_ID_KEY,
    SECRET_ACCESS_KEY_KEY,
    SESSION_TOKEN_KEY,
)
from awscli.customizations.credential_daemon.keys.store import (
    KeysStore,
    KeysStoreError,
    Removal,
    remove_cli_keys,
)
from awscli.customizations.credential_daemon.keys.typed import (
    CONFIGURE,
    IMPORT,
    TypedKind,
    typed_from,
)
from awscli.customizations.credential_daemon.messages import (
    KEYS_CHANGED_REASON,
    UNEDITABLE_SECTION_REASON,
    KeysErrorCode,
    keys_error,
    keys_import_files_failed,
    keys_import_refused,
    keys_import_same_credential,
    keys_import_stopped,
    keys_import_temporary_move,
    keys_kept_error,
    keys_move_kept,
    keys_not_removed_error,
    keys_not_removed_from_daemon,
    keys_not_written_reason,
    keys_pointer_left_error,
    keys_removal_approval,
    keys_token_left_reason,
    note_copy_left_uninstalled,
    other_case_reason,
    pointer_not_read_reason,
    profile_subject,
    reread_failed_reason,
    still_there_reason,
    two_sections_reason,
    warn_copy_left_on_unsupported_platform,
)
from awscli.customizations.credential_daemon.results import ClearOutcome
from awscli.customizations.credential_daemon.sessions import profiles_naming
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.lines import (
    KeysNote,
    keys_note,
    keys_replaced_line,
    keys_stored_line,
    keys_where,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    ShadowedWriteError,
    credential_daemon_name,
    decide_profile,
    profile_or_default,
    refuse_shadowed_write,
)
from awscli.customizations.credential_daemon.storage.values import Storage
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.utils import uni_print

# How a move back's error names the keys just written to the files.
_NEW_KEYS = 'the new keys'
_CSV_KEYS = 'the keys from the CSV'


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
        store = KeysStore(self.client())
        names = profile_keys.CredentialNames(
            store.rows,
            lambda name: profiles_naming(self._session, name, profile_name),
        )
        facts = profile_keys.read(self._session, profile_name, names)
        try:
            action = keys_action(facts, typed, chosen)
        except KeysStoreError as e:
            # The credential daemon's list, for a profile in it or a store,
            # didn't work: nothing is written.
            if facts.pointer.name is not None and isinstance(
                e.error, CredentialDaemonUnsupportedPlatformError
            ):
                # Such as Windows, for a profile with credential_daemon:
                # the refusal names the profile and how to use files, as
                # other commands' do.
                raise self.unavailable_here(chosen.choice.decision) from e
            raise ConfigurationError(keys_error(e, profile_name)) from e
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
            typed=typed,
        )
        if isinstance(action, ToFiles):
            # Before anything is written: with credential_daemon = keys.dev
            # in ~/.aws/credentials [dev], removing it from the config file
            # wouldn't move the profile.
            refuse_shadowed_write(
                self._session, profile_name, {CREDENTIAL_DAEMON_KEY: None}
            )
        if isinstance(action, (Store, Replace)):
            # The keys are stored before the config write, and stay stored
            # if the store is interrupted or that write fails. For example,
            # Ctrl-C while the keys are sent, or a full disk after the
            # store, can leave keys.dev in the credential daemon with no
            # profile naming it. If aws configure --profile dev stores in
            # the credential daemon again, it replaces keys.dev once it's
            # tagged as the CLI's, and says the name is taken if the store
            # stopped before the tag. Not undone: only the normal path is
            # handled in this release. The old keys in the files are
            # removed only after the config write (after_write), so a
            # failure before then leaves them as they were.
            self._store(store, action, typed, region, profile_name)
            saved.name = action.name
        return saved

    def _store(self, store, action, typed, region, profile_name):
        key_id = typed.key_id
        if isinstance(action, Store) and action.key_id is not None:
            # Only a new secret was typed: it goes with the profile's
            # current key ID (actions._one_key).
            key_id = action.key_id
        try:
            apply.send(store, action, key_id, typed.secret, region)
        except KeysStoreError as e:
            raise ConfigurationError(keys_error(e, profile_name)) from e

    def after_write(self, saved):
        """After the config write: the old keys' removal, and what the
        customer is told. Returns the command's exit code."""
        if saved is None:
            return 0
        rc = 0
        action, facts = saved.action, saved.facts
        if isinstance(action, Store):
            if action.replaces:
                line = keys_replaced_line(facts.profile, action.device)
            else:
                line = self._storage.storage_line(saved.choice)
            rc = self._after_store(facts, action, line)
        elif isinstance(action, Replace):
            if action.missing:
                line = self._storage.storage_line(saved.choice)
            else:
                line = keys_replaced_line(facts.profile, action.device)
            rc = self._after_store(facts, action, line)
        elif isinstance(action, ToFiles):
            rc = self._move_back(facts, action.name, saved.typed)
        elif isinstance(action, KeepFiles):
            _print_note(action.note)
        saved_line = self._storage.saved_line(saved.choice)
        if saved_line is not None:
            uni_print(f'{saved_line}\n')
        return rc

    def _after_store(self, facts, action, line):
        # The keys are stored, and for a Store the profile points at them:
        # the line that says so, then the old keys' removal or the notes
        # about what stays. Returns the exit code.
        uni_print(f'{line}\n')
        if isinstance(action, Store):
            return self._remove_old_keys(facts, action)
        if action.users:
            _print_note((KeysNote.SHARED_WITH, (action.name, action.users)))
        for step in action.removals:
            _print_note(step.note)
        return 0

    def _move_back(self, facts, name, typed, keys=_NEW_KEYS, moved=None):
        # The keys are written to the files: the profile stops naming the
        # credential, then the old copy goes. Only once the credentials
        # file the session reads has them, so the profile isn't left with
        # no keys anywhere. For example, with
        # AWS_SHARED_CREDENTIALS_FILE='$HOME/.aws/credentials' the write
        # expands only ~, so the keys go to a literal $HOME folder under
        # the current one while the session reads the real file:
        # credential_daemon = keys.dev and keys.dev stay, the error says
        # where the keys went, and the command exits 1.
        why = _not_in_files(facts, typed, keys)
        if why is None:
            values = {
                '__section__': _config_section(facts),
                CREDENTIAL_DAEMON_KEY: None,
            }
            try:
                self._writer.update_config(
                    values, facts.paths[profile_keys.CONFIG_FILE]
                )
            except OSError as e:
                # Such as a read-only ~/.aws/config: the profile still uses
                # the credential daemon, so its copy stays.
                why = e
        if why is not None:
            _print_error(keys_move_kept(facts.profile, name, why))
            return 1
        return self._move_to_files(facts, name, moved)

    def _move_to_files(self, facts, name, moved=None):
        # The keys are in the files and credential_daemon is gone, so the
        # move stands whatever happens to the old copy. It's removed only
        # if it's the CLI's keys and no other profile names it; anything
        # left says so, and a copy that should have gone but didn't exits
        # 1.
        credentials_file = facts.files[profile_keys.CREDENTIALS_FILE]
        if self._pointer_left(facts):
            # The write didn't remove credential_daemon where the session
            # reads it, such as CREDENTIAL_DAEMON = keys.dev in capitals,
            # which the writer doesn't match: the profile still uses the
            # credential daemon, so keys.dev stays, and nothing says it
            # moved.
            _print_error(
                keys_pointer_left_error(
                    facts.files[profile_keys.CONFIG_FILE], name, facts.profile
                )
            )
            return 1
        uni_print(
            f'{keys_note(KeysNote.MOVED_TO_FILES, (facts.profile, credentials_file))}\n'
        )
        # Not the profiles this run already moved off it: aws configure
        # import can move dev and ci, both with credential_daemon =
        # keys.shared, in one run, and the session's profiles were read
        # before either move. A profile counts as moved only here, once
        # its pointer is gone from the files.
        moved = [] if moved is None else moved
        users = tuple(u for u in facts.pointer_users if u not in moved)
        moved.append(facts.profile)
        if users:
            # For example, [profile ci] with credential_daemon = keys.dev
            # too: removing it would leave ci with no credentials.
            _print_note((KeysNote.STAYS_FOR_USERS, (name, users)))
            return 0
        cleared = self.clear_old_copy(
            lambda client: remove_cli_keys(client, name)
        )
        subject = profile_subject(facts.profile)
        # With no credential daemon here, the move still counts (exit 0),
        # as for aws login moving to files: running the command again can't
        # clear the copy, and failing would leave no way off an uninstalled
        # credential daemon. For example, after an uninstall, aws configure
        # --profile dev with credential_storage = file moves dev to
        # ~/.aws/credentials and notes that keys.dev wasn't cleared.
        if cleared.outcome is ClearOutcome.UNSUPPORTED_PLATFORM:
            warn_copy_left_on_unsupported_platform(
                subject, credentials_file, name
            )
            return 0
        if cleared.outcome is ClearOutcome.ABSENT:
            note_copy_left_uninstalled(
                cleared.socket_path, name, f'the keys for {subject}'
            )
            return 0
        if cleared.outcome is ClearOutcome.FAILED:
            e = cleared.error
            if isinstance(e, CredentialDaemonApprovalRequiredError):
                _print_error(keys_removal_approval(e, name))
            else:
                _print_error(keys_not_removed_from_daemon(name, e))
            return 1
        if cleared.result is Removal.REMOVED:
            uni_print(f'{keys_note(KeysNote.REMOVED_FROM_DAEMON, (name,))}\n')
        elif cleared.result is Removal.KEPT:
            _print_note((KeysNote.STAYS_NOT_CLI_KEYS, (name,)))
        return 0

    def _pointer_left(self, facts):
        # The config read again after the write, as _why_keep does: a file
        # that can't be parsed now can't show the pointer is gone.
        try:
            pointer = profile_keys.reread(facts).pointer
        except ConfigParseError:
            return True
        # A credential_daemon tools refuse counts as left too. For example,
        # credential_daemon = keys.dev next to a role_arn written since the
        # question: the profile still names the credential, so it's kept.
        return pointer.name is not None or pointer.error is not None

    def _remove_old_keys(self, facts, action):
        # The pointer is written, so the profile gets its credentials from
        # the credential daemon: the old keys can go. One step at a time,
        # each line after its step, so a failure says what's left and exits
        # 1, and the notes for what stays still print.
        steps = list(action.removals)
        kept = self._why_keep(facts, action)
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

    def _why_keep(self, facts, action):
        # Read the files again before removing anything. The pointer has
        # to be where the session reads it: with AWS_CONFIG_FILE set to
        # $HOME/.aws/config, aws configure writes to a literal $HOME
        # folder, the session reads the real file, and removing the old
        # keys would leave the profile with no credentials. And the keys
        # to remove are the ones the question named: an edit while it
        # waited, such as another profile now naming this one as its
        # source_profile, keeps them.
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


def _config_section(facts):
    # The profile's section as the config file has it, so a pointer
    # change lands where the session reads it. For example, the default
    # profile in [profile default] only: a write to [default] would add a
    # second section that hides it.
    return facts.config_section or profile_to_section(facts.profile)


def _not_in_files(facts, typed, keys):
    # Why the credentials file the session reads doesn't have the keys
    # just written for the profile (``typed``), or None. ``keys`` names
    # them in the reason.
    try:
        now = profile_keys.reread(facts)
    except (ConfigParseError, UnicodeDecodeError) as e:
        return reread_failed_reason(e)
    pair = now.used_pair
    if (
        pair is None
        or pair.file != profile_keys.CREDENTIALS_FILE
        or (
            pair.values.get(ACCESS_KEY_ID_KEY),
            pair.values.get(SECRET_ACCESS_KEY_KEY),
        )
        != (typed.key_id, typed.secret)
        or (
            typed.token is not None
            and pair.values.get(SESSION_TOKEN_KEY) != typed.token
        )
    ):
        return keys_not_written_reason(
            *_credentials_files(facts), facts.profile, keys
        )
    if typed.kind is TypedKind.PAIR and any(
        name in pair.values for name in profile_keys.TOKEN_KEYS
    ):
        # An old session token next to a new long-term pair, which the
        # write didn't remove, such as aws_security_token, which aws
        # configure leaves: the profile would send it with the new keys,
        # and STS refuses them.
        return keys_token_left_reason(
            keys_where(
                facts.files[profile_keys.CREDENTIALS_FILE], pair.section
            )
        )
    return None


def _credentials_files(facts):
    # The credentials file the session reads, as the setting shows it, and
    # where the write went when that's another file, else None. The
    # session expands environment variables in the setting and the writer
    # doesn't: with '$HOME/.aws/credentials', the session reads
    # /home/me/.aws/credentials and the write goes to ./$HOME/.aws/
    # credentials. Both are shown in full then, as the setting is the
    # same text for both.
    shown = facts.files[profile_keys.CREDENTIALS_FILE]
    read = os.path.abspath(facts.paths[profile_keys.CREDENTIALS_FILE])
    written = os.path.abspath(os.path.expanduser(shown))
    if read == written:
        return shown, None
    return read, written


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


class KeysSet:
    """aws configure set's check for access keys on a profile in the
    credential daemon."""

    def __init__(self, session):
        self._session = session

    def refuse_in_daemon(self, profile_name):
        """Raise ``ConfigurationError`` when ``profile_name``'s credentials
        are in the credential daemon."""
        # One key at a time can't make a pair to store, and a key written to
        # the files next to credential_daemon would never be used. For
        # example, with [profile dev] credential_daemon = keys.dev, aws
        # configure set aws_access_key_id AKIA... --profile dev is refused,
        # and so it is with credential_storage = daemon and no pointer yet.
        # A profile with no storage setting, or an invalid one, writes as
        # before: aws configure set checks no setting's value.
        pointer = credential_daemon_name(
            profile_name, self._session.full_config
        )
        decision = decide_profile(self._session, profile_name)
        # A credential_daemon tools refuse, such as credential_daemon = my
        # keys, is refused too: the provider fails on it, so keys written
        # next to it wouldn't be used either.
        names_one = pointer.name is not None or pointer.error is not None
        if not names_one and decision.storage is not Storage.DAEMON:
            return
        raise ConfigurationError(
            keys_error(
                Refuse(KeysErrorCode.SET_REFUSED, (profile_name,)),
                profile_name,
            )
        )


class _Chosen:
    """``decision_of`` for ``keys_action``: the profile's decision for the
    mode, then ``CredentialStorage.choose``, which asks the storage
    question when nothing decided. Keeps the ``choice``."""

    def __init__(self, storage, profile_name, may_ask=True):
        self._storage = storage
        self._profile_name = profile_name
        self._may_ask = may_ask
        self.choice = None

    def __call__(self, mode):
        if not self._may_ask:
            # aws configure import never asks: a profile with nothing
            # decided keeps its keys in files, as before.
            mode = dataclasses.replace(mode, may_ask=False)
        decision = self._storage.decision_for(self._profile_name, mode)
        self.choice = self._storage.choose(decision)
        return self.choice


class Saved:
    """Where a profile's typed keys went: the storage ``choice``, its
    ``plan`` (``WritePlan``), the profile's ``facts`` and the ``action``
    (``actions.keys_action``), the credential's ``name`` in the
    credential daemon, or None for files, and what the run ``typed``
    (``typed.Typed``)."""

    def __init__(
        self, choice, plan, name=None, facts=None, action=None, typed=None
    ):
        self.choice = choice
        self.plan = plan
        self.name = name
        self.facts = facts
        self.action = action
        self.typed = typed

    @property
    def values(self):
        """The config values to write with the profile: the plan's, and
        ``credential_daemon`` when the keys went to the credential
        daemon."""
        values = dict(self.plan.profile_values)
        if isinstance(self.action, Store):
            values[CREDENTIAL_DAEMON_KEY] = self.name
        # A move to files keeps credential_daemon here: it's removed after
        # the write, once the files have the keys (TypedKeys._move_back).
        return values


class KeysImport(TypedKeys):
    """For aws configure import: stores each CSV row's keys in the
    credential daemon when the row's profile chose it, as aws configure
    does for keys typed for one profile. Nothing is asked."""

    def import_rows(self, credentials, prefix):
        """Decide where each row's keys go, then store the ones for the
        credential daemon, before any file is written. ``credentials`` are
        the CSV's ``(user name, key ID, secret)`` rows; ``prefix`` goes in
        front of each user name for its profile.

        Returns the ``ImportPlan`` for ``write_rows``. Raises
        ``ConfigurationError`` when a row is refused (nothing is stored or
        written) or a store doesn't work (the rows before it stay done, and
        no file is written).
        """
        store = KeysStore(self.client())
        rows = [self._row(store, prefix, row) for row in credentials]
        refusals = [row.refusal for row in rows if row.refusal is not None]
        refusals.extend(_more_than_once(rows))
        if refusals:
            # Any refused row stops the whole CSV before anything is sent
            # or written, so a fixed CSV can be run again as it is.
            raise ConfigurationError(keys_import_refused(refusals))
        stores = [row for row in rows if row.to_daemon]
        # Replaces first, as they can wait for the credential daemon's
        # approval. For example, with dev already in the credential daemon
        # and ci new: if dev's replace waits for an approval, ci isn't
        # stored yet, so the run after the approval stores ci new rather
        # than replacing ci's keys, which would need another approval.
        stores.sort(key=lambda row: not row.replaces)
        plan = ImportPlan(rows)
        for index, row in enumerate(stores):
            applied = apply.store_then_point(
                store, self._writer, row.facts, row.action, row.typed
            )
            if not applied.ok:
                # Stop: what's done stays done, and nothing is written for
                # the rest. The message names both, so the customer re-runs
                # only the rows not imported: the same CSV would send the
                # done rows again, as replaces that each wait for another
                # approval.
                not_done = [r.profile for r in stores[index:]]
                not_done.extend(r.profile for r in rows if not r.to_daemon)
                raise ConfigurationError(
                    keys_import_stopped(
                        applied.error, row.profile, plan.imported, not_done
                    )
                ) from applied.error
            rc = self._after_store(row.facts, row.action, row.line)
            plan.rc = max(plan.rc, rc)
            plan.imported.append(row.profile)
        return plan

    def write_rows(self, plan, write):
        """Write ``plan``'s other rows with ``write(credential)``, the
        upstream importer's write to the files. Each row's note, or its
        move back to files, follows its own write, so a later write that
        fails leaves every row before it done. Returns the command's exit
        code."""
        rows = [row for row in plan.rows if not row.to_daemon]
        # A CSV that only writes files, as before, fails as before: the
        # write's own error.
        ours = any(row.action is not None for row in plan.rows)
        rc = plan.rc
        moved = []
        for index, row in enumerate(rows):
            try:
                write(row.credential)
            except OSError as e:
                if not ours:
                    raise
                # Such as a full disk, after other rows were stored in the
                # credential daemon: say which are done.
                raise ConfigurationError(
                    keys_import_files_failed(
                        e,
                        plan.imported + [r.profile for r in rows[:index]],
                        [r.profile for r in rows[index:]],
                    )
                ) from e
            if isinstance(row.action, KeepFiles):
                _print_note(row.action.note)
            elif isinstance(row.action, ToFiles):
                rc = max(rc, self._move_row(row, moved))
        return rc

    def _move_row(self, row, moved):
        # The row's keys were written to the files: the move goes on as for
        # aws configure, once the files the session reads have them.
        return self._move_back(
            row.facts, row.action.name, row.typed, _CSV_KEYS, moved
        )

    def _row(self, store, prefix, credential):
        user_name, key_id, secret = credential
        profile = prefix + user_name
        typed = typed_from(
            IMPORT,
            {ACCESS_KEY_ID_KEY: key_id, SECRET_ACCESS_KEY_KEY: secret},
            profile_keys.key_section(self._session, profile),
        )
        names = profile_keys.CredentialNames(
            store.rows,
            lambda name: profiles_naming(self._session, name, profile),
        )
        facts = profile_keys.read(self._session, profile, names)
        chosen = _Chosen(self._storage, profile, may_ask=False)
        try:
            action = keys_action(facts, typed, chosen)
        except KeysStoreError as e:
            # The credential daemon's list didn't work: nothing is stored
            # or written for any row.
            if facts.pointer.name is not None and isinstance(
                e.error, CredentialDaemonUnsupportedPlatformError
            ):
                raise self.unavailable_here(chosen.choice.decision) from e
            raise ConfigurationError(keys_error(e, profile)) from e
        row = _ImportRow(credential, profile, typed, facts, action)
        if isinstance(action, Refuse):
            row.refusal = keys_error(action, profile)
        elif isinstance(action, ToFiles) and typed.kind is TypedKind.TEMP:
            # An ASIA key ID from the CSV, which can't carry the session
            # token it needs: moved, the profile would have no usable keys
            # once its copy in the credential daemon is removed.
            row.refusal = keys_import_temporary_move(profile)
        elif isinstance(action, ToFiles):
            try:
                # As aws configure checks before a move: with
                # credential_daemon = keys.dev in ~/.aws/credentials [dev],
                # removing it from the config file wouldn't move dev.
                refuse_shadowed_write(
                    self._session, profile, {CREDENTIAL_DAEMON_KEY: None}
                )
            except ShadowedWriteError as e:
                row.refusal = str(e)
        elif not isinstance(action, (Store, Replace, KeepFiles)):
            # Files, as before, such as dev with nothing set, or with
            # credential_storage = file and no credential_daemon.
            row.action = None
        return row


def _more_than_once(rows):
    # A profile in the CSV twice, or two profiles whose keys go to the same
    # credential, such as dev and ci when both have credential_daemon =
    # keys.dev: the credential daemon keeps one pair, and a store next to
    # a write to files would leave two copies, one unused. Only when one of
    # the rows isn't files as before, so a CSV that worked keeps working.
    # One refusal per profile or credential.
    by_profile, by_name = {}, {}
    for row in rows:
        by_profile.setdefault(row.profile, []).append(row)
        if row.to_daemon:
            by_name.setdefault(row.action.name, []).append(row.profile)
    refusals = [
        keys_import_same_credential((profile,) * 2, None)
        for profile, same in by_profile.items()
        if len(same) > 1 and any(r.action is not None for r in same)
    ]
    refusals.extend(
        keys_import_same_credential(profiles, name)
        for name, profiles in by_name.items()
        if len(set(profiles)) > 1
    )
    return refusals


class _ImportRow:
    """One CSV row of aws configure import: the ``credential`` as parsed,
    its ``profile``, what it ``typed``, the profile's ``facts`` and the
    ``action`` (``actions.keys_action``, None for files as before), and
    the ``refusal`` message, if refused."""

    def __init__(self, credential, profile, typed, facts, action):
        self.credential = credential
        self.profile = profile
        self.typed = typed
        self.facts = facts
        self.action = action
        self.refusal = None

    @property
    def to_daemon(self):
        return self.refusal is None and isinstance(
            self.action, (Store, Replace)
        )

    @property
    def replaces(self):
        action = self.action
        return isinstance(action, Replace) or (
            isinstance(action, Store) and action.replaces
        )

    @property
    def line(self):
        # One line per row stored or replaced, naming its profile, as aws
        # configure's lines for the same actions.
        action = self.action
        if isinstance(action, Replace) and action.missing:
            return keys_stored_line(self.profile, action.device)
        if self.replaces:
            return keys_replaced_line(self.profile, action.device)
        return keys_stored_line(self.profile, action.device)


class ImportPlan:
    """What aws configure import does with its ``rows`` (``_ImportRow``)
    after ``KeysImport.import_rows``: the profiles ``imported`` to the
    credential daemon so far, and ``rc``, the exit code so far."""

    def __init__(self, rows):
        self.rows = rows
        self.imported = []
        self.rc = 0
