# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a command does with the access keys a run typed."""

from dataclasses import dataclass

from awscli.customizations.configure import profile_to_section
from awscli.customizations.credential_daemon.keys import profile_keys
from awscli.customizations.credential_daemon.keys.typed import TypedKind
from awscli.customizations.credential_daemon.names import (
    KEYS_TAG,
    tagged_credential_name,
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
    MFA ``device`` (None for none), and point the profile at it."""

    name: str
    device: str = None


def keys_mode(facts, typed):
    """The storage ``Mode`` to decide for ``typed`` (``typed.Typed``) for
    the profile whose files say ``facts`` (``profile_keys.KeyFacts``), or
    None when the outcome doesn't depend on the profile's storage."""
    route = _route(facts, typed)
    return route.mode if isinstance(route, _Decide) else None


def keys_action(facts, typed, choice):
    """What to do with ``typed`` (``typed.Typed``) for the profile whose
    files say ``facts`` (``profile_keys.KeyFacts``): ``Upstream`` or
    ``Store``.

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
        # Such as only a new region: nothing about keys to decide.
        return Upstream()
    if typed.kind is not TypedKind.PAIR:
        # A lone key, or temporary keys: files, as before.
        return Upstream()
    action = typed_keys_action(facts)
    if isinstance(action, KeepFiles):
        # For example, keys typed for a profile with
        #   credential_daemon = keys.dev
        # go to ~/.aws/credentials as before, and aren't used while
        # credential_daemon is set.
        return Upstream()
    mode = Mode(
        kind=Kind.STATIC_KEYS, may_ask=True, mfa_device=action.mfa_device
    )

    def then(choice):
        if choice.storage is not Storage.DAEMON:
            return Upstream()
        return Store(
            tagged_credential_name(KEYS_TAG, facts.profile),
            action.mfa_device,
        )

    return _Decide(mode, then)


@dataclass(frozen=True)
class StoreNew:
    """The profile is new: the typed keys may go to the credential daemon,
    with ``mfa_device`` (None for none), as the storage question or
    ``AWS_CREDENTIAL_STORAGE`` decides."""

    mfa_device: str = None


@dataclass(frozen=True)
class KeepFiles:
    """The profile isn't new: the typed keys go to ~/.aws/credentials, as
    before."""


def typed_keys_action(facts):
    """What aws configure does with long-term keys typed for the profile
    whose files say ``facts`` (``profile_keys.KeyFacts``): ``StoreNew`` or
    ``KeepFiles``.

    The CLI never writes or removes mfa_serial here: it's the customer's,
    read once when the keys are stored.
    """
    if not facts.in_session:
        # In neither file: a new profile, with no device.
        return StoreNew()
    if facts.credentials is not None:
        # Anything in ~/.aws/credentials, mfa_serial included, means the
        # profile isn't new. For example, keys typed for [ci] there are
        # replaced in that file as before.
        return KeepFiles()
    if facts.config_headers > 1:
        # Two sections for one profile, such as [default] with region and
        # [profile default] with mfa_serial: the session reads only the
        # last, while aws configure writes to the first, so the stored
        # keys would have a pointer nothing reads. Files, as before.
        return KeepFiles()
    if facts.config_section not in (None, profile_to_section(facts.profile)):
        # One section the session reads as the profile, but not the one
        # aws configure writes to, such as [profile default] for the
        # default profile, [profile  ci] (two spaces) or [profiles ci] for
        # ci, or [profile "my dev"] for 'my dev' (aws configure writes
        # [profile 'my dev']). A store would add that section after it
        # with credential_daemon, and the session, reading only the last,
        # would lose mfa_serial. Files, as before.
        return KeepFiles()
    config = facts.config or {}
    device = facts.mfa_serial
    if not device or not isinstance(device, str):
        # Settings with no device, such as a [profile ci] with only
        # region = us-west-2, or none at all, keep today's behavior: the
        # profile exists, so its keys go to files. An empty mfa_serial,
        # or one with an indented block under it, names no device to
        # store, so it's the same.
        return KeepFiles()
    others = set(config) - {profile_keys.MFA_SERIAL_KEY}
    if not others <= profile_keys.NON_CREDENTIAL_KEYS:
        # A setting that gets credentials some other way, or one the CLI
        # doesn't know, means the profile isn't new. For example,
        #   [profile ci]
        #   mfa_serial = arn:aws:iam::111122223333:mfa/ci
        #   role_arn = arn:aws:iam::111122223333:role/admin
        # is a role profile, and keys typed for it go to files as before.
        return KeepFiles()
    # A profile set up for its keys with only mfa_serial (and settings
    # such as region) is new: its keys may be stored with that device.
    # For example, after
    #   aws configure set mfa_serial arn:aws:iam::111122223333:mfa/ci \
    #       --profile ci
    # aws configure --profile ci asks the storage question, and a yes
    # stores the keys with that device. mfa_serial has to come first:
    # the credential daemon fixes a device when it stores the keys.
    return StoreNew(mfa_device=device)
