# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon's part of ``aws sso logout``: signing the CLI's
SSO sessions out of the credential daemon."""

import logging

from awscli.customizations.credential_daemon.command import (
    CredentialDaemonCommandSupport,
)
from awscli.customizations.credential_daemon.messages import (
    warn_if_sso_session_live,
)
from awscli.customizations.credential_daemon.names import is_cli_sso_row
from awscli.customizations.credential_daemon.sessions import (
    profiles_using_credential_daemon,
)

LOG = logging.getLogger(__name__)


class CredentialDaemonSSOLogout(CredentialDaemonCommandSupport):
    """Signs the CLI's SSO sessions out of the credential daemon.
    ``LogoutCommand`` keeps the flow for the cached files."""

    def sign_out(self):
        """Sign out of every SSO session the CLI created or signed in to
        the credential daemon, as aws logout --all does for the others.
        Returns whether none was left signed in.

        The CLI's tags say which credentials are its own, and the row's
        source which are SSO sessions, whatever they're named and whether
        or not a profile still names them. The credential daemon calls
        SSO's own sign-out itself. The config isn't changed.
        """
        # For example, sso.acme that aws sso login stored, and an
        # sso.old that no profile names any more since its session was
        # renamed, are both signed out. A credential another tool stored,
        # without the CLI's tags, is that tool's to sign out; so is
        # login.dev, an aws login session, which aws logout signs out.
        return self.sign_out_tagged(
            select=is_cli_sso_row,
            what='SSO session',
            command='aws sso logout',
            profiles_using=lambda: profiles_using_credential_daemon(
                self._session, sso=True
            ),
            log=LOG,
            log_message='Not clearing the credential daemon SSO sessions: %s',
            name_left=True,
            on_signed_out=warn_if_sso_session_live,
        ).ok
