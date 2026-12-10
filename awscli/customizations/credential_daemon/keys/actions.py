# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a command does with the access keys a run typed."""

from dataclasses import dataclass

from awscli.customizations.configure import profile_to_section
from awscli.customizations.credential_daemon.keys.profile_keys import (
    ACCESS_KEY_ID_KEY,
    CONFIG_FILE,
    CREDENTIALS_FILE,
)
from awscli.customizations.credential_daemon.keys.typed import (
    TypedKind,
    from_files,
)
from awscli.customizations.credential_daemon.messages import KeysErrorCode
from awscli.customizations.credential_daemon.names import (
    KEYS_TAG,
    tagged_credential_name,
)
from awscli.customizations.credential_daemon.storage.lines import (
    KeysNote,
    keys_where,
)
from awscli.customizations.credential_daemon.storage.values import (
    Kind,
    Mode,
    Storage,
)


@dataclass(frozen=True)
class Upstream:
    """The command writes the keys to the files, as before."""


@dataclass(frozen=True)
class Store:
    """Store the typed pair in the credential daemon under ``name``, with
    MFA ``device`` (None for none), and point the profile at it. The old
    keys stay in the files; ``notes`` are the lines that say so (each a
    ``lines.KeysNote`` and its args).

    ``key_id`` is the access key ID stored with the typed secret when the
    run typed only the secret, or None to store the typed key ID."""

    name: str
    device: str = None
    notes: tuple = ()
    key_id: str = None


@dataclass(frozen=True)
class KeepFiles:
    """The command writes the keys to the files, as before, and prints
    ``note`` (a ``lines.KeysNote`` and its args)."""

    note: tuple


@dataclass(frozen=True)
class Refuse:
    """Refuse the command: ``code`` (``messages.KeysErrorCode``) and the
    facts its message names, ``args``. Nothing is written."""

    code: KeysErrorCode
    args: tuple = ()


def keys_mode(facts, typed):
    """The storage ``Mode`` to decide for ``typed`` (``typed.Typed``) for
    the profile whose files say ``facts`` (``profile_keys.KeyFacts``), or
    None when the outcome doesn't depend on the profile's storage. The
    caller's decision for it raises its refusals, such as an invalid
    ``credential_storage``."""
    route = _route(facts, typed)
    return route.mode if isinstance(route, _Decide) else None


def keys_action(facts, typed, choice):
    """What to do with ``typed`` (``typed.Typed``) for the profile whose
    files say ``facts`` (``profile_keys.KeyFacts``): ``Upstream``,
    ``Store``, ``KeepFiles`` or ``Refuse``. First match wins.

    ``choice`` is the profile's storage for ``keys_mode``'s ``Mode``: the
    decision the profile has, or the storage question's answer. It's None
    when ``keys_mode`` is None, and isn't read then.
    """
    route = _route(facts, typed)
    if not isinstance(route, _Decide):
        return route
    return route.then(choice)


@dataclass(frozen=True)
class _Decide:
    """The outcome depends on the profile's storage for ``mode``:
    ``then(choice)`` gives it."""

    mode: Mode
    then: object


def _route(facts, typed):
    # The checks before the storage decision, shared by keys_mode and
    # keys_action so both take the same path: an action, or _Decide.
    if typed.kind is TypedKind.NONE:
        # Such as only a new region: nothing about keys to decide, so a
        # typo in credential_storage doesn't stop a region change.
        return Upstream()
    pointer = facts.pointer
    if pointer.error is not None:
        # A credential_daemon every tool refuses, such as
        #   credential_daemon = my keys
        # or one next to role_arn, or an SSO profile with sso_account_id
        # but no sso_role_name, gets the same config error, rather than
        # keys written where nothing would use them.
        return Refuse(KeysErrorCode.BROKEN_POINTER, (pointer.error.message,))
    if pointer.name is None and facts.other_source is not None:
        # A profile that gets its credentials another way, such as
        # role_arn with source_profile, or sso_session with an account and
        # a role, keeps its own behavior: the keys go to the files.
        return Upstream()
    if facts.config_headers > 1:
        # Two sections for one profile, such as [default] with region
        # and [profile default] with mfa_serial: the session reads only
        # the last, while aws configure writes to the first, so a pointer
        # would land where nothing reads it. Files, as before.
        return Upstream()
    if pointer.name is not None:
        # Until the CLI can replace keys in the credential daemon, keys
        # typed for a profile with, for example,
        #   credential_daemon = keys.dev
        # go to ~/.aws/credentials as before, and aren't used while
        # credential_daemon is set.
        return Upstream()
    if typed.kind is TypedKind.PAIR:
        return _pair(facts)
    if typed.kind is TypedKind.TEMP:
        return _temporary(facts)
    return _one_key(facts, typed)


def _pair(facts):
    if facts.used_pair is None and facts.config_section not in (
        None,
        profile_to_section(facts.profile),
    ):
        # A profile with no keys yet whose one section the session reads
        # isn't the one aws configure writes to, such as [profile default]
        # for the default profile, [profile  ci] (two spaces) or
        # [profiles ci] for ci, or [profile "my dev"] for 'my dev' (aws
        # configure writes [profile 'my dev']). A store would add that
        # section after it with credential_daemon, and the session,
        # reading only the last, would lose mfa_serial and region. Files,
        # as before, with nothing asked.
        return Upstream()
    device = _device(facts)
    hidden = _default_section_hidden(facts)
    # The question names the MFA device the keys are stored with. It isn't
    # asked when a yes would be refused (_default_section_hidden), so the
    # keys go to the files as before.
    mode = Mode(kind=Kind.STATIC_KEYS, may_ask=not hidden, mfa_device=device)

    def then(choice):
        if choice.storage is not Storage.DAEMON:
            # Files: a no, a saved file, or nothing asked.
            return Upstream()
        if hidden:
            return _refuse_hidden(facts)
        # An existing profile whose storage is daemon, such as one with
        # credential_storage = daemon and its keys in ~/.aws/credentials
        # [dev], stores the typed keys too, with no question. The old keys
        # stay, with a note (_old_keys_notes).
        return Store(
            tagged_credential_name(KEYS_TAG, facts.profile),
            device,
            _old_keys_notes(facts),
        )

    return _Decide(mode, then)


def _temporary(facts):
    # The credential daemon doesn't take
    # temporary keys (an ASIA key ID or a session token), so they go to
    # the files, with a note when the profile's storage is daemon.
    def then(choice):
        if choice.storage is not Storage.DAEMON:
            return Upstream()
        return KeepFiles(
            (KeysNote.TEMPORARY_IN_FILES, (facts.files[CREDENTIALS_FILE],))
        )

    return _Decide(Mode(kind=Kind.STATIC_KEYS), then)


def _one_key(facts, typed):
    device = _device(facts)
    # The device is only shown: in the line after a store, with the
    # mfa-login hint.
    mode = Mode(kind=Kind.STATIC_KEYS, mfa_device=device)

    def then(choice):
        if choice.storage is not Storage.DAEMON:
            return Upstream()
        if _default_section_hidden(facts):
            return _refuse_hidden(facts)
        key_id = _current_key_id(facts, typed)
        if key_id is None:
            # One key that can't make a pair, for a profile whose storage
            # is daemon, such as only a new key ID, or a secret for a
            # profile with no keys yet: it can't be stored alone, and
            # writing it would put a plaintext key in the files of a
            # profile that chose the credential daemon.
            return Refuse(KeysErrorCode.BOTH_KEYS, (facts.profile,))
        # Only a new secret, with the key ID prompt kept, is paired with
        # the key ID the profile uses now, as the files would pair them.
        # For example, for credential_storage = daemon and
        # ~/.aws/credentials [dev] with AKIAOLD and its old secret, a new
        # secret stores AKIAOLD with it, and the old keys stay as for a
        # typed pair.
        return Store(
            tagged_credential_name(KEYS_TAG, facts.profile),
            device,
            _old_keys_notes(facts),
            key_id=key_id,
        )

    return _Decide(mode, then)


def _default_section_hidden(facts):
    # The default profile with its keys only in ~/.aws/config [profile
    # default]. aws configure writes the default profile to [default], so
    # a store would add a [default] after it, with credential_daemon; the
    # session reads only the last of the two, so [profile default] would
    # be hidden, region and mfa_serial included, and its keys left behind
    # in a section nothing reads. So a store is refused before anything
    # is written, and the message says to rename the section. For
    # example:
    #   [profile default]
    #   region = us-west-2
    #   aws_access_key_id = AKIAOLD
    #   aws_secret_access_key = oldsecret
    # [default] itself gets the write, so it isn't refused. Nor are keys
    # in ~/.aws/credentials [default]: the new [default] still hides
    # [profile default], but so does aws configure's write for the
    # default profile today, which adds an empty [default] even when only
    # keys are typed, and no keys are left behind there.
    pair = facts.used_pair
    return (
        facts.profile == 'default'
        and facts.config_section not in (None, 'default')
        and pair is not None
        and pair.file == CONFIG_FILE
    )


def _refuse_hidden(facts):
    return Refuse(
        KeysErrorCode.DEFAULT_SECTION_HIDDEN,
        (facts.files[CONFIG_FILE], facts.config_section),
    )


def _current_key_id(facts, typed):
    # The key ID for a lone typed secret: the one in the pair botocore
    # uses for the profile, if that pair is long-term. A key ID without
    # its secret is no pair (botocore fails there), and temporary keys
    # (an ASIA key ID, or a token next to the pair) aren't stored.
    if typed.key_id is not None or typed.secret is None:
        return None
    pair = facts.used_pair
    if pair is None or from_files(pair).temporary:
        return None
    return pair.values[ACCESS_KEY_ID_KEY]


def _old_keys_notes(facts):
    # After a store, the old keys stay where they are, so the profile
    # still has plaintext keys on disk. A note for each section with some
    # says where, in the order botocore reads them. For example, for
    # ~/.aws/credentials [dev] with the old pair:
    #   Note: The old keys for profile 'dev' stay in ~/.aws/credentials
    #   [dev].
    notes = []
    pair = facts.used_pair
    if pair is not None:
        where = keys_where(facts.files[pair.file], pair.section)
        if facts.source_users:
            # Another profile, such as one with source_profile = dev,
            # assumes its role with these keys: the note says so, so
            # they aren't removed by hand.
            notes.append(
                (
                    KeysNote.KEPT_FOR_SOURCE_USERS,
                    (where, facts.source_users),
                )
            )
        else:
            notes.append((KeysNote.OLD_KEYS_STAY, (facts.profile, where)))
    for pieces in facts.unused_pieces:
        # Pieces botocore doesn't read for this profile: a second pair in
        # the other file, a lone secret, a key split across the files.
        notes.append(
            (
                KeysNote.UNUSED_LEFT,
                (
                    keys_where(facts.files[pieces.file], pieces.section),
                    pieces.names,
                ),
            )
        )
    return tuple(notes)


def _device(facts):
    device = facts.mfa_serial
    if not device or not isinstance(device, str):
        # An empty mfa_serial, or one with an indented block under it,
        # names no device to store.
        return None
    return device
