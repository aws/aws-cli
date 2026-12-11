# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Moving an SSO group out of the credential daemon, after a sign-in's
config write has worked."""

import os
from dataclasses import dataclass

from botocore.credential_daemon.text import strip_control_characters

from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    copy_left_on_unsupported_platform,
    copy_left_uninstalled,
    copy_not_cleared_message,
    moved_out_message,
    quoted_names,
    sso_session_live_warning,
    uses_phrase,
)
from awscli.customizations.credential_daemon.model import find_credential_row
from awscli.customizations.credential_daemon.names import (
    created_by_cli,
    is_cli_sso_row,
)
from awscli.customizations.credential_daemon.results import ClearOutcome
from awscli.customizations.credential_daemon.storage.profiles import (
    credential_daemon_name,
)

# Where a sign-in with files keeps the SSO token, as lines show it.
_SSO_CACHE_SHOWN = os.path.join('~', '.aws', 'sso', 'cache')


class MoveToFiles(CredentialDaemonCommandSupport):
    """After a sign-in of ``target``'s group with files whose write
    removed the profiles' pointers to the group's credential: sign that
    credential out of the credential daemon.

    ``release()`` returns 1 when it's still signed in there, else 0.
    ``lines`` then holds the moved line and ``notes`` what was kept or
    left, for the summary.
    """

    def __init__(self, session, target, client=None):
        super().__init__(session, client=client)
        self._target = target
        self.lines = []
        self.notes = []

    def release(self):
        target = self._target
        label = _shown(target.group.label())
        name = target.group.credential_name()
        others = self._others_using(name)
        if others:
            # The CLI signs out only what no other profile uses. For
            # example, [profile ext] on another sso-session with
            # credential_daemon = sso.acme by hand still reads it.
            self.lines.append(
                _kept_line(label, name, f', because {uses_phrase(others)}.')
            )
            return 0
        cleared = self.clear_old_copy(lambda client: _sign_out(client, name))
        if cleared.outcome is ClearOutcome.UNSUPPORTED_PLATFORM:
            # Such as Windows: clearing can never work from here, so it's
            # a warning, not a failure.
            self.notes.append(
                copy_left_on_unsupported_platform(
                    label, _SSO_CACHE_SHOWN, name
                )
            )
            return 0
        if cleared.outcome is ClearOutcome.ABSENT:
            # No credential daemon, such as after an uninstall: nothing is
            # sent, and there's nothing to clear it with.
            self.notes.append(
                copy_left_uninstalled(cleared.socket_path, name, label)
            )
            return 0
        if cleared.outcome is ClearOutcome.FAILED:
            # No profile names it any more, so only aws sso logout reaches
            # it now.
            e = cleared.error
            self.notes.append(
                copy_not_cleared_message(
                    label,
                    _SSO_CACHE_SHOWN,
                    e,
                    strip_control_characters(name),
                    self.run_again_hint(
                        e, 'aws sso logout', 'to sign it out.'
                    ),
                )
            )
            return 1
        if isinstance(cleared.result, _Kept):
            # Such as an aws login session someone stored as sso.acme, or
            # another tool's SSO session: not this CLI's to sign out. The
            # profiles still moved to files.
            self.lines.append(
                _kept_line(label, name, f': {cleared.result.reason}')
            )
            return 0
        # Signed out, or already gone (NOT_FOUND): either way it's out.
        self.lines.append(moved_out_message(label, _SSO_CACHE_SHOWN))
        if cleared.result is not None:
            warning = sso_session_live_warning(name, cleared.result)
            if warning is not None:
                self.notes.append(warning)
        return 0

    def _others_using(self, name):
        # The profiles other than the ones moving out whose credential_daemon
        # tools use, and names ``name``. Not one tools ignore or refuse,
        # such as a leftover credential_daemon = sso.acme on [profile ci]
        # with only sso_session = acme.
        profiles = self._target.session_profiles
        moving = set(profiles.in_daemon + profiles.refused_pointed)
        loaded_config = self._session.full_config
        return sorted(
            other
            for other in loaded_config.get('profiles', {})
            if other not in moving
            and credential_daemon_name(other, loaded_config).name == name
        )


def _kept_line(label, name, why):
    # As aws login says it when it keeps a session another profile uses.
    return (
        f'Signed in to {label} with files. Kept credential '
        f'{quoted_names([name])} in the {CREDENTIAL_DAEMON}{why}'
    )


def _sign_out(client, name):
    # Only an SSO session the CLI tagged, as aws sso logout signs out.
    row = find_credential_row(client.list_credentials(), name)
    if row is not None and not is_cli_sso_row(row):
        return _Kept("it isn't an SSO session.")
    if row is not None and not created_by_cli(row):
        return _Kept("the AWS CLI didn't store it.")
    return client.logout(name)


@dataclass(frozen=True)
class _Kept:
    """What _sign_out returns for a credential it leaves, and why."""

    reason: str


def _shown(text):
    return strip_control_characters(text)
