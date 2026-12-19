# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Asks where a profile's credentials go."""

import sys
from dataclasses import dataclass

from awscli.customizations.credential_daemon.messages import (
    print_preview_notice,
    raise_if_refused,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.decide import (
    StorageDecision,
    files_without_setting,
)
from awscli.customizations.credential_daemon.storage.presence import (
    DaemonAvailability,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    decide_profile,
    read_target,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    ConfigSectionKind,
    CredentialLocation,
    StorageContext,
    StorageDecisionSource,
    WritePlan,
)
from awscli.customizations.prompts import yes_no_choice
from awscli.customizations.utils import uni_print
from awscli.utils import is_a_tty, is_stdin_a_tty


@dataclass(frozen=True)
class Choice:
    """Where a sign-in's or store's credentials go."""

    decision: StorageDecision
    storage: CredentialLocation
    source: StorageDecisionSource

    @property
    def new_answer(self):
        """Whether the storage question just gave this answer."""
        return self.source is StorageDecisionSource.NEW_ANSWER

    @property
    def target(self):
        return self.decision.target

    @property
    def profile(self):
        return self.decision.target.profile

    @property
    def kind(self):
        return self.decision.context.kind


def in_a_terminal():
    """Whether the question is written to a terminal and read from one."""
    return is_stdin_a_tty() and is_a_tty()


def ask_or_stop(ask, *args, **options):
    """``ask(*args, **options)``, such as a yes/no question or a list to
    pick from; input that ends (EOFError) stops the command as Ctrl-C does."""
    try:
        return ask(*args, **options)
    except EOFError:
        raise KeyboardInterrupt from None


class CredentialStorage:
    """Decides whether a profile's new credentials go to the daemon or files."""

    def __init__(
        self,
        session,
        credential_daemon_client=None,
        environ=None,
        is_tty=in_a_terminal,
        ask=yes_no_choice,
    ):
        self._session = session
        self._environ = environ
        self._is_tty = is_tty
        self._ask = ask
        self._availability = DaemonAvailability(credential_daemon_client)
        self._sso_without_role_printed = False

    def decision_for(
        self, profile_name, context, sso_session=None, **session_facts
    ):
        """The decision for ``profile_name``, made without asking."""
        return raise_if_refused(
            decide_profile(
                self._session,
                profile_name,
                self._environ,
                context,
                sso_session,
                **session_facts,
            )
        )

    def choose(self, decision):
        """The ``Choice`` for ``decision``, asking the question if needed."""
        if decision.storage is not None:
            if decision.source is StorageDecisionSource.SSO_WITHOUT_ROLE:
                self._print_sso_without_role(decision.target)
            choice = Choice(decision, decision.storage, decision.source)
            if choice.storage is CredentialLocation.DAEMON and self._is_tty():
                self._print_notes()
            return choice
        # A command that can't use the daemon for this sign-in doesn't ask.
        if not decision.context.may_ask or not self._is_tty():
            return Choice(
                decision,
                CredentialLocation.FILE,
                StorageDecisionSource.DEFAULT,
            )
        if not self._answers_for_question():
            return Choice(
                decision,
                CredentialLocation.FILE,
                StorageDecisionSource.DEFAULT,
            )
        # Said before each question, not once per command.
        print_preview_notice()
        answer = ask_or_stop(self._ask, self._question(decision), default=True)
        storage = (
            CredentialLocation.DAEMON if answer else CredentialLocation.FILE
        )
        return Choice(decision, storage, StorageDecisionSource.NEW_ANSWER)

    def would_ask(self, decision):
        """Whether ``choose`` could ask, checking only the socket file."""
        return (
            decision.storage is None
            and self._is_tty()
            and self._availability.socket_present()
        )

    def in_a_terminal(self):
        """Whether a person can see a question and answer it."""
        return self._is_tty()

    def confirm(self, prompt, **options):
        """Ask the yes/no ``prompt``; Ctrl-D stops the command."""
        return ask_or_stop(self._ask, prompt, **options)

    def files_choice(self, profile_name):
        """Files for ``profile_name``, without reading the setting."""
        target = read_target(self._session, profile_name, self._environ)
        decision = files_without_setting(target)
        return Choice(decision, decision.storage, decision.source)

    def values_for_write(self, choice):
        """The ``WritePlan`` for ``choice``'s new answer."""
        answer = {}
        if choice.new_answer:
            answer[CREDENTIAL_STORAGE] = choice.storage.value
        section = choice.target.answer_section
        if section.kind is ConfigSectionKind.PROFILE:
            return WritePlan(choice.profile, answer)
        # The answer is saved in the section it is read from.
        other_sections = {section: answer} if answer else {}
        return WritePlan(choice.profile, {}, other_sections)

    def storage_line(self, choice, before_sign_in=False):
        """The summary lines saying where credentials are stored, or None."""
        return lines.storage_line(
            choice,
            self._is_tty(),
            self._availability.socket_present,
            before_sign_in,
        )

    def saved_line(self, choice):
        """The line for a new answer, once written, or None."""
        return lines.saved_line(choice, self._credentials_file())

    def _question(self, decision):
        return lines.question(decision, self._credentials_file())

    def _credentials_file(self):
        # Not expanded, so ~ shows as the customer wrote it.
        return self._session.get_config_variable('credentials_file')

    def _answers_for_question(self):
        """Whether the credential daemon is there to answer the question."""
        availability = self._availability.check()
        if availability.discovery_notes:
            self._print_notes()
        # An unusable daemon keeps credentials in files with a note.
        if availability.unusable is not None:
            note = lines.unusable_note(
                availability.unusable, availability.named_socket
            )
            uni_print(f'{note}\n', sys.stderr)
        return availability.available

    def _print_notes(self):
        # Once per command.
        for note in self._availability.notes():
            uni_print(f'{lines.discovery_note(note)}\n', sys.stderr)

    def _print_sso_without_role(self, target):
        # Once per command, where the question would otherwise be asked.
        if (
            self._sso_without_role_printed
            or not self._is_tty()
            or not self._availability.socket_present()
        ):
            return
        self._sso_without_role_printed = True
        uni_print(f'{lines.sso_without_role_note(target)}\n', sys.stderr)
