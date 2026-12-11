# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential daemon's part of ``aws sso logout``."""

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
    """Signs the CLI's SSO sessions out of the credential daemon."""

    def sign_out(self):
        """Sign out of every CLI SSO session; returns whether none is left."""
        # Selected by the CLI's tags and the row's source, not by name.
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
