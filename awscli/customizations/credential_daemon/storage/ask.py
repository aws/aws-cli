# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Asks once per profile where its credentials go, and says what a
command writes and prints for the answer."""

import sys
from dataclasses import dataclass

from awscli.customizations.credential_daemon.messages import refusal_error
from awscli.customizations.credential_daemon.notices import (
    print_preview_notice,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.decide import (
    NO_RULES,
    Decision,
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
    SectionKind,
    Source,
    Storage,
    WritePlan,
)
from awscli.customizations.prompts import yes_no_choice
from awscli.customizations.utils import uni_print
from awscli.utils import is_a_tty, is_stdin_a_tty


def raise_if_refused(decision):
    """``decision``, or its refusal raised (``refusal_error``). The one
    place a storage decision's refusal is raised."""
    # decide() returns a refusal instead of raising it, so every command
    # raises the same text from here, before it asks or changes anything.
    # For example, with AWS_CREDENTIAL_STORAGE=deamon, aws login --profile
    # dev fails before the region prompt with 'Invalid value "deamon" for
    # AWS_CREDENTIAL_STORAGE. Use "daemon" or "file".', and nothing is
    # signed in or written.
    if decision.refusal is not None:
        raise refusal_error(decision.refusal)
    return decision


@dataclass(frozen=True)
class Choice:
    """Where a sign-in's or store's credentials go: ``storage`` and
    ``source``, from ``decision`` or from the storage question."""

    decision: Decision
    storage: Storage
    source: Source

    @property
    def new_answer(self):
        """Whether the storage question just gave this answer, which the
        command saves with its write (``values_for_write``)."""
        return self.source is Source.NEW_ANSWER

    @property
    def target(self):
        return self.decision.target

    @property
    def profile(self):
        return self.decision.target.profile

    @property
    def kind(self):
        return self.decision.mode.kind


def _in_a_terminal():
    """Whether a person can see the question and answer it: it's written
    to stdout and read from stdin, so both are terminals, as for aws
    configure's region prompt."""
    # For example, for a profile with nothing set,
    #   aws login --profile dev > out.txt
    # asks nothing and uses the files. Checking stdin alone would print the
    # question into out.txt and wait for an answer nobody sees.
    return is_stdin_a_tty() and is_a_tty()


class CredentialStorage:
    """Decides whether a profile's new credentials go to the credential
    daemon or files, for one command.

    ``AWS_CREDENTIAL_STORAGE`` or the profile's saved answer decides. With
    neither, a terminal gets asked once, if the credential daemon is
    running. Otherwise the credentials go to files as before, and nothing
    is saved.

    Nothing here writes config. Once the sign-in has worked or the keys
    are stored, the command writes ``values_for_write(choice)`` with the
    rest of the profile in one update, so a cancelled or failed sign-in,
    or a failed write, saves nothing. It prints ``saved_line(choice)`` at
    the end of a sign-in that succeeded.
    """

    def __init__(
        self,
        session,
        credential_daemon_client=None,
        environ=None,
        is_tty=_in_a_terminal,
        ask=yes_no_choice,
    ):
        self._session = session
        self._environ = environ
        self._is_tty = is_tty
        self._ask = ask
        self._availability = DaemonAvailability(credential_daemon_client)
        self._sso_without_role_printed = False

    def decision_for(
        self, profile_name, mode, read=read_target, rules=NO_RULES, **facts
    ):
        """The decision ``profile_name`` (None is the default profile)
        already has, without asking, with this command's environment, for
        the command's ``Mode``: whether it may ask, and about what. A
        refusal is raised, for the checks a command makes before it asks
        anything. ``read`` reads the target, with ``facts``, and ``rules``
        are the command kind's own (``profiles.decide_profile``): an SSO
        sign-in's are ``sso.facts.read_sso_target`` and
        ``sso.rules.SSO_RULES``."""
        return raise_if_refused(
            decide_profile(
                self._session,
                profile_name,
                self._environ,
                mode,
                read,
                rules,
                **facts,
            )
        )

    def choose(self, decision):
        """The ``Choice`` for ``decision``: its own storage when it has
        one, else the storage question's answer, asked only when
        ``decision.mode.may_ask``, in a terminal, with the credential
        daemon there to answer for. Otherwise files, and nothing is saved.
        """
        if decision.storage is not None:
            if decision.source is Source.SSO_WITHOUT_ROLE:
                self._print_sso_without_role(decision.target)
            choice = Choice(decision, decision.storage, decision.source)
            if choice.storage is Storage.DAEMON and self._is_tty():
                self._print_notes()
            return choice
        # A command that can't use the credential daemon for this sign-in,
        # such as aws login on a --redirect-port the credential daemon
        # refuses, doesn't ask, and doesn't call the credential daemon here
        # (its note checks the socket file only: ``would_ask``).
        if not decision.mode.may_ask or not self._is_tty():
            return Choice(decision, Storage.FILE, Source.DEFAULT)
        if not self._answers_for_question():
            return Choice(decision, Storage.FILE, Source.DEFAULT)
        # Each time the question is asked, not once per command: for
        # example, a command asked about profiles dev and ci says it before
        # each question.
        print_preview_notice()
        try:
            answer = self._ask(self._question(decision), default=True)
        except EOFError:
            # Ctrl-D stops the command as Ctrl-C does (exit 130), before
            # anything is signed in or saved. from None: the EOFError has
            # nothing to add.
            raise KeyboardInterrupt from None
        storage = Storage.DAEMON if answer else Storage.FILE
        return Choice(decision, storage, Source.NEW_ANSWER)

    def would_ask(self, decision):
        """Whether ``choose`` could ask the storage question for
        ``decision`` if its command could use the credential daemon:
        nothing decides it, in a terminal, with a credential daemon socket
        here. Prints nothing, and never calls the credential daemon."""
        # For a sign-in that can't use the credential daemon, such as aws
        # sso login --redirect-port 80, so it can say why it uses files.
        # Only the storage question calls the credential daemon; notes
        # never do. For example, with a hung credential daemon, aws sso
        # login --profile dev --redirect-port 80 prints the note and opens
        # the browser at once, instead of waiting for the call timeout
        # first. So a stopped or hung credential daemon gets the note too,
        # and a machine with no socket gets none.
        return (
            decision.storage is None
            and self._is_tty()
            and self._availability.socket_present()
        )

    def in_a_terminal(self):
        """Whether a person can see a question and answer it, as for the
        storage question."""
        return self._is_tty()

    def confirm(self, prompt):
        """Ask the yes/no ``prompt``, with no default, as aws login asks
        whether to overwrite a profile's session. Ctrl-D stops the command,
        as for the storage question."""
        try:
            return self._ask(prompt)
        except EOFError:
            raise KeyboardInterrupt from None

    def files_choice(self, profile_name):
        """Files for ``profile_name``, without reading the setting or
        asking: for aws signup."""
        # aws signup can't sign in through the credential daemon (it can't
        # ask Sign-In to create an account), so AWS_CREDENTIAL_STORAGE and
        # credential_storage never decide or refuse it. For example, with
        # AWS_CREDENTIAL_STORAGE=deamon (a typo), aws signup --profile dev
        # signs in with files and prints nothing about it, where aws login
        # refuses the typo.
        target = read_target(self._session, profile_name, self._environ)
        decision = files_without_setting(target)
        return Choice(decision, decision.storage, decision.source)

    def values_for_write(self, choice):
        """The ``WritePlan`` for ``choice``: a new answer, as config values
        for the section that holds it. For the profile, they go in the same
        update as the rest of the profile, so a failed write leaves no
        profile with only the answer; for another section, such as an
        sso-session, in ``other_sections``."""
        answer = {}
        if choice.new_answer:
            answer[CREDENTIAL_STORAGE] = choice.storage.value
        section = choice.target.answer_section
        if section.kind is SectionKind.PROFILE:
            return WritePlan(choice.profile, answer)
        # The answer goes where it's read: for aws sso login --profile dev
        # with sso_session = acme, credential_storage goes in
        # [sso-session acme], not [profile dev].
        other_sections = {section: answer} if answer else {}
        return WritePlan(choice.profile, {}, other_sections)

    def storage_line(self, choice, before_sign_in=False):
        """The lines for a sign-in's summary that say where the
        credentials are stored, or None (``lines.storage_line``;
        ``before_sign_in``: for a note that prints before the browser)."""
        return lines.storage_line(
            choice,
            self._is_tty(),
            self._availability.socket_present,
            before_sign_in,
        )

    def saved_line(self, choice):
        """The line for a new no, once the command has written it, or
        None (``lines.saved_line``)."""
        return lines.saved_line(choice, self._credentials_file())

    def _question(self, decision):
        return lines.question(decision, self._credentials_file())

    def _credentials_file(self):
        # Not expanded, so ~ shows as the customer wrote it.
        return self._session.get_config_variable('credentials_file')

    def _answers_for_question(self):
        """Whether the credential daemon answers, for the storage
        question, in a terminal, after the notes that go before it.
        Says so when the answer moves the profile to files quietly: an
        installed credential daemon that can't be used."""
        availability = self._availability.check()
        if availability.discovery_notes:
            self._print_notes()
        # A daemon that's here but can't be used, such as one stopped or
        # with an untrusted socket, keeps this profile's credentials in
        # files with a note instead of failing. No profile chose the daemon
        # yet and nothing was sent to it, so the command can still work as
        # it did before the daemon was installed.
        if availability.unusable is not None:
            note = lines.unusable_note(
                availability.unusable, availability.named_socket
            )
            uni_print(f'{note}\n', sys.stderr)
        return availability.available

    def _print_notes(self):
        # Once per command. Only the CLI's sign-in commands say this; the
        # credential provider's lookup logs it at debug.
        for note in self._availability.notes():
            uni_print(f'{lines.discovery_note(note)}\n', sys.stderr)

    def _print_sso_without_role(self, target):
        # Once per command, where the question would otherwise be asked:
        # in a terminal with a credential daemon socket here. Scripts and
        # machines without the credential daemon see what they did before.
        if (
            self._sso_without_role_printed
            or not self._is_tty()
            or not self._availability.socket_present()
        ):
            return
        self._sso_without_role_printed = True
        uni_print(f'{lines.sso_without_role_note(target)}\n', sys.stderr)
