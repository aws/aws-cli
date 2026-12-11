# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""An SSO sign-in's own storage rules (``SSO_RULES``), which
``decide.decide`` checks around the ones every command has."""

from awscli.customizations.credential_daemon.storage.decide import (
    Decision,
    Rules,
    without_role_decision,
)
from awscli.customizations.credential_daemon.storage.values import (
    Source,
    Storage,
)


def _extra_scopes(target, mode, env, saved):
    # A session with sso_registration_scopes beyond sso:account:access
    # signs in with files, exit 0, even when the variable or its saved
    # answer says daemon. For example, [sso-session acme] with
    # sso_registration_scopes = sso:account:access,codewhisperer:
    # completions. Those scopes exist so another tool reads the access
    # token from ~/.aws/sso/cache, and the credential daemon never hands
    # it out. An invalid saved value isn't read either.
    if target.sso is None or not target.sso.extra_scopes:
        return None
    return Decision(
        target, mode, Storage.FILE, Source.SCOPES, forced_by=Source.SCOPES
    )


def _token_reader(target, mode, env, saved):
    # A session that a profile reads the access token of signs in with
    # files, exit 0, whatever the variable or its saved answer says. For
    # example, [profile ci] with only sso_session = acme, such as a
    # CodeCatalyst profile, reads acme's token from ~/.aws/sso/cache. The
    # credential daemon never hands that token out, and moving acme into
    # it would delete the file ci reads, so the next file sign-in through
    # ci would only write it back. This use isn't supported with the
    # credential daemon: acme stays on files, as a session with extra
    # scopes does.
    #
    # Checked before the rule for a profile with no account and no role
    # below, so it holds whichever profile signs in, ci included: aws sso
    # login --profile ci on acme with credential_storage = daemon changes
    # it to file and moves out the profiles that point at sso.acme, as a
    # sign-in through dev does. Else they'd keep reading sso.acme, which
    # nobody signs in any more while ci keeps signing in with files.
    if target.sso is None or not target.sso.peers.token_readers:
        return None
    return Decision(
        target,
        mode,
        Storage.FILE,
        Source.TOKEN_READER,
        forced_by=Source.TOKEN_READER,
    )


def _without_role(target, mode, env, saved):
    # An SSO profile with no account and no role uses files, as for every
    # command (decide.without_role_decision), but not by its
    # credential_storage: for an SSO sign-in that is the answer of the
    # profile's whole SSO group, such as daemon in [sso-session acme] for
    # its profiles with a role, not this profile's. aws sso login
    # --profile ci is decided above anyway, since ci reads its session's
    # token.
    if target.sso_without_role_key is None:
        return None
    return without_role_decision(target, mode, env, None)


def _no_peers(target, mode, env, saved):
    # With no answer, a group where no profile could read the group's
    # credential from the credential daemon signs in with files, and isn't
    # asked: a credential there would have no reader. For example,
    # [sso-session acme] whose only profile, admin, has role_arn. A saved
    # or variable answer wins before this: a profile added later is
    # pointed at its next sign-in.
    #
    # Not for aws configure sso, which asks before the profile it adds has
    # a name, account or role: that profile reads the credential once it's
    # written, so a new session is asked.
    peers = target.sso.peers if target.sso is not None else None
    if peers is None or peers.eligible or peers.adds_profile:
        return None
    return Decision(target, mode, Storage.FILE, Source.NO_PEERS)


def _in_daemon(target, mode, env, saved):
    # With no answer, an SSO group whose profiles already read its
    # credential from the credential daemon signs in there, without
    # asking:
    #   [profile dev]
    #   sso_session = acme
    #   credential_daemon = sso.acme
    # aws sso login --profile prod, on the same session, signs sso.acme in
    # again. A sign-in with files would leave dev reading a credential
    # nobody signs in any more.
    if target.sso is None or not target.sso.peers.in_daemon:
        return None
    return Decision(target, mode, Storage.DAEMON, Source.PROFILE)


def _group_asks(target, mode, env, saved):
    # Else the group's question. Not the signing profile's own
    # credential_daemon, which decides for aws login: the answer is the
    # session's, and a profile that names a credential of its own, such
    # as login.dev, is pointed at the session's credential once the
    # session says daemon. So it doesn't skip the session's question.
    return Decision(target, mode)


# The rules in this order are behavior: the scopes and token-reader rules
# win over everything a profile says, and a group already in the
# credential daemon only when nothing is set.
SSO_RULES = Rules(
    first=(_extra_scopes, _token_reader, _without_role),
    after_saved=(_no_peers, _in_daemon, _group_asks),
)
