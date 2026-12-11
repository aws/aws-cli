# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Moving an SSO group out of the credential daemon."""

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

_SSO_CACHE_SHOWN = os.path.join('~', '.aws', 'sso', 'cache')


class MoveToFiles(CredentialDaemonCommandSupport):
    """Signs out the group's credential after a sign-in with files."""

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
            # Only a credential no other profile uses is signed out.
            self.lines.append(
                _kept_line(label, name, f', because {uses_phrase(others)}.')
            )
            return 0
        cleared = self.clear_old_copy(lambda client: _sign_out(client, name))
        if cleared.outcome is ClearOutcome.UNSUPPORTED_PLATFORM:
            # Clearing can never work here, so it's a warning.
            self.notes.append(
                copy_left_on_unsupported_platform(
                    label, _SSO_CACHE_SHOWN, name
                )
            )
            return 0
        if cleared.outcome is ClearOutcome.ABSENT:
            # No credential daemon, so there's nothing to clear it with.
            self.notes.append(
                copy_left_uninstalled(cleared.socket_path, name, label)
            )
            return 0
        if cleared.outcome is ClearOutcome.FAILED:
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
            # Not the CLI's to sign out.
            self.lines.append(
                _kept_line(label, name, f': {cleared.result.reason}')
            )
            return 0
        # Signed out, or already gone.
        self.lines.append(moved_out_message(label, _SSO_CACHE_SHOWN))
        if cleared.result is not None:
            warning = sso_session_live_warning(name, cleared.result)
            if warning is not None:
                self.notes.append(warning)
        return 0

    def _others_using(self, name):
        # The other profiles whose credential_daemon tools use and that
        # name ``name``.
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
    return (
        f'Signed in to {label} with files. Kept credential '
        f'{quoted_names([name])} in the {CREDENTIAL_DAEMON}{why}'
    )


def _sign_out(client, name):
    # Only an SSO session the CLI tagged, as aws sso logout does.
    row = find_credential_row(client.list_credentials(), name)
    if row is not None and not is_cli_sso_row(row):
        return _Kept("it isn't an SSO session.")
    if row is not None and not created_by_cli(row):
        return _Kept("it isn't tagged as created by the AWS CLI.")
    return client.logout(name)


@dataclass(frozen=True)
class _Kept:
    """What _sign_out returns for a credential it leaves."""

    reason: str


def _shown(text):
    return strip_control_characters(text)
