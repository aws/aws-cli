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

_TEMPORARY_KEY_ID_PREFIX = 'ASIA'


class TypedKind(enum.Enum):
    """What kind of keys a run typed."""

    NONE = 'none'
    PAIR = 'pair'
    TEMP = 'temp'
    ONE_KEY = 'one_key'


@dataclass(frozen=True)
class Typed:
    """What a run typed; None marks a value it didn't type."""

    kind: TypedKind
    key_id: object = None
    secret: object = None
    token: object = None
    files_complete: bool = False
    temporary: bool = False


def typed_from(command, new_values, section):
    """The ``Typed`` for the values ``command`` is about to write over ``section``."""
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
        files_complete=bool(key_id and secret),
        temporary=temporary,
    )


def from_files(pair):
    """The ``Typed`` for a pair already in the files, as if it had been typed."""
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
    return bool(token) or bool(
        key_id and key_id.startswith(_TEMPORARY_KEY_ID_PREFIX)
    )
