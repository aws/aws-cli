# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Which plaintext keys a command removes after a store."""

from dataclasses import dataclass

from awscli.customizations.configure.writer import OptionsNotRemovedError
from awscli.customizations.credential_daemon.keys.outcomes import (
    Removed,
    SourceUsersServed,
    UnusedLeft,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CREDENTIALS_FILE,
)
from awscli.customizations.credential_daemon.plan import (
    Edit,
    PlanWriter,
    Stage,
)
from awscli.customizations.credential_daemon.storage.lines import (
    keys_where,
)


@dataclass(frozen=True)
class Delete:
    """Remove ``names`` from ``section`` of ``file`` (``CREDENTIALS_FILE``
    or ``CONFIG_FILE``), then print the ``note`` line, and the ``also``
    lines after it (each a ``keys.outcomes.KeysNote``)."""

    file: str
    section: str
    names: tuple
    note: object
    also: tuple = ()


@dataclass(frozen=True)
class Keep:
    """Remove nothing; print the ``note`` line (a
    ``keys.outcomes.KeysNote``)."""

    note: object


@dataclass(frozen=True)
class Removals:
    """What a command does with the old keys: the one ``delete``
    (``Delete``, or None), then the ``keeps`` (``Keep`` steps)."""

    delete: Delete = None
    keeps: tuple = ()


def plan(facts):
    """The ``Removals`` after the typed pair was stored in the credential
    daemon, for the profile whose files say ``facts``
    (``profile_keys.KeyFacts``). Pure: reads and writes nothing."""
    delete, keeps = None, []
    pair = facts.used_pair
    if pair is not None:
        where = _where(facts, pair)
        also = ()
        if facts.source_users:
            # Another profile that assumes a role with these keys doesn't
            # keep them. For example, with
            #   [profile admin]
            #   role_arn = arn:aws:iam::111122223333:role/Admin
            #   source_profile = dev
            # the CLI gets admin's source credentials through dev's
            # credential_daemon, so admin keeps working, and a line names
            # it. admin works only through dev: a tool that can't read dev
            # after the move, such as an older SDK, couldn't assume admin's
            # role with the keys left either, and the customer accepted
            # that for dev. Keeping them would leave two copies, where an
            # edit to the plaintext one silently does nothing in the CLI.
            also = (SourceUsersServed(facts.source_users),)
        # The pair botocore resolves for the profile, and a session token
        # in the same section, which belongs to the old pair.
        delete = Delete(
            pair.file,
            pair.section,
            pair.names,
            Removed(facts.profile, where),
            also,
        )
    for pieces in facts.unused_pieces:
        # Pieces botocore doesn't read for this profile: a second pair in
        # the other file, a lone secret, a key split across the files.
        # Not in use for this profile, so they stay, with a note.
        keeps.append(Keep(UnusedLeft(_where(facts, pieces), pieces.names)))
    return Removals(delete, tuple(keeps))


def plan_replace_missing(facts):
    """The ``Removals`` after the typed pair was stored under the name the
    profile's credential_daemon already had, which the credential daemon
    didn't have, for the profile whose files say ``facts``. Pure: reads
    and writes nothing."""
    # The profile already had credential_daemon, so it used none of the
    # keys in the files, and nothing says which of them the new keys
    # replace: each stays, with a note. For example, credential_daemon =
    # keys.dev, which the credential daemon doesn't have, next to an old
    # pair in ~/.aws/credentials [dev]: the pair stays.
    pieces = facts.unused_pieces
    if facts.used_pair is not None:
        pieces = (facts.used_pair, *pieces)
    return Removals(
        keeps=tuple(
            Keep(UnusedLeft(_where(facts, at), at.names)) for at in pieces
        )
    )


def removed_section(facts, removals):
    """Where the ``Delete`` of ``removals`` (``Removals``) removes keys,
    as the storage question names it (``~/.aws/credentials [dev]``), or
    None."""
    delete = removals.delete
    if delete is None:
        return None
    if delete.file in facts.uneditable:
        # The question promises only a removal that can work. For
        # example, an indented [dev] the writer can't edit keeps the
        # keys, so the question doesn't say they go.
        return None
    return keys_where(facts.files[delete.file], delete.section)


class NotRemoved(Exception):
    """A ``Delete`` the writer can't do as planned, so nothing was
    written: ``other_case`` has the names written in another case, and
    ``still_there`` the names the edit would leave; both are empty when
    the writer can't edit the section as it's written."""

    def __init__(self, other_case=(), still_there=()):
        super().__init__(other_case, still_there)
        self.other_case = other_case
        self.still_there = still_there


def apply(writer, facts, step):
    """Run the ``Delete`` ``step`` with ``writer`` (``ConfigFileWriter``),
    on the file ``facts`` read, in one write (``removal_stage``). Raises
    ``NotRemoved``, or the ``OSError`` or ``UnicodeDecodeError`` of a file
    it can't read or write, and leaves the file as it was then.
    """
    # All or nothing, so a section is never left half removed. For
    # example, with
    #   [dev]
    #   AWS_ACCESS_KEY_ID = AKIAOLD
    #   aws_secret_access_key = oldsecret
    # the writer would remove only the secret: both keys stay instead.
    # None removes each key, as aws configure set does, and the section's
    # header goes too when nothing is left in it. For example,
    # ~/.aws/credentials [dev] with only the old pair is gone after the
    # store; one with mfa_serial keeps that line.
    try:
        writer.remove_options(
            step.names,
            step.section,
            facts.paths[step.file],
            remove_empty_section=True,
            check_only=True,
        )
    except OptionsNotRemovedError as e:
        raise NotRemoved(e.other_case, e.left) from e
    PlanWriter(facts.paths, writer=writer).write(removal_stage(step))


def removal_stage(step):
    """The ``Stage`` that removes the ``Delete`` ``step``'s keys."""
    return Stage(
        (
            Edit(
                step.file,
                step.section,
                {name: None for name in step.names},
                remove_empty_section=True,
                check_permissions=step.file == CREDENTIALS_FILE,
            ),
        )
    )


def _where(facts, pieces):
    return keys_where(facts.files[pieces.file], pieces.section)
