# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where a profile's credentials go, without asking: one pure function,
``decide``, over the facts ``profiles.read_target`` read. Nothing here
reads files or the environment, or raises."""

from dataclasses import dataclass, replace

from awscli.customizations.credential_daemon.storage.values import (
    CREDENTIAL_STORAGE,
    CREDENTIAL_STORAGE_ENV_VAR,
    UNSET,
    Kind,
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
    """What a storage decision reads, as ``profiles.read_target`` read it.
    Values are as read: nothing here is parsed yet."""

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
    # For an SSO sign-in, the SSO group the profile signs in with
    # (values.SSOGroup); else None.
    group: object = None
    # The profiles in that group (values.SSOPeers), or None.
    peers: object = None
    # For an SSO sign-in whose answer is the group's, credential_storage
    # in the signing profile itself, which the sign-in ignores; else None.
    ignored_profile_raw: object = None
    # For an SSO sign-in, the registration scopes the group asks for beyond
    # sso:account:access, in order; else ().
    extra_scopes: tuple = ()
    # For an SSO sign-in, the session's sso_start_url, sso_region and
    # sso_registration_scopes (split as upstream splits them; None when the
    # key isn't there), as written in its config. They name the client
    # registration a file sign-in cached. Else None.
    sso_start_url: object = None
    sso_region: object = None
    registration_scopes: object = None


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


def decide(target, mode=Mode()):
    """The ``Decision`` for ``target``. First match wins:

    - an invalid ``AWS_CREDENTIAL_STORAGE`` is refused;
    - for an SSO sign-in of a group with extra registration scopes:
      files, whatever the setting says;
    - for an SSO sign-in of a group a profile reads the SSO access token
      of, the profile signing in included: files, whatever the setting
      says;
    - an SSO profile with no account and no role uses files: the variable
      or ``credential_storage`` (not read for an SSO sign-in) can say
      file, ``daemon`` in either is refused, and so is an invalid
      ``credential_storage``;
    - a valid ``AWS_CREDENTIAL_STORAGE``;
    - ``credential_storage`` in the profile (an invalid one is refused);
    - for an SSO sign-in, a group with no profile that could read its
      credential from the credential daemon: files, not asked;
    - for an SSO sign-in, a profile in the group already in the
      credential daemon: the credential daemon;
    - ``credential_daemon`` in the profile: the credential daemon, except
      for an SSO sign-in;
    - else undecided, for the storage question.
    """
    env_setting = parse_setting(target.env_raw, CREDENTIAL_STORAGE_ENV_VAR)
    saved_setting = parse_setting(
        target.saved_raw, f'{CREDENTIAL_STORAGE} in {target.where}'
    )
    decision = _decide(target, mode, env_setting, saved_setting)
    return replace(decision, env=env_setting, saved=saved_setting)


def _decide(target, mode, env_setting, saved_setting):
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
        # of daemon isn't read as files. An SSO sign-in of a profile with
        # no account and no role doesn't read it (below).
        saved = saved_setting.refusal or saved_setting.storage
    if mode.kind is Kind.SSO and target.extra_scopes:
        # A session with sso_registration_scopes beyond sso:account:access
        # signs in with files, exit 0, even when the variable or its saved
        # answer says daemon. For example, [sso-session acme] with
        # sso_registration_scopes = sso:account:access,codewhisperer:
        # completions. Those scopes exist so another tool reads the access
        # token from ~/.aws/sso/cache, and the credential daemon never hands
        # it out. An invalid saved value isn't read either.
        return Decision(
            target, mode, Storage.FILE, Source.SCOPES, forced_by=Source.SCOPES
        )
    if (
        mode.kind is Kind.SSO
        and target.peers is not None
        and target.peers.token_readers
    ):
        # A session that a profile reads the access token of signs in with
        # files, exit 0, whatever the variable or its saved answer says.
        # For example, [profile ci] with only sso_session = acme, such as a
        # CodeCatalyst profile, reads acme's token from ~/.aws/sso/cache.
        # The credential daemon never hands that token out, and moving acme
        # into it would delete the file ci reads, so the next file sign-in
        # through ci would only write it back. This use isn't supported with
        # the credential daemon: acme stays on files, as a session with
        # extra scopes does.
        #
        # Checked before the rule for a profile with no account and no
        # role below, so it holds whichever profile signs in, ci included:
        # aws sso login --profile ci on acme with credential_storage =
        # daemon changes it to file and moves out the profiles that point
        # at sso.acme, as a sign-in through dev does. Else they'd keep
        # reading sso.acme, which nobody signs in any more while ci keeps
        # signing in with files.
        return Decision(
            target,
            mode,
            Storage.FILE,
            Source.TOKEN_READER,
            forced_by=Source.TOKEN_READER,
        )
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
        #
        # Not credential_storage for an SSO sign-in: there it is the
        # answer of the profile's whole SSO group, such as daemon in
        # [sso-session acme] for its profiles with a role, not this
        # profile's. aws sso login --profile ci is decided above anyway,
        # since ci reads its session's token.
        own_saved = saved if mode.kind is not Kind.SSO else None
        if isinstance(own_saved, Refusal):
            return _refused(target, mode, own_saved)
        if Storage.DAEMON in (env, own_saved):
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
    if isinstance(saved, Refusal):
        return _refused(target, mode, saved)
    if saved is not None:
        return Decision(target, mode, saved, Source.SAVED)
    if (
        mode.kind is Kind.SSO
        and target.peers is not None
        and not target.peers.eligible
        and not target.peers.adds_profile
    ):
        # With no answer, a group where no profile could read the group's
        # credential from the credential daemon signs in with files, and
        # isn't asked: a credential there would have no reader. For
        # example, [sso-session acme] whose only profile, admin, has
        # role_arn. A saved or variable answer wins above: a profile added
        # later is pointed at its next sign-in.
        #
        # Not for aws configure sso, which asks before the profile it adds
        # has a name, account or role: that profile reads the credential
        # once it's written, so a new session is asked.
        return Decision(target, mode, Storage.FILE, Source.NO_PEERS)
    # With no answer, an SSO group whose profiles already read its
    # credential from the credential daemon signs in there, without
    # asking:
    #   [profile dev]
    #   sso_session = acme
    #   credential_daemon = sso.acme
    # aws sso login --profile prod, on the same session, signs sso.acme in
    # again. A sign-in with files would leave dev reading a credential
    # nobody signs in any more.
    if (
        mode.kind is Kind.SSO
        and target.peers is not None
        and target.peers.in_daemon
    ):
        return Decision(target, mode, Storage.DAEMON, Source.PROFILE)
    # With nothing set, a profile that already names a credential stores
    # new credentials in the credential daemon without asking:
    #   [profile dev]
    #   credential_daemon = login.dev
    # aws login --profile dev signs in to the daemon, with no question.
    # credential_daemon wins over the profile's other settings, so new
    # credentials written to files would never be used.
    #
    # Not for an SSO sign-in: the answer is the session's, and a profile
    # that names a credential of its own, such as login.dev, is pointed at
    # the session's credential once the session says daemon. So it doesn't
    # skip the session's question.
    if target.own_key and mode.kind is not Kind.SSO:
        return Decision(target, mode, Storage.DAEMON, Source.PROFILE)
    return Decision(target, mode)


def files_without_setting(target):
    """Files for ``target``, decided without reading anything it holds:
    for a command that always keeps credentials in files, whatever the
    setting says (``aws signup``)."""
    return Decision(target, Mode(), Storage.FILE, Source.DEFAULT)


def _refused(target, mode, refusal):
    return Decision(target, mode, refusal=refusal)
