# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where a profile's credentials go, without asking: ``decide``, a pure
function over the facts a reader such as ``profiles.read_target`` read
and a command kind's own rules."""

from dataclasses import dataclass, replace

from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
    UNSET,
    Mode,
    Refusal,
    RefusalCode,
    Section,
    Source,
    Storage,
    StorageSetting,
    parse_setting,
)


@dataclass(frozen=True)
class StorageTarget:
    """What a storage decision reads, as ``profiles.read_target`` read it,
    or a command kind's own reader. Values are as read: nothing here is
    parsed yet."""

    # The profile, with 'default' for none.
    profile: str
    # Where credential_storage is read and saved: the profile, or for an
    # SSO sign-in the section its group keeps the answer in.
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
    # For an SSO sign-in, its group's facts (sso.facts.SSOFacts); else
    # None.
    sso: object = None


@dataclass(frozen=True)
class Decision:
    """Where ``target``'s credentials go (``storage``, ``source``), None
    for both when nothing decides yet, or why the command is refused
    (``refusal``; ``messages.raise_if_refused`` raises it).

    ``env`` and ``saved`` are AWS_CREDENTIAL_STORAGE and the saved
    credential_storage, each parsed once here (``StorageSetting``), so no
    caller reads or parses them again. Both are kept whichever one
    decided. ``forced_by`` is the ``Source`` of a rule that chose files
    whatever either one says, such as ``Source.SCOPES``, else None.
    """

    target: StorageTarget
    mode: Mode
    storage: object = None
    source: object = None
    refusal: object = None
    env: StorageSetting = UNSET
    saved: StorageSetting = UNSET
    forced_by: object = None


@dataclass(frozen=True)
class Rules:
    """A command kind's own storage rules, which ``decide`` checks around
    the ones every command has, such as an SSO sign-in's (``sso.rules``).

    Each rule is called as ``rule(target, mode, env, saved)``, with the
    parsed variable (a ``Storage`` or None) and the saved setting (a
    ``Storage``, a ``Refusal`` for an invalid one, or None; None too when
    the variable is set), and returns a ``Decision``, or None to go on.
    ``first`` rules come right after an invalid variable is refused;
    ``after_saved`` ones when neither the variable nor the saved setting
    answers. The first ``Decision`` wins.
    """

    first: tuple = ()
    after_saved: tuple = ()


NO_RULES = Rules()


def decide(target, mode=Mode(), rules=NO_RULES):
    """The ``Decision`` for ``target``, with a command kind's ``rules``.
    First match wins:

    - an invalid ``AWS_CREDENTIAL_STORAGE`` is refused;
    - ``rules.first``;
    - an SSO profile with no account and no role uses files: the variable
      or ``credential_storage`` can say file, ``daemon`` in either is
      refused, and so is an invalid ``credential_storage``
      (``without_role_decision``);
    - a valid ``AWS_CREDENTIAL_STORAGE``;
    - ``credential_storage`` in the profile (an invalid one is refused);
    - ``rules.after_saved``;
    - ``credential_daemon`` in the profile: the credential daemon;
    - else undecided, for the storage question.
    """
    env_setting = parse_setting(target.env_raw, CREDENTIAL_STORAGE_ENV_VAR)
    saved_setting = parse_setting(
        target.saved_raw, f'{CREDENTIAL_STORAGE} in {target.where}'
    )
    decision = _decide(target, mode, rules, env_setting, saved_setting)
    return replace(decision, env=env_setting, saved=saved_setting)


def _decide(target, mode, rules, env_setting, saved_setting):
    # The variable is checked first for every profile, so a typo in it is
    # reported even where it couldn't apply. For example, with
    # AWS_CREDENTIAL_STORAGE=deamon, aws login --profile ci is refused for
    # the typo, even when ci is an SSO profile with only sso_session = acme,
    # which uses files whatever the variable says.
    if env_setting.refusal is not None:
        return _refused(target, mode, env_setting.refusal)
    env = env_setting.storage
    saved = None
    if env_setting.raw is None:
        # A set variable wins, so the setting is read only without one. An
        # invalid one is refused wherever the decision reads it, so a typo
        # of daemon isn't read as files.
        saved = saved_setting.refusal or saved_setting.storage
    decision = _first_rule(rules.first, target, mode, env, saved)
    if decision is not None:
        return decision
    if target.sso_without_role_key is not None:
        return without_role_decision(target, mode, env, saved)
    if env is not None:
        return Decision(target, mode, env, Source.ENV)
    if isinstance(saved, Refusal):
        return _refused(target, mode, saved)
    if saved is not None:
        return Decision(target, mode, saved, Source.SAVED)
    decision = _first_rule(rules.after_saved, target, mode, env, saved)
    if decision is not None:
        return decision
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


def _first_rule(rules, target, mode, env, saved):
    for rule in rules:
        decision = rule(target, mode, env, saved)
        if decision is not None:
            return decision
    return None


def without_role_decision(target, mode, env, saved):
    """The ``Decision`` for ``target``, an SSO profile with no account and
    no role (``target.sso_without_role_key``), from the parsed variable
    ``env`` and saved setting ``saved``. None for ``saved`` leaves the
    setting out."""
    # An SSO profile with no account and no role, such as [profile ci]
    # with only sso_session = acme, keeps its own credentials in files.
    # Tools skip credential_daemon for it and use the keys in the files,
    # so keys stored in the daemon would never be used. So: files, never a
    # question, and daemon is refused wherever it's set. For example, with
    # credential_storage = daemon in [profile ci], aws login --profile ci
    # is refused as with AWS_CREDENTIAL_STORAGE=daemon, rather than
    # quietly signing in with files while the profile says daemon. A set
    # variable wins, as for every profile, so the refusal's way out,
    # AWS_CREDENTIAL_STORAGE=file, works for the setting too.
    if isinstance(saved, Refusal):
        return _refused(target, mode, saved)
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


def files_without_setting(target):
    """Files for ``target``, decided without reading anything it holds:
    for a command that always keeps credentials in files, whatever the
    setting says (``aws signup``)."""
    return Decision(target, Mode(), Storage.FILE, Source.DEFAULT)


def _refused(target, mode, refusal):
    return Decision(target, mode, refusal=refusal)
