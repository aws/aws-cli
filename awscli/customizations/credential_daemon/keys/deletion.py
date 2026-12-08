# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Which plaintext keys a command removes after a store."""

import enum
from dataclasses import dataclass

from botocore.configloader import raw_config_parse
from botocore.exceptions import ConfigNotFound

from awscli.customizations.credential_daemon.keys.profile_keys import (
    CREDENTIALS_FILE,
)
from awscli.customizations.credential_daemon.keys.writer_sections import (
    section_as_written,
)
from awscli.customizations.credential_daemon.storage.lines import (
    KeysNote,
    keys_where,
)


class What(enum.Enum):
    """What the command did with the keys before the plan."""

    # The typed pair was stored in the credential daemon.
    STORE = 'store'


@dataclass(frozen=True)
class Delete:
    """Remove ``names`` from ``section`` of ``file`` (``CREDENTIALS_FILE``
    or ``CONFIG_FILE``), then print the ``note`` line, and the ``also``
    lines after it (each a ``KeysNote`` and its args)."""

    file: str
    section: str
    names: tuple
    note: tuple
    also: tuple = ()


@dataclass(frozen=True)
class Keep:
    """Remove nothing; print the ``note`` line (a ``KeysNote`` and its
    args)."""

    note: tuple


@dataclass(frozen=True)
class Removals:
    """What a command does with the old keys: the one ``delete``
    (``Delete``, or None), then the ``keeps`` (``Keep`` steps)."""

    delete: Delete = None
    keeps: tuple = ()


def plan(facts, what):
    """The ``Removals`` after ``what`` (``What``) for the profile whose
    files say ``facts`` (``profile_keys.KeyFacts``). Pure: reads and
    writes nothing."""
    if what is not What.STORE:
        raise ValueError(f'No deletion plan for {what!r}')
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
            also = ((KeysNote.SOURCE_USERS_SERVED, (facts.source_users,)),)
        # The pair botocore resolves for the profile, and a session token
        # in the same section, which belongs to the old pair.
        delete = Delete(
            pair.file,
            pair.section,
            pair.names,
            (KeysNote.REMOVED, (facts.profile, where)),
            also,
        )
    for pieces in facts.unused_pieces:
        # Pieces botocore doesn't read for this profile: a second pair in
        # the other file, a lone secret, a key split across the files.
        # Not in use for this profile, so they stay, with a note.
        keeps.append(
            Keep(
                (
                    KeysNote.UNUSED_LEFT,
                    (_where(facts, pieces), pieces.names),
                )
            )
        )
    return Removals(delete, tuple(keeps))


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
    """A ``Delete`` the writer can't do as planned. Found before it
    writes, ``other_case`` has the names written in another case (and is
    empty when the writer can't edit the section as it's written); found
    after, ``still_there`` has the names that are still there."""

    def __init__(self, other_case=(), still_there=()):
        super().__init__(other_case, still_there)
        self.other_case = other_case
        self.still_there = still_there


def apply(writer, facts, step):
    """Run the ``Delete`` ``step`` with ``writer`` (``ConfigFileWriter``),
    on the file ``facts`` read. Raises ``NotRemoved``, or the ``OSError``,
    ``UnicodeDecodeError`` or ``ConfigParseError`` of a file it can't read
    or write.
    """
    path = facts.paths[step.file]
    # Checked before anything is written, so a section is never left
    # half removed. For example, with
    #   [dev]
    #   AWS_ACCESS_KEY_ID = AKIAOLD
    #   aws_secret_access_key = oldsecret
    # the writer would remove only the secret: both keys stay instead.
    written = section_as_written(path, step.section, writer)
    if written is None:
        raise NotRemoved()
    other_case = written.not_lowercase(step.names)
    if other_case:
        raise NotRemoved(other_case=other_case)
    if written.leaves(step.names):
        # A key name on an indented line, such as
        #   s3 =
        #       aws_access_key_id = x
        # above the key's own line: the writer would remove that line
        # instead. Or a key whose value goes on to an indented line, which
        # the writer would leave behind.
        raise NotRemoved()
    values = {name: None for name in step.names}
    values['__section__'] = step.section
    # None removes each key, as aws configure set does, and the
    # section's header goes too when nothing is left in it. For
    # example, ~/.aws/credentials [dev] with only the old pair is
    # gone after the store; one with mfa_serial keeps that line.
    writer.update_config(
        values,
        path,
        check_permissions=step.file == CREDENTIALS_FILE,
        remove_empty_section=True,
    )
    left = _still_there(path, step)
    if left:
        raise NotRemoved(still_there=left)


def _still_there(path, step):
    # Read back as the session reads it, where key names are matched
    # without case, in case the write missed one the check above didn't
    # catch. Returns the names still there.
    try:
        section = raw_config_parse(path).get(step.section, {})
    except ConfigNotFound:
        return ()
    return tuple(name for name in step.names if name in section)


def _where(facts, pieces):
    return keys_where(facts.files[pieces.file], pieces.section)
