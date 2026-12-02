# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where a profile's credentials go, without asking: one pure function,
``decide``, over the facts ``profiles.read_target`` read. Nothing here
reads files or the environment, or raises."""

from dataclasses import dataclass

from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
    Mode,
    Refusal,
    RefusalCode,
    Section,
    Source,
    Storage,
    parse_storage,
)


@dataclass(frozen=True)
class StorageTarget:
    """What a storage decision reads, as ``profiles.read_target`` read it.
    Values are as read: nothing here is parsed yet."""

    # The profile, with 'default' for none.
    profile: str
    # Where credential_storage is read and saved: the profile.
    answer_section: Section
    # AWS_CREDENTIAL_STORAGE, or None when it's unset or blank.
    env_raw: object
    # credential_storage in answer_section, or None when it isn't there.
    saved_raw: object
    # answer_section as error messages name it: 'profile "dev"'.
    where: str
    # Whether the profile has credential_daemon.
    own_key: bool
    # 'sso_session' or 'sso_start_url' for an SSO profile with no account
    # and no role, the key the reason names; else None.
    sso_without_role_key: object = None


@dataclass(frozen=True)
class Decision:
    """Where ``target``'s credentials go (``storage``, ``source``), None
    for both when nothing decides yet, or why the command is refused
    (``refusal``; ``messages.raise_if_refused`` raises it)."""

    target: StorageTarget
    mode: Mode
    storage: object = None
    source: object = None
    refusal: object = None


def decide(target, mode=Mode()):
    """The ``Decision`` for ``target``. First match wins:

    - an invalid ``AWS_CREDENTIAL_STORAGE`` is refused;
    - without the variable, an invalid ``credential_storage`` in the
      profile is refused;
    - an SSO profile with no account and no role uses files: the variable
      or ``credential_storage`` can say file, and ``daemon`` in either is
      refused;
    - a valid ``AWS_CREDENTIAL_STORAGE``;
    - ``credential_storage`` in the profile;
    - ``credential_daemon`` in the profile: the credential daemon;
    - else undecided, for the storage question.
    """
    # The variable is checked first for every profile, so a typo in it is
    # reported even where it couldn't apply. For example, with
    # AWS_CREDENTIAL_STORAGE=deamon, aws login --profile ci is refused for
    # the typo, even when ci is an SSO profile with only sso_session = acme,
    # which uses files whatever the variable says.
    env = saved = None
    if target.env_raw is not None:
        env = parse_storage(target.env_raw, CREDENTIAL_STORAGE_ENV_VAR)
        if isinstance(env, Refusal):
            return _refused(target, mode, env)
    elif target.saved_raw is not None:
        # A set variable wins, so the setting is read only without one. An
        # invalid one is refused on every profile, so a typo of daemon
        # isn't read as files.
        saved = parse_storage(
            target.saved_raw, f'{CREDENTIAL_STORAGE} in {target.where}'
        )
        if isinstance(saved, Refusal):
            return _refused(target, mode, saved)
    if target.sso_without_role_key is not None:
        # An SSO profile with no account and no role, such as [profile ci]
        # with only sso_session = acme, keeps its own credentials in files.
        # Tools skip credential_daemon for it and use the keys in the
        # files, so keys stored in the daemon would never be used. So:
        # files, never a question, and daemon is refused wherever it's
        # set. For example, with credential_storage = daemon in
        # [profile ci], aws login --profile ci is refused as with
        # AWS_CREDENTIAL_STORAGE=daemon, rather than quietly signing in
        # with files while the profile says daemon. A set variable wins,
        # as for every profile, so the refusal's way out,
        # AWS_CREDENTIAL_STORAGE=file, works for the setting too.
        if Storage.DAEMON in (env, saved):
            # The refusal names what said daemon, so its way out fits:
            # Source.SAVED for credential_storage = daemon in [profile ci],
            # Source.ENV for AWS_CREDENTIAL_STORAGE=daemon.
            source = Source.ENV if env is Storage.DAEMON else Source.SAVED
            return _refused(
                target,
                mode,
                Refusal(
                    RefusalCode.SSO_WITHOUT_ROLE_DAEMON,
                    (target.profile, target.sso_without_role_key, source),
                ),
            )
        if env is Storage.FILE:
            return Decision(target, mode, Storage.FILE, Source.ENV)
        return Decision(target, mode, Storage.FILE, Source.SSO_WITHOUT_ROLE)
    if env is not None:
        return Decision(target, mode, env, Source.ENV)
    if saved is not None:
        return Decision(target, mode, saved, Source.SAVED)
    # With nothing set, a profile that already names a credential stores
    # new credentials in the credential daemon without asking:
    #   [profile dev]
    #   credential_daemon = login.dev
    # aws login --profile dev signs in to the daemon, with no question.
    # credential_daemon wins over the profile's other settings, so new
    # credentials written to files would never be used.
    if target.own_key:
        return Decision(target, mode, Storage.DAEMON, Source.PROFILE)
    return Decision(target, mode)


def files_without_setting(target):
    """Files for ``target``, decided without reading anything it holds:
    for a command that always keeps credentials in files, whatever the
    setting says (``aws signup``)."""
    return Decision(target, Mode(), Storage.FILE, Source.DEFAULT)


def _refused(target, mode, refusal):
    return Decision(target, mode, refusal=refusal)
