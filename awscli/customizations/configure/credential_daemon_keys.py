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
    files_as_before,
    keys_action,
    keys_context,
    section_keeps_files,
    sso_keeps_daemon_setting,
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
    KEYS_GONE_REASON,
    UNEDITABLE_SECTION_REASON,
    KeysErrorCode,
    daemon_setting_not_read_reason,
    keys_daemon_setting_left_error,
    keys_daemon_setting_not_set,
    keys_error,
    keys_import_daemon_setting_not_set,
    keys_import_files_failed,
    keys_import_refused,
    keys_import_same_credential,
    keys_import_stopped,
    keys_import_temporary_move,
    keys_kept_error,
    keys_left_error,
    keys_move_kept,
    keys_not_removed_error,
    keys_not_removed_from_daemon,
    keys_not_written_reason,
    keys_removal_approval,
    keys_token_left_reason,
    note_copy_left_uninstalled,
    other_case_reason,
    profile_subject,
    raise_if_refused,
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
from awscli.customizations.credential_daemon.storage.decide import decide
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
    profile_or_default,
    read_target,
    refuse_shadowed_write,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CredentialLocation,
    parse_storage,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.utils import uni_print

_NEW_KEYS = 'the new keys'
_CSV_KEYS = 'the keys from the CSV'


class TypedKeys(CredentialDaemonCommandSupport):
    """Stores typed access keys in the credential daemon when the storage choice says so."""

    def __init__(self, session, storage=None, client=None, writer=None):
        super().__init__(session, client)
        self._storage = storage or CredentialStorage(session)
        self._writer = writer or ConfigFileWriter()

    @property
    def writer(self):
        """The ConfigFileWriter every config and credentials write uses."""
        return self._writer

    @property
    def storage(self):
        """The CredentialStorage that decides, and asks, for this command."""
        return self._storage

    def save(self, profile_name, typed, region):
        """Decide where the typed keys go before any file is written; None means files as before."""
        profile_name = profile_or_default(profile_name)
        if typed.kind is TypedKind.NONE:
            return None
        store = KeysStore(self.client())
        facts, choice, action = self._decide(store, profile_name, typed)
        if isinstance(action, Refuse):
            # Before anything is sent or written.
            raise ConfigurationError(keys_error(action, profile_name))
        if choice is None:
            return None
        saved = Saved(
            choice,
            self._storage.values_for_write(choice),
            facts=facts,
            action=action,
            typed=typed,
        )
        if isinstance(action, ToFiles):
            # Removing it from the config file wouldn't move the profile if
            # the credentials file sets it too.
            refuse_shadowed_write(
                self._session, profile_name, {CREDENTIAL_DAEMON_KEY: None}
            )
        if isinstance(action, (Store, Replace)):
            # Stays stored if the config write fails; old keys go in after_write.
            self._store(
                store, action, typed, region or facts.region, profile_name
            )
            saved.name = action.name
        return saved

    def _decide(
        self,
        store,
        profile_name,
        typed,
        may_ask=True,
    ):
        """The profile's facts, storage choice and ``keys_action``."""
        names = profile_keys.CredentialNames(
            store.rows,
            lambda name: profiles_naming(self._session, name, profile_name),
        )
        facts = profile_keys.read(self._session, profile_name, names)
        choice = None
        try:
            context = keys_context(facts, typed)
            choice = self._choice(profile_name, context, may_ask)
            return (
                facts,
                choice,
                keys_action(facts, typed, choice),
            )
        except KeysStoreError as e:
            # Nothing is stored or written.
            if facts.daemon_setting.name is not None and isinstance(
                e.error, CredentialDaemonUnsupportedPlatformError
            ):
                # The list is read only after the decision, so choice is set.
                raise self.unavailable_here(choice.decision) from e
            raise ConfigurationError(keys_error(e, profile_name)) from e

    def _choice(self, profile_name, context, may_ask=True):
        if context is None:
            return None
        if not may_ask:
            # aws configure import never asks.
            context = dataclasses.replace(context, may_ask=False)
        decision = self._storage.decision_for(profile_name, context)
        return self._storage.choose(decision)

    def _store(self, store, action, typed, region, profile_name):
        key_id = typed.key_id
        if isinstance(action, Store) and action.key_id is not None:
            # Only a new secret was typed: it goes with the current key ID.
            key_id = action.key_id
        try:
            apply.send(store, action, key_id, typed.secret, region)
        except KeysStoreError as e:
            raise ConfigurationError(keys_error(e, profile_name)) from e

    def config_write_failed(self, saved, error):
        """Handle a failed config write: raise, or return 1 for a move back, or None."""
        if saved is not None and isinstance(saved.action, ToFiles):
            # The profile still uses the stored copy, and running again
            # would change nothing: say to remove credential_daemon by hand.
            facts = saved.facts
            why, in_files = _not_in_files(facts, saved.typed, _NEW_KEYS)
            config_file = (
                facts.files[profile_keys.CONFIG_FILE] if in_files else None
            )
            _print_error(
                keys_move_kept(
                    facts.profile, saved.action.name, why or error, config_file
                )
            )
            return 1
        if saved is None or not isinstance(saved.action, Store):
            # A replace: the profile already names the keys.
            return None
        raise ConfigurationError(
            keys_daemon_setting_not_set(error, saved.facts.profile)
        ) from error

    def after_write(self, saved):
        """Remove the old keys and tell the customer; returns the exit code."""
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
        uni_print(f'{line}\n')
        if isinstance(action, Store):
            return self.remove_old_keys(facts, action)
        if action.users:
            _print_note((KeysNote.SHARED_WITH, (action.name, action.users)))
        for keep in action.removals.keeps:
            _print_note(keep.note)
        return 0

    def _move_back(self, facts, name, typed, keys=_NEW_KEYS, moved=None):
        # Move only once the credentials file the session reads has the keys.
        why, in_files = _not_in_files(facts, typed, keys)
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
                why = e
        if why is not None:
            config_file = (
                facts.files[profile_keys.CONFIG_FILE] if in_files else None
            )
            _print_error(keys_move_kept(facts.profile, name, why, config_file))
            return 1
        return self._move_to_files(facts, name, moved)

    def _move_to_files(self, facts, name, moved=None):
        # The move stands whatever happens to the old copy.
        credentials_file = facts.files[profile_keys.CREDENTIALS_FILE]
        if self._daemon_setting_left(facts):
            # The profile still uses the daemon, so the copy stays.
            _print_error(
                keys_daemon_setting_left_error(
                    facts.files[profile_keys.CONFIG_FILE], name, facts.profile
                )
            )
            return 1
        uni_print(
            f'{keys_note(KeysNote.MOVED_TO_FILES, (facts.profile, credentials_file))}\n'
        )
        # Not the profiles this run already moved off it.
        moved = [] if moved is None else moved
        users = tuple(
            u for u in facts.named_credential_users if u not in moved
        )
        moved.append(facts.profile)
        if users:
            _print_note((KeysNote.STAYS_FOR_USERS, (name, users)))
            return 0
        cleared = self.clear_old_copy(
            lambda client: remove_cli_keys(client, name)
        )
        subject = profile_subject(facts.profile)
        # With no daemon here the move still counts, so there's a way off an uninstalled one.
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

    def _daemon_setting_left(self, facts):
        try:
            daemon_setting = profile_keys.reread(facts).daemon_setting
        except ConfigParseError:
            return True
        # A credential_daemon tools refuse counts as left too.
        return (
            daemon_setting.name is not None or daemon_setting.error is not None
        )

    def remove_old_keys(self, facts, action):
        """Remove the plaintext keys as ``action.removals`` plans; returns the exit code."""
        rc = 0
        if action.removals.delete is not None:
            rc = self._remove(facts, action, action.removals.delete)
        for keep in action.removals.keeps:
            _print_note(keep.note)
        return rc

    def _remove(self, facts, action, delete):
        where = keys_where(facts.files[delete.file], delete.section)
        kept = self._why_keep(facts, action, delete)
        if isinstance(kept, PairGone):
            _print_error(keys_left_error(where, kept.why))
            return 1
        if kept is not None:
            _print_error(keys_kept_error(where, kept))
            return 1
        try:
            deletion.apply(self._writer, facts, delete)
        except (
            deletion.NotRemoved,
            OSError,
            UnicodeDecodeError,
        ) as e:
            return self.removal_failed(facts, delete, e)
        for note in (delete.note, *delete.also):
            uni_print(f'{keys_note(*note)}\n')
        return 0

    def removal_failed(self, facts, delete, error):
        """Hook: print why ``delete`` failed and return the exit code; subclasses may extend it."""
        where = keys_where(facts.files[delete.file], delete.section)
        _print_error(
            keys_not_removed_error(
                where, _not_removed(error), facts.files[delete.file]
            )
        )
        return 1

    def _why_keep(self, facts, action, delete):
        # Read the files again: the daemon setting must be where the session
        # reads it, and the keys to remove must be the ones the question named.
        try:
            now = profile_keys.reread(facts)
        except ConfigParseError as e:
            return reread_failed_reason(e)
        config_file = facts.files[profile_keys.CONFIG_FILE]
        if now.daemon_setting.name != action.name:
            return daemon_setting_not_read_reason(
                config_file, action.name, facts.profile
            )
        removes_from_config = delete.file == profile_keys.CONFIG_FILE
        if now.config_headers > 1 and removes_from_config:
            # An edit while the question waited added a second section; the
            # session may read either, so the config file's keys stay.
            return two_sections_reason(config_file, facts.profile)
        if (now.used_pair, now.source_users) != (
            facts.used_pair,
            facts.source_users,
        ):
            why = self.keys_changed_reason(facts, now)
            if not _pair_left(facts, now):
                return PairGone(why)
            return why
        return None

    def keys_changed_reason(self, facts, now):
        """Hook: why the keys stay when the files read ``now`` changed since
        ``facts``; subclasses may reword it."""
        if not _pair_left(facts, now):
            return KEYS_GONE_REASON
        return KEYS_CHANGED_REASON


@dataclasses.dataclass(frozen=True)
class PairGone:
    """A reason to remove nothing: the pair left the file it was in."""

    why: str


def _pair_left(facts, now):
    # Whether the profile still has a pair in the file the plan found it
    # in: a pair deleted or moved to the other file leaves nothing to keep.
    pair = now.used_pair
    return pair is not None and pair.file == facts.used_pair.file


def _config_section(facts):
    # The section as the config file has it, so a write doesn't add a second.
    return facts.config_section or profile_to_section(facts.profile)


def _not_in_files(facts, typed, keys):
    # Why the keys just written can't be used from the files yet, or None,
    # and whether the credentials file the session reads has them.
    try:
        now = profile_keys.reread(facts)
    except (ConfigParseError, UnicodeDecodeError) as e:
        return reread_failed_reason(e), True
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
        return (
            keys_not_written_reason(
                *_credentials_files(facts), facts.profile, keys
            ),
            False,
        )
    if typed.kind is TypedKind.PAIR:
        # An old session token left next to a long-term pair makes STS refuse it.
        token_left = any(
            name in pair.values for name in profile_keys.TOKEN_KEYS
        )
    else:
        # The session sends the token botocore reads, not always the new one.
        sent = pair.values.get(profile_keys.read_token_name(pair.values))
        token_left = sent != pair.values.get(SESSION_TOKEN_KEY)
    if token_left:
        return (
            keys_token_left_reason(
                keys_where(
                    facts.files[profile_keys.CREDENTIALS_FILE], pair.section
                )
            ),
            True,
        )
    return None, True


def _credentials_files(facts):
    # The credentials file the session reads, and where the write went if
    # that differs, else None: the writer doesn't expand environment variables.
    shown = facts.files[profile_keys.CREDENTIALS_FILE]
    read = os.path.abspath(facts.paths[profile_keys.CREDENTIALS_FILE])
    written = os.path.abspath(os.path.expanduser(shown))
    if read == written:
        return shown, None
    return read, written


def _not_removed(error):
    if not isinstance(error, deletion.NotRemoved):
        return error
    if error.other_case:
        return other_case_reason(error.other_case)
    if error.still_there:
        return still_there_reason(error.still_there)
    return UNEDITABLE_SECTION_REASON


def _print_error(message):
    uni_print(f'{message}\n', sys.stderr)


def _print_note(note):
    uni_print(f'{keys_note(*note)}\n', sys.stderr)


class KeysSet:
    """aws configure set's check for access keys on a profile in the daemon."""

    def __init__(self, session):
        self._session = session

    def refuse_in_daemon(self, profile_name, name, value):
        """Raise ``ConfigurationError`` when setting a key would need the daemon."""
        # One key can't make a pair to store, and a key in the files next
        # to credential_daemon would never be used.
        daemon_setting = credential_daemon_name(
            profile_name, self._session.full_config
        )
        if daemon_setting.error is not None:
            raise ConfigurationError(
                keys_error(
                    Refuse(
                        KeysErrorCode.BROKEN_DAEMON_SETTING,
                        (daemon_setting.error.message,),
                    ),
                    profile_name,
                )
            )
        if daemon_setting.name is not None and sso_keeps_daemon_setting(
            profile_keys.read(self._session, profile_name)
        ):
            # An SSO profile's daemon setting stays; the key goes to the files.
            return
        target = read_target(self._session, profile_name)
        decision = decide(target)
        if daemon_setting.name is None and _hides_saved_daemon(
            target, decision
        ):
            # decide() stops at an invalid variable before it reads the setting.
            raise_if_refused(decision)
        if (
            daemon_setting.name is None
            and decision.storage is not CredentialLocation.DAEMON
        ):
            return
        if daemon_setting.name is None and _files_once_set(
            self._session, profile_name, name, value
        ):
            # Refused only where aws configure would store the keys in the daemon.
            return
        raise ConfigurationError(
            keys_error(
                Refuse(KeysErrorCode.SET_REFUSED, (profile_name,)),
                profile_name,
            )
        )


def _files_once_set(session, profile_name, name, value):
    # Whether aws configure would write the keys to the files once ``name``
    # is set to ``value``. Each set is judged on its own.
    if not isinstance(value, str):
        return False
    if name == 'aws_security_token':
        name = SESSION_TOKEN_KEY
    facts = profile_keys.read(session, profile_name)
    if files_as_before(facts) or section_keeps_files(facts):
        return True
    section = facts.key_section
    token = value if name == SESSION_TOKEN_KEY else section.token
    if (
        name != ACCESS_KEY_ID_KEY
        and isinstance(section.key_id, dict)
        and not token
    ):
        # With no token, only the key ID (a nested section here) could tell.
        at = facts.key_id_at
        raise ConfigurationError(
            keys_error(
                Refuse(
                    KeysErrorCode.NOT_ONE_VALUE,
                    (
                        profile_name,
                        keys_where(facts.files[at.file], at.section),
                    ),
                ),
                profile_name,
            )
        )
    return typed_from(CONFIGURE, {name: value}, section).temporary


def _hides_saved_daemon(target, decision):
    # Whether an invalid AWS_CREDENTIAL_STORAGE refused ``decision`` for a
    # profile that saves credential_storage = daemon.
    if decision.refusal is None or target.env_raw is None:
        return False
    if target.saved_raw is None or target.sso_without_role_key is not None:
        return False
    saved = parse_storage(target.saved_raw, CREDENTIAL_STORAGE)
    return saved is CredentialLocation.DAEMON


class Saved:
    """Where a profile's typed keys went."""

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
        """The config values to write with the profile."""
        values = dict(self.plan.profile_values)
        if isinstance(self.action, Store):
            values[CREDENTIAL_DAEMON_KEY] = self.name
        # A move to files removes credential_daemon after the write.
        return values


class KeysImport(TypedKeys):
    """For aws configure import: stores each CSV row's keys in the daemon when its profile chose it."""

    def import_rows(self, credentials, prefix):
        """Decide where each row's keys go and store the daemon ones before any file is written."""
        store = KeysStore(self.client())
        rows = [self._row(store, prefix, row) for row in credentials]
        refusals = [row.refusal for row in rows if row.refusal is not None]
        refusals.extend(_more_than_once(rows))
        if refusals:
            # Any refused row stops the whole CSV before anything is sent.
            raise ConfigurationError(keys_import_refused(refusals))
        stores = [row for row in rows if row.to_daemon]
        # Replaces first, as they can wait for approval.
        stores.sort(key=lambda row: not row.replaces)
        plan = ImportPlan(rows)
        for index, row in enumerate(stores):
            applied = apply.store_then_set(
                store, self._writer, row.facts, row.action, row.typed
            )
            if not applied.ok:
                # What's done stays done; the message names the rest.
                not_done = [r.profile for r in stores[index:]]
                not_done.extend(r.profile for r in rows if not r.to_daemon)
                stopped = keys_import_stopped
                if applied.failed is apply.Step.DAEMON_SETTING_WRITE:
                    stopped = keys_import_daemon_setting_not_set
                raise ConfigurationError(
                    stopped(
                        applied.error, row.profile, plan.imported, not_done
                    )
                ) from applied.error
            rc = self._after_store(row.facts, row.action, row.line)
            plan.rc = max(plan.rc, rc)
            plan.imported.append(row.profile)
        return plan

    def write_rows(self, plan, write):
        """Write ``plan``'s other rows with ``write(credential)``; returns the exit code."""
        rows = [row for row in plan.rows if not row.to_daemon]
        ours = any(row.action is not None for row in plan.rows)
        rc = plan.rc
        moved = []
        for index, row in enumerate(rows):
            try:
                write(row.credential)
            except OSError as e:
                if not ours:
                    raise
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
        facts, _, action = self._decide(store, profile, typed, may_ask=False)
        row = _ImportRow(credential, profile, typed, facts, action)
        if isinstance(action, Refuse):
            row.refusal = keys_error(action, profile)
        elif isinstance(action, ToFiles) and typed.kind is TypedKind.TEMP:
            # Temporary keys with no session token would leave no usable keys.
            row.refusal = keys_import_temporary_move(profile)
        elif isinstance(action, ToFiles):
            try:
                refuse_shadowed_write(
                    self._session, profile, {CREDENTIAL_DAEMON_KEY: None}
                )
            except ShadowedWriteError as e:
                row.refusal = str(e)
        elif not isinstance(action, (Store, Replace, KeepFiles)):
            row.action = None
        return row


def _more_than_once(rows):
    # A profile twice, or two profiles sharing a credential: the daemon keeps
    # one pair. Only when a row isn't files as before.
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
    """One CSV row of aws configure import."""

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
        action = self.action
        if isinstance(action, Replace) and action.missing:
            return keys_stored_line(self.profile, action.device)
        if self.replaces:
            return keys_replaced_line(self.profile, action.device)
        return keys_stored_line(self.profile, action.device)


class ImportPlan:
    """What aws configure import does with its rows after ``import_rows``."""

    def __init__(self, rows):
        self.rows = rows
        self.imported = []
        self.rc = 0
