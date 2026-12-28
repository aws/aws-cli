# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from awscli.customizations.credential_daemon.sessions import (
    profiles_using_credential_daemon,
)
from tests import mock

SSO_ROLE = {'sso_account_id': '111111111111', 'sso_role_name': 'Admin'}


def session_with(profiles):
    session = mock.Mock()
    session.full_config = {
        'profiles': profiles,
        'sso_sessions': {
            'acme': {
                'sso_start_url': 'https://acme.awsapps.com/start',
                'sso_region': 'us-east-1',
            }
        },
    }
    return session


def test_sso_keeps_only_sso_profiles():
    session = session_with(
        {
            'dev': {'credential_daemon': 'login.dev'},
            'sso': {
                **SSO_ROLE,
                'sso_session': 'acme',
                'credential_daemon': 'sso.acme',
            },
            'old': {
                **SSO_ROLE,
                'sso_start_url': 'https://x.awsapps.com/start',
                'sso_region': 'us-east-1',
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


def test_counts_only_daemon_settings_tools_read():
    # Tools read only dev's: they skip ci's and refuse the others'.
    session = session_with(
        {
            'dev': {'credential_daemon': 'login.dev'},
            'ci': {'sso_session': 'acme', 'credential_daemon': 'sso.acme'},
            'r': {
                'role_arn': 'arn:aws:iam::111111111111:role/r',
                'credential_daemon': 'login.dev',
            },
            'bad': {'credential_daemon': 'my keys'},
            'gone': {
                **SSO_ROLE,
                'sso_session': 'gone',
                'credential_daemon': 'sso.gone',
            },
        }
    )
    assert profiles_using_credential_daemon(session) == ['dev']
    assert profiles_using_credential_daemon(session, sso=True) == []
