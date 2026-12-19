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
    NamedCredentialKind,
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
    CredentialLocation,
    StorageContext,
    StorageDecisionSource,
    StorageQuestionKind,
)


@dataclass(frozen=True)
class Upstream:
    """The command writes the keys to the files, as before."""


@dataclass(frozen=True)
class Store:
    """Store the typed pair under ``name``, set the profile to name it, then run the removals."""

    name: str
    device: str = None
    removals: deletion.Removals = field(default_factory=deletion.Removals)
    key_id: str = None
    replaces: bool = False


@dataclass(frozen=True)
class Replace:
    """Store the typed pair over the credential the profile names, then run the removals."""

    name: str
    device: str = None
    removals: deletion.Removals = field(default_factory=deletion.Removals)
    missing: bool = False
    users: tuple = ()


@dataclass(frozen=True)
class ToFiles:
    """Move the profile back to files and remove credential ``name`` if it's unused CLI keys."""

    name: str


@dataclass(frozen=True)
class KeepFiles:
    """The command writes the keys to the files, as before, and prints ``note``."""

    note: tuple


@dataclass(frozen=True)
class Refuse:
    """Refuse the command; nothing is written."""

    code: KeysErrorCode
    args: tuple = ()


def keys_context(facts, typed):
    """The ``StorageContext`` to decide storage with, or None when storage doesn't matter."""
    route = _route(facts, typed)
    return route.context if isinstance(route, _Decide) else None


def keys_action(facts, typed, choice):
    """What to do with ``typed``; ``choice`` is None if ``keys_context`` is."""
    route = _route(facts, typed)
    if not isinstance(route, _Decide):
        return route
    return route.then(choice)


@dataclass(frozen=True)
class _Decide:
    """The outcome depends on the profile's storage; ``then(choice)`` gives it."""

    context: StorageContext
    then: object


def _route(facts, typed):
    # The checks before the storage decision: an action, or _Decide.
    if typed.kind is TypedKind.NONE:
        # Nothing about keys to decide, so a bad credential_storage doesn't matter.
        return Upstream()
    daemon_setting = facts.daemon_setting
    if daemon_setting.error is not None:
        return Refuse(
            KeysErrorCode.BROKEN_DAEMON_SETTING,
            (daemon_setting.error.message,),
        )
    if files_as_before(facts):
        return Upstream()
    if daemon_setting.name is not None:
        return _daemon_setting(facts, typed)
    if typed.kind is TypedKind.PAIR:
        return _pair(facts)
    if typed.kind is TypedKind.TEMP:
        return _temporary(facts)
    return _one_key(facts, typed)


def files_as_before(facts):
    """Whether aws configure writes any keys for the profile to the files, whatever the storage says."""
    if facts.daemon_setting.name is None and facts.other_source is not None:
        return True
    if sso_keeps_daemon_setting(facts):
        return True
    # The session reads only the last of two sections for a profile.
    return facts.config_headers > 1


def sso_keeps_daemon_setting(facts):
    """Whether keys for this SSO profile go to the files, leaving ``credential_daemon`` alone."""
    return (
        facts.signs_in_with_sso
        and facts.daemon_setting.name != facts.keys_name
    )


def _pair(facts):
    if section_keeps_files(facts):
        return Upstream()
    removals = deletion.plan(facts)
    device = _device(facts)
    hidden = _default_section_hidden(facts)
    # Not asked when a yes would be refused (_default_section_hidden).
    context = StorageContext(
        kind=StorageQuestionKind.STATIC_KEYS,
        may_ask=not hidden,
        mfa_device=device,
        replaces_file_keys=deletion.removed_section(facts, removals),
        source_users=facts.source_users,
    )

    def then(choice):
        if choice.storage is not CredentialLocation.DAEMON:
            return Upstream()
        if hidden:
            return _refuse_hidden(facts)
        return _store(facts, device, removals)

    return _Decide(context, then)


def _temporary(facts):
    # The daemon doesn't take temporary keys: they go to the files.
    def then(choice):
        if choice.storage is not CredentialLocation.DAEMON:
            return Upstream()
        return KeepFiles(
            (KeysNote.TEMPORARY_IN_FILES, (facts.files[CREDENTIALS_FILE],))
        )

    return _Decide(StorageContext(kind=StorageQuestionKind.STATIC_KEYS), then)


def _one_key(facts, typed):
    device = _device(facts)
    # The device is only shown, not asked about.
    context = StorageContext(
        kind=StorageQuestionKind.STATIC_KEYS, mfa_device=device
    )

    def then(choice):
        if choice.storage is not CredentialLocation.DAEMON:
            return Upstream()
        if _default_section_hidden(facts):
            return _refuse_hidden(facts)
        if section_keeps_files(facts):
            # Files, as for a pair.
            return Upstream()
        key_id = _current_key_id(facts, typed)
        if key_id is None:
            # One key alone can't be stored, and mustn't go to the files.
            return Refuse(KeysErrorCode.BOTH_KEYS, (facts.profile,))
        # A new secret alone pairs with the key ID in use now.
        return _store(
            facts,
            device,
            deletion.plan(facts),
            key_id=key_id,
        )

    return _Decide(context, then)


def _store(facts, device, removals, key_id=None):
    name = facts.keys_name
    row = facts.name_row
    users = facts.name_users
    if users:
        # Another profile names it: a store would switch it to these keys.
        return Refuse(
            KeysErrorCode.NAME_IN_USE,
            (name, users, device, row is not None),
        )
    if row is None:
        return Store(name, device, removals, key_id)
    if is_cli_keys_row(row):
        # CLI keys no profile names any more are replaced.
        return Store(name, device, removals, key_id, replaces=True)
    # Anything else is never replaced.
    return Refuse(KeysErrorCode.NAME_IN_USE, (name, (), device, True))


def _daemon_setting(facts, typed):
    # Nothing is asked: storage is daemon for a profile with credential_daemon.
    device = _device(facts)
    name = facts.daemon_setting.name

    def then(choice):
        if choice.storage is not CredentialLocation.DAEMON:
            if typed.files_complete and typed.key_id and typed.secret:
                # No call to the daemon, so an uninstalled one doesn't block the move.
                return ToFiles(name)
            # The files would get no usable pair: both keys are needed.
            return Refuse(KeysErrorCode.MOVE_BOTH_KEYS, (facts.profile,))
        if _other_section(facts):
            # A second section would hide the daemon setting: refuse first.
            return section_refusal(facts)
        kind = facts.named_credential_kind
        if kind is NamedCredentialKind.SIGN_IN:
            # Keys never replace a sign-in.
            return Refuse(
                KeysErrorCode.DAEMON_SETTING_NOT_KEYS, (facts.profile, name)
            )
        if kind is NamedCredentialKind.OTHER_KEYS:
            # Only the CLI's own keys are replaced.
            return Refuse(
                KeysErrorCode.DAEMON_SETTING_OTHER_KEYS, (facts.profile, name)
            )
        if typed.kind is TypedKind.TEMP:
            # The daemon doesn't take temporary keys, and credential_daemon shadows the files.
            return Refuse(
                KeysErrorCode.TEMP_TO_DAEMON,
                (facts.profile, name, _storage_set_in(facts, choice)),
            )
        if typed.kind is not TypedKind.PAIR:
            # The stored key ID or secret to pair it with is unknown.
            return Refuse(KeysErrorCode.BOTH_KEYS, (facts.profile,))
        if kind is NamedCredentialKind.MISSING:
            # The keys left in the files aren't used, so they stay, with a note.
            return Replace(
                name,
                device,
                deletion.plan_replace_missing(facts),
                missing=True,
                users=facts.named_credential_users,
            )
        # Other profiles that name it share it on purpose, and get the new keys.
        return Replace(name, device, users=facts.named_credential_users)

    return _Decide(
        StorageContext(
            kind=StorageQuestionKind.STATIC_KEYS, mfa_device=device
        ),
        then,
    )


def _storage_set_in(facts, choice):
    # Where the setting that keeps the profile on the daemon is; None is aws configure set's.
    if choice.source is StorageDecisionSource.ENV:
        return STORAGE_ENV
    if CREDENTIAL_STORAGE in (facts.credentials or {}):
        return keys_where(facts.files[CREDENTIALS_FILE], facts.profile)
    return None


def section_keeps_files(facts):
    """Whether the profile's config section makes its keys stay in the files."""
    # A store would add a second section, which the session reads instead.
    return _other_section(facts) and not _default_section_hidden(facts)


def _other_section(facts):
    return facts.config_section not in (
        None,
        profile_to_section(facts.profile),
    )


def _default_section_hidden(facts):
    # The default profile with its keys only in [profile default]: a store
    # would add a [default] that hides it.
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


def section_refusal(facts):
    """The refusal for a profile whose one config section isn't the one
    aws configure writes to: it names that section and the one to rename
    it to."""
    return Refuse(
        KeysErrorCode.DAEMON_SETTING_SECTION_HIDDEN,
        (
            facts.profile,
            facts.files[CONFIG_FILE],
            facts.config_section,
            profile_to_section(facts.profile),
        ),
    )


def _current_key_id(facts, typed):
    # The key ID for a lone typed secret: the used pair's, if it's long-term.
    if typed.key_id is not None or typed.secret is None:
        return None
    pair = facts.used_pair
    if pair is None or from_files(pair).temporary:
        return None
    return pair.values[ACCESS_KEY_ID_KEY]


def _device(facts):
    device = facts.mfa_serial
    if not device or not isinstance(device, str):
        return None
    return device
