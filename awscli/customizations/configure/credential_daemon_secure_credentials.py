# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Moves profiles' access keys from the files into the credential daemon."""

import dataclasses
import os
import sys

from botocore.credential_daemon.text import strip_control_characters
from botocore.exceptions import (
    ConfigParseError,
    CredentialDaemonError,
    ProfileNotFound,
)

from awscli.customizations.configure.credential_daemon_keys import TypedKeys
from awscli.customizations.credential_daemon.keys import apply, profile_keys
from awscli.customizations.credential_daemon.keys.actions import keys_action
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
)
from awscli.customizations.credential_daemon.keys.store import (
    KeysStore,
    KeysStoreError,
    ReplaceApprovalNeeded,
)
from awscli.customizations.credential_daemon.messages import (
    KEYS_CHANGED_REASON,
    SECURE_KEYS_CHANGED_REASON,
    SECURE_NOTHING_MOVED,
    UNEDITABLE_SECTION_REASON,
    SecureErrorCode,
    keys_error,
    print_preview_notice,
    refusal_error,
    secure_error,
    sso_without_role_reason,
)
from awscli.customizations.credential_daemon.secure_credentials import (
    eligibility,
)
from awscli.customizations.credential_daemon.secure_credentials.eligibility import (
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
    decide_profile,
)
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


@dataclasses.dataclass
class SecureCredentialsRow:
    """One profile of a run: its ``facts`` (``profile_keys.KeyFacts``),
    its storage ``decision``, and either ``done`` (``eligibility.Done``),
    when it isn't moved, or ``move`` (``eligibility.Move``) and the
    ``typed`` pair it stores."""

    profile: str
    facts: object = None
    decision: object = None
    done: Done = None
    move: Move = None
    typed: object = None


@dataclasses.dataclass
class SecureCredentialsPlan:
    """The ``rows`` (``SecureCredentialsRow``) of a run, in the order
    asked, and the ``store`` (``KeysStore``) their moves use."""

    rows: list
    store: KeysStore = None

    @property
    def moves(self):
        return [row for row in self.rows if row.move is not None]


class KeysSecureCredentials(TypedKeys):
    """Moves the access keys a profile has in the files into the
    credential daemon, with the store, pointer and removal rules aws
    configure uses for typed keys. Nothing is asked about storage: running
    the command is the answer."""

    def __init__(self, session, in_terminal=None, ask=None):
        self._environ = os.environ
        super().__init__(
            session, CredentialStorage(session, environ=self._environ)
        )
        self._in_terminal = in_terminal or in_a_terminal
        self._ask = ask or yes_no_choice

    def plan(self, profiles):
        """The ``SecureCredentialsPlan`` for ``profiles``, before anything is
        stored or written. Raises ``ConfigurationError`` when the run
        can't start: the files can't be read, AWS_CREDENTIAL_STORAGE
        refuses, or the credential daemon doesn't answer."""
        try:
            return self._plan(profiles)
        except (ConfigParseError, UnicodeDecodeError) as e:
            # Such as a config file the session can't parse: nothing is
            # read from the credential daemon or written.
            raise ConfigurationError(
                secure_error(SecureErrorCode.FILES_UNREADABLE, e)
            ) from e

    def _plan(self, profiles):
        self._refuse_storage_env()
        known = self._session.available_profiles
        rows = []
        for profile in profiles:
            facts = profile_keys.read(self._session, profile)
            decision = decide_profile(
                self._session, profile, self._environ, _MODE
            )
            checked = eligibility.check_files(
                facts, decision, profile in known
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
            raise ConfigurationError(
                secure_error(SecureErrorCode.DAEMON_DOWN, e.error)
            ) from e
        for row in listed:
            self._plan_row(plan.store, row)
        return plan

    def _refuse_storage_env(self):
        # Once, before any profile is read: the variable decides for every
        # profile.
        raw = self._environ.get(CREDENTIAL_STORAGE_ENV_VAR)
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

    def print_plan(self, plan):
        """The preview notice, then what the moves will do. Nothing when
        no profile moves: a profile that's refused, or fine as it is,
        prints only its own line."""
        moves = plan.moves
        if not moves:
            return
        # Once per run, before the plan, with --yes and with no terminal
        # too: the customer chose to use the credential daemon.
        print_preview_notice()
        out = [lines.secure_question(moves[0].profile)]
        for row in moves:
            out.extend(_plan_lines(row))
        out.append(lines.secure_warning(len(moves)))
        uni_print('\n'.join(out) + '\n')

    def confirm(self, plan, yes):
        """Whether the moves go ahead: ``yes`` (``--yes``), or the
        customer's answer in a terminal. Raises ``ConfigurationError`` with
        no terminal and no ``--yes``, and ``KeyboardInterrupt`` for Ctrl-C
        or Ctrl-D."""
        if yes:
            return True
        if not self._in_terminal():
            # A script never removes plaintext keys without saying so:
            # --yes is the consent.
            raise ConfigurationError(secure_error(SecureErrorCode.NO_TERMINAL))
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

    def move(self, store, row):
        """Store ``row``'s pair, check the credential daemon gets
        credentials with it, point the profile at it, then remove the
        plaintext copy as planned. Returns the exit code; raises
        ``ConfigurationError`` when nothing was moved."""
        action = row.move.action
        try:
            applied = apply.store_then_set(
                store,
                self._writer,
                row.facts,
                action,
                row.typed,
                check=self._read_back(action.name),
            )
        except UnicodeDecodeError as e:
            # A config file edited into bytes that aren't UTF-8 since the
            # plan fails at the pointer write, so it's handled as one.
            applied = apply.Applied(apply.Step.DAEMON_SETTING_WRITE, e)
        if not applied.ok:
            raise ConfigurationError(self._not_moved(row, applied))
        uni_print(
            lines.secure_moved_line(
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
        # Unlike aws configure, the keys weren't just typed, and the
        # credential daemon doesn't check keys when it stores them.
        def check():
            try:
                self.client().get_credentials(name)
            except CredentialDaemonError as e:
                raise apply.CheckFailed(e) from e

        return check

    def _not_moved(self, row, applied):
        error = applied.error
        if applied.failed is apply.Step.STORE:
            if isinstance(error, ReplaceApprovalNeeded):
                return secure_error(
                    SecureErrorCode.REPLACE_APPROVAL, error.error
                )
            return keys_error(error, row.profile)
        # The keys stay stored, as aws configure leaves them when its
        # pointer write fails; the next run replaces them.
        if applied.failed is apply.Step.CHECK:
            return secure_error(
                SecureErrorCode.READ_BACK_FAILED, row.profile, error
            )
        return secure_error(
            SecureErrorCode.POINTER_NOT_WRITTEN, row.profile, error
        )

    def _why_keep(self, facts, action, delete):
        # Keys' own re-read before the removal, with its reason worded
        # for this command: a pair edited since the plan stays.
        why = super()._why_keep(facts, action, delete)
        if why == KEYS_CHANGED_REASON:
            return SECURE_KEYS_CHANGED_REASON
        return why


def _daemon_choice(decision):
    # The run is the customer's answer: the credential daemon, whatever
    # the plan's decision says. check_files already reported its refusals.
    if decision.storage is CredentialLocation.DAEMON:
        return Choice(decision, decision.storage, decision.source)
    return Choice(
        decision, CredentialLocation.DAEMON, StorageDecisionSource.NEW_ANSWER
    )


def _plan_lines(row):
    facts, move = row.facts, row.move
    removals = move.removals
    out = []
    if move.action.replaces:
        # "May": the credential daemon asks only for another IAM user, a
        # new region, or keys it has no owner record for.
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
    return None


def _not_found(profile):
    return str(ProfileNotFound(profile=strip_control_characters(profile)))


def _cant_move(profile, why=None):
    if why is None:
        why = (
            f"Profile '{strip_control_characters(profile)}' can't be moved "
            'by this command'
        )
    return secure_error(SecureErrorCode.NOT_MOVED, why)


def _keys_refused(action, profile):
    return secure_error(SecureErrorCode.NOT_MOVED, keys_error(action, profile))


def _sso_without_role(profile, key):
    return f'{sso_without_role_reason(profile, key)} {SECURE_NOTHING_MOVED}'


def _done_text(done):
    code = _ERROR_CODES.get(done.outcome)
    if code is not None:
        return secure_error(code, *done.args)
    return _DONE_TEXTS[done.outcome](*done.args)


# Outcomes whose text is a secure_error with the outcome's own args.
_ERROR_CODES = {
    Outcome.TWO_SECTIONS: SecureErrorCode.TWO_SECTIONS,
    Outcome.SPLIT_PAIR: SecureErrorCode.SPLIT_PAIR,
    Outcome.HALF_PAIR: SecureErrorCode.HALF_PAIR,
    Outcome.EMPTY_KEY: SecureErrorCode.EMPTY_KEY,
    Outcome.SECTION_UNREADABLE: SecureErrorCode.SECTION_UNREADABLE,
    Outcome.FILE_STORAGE: SecureErrorCode.FILE_STORAGE,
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
    Outcome.SSO_WITHOUT_ROLE: _sso_without_role,
    Outcome.ALREADY: lines.secure_already_line,
    Outcome.SIGNS_IN: lines.secure_signs_in_line,
    Outcome.OTHER_KEYS: lines.secure_other_keys_line,
    Outcome.KEYS_REFUSED: _keys_refused,
    Outcome.CANT_MOVE: _cant_move,
}
