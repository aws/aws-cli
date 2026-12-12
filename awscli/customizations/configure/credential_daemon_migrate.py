# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""aws configure migrate-to-credential-daemon's part for the credential
daemon."""

import dataclasses
import os
import sys

from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY
from botocore.credential_daemon.text import strip_control_characters
from botocore.exceptions import (
    ConfigParseError,
    CredentialDaemonError,
    ProfileNotFound,
)

from awscli.customizations.configure.credential_daemon_keys import TypedKeys
from awscli.customizations.credential_daemon.keys import apply, profile_keys
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
)
from awscli.customizations.credential_daemon.keys.store import (
    KeysDaemonDown,
    KeysStore,
    KeysStoreError,
    Removal,
    ReplaceApprovalNeeded,
    remove_cli_keys,
)
from awscli.customizations.credential_daemon.messages import (
    DAEMON_UNAVAILABLE_ERRORS,
    KEYS_CHANGED_REASON,
    MIGRATE_KEYS_CHANGED_REASON,
    MIGRATE_NOTHING_MOVED,
    MigrateErrorCode,
    keys_error,
    migrate_error,
    print_preview_notice,
    refusal_error,
    sso_without_role_reason,
)
from awscli.customizations.credential_daemon.migrate import eligibility
from awscli.customizations.credential_daemon.migrate.eligibility import (
    Done,
    Move,
    Outcome,
)
from awscli.customizations.credential_daemon.sessions import profiles_naming
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.ask import (
    Choice,
    CredentialStorage,
    in_a_terminal,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    ShadowedWriteError,
    decide_profile,
    refuse_shadowed_write,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE_ENV_VAR,
    Kind,
    Mode,
    Source,
    Storage,
    parse_storage,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.prompts import yes_no_choice
from awscli.customizations.utils import uni_print

# The storage decision each profile is checked with: the keys' kind, with
# no question, since running the command is the customer's answer.
_MODE = Mode(kind=Kind.STATIC_KEYS, may_ask=False)


class MoveFailed(ConfigurationError):
    """A move that didn't happen: nothing points at the keys, and the
    files are as they were. ``stopped``, when set, says why no later move
    can work either (a phrase, such as that the credential daemon stopped
    answering)."""

    def __init__(self, message, stopped=None):
        super().__init__(message)
        self.stopped = stopped


@dataclasses.dataclass
class MigrateRow:
    """One profile of a run: its ``facts`` (``profile_keys.KeyFacts``),
    and either ``done`` (``eligibility.Done``), when it isn't moved, or
    ``move`` (``eligibility.Move``) and the ``typed`` pair it stores."""

    profile: str
    facts: object = None
    done: Done = None
    move: Move = None
    typed: object = None


@dataclasses.dataclass
class MigratePlan:
    """The ``rows`` (``MigrateRow``) of a run, in the order asked, and the
    ``store`` (``KeysStore``) their moves use."""

    rows: list
    store: KeysStore = None

    @property
    def moves(self):
        return [row for row in self.rows if row.move is not None]

    @property
    def done(self):
        return [row.done for row in self.rows if row.done is not None]


class KeysMigrate(TypedKeys):
    """Moves the access keys a profile has in the files into the
    credential daemon, with the store, pointer and removal rules aws
    configure uses for typed keys. Nothing is asked about storage: running
    the command is the answer."""

    def __init__(
        self,
        session,
        storage=None,
        client=None,
        writer=None,
        environ=None,
        in_terminal=None,
        ask=None,
    ):
        self._environ = os.environ if environ is None else environ
        storage = storage or CredentialStorage(session, environ=self._environ)
        super().__init__(session, storage, client, writer)
        self._in_terminal = in_terminal or in_a_terminal
        self._ask = ask or yes_no_choice

    def plan(self, profiles, named=True):
        """The ``MigratePlan`` for ``profiles``, before anything is
        stored or written: the one profile the customer ``named``, or
        every profile. Raises ``ConfigurationError`` when the run can't
        start: the files can't be read, AWS_CREDENTIAL_STORAGE refuses, or
        the credential daemon doesn't answer."""
        try:
            return self._plan(profiles, named)
        except (ConfigParseError, UnicodeDecodeError) as e:
            # Such as a config file the session can't parse: nothing is
            # read from the credential daemon or written.
            raise ConfigurationError(
                migrate_error(MigrateErrorCode.FILES_UNREADABLE, e)
            ) from e

    def _plan(self, profiles, named):
        self._refuse_storage_env()
        known = self._session.available_profiles
        rows = []
        for profile in profiles:
            facts = profile_keys.read(self._session, profile)
            decision = decide_profile(
                self._session, profile, self._environ, _MODE
            )
            checked = eligibility.check_files(
                facts, decision, profile in known, named
            )
            row = MigrateRow(profile, facts)
            if isinstance(checked, Done):
                row.done = checked
            rows.append(row)
        plan = MigratePlan(rows)
        listed = [row for row in rows if row.done is None]
        if not listed:
            # Nothing can move, so the credential daemon isn't called.
            return plan
        plan.store = KeysStore(self.client())
        try:
            plan.store.rows()
        except KeysStoreError as e:
            raise ConfigurationError(
                migrate_error(MigrateErrorCode.DAEMON_DOWN, e.error)
            ) from e
        for row in listed:
            self._plan_row(plan.store, row)
        return plan

    def _refuse_storage_env(self):
        # Once for the run, before any file or daemon is read for a
        # profile: the variable decides for every profile, and a typo or
        # file refuses them all.
        raw = self._environ.get(CREDENTIAL_STORAGE_ENV_VAR)
        if raw is None:
            return
        storage = parse_storage(raw, CREDENTIAL_STORAGE_ENV_VAR)
        if not isinstance(storage, Storage):
            raise refusal_error(storage)
        if storage is Storage.FILE:
            raise ConfigurationError(
                migrate_error(MigrateErrorCode.STORAGE_ENV_FILE)
            )

    def _plan_row(self, store, row):
        names = profile_keys.CredentialNames(
            store.rows,
            lambda name: profiles_naming(self._session, name, row.profile),
        )
        facts = dataclasses.replace(row.facts, names=names)
        listed = eligibility.check_listed(facts)
        if isinstance(listed, Done):
            row.done = listed
            return
        # Keys' own decision for the pair, as if the customer had typed it
        # and chosen the credential daemon: the same store, replace and
        # removal rules as aws configure.
        facts, _, action = self._decide(
            store,
            row.profile,
            listed.typed,
            may_ask=False,
        )
        row.facts = facts
        outcome = eligibility.outcome_of(facts, action)
        if isinstance(outcome, Done):
            row.done = outcome
            return
        try:
            # A guard before anything is stored: with credential_daemon in
            # the credentials file's [ci], a pointer in the config file
            # wouldn't be the one the session reads. Such a profile has a
            # pointer, so its keys are never a plain Store today; this
            # keeps a later rule change from writing a pointer the session
            # ignores.
            refuse_shadowed_write(
                self._session,
                row.profile,
                {CREDENTIAL_DAEMON_KEY: outcome.action.name},
            )
        except ShadowedWriteError as e:
            row.done = Done(Outcome.CANT_MOVE, (row.profile, str(e)))
            return
        row.move = outcome
        row.typed = listed.typed

    def _choice(self, profile_name, mode, may_ask=False):
        # The run is the customer's answer: the profile's storage is the
        # credential daemon for this store, whatever its decision says,
        # and nothing is asked or saved. Refusals and credential_storage
        # = file were already reported for the profile (check_files), so
        # the decision here doesn't refuse.
        if mode is None:
            return None
        decision = self._storage.decision_for(
            profile_name, dataclasses.replace(mode, may_ask=False)
        )
        if decision.storage is Storage.DAEMON:
            return Choice(decision, decision.storage, decision.source)
        return Choice(decision, Storage.DAEMON, Source.NEW_ANSWER)

    def done_text(self, done):
        """The line or error for a profile that isn't moved."""
        return _done_text(done)

    def in_terminal(self):
        """Whether the command can ask the customer: stdin and stdout are
        both a terminal."""
        return self._in_terminal()

    def print_plan(self, plan, preview=True):
        """The preview notice, unless already printed (``preview``
        False), then what the moves will do. Nothing when no profile
        moves: a profile that's refused, or fine as it is, prints only its
        own line."""
        moves = plan.moves
        if not moves:
            return
        if preview:
            # Once per run, before the plan, with --yes and with no
            # terminal too: the customer chose to use the credential
            # daemon.
            print_preview_notice()
        out = [lines.migrate_question([row.profile for row in moves])]
        for row in moves:
            out.extend(_plan_lines(row))
        out.append(
            lines.migrate_warning(moves[0].facts.files[CREDENTIALS_FILE])
        )
        uni_print('\n'.join(out) + '\n')

    def confirm(self, plan, yes):
        """Whether the moves go ahead: ``yes`` (``--yes``), or the
        customer's answer in a terminal. Raises ``ConfigurationError`` with
        no terminal and no ``--yes``, and ``KeyboardInterrupt`` for Ctrl-C
        or Ctrl-D."""
        if yes:
            return True
        if not self.in_terminal():
            # A script never removes plaintext keys without saying so:
            # --yes is the consent.
            raise ConfigurationError(
                migrate_error(MigrateErrorCode.NO_TERMINAL)
            )
        try:
            return self._ask('Continue? [Y/n] ', default=True)
        except EOFError:
            # Ctrl-D stops the command as Ctrl-C does (exit 130), before
            # anything is stored.
            raise KeyboardInterrupt from None

    def run(self, plan):
        """Move each profile of ``plan``. Returns the exit code."""
        rc = 0
        for row in plan.moves:
            rc = max(rc, self.move(plan.store, row))
        return rc

    def one_per_name(self, plan):
        """Keep one move per credential name in ``plan``: two profiles
        whose keys would go to the same name, such as me@corp and the
        profile its name is shortened to, would have the second store
        replace the first profile's keys after its plaintext copy is
        gone. The first keeps its move; the others aren't moved. Run it
        on the profiles the run moves, after the list if there is one,
        so a profile is refused only for one that really moves too."""
        first = {}
        for row in plan.moves:
            name = row.move.action.name
            if name in first:
                why = lines.migrate_shared_name_reason(
                    row.profile, name, first[name]
                )
                row.done = Done(Outcome.CANT_MOVE, (row.profile, why))
                row.move = None
                row.typed = None
            else:
                first[name] = row.profile

    def print_not_moved(self, plan):
        """A line for each profile of a run over every profile that isn't
        moved, except those with no keys in the files: the ones to fix
        first, on stderr, then the ones fine as they are."""
        shown = [done for done in plan.done if not done.quiet]
        # sorted() keeps the profile order within each group.
        for done in sorted(shown, key=lambda done: not done.fails_a_run):
            text = _done_text(done)
            if done.fails:
                text = lines.migrate_not_moved_line(_for_one_of_many(text))
            uni_print(f'{text}\n', sys.stderr if done.fails_a_run else None)
            for note in done.notes:
                uni_print(f"{lines.note_line(*note)}\n", sys.stderr)

    def run_all(self, plan):
        """Move each profile of a run over every profile, carrying on past
        a profile that doesn't move, then say how many moved. Returns the
        exit code."""
        # Replaces first, as aws configure import does: those are the
        # moves that can wait for the credential daemon's approval, so a
        # run stopped while one waits has tried them. For example, with
        # keys.ci2 left by an earlier run, ci2 goes first and waits; ci
        # still moves.
        rows = sorted(plan.moves, key=lambda row: not row.move.action.replaces)
        moves = []
        for index, row in enumerate(rows):
            try:
                moves.append(self.move(plan.store, row))
            except MoveFailed as e:
                moves.append(253)
                # The profile is named: the error alone may not say which
                # one, such as a config file that can't be written.
                text = lines.migrate_move_failed_line(
                    row.profile, _for_one_of_many(str(e))
                )
                uni_print(f'{text}\n', sys.stderr)
                rest = [later.profile for later in rows[index + 1 :]]
                if e.stopped is not None and rest:
                    # Every later move would fail the same way, so none
                    # is tried; each is named for the next run.
                    uni_print(
                        f'{lines.migrate_stopped_line(rest, e.stopped)}\n',
                        sys.stderr,
                    )
                    moves.extend(253 for _ in rest)
                if e.stopped is not None:
                    break
        moved = sum(1 for rc in moves if rc != 253)
        if moved:
            uni_print(f'{lines.migrate_summary(moved)}\n')
        else:
            uni_print(f'{MIGRATE_NOTHING_MOVED}\n')
        return eligibility.exit_for(plan.done, moves)

    def move(self, store, row):
        """Store ``row``'s pair, check the credential daemon gets
        credentials with it, point the profile at it, then remove the
        plaintext copy as planned. Returns the exit code; raises
        ``ConfigurationError`` when nothing was moved."""
        action = row.move.action
        try:
            applied = apply.store_then_point(
                store,
                self._writer,
                row.facts,
                action,
                row.typed,
                check=self._read_back(action.name),
            )
        except UnicodeDecodeError as e:
            # The pointer write reads the config file first: one edited
            # into bytes that aren't UTF-8 since the plan fails there, after
            # the store and the read-back. As a write that fails: the new
            # store is removed again and the files are as they were.
            applied = apply.Applied(apply.Step.POINTER_WRITE, e)
        if not applied.ok:
            raise MoveFailed(*self._not_moved(row, applied))
        uni_print(
            lines.migrate_moved_line(
                row.profile,
                row.facts.files[CONFIG_FILE],
                row.move.added_section,
            )
            + '\n'
        )
        return self._remove_old_keys(
            row.facts,
            dataclasses.replace(action, removals=row.move.removals),
        )

    def _read_back(self, name):
        # The keys are deleted from the files only once the credential
        # daemon has given credentials with them: unlike aws configure,
        # this command removes keys the customer didn't just type, and
        # the credential daemon doesn't check keys when it stores them.
        # For example, aws-cn keys with no region set are stored for
        # us-east-1, where STS refuses them: the files keep them.
        def check():
            try:
                self.client().get_credentials(name)
            except CredentialDaemonError as e:
                raise apply.CheckFailed(e) from e

        return check

    def _not_moved(self, row, applied):
        # Nothing points at the keys yet, so a new store is removed again
        # and the files are as they were. Returns the message, and why no
        # later move of the run can work either, if that's so.
        name = row.move.action.name
        error = applied.error
        if applied.failed is apply.Step.STORE:
            if isinstance(error, ReplaceApprovalNeeded):
                text = migrate_error(
                    MigrateErrorCode.REPLACE_APPROVAL, error.error
                )
                return text, None
            stopped = None
            if isinstance(error, KeysDaemonDown):
                stopped = lines.MIGRATE_DAEMON_GONE
            return keys_error(error, row.profile), stopped
        left = self._undo(name)
        if applied.failed is apply.Step.CHECK:
            text = migrate_error(
                MigrateErrorCode.READ_BACK_FAILED,
                row.profile,
                name,
                error,
                left,
            )
            stopped = None
            if left and isinstance(error, DAEMON_UNAVAILABLE_ERRORS):
                # The read-back and then the undo both couldn't reach the
                # credential daemon. A read-back that only timed out, such
                # as a slow STS reply for one region, is that profile's
                # own failure: the undo still works, and the run goes on.
                stopped = lines.MIGRATE_DAEMON_GONE
            return text, stopped
        text = migrate_error(
            MigrateErrorCode.POINTER_NOT_WRITTEN, name, error, left
        )
        # Every later move writes the same config file, so it would store
        # keys, check them and remove them again for nothing.
        return text, lines.migrate_config_unwritable(
            row.facts.files[CONFIG_FILE]
        )

    def _undo(self, name):
        # Remove the keys just stored, which no profile names. Returns
        # whether they may still be there. For a replace of keys an
        # earlier run left, the old copy goes too: no profile named it,
        # and the files still have the keys. If the removal waits for an
        # approval or fails, a later run finds the leftover and replaces
        # it.
        try:
            removal = remove_cli_keys(self.client(), name)
        except CredentialDaemonError:
            return True
        return removal is Removal.KEPT

    def _why_keep(self, facts, action, delete):
        # Keys' own re-read before the removal, with its reason worded
        # for this command: a pair edited since the plan stays.
        why = super()._why_keep(facts, action, delete)
        if why == KEYS_CHANGED_REASON:
            return MIGRATE_KEYS_CHANGED_REASON
        return why

    def _remove_old_keys(self, facts, action):
        # As keys' own, but a keep may be this command's own note
        # (lines.MigrateNote), so each keep prints through note_line.
        rc = 0
        if action.removals.delete is not None:
            rc = self._remove(facts, action, action.removals.delete)
        for keep in action.removals.keeps:
            uni_print(f'{lines.note_line(*keep.note)}\n', sys.stderr)
        return rc


def _for_one_of_many(text):
    # A profile's own text says "Nothing was moved." for a run that moves
    # only it. In a run over every profile, others may have moved, so the
    # sentence goes: the line already starts with "Not moved:". For
    # example, "Profile 'dev' uses role_arn, so the AWS CLI doesn't use
    # its keys." rather than "... Nothing was moved.". The sentence may
    # start a line, as after the credential daemon's approval
    # instructions.
    text = text.replace(f'{MIGRATE_NOTHING_MOVED} ', '')
    return text.replace(f' {MIGRATE_NOTHING_MOVED}', '')


def _plan_lines(row):
    facts, move = row.facts, row.move
    removals = move.removals
    out = []
    if move.action.replaces:
        # The credential daemon asks for approval to replace the keys only
        # when the new keys belong to another IAM user, the region changed,
        # or it has no record of whose the stored keys are. For example, a
        # run cut off after it stored keys.ci leaves the same user's keys,
        # so the next run replaces them with no approval. Keys stored
        # before the credential daemon recorded the user still ask, so the
        # line says "may".
        out.append(lines.migrate_replace_line(move.action.name))
    if removals.delete is not None:
        delete = removals.delete
        where = lines.keys_where(facts.files[delete.file], delete.section)
        out.append(lines.migrate_keys_line(row.profile, where, removed=True))
        for code, args in delete.also:
            if code is lines.KeysNote.SOURCE_USERS_SERVED:
                # Profiles that assume a role with these keys don't keep
                # them in the files, as with aws configure: the CLI gets
                # their source credentials through the moved profile's
                # credential_daemon, so the plan names them and the keys
                # still go. For example, with
                #   [profile admin]
                #   role_arn = arn:aws:iam::111122223333:role/Admin
                #   source_profile = ci
                # the plan says
                #   Profile 'admin' uses these keys through source_profile
                #   and will get them from the credential daemon too.
                # Keeping them would leave a second copy whose edits the
                # CLI silently ignores.
                out.append(lines.migrate_source_users_line(*args))
    for keep in removals.keeps:
        line = _keep_line(row.profile, keep.note)
        if line is not None:
            out.append(line)
    if move.added_section is not None:
        out.append(
            lines.migrate_section_line(
                row.profile, facts.files[CONFIG_FILE], move.added_section
            )
        )
    return out


def _keep_line(profile, note):
    # The plan names the used pair's keep; keys' notes for pieces the CLI
    # doesn't use print after the move, as aws configure prints them.
    code, args = note
    if code is lines.MigrateNote.KEPT_UNEDITABLE:
        (where,) = args
        return lines.migrate_keys_line(
            profile,
            where,
            removed=False,
            kept_because=lines.MIGRATE_UNEDITABLE_REASON,
        )
    return None


def _not_found(profile):
    return str(ProfileNotFound(profile=strip_control_characters(profile)))


def _cant_move(profile, why=None):
    if why is None:
        why = (
            f"Profile '{strip_control_characters(profile)}' can't be moved "
            'by this command'
        )
    return migrate_error(MigrateErrorCode.NOT_MOVED, why)


def _keys_refused(action, profile):
    return migrate_error(
        MigrateErrorCode.NOT_MOVED, keys_error(action, profile)
    )


def _sso_without_role(profile, key):
    return f'{sso_without_role_reason(profile, key)} {MIGRATE_NOTHING_MOVED}'


def _done_text(done):
    code = _ERROR_CODES.get(done.outcome)
    if code is not None:
        return migrate_error(code, *done.args)
    return _DONE_TEXTS[done.outcome](*done.args)


# Outcomes whose text is a migrate_error with the outcome's own args.
_ERROR_CODES = {
    Outcome.TWO_SECTIONS: MigrateErrorCode.TWO_SECTIONS,
    Outcome.SPLIT_PAIR: MigrateErrorCode.SPLIT_PAIR,
    Outcome.FILE_STORAGE: MigrateErrorCode.FILE_STORAGE,
    Outcome.POINTS_AT_NOTHING: MigrateErrorCode.POINTS_AT_NOTHING,
    Outcome.OTHER_SOURCE: MigrateErrorCode.OTHER_SOURCE,
    Outcome.TEMPORARY: MigrateErrorCode.TEMPORARY,
    Outcome.MFA_NOT_YET: MigrateErrorCode.MFA_NOT_YET,
    Outcome.REPLACE_MISSING_NOT_YET: MigrateErrorCode.REPLACE_MISSING_NOT_YET,
}

_DONE_TEXTS = {
    Outcome.NO_PROFILE: _not_found,
    Outcome.NO_KEYS: lines.migrate_no_keys_line,
    # The config error every tool gives for it, as is.
    Outcome.BROKEN_POINTER: str,
    Outcome.REFUSED: lambda refusal: str(refusal_error(refusal)),
    Outcome.SSO_WITHOUT_ROLE: _sso_without_role,
    Outcome.ALREADY: lines.migrate_already_line,
    Outcome.SIGNS_IN: lines.migrate_signs_in_line,
    Outcome.OTHER_KEYS: lines.migrate_other_keys_line,
    Outcome.KEYS_REFUSED: _keys_refused,
    Outcome.CANT_MOVE: _cant_move,
}
