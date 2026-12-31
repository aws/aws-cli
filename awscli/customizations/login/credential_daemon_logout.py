# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon's part of ``aws logout``."""

import logging
import os
import sys

from botocore.credential_daemon.config import (
    is_sso_profile,
    is_sso_profile_without_role,
)
from botocore.exceptions import (
    CredentialDaemonCredentialNotFoundError,
    CredentialDaemonError,
    CredentialDaemonUnsupportedPlatformError,
)

from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.messages import (
    CREDENTIAL_DAEMON,
    quoted_names,
    uses_phrase,
    warn_unsupported_platform,
)
from awscli.customizations.credential_daemon.model import (
    Source,
    find_credential_row,
    is_logout_unsupported,
)
from awscli.customizations.credential_daemon.names import is_cli_sso_row
from awscli.customizations.credential_daemon.sessions import (
    profiles_using_credential_daemon,
    profiles_using_session_file,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    credentials_file_origin,
)
from awscli.customizations.credential_daemon.storage.view import ProfileView
from awscli.customizations.login.backends import (
    ALL_SESSIONS,
    SignOutBackend,
    SignOutResult,
)
from awscli.customizations.login.utils import (
    delete_session_file,
    report_undeleted_file,
    session_file_path,
)
from awscli.customizations.utils import uni_print

LOG = logging.getLogger(__name__)


class DaemonSignOut(CredentialDaemonCommandSupport, SignOutBackend):
    """Signs profiles and sessions out of the credential daemon."""

    def __init__(self, session, cache_dir, client=None):
        super().__init__(session, client=client)
        self._cache_dir = cache_dir
        # Credential name: whether it's an SSO session, listed once, or the
        # error that kept it from being listed.
        self._sso_sessions = {}

    def sessions(self, profile):
        if profile is ALL_SESSIONS:
            return [ALL_SESSIONS]
        name = self.credential_name(profile)
        if name is None:
            return []
        session_id = self.profile_config(profile).get('login_session')
        return [(profile, name, session_id)]

    def sign_out(self, target):
        if target is ALL_SESSIONS:
            sweep = self._logout_all_from_credential_daemon()
            # cleared is None when the daemon couldn't be checked.
            return SignOutResult(
                ok=sweep.ok, empty=sweep.ok and sweep.cleared == 0
            )
        return SignOutResult(
            ok=self._logout_from_credential_daemon(*target) == 0, empty=None
        )

    def _logout_from_credential_daemon(self, profile, name, session_id):
        file_ok = self._delete_leftover_session_file(profile, session_id)
        credential_daemon_ok = self.logout_profile(profile, name)
        return 0 if file_ok and credential_daemon_ok else 1

    def _delete_leftover_session_file(self, profile, session_id):
        if session_id is None:
            return True
        path = session_file_path(session_id, self._cache_dir)
        users = profiles_using_session_file(self._session, session_id, profile)
        if users and os.path.lexists(path):
            # Another profile using the file still needs it.
            uni_print(
                f"Kept the cached login session file for profile "
                f"'{profile}', because {uses_phrase(users)}.\n",
                sys.stderr,
            )
            return True
        if users:
            return True
        try:
            deleted = delete_session_file(path)
        except OSError as e:
            report_undeleted_file(path, e)
            return False
        if deleted:
            uni_print(
                f"Removed the cached login session file for profile "
                f"'{profile}'.\n"
            )
        return True

    def credential_name(self, profile):
        """The credential aws logout signs the profile out of, or None."""
        view = ProfileView.of(self._session)
        config = view.profile(profile)
        if is_sso_profile_without_role(config):
            # Tools skip its credential_daemon and use its files session.
            return None
        name = view.daemon_value(profile)
        if (
            name is not None
            and is_sso_profile(config)
            and self._sso_session(name) is True
        ):
            # aws sso logout signs out SSO sessions.
            return None
        return name

    def _sso_session(self, name):
        if name not in self._sso_sessions:
            self._sso_sessions[name] = self._listed_as_sso(name)
        return self._sso_sessions[name]

    def _listed_as_sso(self, name):
        if not self.runs_here():
            return False
        try:
            row = find_credential_row(self.client().list_credentials(), name)
        except CredentialDaemonError as e:
            return e
        return row is not None and is_cli_sso_row(row)

    def logout_profile(self, profile, name):
        """Sign the profile out of credential ``name``; True if none is left."""
        if not self.runs_here():
            warn_unsupported_platform([profile])
            return True
        unlisted = self._sso_sessions.get(name)
        if isinstance(unlisted, CredentialDaemonUnsupportedPlatformError):
            warn_unsupported_platform([profile])
            return True
        if isinstance(unlisted, CredentialDaemonError):
            # It may be an SSO session, which aws logout must not sign out.
            self.report_uncleared(
                f"The session for profile '{profile}'",
                unlisted,
                "wasn't",
                'aws logout',
            )
            return False
        client = self.client()
        try:
            # The daemon refuses access keys, which have no sign-in.
            result = client.logout(name)
        except CredentialDaemonCredentialNotFoundError:
            origin = credentials_file_origin(self._session, profile)
            uni_print(
                f"warning: the {CREDENTIAL_DAEMON} has no "
                f"credential named '{name}'{origin} "
                f"for profile '{profile}'\n",
                sys.stderr,
            )
            return True
        except CredentialDaemonUnsupportedPlatformError:
            warn_unsupported_platform([profile])
            return True
        except CredentialDaemonError as e:
            if is_logout_unsupported(e):
                _print_no_session_to_clear(profile)
                return True
            self.report_uncleared(
                f"The session for profile '{profile}'",
                e,
                "wasn't",
                'aws logout',
            )
            return False
        if not result.signed_out:
            uni_print(
                f"warning: no login session found for profile '{profile}' "
                f"in the {CREDENTIAL_DAEMON}\n",
                sys.stderr,
            )
            return True
        others = ProfileView.of(self._session).naming(name, exclude={profile})
        also = ''
        if others:
            also = f' (also signed out: {quoted_names(others)})'
        uni_print(
            f"Signed out of profile '{profile}' in the "
            f"{CREDENTIAL_DAEMON}{also}. Note, any "
            "local developer tools that have already loaded its credentials "
            "may continue to use them until they expire, in at most 15 "
            "minutes.\n"
        )
        return True

    def _logout_all_from_credential_daemon(self):
        """Sign out of every non-SSO session in the credential daemon."""
        return self.sign_out_tagged(
            select=lambda row: row.source != Source.SSO,
            what='session',
            command='aws logout --all',
            profiles_using=lambda: profiles_using_credential_daemon(
                self._session
            ),
            log=LOG,
            log_message='Not clearing credential daemon sessions: %s',
        )


def _print_no_session_to_clear(profile):
    # No advice on the keys: aws configure can't change keys the daemon holds.
    uni_print(
        f"warning: profile '{profile}' has no sign-in session to clear in "
        f"the {CREDENTIAL_DAEMON}.\n",
        sys.stderr,
    )
