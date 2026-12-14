# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from awscli.customizations.credential_daemon.sessions import (
    profiles_using_credential_daemon,
)
from tests import mock


def session_with(profiles):
    session = mock.Mock()
    session.full_config = {'profiles': profiles}
    return session


def test_sso_keeps_only_sso_profiles():
    session = session_with(
        {
            'dev': {'credential_daemon': 'login.dev'},
            'sso': {'sso_session': 'acme', 'credential_daemon': 'sso.acme'},
            'old': {
                'sso_start_url': 'https://x.awsapps.com/start',
                'credential_daemon': 'sso.x',
            },
            'files': {'sso_session': 'acme'},
        }
    )
    assert profiles_using_credential_daemon(session) == ['dev', 'old', 'sso']
    assert profiles_using_credential_daemon(session, sso=True) == [
        'old',
        'sso',
    ]
