# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Whether aws configure secure-credentials moves a profile's access
keys, and what happens to the plaintext copy."""

import configparser
import enum
from dataclasses import dataclass

from botocore.configloader import build_profile_map
from botocore.credential_daemon.config import CREDENTIAL_DAEMON_KEY

from awscli.customizations.configure import profile_to_section
from awscli.customizations.configure.writer import ConfigFileWriter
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
    NamedCredentialKind,
    read_token_name,
)
from awscli.customizations.credential_daemon.keys.typed import from_files
from awscli.customizations.credential_daemon.messages import KeysErrorCode
from awscli.customizations.credential_daemon.storage.lines import (
    KeysNote,
    keys_where,
)
from awscli.customizations.credential_daemon.storage.values import (
    CredentialLocation,
    StorageDecisionSource,
)


class Outcome(enum.Enum):
    """Why a profile isn't moved (``Done``)."""

    NO_PROFILE = 'no-profile'
    NO_KEYS = 'no-keys'
    BROKEN_POINTER = 'broken-pointer'
    TWO_SECTIONS = 'two-sections'
    SPLIT_PAIR = 'split-pair'
    HALF_PAIR = 'half-pair'
    EMPTY_KEY = 'empty-key'
    NOT_ONE_VALUE = 'not-one-value'
    SECTION_UNREADABLE = 'section-unreadable'
    SETTING_UNREADABLE = 'setting-unreadable'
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
    NAME_IN_USE = 'name-in-use'
    MFA_NOT_YET = 'mfa-not-yet'
    REPLACE_MISSING_NOT_YET = 'replace-missing-not-yet'
    CANT_MOVE = 'cant-move'


# Fine as it is, so a run for one profile exits 0; every other outcome
# names something to fix first.
_NOTHING_TO_MOVE = frozenset(
    {
        Outcome.NO_KEYS,
        Outcome.ALREADY,
        Outcome.SIGNS_IN,
        Outcome.OTHER_KEYS,
    }
)


# Fine as they are in a run over every profile: the profile works, so it
# doesn't fail a scripted --all run.
_FINE_IN_A_RUN = _NOTHING_TO_MOVE | frozenset(
    {
        Outcome.SSO_WITHOUT_ROLE,
        Outcome.FILE_STORAGE,
        Outcome.OTHER_SOURCE,
        Outcome.TEMPORARY,
        Outcome.MFA_NOT_YET,
    }
)

# Keys' refusals for a pointer to a sign-in or to another tool's keys,
# with a pair left in the files: the profile works through its pointer.
_POINTER_ELSEWHERE = frozenset(
    {
        KeysErrorCode.DAEMON_SETTING_NOT_KEYS,
        KeysErrorCode.DAEMON_SETTING_OTHER_KEYS,
    }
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
    keys' own decision."""

    typed: object


@dataclass(frozen=True)
class KeysMove:
    """Store and point as ``action`` (``actions.Store``) says, then run
    ``removals`` (``deletion.Removals``). ``added_section`` is the config
    section the pointer write adds, or None when the profile has one."""

    action: Store
    removals: deletion.Removals
    added_section: str = None


def check_files(facts, decision, *, known, named):
    """What the files alone say for the profile whose files say ``facts``
    (``profile_keys.KeyFacts``) and whose storage ``decision`` is
    ``decide_profile``'s, asked nothing: a ``Done``, or ``Listed``.
    ``known`` is whether the session has the profile at all; ``named``
    whether the customer named it (--profile), rather than it being one
    of every profile. First match wins."""
    if not known:
        return Done(Outcome.NO_PROFILE, (facts.profile,))
    pieces = _has_key_pieces(facts)
    if facts.config_headers > 1 and (pieces or facts.config_key_headers):
        # Such as [default] and [profile default]: the session reads only
        # the last, and the keys or a write could be in the other.
        return Done(
            Outcome.TWO_SECTIONS,
            (facts.files[CONFIG_FILE], facts.profile),
        )
    pointer = facts.daemon_setting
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
            # Nothing to move, so nothing is said and the credential daemon
            # isn't asked what the pointer names.
            return Done(Outcome.NO_KEYS, (facts.profile, *_files(facts)))
        return Listed()
    if facts.used_pair is None:
        # Pieces that make no pair botocore uses, such as a key ID and a
        # secret in different files: there's nothing whole to store.
        keyed = [at for at in facts.unused_pieces if _key_names(at)]
        # The one section to fix, if there is one: such as a secret line
        # indented under the key ID, or a lone key ID before a whole pair.
        at = _half_pair(keyed)
        if at is not None:
            (missing,) = set(_KEY_NAMES) - set(_key_names(at))
            return Done(
                Outcome.HALF_PAIR,
                (facts.profile, where(facts, at), missing),
            )
        wheres = tuple(where(facts, at) for at in facts.unused_pieces)
        return Done(Outcome.SPLIT_PAIR, (facts.profile, wheres))
    values = facts.used_pair.values
    nested = tuple(
        n
        for n in _read_names(values)
        if isinstance(values[n], dict)
        or (n in _KEY_NAMES and '\n' in values[n])
    )
    if nested:
        # Indented lines under a key: a nested section under an empty key,
        # or more lines of its value. A wrapped token stays temporary keys.
        token = next((n for n in nested if n not in _KEY_NAMES), None)
        nested_section = any(isinstance(values[n], dict) for n in nested)
        return Done(
            Outcome.NOT_ONE_VALUE,
            (
                facts.profile,
                where(facts, facts.used_pair),
                nested,
                token,
                nested_section,
            ),
        )
    empty = tuple(name for name in _KEY_NAMES if not values[name])
    if empty:
        # The credential daemon refuses an empty key, so nothing is sent.
        return Done(
            Outcome.EMPTY_KEY,
            (facts.profile, where(facts, facts.used_pair), empty),
        )
    if decision.refusal is not None:
        return Done(Outcome.REFUSED, (decision.refusal,))
    if decision.source is StorageDecisionSource.SSO_WITHOUT_ROLE:
        return Done(
            Outcome.SSO_WITHOUT_ROLE,
            (facts.profile, decision.target.sso_without_role_key),
        )
    if (
        decision.storage is CredentialLocation.FILE
        and decision.source is StorageDecisionSource.SAVED
    ):
        # The customer chose files for this profile: the command doesn't
        # override that.
        return Done(Outcome.FILE_STORAGE, (facts.profile,))
    return Listed()


def check_listed(facts):
    """What the files and the credential daemon's list say, for a profile
    ``check_files`` gave ``Listed`` for: a ``Done``, or ``ToKeys``."""
    pointer = facts.daemon_setting
    if pointer.name is not None:
        name = pointer.name
        kind = facts.named_credential_kind
        if kind is NamedCredentialKind.KEYS:
            # A pair still in the files isn't used, and the CLI can't tell
            # it's the stored one, so it stays with keys' note.
            return Done(
                Outcome.ALREADY, (facts.profile, name), _unused_notes(facts)
            )
        if not _has_key_pieces(facts):
            if kind is NamedCredentialKind.MISSING:
                # 253, not 252: the command line is fine, the profile
                # isn't.
                return Done(Outcome.POINTS_AT_NOTHING, (facts.profile, name))
            if kind is NamedCredentialKind.SIGN_IN:
                # The profile works as it is.
                return Done(Outcome.SIGNS_IN, (facts.profile, name))
            return Done(Outcome.OTHER_KEYS, (facts.profile, name))
    return ToKeys(from_files(facts.used_pair))


def outcome_of(facts, action):
    """What keys' ``action`` (``actions.keys_action``) for the profile's
    pair in the files means here: a ``KeysMove``, or a ``Done``. Nothing about
    what's stored, replaced or deleted is decided here; keys decided it."""
    profile = facts.profile
    if isinstance(action, Store):
        if action.device:
            # Not handled yet: with an MFA device there are no credentials
            # without an MFA session, so the read-back can't check the keys.
            return Done(Outcome.MFA_NOT_YET, (profile,))
        section = _added_section(facts)
        if section is not None and profile not in _profiles_in(section):
            # Such as [profile it's]: the writer quotes only whitespace,
            # and botocore can't parse the header, so no pointer would work.
            return Done(
                Outcome.SECTION_UNREADABLE,
                (profile, facts.files[CONFIG_FILE], section),
            )
        if not _reads_back(facts, action.name):
            # Such as an indented line after the section's last setting:
            # botocore reads it as part of credential_daemon.
            return Done(
                Outcome.SETTING_UNREADABLE,
                (profile, facts.files[CONFIG_FILE]),
            )
        return KeysMove(action, _removals_for(facts, action), section)
    if isinstance(action, Replace) and action.missing:
        # Not handled yet: which keys a pointer to nothing meant isn't
        # known, so nothing changes.
        return Done(Outcome.REPLACE_MISSING_NOT_YET, (profile, action.name))
    if isinstance(action, KeepFiles):
        # Temporary keys with no pointer: the credential daemon stores
        # only long-term ones.
        return Done(Outcome.TEMPORARY, (profile,))
    if isinstance(action, Refuse):
        if action.code is KeysErrorCode.TEMP_TO_DAEMON:
            return Done(Outcome.TEMPORARY, (profile,))
        if action.code is KeysErrorCode.NAME_IN_USE:
            # Keys' text names only the profiles that use the name; a run
            # over every profile must also say which one isn't moved.
            name, users, _device, stored = action.args
            return Done(Outcome.NAME_IN_USE, (profile, name, users, stored))
        return Done(Outcome.KEYS_REFUSED, (action, profile))
    if isinstance(action, Upstream) and facts.other_source is not None:
        return Done(Outcome.OTHER_SOURCE, (profile, facts.other_source))
    if isinstance(action, Upstream) and section_keeps_files(facts):
        # Such as [profile  ci] (two spaces), which aws configure keeps on
        # files: refused with the section to rename.
        return Done(Outcome.KEYS_REFUSED, (section_refusal(facts), profile))
    # Any other action can't come from a pair already in the files with
    # the storage set to daemon. If it does, nothing is moved.
    return Done(Outcome.CANT_MOVE, (profile,))


def _removals_for(facts, action):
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
        # Such as an indented [ci] header: the delete would fail after the
        # move, so the plan says the keys stay instead.
        keep = deletion.Keep(
            (KeysNote.KEPT_UNEDITABLE, (where(facts, delete),))
        )
        return deletion.Removals(keeps=(keep, *removals.keeps))
    return removals


def _added_section(facts):
    """The config section the pointer write adds for the profile, such as
    ``profile ci``, or None when the config file has its one section."""
    if facts.config_section is not None:
        return None
    return profile_to_section(facts.profile)


_KEY_NAMES = (ACCESS_KEY_ID_KEY, SECRET_ACCESS_KEY_KEY)


def _read_names(values):
    # The keys the session reads from ``values``: the pair and its token.
    token = read_token_name(values)
    return _KEY_NAMES if token is None else (*_KEY_NAMES, token)


def _key_names(at):
    return [name for name in _KEY_NAMES if name in at.values]


def _half_pair(keyed):
    if any(len(_key_names(at)) == 2 for at in keyed) or not any(
        SECRET_ACCESS_KEY_KEY in at.values for at in keyed
    ):
        # botocore stops at the first key ID, which can't be a whole pair,
        # or has no secret anywhere to pair with.
        return next(at for at in keyed if ACCESS_KEY_ID_KEY in at.values)
    if not any(ACCESS_KEY_ID_KEY in at.values for at in keyed):
        # Only secrets, which botocore skips: the credentials file's, which
        # it reads first.
        return keyed[0]
    return None


def _reads_back(facts, name):
    # Whether botocore would read credential_daemon = name back after the
    # move's write, tried on the config file's text in memory.
    values = {
        '__section__': profile_to_section(facts.profile),
        CREDENTIAL_DAEMON_KEY: name,
    }
    text = ConfigFileWriter().updated_contents(
        values, facts.paths[CONFIG_FILE]
    )
    parser = configparser.RawConfigParser()
    try:
        parser.read_string(text)
    except configparser.Error:
        return False
    sections = {name: dict(parser.items(name)) for name in parser.sections()}
    profile = build_profile_map(sections)['profiles'].get(facts.profile, {})
    return profile.get(CREDENTIAL_DAEMON_KEY) == name


def _profiles_in(section):
    return build_profile_map({section: {}})['profiles']


def _has_key_pieces(facts):
    # An access key ID or a secret anywhere in the profile's sections. A
    # lone session token isn't keys to move.
    sections = list(facts.unused_pieces)
    if facts.used_pair is not None:
        sections.append(facts.used_pair)
    return any(_key_names(at) for at in sections)


def _unused_notes(facts):
    # Every section with key pieces, as keys' note for pieces the CLI
    # doesn't use: the pointer already names the keys the profile uses.
    return tuple(
        keep.note for keep in deletion.plan_replace_missing(facts).keeps
    )


def where(facts, at):
    """Where ``at``, a ``KeysAt`` or a ``deletion.Delete``, is, as the
    lines name it, such as ``~/.aws/credentials [ci]``."""
    return keys_where(facts.files[at.file], at.section)


def _files(facts):
    return facts.files[CONFIG_FILE], facts.files[CREDENTIALS_FILE]


def exit_for(done, moves):
    """The exit code of a run over every profile: ``done`` are the
    ``Done`` of the profiles not moved, and ``moves`` the exit code of
    each move tried (0 moved, 1 moved with a removal left, 253 not
    moved)."""
    # 253 even if others moved, so a script sees the run didn't do all it
    # could.
    if any(row.fails_a_run for row in done) or 253 in moves:
        return 253
    return max(moves, default=0)
