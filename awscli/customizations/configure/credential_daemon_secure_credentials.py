# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Moves profiles' access keys from the files into the credential daemon."""

import dataclasses
import errno
import os
import sys

from botocore.credential_daemon.text import strip_control_characters
from botocore.exceptions import (
    ConfigParseError,
    CredentialDaemonError,
    CredentialDaemonProviderRefusedError,
    CredentialDaemonProviderUnavailableError,
    ProfileNotFound,
)

from awscli.customizations.configure.credential_daemon_keys import TypedKeys
from awscli.customizations.credential_daemon.advice import (
    refused_keys_advice,
)
from awscli.customizations.credential_daemon.keys import apply, profile_keys
from awscli.customizations.credential_daemon.keys.actions import keys_action
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
)
from awscli.customizations.credential_daemon.keys.store import (
    KeysDaemonDown,
    KeysStore,
    KeysStoreError,
    ReplaceApprovalNeeded,
)
from awscli.customizations.credential_daemon.messages import (
    SECURE_KEYS_CHANGED_REASON,
    SECURE_NOTHING_MOVED,
    UNEDITABLE_SECTION_REASON,
    SecureErrorCode,
    keys_error,
    print_preview_notice,
    refusal_error,
    secure_error,
    secure_keys_error,
    secure_nothing_moved,
    secure_pair_changed_reason,
    secure_removal_partly_written,
    sso_without_role_reason,
)
from awscli.customizations.credential_daemon.secure_credentials import (
    eligibility,
)
from awscli.customizations.credential_daemon.secure_credentials.eligibility import (
    Done,
    KeysMove,
    Outcome,
)
from awscli.customizations.credential_daemon.sessions import profiles_naming
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.ask import (
    Choice,
    CredentialStorage,
    stdin_and_stdout_are_terminals,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    decide_profile,
)
from awscli.customizations.credential_daemon.storage.setting import env_raw
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE_ENV_VAR,
    CredentialLocation,
    StorageContext,
    StorageDecisionSource,
    StorageQuestionKind,
    parse_storage,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.prompts import yes_no_choice
from awscli.customizations.utils import uni_print

# The storage decision each profile is checked with: the keys' kind, with
# no question, since running the command is the customer's answer.
_MODE = StorageContext(kind=StorageQuestionKind.STATIC_KEYS, may_ask=False)


class MoveFailed(ConfigurationError):
    """A move that didn't happen. ``in_a_run`` is the message for a run
    over every profile, which doesn't say nothing was moved. ``stopped``,
    when set, says why no later move can work either."""

    def __init__(self, message, in_a_run, stopped=None, stored=False):
        super().__init__(message)
        self.in_a_run = in_a_run
        self.stopped = stopped
        # Whether the profile's keys stay stored in the credential daemon.
        self.stored = stored


@dataclasses.dataclass
class SecureCredentialsRow:
    """One profile of a run: its ``facts`` (``profile_keys.KeyFacts``),
    its storage ``decision``, and either ``done`` (``eligibility.Done``),
    when it isn't moved, or ``move`` (``eligibility.KeysMove``) and the
    ``typed`` pair it stores."""

    profile: str
    facts: object = None
    decision: object = None
    done: Done = None
    move: KeysMove = None
    typed: object = None


@dataclasses.dataclass
class SecureCredentialsPlan:
    """The ``rows`` (``SecureCredentialsRow``) of a run, in the order
    asked, and the ``store`` (``KeysStore``) their moves use."""

    rows: list
    store: KeysStore = None
    # The error to raise once the rows the files decided are said, when
    # a run over every profile can't reach the credential daemon.
    daemon_down: ConfigurationError = None

    @property
    def moves(self):
        return [row for row in self.rows if row.move is not None]

    @property
    def done(self):
        return [row.done for row in self.rows if row.done is not None]


class KeysSecureCredentials(TypedKeys):
    """Moves the access keys a profile has in the files into the
    credential daemon, with aws configure's store and removal rules."""

    def __init__(
        self, session, in_terminal=None, ask=None, client=None, writer=None
    ):
        self._environ = os.environ
        super().__init__(
            session,
            CredentialStorage(
                session,
                environ=self._environ,
                is_tty=in_terminal or stdin_and_stdout_are_terminals,
                ask=ask or yes_no_choice,
            ),
            client=client,
            writer=writer,
        )
        # The files removals of this run couldn't write, as shown.
        self._unwritable = set()

    def plan(self, profiles, named=True):
        """The ``SecureCredentialsPlan`` for ``profiles``, before anything is
        stored or written: the one profile the customer ``named``, or
        every profile. Raises ``ConfigurationError`` when the run can't
        start: the files can't be read, AWS_CREDENTIAL_STORAGE refuses, or
        the credential daemon doesn't answer for the profile named."""
        try:
            return self._plan(profiles, named)
        except (ConfigParseError, UnicodeDecodeError, OSError) as e:
            # Such as a config file that can't be parsed or read: nothing is
            # stored or written.
            raise ConfigurationError(
                secure_error(SecureErrorCode.FILES_UNREADABLE, e)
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
                facts, decision, known=profile in known, named=named
            )
            row = SecureCredentialsRow(profile, facts, decision=decision)
            if isinstance(checked, Done):
                row.done = checked
            rows.append(row)
        plan = SecureCredentialsPlan(rows)
        listed = [row for row in rows if row.done is None]
        if not listed:
            # Nothing can move, so the credential daemon isn't called.
            return plan
        plan.store = KeysStore(self.client())
        try:
            plan.store.rows()
        except KeysStoreError as e:
            error = ConfigurationError(
                secure_error(SecureErrorCode.DAEMON_DOWN, e.error)
            )
            if named:
                raise error from e
            plan.daemon_down = error
            return plan
        for row in listed:
            self._plan_row(plan.store, row)
        return plan

    def _refuse_storage_env(self):
        # Once, before any profile is read: the variable decides for every
        # profile.
        raw = env_raw(self._environ)
        if raw is None:
            return
        storage = parse_storage(raw, CREDENTIAL_STORAGE_ENV_VAR)
        if not isinstance(storage, CredentialLocation):
            raise refusal_error(storage)
        if storage is CredentialLocation.FILE:
            raise ConfigurationError(
                secure_error(SecureErrorCode.STORAGE_ENV_FILE)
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
        # Keys' own action for the pair, as if the customer had typed it
        # and chosen the credential daemon, from the plan's one read.
        action = keys_action(facts, listed.typed, _daemon_choice(row.decision))
        row.facts = facts
        outcome = eligibility.outcome_of(facts, action)
        if isinstance(outcome, Done):
            row.done = outcome
            return
        row.move = outcome
        row.typed = listed.typed

    def done_text(self, done):
        """The line or error for a profile that isn't moved."""
        return _done_text(done)

    def in_terminal(self):
        """Whether the command can ask the customer: stdin and stdout are
        both a terminal."""
        return self.storage.in_a_terminal()

    def print_plan(self, plan, notice=True, warning=True):
        """The preview notice, unless already printed (``notice`` False),
        then what the moves will do, then the warnings, unless already
        printed (``warning`` False). Nothing when no profile moves: a
        profile that's refused, or fine as it is, prints only its own
        line."""
        moves = plan.moves
        if not moves:
            return
        if notice:
            # With --yes and with no terminal too: the customer chose to
            # use the credential daemon.
            print_preview_notice()
        out = [lines.secure_question([row.profile for row in moves])]
        for row in moves:
            out.extend(_plan_lines(row))
        if warning:
            out.append(lines.secure_warning(len(moves)))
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
            raise ConfigurationError(secure_error(SecureErrorCode.NO_TERMINAL))
        # Ctrl-D stops the command (exit 130) before anything is stored.
        return self.storage.confirm('Continue? [Y/n] ', default=True)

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
                why = lines.secure_shared_name_reason(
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
        shown = [row for row in plan.rows if row.done and not row.done.quiet]
        # sorted() keeps the profile order within each group.
        for row in sorted(shown, key=lambda row: not row.done.fails_a_run):
            done = row.done
            text = _done_text(done, nothing_moved=False)
            if done.fails:
                text = lines.secure_not_moved_line([row.profile], text)
            uni_print(f'{text}\n', sys.stderr if done.fails_a_run else None)
            for note in done.notes:
                uni_print(f'{lines.keys_note(*note)}\n', sys.stderr)

    def run_all(self, plan):
        """Move each profile of a run over every profile until something
        stops the run, then say how many moved. Returns the exit code."""
        # Replaces first, as aws configure import does: a run stops at the
        # first that waits for approval.
        rows = sorted(plan.moves, key=lambda row: not row.move.action.replaces)
        moves = []
        skipped = {}
        stored = False
        for index, row in enumerate(rows):
            unwritable = self._unwritable_for(row)
            if unwritable is not None:
                # A write there would fail too, after its keys are stored.
                skipped.setdefault(unwritable, []).append(row.profile)
                moves.append(253)
                continue
            stopped = None
            try:
                moves.append(self.move(plan.store, row))
            except MoveFailed as e:
                moves.append(253)
                # The profile is named: the error alone may not say which
                # one, such as a config file that can't be written.
                text = lines.secure_not_moved_line([row.profile], e.in_a_run)
                uni_print(f'{text}\n', sys.stderr)
                stopped = e.stopped
                stored = stored or e.stored
            if stopped is None:
                continue
            rest = [later.profile for later in rows[index + 1 :]]
            if rest:
                # Every later move would fail the same way, so none is
                # tried; each is named for the next run.
                uni_print(
                    f'{lines.secure_not_moved_line(rest, stopped)}\n',
                    sys.stderr,
                )
            break
        for path, profiles in skipped.items():
            why = lines.secure_unwritable(path)
            uni_print(
                f'{lines.secure_not_moved_line(profiles, why)}\n',
                sys.stderr,
            )
        moved = sum(1 for rc in moves if rc != 253)
        if moved:
            uni_print(f'{lines.secure_summary(moved)}\n')
        elif stored:
            # Keys stored for a profile that doesn't use them yet are said
            # above, so the run doesn't say nothing was moved.
            uni_print(f'{lines.SECURE_NO_PROFILE_MOVED}\n')
        else:
            uni_print(f'{SECURE_NOTHING_MOVED}\n')
        return eligibility.exit_for(plan.done, moves)

    def _unwritable_for(self, row):
        # The file of a failed removal that the row's pointer write or
        # removal would write, or None.
        files = row.facts.files
        writes = [files[CONFIG_FILE]]
        delete = row.move.removals.delete
        if delete is not None:
            writes.append(files[delete.file])
        return next((f for f in writes if f in self._unwritable), None)

    def move(self, store, row):
        """Store ``row``'s pair, check the credential daemon gets
        credentials with it, point the profile at it, then remove the
        plaintext copy as planned. Returns the exit code; raises
        ``ConfigurationError`` when nothing was moved."""
        action = row.move.action
        self._refuse_changed(row)
        try:
            applied = apply.store_then_set(
                store,
                self.writer,
                row.facts,
                action,
                row.typed,
                check=self._read_back(row.profile, action.name),
            )
        except UnicodeDecodeError as e:
            # A config file edited into bytes that aren't UTF-8 since the
            # plan fails at the pointer write, so it's handled as one.
            applied = apply.Applied(apply.Step.DAEMON_SETTING_WRITE, e)
        if not applied.ok:
            raise self._not_moved(row, applied)
        uni_print(
            lines.secure_moved_line(
                row.profile,
                row.facts.files[CONFIG_FILE],
                row.move.added_section,
            )
            + '\n'
        )
        return self.remove_old_keys(
            row.facts,
            dataclasses.replace(action, removals=row.move.removals),
        )

    def _refuse_changed(self, row):
        # A profile edited since the plan, such as keys rotated or
        # mfa_serial added while the question waited, isn't moved.
        try:
            now = profile_keys.reread(row.facts)
        except (ConfigParseError, UnicodeDecodeError) as e:
            raise _move_failed(SecureErrorCode.FILES_UNREADABLE, e) from e
        if _planned_from(now) != _planned_from(row.facts):
            raise _move_failed(SecureErrorCode.KEYS_CHANGED, row.profile)

    def _read_back(self, profile, name):
        # Unlike aws configure, the keys weren't just typed, and the
        # credential daemon doesn't check keys with AWS when it stores them.
        def check():
            try:
                self.client().get_credentials(name)
            except CredentialDaemonError as e:
                raise apply.CheckFailed(_read_back_error(e, profile)) from e

        return check

    def _not_moved(self, row, applied):
        # The MoveFailed says why no later move can work either, if so.
        name = row.move.action.name
        error = applied.error
        if applied.failed is apply.Step.STORE:
            if isinstance(error, ReplaceApprovalNeeded):
                # A later store would change the credential daemon's records,
                # and the approval would no longer apply.
                return _move_failed(
                    SecureErrorCode.REPLACE_APPROVAL,
                    error.error,
                    stopped=lines.SECURE_WAITS_FOR_APPROVAL,
                )
            stopped = None
            if isinstance(error, KeysDaemonDown):
                stopped = lines.SECURE_DAEMON_GONE
            text = secure_keys_error(error, row.profile)
            return MoveFailed(secure_nothing_moved(text), text, stopped)
        # From here the keys stay stored, as aws configure leaves them
        # when its pointer write fails; the next run replaces them.
        if applied.failed is apply.Step.CHECK:
            return _move_failed(
                SecureErrorCode.READ_BACK_FAILED,
                row.profile,
                error,
                stored=True,
            )
        config_file = row.facts.files[CONFIG_FILE]
        if isinstance(error, OSError) and self._partly_written(row, error):
            # The writer empties the file before writing it, so the keys
            # just stored may be the only copy.
            return _move_failed(
                SecureErrorCode.POINTER_PARTLY_WRITTEN,
                row.profile,
                config_file,
                row.move.added_section or row.facts.config_section,
                name,
                error,
                stopped=lines.secure_unwritable(config_file),
                stored=True,
            )
        # Every later move writes the same config file, so it would store
        # keys and fail the same way.
        return _move_failed(
            SecureErrorCode.POINTER_NOT_WRITTEN,
            row.profile,
            config_file,
            error,
            stopped=lines.secure_unwritable(config_file),
            stored=True,
        )

    def _partly_written(self, row, error):
        # A rewrite of an existing section that failed after opening the
        # file, or a re-read that shows the write got partway.
        if row.move.added_section is None and error.errno not in _NOT_OPENED:
            return True
        try:
            now = profile_keys.reread(row.facts)
        except (ConfigParseError, UnicodeDecodeError):
            return True
        return (
            now.used_pair != row.facts.used_pair
            or now.config_headers < row.facts.config_headers
            or now.daemon_setting.name == row.move.action.name
        )

    def removal_failed(self, facts, delete, error):
        if not isinstance(error, OSError):
            return super().removal_failed(facts, delete, error)
        path = facts.files[delete.file]
        self._unwritable.add(path)
        if error.errno in _NOT_OPENED:
            return super().removal_failed(facts, delete, error)
        # The writer may have emptied the file, as for the pointer write,
        # so other profiles' keys may be gone.
        uni_print(
            secure_removal_partly_written(
                lines.keys_where(path, delete.section), path, error
            )
            + '\n',
            sys.stderr,
        )
        return 1

    def keys_changed_reason(self, facts, now):
        # Only other values in the same section are keys the profile could
        # use instead; a pair deleted or moved gets the plain reason.
        pair, planned = now.used_pair, facts.used_pair
        if (
            pair is not None
            and (pair.file, pair.section) == (planned.file, planned.section)
            and pair.values != planned.values
        ):
            return secure_pair_changed_reason(facts.profile)
        return SECURE_KEYS_CHANGED_REASON


def _daemon_choice(decision):
    # The run is the customer's answer: the credential daemon, whatever
    # the plan's decision says. check_files already reported its refusals.
    if decision.storage is CredentialLocation.DAEMON:
        return Choice(decision, decision.storage, decision.source)
    return Choice(
        decision, CredentialLocation.DAEMON, StorageDecisionSource.NEW_ANSWER
    )


def _planned_from(facts):
    # What the plan read from the files for the profile.
    return (
        facts.config,
        facts.credentials,
        facts.config_headers,
        facts.config_section,
        facts.source_users,
    )


def _read_back_error(error, profile):
    """``error`` with the proxy or key advice its code calls for, if any."""
    reply = {
        'code': error.code,
        'data': error.data,
        'daemon_message': error.daemon_message,
    }
    if isinstance(error, CredentialDaemonProviderUnavailableError):
        # Its fmt holds the proxy advice, which the client's message lacks,
        # as CredentialDaemonFetcher rebuilds it.
        return type(error)(**reply)
    if isinstance(error, CredentialDaemonProviderRefusedError):
        # Not the sign-in advice other commands add: aws configure would
        # write the keys to the files, and this run already stored them.
        return type(error)(advice=refused_keys_advice(profile), **reply)
    return error


def _move_failed(code, *args, stopped=None, stored=False):
    return MoveFailed(
        secure_error(code, *args),
        secure_error(code, *args, nothing_moved=False),
        stopped,
        stored,
    )


def _plan_lines(row):
    facts, move = row.facts, row.move
    removals = move.removals
    out = []
    if move.action.replaces:
        out.append(lines.secure_replace_line(move.action.name))
    if removals.delete is not None:
        delete = removals.delete
        where = eligibility.where(facts, delete)
        out.append(lines.secure_keys_line(row.profile, where, removed=True))
        for code, args in delete.also:
            if code is lines.KeysNote.SOURCE_USERS_SERVED:
                # As with aws configure, the keys still go: such profiles
                # get them through the moved profile's credential_daemon.
                out.append(lines.secure_source_users_line(*args))
    for keep in removals.keeps:
        line = _keep_line(row.profile, keep.note)
        if line is not None:
            out.append(line)
    if move.added_section is not None:
        out.append(
            lines.secure_section_line(
                row.profile, facts.files[CONFIG_FILE], move.added_section
            )
        )
    return out


def _keep_line(profile, note):
    # The plan names the used pair's keep; keys' notes for pieces the CLI
    # doesn't use print after the move, as aws configure prints them.
    code, args = note
    if code is lines.KeysNote.KEPT_UNEDITABLE:
        (where,) = args
        return lines.secure_keys_line(
            profile,
            where,
            removed=False,
            kept_because=UNEDITABLE_SECTION_REASON,
        )


def _not_found(profile):
    return str(ProfileNotFound(profile=strip_control_characters(profile)))


# Errors the writer's open raises before it empties the file.
_NOT_OPENED = frozenset(
    {errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOENT, errno.EISDIR}
)


def _cant_move(profile, why=None):
    if why is None:
        why = (
            f"Profile '{strip_control_characters(profile)}' can't be moved "
            'by this command'
        )
    return why


def _done_text(done, nothing_moved=True):
    code = _ERROR_CODES.get(done.outcome)
    if code is not None:
        return secure_error(code, *done.args, nothing_moved=nothing_moved)
    reason = _NOT_MOVED_REASONS.get(done.outcome)
    if reason is not None:
        return secure_error(
            SecureErrorCode.NOT_MOVED,
            reason(*done.args),
            nothing_moved=nothing_moved,
        )
    text = _DONE_TEXTS[done.outcome](*done.args)
    if nothing_moved and done.fails:
        return secure_nothing_moved(text)
    return text


# Outcomes whose text is a secure_error with the outcome's own args.
_ERROR_CODES = {
    Outcome.TWO_SECTIONS: SecureErrorCode.TWO_SECTIONS,
    Outcome.SPLIT_PAIR: SecureErrorCode.SPLIT_PAIR,
    Outcome.HALF_PAIR: SecureErrorCode.HALF_PAIR,
    Outcome.EMPTY_KEY: SecureErrorCode.EMPTY_KEY,
    Outcome.NOT_ONE_VALUE: SecureErrorCode.NOT_ONE_VALUE,
    Outcome.SECTION_UNREADABLE: SecureErrorCode.SECTION_UNREADABLE,
    Outcome.SETTING_UNREADABLE: SecureErrorCode.SETTING_UNREADABLE,
    Outcome.FILE_STORAGE: SecureErrorCode.FILE_STORAGE,
    Outcome.NAME_IN_USE: SecureErrorCode.NAME_IN_USE,
    Outcome.POINTS_AT_NOTHING: SecureErrorCode.POINTS_AT_NOTHING,
    Outcome.OTHER_SOURCE: SecureErrorCode.OTHER_SOURCE,
    Outcome.TEMPORARY: SecureErrorCode.TEMPORARY,
    Outcome.MFA_NOT_YET: SecureErrorCode.MFA_NOT_YET,
    Outcome.REPLACE_MISSING_NOT_YET: SecureErrorCode.REPLACE_MISSING_NOT_YET,
}

_DONE_TEXTS = {
    Outcome.NO_PROFILE: _not_found,
    Outcome.NO_KEYS: lines.secure_no_keys_line,
    # The config error every tool gives for it, as is.
    Outcome.BROKEN_POINTER: str,
    Outcome.REFUSED: lambda refusal: str(refusal_error(refusal)),
    Outcome.ALREADY: lines.secure_already_line,
    Outcome.SIGNS_IN: lines.secure_signs_in_line,
    Outcome.OTHER_KEYS: lines.secure_other_keys_line,
}

# Outcomes whose text is a NOT_MOVED secure_error with this reason.
_NOT_MOVED_REASONS = {
    Outcome.SSO_WITHOUT_ROLE: sso_without_role_reason,
    Outcome.KEYS_REFUSED: keys_error,
    Outcome.CANT_MOVE: _cant_move,
}
