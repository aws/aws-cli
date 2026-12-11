# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where an SSO sign-in's credentials go, and what it writes to the config."""

import os
import sys
from dataclasses import dataclass, field, replace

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
    with_new_profile,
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
    normalize,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.sso import utils as sso_utils
from awscli.customizations.sso.credential_daemon import (
    SignOutReplaced,
    SSOSignIn,
)
from awscli.customizations.sso.file_move import MoveToDaemon, MoveToFiles
from awscli.customizations.utils import uni_print


@dataclass
class SSOWrites:
    """What one SSO sign-in writes, and the steps to run after the write."""

    sections: dict = field(default_factory=dict)
    after: list = field(default_factory=list)
    # Whether a write failed (``write_failed``).
    failed: bool = False
    # Lines for changes the customer didn't ask for.
    changed: list = field(default_factory=list)
    # Warnings about what the sign-in left as it was.
    warnings: list = field(default_factory=list)

    def add(self, section, values):
        """Add ``values`` to ``section``'s, over earlier ones."""
        if values:
            self.sections.setdefault(section, {}).update(values)

    def pop_for(self, section):
        """Take ``section``'s values out of the write, for a command that
        writes that section itself (aws configure sso), or {}."""
        return self.sections.pop(section, {})

    def pointed(self, credential_name):
        """The profiles this write points at ``credential_name``."""
        return [
            section.name
            for section, values in self.sections.items()
            if section.kind is SectionKind.PROFILE
            and values.get(CREDENTIAL_DAEMON_KEY) == credential_name
        ]


class LeftoverCredentialProcess:
    """Warns for each pointed profile that has a ``credential_process``."""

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
    """Writes a new answer to the section that holds it."""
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
    """Points every profile that can read the group's credential at it."""
    if choice.storage is not Storage.DAEMON:
        return None
    session_profiles = choice.target.session_profiles
    name = choice.target.group.credential_name()
    # Profiles already pointed, or naming another credential, get no write;
    # replace_credential replaces it for the profile signing in.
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


def _still_forced(choice):
    # Whether what forced files is still there once the write is done.
    # For example, aws configure sso --profile ci, where ci had only
    # sso_session = acme: the sign-in uses files, as decided before the
    # browser, but the write gives ci an account and a role, so nothing
    # reads acme's token any more (its profiles as written). Then acme's
    # saved daemon and dev's credential_daemon = sso.acme stay, and the
    # next sign-in uses the credential daemon again.
    return choice.source is not Source.TOKEN_READER or bool(
        choice.target.session_profiles.token_readers
    )


def keep_session_on_files(flow, choice, writes):
    """Rewrites a saved daemon answer to file for a session that uses files."""
    target = choice.target
    changed_line = lines.FILES_CHANGED_LINES.get(choice.source)
    if (
        changed_line is None
        or not _still_forced(choice)
        or not lines.saves_daemon(target)
    ):
        return None
    writes.add(target.answer_section, {CREDENTIAL_STORAGE: FILE})
    writes.changed.append(changed_line(target))
    return None


def replace_credential(flow, choice, writes):
    """Sign out the credential the profile named, or remove its pointer."""
    # dev's section is written last: a failed write then leaves the old
    # credential for the next sign-in to replace.
    session_profiles = choice.target.session_profiles
    if session_profiles.signer_replaces is None:
        return None
    signer = Section(SectionKind.PROFILE, choice.profile)
    if choice.storage is Storage.FILE and flow.keeps_pointer(choice.profile):
        # A no: nothing is written and dev keeps its credential.
        writes.warnings.append(
            lines.kept_pointer_warning(
                choice.profile, session_profiles.signer_replaces
            )
        )
        return None
    if choice.storage is Storage.FILE:
        # With files, remove only the signing-in profile's pointer, without
        # signing the credential out.
        writes.add(signer, {CREDENTIAL_DAEMON_KEY: None})
        writes.changed.append(lines.removed_pointer_line(choice.profile))
        return None
    if signer in writes.sections:
        writes.sections[signer] = writes.sections.pop(signer)
    return SignOutReplaced(
        flow.session,
        choice.profile,
        session_profiles.signer_replaces,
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
    if not target.group.members_hold_answer:
        return None
    if choice.source is Source.PROFILE:
        # No answer, and a profile in the group was already in the
        # credential daemon, so the group signs in there. A profile that
        # says file itself, such as old2 with credential_storage = file
        # (the one signing in included, when aws configure sso writes it),
        # is changed to daemon: else the next sign-in through it would move
        # the whole group back. One that says nothing is left as it is.
        for profile, raw in target.session_profiles.member_storage:
            if isinstance(raw, str) and normalize(raw) != DAEMON:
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
        if choice.source in lines.FILES_CHANGED_LINES and _still_forced(
            choice
        ):
            _change_daemon_members_to_file(choice, writes)
        return None
    for profile, raw in target.session_profiles.member_storage:
        if profile == target.profile:
            continue
        if isinstance(raw, str) and normalize(raw) == answer:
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
    for profile, raw in target.session_profiles.member_storage:
        if profile == target.profile:
            continue
        if isinstance(raw, str) and normalize(raw) == DAEMON:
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
    """Delete the file-cached SSO token and client registration."""
    # The token file goes last, so a failure leaves it for the next
    # sign-in to retry.
    if choice.storage is not Storage.DAEMON:
        return None
    if not token_file_exists(choice.target.group, flow.token_dir()):
        return None
    return MoveToDaemon(
        flow.session, choice.target, flow.token_dir(), flow.credentials_dir()
    )


def move_out(flow, choice, writes):
    """With files, remove the pointers in the write, then sign the credential out."""
    # The pointer removals are the plan's last sections, so a failed write
    # leaves one and the next sign-in retries.
    target = choice.target
    session_profiles = target.session_profiles
    moving = session_profiles.in_daemon + session_profiles.refused_pointed
    if choice.storage is not Storage.FILE or not moving:
        return None
    if not _still_forced(choice):
        # Files for this run only (_still_forced).
        return None
    for profile in moving:
        section = Section(SectionKind.PROFILE, profile)
        writes.add(section, {CREDENTIAL_DAEMON_KEY: None})
        writes.sections[section] = writes.sections.pop(section)
    return MoveToFiles(
        flow.session, target, client=flow.sign_in_backend.client()
    )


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
    """Decides where an SSO sign-in's credentials go and writes its config."""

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
        self._existing = None
        self._signed_out = False
        self._token_dir = token_dir
        self._credentials_dir = credentials_dir
        # Profile name: the answer to remove_pointer_question, once per command.
        self._pointer_answers = {}
        # Whether the note on why files are used was printed before the question.
        self._files_note_printed = False

    def token_dir(self):
        """Where a file sign-in caches the SSO token and registration."""
        # Read each time, as the sso commands do.
        return self._token_dir or sso_utils.SSO_TOKEN_DIR

    def credentials_dir(self):
        """Where the CLI caches role credentials from a file sign-in."""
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
        ``profiles.read_target`` (aws configure sso's ``adds_profile``,
        ``session_config`` and, for a legacy group, ``start_url``)."""
        if sso_session is not None and not session_writable(sso_session):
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
            # (profiles.session_writable): files, as before. aws configure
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
        # A port the credential daemon can't listen on means no question.
        decision = self.storage.decision_for(
            profile_name,
            Mode(Kind.SSO, may_ask=not port_refused),
            sso_session,
            **session_facts,
        )
        target = decision.target
        self.sign_in_backend.refuse_redirect_port(decision, port_refused)
        if port_refused and self.storage.would_ask(decision):
            # The port is the only reason the question isn't asked.
            uni_print(
                f'{lines.redirect_port_files_note(redirect_port)}\n',
                sys.stderr,
            )
        if not port_refused:
            # Fails before the question if the credential daemon isn't there.
            self.sign_in_backend.check_ready(decision)
        warning = lines.ignored_storage_warning(target)
        if warning is not None:
            uni_print(f'{warning}\n', sys.stderr)
        choice = self.storage.choose(decision)
        if choice.storage is Storage.DAEMON:
            # After the question, which may keep the sign-in on files.
            self._existing = self.sign_in_backend.check_credential(
                choice.decision
            )
        # After the note above: it says why there was no question.
        self.confirm_pointer_removal(
            choice, choice.profile, target.session_profiles.signer_replaces
        )
        return choice

    def confirm_pointer_removal(
        self, choice, profile, replaces, before_sign_in=True
    ):
        """Ask once per profile whether to remove the credential it names,
        ``replaces`` (None: nothing to ask)."""
        # Nobody chose files, so ask before the browser. A saved file,
        # AWS_CREDENTIAL_STORAGE=file, or no terminal removes it without asking.
        # A session its config keeps on files is asked too.
        if (
            replaces is None
            or profile in self._pointer_answers
            or choice.storage is not Storage.FILE
            or not self.storage.in_a_terminal()
        ):
            return
        if choice.source in lines.FILES_CHANGED_LINES:
            if lines.chose_files(choice.target):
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
        """Whether the customer said no to removing ``profile``'s pointer."""
        return self._pointer_answers.get(profile) is False

    @property
    def existing(self):
        """Whether the credential daemon had the group's credential before
        this sign-in (``SSOSignIn.check_credential``)."""
        return self._existing is not None

    def with_profile(self, choice, name, values):
        """``choice`` for the profile ``name`` that aws configure sso
        writes with ``values``, once it has a name: the same storage,
        source and answer, with the group's profiles read again
        (``profiles.with_new_profile``)."""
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
        """Sign ``choice``'s group in through the credential daemon."""
        return self.sign_in_backend.sign_in(
            choice, start_url, sso_region, existing=self._existing, **options
        )

    def finish(self, choice, writes, written=()):
        """Once the sign-in has worked: write ``writes.sections`` in one
        pass, then run each ``after`` step. Returns 1 if the write failed
        or a step left something behind, else 0. ``written`` is the
        sections the command wrote itself before (aws configure sso's)."""
        written = list(written)
        try:
            # The credentials file may have changed while the browser was open.
            refuse_shadowed_sections(self.session, writes.sections)
            for section, values in writes.sections.items():
                self._write(section, values)
                written.append(section)
        except WRITE_ERRORS as e:
            signed_out = self._sign_out_unnamed(choice, writes, written)
            return self.write_failed(writes, written, e, signed_out)
        exit_code = 0
        for step in writes.after:
            if step.release():
                exit_code = 1
        return exit_code

    def write_failed(self, writes, written, error, signed_out=''):
        """After a write that failed with ``error`` once ``written`` (the
        sections written, in order): say so, and what's left, with
        ``signed_out`` (``_sign_out_unnamed``'s sentence). Returns 1."""
        # No step runs: each one is for a write that worked. The sign-in
        # itself worked, and signing in again writes what's missing.
        uni_print(f'{_write_failed(written, error)}{signed_out}\n', sys.stderr)
        # A step whose trigger the written sections erased says how to
        # finish its part, since signing in again won't.
        for step in writes.after:
            note = getattr(step, 'write_failed_note', None)
            note = note(written) if note is not None else None
            if note is not None:
                uni_print(f'{note}\n', sys.stderr)
        writes.failed = True
        return 1

    def _sign_out_unnamed(self, choice, writes, written):
        """Sign out a new credential no profile names; return a sentence."""
        if choice.storage is not Storage.DAEMON:
            return ''
        existing = self._existing
        if existing is not None and (
            existing.signed_in or not created_by_cli(existing)
        ):
            # Signed in before, or another tool's.
            return ''
        name = choice.target.group.credential_name()
        profiles = choice.target.session_profiles
        # A profile aws configure sso wrote itself (not in writes.sections)
        # names it when it's eligible.
        named = set(profiles.in_daemon + profiles.refused_pointed) | {
            section.name
            for section in written
            if section.kind is SectionKind.PROFILE
            and (
                section.name in profiles.eligible
                if section not in writes.sections
                else writes.sections[section].get(CREDENTIAL_DAEMON_KEY)
                == name
            )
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
        """The ``(stdout, stderr)`` lines to print after the sign-in."""
        out = []
        storage_line = None
        if not self._signed_out and not self._files_note_printed:
            storage_line = self.storage.storage_line(choice)
        if storage_line is not None:
            out.append(storage_line)
        err = []
        note = lines.broken_signer_note(choice.target.broken_signer)
        if note is not None:
            err.append(note)
        # True whether or not the write worked.
        err.extend(writes.warnings)
        if writes.failed:
            return out, err
        if choice.storage is Storage.DAEMON:
            # Not the profile signing in.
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
        # The moved lines, after what the write changed.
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
    # The name as written in the file, so the writer updates that section
    # in place; with several, the last, which botocore reads.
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


def _group_for(session, profile_name, named):
    """The SSO group ``profile_name`` (None is the default profile) signs
    in with (``profiles.sso_group``), or None; None too for a sign-in that
    names its group itself (``named``)."""
    if named:
        return None
    return sso_group(profile_config(session, profile_or_default(profile_name)))


def _write_failed(written, error):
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
