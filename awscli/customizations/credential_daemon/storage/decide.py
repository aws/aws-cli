# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Decides where a profile's credentials go, without asking."""

from dataclasses import dataclass, field, replace

from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
    UNSET,
    ConfigSection,
    CredentialLocation,
    StorageContext,
    StorageDecisionSource,
    StorageQuestionKind,
    StorageRefusal,
    StorageRefusalCode,
    StorageSetting,
    parse_setting,
)


@dataclass(frozen=True)
class StorageTarget:
    """What a storage decision reads, as ``profiles.read_target`` read it."""

    # The profile, with 'default' for none.
    profile: str
    # Where credential_storage is read and saved.
    answer_section: ConfigSection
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
    # For an SSO sign-in, the SSO group (values.SSOGroup); else None.
    group: object = None
    # The profiles in that group (values.SSOSessionProfiles).
    session_profiles: object = None
    # (profile, view.BrokenCredentialDaemonSetting) when tools refuse
    # the signing profile's credential_daemon; else None.
    broken_signer: object = None
    # credential_storage in the signing profile, which an SSO sign-in
    # ignores; else None.
    ignored_profile_raw: object = None
    # Registration scopes beyond sso:account:access, in order.
    extra_scopes: tuple = ()
    # For an SSO sign-in, the session's start URL, region and registration
    # scopes as written in its config; else None.
    sso_start_url: object = None
    sso_region: object = None
    registration_scopes: object = None


@dataclass(frozen=True)
class StorageDecision:
    """Where ``target``'s credentials go, or why the command is refused,
    with both storage settings as ``decide`` parsed them."""

    target: StorageTarget
    context: StorageContext
    storage: object = None
    source: object = None
    refusal: object = None
    # Parsed from target, so equal targets give equal values.
    env: StorageSetting = field(default=UNSET, compare=False)
    saved: StorageSetting = field(default=UNSET, compare=False)


def decide(target, context=StorageContext()):
    """The ``StorageDecision`` for ``target``; the first match wins."""
    env_setting, saved_setting = _settings(target)
    decision = _decide(target, context, env_setting, saved_setting)
    return replace(decision, env=env_setting, saved=saved_setting)


def _settings(target):
    return (
        parse_setting(target.env_raw, CREDENTIAL_STORAGE_ENV_VAR),
        parse_setting(
            target.saved_raw, f'{CREDENTIAL_STORAGE} in {target.where}'
        ),
    )


def _decide(target, context, env_setting, saved_setting):
    # The variable is checked first for every profile, so a typo is
    # reported even where it couldn't apply.
    if env_setting.refusal is not None:
        return _refused(target, context, env_setting.refusal)
    env = env_setting.storage
    saved = None
    if target.env_raw is None:
        # A set variable wins, so the setting is used only without one.
        saved = saved_setting.refusal or saved_setting.storage
    if context.kind is StorageQuestionKind.SSO and target.extra_scopes:
        # Other tools read the token of such a session from the files.
        return StorageDecision(
            target,
            context,
            CredentialLocation.FILE,
            StorageDecisionSource.SCOPES,
        )
    if (
        context.kind is StorageQuestionKind.SSO
        and target.session_profiles is not None
        and target.session_profiles.token_readers
    ):
        # A profile reads this session's token from the files, so it stays
        # on files whichever profile signs in.
        return StorageDecision(
            target,
            context,
            CredentialLocation.FILE,
            StorageDecisionSource.TOKEN_READER,
        )
    if target.sso_without_role_key is not None:
        # Tools skip credential_daemon for this profile, so daemon is
        # refused and files used. An SSO sign-in's answer is the group's.
        own_saved = (
            saved if context.kind is not StorageQuestionKind.SSO else None
        )
        if isinstance(own_saved, StorageRefusal):
            return _refused(target, context, own_saved)
        if CredentialLocation.DAEMON in (env, own_saved):
            # The refusal names what said daemon, so its way out fits.
            source = (
                StorageDecisionSource.ENV
                if env is CredentialLocation.DAEMON
                else StorageDecisionSource.SAVED
            )
            return _refused(
                target,
                context,
                StorageRefusal(
                    StorageRefusalCode.SSO_WITHOUT_ROLE_DAEMON,
                    (target.profile, target.sso_without_role_key, source),
                ),
            )
        if env is CredentialLocation.FILE:
            return StorageDecision(
                target,
                context,
                CredentialLocation.FILE,
                StorageDecisionSource.ENV,
            )
        return StorageDecision(
            target,
            context,
            CredentialLocation.FILE,
            StorageDecisionSource.SSO_WITHOUT_ROLE,
        )
    if env is not None:
        return StorageDecision(target, context, env, StorageDecisionSource.ENV)
    if isinstance(saved, StorageRefusal):
        return _refused(target, context, saved)
    if saved is not None:
        return StorageDecision(
            target, context, saved, StorageDecisionSource.SAVED
        )
    if (
        context.kind is StorageQuestionKind.SSO
        and target.session_profiles is not None
        and not target.session_profiles.eligible
        and not target.session_profiles.adds_profile
    ):
        # Nothing could read the daemon credential, so don't ask. Not for
        # aws configure sso, whose new profile will.
        return StorageDecision(
            target,
            context,
            CredentialLocation.FILE,
            StorageDecisionSource.NO_SESSION_PROFILES,
        )
    # A group already read from the daemon keeps signing in there.
    if (
        context.kind is StorageQuestionKind.SSO
        and target.session_profiles is not None
        and target.session_profiles.in_daemon
    ):
        return StorageDecision(
            target,
            context,
            CredentialLocation.DAEMON,
            StorageDecisionSource.PROFILE,
        )
    # credential_daemon wins over the profile's other settings, so files
    # would never be used. Not for an SSO sign-in: the answer is the group's.
    if target.own_key and context.kind is not StorageQuestionKind.SSO:
        return StorageDecision(
            target,
            context,
            CredentialLocation.DAEMON,
            StorageDecisionSource.PROFILE,
        )
    return StorageDecision(target, context)


def files_without_setting(target):
    """Files for ``target``, for a command that ignores the setting."""
    env_setting, saved_setting = _settings(target)
    return StorageDecision(
        target,
        StorageContext(),
        CredentialLocation.FILE,
        StorageDecisionSource.DEFAULT,
        env=env_setting,
        saved=saved_setting,
    )


def _refused(target, context, refusal):
    return StorageDecision(target, context, refusal=refusal)
