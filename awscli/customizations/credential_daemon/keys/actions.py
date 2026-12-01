# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a command does with the access keys a run typed."""

from dataclasses import dataclass, field

from awscli.customizations.configure import profile_to_section
from awscli.customizations.credential_daemon.keys import deletion
from awscli.customizations.credential_daemon.keys.profile_keys import (
    ACCESS_KEY_ID_KEY,
    CONFIG_FILE,
    CREDENTIALS_FILE,
    PointerKind,
)
from awscli.customizations.credential_daemon.keys.typed import (
    TypedKind,
    from_files,
)
from awscli.customizations.credential_daemon.messages import (
    STORAGE_ENV,
    KeysErrorCode,
)
from awscli.customizations.credential_daemon.names import is_cli_keys_row
from awscli.customizations.credential_daemon.storage.lines import (
    KeysNote,
    keys_where,
)
from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    Kind,
    Mode,
    Source,
    Storage,
)


@dataclass(frozen=True)
class Upstream:
    """The command writes the keys to the files, as before."""


@dataclass(frozen=True)
class Store:
    """Store the typed pair in the credential daemon under ``name``, with
    MFA ``device`` (None for none), and point the profile at it. Then
    the ``removals`` (``deletion.plan``) run on the files.

    ``key_id`` is the access key ID stored with the typed secret when the
    run typed only the secret, or None to store the typed key ID.
    ``replaces`` is whether the credential daemon already has ``name``,
    as keys the CLI stored that no profile names, so the store replaces
    them."""

    name: str
    device: str = None
    removals: deletion.Removals = field(default_factory=deletion.Removals)
    key_id: str = None
    replaces: bool = False


@dataclass(frozen=True)
class Replace:
    """Store the typed pair over credential ``name``, the one the
    profile's ``credential_daemon`` names, with MFA ``device`` (None for
    none). ``missing`` is whether the credential daemon doesn't have it,
    so it's a new store. ``users`` are the other profiles that name it,
    which get the new keys too. Then the ``removals`` run."""

    name: str
    device: str = None
    removals: deletion.Removals = field(default_factory=deletion.Removals)
    missing: bool = False
    users: tuple = ()


@dataclass(frozen=True)
class ToFiles:
    """Move the profile back to files: the command writes the keys to the
    files, as before, removes ``credential_daemon``, then removes
    credential ``name`` from the credential daemon if it's the CLI's keys
    and no other profile names it."""

    name: str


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
    ``Store``, ``Replace``, ``ToFiles``, ``KeepFiles`` or ``Refuse``. First
    match wins.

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
    if files_as_before(facts):
        return Upstream()
    if pointer.name is not None:
        return _pointer(facts, typed)
    if typed.kind is TypedKind.PAIR:
        return _pair(facts)
    if typed.kind is TypedKind.TEMP:
        return _temporary(facts)
    return _one_key(facts, typed)


def files_as_before(facts):
    """Whether aws configure writes any keys for the profile whose files
    say ``facts`` to the files as before, whatever the storage says.
    ``aws configure set`` asks the same."""
    if facts.pointer.name is None and facts.other_source is not None:
        # A profile that gets its credentials another way, such as
        # role_arn with source_profile, or sso_session with an account and
        # a role, keeps its own behavior: the keys go to the files.
        return True
    if sso_keeps_pointer(facts):
        return True
    # Two sections for one profile, such as [default] with region and
    # [profile default] with mfa_serial: the session reads only the last,
    # while aws configure writes to the first, so a pointer would land
    # where nothing reads it. Files, as before.
    return facts.config_headers > 1


def sso_keeps_pointer(facts):
    """Whether keys typed for the profile ``facts`` describe go to the
    files and leave its ``credential_daemon`` as it is."""
    # For example
    #   [profile dev]
    #   sso_session = acme
    #   sso_account_id = 111111111111
    #   sso_role_name = Dev
    #   credential_daemon = sso.acme
    # The keys go to the files, and credential_daemon and sso.acme stay,
    # with nothing said, whatever the storage and whether sso.acme is
    # listed. That's what aws configure does today for an SSO profile: it
    # writes the keys though SSO wins. Storing them would replace the
    # pointer, so dev would stop signing in with SSO, and refusing would
    # stop a command that works today.
    return facts.signs_in_with_sso and facts.pointer.name != facts.keys_name


def _pair(facts):
    if section_keeps_files(facts):
        # Files, as before, with nothing asked, whatever the storage says.
        return Upstream()
    removals = deletion.plan(facts)
    device = _device(facts)
    hidden = _default_section_hidden(facts)
    # The one question names the old keys a yes removes, such as
    # ~/.aws/credentials [dev], so there's no second prompt; and the MFA
    # device the keys are stored with. It isn't asked when a yes would be
    # refused (_default_section_hidden), so the keys go to the files as
    # before.
    mode = Mode(
        kind=Kind.STATIC_KEYS,
        may_ask=not hidden,
        mfa_device=device,
        replaces_file_keys=deletion.removed_section(facts, removals),
        source_users=facts.source_users,
    )

    def then(choice):
        if choice.storage is not Storage.DAEMON:
            # Files: a no, a saved file, or nothing asked.
            return Upstream()
        if hidden:
            return _refuse_hidden(facts)
        # An existing profile whose storage is daemon, such as one with
        # credential_storage = daemon and its keys in ~/.aws/credentials
        # [dev], stores the typed keys too, with no question, then removes
        # the old ones.
        return _store(facts, device, removals)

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
        if section_keeps_files(facts):
            # Files, as for a pair: such as a new
            # secret for [profile  ci], which would pair with the key ID in
            # use and be stored. A refusal asking for both keys would
            # promise a store that a pair doesn't get either.
            return Upstream()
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
        # secret stores AKIAOLD with it, then the old keys go as for a
        # typed pair.
        return _store(
            facts,
            device,
            deletion.plan(facts),
            key_id=key_id,
        )

    return _Decide(mode, then)


def _store(facts, device, removals, key_id=None):
    # The profile's own name in the credential daemon, such as keys.dev,
    # is read once for the run.
    name = facts.keys_name
    row = facts.name_row
    users = facts.name_users
    if users:
        # Another profile names it, such as [profile ci] with
        # credential_daemon = keys.dev: storing or replacing it would
        # switch ci to dev's keys, even while the credential daemon
        # doesn't have it yet.
        return Refuse(
            KeysErrorCode.NAME_IN_USE,
            (name, users, device, row is not None),
        )
    if row is None:
        return Store(name, device, removals, key_id)
    if is_cli_keys_row(row):
        # Keys the CLI stored that no profile names any more, such as
        # keys.dev left in the credential daemon when its removal after a
        # move back to files waited for an approval: replaced, with the
        # credential daemon's approval when it asks for one, rather than a
        # dead end.
        return Store(name, device, removals, key_id, replaces=True)
    # Anything else, such as a sign-in, another tool's keys.dev, or keys
    # the CLI stored but didn't tag (stopped between the store and
    # credential/tag), is never replaced.
    return Refuse(KeysErrorCode.NAME_IN_USE, (name, (), device, True))


def _pointer(facts, typed):
    # The profile already names a credential, such as
    #   credential_daemon = keys.dev
    # Its storage says whether the typed keys replace it there or move the
    # profile back to files. Nothing is asked: with nothing set, storage
    # is daemon for a profile with credential_daemon.
    device = _device(facts)
    name = facts.pointer.name

    def then(choice):
        if choice.storage is not Storage.DAEMON:
            if typed.files_complete and typed.key_id and typed.secret:
                # credential_storage = file: the keys go to the files and the
                # profile stops using the credential daemon. No call to it
                # before the write, so an uninstalled credential daemon
                # doesn't block the move.
                return ToFiles(name)
            # Not both keys, such as only a new secret, or an ASIA key ID and
            # a token with no secret: the files would get no usable pair, so
            # a move would leave the profile with no credentials, and staying
            # would leave a lone plaintext key with nothing said. Both are
            # needed.
            return Refuse(KeysErrorCode.MOVE_BOTH_KEYS, (facts.profile,))
        if _other_section(facts):
            # credential_daemon in a section aws configure doesn't write to,
            # such as a hand-written
            #   [profile  ci]
            #   credential_daemon = keys.ci
            # aws configure's config write would add [profile ci] after it,
            # and the session, reading only the last, would lose the
            # pointer and fall through to other credentials. So it's
            # refused before anything is sent, with the section to rename
            # it to, as for the default profile's keys in [profile
            # default]; and by import, so a CSV doesn't replace keys the
            # next aws configure couldn't keep pointed at.
            return _refuse_other_section(facts)
        kind = facts.pointer_kind
        if kind is PointerKind.SIGN_IN:
            # Such as credential_daemon = login.dev: keys never replace a
            # sign-in.
            return Refuse(
                KeysErrorCode.POINTER_NOT_KEYS, (facts.profile, name)
            )
        if kind is PointerKind.OTHER_KEYS:
            # Keys the CLI didn't store, or didn't tag: only the CLI's own
            # keys are replaced.
            return Refuse(
                KeysErrorCode.POINTER_OTHER_KEYS, (facts.profile, name)
            )
        if typed.kind is TypedKind.TEMP:
            # The credential daemon doesn't take temporary keys, and the
            # files would be shadowed by credential_daemon.
            return Refuse(
                KeysErrorCode.TEMP_TO_DAEMON,
                (facts.profile, name, _storage_set_in(facts, choice)),
            )
        if typed.kind is not TypedKind.PAIR:
            # One key can't replace the stored pair: there's no way to know
            # the stored key ID or secret to pair it with.
            return Refuse(KeysErrorCode.BOTH_KEYS, (facts.profile,))
        if kind is PointerKind.MISSING:
            # A name the credential daemon doesn't have, such as keys.dev
            # after its removal: stored under that name, with no approval.
            # The keys left in the files aren't used while credential_daemon
            # is set, so they stay, with a note.
            return Replace(
                name,
                device,
                deletion.plan_replace_missing(facts),
                missing=True,
                users=facts.pointer_users,
            )
        # Rotation: the new pair replaces the stored one, with the credential
        # daemon's approval when it asks for one. Other profiles that name
        # it, such as [profile ci] with credential_daemon = keys.dev too,
        # share it on purpose, so they get the new keys, and a note says so.
        return Replace(name, device, users=facts.pointer_users)

    return _Decide(Mode(kind=Kind.STATIC_KEYS, mfa_device=device), then)


def _storage_set_in(facts, choice):
    # Where the setting that keeps the profile on the credential daemon is,
    # so the refusal's way to files changes that one: STORAGE_ENV for
    # AWS_CREDENTIAL_STORAGE, the section of ~/.aws/credentials (such as
    # ~/.aws/credentials [dev]) when it sets credential_storage there,
    # which wins over ~/.aws/config; else None, where aws configure set
    # writes it.
    if choice.source is Source.ENV:
        return STORAGE_ENV
    if CREDENTIAL_STORAGE in (facts.credentials or {}):
        return keys_where(facts.files[CREDENTIALS_FILE], facts.profile)
    return None


def section_keeps_files(facts):
    """Whether aws configure, its import and aws configure set keep the
    keys of the profile whose files say ``facts`` in the files, whatever
    its storage, because of its config section. Keys of the default
    profile in ~/.aws/config [profile default] itself are refused instead
    (_default_section_hidden), as the refusal says to rename the
    section."""
    # The profile's one config section, the one the session reads, isn't
    # the one aws configure and aws configure import write to, such
    # as [profile default] for the default profile, [profile  ci] (two
    # spaces) or [profiles ci] for ci, or [profile "my dev"] for 'my dev'
    # (aws configure writes [profile 'my dev']). A store would then add
    # that section after it, with credential_daemon. The session reads
    # only the last, so mfa_serial and region would be lost, and every
    # later run would find two sections and keep the profile on files
    # (files_as_before), whatever its storage: a rotation would write new
    # plaintext keys nothing uses, and a move back would leave
    # credential_daemon. For example, with
    #   [profile default]
    #   region = us-west-2
    # and keys in ~/.aws/credentials [default], AWS_CREDENTIAL_STORAGE=
    # daemon aws configure writes the new keys to ~/.aws/credentials
    # [default], as before, rather than storing them. A pointer written to
    # the section as written wouldn't last either: aws configure's next
    # write for the profile adds its own section.
    return _other_section(facts) and not _default_section_hidden(facts)


def _other_section(facts):
    # The profile's one config section isn't the one aws configure writes
    # to (section_keeps_files).
    return facts.config_section not in (
        None,
        profile_to_section(facts.profile),
    )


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
    # [default] itself gets the write, so it isn't refused.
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


def _refuse_other_section(facts):
    return Refuse(
        KeysErrorCode.POINTER_SECTION_HIDDEN,
        (
            facts.profile,
            facts.files[CONFIG_FILE],
            facts.config_section,
            profile_to_section(facts.profile),
        ),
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


def _device(facts):
    device = facts.mfa_serial
    if not device or not isinstance(device, str):
        # An empty mfa_serial, or one with an indented block under it,
        # names no device to store.
        return None
    return device
