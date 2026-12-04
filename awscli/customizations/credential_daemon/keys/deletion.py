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
    # The typed pair was stored under the name the profile's
    # credential_daemon already had, which the credential daemon didn't
    # have.
    REPLACE_MISSING = 'replace-missing'


@dataclass(frozen=True)
class Delete:
    """Remove ``names`` from ``section`` of ``file`` (``CREDENTIALS_FILE``
    or ``CONFIG_FILE``), then print the ``note`` line (a ``KeysNote`` and
    its args)."""

    file: str
    section: str
    names: tuple
    note: tuple


@dataclass(frozen=True)
class Keep:
    """Remove nothing; print the ``note`` line (a ``KeysNote`` and its
    args)."""

    note: tuple


def plan(facts, what):
    """The ``Delete`` and ``Keep`` steps, in order, after ``what``
    (``What``) for the profile whose files say ``facts``
    (``profile_keys.KeyFacts``). Pure: reads and writes nothing."""
    if what is What.REPLACE_MISSING:
        return _replace_missing(facts)
    if what is not What.STORE:
        raise ValueError(f'No deletion plan for {what!r}')
    steps = []
    pair = facts.used_pair
    if pair is not None:
        where = _where(facts, pair)
        if facts.source_users:
            # Delete a plaintext credential only if this profile uses it
            # and no other profile does. For example, with
            #   [profile admin]
            #   role_arn = arn:aws:iam::111122223333:role/Admin
            #   source_profile = dev
            # admin assumes its role with dev's keys, so they stay, with a
            # note naming the file and section.
            steps.append(
                Keep(
                    (
                        KeysNote.KEPT_FOR_SOURCE_USERS,
                        (where, facts.source_users),
                    )
                )
            )
        else:
            # The pair botocore resolves for the profile, and a session
            # token in the same section, which belongs to the old pair.
            steps.append(
                Delete(
                    pair.file,
                    pair.section,
                    pair.names,
                    (KeysNote.REMOVED, (facts.profile, where)),
                )
            )
    for pieces in facts.unused_pieces:
        # Pieces botocore doesn't read for this profile: a second pair in
        # the other file, a lone secret, a key split across the files.
        # Not in use for this profile, so they stay, with a note.
        steps.append(
            Keep(
                (
                    KeysNote.UNUSED_LEFT,
                    (_where(facts, pieces), pieces.names),
                )
            )
        )
    return steps


def _replace_missing(facts):
    # The profile already had credential_daemon, so it used none of the
    # keys in the files, and nothing says which of them the new keys
    # replace: each stays, with a note. For example, credential_daemon =
    # keys.dev, which the credential daemon doesn't have, next to an old
    # pair in ~/.aws/credentials [dev]: the pair stays.
    pieces = facts.unused_pieces
    if facts.used_pair is not None:
        pieces = (facts.used_pair, *pieces)
    return [
        Keep((KeysNote.UNUSED_LEFT, (_where(facts, at), at.names)))
        for at in pieces
    ]


def removed_section(facts, steps):
    """Where the ``Delete`` in ``steps`` removes keys, as the storage
    question names it (``~/.aws/credentials [dev]``), or None."""
    for step in steps:
        if isinstance(step, Delete):
            if step.file in facts.uneditable:
                # The question promises only a removal that can work. For
                # example, an indented [dev] the writer can't edit keeps
                # the keys, so the question doesn't say they go.
                return None
            return keys_where(facts.files[step.file], step.section)
    return None


class NotRemoved(Exception):
    """A ``Delete`` the writer can't do as planned: ``step``. Found before
    it writes, ``other_case`` has the names written in another case (and
    is empty when the writer can't edit the section as it's written);
    found after, ``still_there`` has the names that are still there."""

    def __init__(self, step, other_case=(), still_there=()):
        super().__init__(step, other_case, still_there)
        self.step = step
        self.other_case = other_case
        self.still_there = still_there


def apply(writer, facts, steps):
    """Run the ``Delete`` steps of ``steps`` with ``writer``
    (``ConfigFileWriter``), on the files ``facts`` read. Raises
    ``NotRemoved``, or the ``OSError``, ``UnicodeDecodeError`` or
    ``ConfigParseError`` of a file it can't read or write, with the steps
    before it done.
    """
    for step in steps:
        if not isinstance(step, Delete):
            continue
        path = facts.paths[step.file]
        # Checked before anything is written, so a section is never left
        # half removed. For example, with
        #   [dev]
        #   AWS_ACCESS_KEY_ID = AKIAOLD
        #   aws_secret_access_key = oldsecret
        # the writer would remove only the secret: both keys stay instead.
        written = section_as_written(path, step.section, writer)
        if written is None:
            raise NotRemoved(step)
        other_case = written.not_lowercase(step.names)
        if other_case:
            raise NotRemoved(step, other_case=other_case)
        if written.leaves(step.names):
            # A key name on an indented line, such as
            #   s3 =
            #       aws_access_key_id = x
            # above the key's own line: the writer would remove that line
            # instead.
            raise NotRemoved(step)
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
            raise NotRemoved(step, still_there=left)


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
