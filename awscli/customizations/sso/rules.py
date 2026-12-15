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
    # Other tools read the token of such a session from the files.
    if target.sso is None or not target.sso.extra_scopes:
        return None
    return Decision(
        target, mode, Storage.FILE, Source.SCOPES, forced_by=Source.SCOPES
    )


def _token_reader(target, mode, env, saved):
    # A profile reads this session's token from the files, so it stays on
    # files whichever profile signs in.
    if target.sso is None or not target.sso.session_profiles.token_readers:
        return None
    return Decision(
        target,
        mode,
        Storage.FILE,
        Source.TOKEN_READER,
        forced_by=Source.TOKEN_READER,
    )


def _without_role(target, mode, env, saved):
    # As for every command (decide.without_role_decision), but not by
    # credential_storage: for an SSO sign-in that answer is the whole SSO
    # group's.
    if target.sso_without_role_key is None:
        return None
    return without_role_decision(target, mode, env, None)


def _no_session_profiles(target, mode, env, saved):
    # No profile could read the group's credential from the credential
    # daemon, so there is nothing to ask about. Not for aws configure sso,
    # whose new profile reads it once written.
    sso = target.sso
    if sso is None:
        return None
    profiles = sso.session_profiles
    if profiles.eligible or profiles.adds_profile:
        return None
    return Decision(target, mode, Storage.FILE, Source.NO_SESSION_PROFILES)


def _in_daemon(target, mode, env, saved):
    # A group whose profiles already read its credential from the
    # credential daemon keeps signing in there, without asking.
    if target.sso is None or not target.sso.session_profiles.in_daemon:
        return None
    return Decision(target, mode, Storage.DAEMON, Source.PROFILE)


def _group_asks(target, mode, env, saved):
    # Else the group's question, not the signing profile's own
    # credential_daemon: the answer is the session's.
    return Decision(target, mode)


# The rules in this order are behavior: the scopes and token-reader rules
# win over everything a profile says, and a group already in the
# credential daemon only when nothing is set.
SSO_RULES = Rules(
    first=(_extra_scopes, _token_reader, _without_role),
    after_saved=(_no_session_profiles, _in_daemon, _group_asks),
)
