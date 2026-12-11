# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Which plaintext keys a command removes after a store."""

from dataclasses import dataclass

from awscli.customizations.configure.writer import OptionsNotRemovedError
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CREDENTIALS_FILE,
)
from awscli.customizations.credential_daemon.storage.lines import (
    KeysNote,
    keys_where,
)


@dataclass(frozen=True)
class Delete:
    """Remove ``names`` from ``section`` of ``file``, then print the notes."""

    file: str
    section: str
    names: tuple
    note: tuple
    also: tuple = ()


@dataclass(frozen=True)
class Keep:
    """Remove nothing; print the ``note`` line."""

    note: tuple


@dataclass(frozen=True)
class Removals:
    """What a command does with the old keys."""

    delete: Delete = None
    keeps: tuple = ()


def plan(facts):
    """The ``Removals`` after the typed pair was stored in the daemon."""
    delete, keeps = None, []
    pair = facts.used_pair
    if pair is not None:
        where = _where(facts, pair)
        also = ()
        if facts.source_users:
            # Profiles that use these keys as source_profile are served
            # through the daemon, so the keys go and a note names them.
            also = ((KeysNote.SOURCE_USERS_SERVED, (facts.source_users,)),)
        delete = Delete(
            pair.file,
            pair.section,
            pair.names,
            (KeysNote.REMOVED, (facts.profile, where)),
            also,
        )
    for pieces in facts.unused_pieces:
        # Pieces botocore doesn't read for this profile stay, with a note.
        keeps.append(
            Keep(
                (
                    KeysNote.UNUSED_LEFT,
                    (_where(facts, pieces), pieces.names),
                )
            )
        )
    return Removals(delete, tuple(keeps))


def plan_replace_missing(facts):
    """The ``Removals`` after storing under a name the profile had but the daemon didn't."""
    # Nothing says which file keys the new ones replace: each stays.
    pieces = facts.unused_pieces
    if facts.used_pair is not None:
        pieces = (facts.used_pair, *pieces)
    return Removals(
        keeps=tuple(
            Keep((KeysNote.UNUSED_LEFT, (_where(facts, at), at.names)))
            for at in pieces
        )
    )


def removed_section(facts, removals):
    """Where the ``Delete`` of ``removals`` removes keys, as the storage question names it, or None."""
    delete = removals.delete
    if delete is None:
        return None
    if delete.file in facts.uneditable:
        # Don't promise a removal the writer can't do.
        return None
    return keys_where(facts.files[delete.file], delete.section)


class NotRemoved(Exception):
    """A ``Delete`` the writer can't do as planned; nothing was written."""

    def __init__(self, other_case=(), still_there=()):
        super().__init__(other_case, still_there)
        self.other_case = other_case
        self.still_there = still_there


def apply(writer, facts, step):
    """Run the ``Delete`` ``step`` with ``writer``; raises ``NotRemoved``."""
    # All or nothing, so a section is never left half removed.
    try:
        writer.remove_options(
            step.names,
            step.section,
            facts.paths[step.file],
            check_permissions=step.file == CREDENTIALS_FILE,
            remove_empty_section=True,
        )
    except OptionsNotRemovedError as e:
        raise NotRemoved(e.other_case, e.left) from e


def _where(facts, pieces):
    return keys_where(facts.files[pieces.file], pieces.section)
