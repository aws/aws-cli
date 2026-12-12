# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Whether aws configure migrate-to-credential-daemon moves a profile's access
keys, and what happens to the plaintext copy."""

import enum
from dataclasses import dataclass

from awscli.customizations.configure import profile_to_section
from awscli.customizations.credential_daemon.keys import deletion
from awscli.customizations.credential_daemon.keys.actions import (
    KeepFiles,
    Refuse,
    Replace,
    Store,
    Upstream,
    section_keeps_files,
    section_refusal,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    ACCESS_KEY_ID_KEY,
    CONFIG_FILE,
    CREDENTIALS_FILE,
    SECRET_ACCESS_KEY_KEY,
    PointerKind,
)
from awscli.customizations.credential_daemon.keys.typed import from_files
from awscli.customizations.credential_daemon.messages import KeysErrorCode
from awscli.customizations.credential_daemon.storage.lines import (
    MigrateNote,
    keys_where,
)
from awscli.customizations.credential_daemon.storage.values import (
    Source,
    Storage,
)


class Outcome(enum.Enum):
    """Why a profile isn't moved (``Done``)."""

    NO_PROFILE = 'no-profile'
    NO_KEYS = 'no-keys'
    BROKEN_POINTER = 'broken-pointer'
    TWO_SECTIONS = 'two-sections'
    SPLIT_PAIR = 'split-pair'
    REFUSED = 'refused'
    SSO_WITHOUT_ROLE = 'sso-without-role'
    FILE_STORAGE = 'file-storage'
    ALREADY = 'already'
    POINTS_AT_NOTHING = 'points-at-nothing'
    SIGNS_IN = 'signs-in'
    OTHER_KEYS = 'other-keys'
    OTHER_SOURCE = 'other-source'
    TEMPORARY = 'temporary'
    KEYS_REFUSED = 'keys-refused'
    MFA_NOT_YET = 'mfa-not-yet'
    REPLACE_MISSING_NOT_YET = 'replace-missing-not-yet'
    CANT_MOVE = 'cant-move'


# Nothing to do, so a run for one profile exits 0: the profile is fine
# as it is. Every other outcome names something to fix first, and exits
# 253 when that profile is the one named.
_NOTHING_TO_MOVE = frozenset(
    {
        Outcome.NO_KEYS,
        Outcome.ALREADY,
        Outcome.SIGNS_IN,
        Outcome.OTHER_KEYS,
    }
)


# Fine as they are in a run over every profile (--all or the picker), so
# they don't fail the run: the profile works, and its line says why it
# isn't moved. For example, a profile with role_arn and a stray pair, or
# temporary keys, would otherwise fail every scripted --all run until the
# customer changed a profile that works.
_FINE_IN_A_RUN = _NOTHING_TO_MOVE | frozenset(
    {
        Outcome.SSO_WITHOUT_ROLE,
        Outcome.FILE_STORAGE,
        Outcome.OTHER_SOURCE,
        Outcome.TEMPORARY,
    }
)

# Keys' refusals for a pointer to a sign-in or to another tool's keys,
# with a pair left in the files: the profile works through its pointer.
_POINTER_ELSEWHERE = frozenset(
    {KeysErrorCode.POINTER_NOT_KEYS, KeysErrorCode.POINTER_OTHER_KEYS}
)


@dataclass(frozen=True)
class Done:
    """A profile the run doesn't move: the ``outcome``, the facts its
    line names (``args``), and the ``notes`` (``KeysNote`` and its args)
    printed after it."""

    outcome: Outcome
    args: tuple = ()
    notes: tuple = ()

    @property
    def fails(self):
        """Whether a run for this profile alone exits 253."""
        return self.outcome not in _NOTHING_TO_MOVE

    @property
    def fails_a_run(self):
        """Whether a run over every profile exits 253 for this one: only
        when something in the profile needs fixing."""
        if self.outcome is Outcome.KEYS_REFUSED:
            action = self.args[0]
            return action.code not in _POINTER_ELSEWHERE
        return self.outcome not in _FINE_IN_A_RUN

    @property
    def quiet(self):
        """Whether a run over every profile says nothing for this one:
        it has no keys in the files."""
        return self.outcome is Outcome.NO_KEYS


@dataclass(frozen=True)
class Listed:
    """The outcome depends on what the credential daemon has
    (``check_listed``)."""


@dataclass(frozen=True)
class ToKeys:
    """The profile's pair in the files, as ``typed.Typed``, goes to the
    keys' own decision (``TypedKeys._decide``)."""

    typed: object


@dataclass(frozen=True)
class Move:
    """Store and point as ``action`` (``actions.Store``) says, then run
    ``removals`` (``deletion.Removals``). ``added_section`` is the config
    section the pointer write adds, or None when the profile has one."""

    action: Store
    removals: deletion.Removals
    added_section: str = None


def check_files(facts, decision, known=True, named=True):
    """What the files alone say for the profile whose files say ``facts``
    (``profile_keys.KeyFacts``) and whose storage ``decision`` is
    ``decide_profile``'s, asked nothing: a ``Done``, or ``Listed``.
    ``known`` is whether the session has the profile at all; ``named``
    whether the customer named it (--profile), rather than it being one
    of every profile. First match wins."""
    if not known:
        return Done(Outcome.NO_PROFILE, (facts.profile,))
    pieces = _has_key_pieces(facts)
    pointer = facts.pointer
    if pointer.error is not None and not pieces:
        # Such as credential_daemon = my keys: every tool refuses it, so
        # it's said as they say it.
        return Done(Outcome.BROKEN_POINTER, (pointer.error.message,))
    if pointer.name is None and pointer.error is None and not pieces:
        # Such as an SSO profile, or only aws_session_token: nothing to
        # move, and no call to the credential daemon.
        return Done(Outcome.NO_KEYS, (facts.profile, *_files(facts)))
    if pointer.name is not None and not pieces:
        if not named:
            # One of every profile, with a pointer and no keys in the
            # files: nothing to move, so nothing is said and the
            # credential daemon isn't asked what the pointer names. For
            # example, a second --all run says nothing for the profiles
            # the first one moved, and a machine whose profiles all use
            # the credential daemon gets the "no profile has access keys"
            # line with no call to it.
            return Done(Outcome.NO_KEYS, (facts.profile, *_files(facts)))
        return Listed()
    if facts.config_headers > 1:
        # Such as both [default] and [profile default]: the session reads
        # only the last, and a pointer or a removal could go to the other.
        return Done(
            Outcome.TWO_SECTIONS,
            (facts.files[CONFIG_FILE], facts.profile),
        )
    if facts.used_pair is None:
        # Pieces that make no pair botocore uses, such as
        # aws_access_key_id in [profile ci] and aws_secret_access_key in
        # ~/.aws/credentials [ci]: there's nothing whole to store.
        wheres = tuple(_where(facts, at) for at in facts.unused_pieces)
        return Done(Outcome.SPLIT_PAIR, (facts.profile, wheres))
    if decision.refusal is not None:
        return Done(Outcome.REFUSED, (decision.refusal,))
    if decision.source is Source.SSO_WITHOUT_ROLE:
        return Done(
            Outcome.SSO_WITHOUT_ROLE,
            (facts.profile, decision.target.sso_without_role_key),
        )
    if decision.storage is Storage.FILE and decision.source is Source.SAVED:
        # The customer chose files for this profile: the command doesn't
        # override that.
        return Done(Outcome.FILE_STORAGE, (facts.profile,))
    return Listed()


def check_listed(facts):
    """What the files and the credential daemon's list say, for a profile
    ``check_files`` gave ``Listed`` for: a ``Done``, or ``ToKeys``."""
    pointer = facts.pointer
    if pointer.name is not None:
        name = pointer.name
        kind = facts.pointer_kind
        if kind is PointerKind.KEYS:
            # Keys the CLI stored, which the profile already uses. A pair
            # still in the files isn't used, and the CLI can't tell it's
            # the stored one, so it stays with keys' note.
            return Done(
                Outcome.ALREADY, (facts.profile, name), _unused_notes(facts)
            )
        if not _has_key_pieces(facts):
            if kind is PointerKind.MISSING:
                # A pointer to nothing exits 253, as a refused state, and
                # names the way out. For example, [profile ci] with
                # credential_daemon = keys.ci, which the credential
                # daemon doesn't have, and no keys in the files: the
                # command says to enter the keys with aws configure
                # --profile ci. It isn't 252: the command line is fine,
                # the profile isn't.
                return Done(Outcome.POINTS_AT_NOTHING, (facts.profile, name))
            if kind is PointerKind.SIGN_IN:
                # A pointer to a sign-in exits 0: the profile works as it
                # is. For example, credential_daemon = login.ci says
                # "Profile 'ci' signs in through the credential daemon
                # (login.ci); it has no keys to move."
                return Done(Outcome.SIGNS_IN, (facts.profile, name))
            return Done(Outcome.OTHER_KEYS, (facts.profile, name))
    return ToKeys(from_files(facts.used_pair))


def outcome_of(facts, action):
    """What keys' ``action`` (``actions.keys_action``) for the profile's
    pair in the files means here: a ``Move``, or a ``Done``. Nothing about
    what's stored, replaced or deleted is decided here; keys decided it."""
    profile = facts.profile
    if isinstance(action, Store):
        if action.device:
            # Not moved yet: with an MFA device, the credential daemon
            # gives no credentials without an MFA session, so this
            # command can't check the keys before it removes the
            # plaintext copy, and that case isn't handled yet. For
            # example, [profile ci] with mfa_serial = arn:aws:iam::
            # 111122223333:mfa/ci exits 253 with nothing changed and says
            # aws configure --profile ci stores the keys with the device.
            return Done(Outcome.MFA_NOT_YET, (profile,))
        return Move(action, removals_for(facts, action), added_section(facts))
    if isinstance(action, Replace) and action.missing:
        # Not moved yet: credential_daemon = keys.ci names nothing in the
        # credential daemon while the files have a pair. The pair could be
        # stored under that name, but which keys the pointer meant isn't
        # known, so nothing changes and the message says to remove the
        # pointer first. For example, it exits 253 with "Remove
        # credential_daemon from profile 'ci', then run this command
        # again."
        return Done(Outcome.REPLACE_MISSING_NOT_YET, (profile, action.name))
    if isinstance(action, KeepFiles):
        # Temporary keys with no pointer: the credential daemon stores
        # only long-term ones.
        return Done(Outcome.TEMPORARY, (profile,))
    if isinstance(action, Refuse):
        if action.code is KeysErrorCode.TEMP_TO_DAEMON:
            return Done(Outcome.TEMPORARY, (profile,))
        return Done(Outcome.KEYS_REFUSED, (action, profile))
    if isinstance(action, Upstream) and facts.other_source is not None:
        # Such as role_arn: botocore gets the profile's credentials that
        # way and never reads its keys.
        return Done(Outcome.OTHER_SOURCE, (profile, facts.other_source))
    if isinstance(action, Upstream) and section_keeps_files(facts):
        # Such as [profile  ci] (two spaces): the pointer would go to aws
        # configure's [profile ci], after it, and the session would read
        # only that one, so aws configure keeps such a profile on files.
        # This command was asked to move it, so it's refused with the
        # section to rename instead of the generic can't-move line.
        return Done(Outcome.KEYS_REFUSED, (section_refusal(facts), profile))
    # Any other action can't come from a pair already in the files with
    # the storage set to daemon. If it does, nothing is moved.
    return Done(Outcome.CANT_MOVE, (profile,))


def removals_for(facts, action):
    """What happens to the plaintext keys after ``action``'s store and
    pointer write: keys' own ``removals`` (only the pair the CLI uses for
    this profile), with a delete the writer can't do turned into a
    keep."""
    removals = action.removals
    delete = removals.delete
    if (
        delete is not None
        and deletion.removed_section(facts, removals) is None
    ):
        # A section the writer can't edit as it's written, such as an
        # indented [ci] header: the delete would fail after the move. The
        # plan says the keys stay instead, and the run exits 0.
        keep = deletion.Keep(
            (MigrateNote.KEPT_UNEDITABLE, (_where(facts, delete),))
        )
        return deletion.Removals(keeps=(keep, *removals.keeps))
    return removals


def added_section(facts):
    """The config section the pointer write adds for the profile, such as
    ``profile ci``, or None when the config file has its one section."""
    if facts.config_section is not None:
        return None
    return profile_to_section(facts.profile)


def _has_key_pieces(facts):
    # An access key ID or a secret anywhere in the profile's sections. A
    # lone session token isn't keys to move.
    sections = list(facts.unused_pieces)
    if facts.used_pair is not None:
        sections.append(facts.used_pair)
    return any(
        name in at.values
        for at in sections
        for name in (ACCESS_KEY_ID_KEY, SECRET_ACCESS_KEY_KEY)
    )


def _unused_notes(facts):
    # Every section with key pieces, as keys' note for pieces the CLI
    # doesn't use: the pointer already names the keys the profile uses.
    return tuple(
        keep.note for keep in deletion.plan_replace_missing(facts).keeps
    )


def _where(facts, at):
    # ``at`` is a KeysAt or a deletion.Delete: both have file and section.
    return keys_where(facts.files[at.file], at.section)


def _files(facts):
    return facts.files[CONFIG_FILE], facts.files[CREDENTIALS_FILE]


def exit_for(done, moves):
    """The exit code of a run over every profile: ``done`` are the
    ``Done`` of the profiles not moved, and ``moves`` the exit code of
    each move tried (0 moved, 1 moved with a removal left, 253 not
    moved)."""
    # 253 when any profile needs something fixed, or a move failed, even
    # if others moved: a script sees the run didn't do all it could.
    # Otherwise 1 when a moved profile's plaintext keys couldn't be
    # removed, as for one profile. For example, with ci moved, a split
    # pair in profile split, and tok's temporary keys, the run exits 253
    # for split alone; with only tok's, it exits 0.
    if any(row.fails_a_run for row in done) or 253 in moves:
        return 253
    return max(moves, default=0)
