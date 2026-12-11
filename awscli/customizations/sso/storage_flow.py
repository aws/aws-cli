# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where an SSO sign-in's credentials go, and what it writes to the config."""

import os
import sys
from dataclasses import dataclass, field, replace

from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY
from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.exceptions import ConfigParseError

from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.command import (
    refuses_redirect_port,
)
from awscli.customizations.credential_daemon.plan import (
    ABSENT,
    Edit,
    Expect,
    NotAsPlanned,
    PlanWriter,
    Stage,
)
from awscli.customizations.credential_daemon.release import AfterWrite
from awscli.customizations.credential_daemon.sessions import (
    leftover_credential_process,
    warn_leftover_credential_process,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.ask import (
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    profile_config,
    profile_or_default,
    refuse_shadowed_sections,
)
from awscli.customizations.credential_daemon.storage.snapshot import (
    CONFIG_FILE,
    ConfigSnapshot,
)
from awscli.customizations.credential_daemon.storage.sso_cache import (
    token_file_exists,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    DAEMON,
    FILE,
    Kind,
    Mode,
    Section,
    SectionKind,
    Source,
    Storage,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.sso import utils as sso_utils
from awscli.customizations.sso.credential_daemon import (
    SignOutReplaced,
    SSOSignIn,
)
from awscli.customizations.sso.facts import (
    read_sso_target,
    session_writable,
    sso_group,
    with_new_profile,
)
from awscli.customizations.sso.file_move import MoveIn, MoveOut
from awscli.customizations.sso.rules import SSO_RULES
from awscli.customizations.utils import uni_print


@dataclass
class SSOWrites:
    """What one SSO sign-in writes once it has worked.

    ``sections`` maps each ``Section`` to the values written there; a
    value of None removes the key. ``after`` is the steps
    (``release.AfterWrite``) to run after the write, in order. ``stage``
    makes them one write of the config file.
    """

    sections: dict = field(default_factory=dict)
    after: list = field(default_factory=list)
    # Whether the write failed (``write_failed``).
    failed: bool = False
    # Lines saying what the write changed that the customer didn't ask
    # for, printed once it worked.
    changed: list = field(default_factory=list)
    # Warnings about what the sign-in left as it was, printed after it
    # worked, whether or not the write did.
    warnings: list = field(default_factory=list)
    # The header each of the command's own sections is written under
    # (``write_first``); the rest get ``_section_name``'s.
    headers: dict = field(default_factory=dict)
    # ``(section, values)`` the command adds after the sign-in's, such as
    # aws sso login's new sso_region. They aren't read back.
    also: list = field(default_factory=list)

    def add(self, section, values):
        """Add ``values`` to ``section``'s, over any a planner added
        before."""
        if values:
            self.sections.setdefault(section, {}).update(values)

    def write_first(self, own):
        """The command's own sections, ``own`` (``(section, header,
        values)`` in order), first in the write, each with what the
        planners added for it after its own values: aws configure sso's
        profile and sso-session."""
        sections = {}
        for section, header, values in own:
            merged = {**values, **self.sections.get(section, {})}
            if merged:
                sections[section] = merged
                self.headers[section] = header
        for section, values in self.sections.items():
            sections.setdefault(section, values)
        self.sections = sections

    def pointed(self, credential_name):
        """The profiles this write points at ``credential_name``, in
        order."""
        return [
            section.name
            for section, values in self.sections.items()
            if section.kind is SectionKind.PROFILE
            and values.get(CREDENTIAL_DAEMON_KEY) == credential_name
        ]

    def stage(self, path):
        """The write as one ``Stage`` of the config file at ``path``,
        expected to leave each storage key where botocore reads it."""
        edits = []
        expects = []
        for section, values in self.sections.items():
            header = self.headers.get(section) or _section_name(path, section)
            edits.append(Edit(CONFIG_FILE, header, dict(values)))
            for key in _CHECKED_KEYS:
                if key in values:
                    value = values[key]
                    expects.append(
                        Expect(
                            CONFIG_FILE,
                            section,
                            key,
                            ABSENT if value is None else value,
                        )
                    )
        for section, values in self.also:
            header = self.headers.get(section) or _section_name(path, section)
            edits.append(Edit(CONFIG_FILE, header, dict(values)))
        return Stage(tuple(edits), tuple(expects))


# The keys a sign-in's write is read back for: whether a profile uses the
# credential daemon, and the saved answer. For example, an edit that left
# Credential_Daemon = login.dev on dev, which botocore reads as
# credential_daemon, fails the write rather than leaving dev on login.dev.
_CHECKED_KEYS = (CREDENTIAL_DAEMON_KEY, CREDENTIAL_STORAGE)


class LeftoverCredentialProcess(AfterWrite):
    """After a sign-in that pointed profiles at the credential daemon:
    warn, as aws login does, for each one that still runs a
    ``credential_process``. The credential daemon wins, but older tools
    run it."""

    def __init__(self, session, profiles, credential_name):
        super().__init__()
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
    # aws configure sso's first plan for a legacy group has no profile to
    # hold the answer yet: the plan made once it's named writes it there.
    if plan.profile_values and plan.profile is not None:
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
    peers = choice.target.sso.peers
    name = peers.credential_name
    # Each eligible profile, already pointed or not: one with the name
    # already gets no write. A profile that names another credential, such
    # as login.dev, isn't eligible and keeps it, unless it's the one signing
    # in, which replace_credential replaces. For example, with dev and
    # prod on sso_session = acme, both get credential_daemon = sso.acme.
    # A profile added later is pointed at the next sign-in, so a write that
    # failed is finished by the next one.
    pointed = list(peers.in_daemon)
    for profile in peers.eligible:
        if profile in peers.in_daemon:
            continue
        writes.add(
            Section(SectionKind.PROFILE, profile),
            {CREDENTIAL_DAEMON_KEY: name},
        )
        pointed.append(profile)
    return LeftoverCredentialProcess(flow.session, pointed, name)


def _still_forced(choice):
    # Whether what forced files is still there once the write is done.
    # For example, aws configure sso --profile ci, where ci had only
    # sso_session = acme: the sign-in uses files, as decided before the
    # browser, but the write gives ci an account and a role, so nothing
    # reads acme's token any more (the peers as written). Then acme's
    # saved daemon and dev's credential_daemon = sso.acme stay, and the
    # next sign-in uses the credential daemon again.
    return choice.source is not Source.TOKEN_READER or bool(
        choice.target.sso.peers.token_readers
    )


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
    forced_by = choice.decision.forced_by
    if (
        forced_by is None
        or not _still_forced(choice)
        or not choice.decision.saved.says(Storage.DAEMON)
    ):
        return None
    writes.add(target.answer_section, {CREDENTIAL_STORAGE: FILE})
    writes.changed.append(lines.FILES_CHANGED_LINES[forced_by](target))
    return None


def replace_credential(flow, choice, writes):
    """When the profile signing in named another credential: through the
    credential daemon, sign that one out once the write pointed the
    profile at the group's; with files, remove the pointer."""
    # For example, [profile dev] on sso_session = acme with
    # credential_daemon = login.dev, from an aws login before it got its
    # SSO settings: aws sso login --profile dev points dev at sso.acme
    # (point_profiles, so nothing to add here) and signs login.dev out, as
    # aws logout would, unless another profile still uses it. The write
    # erases the trigger: once dev names sso.acme, the next sign-in has
    # nothing to replace. The write is all or nothing, so one that fails
    # leaves login.dev on dev, and the next sign-in replaces it.
    peers = choice.target.sso.peers
    if peers.signer_replaces is None:
        return None
    signer = Section(SectionKind.PROFILE, choice.profile)
    if choice.storage is Storage.FILE and flow.keeps_pointer(choice.profile):
        # A no to remove_pointer_question: nothing is written, and dev
        # keeps login.dev, with a warning that it doesn't use this sign-in
        # (confirm_pointer_removal).
        writes.warnings.append(
            lines.kept_pointer_warning(choice.profile, peers.signer_replaces)
        )
        return None
    if choice.storage is Storage.FILE:
        # With files, such as a no to the question: dev's
        # credential_daemon = login.dev is removed in the write, with one
        # line, and login.dev isn't signed out. Else dev would keep using
        # the old aws login session: tools read credential_daemon before
        # the SSO settings, while upstream reads SSO before login_session,
        # so there a stale login_session is ignored. Only dev, the profile
        # the customer signed in through: another profile that names
        # login.dev keeps it, and so login.dev stays signed in for it. A
        # write that fails leaves the pointer, and the next sign-in
        # removes it.
        writes.add(signer, {CREDENTIAL_DAEMON_KEY: None})
        writes.changed.append(lines.removed_pointer_line(choice.profile))
        return None
    return SignOutReplaced(
        flow.session,
        choice.profile,
        peers.signer_replaces,
        client=flow.sign_in_backend.client(),
    )


def copy_to_group(flow, choice, writes):
    """For a legacy group, whose profiles each hold the answer: the answer
    of the profile signing in, on every other profile in the group that
    says something else."""
    # For example, old and old2 on sso_start_url =
    # https://acme.awsapps.com/start, with no credential_storage: a yes
    # through old saves daemon on old (save_answer) and here on old2, with
    # "Changed credential_storage for profile 'old2' to daemon.". If they
    # disagree, the profile signing in wins; an invalid value elsewhere is
    # overwritten. A variable answer is never saved, so nothing is copied
    # then. It recovers by itself: members that still differ are changed at
    # the next sign-in.
    target = choice.target
    if not target.sso.group.members_hold_answer:
        return None
    if choice.source is Source.PROFILE:
        # No answer, and a profile in the group was already in the
        # credential daemon, so the group signs in there. A profile that
        # says file itself, such as old2 with credential_storage = file
        # (the one signing in included, when aws configure sso writes it),
        # is changed to daemon: else the next sign-in through it would move
        # the whole group back. One that says nothing is left as it is.
        for profile, setting in target.sso.peers.member_storage:
            if setting.says_other_than(Storage.DAEMON):
                writes.add(
                    Section(SectionKind.PROFILE, profile),
                    {CREDENTIAL_STORAGE: DAEMON},
                )
                writes.changed.append(
                    lines.member_changed_line(profile, DAEMON)
                )
        return None
    answer = _answer_after_write(choice, writes)
    if answer is None:
        if choice.decision.forced_by is not None and _still_forced(choice):
            _change_daemon_members_to_file(choice, writes)
        return None
    for profile, setting in target.sso.peers.member_storage:
        if profile == target.profile:
            continue
        if setting.says(Storage(answer)):
            continue
        writes.add(
            Section(SectionKind.PROFILE, profile), {CREDENTIAL_STORAGE: answer}
        )
        writes.changed.append(lines.member_changed_line(profile, answer))
    return None


def _change_daemon_members_to_file(choice, writes):
    # A group that signs in with files whatever its answer says, through a
    # profile with no answer of its own: each other member that says daemon
    # is changed to file, as an sso-session's saved daemon is
    # (keep_session_on_files). For example, aws sso login --profile tok,
    # where tok has only sso_start_url and sso_region and reads the
    # group's token, and old says daemon: old gets credential_storage =
    # file, with "Changed credential_storage for profile 'old' to file.".
    # Else the next sign-in through old would say daemon and get files
    # again. Members that say nothing, file or an invalid value are left
    # as they are: nothing asked for the daemon there.
    target = choice.target
    for profile, setting in target.sso.peers.member_storage:
        if profile == target.profile:
            continue
        if setting.says(Storage.DAEMON):
            writes.add(
                Section(SectionKind.PROFILE, profile),
                {CREDENTIAL_STORAGE: FILE},
            )
            writes.changed.append(lines.member_changed_line(profile, FILE))


def _answer_after_write(choice, writes):
    # The signing profile's credential_storage once the write is done, as
    # the setting's value: what save_answer or keep_session_on_files
    # writes, else a valid saved one. None when there's none to copy.
    planned = writes.sections.get(choice.target.answer_section, {})
    if CREDENTIAL_STORAGE in planned:
        return planned[CREDENTIAL_STORAGE]
    if choice.source is Source.SAVED:
        return DAEMON if choice.storage is Storage.DAEMON else FILE
    return None


def move_in(flow, choice, writes):
    """Through the credential daemon, when a sign-in with files left the
    group's token file: delete it, with the client registration and the
    pointed profiles' cached role credentials, once the write worked."""
    # For example, acme signed in with files before, and now says daemon:
    # ~/.aws/sso/cache keeps a plaintext token and client secret that no
    # profile reads once they point at sso.acme. A file that can't be
    # deleted is named and exits 1. The token file goes last, so while
    # it's left the next sign-in through the credential daemon tries
    # again.
    if choice.storage is not Storage.DAEMON:
        return None
    if not token_file_exists(choice.target.sso.group, flow.token_dir()):
        return None
    return MoveIn(
        flow.session, choice.target, flow.token_dir(), flow.credentials_dir()
    )


def move_out(flow, choice, writes):
    """With files, when profiles point at the group's credential: remove
    the pointers in the write, then sign the credential out of the
    credential daemon."""
    # For example, credential_storage = file on acme after it was in the
    # credential daemon: dev and prod drop credential_daemon = sso.acme and
    # read the token file this sign-in writes, and sso.acme is signed out.
    # Also under AWS_CREDENTIAL_STORAGE=file, which saves no answer: the
    # move itself is lasting. And when extra scopes or a profile reading
    # the token force files on a session saved as daemon: the same write
    # changes the answer to file (keep_session_on_files), so nothing is
    # left pointing at a credential no sign-in renews. A sign-in through
    # the profile that reads the token, such as aws sso login --profile ci
    # with only sso_session = acme, moves acme out too, as one through dev
    # does. The write is all or nothing, so one that fails leaves the
    # pointers, and the next sign-in moves the session out again.
    target = choice.target
    peers = target.sso.peers
    if choice.storage is not Storage.FILE or not peers.in_daemon:
        return None
    if not _still_forced(choice):
        # Files for this run only (_still_forced).
        return None
    for profile in peers.in_daemon:
        writes.add(
            Section(SectionKind.PROFILE, profile),
            {CREDENTIAL_DAEMON_KEY: None},
        )
    return MoveOut(flow.session, target, client=flow.sign_in_backend.client())


# What a config write that failed raises, for its failure text.
WRITE_ERRORS = (ConfigurationError, ConfigParseError, OSError)


# In order: later planners can update the values earlier ones added.
PLANNERS = (
    save_answer,
    keep_session_on_files,
    copy_to_group,
    point_profiles,
    replace_credential,
    move_in,
    move_out,
)


class SSOStorageFlow:
    """Decides where one SSO sign-in's credentials go, plans its config
    writes, signs in through the credential daemon, and writes them."""

    def __init__(
        self,
        session,
        storage=None,
        sign_in=None,
        config_writer=None,
        token_dir=None,
        credentials_dir=None,
    ):
        self.session = session
        self.storage = storage or CredentialStorage(session)
        self.sign_in_backend = sign_in or SSOSignIn(session)
        self._config_writer = config_writer or ConfigFileWriter()
        self._existing = False
        self._token_dir = token_dir
        self._credentials_dir = credentials_dir
        # Profile name: the answer to remove_pointer_question, asked once
        # per command (confirm_pointer_removal).
        self._pointer_answers = {}
        # Whether the note on why a session its config keeps on files
        # signed in with files was printed before that question.
        self._files_note_printed = False

    def token_dir(self):
        """Where a sign-in with files caches the SSO token and client
        registration."""
        # Read from the sso commands' setting each time, as they read it.
        return self._token_dir or sso_utils.SSO_TOKEN_DIR

    def credentials_dir(self):
        """Where the CLI caches the role credentials a sign-in with files
        gets."""
        return self._credentials_dir or sso_utils.AWS_CREDS_CACHE_DIR

    def choose(
        self,
        profile_name,
        sso_session=None,
        redirect_port=None,
        use_device_code=False,
        **session_facts,
    ):
        """The ``Choice`` for a sign-in of ``profile_name``'s SSO group, or
        of ``sso_session`` when given, or None when the profile is in no
        group the credential daemon signs in, so the command signs in with
        files as before. Fails before any prompt, write or browser when
        the sign-in can't go where it's decided. ``session_facts`` go to
        ``facts.read_sso_target`` (aws configure sso's ``adds_profile``,
        ``session_config`` and, for a legacy group, ``start_url``)."""
        if sso_session is not None and not session_writable(sso_session):
            # Such as aws sso login --sso-session 'a]b' (session_writable).
            return None
        named = sso_session is not None or 'start_url' in session_facts
        group = _group_for(self.session, profile_name, named)
        if not named and group is None:
            # Such as a profile with neither sso_session nor sso_start_url:
            # upstream's own error, and its credential_storage isn't read,
            # so nothing about it refuses the sign-in.
            return None
        if (
            group is not None
            and group.members_hold_answer
            and ']' in profile_or_default(profile_name)
        ):
            # aws sso login --profile 'old]x': a legacy group's answer goes
            # in the signing profile's own section, which the config writer
            # can't find for [profile old]x], as for [sso-session "a]b"]
            # (facts.session_writable): files, as before. aws configure
            # sso writes the profile it adds itself, so its name doesn't
            # matter there.
            return None
        # A group that signs in with a device code listens on no port, so
        # --redirect-port is ignored for it, as upstream ignores it for
        # legacy profiles.
        port_refused = refuses_redirect_port(
            redirect_port,
            not (
                use_device_code
                or (group is not None and group.device_code_only)
                or 'start_url' in session_facts
            ),
        )
        # A sign-in the credential daemon can't listen for isn't asked
        # about it, as aws login isn't; one that goes there without asking
        # gets the port error.
        decision = self.storage.decision_for(
            profile_name,
            Mode(Kind.SSO, may_ask=not port_refused),
            read=read_sso_target,
            rules=SSO_RULES,
            sso_session=sso_session,
            **session_facts,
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
            self._existing = self.sign_in_backend.check_credential(target)
        # After the note above: it says why there was no question.
        self.confirm_pointer_removal(
            choice, choice.profile, target.sso.peers.signer_replaces
        )
        return choice

    def confirm_pointer_removal(
        self, choice, profile, replaces, before_sign_in=True
    ):
        """Before a sign-in with files that wasn't asked about storage, in a
        terminal: ask whether to remove ``profile``'s credential_daemon,
        which names another credential, ``replaces`` (None: nothing to
        ask). Asked once per profile per command; ``replace_credential``
        acts on the answer. aws configure sso without --profile asks after
        the browser, once the profile is named (its ``writes_for``), so
        with ``before_sign_in`` False."""
        # For example, [profile dev] on sso_session = acme with
        # credential_daemon = login.dev, and aws sso login --profile dev
        # while the credential daemon isn't running, or with --redirect-port
        # 80. Nobody chose files, so the customer may not expect the sign-in
        # to take dev off login.dev: they're asked first, before the
        # browser, so a no wastes no sign-in. The customer chose files with
        # a no to the storage question, a saved file or
        # AWS_CREDENTIAL_STORAGE=file, so those remove it without asking.
        # With no terminal nobody can answer, so it's removed too, as
        # before, with its line.
        #
        # A session its config keeps on files is asked too, since nobody
        # chose files there either. For example, [sso-session acme] with
        # sso_registration_scopes = sso:account:access,codewhisperer:
        # completions, or with [profile ci] on it that has only
        # sso_session = acme and reads acme's token: aws sso login
        # --profile dev uses files whatever the answer says, so the
        # customer may not expect it to take dev off login.dev either.
        # Unless the customer chose files themselves: a saved file or
        # AWS_CREDENTIAL_STORAGE=file removes it without asking, as for any
        # session. The note that says why the sign-in uses files prints
        # first, so the question makes sense, and not again in the summary.
        if (
            replaces is None
            or profile in self._pointer_answers
            or choice.storage is not Storage.FILE
            or not self.storage.in_a_terminal()
        ):
            return
        if choice.decision.forced_by is not None:
            if lines.chose_files(choice.decision):
                return
            note = self.storage.storage_line(
                choice, before_sign_in=before_sign_in
            )
            if note is not None:
                uni_print(f'{note}\n')
                self._files_note_printed = True
        elif choice.source is not Source.DEFAULT:
            return
        self._pointer_answers[profile] = self.storage.confirm(
            lines.remove_pointer_question(profile, replaces)
        )

    def keeps_pointer(self, profile):
        """Whether the customer said no to removing ``profile``'s
        credential_daemon (``confirm_pointer_removal``)."""
        return self._pointer_answers.get(profile) is False

    @property
    def existing(self):
        """Whether the credential daemon had the group's credential before
        this sign-in (``SSOSignIn.check_credential``)."""
        return self._existing

    def with_profile(self, choice, name, values):
        """``choice`` for the profile ``name`` that aws configure sso
        writes with ``values``, once it has a name: the same storage,
        source and answer, with the group's peers read again
        (``facts.with_new_profile``)."""
        # Not decided again: that could ask a second question after the
        # browser. The answer stands as given before it.
        target = with_new_profile(
            choice.target,
            self.session.full_config,
            name,
            values,
        )
        return replace(
            choice, decision=replace(choice.decision, target=target)
        )

    def plan(self, choice):
        """The ``SSOWrites`` for ``choice``. A write the credentials file
        would override is refused now. aws sso login plans once, before
        the browser; aws configure sso plans then and again once the
        profile it adds has a name."""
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
        """Once the sign-in has worked: ``write``, then ``run_after``.
        Returns 1 if the write failed or a step left something behind,
        else 0."""
        try:
            self.write(writes)
        except WRITE_ERRORS as e:
            return self.write_failed(writes, e)
        return self.run_after(writes)

    def write(self, writes):
        """Write ``writes`` in one write of the config file
        (``SSOWrites.stage``). Raises one of ``WRITE_ERRORS``, and leaves
        the file as it was then."""
        # Again at the write: the credentials file may have changed while
        # the browser was open.
        refuse_shadowed_sections(self.session, writes.sections)
        self._plan_writer().write(writes.stage(self._config_path()))

    def run_after(self, writes):
        """Once ``writes`` is written: each ``after`` step. Returns 1 if
        one left something behind, else 0."""
        exit_code = 0
        for step in writes.after:
            if step.release():
                exit_code = 1
        return exit_code

    def write_failed(self, writes, error):
        """After a write that failed with ``error``: say so. Nothing was
        written, so no step runs: each one is for a write that worked.
        Returns 1."""
        uni_print(f'{_write_failed(error)}\n', sys.stderr)
        writes.failed = True
        return 1

    def summary_lines(self, choice, writes):
        """The lines after a sign-in that worked, as ``(stdout, stderr)``
        lists. After a write that failed, not the lines that say what the
        write did."""
        out = []
        storage_line = None
        if not self._files_note_printed:
            storage_line = self.storage.storage_line(choice)
        if storage_line is not None:
            out.append(storage_line)
        err = []
        note = lines.broken_signer_note(choice.target.sso.peers.broken_signer)
        if note is not None:
            err.append(note)
        # True whether or not the write worked: it wouldn't have changed
        # the profile.
        err.extend(writes.warnings)
        if writes.failed:
            return out, err
        if choice.storage is Storage.DAEMON:
            # The profiles other than the one signing in: that one is the
            # customer's own command.
            pointed = [
                name
                for name in writes.pointed(
                    choice.target.sso.peers.credential_name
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
        # The moved lines, after what the write changed, and what a move
        # kept or left.
        for step in writes.after:
            out.extend(step.lines)
            err.extend(step.notes)
        return out, err

    def _config_path(self):
        return os.path.expanduser(
            self.session.get_config_variable('config_file')
        )

    def _plan_writer(self):
        return PlanWriter(
            {CONFIG_FILE: self._config_path()}, writer=self._config_writer
        )


def _section_name(path, section):
    # The section botocore reads, as written (ConfigSnapshot.write_header).
    return ConfigSnapshot({CONFIG_FILE: path}).write_header(
        section.kind, section.name
    )


def _group_for(session, profile_name, named):
    """The SSO group ``profile_name`` (None is the default profile) signs
    in with (``facts.sso_group``), or None; None too for a sign-in that
    names its group itself (``named``)."""
    if named:
        return None
    return sso_group(profile_config(session, profile_or_default(profile_name)))


def _write_failed(error):
    reason = end_sentence(strip_control_characters(str(error)))
    if isinstance(error, NotAsPlanned):
        # Signing in again would plan the same edit, such as a removal of
        # credential_daemon from a section that spells it
        # Credential_Daemon: the section needs a hand edit first.
        return (
            f"Signed in, but the config file wasn't updated: {reason} Edit "
            'that section, then sign in again.'
        )
    return (
        f"Signed in, but the config file wasn't updated: {reason} Nothing "
        'was written. Sign in again to finish.'
    )
