# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Clearing an old copy after a config write moved profiles off it."""

import enum
import sys
from dataclasses import dataclass, field

from botocore.credential_daemon.text import (
    end_sentence,
    strip_control_characters,
)
from botocore.exceptions import (
    ConfigParseError,
    CredentialDaemonApprovalRequiredError,
)

from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    copy_left_on_unsupported_platform,
    copy_left_uninstalled,
    copy_not_cleared_message,
    keys_not_removed_from_daemon,
    keys_removal_approval,
    moved_out_message,
    quoted_names,
    sso_session_live_warning,
    uses_phrase,
)
from awscli.customizations.credential_daemon.model import (
    find_credential_row,
    is_logout_unsupported,
)
from awscli.customizations.credential_daemon.names import (
    created_by_cli,
    is_cli_keys_row,
    is_cli_sso_row,
)
from awscli.customizations.credential_daemon.results import (
    Cleared,
    ClearOutcome,
)
from awscli.customizations.credential_daemon.storage.lines import (
    KeysNote,
    keys_note,
    signed_out_before_line,
)
from awscli.customizations.credential_daemon.storage.snapshot import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
    ConfigSnapshot,
)
from awscli.customizations.credential_daemon.storage.view import ProfileView
from awscli.customizations.utils import uni_print


class Action(enum.Enum):
    """What clearing a copy sends."""

    # credential/logout: the credential stays, signed out.
    SIGN_OUT = 'sign-out'
    # credential/remove: the credential goes.
    REMOVE = 'remove'


class Expect(enum.Enum):
    """The kind of credential a release clears."""

    # Anything: the credential daemon refuses what it can't sign out.
    ANY = 'any'
    # An SSO session the CLI tagged, as aws sso logout signs out.
    SSO_SESSION = 'sso-session'
    # Anything but an SSO session, which aws sso logout signs out.
    NOT_SSO_SESSION = 'not-sso-session'
    # Access keys the CLI stored (``names.is_cli_keys_row``).
    CLI_KEYS = 'cli-keys'


class Wording(enum.Enum):
    """Which command's texts a release says what it did with."""

    # aws login signing a profile in with files.
    LOGIN_MOVE_BACK = 'login-move-back'
    # aws signup signing a profile in to a new account with files.
    SIGNUP_REPLACED = 'signup-replaced'
    # An SSO sign-in with files.
    SSO_MOVE_OUT = 'sso-move-out'
    # An SSO sign-in that pointed a profile at the group's credential.
    SSO_REPLACED = 'sso-replaced'
    # aws configure moving keys back to files.
    KEYS_MOVE_BACK = 'keys-move-back'


class Kept(enum.Enum):
    """Why a release kept the copy without clearing it."""

    # Another profile still uses it (``Released.users``).
    FOR_USERS = 'for-users'
    # It isn't the kind the release clears (``Expect``).
    OTHER_KIND = 'other-kind'
    # An SSO session without the CLI's tags.
    NOT_TAGGED = 'not-tagged'


@dataclass(frozen=True)
class Release:
    """Credential ``name`` to clear once the ``moved`` profiles left it;
    the other fields fill the ``wording``'s texts."""

    name: str
    wording: Wording
    moved: frozenset = frozenset()
    subject: str = None
    where: str = None
    copy_of: str = None
    profile: str = None


@dataclass(frozen=True)
class Released:
    """``kept`` without a clear call, else ``cleared``; ``row`` is the
    credential daemon's row when it was listed."""

    kept: Kept = None
    cleared: Cleared = None
    users: tuple = ()
    row: object = None


@dataclass
class Report:
    """What to say about a release, and its exit code: ``out`` and
    ``err`` print now, ``lines`` and ``notes`` go in a summary."""

    out: list = field(default_factory=list)
    err: list = field(default_factory=list)
    lines: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    exit_code: int = 0

    def print_now(self):
        for text in self.out:
            uni_print(f'{text}\n')
        for text in self.err:
            uni_print(f'{text}\n', sys.stderr)


class Releaser(CredentialDaemonCommandSupport):
    """The one way commands clear an old copy and say what they did."""

    def run(self, release):
        """``release``, then its ``Report``."""
        return self.report(release, self.release(release))

    def release(self, release):
        """Clear ``release``'s copy unless another profile uses it or it
        isn't the kind expected. Returns a ``Released``."""
        users = self.users(release)
        if users:
            return Released(kept=Kept.FOR_USERS, users=users)
        seen = {}
        cleared = self.clear_old_copy(
            lambda client: _clear(client, release, seen)
        )
        row = seen.get('row')
        if isinstance(cleared.result, Kept):
            return Released(kept=cleared.result, row=row)
        if cleared.result is _GONE:
            cleared = Cleared(ClearOutcome.NOT_FOUND)
        return Released(cleared=cleared, row=row)

    def users(self, release):
        """The profiles other than ``release.moved`` that use its
        credential, read from the files as they are now."""
        try:
            loaded = ConfigSnapshot(
                {
                    variable: self._session.get_config_variable(variable)
                    for variable in (CONFIG_FILE, CREDENTIALS_FILE)
                }
            ).loaded
        except ConfigParseError:
            # A file edited into something botocore can't parse since the
            # command read it: what the command read first is all there is.
            loaded = self._session.full_config
        return tuple(
            ProfileView(loaded).naming(release.name, exclude=release.moved)
        )

    def report(self, release, released):
        return _REPORTS[release.wording](self, release, released)


class ReleaseStep:
    """A sign-in's after-write step that runs one ``Release``; what it
    says goes to the summary."""

    def __init__(self, releaser, release):
        self._releaser = releaser
        self._release = release
        self.lines = []
        self.notes = []

    def release(self):
        report = self._releaser.run(self._release)
        self.lines.extend(report.lines)
        self.notes.extend(report.notes)
        return report.exit_code


# What _clear returns for a credential the listing shows is gone, so
# nothing is sent.
_GONE = object()


def _clear(client, release, seen):
    action, expect = _KINDS[release.wording]
    if expect is not Expect.ANY:
        row = find_credential_row(client.list_credentials(), release.name)
        seen['row'] = row
        kept = _kept(expect, row)
        if kept is not None:
            return kept
    if action is Action.REMOVE:
        return client.remove(release.name)
    return client.logout(release.name)


def _kept(expect, row):
    # The Kept reason, _GONE, or None to clear it.
    if expect is Expect.CLI_KEYS:
        if row is None:
            return _GONE
        return None if is_cli_keys_row(row) else Kept.OTHER_KIND
    if row is None:
        return None
    if expect is Expect.SSO_SESSION:
        if not is_cli_sso_row(row):
            return Kept.OTHER_KIND
        return None if created_by_cli(row) else Kept.NOT_TAGGED
    return Kept.OTHER_KIND if is_cli_sso_row(row) else None


# What aws login's texts call the copy it moves back to files.
_LOGIN_SESSION = "this profile's session"


@dataclass(frozen=True)
class _FilesTexts:
    """What a sign-in with files says about the credential it left."""

    cleared: object
    failed: object
    unsupported_platform: object


def _login_report(releaser, release, released):
    return _files_sign_in_report(releaser, release, released, _LOGIN_TEXTS)


def _signup_report(releaser, release, released):
    return _files_sign_in_report(releaser, release, released, _SIGNUP_TEXTS)


def _login_cleared(release, cleared):
    return moved_out_message(_LOGIN_SESSION, release.where)


def _login_not_cleared(release, error, hint):
    return copy_not_cleared_message(
        _LOGIN_SESSION, release.where, error, release.name, hint
    )


def _login_unsupported_platform(release):
    return copy_left_on_unsupported_platform(
        release.subject, release.where, release.name
    )


def _signup_cleared(release, cleared):
    if not cleared.result.signed_out:
        return None
    return signed_out_before_line(release.profile, release.name)


def _signup_unsupported_platform(release):
    return (
        f"warning: profile '{strip_control_characters(release.profile)}' "
        f'no longer uses credential {quoted_names([release.name])}, but it '
        "wasn't signed out: that can't be done on this platform. Sign it "
        f'out on the machine where the {CREDENTIAL_DAEMON} runs.'
    )


def _not_signed_out(release, error, hint):
    return (
        f"Profile '{strip_control_characters(release.profile)}' no longer "
        f'uses credential {quoted_names([release.name])}, but it '
        f"wasn't signed out: "
        f'{end_sentence(strip_control_characters(str(error)))}{hint}'
    )


def _files_sign_in_report(releaser, release, released, texts):
    report = Report()
    profile = release.profile
    name = release.name
    if released.kept is Kept.FOR_USERS:
        report.out.append(
            f"Signed in to profile '{profile}' with a session file. Kept "
            f"credential '{name}' in the {CREDENTIAL_DAEMON}, because "
            f'{uses_phrase(released.users)}.'
        )
        return report
    cleared = released.cleared
    if cleared.outcome is ClearOutcome.UNSUPPORTED_PLATFORM:
        # Clearing can never work here, so it's a warning, not a failure.
        report.err.append(texts.unsupported_platform(release))
        return report
    if cleared.outcome is ClearOutcome.ABSENT:
        # No credential daemon, such as after an uninstall: the sign-in
        # with files still counts, and the note names the credential.
        report.err.append(copy_left_uninstalled(cleared.socket_path, name))
        return report
    if cleared.outcome is ClearOutcome.NOT_FOUND:
        return report
    if cleared.outcome is ClearOutcome.FAILED:
        e = cleared.error
        if is_logout_unsupported(e):
            # The credential daemon refused to sign it out.
            report.out.append(
                f"Signed in to profile '{profile}' with a session file. "
                f"Kept credential '{name}' in the {CREDENTIAL_DAEMON}; it "
                "isn't a sign-in and the CLI doesn't manage it."
            )
            return report
        report.exit_code = 1
        report.err.append(
            texts.failed(release, e, releaser.logout_all_hint(e))
        )
        return report
    said = texts.cleared(release, cleared)
    if said is not None:
        report.out.append(said)
    return report


_LOGIN_TEXTS = _FilesTexts(
    _login_cleared, _login_not_cleared, _login_unsupported_platform
)
_SIGNUP_TEXTS = _FilesTexts(
    _signup_cleared, _not_signed_out, _signup_unsupported_platform
)


def _sso_kept_line(release, why):
    return (
        f'Signed in to {release.subject} with files. Kept credential '
        f'{quoted_names([release.name])} in the {CREDENTIAL_DAEMON}{why}'
    )


def _sso_move_out_report(releaser, release, released):
    report = Report()
    name = release.name
    if released.kept is Kept.FOR_USERS:
        report.lines.append(
            _sso_kept_line(
                release, f', because {uses_phrase(released.users)}.'
            )
        )
        return report
    if released.kept is Kept.OTHER_KIND:
        report.lines.append(
            _sso_kept_line(release, ": it isn't an SSO session.")
        )
        return report
    if released.kept is Kept.NOT_TAGGED:
        report.lines.append(
            _sso_kept_line(
                release, ": it isn't tagged as created by the AWS CLI."
            )
        )
        return report
    cleared = released.cleared
    if cleared.outcome is ClearOutcome.UNSUPPORTED_PLATFORM:
        report.notes.append(
            copy_left_on_unsupported_platform(
                release.subject, release.where, name
            )
        )
        return report
    if cleared.outcome is ClearOutcome.ABSENT:
        report.notes.append(
            copy_left_uninstalled(cleared.socket_path, name, release.copy_of)
        )
        return report
    if cleared.outcome is ClearOutcome.FAILED:
        e = cleared.error
        report.notes.append(
            copy_not_cleared_message(
                release.subject,
                release.where,
                e,
                strip_control_characters(name),
                releaser.run_again_hint(
                    e, 'aws sso logout', 'to sign it out.'
                ),
            )
        )
        report.exit_code = 1
        return report
    # Signed out, or already gone.
    report.lines.append(moved_out_message(release.subject, release.where))
    if cleared.result is not None:
        warning = sso_session_live_warning(name, cleared.result)
        if warning is not None:
            report.notes.append(warning)
    return report


def _sso_replaced_report(releaser, release, released):
    report = Report()
    name = quoted_names([release.name])
    shown = strip_control_characters(release.profile)
    if released.kept is Kept.FOR_USERS:
        report.notes.append(
            f'Kept credential {name} in the {CREDENTIAL_DAEMON}, because '
            f'{uses_phrase(released.users)}.'
        )
        return report
    if released.kept is Kept.OTHER_KIND:
        # aws sso logout signs out SSO sessions.
        tail = ''
        if created_by_cli(released.row):
            tail = ' aws sso logout signs it out.'
        report.notes.append(
            f'Kept credential {name} in the {CREDENTIAL_DAEMON}: '
            f"it's another SSO session.{tail}"
        )
        return report
    cleared = released.cleared
    if cleared.outcome is ClearOutcome.NOT_FOUND:
        return report
    if cleared.outcome in (
        ClearOutcome.UNSUPPORTED_PLATFORM,
        ClearOutcome.ABSENT,
    ):
        # The daemon stopped after the sign-in; the note names the
        # credential to sign out later.
        report.notes.append(
            f"Profile '{shown}' no longer uses credential {name}, but it "
            f"wasn't signed out: the {CREDENTIAL_DAEMON} isn't running."
        )
        return report
    if cleared.outcome is ClearOutcome.FAILED:
        e = cleared.error
        if is_logout_unsupported(e):
            # Access keys have no sign-in to clear, so they stay.
            report.notes.append(
                f'Kept credential {name} in the {CREDENTIAL_DAEMON}: it '
                "isn't a sign-in, and the CLI doesn't remove it."
            )
            return report
        # aws logout --all reaches only credentials the CLI tagged.
        hint = ''
        if released.row is not None and created_by_cli(released.row):
            hint = releaser.logout_all_hint(e)
        report.notes.append(_not_signed_out(release, e, hint))
        report.exit_code = 1
        return report
    if cleared.result.signed_out:
        report.lines.append(
            signed_out_before_line(release.profile, release.name)
        )
    return report


def _keys_report(releaser, release, released):
    report = Report()
    name = release.name
    if released.kept is Kept.FOR_USERS:
        report.err.append(
            keys_note(KeysNote.STAYS_FOR_USERS, (name, released.users))
        )
        return report
    if released.kept is Kept.OTHER_KIND:
        report.err.append(keys_note(KeysNote.STAYS_NOT_CLI_KEYS, (name,)))
        return report
    cleared = released.cleared
    # With no credential daemon here, the move still counts (exit 0):
    # running the command again can't clear the copy.
    if cleared.outcome is ClearOutcome.UNSUPPORTED_PLATFORM:
        report.err.append(
            copy_left_on_unsupported_platform(
                release.subject, release.where, name
            )
        )
        return report
    if cleared.outcome is ClearOutcome.ABSENT:
        report.err.append(
            copy_left_uninstalled(cleared.socket_path, name, release.copy_of)
        )
        return report
    if cleared.outcome is ClearOutcome.FAILED:
        e = cleared.error
        if isinstance(e, CredentialDaemonApprovalRequiredError):
            report.err.append(keys_removal_approval(e, name))
        else:
            report.err.append(keys_not_removed_from_daemon(name, e))
        report.exit_code = 1
        return report
    if cleared.outcome is ClearOutcome.CLEARED:
        report.out.append(keys_note(KeysNote.REMOVED_FROM_DAEMON, (name,)))
    return report


_KINDS = {
    Wording.LOGIN_MOVE_BACK: (Action.SIGN_OUT, Expect.ANY),
    Wording.SIGNUP_REPLACED: (Action.SIGN_OUT, Expect.ANY),
    Wording.SSO_MOVE_OUT: (Action.SIGN_OUT, Expect.SSO_SESSION),
    Wording.SSO_REPLACED: (Action.SIGN_OUT, Expect.NOT_SSO_SESSION),
    Wording.KEYS_MOVE_BACK: (Action.REMOVE, Expect.CLI_KEYS),
}

_REPORTS = {
    Wording.LOGIN_MOVE_BACK: _login_report,
    Wording.SIGNUP_REPLACED: _signup_report,
    Wording.SSO_MOVE_OUT: _sso_move_out_report,
    Wording.SSO_REPLACED: _sso_replaced_report,
    Wording.KEYS_MOVE_BACK: _keys_report,
}
