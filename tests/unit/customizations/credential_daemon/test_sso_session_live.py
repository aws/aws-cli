# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.messages import (
    warn_if_sso_session_live,
)
from awscli.customizations.credential_daemon.model import LogoutResult

PREFIX = (
    "warning: signed out of 'sso.acme' in the credential daemon, but SSO "
    "didn't end its session, which may still be live."
)


@pytest.mark.parametrize(
    'start_url, expires_at, tail',
    [
        (
            'https://acme.awsapps.com/start',
            '2026-12-01T20:00:00Z',
            ' To end it, sign out at https://acme.awsapps.com/start. The '
            'access token stays valid until 2026-12-01T20:00:00Z; the SSO '
            'session may last longer.',
        ),
        (None, None, ''),
        # Control characters from the credential daemon are removed.
        (
            'https://ac\x1b[2Jme.awsapps.com/start',
            None,
            ' To end it, sign out at https://ac[2Jme.awsapps.com/start.',
        ),
        ('x' * 300, None, f' To end it, sign out at {"x" * 200}....'),
    ],
)
def test_the_warning(capsys, start_url, expires_at, tail):
    result = LogoutResult(True, 'failed', start_url, expires_at)
    warn_if_sso_session_live('sso.acme', result)
    assert capsys.readouterr().err == f'{PREFIX}{tail}\n'


@pytest.mark.parametrize('provider', ['ended', 'local_only', None])
def test_nothing_for_other_results(capsys, provider):
    warn_if_sso_session_live('sso.acme', LogoutResult(True, provider))
    assert capsys.readouterr().err == ''
