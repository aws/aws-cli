# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.storage.view import (
    BrokenCredentialDaemonSetting,
    CredentialDaemonSetting,
    ProfileView,
)

ON_ACME = {
    'sso_session': 'acme',
    'sso_account_id': '111111111111',
    'sso_role_name': 'Dev',
}


# A profile's credential_daemon as the storage code reads it: config ->
# Daemon setting, with the start of a refused value's config error.
DAEMON_SETTINGS = [
    pytest.param(
        {}, CredentialDaemonSetting(present=False), None, id='no key'
    ),
    pytest.param(
        {'credential_daemon': 'sso.acme'},
        CredentialDaemonSetting(present=True, name='sso.acme'),
        None,
        id='a name',
    ),
    pytest.param(
        {'credential_daemon': 'my keys'},
        BrokenCredentialDaemonSetting('my keys', ''),
        'The credential_daemon "my keys" in profile "dev" is not valid.',
        id='not a credential name',
    ),
    pytest.param(
        {**ON_ACME, 'credential_daemon': 'my keys'},
        BrokenCredentialDaemonSetting('my keys', ''),
        'The credential_daemon "my keys" in profile "dev" is not valid.',
        id='not a credential name, on an SSO profile',
    ),
    pytest.param(
        {'credential_daemon': {'x': 'y'}},
        BrokenCredentialDaemonSetting(None, ''),
        'The credential_daemon in profile "dev" is not a single value.',
        id='not one value',
    ),
    pytest.param(
        {'role_arn': 'arn:aws:iam::1:role/R', 'credential_daemon': 'x.y'},
        BrokenCredentialDaemonSetting('x.y', ''),
        'The profile "dev" contains both credential_daemon and role_arn.',
        id='next to role_arn',
    ),
    pytest.param(
        {'web_identity_token_file': '/t', 'credential_daemon': 'x.y'},
        BrokenCredentialDaemonSetting('x.y', ''),
        'The profile "dev" has two credential sources',
        id='next to web_identity_token_file',
    ),
    pytest.param(
        {'sso_session': 'acme', 'credential_daemon': 'sso.acme'},
        CredentialDaemonSetting(present=True),
        None,
        id='ignored on an SSO profile with no account and no role',
    ),
    pytest.param(
        {
            'sso_session': 'acme',
            'role_arn': 'arn:aws:iam::1:role/R',
            'credential_daemon': 'sso.acme',
        },
        CredentialDaemonSetting(present=True),
        None,
        id='ignored next to role_arn on an SSO profile with no role',
    ),
    pytest.param(
        {
            'sso_session': 'acme',
            'sso_account_id': '111111111111',
            'credential_daemon': 'sso.acme',
        },
        BrokenCredentialDaemonSetting('sso.acme', ''),
        'The profile "dev" is configured to use SSO but is missing '
        'required configuration: sso_role_name',
        id='an SSO profile with an account and no role',
    ),
    pytest.param(
        {**ON_ACME, 'credential_daemon': 'sso.acme'},
        CredentialDaemonSetting(present=True, name='sso.acme'),
        None,
        id='a name on an SSO profile',
    ),
    pytest.param(
        {
            'sso_start_url': 'https://acme.awsapps.com/start',
            'sso_account_id': '111111111111',
            'credential_daemon': 'sso.acme',
        },
        BrokenCredentialDaemonSetting('sso.acme', ''),
        'The profile "dev" is configured to use SSO but is missing '
        'required configuration: sso_role_name, sso_region',
        id='a legacy SSO profile with an account and no role',
    ),
    pytest.param(
        {
            'sso_session': {'acme': 'x'},
            'sso_account_id': '111111111111',
            'credential_daemon': 'sso.acme',
        },
        BrokenCredentialDaemonSetting('sso.acme', ''),
        'The sso_session in profile "dev" is not a single value.',
        id='an SSO profile whose sso_session is not one value',
    ),
    pytest.param(
        {**ON_ACME, 'sso_session': 'other', 'credential_daemon': 'sso.other'},
        BrokenCredentialDaemonSetting('sso.other', ''),
        'The specified sso-session does not exist: "other"',
        id='an SSO profile on an sso-session that does not exist',
    ),
]


@pytest.mark.parametrize('config, daemon_setting, message', DAEMON_SETTINGS)
def test_credential_daemon_name(config, daemon_setting, message):
    read = ProfileView(_loaded(config)).daemon_setting('dev')
    if message is None:
        assert read == daemon_setting
        return
    # As the credential provider refuses it. A refused value names no
    # credential, so a caller that checks the name can't use it.
    assert read.present
    assert read.name is None
    assert read.error.text == daemon_setting.text
    assert read.error.message.startswith(message)


def _loaded(profile):
    # The full config with [sso-session acme], as Session.full_config.
    return {
        'profiles': {'dev': profile},
        'sso_sessions': {
            'acme': {
                'sso_start_url': 'https://acme.awsapps.com/start',
                'sso_region': 'us-east-1',
            }
        },
    }


def test_naming_lists_the_other_profiles_tools_read_the_name_from():
    loaded = {
        'profiles': {
            'b': {'credential_daemon': 'keys.a'},
            'a': {'credential_daemon': 'keys.a'},
            'c': {'credential_daemon': 'keys.a'},
            # The provider skips it, so it names nothing.
            'ci': {'sso_session': 'acme', 'credential_daemon': 'keys.a'},
            'other': {'credential_daemon': 'keys.other'},
        },
    }
    assert ProfileView(loaded).naming('keys.a', exclude={'c'}) == ['a', 'b']
