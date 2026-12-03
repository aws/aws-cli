# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a run of a command typed for a profile's access keys."""

import enum
from dataclasses import dataclass

from awscli.customizations.credential_daemon.keys.profile_keys import (
    ACCESS_KEY_ID_KEY,
    SECRET_ACCESS_KEY_KEY,
    SESSION_TOKEN_KEY,
    TOKEN_READ_ORDER,
)

CONFIGURE = 'configure'
IMPORT = 'import'

_KEY_NAMES = (ACCESS_KEY_ID_KEY, SECRET_ACCESS_KEY_KEY, SESSION_TOKEN_KEY)

# An access key ID that starts with this is a temporary one, which needs a
# session token.
_TEMPORARY_KEY_ID_PREFIX = 'ASIA'


class TypedKind(enum.Enum):
    """What kind of keys a run typed."""

    # No key or token, such as only a new region.
    NONE = 'none'
    # A long-term key ID and its secret, typed together, with no token.
    PAIR = 'pair'
    # A key or token, and the profile's keys once written are temporary.
    TEMP = 'temp'
    # One key only, and the profile's keys once written are long-term.
    ONE_KEY = 'one_key'


@dataclass(frozen=True)
class Typed:
    """What a run typed: its ``kind``, and the ``key_id``, ``secret`` and
    ``token`` it typed (None for one it didn't).

    ``files_complete`` is whether the run leaves a pair it typed in the
    files: it typed both a key ID and a secret, long-term or temporary.
    ``temporary`` is whether the profile's keys, once written, are
    temporary.
    """

    kind: TypedKind
    key_id: object = None
    secret: object = None
    token: object = None
    files_complete: bool = False
    temporary: bool = False


def typed_from(command, new_values, section):
    """The ``Typed`` for ``new_values``, the values ``command``
    (``CONFIGURE``, or ``IMPORT`` for one row of the CSV) is about to write
    for a profile whose keys before the write are ``section``
    (``profile_keys.KeySection``)."""
    # aws configure import writes a row's key ID and secret over the
    # profile's, as aws configure does when both are typed, so the same
    # kinds apply. It leaves a session token in the section: a pair with
    # no token is still PAIR, which stores it and removes that token with
    # the old keys.
    if command not in (CONFIGURE, IMPORT):
        raise ValueError(f'No typed keys for command {command!r}')
    key_id = new_values.get(ACCESS_KEY_ID_KEY)
    secret = new_values.get(SECRET_ACCESS_KEY_KEY)
    token = new_values.get(SESSION_TOKEN_KEY)
    temporary = _temporary(
        new_values.get(ACCESS_KEY_ID_KEY, section.key_id),
        new_values.get(SESSION_TOKEN_KEY, section.token),
    )
    if not any(name in new_values for name in _KEY_NAMES):
        kind = TypedKind.NONE
    elif (
        key_id
        and secret
        and not key_id.startswith(_TEMPORARY_KEY_ID_PREFIX)
        and not token
    ):
        # Only both keys, typed together: a lone key ID or secret, or
        # temporary keys (an ASIA key ID, or a session token), go to the
        # files as before.
        kind = TypedKind.PAIR
    elif temporary:
        kind = TypedKind.TEMP
    else:
        kind = TypedKind.ONE_KEY
    return Typed(
        kind,
        key_id=key_id,
        secret=secret,
        token=token,
        # Only a run that typed both keys leaves a pair it typed. For
        # example, only a new session token is TEMP but leaves the
        # profile's old key ID and secret, so it isn't complete.
        files_complete=bool(key_id and secret),
        temporary=temporary,
    )


def from_files(pair):
    """The ``Typed`` for a pair already in the files, ``pair``
    (``profile_keys.KeyFacts.used_pair``), as if it had been typed: such
    as the pair a lone typed secret replaces the secret of
    (``actions._one_key``)."""
    key_id = pair.values.get(ACCESS_KEY_ID_KEY)
    secret = pair.values.get(SECRET_ACCESS_KEY_KEY)
    token = next(
        (
            pair.values[name]
            for name in TOKEN_READ_ORDER
            if name in pair.values
        ),
        None,
    )
    temporary = _temporary(key_id, token)
    return Typed(
        TypedKind.TEMP if temporary else TypedKind.PAIR,
        key_id=key_id,
        secret=secret,
        token=token,
        files_complete=True,
        temporary=temporary,
    )


def _temporary(key_id, token):
    # The profile's keys once written: a session token, or an ASIA key
    # ID, is temporary.
    return bool(token) or bool(
        key_id and key_id.startswith(_TEMPORARY_KEY_ID_PREFIX)
    )
