# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.storage.profiles import (
    BrokenPointer,
    Pointer,
    credential_daemon_name,
)

ON_ACME = {
    'sso_session': 'acme',
    'sso_account_id': '111111111111',
    'sso_role_name': 'Dev',
}


# A profile's credential_daemon as the storage code reads it: config ->
# Pointer, with the start of a refused value's config error.
POINTERS = [
    pytest.param({}, Pointer(present=False), None, id='no key'),
    pytest.param(
        {'credential_daemon': 'sso.acme'},
        Pointer(present=True, name='sso.acme'),
        None,
        id='a name',
    ),
    pytest.param(
        {'credential_daemon': 'my keys'},
        BrokenPointer('my keys', ''),
        'The credential_daemon "my keys" in profile "dev" is not valid.',
        id='not a credential name',
    ),
    pytest.param(
        {**ON_ACME, 'credential_daemon': 'my keys'},
        BrokenPointer('my keys', ''),
        'The credential_daemon "my keys" in profile "dev" is not valid.',
        id='not a credential name, on an SSO profile',
    ),
    pytest.param(
        {'credential_daemon': {'x': 'y'}},
        BrokenPointer(None, ''),
        'The credential_daemon in profile "dev" is not a single value.',
        id='not one value',
    ),
    pytest.param(
        {'role_arn': 'arn:aws:iam::1:role/R', 'credential_daemon': 'x.y'},
        BrokenPointer('x.y', ''),
        'The profile "dev" contains both credential_daemon and role_arn.',
        id='next to role_arn',
    ),
    pytest.param(
        {'web_identity_token_file': '/t', 'credential_daemon': 'x.y'},
        BrokenPointer('x.y', ''),
        'The profile "dev" has two credential sources',
        id='next to web_identity_token_file',
    ),
    pytest.param(
        {'sso_session': 'acme', 'credential_daemon': 'sso.acme'},
        Pointer(present=True),
        None,
        id='ignored on an SSO profile with no account and no role',
    ),
    pytest.param(
        {
            'sso_session': 'acme',
            'role_arn': 'arn:aws:iam::1:role/R',
            'credential_daemon': 'sso.acme',
        },
        Pointer(present=True),
        None,
        id='ignored next to role_arn on an SSO profile with no role',
    ),
]


@pytest.mark.parametrize('config, pointer, message', POINTERS)
def test_credential_daemon_name(config, pointer, message):
    read = credential_daemon_name('dev', config)
    if message is None:
        assert read == pointer
        return
    # As the credential provider refuses it. A refused value names no
    # credential, so a caller that checks the name can't use it.
    assert read.present
    assert read.name is None
    assert read.error.text == pointer.text
    assert read.error.message.startswith(message)
