# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where an SSO sign-in's credentials go, and what it writes to the config."""

import os
import sys
from dataclasses import dataclass, field

from botocore.configloader import raw_config_parse
from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY
from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.exceptions import (
    ConfigNotFound,
    ConfigParseError,
    CredentialDaemonCredentialNotFoundError,
    CredentialDaemonError,
)

from awscli.customizations.configure import (
    get_section_header,
    profile_to_section,
)
from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.command import (
    refuses_redirect_port,
)
from awscli.customizations.credential_daemon.messages import CREDENTIAL_DAEMON
from awscli.customizations.credential_daemon.names import created_by_cli
from awscli.customizations.credential_daemon.sessions import (
    leftover_credential_process,
    warn_leftover_credential_process,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    config_sections,
    profile_config,
    profile_or_default,
    refuse_shadowed_sections,
    session_writable,
    sso_group,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    FILE,
    Kind,
    Mode,
    Section,
    SectionKind,
    Source,
    Storage,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.sso.credential_daemon import SSOSignIn
from awscli.customizations.sso.file_move import MoveToFiles
from awscli.customizations.utils import uni_print


@dataclass
class SSOWrites:
    """What one SSO sign-in writes once it has worked.

    ``sections`` maps each ``Section`` to the values written there, in the
    order they're written; a value of None removes the key. ``after`` is
    the steps to run after the write, in order: each has ``release()``,
    which returns 1 if it left something behind, else 0. A step may also
    have ``lines`` and ``notes``, what it did and what it kept or left,
    which the summary prints.
    """

    sections: dict = field(default_factory=dict)
    after: list = field(default_factory=list)
    # Whether ``finish`` couldn't write ``sections``.
    failed: bool = False
    # Lines saying what the write changed that the customer didn't ask
    # for, printed once it worked.
    changed: list = field(default_factory=list)

    def add(self, section, values):
        """Add ``values`` to ``section``'s, over any a planner added
        before."""
        if values:
            self.sections.setdefault(section, {}).update(values)

    def pointed(self, credential_name):
        """The profiles this write points at ``credential_name``, in
        order."""
        return [
            section.name
            for section, values in self.sections.items()
            if section.kind is SectionKind.PROFILE
            and values.get(CREDENTIAL_DAEMON_KEY) == credential_name
        ]


class LeftoverCredentialProcess:
    """After a sign-in that pointed profiles at the credential daemon:
    warn, as aws login does, for each one that still runs a
    ``credential_process``. The credential daemon wins, but older tools
    run it."""

    def __init__(self, session, profiles, credential_name):
        self._session = session
        self._profiles = profiles
        self._credential_name = credential_name

    def release(self):
        for name in self._profiles:
            config = dict(
                profile_config(self._session, name),
                **{CREDENTIAL_DAEMON_KEY: self._credential_name},
            )
            leftover = leftover_credential_process(config, name)
            if leftover is not None:
                warn_leftover_credential_process(name, leftover)
        return 0


def save_answer(flow, choice, writes):
    """A new answer, in the section that holds it: for a session, its
    ``[sso-session]``."""
    # Runs on a new answer only, so it recovers by itself: an answer that
    # wasn't written is asked again at the next sign-in.
    if not choice.new_answer:
        return None
    plan = flow.storage.values_for_write(choice)
    if plan.profile_values:
        writes.add(
            Section(SectionKind.PROFILE, plan.profile), plan.profile_values
        )
    for section, values in plan.other_sections.items():
        writes.add(section, values)
    return None


def point_profiles(flow, choice, writes):
    """Through the credential daemon, ``credential_daemon`` on every
    profile that can read the group's credential; their ``sso_*`` keys
    stay."""
    if choice.storage is not Storage.DAEMON:
        return None
    session_profiles = choice.target.session_profiles
    name = choice.target.group.credential_name()
    # Each eligible profile, already pointed or not: one with the name
    # already gets no write. A profile that names another credential, such
    # as login.dev, isn't eligible and keeps it. For example, with dev and
    # prod on sso_session = acme, both get credential_daemon = sso.acme.
    # A profile added later is pointed at the next sign-in, so a write that
    # failed is finished by the next one.
    pointed = list(session_profiles.in_daemon)
    for profile in session_profiles.eligible:
        if profile in session_profiles.in_daemon:
            continue
        writes.add(
            Section(SectionKind.PROFILE, profile),
            {CREDENTIAL_DAEMON_KEY: name},
        )
        pointed.append(profile)
    return LeftoverCredentialProcess(flow.session, pointed, name)


def keep_session_on_files(flow, choice, writes):
    """For a session that signs in with files whatever its answer says
    (extra registration scopes, or a profile that reads its access token),
    a saved daemon answer rewritten to file, so the config says what
    happens."""
    # For example, [sso-session acme] with credential_storage = daemon and
    # sso_registration_scopes = sso:account:access,codewhisperer:
    # completions signs in with files and gets credential_storage = file,
    # with a line naming how to opt back in after removing the scopes. So
    # does one with [profile ci] on it with only sso_session = acme.
    # AWS_CREDENTIAL_STORAGE=daemon saves nothing, as any variable answer.
    # It recovers by itself: a rewrite that wasn't written is made again.
    target = choice.target
    changed_line = lines.FILES_CHANGED_LINES.get(choice.source)
    if changed_line is None or not lines.saves_daemon(target):
        return None
    writes.add(target.answer_section, {CREDENTIAL_STORAGE: FILE})
    writes.changed.append(changed_line(target))
    return None


def move_out(flow, choice, writes):
    """With files, when profiles point at the group's credential: remove
    the pointers in the write, then sign the credential out of the
    credential daemon."""
    # For example, credential_storage = file on acme after it was in the
    # credential daemon: dev and prod drop credential_daemon = sso.acme and
    # read the token file this sign-in writes, and sso.acme is signed out.
    # Also under AWS_CREDENTIAL_STORAGE=file, which saves no answer. And
    # when extra scopes or a profile reading the token force files on a
    # session saved as daemon: the same write
    # changes the answer to file (keep_session_on_files), so nothing is
    # left pointing at a credential no sign-in renews.
    #
    # The pointer removals are the plan's last sections, so a write that
    # fails leaves at least one pointer, and the next sign-in moves the
    # session out again. A section an earlier planner added, such as a
    # profile's own credential_storage, moves to the end with its pointer.
    target = choice.target
    session_profiles = target.session_profiles
    moving = session_profiles.in_daemon + session_profiles.refused_pointed
    if choice.storage is not Storage.FILE or not moving:
        return None
    if choice.source is Source.SSO_WITHOUT_ROLE:
        # aws sso login --profile ci, where ci has only sso_session = acme:
        # ci's own sign-in with files leaves acme's saved answer and dev's
        # credential_daemon = sso.acme. The next sign-in through dev
        # changes the answer and moves acme out.
        return None
    for profile in moving:
        section = Section(SectionKind.PROFILE, profile)
        writes.add(section, {CREDENTIAL_DAEMON_KEY: None})
        writes.sections[section] = writes.sections.pop(section)
    return MoveToFiles(
        flow.session, target, client=flow.sign_in_backend.client()
    )


# In order: later planners can update the values earlier ones added.
PLANNERS = (save_answer, keep_session_on_files, point_profiles, move_out)


class SSOStorageFlow:
    """Decides where one SSO sign-in's credentials go, plans its config
    writes, signs in through the credential daemon, and writes them."""

    def __init__(
        self, session, storage=None, sign_in=None, config_writer=None
    ):
        self.session = session
        self.storage = storage or CredentialStorage(session)
        self.sign_in_backend = sign_in or SSOSignIn(session)
        self._config_writer = config_writer or ConfigFileWriter()
        self._existing = None
        # Whether a failed write signed the new credential out.
        self._signed_out = False

    def choose(
        self,
        profile_name,
        sso_session=None,
        redirect_port=None,
        use_device_code=False,
    ):
        """The ``Choice`` for a sign-in of ``profile_name``'s SSO group, or
        of ``sso_session`` when given, or None when the profile is in no
        group the credential daemon signs in, so the command signs in with
        files as before. Fails before any prompt, write or browser when
        the sign-in can't go where it's decided."""
        if sso_session is not None and not session_writable(sso_session):
            # Such as aws sso login --sso-session 'a]b' (session_writable).
            return None
        if sso_session is None and not _in_a_group(self.session, profile_name):
            # Such as a legacy profile, with sso_start_url and no
            # sso_session: files, as before, and its credential_storage
            # isn't read, so nothing about it refuses the sign-in.
            return None
        port_refused = refuses_redirect_port(
            redirect_port, not use_device_code
        )
        # A sign-in the credential daemon can't listen for isn't asked
        # about it, as aws login isn't; one that goes there without asking
        # gets the port error.
        decision = self.storage.decision_for(
            profile_name, Mode(Kind.SSO, may_ask=not port_refused), sso_session
        )
        target = decision.target
        self.sign_in_backend.refuse_redirect_port(decision, port_refused)
        if port_refused and self.storage.would_ask(decision):
            # The port is the only reason the question isn't asked, so the
            # customer is told, before the browser, how to get the choice.
            # For example, aws sso login --profile dev --redirect-port 80,
            # with nothing saved and a credential daemon socket here,
            # running or not. Not when files were chosen (a saved file or
            # AWS_CREDENTIAL_STORAGE=file), with no credential daemon
            # socket, or with no terminal: none of them would be asked. A
            # profile already in the credential daemon got the port error
            # above.
            uni_print(
                f'{lines.redirect_port_files_note(redirect_port)}\n',
                sys.stderr,
            )
        if not port_refused:
            # Before the question and the browser, so a credential daemon
            # that isn't there fails the command before it asks anything,
            # with the command that moves the group to files.
            self.sign_in_backend.check_ready(decision)
        warning = lines.ignored_storage_warning(target)
        if warning is not None:
            uni_print(f'{warning}\n', sys.stderr)
        choice = self.storage.choose(decision)
        if choice.storage is Storage.DAEMON:
            # Before the browser: a credential of the group's name that
            # holds something else is refused, and nothing is sent. After
            # the question when there is one: whether the credential daemon
            # can be used is only known once the question's check ran, and
            # one that can't keeps the sign-in on files with a note rather
            # than failing it.
            self._existing = self.sign_in_backend.check_credential(
                choice.decision
            )
        return choice

    def plan(self, choice):
        """The ``SSOWrites`` for ``choice``, before the browser. A write
        the credentials file would override is refused now."""
        writes = SSOWrites()
        for planner in PLANNERS:
            step = planner(self, choice, writes)
            if step is not None:
                writes.after.append(step)
        refuse_shadowed_sections(self.session, writes.sections)
        return writes

    def sign_in(self, choice, start_url, sso_region, **options):
        """Sign ``choice``'s group in through the credential daemon
        (``SSOSignIn.sign_in``)."""
        return self.sign_in_backend.sign_in(
            choice, start_url, sso_region, existing=self._existing, **options
        )

    def finish(self, choice, writes):
        """Once the sign-in has worked: write ``writes.sections`` in one
        pass, then run each ``after`` step. Returns 1 if the write failed
        or a step left something behind, else 0."""
        written = []
        try:
            # Again at the write: the credentials file may have changed
            # while the browser was open.
            refuse_shadowed_sections(self.session, writes.sections)
            for section, values in writes.sections.items():
                self._write(section, values)
                written.append(section)
        except (ConfigurationError, ConfigParseError, OSError) as e:
            # No step runs: each one is for a write that worked. The
            # sign-in itself worked, and signing in again writes what's
            # missing.
            signed_out = self._sign_out_unnamed(choice, writes, written)
            uni_print(f'{_write_failed(written, e)}{signed_out}\n', sys.stderr)
            writes.failed = True
            return 1
        exit_code = 0
        for step in writes.after:
            if step.release():
                exit_code = 1
        return exit_code

    def _sign_out_unnamed(self, choice, writes, written):
        """After a failed write, sign out a credential this sign-in signed
        in that no profile names, as aws login does: nothing else would
        sign it out. Returns a sentence for the error, or ''."""
        if choice.storage is not Storage.DAEMON:
            return ''
        existing = self._existing
        if existing is not None and (
            existing.signed_in or not created_by_cli(existing)
        ):
            # Signed in before, or another tool's (aws sso logout's rule).
            return ''
        name = choice.target.group.credential_name()
        profiles = choice.target.session_profiles
        named = set(profiles.in_daemon + profiles.refused_pointed) | {
            section.name
            for section in written
            if section.kind is SectionKind.PROFILE
            and writes.sections[section].get(CREDENTIAL_DAEMON_KEY) == name
        }
        if named:
            return ''
        try:
            self.sign_in_backend.client().logout(name)
        except CredentialDaemonCredentialNotFoundError:
            self._signed_out = True
            return ''
        except CredentialDaemonError as e:
            return (
                f' The new session is still in the {CREDENTIAL_DAEMON} as '
                f"'{strip_control_characters(name)}', because it couldn't be "
                f'signed out: {end_sentence(strip_control_characters(str(e)))}'
            )
        self._signed_out = True
        return f' The new session was signed out of the {CREDENTIAL_DAEMON}.'

    def summary_lines(self, choice, writes):
        """The lines after a sign-in that worked, as ``(stdout, stderr)``
        lists. After a write that failed, not the lines that say what the
        write did."""
        out = []
        storage_line = None
        if not self._signed_out:
            storage_line = self.storage.storage_line(choice)
        if storage_line is not None:
            out.append(storage_line)
        err = []
        note = lines.broken_signer_note(choice.target.broken_signer)
        if note is not None:
            err.append(note)
        if writes.failed:
            return out, err
        if choice.storage is Storage.DAEMON:
            # The profiles other than the one signing in: that one is the
            # customer's own command.
            pointed = [
                name
                for name in writes.pointed(
                    choice.target.group.credential_name()
                )
                if name != choice.profile
            ]
            pointed_line = lines.pointed_line(pointed)
            if pointed_line is not None:
                out.append(pointed_line)
        saved_line = self.storage.saved_line(choice)
        if saved_line is not None:
            out.append(saved_line)
        out.extend(writes.changed)
        # The moved lines, and what a move kept or left.
        for step in writes.after:
            out.extend(getattr(step, 'lines', ()))
            err.extend(getattr(step, 'notes', ()))
        return out, err

    def _write(self, section, values):
        path = os.path.expanduser(
            self.session.get_config_variable('config_file')
        )
        self._config_writer.update_config(
            dict(values, __section__=_section_name(path, section)),
            path,
        )


def _section_name(path, section):
    # The section botocore reads, as written, so the writer updates it in
    # place. For example, [profile "my p"] or [profile default] for a
    # profile, or [sso-session "my s"]: written as aws configure names them,
    # [profile 'my p'] or [default], the writer would add a section, and
    # botocore would read only the new one. With more than one, it's the last,
    # which botocore reads. The writer still matches a decoy such as
    # [profile "dev"] above [profile dev] first, as with aws configure set. A
    # section the file doesn't have yet gets the name aws configure gives
    # it.
    try:
        config = raw_config_parse(path)
    except ConfigNotFound:
        config = {}
    found = config_sections(config, section.kind, section.name)
    if found:
        return found[-1]
    if section.kind is SectionKind.SSO_SESSION:
        return get_section_header('sso-session', section.name)
    return profile_to_section(section.name)


def _in_a_group(session, profile_name):
    """Whether ``profile_name`` (None is the default profile) signs in with
    an SSO group (``profiles.sso_group``)."""
    return (
        sso_group(profile_config(session, profile_or_default(profile_name)))
        is not None
    )


def _write_failed(written, error):
    # Says which sections were written, so the customer can tell what the
    # config holds now.
    if written:
        shown = ', '.join(_section_label(section) for section in written)
        done = f'Written so far: {shown}.'
    else:
        done = 'Nothing was written.'
    reason = end_sentence(strip_control_characters(str(error)))
    return (
        f"Signed in, but the config file wasn't updated: {reason} {done} "
        'Sign in again to finish.'
    )


def _section_label(section):
    shown = strip_control_characters(section.name)
    if section.kind is SectionKind.SSO_SESSION:
        return f"sso-session '{shown}'"
    return f"profile '{shown}'"
