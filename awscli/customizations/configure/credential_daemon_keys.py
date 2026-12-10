# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""aws configure's part for the credential daemon."""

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
    keys_mode,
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
    TypedKind,
    typed_from,
)
from awscli.customizations.credential_daemon.messages import (
    KEYS_CHANGED_REASON,
    UNEDITABLE_SECTION_REASON,
    KeysErrorCode,
    keys_error,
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
    keys_where,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    credential_daemon_name,
    profile_or_default,
    read_target,
    refuse_shadowed_write,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    Storage,
    parse_storage,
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
        store = KeysStore(self.client())
        names = profile_keys.CredentialNames(
            store.rows,
            lambda name: profiles_naming(self._session, name, profile_name),
        )
        facts = profile_keys.read(self._session, profile_name, names)
        choice = None
        try:
            choice = self._choice(profile_name, keys_mode(facts, typed))
            action = keys_action(facts, typed, choice)
        except KeysStoreError as e:
            # The credential daemon's list, for a profile in it or a store,
            # didn't work: nothing is written.
            if facts.pointer.name is not None and isinstance(
                e.error, CredentialDaemonUnsupportedPlatformError
            ):
                # Such as Windows, for a profile with credential_daemon:
                # the refusal names the profile and how to use files, as
                # other commands' do. The list is only read after the
                # decision for such a profile, so choice is set.
                raise self.unavailable_here(choice.decision) from e
            raise ConfigurationError(keys_error(e, profile_name)) from e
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

    def _choice(self, profile_name, mode):
        # The profile's storage for ``mode``: its decision, else the
        # storage question's answer. None when there's no mode, so nothing
        # is asked when the outcome doesn't depend on it.
        if mode is None:
            return None
        decision = self._storage.decision_for(profile_name, mode)
        return self._storage.choose(decision)

    def _store(self, store, action, typed, region, profile_name):
        key_id = typed.key_id
        if isinstance(action, Store) and action.key_id is not None:
            # Only a new secret was typed: it goes with the profile's
            # current key ID (actions._one_key).
            key_id = action.key_id
        new = isinstance(action, Store) and not action.replaces
        if isinstance(action, Replace) and action.missing:
            new = True
        try:
            store.ready()
            if new:
                store.store_new(
                    action.name, key_id, typed.secret, region, action.device
                )
            else:
                store.replace(
                    action.name, key_id, typed.secret, region, action.device
                )
        except KeysStoreError as e:
            raise ConfigurationError(keys_error(e, profile_name)) from e

    def after_write(self, saved):
        """After the config write: the old keys' removal, and what the
        customer is told. Returns the command's exit code."""
        if saved is None:
            return 0
        rc = 0
        action = saved.action
        if isinstance(action, Store) and action.replaces:
            line = keys_replaced_line(saved.facts.profile, action.device)
            uni_print(f'{line}\n')
            rc = self._remove_old_keys(saved)
        elif isinstance(action, Store):
            uni_print(f'{self._storage.storage_line(saved.choice)}\n')
            rc = self._remove_old_keys(saved)
        elif isinstance(action, Replace):
            if action.missing:
                line = self._storage.storage_line(saved.choice)
            else:
                line = keys_replaced_line(saved.facts.profile, action.device)
            uni_print(f'{line}\n')
            if action.users:
                _print_note(
                    (KeysNote.SHARED_WITH, (action.name, action.users))
                )
            for keep in action.removals.keeps:
                _print_note(keep.note)
        elif isinstance(action, ToFiles):
            rc = self._move_back(saved.facts, action.name, saved.typed)
        elif isinstance(saved.action, KeepFiles):
            _print_note(saved.action.note)
        saved_line = self._storage.saved_line(saved.choice)
        if saved_line is not None:
            uni_print(f'{saved_line}\n')
        return rc

    def _move_back(self, facts, name, typed):
        # The keys are written to the files: the profile stops naming the
        # credential, then the old copy goes. Only once the credentials
        # file the session reads has them, so the profile isn't left with
        # no keys anywhere. For example, with
        # AWS_SHARED_CREDENTIALS_FILE='$HOME/.aws/credentials' the write
        # expands only ~, so the keys go to a literal $HOME folder under
        # the current one while the session reads the real file:
        # credential_daemon = keys.dev and keys.dev stay, the error says
        # where the keys went, and the command exits 1.
        why, in_files = _not_in_files(facts, typed)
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
            # When the new keys are in the file the session reads, such as
            # with an old aws_security_token left next to them, running aws
            # configure again with the same keys changes nothing: the
            # message says to remove credential_daemon by hand instead.
            config_file = (
                facts.files[profile_keys.CONFIG_FILE] if in_files else None
            )
            _print_error(keys_move_kept(facts.profile, name, why, config_file))
            return 1
        return self._move_to_files(facts, name)

    def _move_to_files(self, facts, name):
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
        users = facts.pointer_users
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

    def _remove_old_keys(self, saved):
        # The pointer is written, so the profile gets its credentials from
        # the credential daemon: the old keys can go. A failure says what's
        # left and exits 1, and the notes for what stays still print.
        removals = saved.action.removals
        rc = 0
        if removals.delete is not None:
            rc = self._remove(saved, removals.delete)
        for keep in removals.keeps:
            _print_note(keep.note)
        return rc

    def _remove(self, saved, delete):
        where = keys_where(saved.facts.files[delete.file], delete.section)
        kept = self._why_keep(saved, delete)
        if kept is not None:
            _print_error(keys_kept_error(where, kept))
            return 1
        try:
            deletion.apply(self._writer, saved.facts, delete)
        except (
            deletion.NotRemoved,
            OSError,
            UnicodeDecodeError,
        ) as e:
            # Such as a read-only file, or a section the writer can't
            # edit: the keys are stored and the profile points at them, so
            # only the removal is left.
            _print_error(keys_not_removed_error(where, _not_removed(e)))
            return 1
        for note in (delete.note, *delete.also):
            uni_print(f'{keys_note(*note)}\n')
        return 0

    def _why_keep(self, saved, delete):
        # Read the files again before removing anything. The pointer has
        # to be where the session reads it: with AWS_CONFIG_FILE set to
        # $HOME/.aws/config, aws configure writes to a literal $HOME
        # folder, the session reads the real file, and removing the old
        # keys would leave the profile with no credentials. And the keys
        # to remove are the ones the question named: an edit while it
        # waited, such as another profile now naming this one as its
        # source_profile, which the question didn't name, keeps them.
        facts, action = saved.facts, saved.action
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
        removes_from_config = delete.file == profile_keys.CONFIG_FILE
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


def _not_in_files(facts, typed, keys='the new keys'):
    # Why the keys just written for the profile (``typed``) can't be used
    # from the files yet, or None, and whether the credentials file the
    # session reads has them. ``keys`` names them in the reason.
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
        # An old session token next to a new long-term pair, which the
        # write didn't remove, such as aws_security_token, which aws
        # configure leaves: the profile would send it with the new keys,
        # and STS refuses them.
        token_left = any(
            name in pair.values for name in profile_keys.TOKEN_KEYS
        )
    else:
        # Temporary keys: the session sends the first token in
        # TOKEN_READ_ORDER, but aws configure writes and shows only
        # aws_session_token. For example, an old aws_security_token = old
        # next to aws_session_token = new is the one sent.
        sent = next(
            (
                pair.values[name]
                for name in profile_keys.TOKEN_READ_ORDER
                if name in pair.values
            ),
            None,
        )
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
    # The reason for a deletion.NotRemoved, or the file error itself.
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
    """aws configure set's check for access keys on a profile in the
    credential daemon."""

    def __init__(self, session):
        self._session = session

    def refuse_in_daemon(self, profile_name, name, value):
        """Raise ``ConfigurationError`` when setting ``name`` (one of the
        key settings) to ``value`` on ``profile_name`` would need its keys
        in the credential daemon."""
        # One key at a time can't make a pair to store, and a key written to
        # the files next to credential_daemon would never be used. For
        # example, with [profile dev] credential_daemon = keys.dev, aws
        # configure set aws_access_key_id AKIA... --profile dev is refused,
        # and so it is with credential_storage = daemon and no pointer yet.
        # A profile with no storage setting, or an invalid saved one, writes
        # as before: aws configure set checks no storage setting's value.
        pointer = credential_daemon_name(
            profile_name, self._session.full_config
        )
        if pointer.error is not None:
            # A credential_daemon tools refuse fails with their error, as
            # aws configure does: keys written next to it wouldn't be used
            # either. For example, with credential_daemon = my keys,
            # 'The credential_daemon "my keys" in profile "dev" is not
            # valid. ...' rather than a pointer to aws configure, which
            # would ask for both keys and then fail the same way.
            raise ConfigurationError(
                keys_error(
                    Refuse(
                        KeysErrorCode.BROKEN_POINTER,
                        (pointer.error.message,),
                    ),
                    profile_name,
                )
            )
        target = read_target(self._session, profile_name)
        decision = decide(target)
        if pointer.name is None and _hides_saved_daemon(target, decision):
            # decide() stops at an invalid variable before it reads the
            # setting. For example, with credential_storage = daemon in
            # [profile dev] and AWS_CREDENTIAL_STORAGE=deamon, the key would
            # go to ~/.aws/credentials, unused once the typo is fixed. So
            # it's refused with the typo, as aws configure refuses it.
            raise_if_refused(decision)
        if pointer.name is None and decision.storage is not Storage.DAEMON:
            return
        if pointer.name is None and _files_once_set(
            self._session, profile_name, name, value
        ):
            # Refused only where aws configure would store the keys in the
            # credential daemon: with no credential_daemon yet, it writes
            # temporary keys to the files whatever the storage says, and
            # any keys of a profile with role_arn or two sections. For
            # example, with credential_storage = daemon in [profile dev],
            # 'aws configure set aws_session_token tok --profile dev' writes
            # ~/.aws/credentials [dev], as 'aws configure --profile dev'
            # would. So do a key ID or secret typed where the keys botocore
            # reads have a token, and an ASIA key ID. Scripts that write STS credentials
            # this way keep working.
            return
        raise ConfigurationError(
            keys_error(
                Refuse(KeysErrorCode.SET_REFUSED, (profile_name,)),
                profile_name,
            )
        )


def _files_once_set(session, profile_name, name, value):
    # Whether aws configure would write the keys to the files once
    # ``name`` is set to ``value``: a profile it keeps on files
    # (files_as_before), or temporary keys as it decides them for the same
    # value typed (typed_from): a token under either name, an ASIA key ID,
    # or a key typed where the section botocore reads the keys from now
    # has a token. Each set is judged on its own, so a script that sets
    # the secret of new STS keys before their token or key ID is refused;
    # setting the token first works.
    if not isinstance(value, str):
        return False
    if name == 'aws_security_token':
        name = SESSION_TOKEN_KEY
    facts = profile_keys.read(session, profile_name)
    if files_as_before(facts):
        return True
    return typed_from(CONFIGURE, {name: value}, facts.key_section).temporary


def _hides_saved_daemon(target, decision):
    # Whether an invalid AWS_CREDENTIAL_STORAGE refused ``decision`` for a
    # profile that saves credential_storage = daemon. Tools use the files
    # for an SSO profile with no account and no role, whatever it saves.
    if decision.refusal is None or target.env_raw is None:
        return False
    if target.saved_raw is None or target.sso_without_role_key is not None:
        return False
    saved = parse_storage(target.saved_raw, CREDENTIAL_STORAGE)
    return saved is Storage.DAEMON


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
