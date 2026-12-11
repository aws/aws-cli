# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a command's access keys came to: a store that didn't work, a
refusal, or a note it prints, each with the facts its text names."""

from dataclasses import dataclass


class KeysStoreError(Exception):
    """A store of keys under credential ``name`` that didn't work, for
    ``messages.keys_error``.

    ``error`` is the credential daemon's error, if any, and ``device`` the
    MFA device sent with the keys, or None.
    """

    def __init__(self, name, error=None, device=None):
        super().__init__(name)
        self.name = name
        self.error = error
        self.device = device


class KeysDaemonDown(KeysStoreError):
    """The credential daemon isn't there to answer."""


class NameTaken(KeysStoreError):
    """The credential daemon already has a credential with the name."""


class ApprovalNeeded(KeysStoreError):
    """The credential daemon holds the store for the customer's
    approval."""


class ReplaceApprovalNeeded(KeysStoreError):
    """The credential daemon holds a replace of the keys for the
    customer's approval. ``region`` is the region sent with them."""

    def __init__(self, name, error, device, region):
        super().__init__(name, error, device)
        self.region = region


class StoreFailed(KeysStoreError):
    """The credential daemon refused the store, or failed it."""


@dataclass(frozen=True)
class Refuse:
    """Refuse the command before anything is sent or written. Each kind
    has the facts its message names (``messages.keys_error``)."""


@dataclass(frozen=True)
class PointerRefused(Refuse):
    """A credential_daemon tools refuse: ``message`` is their config
    error."""

    message: str


@dataclass(frozen=True)
class BothKeys(Refuse):
    """One key typed where the credential daemon needs the pair."""

    profile: str


@dataclass(frozen=True)
class DefaultSectionHidden(Refuse):
    """Keys for the default profile that aws configure would write next
    to a ``section`` of ``config_file`` that tools wouldn't read."""

    config_file: str
    section: str


@dataclass(frozen=True)
class PointerSectionHidden(Refuse):
    """``profile``'s credential_daemon is in ``section`` of
    ``config_file``, but aws configure writes to ``target``."""

    profile: str
    config_file: str
    section: str
    target: str


@dataclass(frozen=True)
class NameInUse(Refuse):
    """Credential ``name`` is in use: by the profiles ``users``, or in
    the credential daemon already (``stored``). ``device`` is the MFA
    device typed with the keys, or None."""

    name: str
    users: tuple
    device: object
    stored: bool


@dataclass(frozen=True)
class MoveBothKeys(Refuse):
    """One key typed for a move of ``profile`` to files."""

    profile: str


@dataclass(frozen=True)
class PointerNotKeys(Refuse):
    """``profile`` signs in through the credential daemon (credential
    ``name``), which keys never replace."""

    profile: str
    name: str


@dataclass(frozen=True)
class PointerOtherKeys(Refuse):
    """``profile`` uses keys another tool stored as ``name``."""

    profile: str
    name: str


@dataclass(frozen=True)
class TempToDaemon(Refuse):
    """Temporary keys for ``profile``, whose credential ``name`` is in the
    credential daemon. ``storage_set_in`` is where the setting that keeps
    it there is set (``messages.STORAGE_ENV`` for the variable), or
    None."""

    profile: str
    name: str
    storage_set_in: object


@dataclass(frozen=True)
class SetRefused(Refuse):
    """aws configure set for keys that would go to the credential
    daemon."""

    profile: str


@dataclass(frozen=True)
class KeysNote:
    """A line aws configure prints about access keys it kept in files or
    removed from them (``lines.keys_note``)."""


@dataclass(frozen=True)
class TemporaryInFiles(KeysNote):
    credentials_file: str


@dataclass(frozen=True)
class Removed(KeysNote):
    profile: str
    where: str


@dataclass(frozen=True)
class SourceUsersServed(KeysNote):
    users: tuple


@dataclass(frozen=True)
class UnusedLeft(KeysNote):
    # The pieces' names, such as aws_access_key_id.
    where: str
    names: tuple


@dataclass(frozen=True)
class MovedToFiles(KeysNote):
    profile: str
    credentials_file: str


@dataclass(frozen=True)
class RemovedFromDaemon(KeysNote):
    name: str


@dataclass(frozen=True)
class StaysForUsers(KeysNote):
    # The profiles that still name it.
    name: str
    users: tuple


@dataclass(frozen=True)
class StaysNotCliKeys(KeysNote):
    name: str


@dataclass(frozen=True)
class SharedWith(KeysNote):
    # The other profiles that name it.
    name: str
    users: tuple
