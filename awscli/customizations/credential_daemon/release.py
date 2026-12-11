# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Clearing a credential's old copy from the credential daemon once a
config write moved profiles off it."""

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
from awscli.customizations.credential_daemon.keys.outcomes import (
    RemovedFromDaemon,
    StaysForUsers,
    StaysNotCliKeys,
)
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    copy_left_on_unsupported_platform_warning,
    copy_left_uninstalled_note,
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
    CLI_TAGS,
    is_cli_keys_row,
    is_cli_sso_row,
)
from awscli.customizations.credential_daemon.results import (
    Cleared,
    ClearOutcome,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.snapshot import (
    ConfigSnapshot,
)
from awscli.customizations.utils import uni_print


class Action(enum.Enum):
    """What clearing a copy sends."""

    # credential/logout: the credential stays, signed out.
    SIGN_OUT = 'sign-out'
    # credential/clear: the credential goes.
    REMOVE = 'remove'


class Expect(enum.Enum):
    """The kind of credential a release clears. Another kind stays
    (``Kept.OTHER_KIND``). The credential daemon's ``source`` decides,
    never the name."""

    # Anything: the credential daemon refuses what it can't sign out.
    ANY = 'any'
    # Only an SSO session (``names.is_cli_sso_row``).
    SSO_SESSION = 'sso-session'
    # Anything but an SSO session: that's another group's, which aws sso
    # logout signs out.
    NOT_SSO_SESSION = 'not-sso-session'
    # Only access keys the CLI stored (``names.is_cli_keys_row``).
    CLI_KEYS = 'cli-keys'


class Wording(enum.Enum):
    """Which command's texts a release says what it did with."""

    # aws login signing a profile in with files.
    LOGIN_MOVE_BACK = 'login-move-back'
    # An SSO sign-in with files.
    SSO_MOVE_OUT = 'sso-move-out'
    # An SSO sign-in that pointed a profile at the group's credential
    # instead of the one it named.
    SSO_REPLACED = 'sso-replaced'
    # aws configure moving keys back to files.
    KEYS_MOVE_BACK = 'keys-move-back'


class Kept(enum.Enum):
    """Why a release kept the copy without calling the credential
    daemon's clear."""

    # Another profile still uses it (``Released.users``).
    FOR_USERS = 'for-users'
    # It isn't the kind the release clears (``Expect``).
    OTHER_KIND = 'other-kind'


@dataclass(frozen=True)
class Release:
    """One old copy to clear, credential ``name``, after the write that
    moved ``moved`` (profiles) off it.

    ``subject`` and ``where`` name what moved and where it went, such as
    ``profile 'dev'`` and ``~/.aws/credentials``; ``what`` names the copy
    in the note for an absent credential daemon, or None for the default.
    ``profile`` is the profile that moved, for texts that name it.
    """

    name: str
    action: Action
    expect: Expect
    wording: Wording
    moved: frozenset = frozenset()
    subject: str = None
    where: str = None
    what: str = None
    profile: str = None


@dataclass(frozen=True)
class Released:
    """What ``Releaser.release`` did: ``kept`` (``Kept``) without a call,
    else ``cleared`` (``results.Cleared``). ``users`` are the profiles
    that keep it, and ``row`` the credential daemon's row, when listed."""

    kept: Kept = None
    cleared: object = None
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


class AfterWrite:
    """A step a command runs once its config write has worked.

    ``release()`` returns 1 if it left something behind, else 0.
    ``lines`` and ``notes`` hold what it did and what it kept or left, for
    the command's summary. ``write_failed_note(written)`` is what to say
    when the write failed after ``written`` (the sections written, in
    order), so the step never ran, or None.
    """

    def __init__(self):
        self.lines = []
        self.notes = []

    def release(self):
        raise NotImplementedError('release')

    def write_failed_note(self, written):
        return None


class ReleaseStep(AfterWrite):
    """An ``AfterWrite`` that clears one ``Release`` with ``releaser``:
    what it says now prints, and the rest goes to the summary."""

    def __init__(self, releaser, release):
        super().__init__()
        self._releaser = releaser
        self._release = release

    def release(self):
        report = self._releaser.run(self._release)
        report.print_now()
        self.lines.extend(report.lines)
        self.notes.extend(report.notes)
        return report.exit_code


class Releaser(CredentialDaemonCommandSupport):
    """The one way commands clear an old copy (``release``) and say what
    they did with it (``report``)."""

    def __init__(self, session, client=None, users=None):
        super().__init__(session, client=client)
        # The profiles that keep a credential, read from the config as it
        # is after the write.
        self._users = users or _resolved_users

    def run(self, release):
        """``release``, then its ``Report``."""
        return self.report(release, self.release(release))

    def release(self, release):
        """Clear ``release``'s copy unless another profile uses it or it
        isn't the kind expected. Returns a ``Released``."""
        users = self.users(release)
        if users:
            # The CLI clears only what no other profile uses. For example,
            # [profile ci] with credential_daemon = keys.dev too: removing
            # it would leave ci with no credentials.
            return Released(kept=Kept.FOR_USERS, users=users)
        seen = {}
        cleared = self.clear_old_copy(
            lambda client: _clear(client, release, seen)
        )
        if cleared.result is _OTHER_KIND:
            return Released(kept=Kept.OTHER_KIND, row=seen.get('row'))
        if cleared.result is _GONE:
            cleared = Cleared(ClearOutcome.NOT_FOUND)
        return Released(cleared=cleared, row=seen.get('row'))

    def users(self, release):
        """The profiles other than ``release.moved`` that use its
        credential, read from the config as it is now."""
        try:
            snapshot = ConfigSnapshot.load(self._session)
            return self._users(snapshot, release.name, release.moved)
        except ConfigParseError:
            # Such as a credentials file edited into something botocore
            # can't parse since the command read it: what the command read
            # first is all there is to go on.
            snapshot = ConfigSnapshot.from_session(self._session)
            return self._users(snapshot, release.name, release.moved)

    def report(self, release, released):
        return _REPORTS[release.wording](self, release, released)


def _resolved_users(snapshot, name, moved):
    return snapshot.users_of(name, excluding=moved)


def raw_users(snapshot, name, moved):
    """The profiles whose ``credential_daemon`` is ``name`` as written,
    whether or not tools read it."""
    return snapshot.profiles_naming(name, excluding=moved)


# What _clear returns for a credential of another kind than expected, and
# for one the listing shows is gone, so nothing is sent.
_OTHER_KIND = object()
_GONE = object()


def _clear(client, release, seen):
    if release.expect is not Expect.ANY:
        row = find_credential_row(client.list_credentials(), release.name)
        seen['row'] = row
        if row is None and release.expect is Expect.CLI_KEYS:
            return _GONE
        if not _expected(release.expect, row):
            return _OTHER_KIND
    if release.action is Action.REMOVE:
        return client.remove(release.name)
    return client.logout(release.name)


def _expected(expect, row):
    if expect is Expect.CLI_KEYS:
        # For example, login.dev, another tool's keys.dev, or keys.dev left
        # untagged by a store interrupted before credential/tag: the CLI
        # doesn't own them, so it doesn't delete them.
        return is_cli_keys_row(row)
    if row is None:
        # Signed out anyway: the credential daemon says it has none.
        return True
    if expect is Expect.SSO_SESSION:
        return is_cli_sso_row(row)
    return not is_cli_sso_row(row)


def _common(release, released, report):
    """The texts every wording shares: whether there was anything to
    clear with. True if one applied."""
    cleared = released.cleared
    if cleared is None:
        return False
    if cleared.outcome is ClearOutcome.UNSUPPORTED_PLATFORM:
        # Such as Windows: clearing can never work from here, so it's a
        # warning, not a failure.
        report.err.append(
            copy_left_on_unsupported_platform_warning(
                release.subject, release.where, release.name
            )
        )
        return True
    if cleared.outcome is ClearOutcome.ABSENT:
        # No credential daemon, such as after an uninstall: nothing is
        # sent. The move still counts (exit 0), and the note names the
        # credential, which may hold access keys. Failing would leave no
        # way off an uninstalled credential daemon.
        what = {} if release.what is None else {'what': release.what}
        report.err.append(
            copy_left_uninstalled_note(
                cleared.socket_path, release.name, **what
            )
        )
        return True
    return False


def _kept_for_users(release, released):
    return (
        f'Kept credential {_quoted(release.name)} in the '
        f'{CREDENTIAL_DAEMON}, because {uses_phrase(released.users)}.'
    )


def _login_report(releaser, release, released):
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
    if _common(release, released, report):
        return report
    cleared = released.cleared
    if cleared.outcome is ClearOutcome.NOT_FOUND:
        return report
    if cleared.outcome is ClearOutcome.FAILED:
        e = cleared.error
        if is_logout_unsupported(e):
            # The credential daemon refused to sign it out: the CLI
            # doesn't manage it.
            report.out.append(
                f"Signed in to profile '{profile}' with a session file. "
                f"Kept credential '{name}' in the {CREDENTIAL_DAEMON}; it "
                "isn't a sign-in and the CLI doesn't manage it."
            )
            return report
        report.exit_code = 1
        report.err.append(
            copy_not_cleared_message(
                LOGIN_SESSION_SUBJECT,
                release.where,
                e,
                name,
                releaser.logout_all_hint(e),
            )
        )
        return report
    report.out.append(moved_out_message(LOGIN_SESSION_SUBJECT, release.where))
    return report


def _sso_move_out_report(releaser, release, released):
    report = Report()
    moved = moved_out_message(release.subject, release.where)
    if released.kept is Kept.FOR_USERS:
        # For example, [profile ext] on another sso-session with
        # credential_daemon = sso.acme by hand still reads it.
        report.notes.append(_kept_for_users(release, released))
        report.lines.append(moved)
        return report
    if released.kept is Kept.OTHER_KIND:
        # The name holds something else now, such as an aws login session
        # someone stored as sso.acme: it isn't this session's to sign out.
        # The profiles still moved to files.
        report.notes.append(
            f'Kept credential {_quoted(release.name)} in the '
            f"{CREDENTIAL_DAEMON}: it isn't an SSO session."
        )
        report.lines.append(moved)
        return report
    if _common(release, released, report):
        return report
    cleared = released.cleared
    if cleared.outcome is ClearOutcome.FAILED:
        # No profile names it any more, so only aws sso logout reaches it
        # now.
        e = cleared.error
        report.notes.append(
            copy_not_cleared_message(
                release.subject,
                release.where,
                e,
                strip_control_characters(release.name),
                releaser.run_again_hint(
                    e, 'aws sso logout', 'to sign it out.'
                ),
            )
        )
        report.exit_code = 1
        return report
    # Signed out, or already gone (NOT_FOUND): either way it's out.
    report.lines.append(moved)
    if cleared.result is not None:
        warning = sso_session_live_warning(release.name, cleared.result)
        if warning is not None:
            report.notes.append(warning)
    return report


def _sso_replaced_report(releaser, release, released):
    report = Report()
    name = _quoted(release.name)
    shown = strip_control_characters(release.profile)
    if released.kept is Kept.FOR_USERS:
        # For example, with credential_daemon = login.dev on dev and on
        # dev2, aws sso login --profile dev points dev at sso.acme and
        # keeps login.dev for dev2.
        report.notes.append(_kept_for_users(release, released))
        return report
    if released.kept is Kept.OTHER_KIND:
        # Another SSO session, such as credential_daemon = sso.other on
        # dev: aws sso logout signs out the SSO sessions the CLI made, so
        # this one isn't signed out on its own here.
        tail = ''
        if _tagged_by_cli(released.row):
            tail = ' aws sso logout signs it out.'
        report.notes.append(
            f'Kept credential {name} in the {CREDENTIAL_DAEMON}: '
            f"it's another SSO session.{tail}"
        )
        return report
    cleared = released.cleared
    if cleared.outcome is ClearOutcome.NOT_FOUND:
        # Already gone, such as after aws logout --all: nothing to sign
        # out, and nothing to say.
        return report
    if cleared.outcome in (
        ClearOutcome.UNSUPPORTED_PLATFORM,
        ClearOutcome.ABSENT,
    ):
        # The sign-in just went through the credential daemon, so it
        # stopped since. Nothing is sent; the note names the credential so
        # it can be signed out once the credential daemon is back.
        report.notes.append(
            f"Profile '{shown}' no longer uses credential {name}, but it "
            f"wasn't signed out: the {CREDENTIAL_DAEMON} isn't running."
        )
        return report
    if cleared.outcome is ClearOutcome.FAILED:
        e = cleared.error
        if is_logout_unsupported(e):
            # Such as access keys (keys.dev): there's no sign-in to clear,
            # and they may exist nowhere else, so they stay.
            report.notes.append(
                f'Kept credential {name} in the {CREDENTIAL_DAEMON}: it '
                "isn't a sign-in, and the CLI doesn't remove it."
            )
            return report
        # No profile names it any more. aws logout --all reaches it only if
        # the CLI tagged it; one another tool made, such as an untagged
        # login.dev, is that tool's to sign out.
        hint = ''
        if reached_by_logout_all(released.row):
            hint = releaser.logout_all_hint(e)
        report.notes.append(
            f"Profile '{shown}' no longer uses credential {name}, but it "
            f"wasn't signed out: "
            f'{end_sentence(strip_control_characters(str(e)))}{hint}'
        )
        report.exit_code = 1
        return report
    if cleared.result.signed_out:
        report.lines.append(lines.signed_out_before_line(release.profile))
    # Else it was signed out already, such as an expired login.dev whose
    # sign-in ended: nothing to say.
    return report


def _keys_report(releaser, release, released):
    report = Report()
    name = release.name
    if released.kept is Kept.FOR_USERS:
        report.err.append(lines.keys_note(StaysForUsers(name, released.users)))
        return report
    if released.kept is Kept.OTHER_KIND:
        report.err.append(lines.keys_note(StaysNotCliKeys(name)))
        return report
    if _common(release, released, report):
        return report
    cleared = released.cleared
    if cleared.outcome is ClearOutcome.FAILED:
        e = cleared.error
        if isinstance(e, CredentialDaemonApprovalRequiredError):
            report.err.append(keys_removal_approval(e, name))
        else:
            report.err.append(keys_not_removed_from_daemon(name, e))
        report.exit_code = 1
        return report
    if cleared.outcome is ClearOutcome.CLEARED:
        report.out.append(lines.keys_note(RemovedFromDaemon(name)))
    return report


_REPORTS = {
    Wording.LOGIN_MOVE_BACK: _login_report,
    Wording.SSO_MOVE_OUT: _sso_move_out_report,
    Wording.SSO_REPLACED: _sso_replaced_report,
    Wording.KEYS_MOVE_BACK: _keys_report,
}

# What aws login's texts call the copy it moves back to files.
LOGIN_SESSION_SUBJECT = "this profile's session"


def _tagged_by_cli(row):
    tags = row.tags if isinstance(row.tags, dict) else {}
    return all(tags.get(key) == value for key, value in CLI_TAGS.items())


def reached_by_logout_all(row):
    """Whether aws logout --all signs out ``row``: the CLI-tagged
    credentials that aren't SSO sessions."""
    return row is not None and _tagged_by_cli(row) and not is_cli_sso_row(row)


def _quoted(name):
    return quoted_names([strip_control_characters(name)])
