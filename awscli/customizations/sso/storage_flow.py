# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where an SSO sign-in's credentials go, and what it writes to the config."""

import os
import sys
from dataclasses import dataclass, field, replace

from botocore.configloader import raw_config_parse
from botocore.credential_daemon.config import (
    CREDENTIAL_DAEMON_KEY,
    is_sso_profile_without_role,
)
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
    credentials_file_note,
    profile_config,
    profile_or_default,
    refuse_shadowed_sections,
    session_writable,
    sso_group,
    with_new_profile,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    DAEMON,
    FILE,
    ConfigSection,
    ConfigSectionKind,
    CredentialLocation,
    StorageContext,
    StorageDecisionSource,
    StorageQuestionKind,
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
    # Whether a write failed.
    failed: bool = False
    # Lines for changes the customer didn't ask for.
    changed: list = field(default_factory=list)
    # Warnings about what the sign-in left as it was.
    warnings: list = field(default_factory=list)
    # The command's own sections, written under upstream's headers.
    own: set = field(default_factory=set)

    def add(self, section, values):
        """Add ``values`` to ``section``'s, over earlier ones."""
        if values:
            self.sections.setdefault(section, {}).update(values)

    def add_own(self, section, values):
        """``add`` for a section the command writes itself."""
        self.own.add(section)
        self.add(section, values)

    def naming(self, credential_name):
        """The profiles this write sets to name ``credential_name``."""
        return [
            section.name
            for section, values in self.sections.items()
            if section.kind is ConfigSectionKind.PROFILE
            and values.get(CREDENTIAL_DAEMON_KEY) == credential_name
        ]


class LeftoverCredentialProcess:
    """Warns for each profile naming the credential with a ``credential_process``."""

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
    # A legacy group's first plan has no profile to hold the answer yet.
    if plan.profile_values and plan.profile is not None:
        writes.add(
            ConfigSection(ConfigSectionKind.PROFILE, plan.profile),
            plan.profile_values,
        )
    for section, values in plan.other_sections.items():
        writes.add(section, values)
    return None


def set_daemon_settings(flow, choice, writes):
    """Sets each profile that can read the group's credential to name it."""
    if choice.storage is not CredentialLocation.DAEMON:
        return None
    session_profiles = choice.target.session_profiles
    name = choice.target.group.credential_name()
    # Profiles already naming it, or naming another credential, get no write;
    # replace_credential replaces it for the profile signing in.
    named = list(session_profiles.in_daemon)
    for profile in session_profiles.eligible:
        if profile in session_profiles.in_daemon:
            continue
        writes.add(
            ConfigSection(ConfigSectionKind.PROFILE, profile),
            {CREDENTIAL_DAEMON_KEY: name},
        )
        named.append(profile)
    return LeftoverCredentialProcess(flow.session, named, name)


def _still_forced(choice):
    # Whether what forced files is still there once the write is done.
    return choice.source is not StorageDecisionSource.TOKEN_READER or bool(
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
    """Sign out the profile's credential, or remove its daemon setting."""
    # dev's section is written last: a failed write then leaves the old
    # credential for the next sign-in to replace.
    session_profiles = choice.target.session_profiles
    if session_profiles.signer_replaces is None:
        return None
    signer = ConfigSection(ConfigSectionKind.PROFILE, choice.profile)
    if choice.storage is CredentialLocation.FILE and flow.keeps_daemon_setting(
        choice.profile
    ):
        # A no: nothing is written and dev keeps its credential.
        replaces = session_profiles.signer_replaces
        writes.warnings.append(
            lines.kept_daemon_setting_warning(
                choice.profile,
                replaces,
                fails=flow.sign_in_backend.lists_other_kind(replaces),
            )
        )
        return None
    if choice.storage is CredentialLocation.FILE:
        # With files, remove only the signing-in profile's daemon setting,
        # without signing the credential out.
        writes.add(signer, {CREDENTIAL_DAEMON_KEY: None})
        writes.changed.append(
            lines.removed_daemon_setting_line(choice.profile)
        )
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
    """For a legacy group: the signing profile's answer on every other member."""
    # A variable answer is never saved, so nothing is copied then.
    target = choice.target
    if not target.group.members_hold_answer:
        return None
    if choice.source is StorageDecisionSource.PROFILE:
        # The group signs in to the daemon, so a member that says file is
        # changed to daemon, else its next sign-in moves the group back.
        for profile, raw in target.session_profiles.member_storage:
            if isinstance(raw, str) and normalize(raw) != DAEMON:
                writes.add(
                    ConfigSection(ConfigSectionKind.PROFILE, profile),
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
            ConfigSection(ConfigSectionKind.PROFILE, profile),
            {CREDENTIAL_STORAGE: answer},
        )
        writes.changed.append(lines.member_changed_line(profile, answer))
    return None


def _change_daemon_members_to_file(choice, writes):
    # A group on files whatever its answer says: each other member that
    # says daemon is changed to file, so its next sign-in agrees.
    target = choice.target
    for profile, raw in target.session_profiles.member_storage:
        if profile == target.profile:
            continue
        if isinstance(raw, str) and normalize(raw) == DAEMON:
            writes.add(
                ConfigSection(ConfigSectionKind.PROFILE, profile),
                {CREDENTIAL_STORAGE: FILE},
            )
            writes.changed.append(lines.member_changed_line(profile, FILE))


def _answer_after_write(choice, writes):
    # The signing profile's credential_storage once the write is done, or
    # None when there's none to copy.
    planned = writes.sections.get(choice.target.answer_section, {})
    if CREDENTIAL_STORAGE in planned:
        return planned[CREDENTIAL_STORAGE]
    if choice.source is StorageDecisionSource.SAVED:
        return DAEMON if choice.storage is CredentialLocation.DAEMON else FILE
    return None


def move_in(flow, choice, writes):
    """Delete the files a sign-in with files cached for the group."""
    # The token file goes last, so a failure leaves it for the next
    # sign-in to retry.
    if choice.storage is not CredentialLocation.DAEMON:
        return None
    step = MoveToDaemon(
        flow.session, choice.target, flow.token_dir(), flow.credentials_dir()
    )
    return step if step.has_files() else None


def move_out(flow, choice, writes):
    """With files, remove the daemon settings, then sign the credential out."""
    # The daemon setting removals are the plan's last sections, so a failed
    # write leaves one and the next sign-in retries.
    target = choice.target
    session_profiles = target.session_profiles
    moving = session_profiles.in_daemon + session_profiles.refused_named
    if choice.storage is not CredentialLocation.FILE or not moving:
        return None
    if not _still_forced(choice):
        # Files for this run only.
        return None
    for profile in moving:
        section = ConfigSection(ConfigSectionKind.PROFILE, profile)
        writes.add(section, {CREDENTIAL_DAEMON_KEY: None})
        writes.sections[section] = writes.sections.pop(section)
    return MoveToFiles(
        flow.session, target, client=flow.sign_in_backend.client()
    )


# In order: later planners can update the values earlier ones added.
PLANNERS = (
    save_answer,
    keep_session_on_files,
    copy_to_group,
    set_daemon_settings,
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
        # Profile name: the answer to remove_daemon_setting_question, once
        # per command.
        self._daemon_setting_answers = {}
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
        written_profile=None,
        configure_sso=False,
        **session_facts,
    ):
        """The ``Choice`` for the sign-in, or None to sign in with files;
        ``written_profile``: configure sso's (name, values) for --profile."""
        if sso_session is not None and not session_writable(sso_session):
            return None
        named = sso_session is not None or 'start_url' in session_facts
        group = _group_for(self.session, profile_name, named)
        if not named and group is None:
            # Upstream's own error: nothing here refuses the sign-in.
            return None
        if (
            group is not None
            and group.members_hold_answer
            and ']' in profile_or_default(profile_name)
        ):
            # The answer goes in the signing profile's section, which the
            # config writer can't find: files, as before.
            return None
        # A device code sign-in listens on no port, so --redirect-port is
        # ignored.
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
            StorageContext(StorageQuestionKind.SSO, may_ask=not port_refused),
            sso_session,
            **session_facts,
        )
        target = decision.target
        self._refuse_credentials_file_setting(
            target, profile_name, written_profile, configure_sso
        )
        self.sign_in_backend.refuse_redirect_port(decision, port_refused)
        self.storage.print_port_note(decision, port_refused, redirect_port)
        if not port_refused:
            # Fails before the question if the credential daemon isn't there.
            self.sign_in_backend.check_ready(decision)
        warning = lines.ignored_storage_warning(target)
        if warning is not None:
            uni_print(f'{warning}\n', sys.stderr)
        choice = self.storage.choose(decision)
        if choice.storage is CredentialLocation.DAEMON:
            # After the question, which may keep the sign-in on files.
            self._existing = self.sign_in_backend.check_credential(
                choice.decision
            )
        # After the note above: it says why there was no question.
        self.confirm_daemon_setting_removal(
            choice, choice.profile, target.session_profiles.signer_replaces
        )
        return choice

    def _refuse_credentials_file_setting(
        self, target, profile_name, written_profile, configure_sso
    ):
        if written_profile is not None:
            profile_name = written_profile[0]
            target = with_new_profile(
                target, self.session.full_config, *written_profile
            )
        elif configure_sso:
            # Named after the browser, and checked then.
            return
        self.refuse_credentials_file_setting(
            profile_or_default(profile_name),
            target.session_profiles.signer_replaces,
            configure_sso=configure_sso,
        )

    def refuse_credentials_file_setting(
        self, profile, replaces, configure_sso
    ):
        """Refuse when the credentials file sets the ``replaces`` setting
        of ``profile``, which a sign-in can't remove from there."""
        if replaces is not None and credentials_file_note(
            self.session, profile
        ):
            raise self.daemon_setting_error(
                profile, replaces, asked=False, configure_sso=configure_sso
            )

    def daemon_setting_error(self, profile, credential, asked, configure_sso):
        """The error for keeping ``profile``'s ``credential``; ``asked``:
        after a no."""
        return ConfigurationError(
            lines.daemon_setting_refusal(
                profile,
                credential,
                asked=asked,
                origin=credentials_file_note(self.session, profile),
                unpaired=is_sso_profile_without_role(
                    profile_config(self.session, profile)
                ),
                fails=self.sign_in_backend.lists_other_kind(credential),
                configure_sso=configure_sso,
            )
        )

    def confirm_daemon_setting_removal(
        self, choice, profile, replaces, before_sign_in=True
    ):
        """Asks once per profile whether to remove the credential ``replaces``."""
        # Asked before the browser unless files were chosen or there's no terminal.
        if (
            replaces is None
            or profile in self._daemon_setting_answers
            or choice.storage is not CredentialLocation.FILE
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
                self.storage.print_with_question(f'{note}\n')
                self._files_note_printed = True
        elif choice.source is not StorageDecisionSource.DEFAULT:
            return
        self._daemon_setting_answers[profile] = self.storage.confirm(
            lines.remove_daemon_setting_question(profile, replaces)
        )

    def keeps_daemon_setting(self, profile):
        """Whether the customer said no to removing ``profile``'s setting."""
        return self._daemon_setting_answers.get(profile) is False

    @property
    def existing(self):
        """Whether the credential daemon had the group's credential."""
        return self._existing is not None

    def with_profile(self, choice, name, values):
        """``choice`` for the profile ``name``, with the group's profiles read again."""
        # Not decided again: that could ask a second question after the
        # browser.
        target = with_new_profile(
            choice.target,
            self.session.full_config,
            name,
            values,
        )
        return replace(
            choice, decision=replace(choice.decision, target=target)
        )

    def plan(self, choice, writes=None):
        """The ``SSOWrites`` for ``choice``, added to ``writes``; a write the
        credentials file would override is refused now."""
        if writes is None:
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

    def finish(
        self,
        choice,
        writes,
        raise_own_errors=False,
        retry='Sign in again to finish.',
    ):
        """Write the sections, run the steps, and return the exit code.

        ``raise_own_errors``: a failed write of one of ``writes.own`` raises,
        as upstream's do. ``retry`` ends a failed write's message.
        """
        written = []
        section = None
        try:
            # The credentials file may have changed while the browser was open.
            refuse_shadowed_sections(self.session, writes.sections)
            for section, values in writes.sections.items():
                self._write(section, values, own=section in writes.own)
                written.append(section)
        except (ConfigurationError, ConfigParseError, OSError) as e:
            if raise_own_errors and section in writes.own:
                raise
            # No step runs: each is for a write that worked.
            signed_out = self._sign_out_unnamed(choice, writes, written)
            uni_print(
                f'{_write_failed(written, e, retry)}{signed_out}\n', sys.stderr
            )
            # Say how to finish when the written sections erased the trigger.
            for step in writes.after:
                note = getattr(step, 'write_failed_note', None)
                note = note(written) if note is not None else None
                if note is not None:
                    uni_print(f'{note}\n', sys.stderr)
            writes.failed = True
            return 1
        exit_code = 0
        for step in writes.after:
            if step.release():
                exit_code = 1
        return exit_code

    def _sign_out_unnamed(self, choice, writes, written):
        """Sign out a new credential no profile names; return a sentence."""
        if choice.storage is not CredentialLocation.DAEMON:
            return ''
        existing = self._existing
        if existing is not None and (
            existing.signed_in or not created_by_cli(existing)
        ):
            # Signed in before, or another tool's.
            return ''
        name = choice.target.group.credential_name()
        profiles = choice.target.session_profiles
        named = set(profiles.in_daemon + profiles.refused_named) | {
            section.name
            for section in written
            if section.kind is ConfigSectionKind.PROFILE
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
        if choice.storage is CredentialLocation.DAEMON:
            # Not the profile signing in.
            named = [
                name
                for name in writes.naming(
                    choice.target.group.credential_name()
                )
                if name != choice.profile
            ]
            named_line = lines.daemon_setting_line(named)
            if named_line is not None:
                out.append(named_line)
        saved_line = self.storage.saved_line(choice)
        if saved_line is not None:
            out.append(saved_line)
        out.extend(writes.changed)
        # The moved lines, after what the write changed.
        for step in writes.after:
            out.extend(getattr(step, 'lines', ()))
            err.extend(getattr(step, 'notes', ()))
        return out, err

    def _write(self, section, values, own=False):
        path = os.path.expanduser(
            self.session.get_config_variable('config_file')
        )
        header = _new_header(section) if own else _section_name(path, section)
        self._config_writer.update_config(
            dict(values, __section__=header), path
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
    return _new_header(section)


def _new_header(section):
    # The header upstream writes, whatever the file has.
    if section.kind is ConfigSectionKind.SSO_SESSION:
        return get_section_header('sso-session', section.name)
    return profile_to_section(section.name)


def _group_for(session, profile_name, named):
    """The SSO group ``profile_name`` signs in with, or None."""
    if named:
        return None
    return sso_group(profile_config(session, profile_or_default(profile_name)))


def _write_failed(written, error, retry):
    if written:
        shown = ', '.join(_section_label(section) for section in written)
        done = f'Written so far: {shown}.'
    else:
        done = 'Nothing was written.'
    reason = end_sentence(strip_control_characters(str(error)))
    return (
        f"Signed in, but the config file wasn't updated: {reason} {done} "
        f'{retry}'
    )


def _section_label(section):
    shown = strip_control_characters(section.name)
    if section.kind is ConfigSectionKind.SSO_SESSION:
        return f"sso-session '{shown}'"
    return f"profile '{shown}'"
