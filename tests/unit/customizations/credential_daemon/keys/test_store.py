# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from botocore.exceptions import (
    CredentialDaemonApprovalRequiredError,
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
)

from awscli.customizations.credential_daemon.keys.store import (
    DEFAULT_REGION,
    ApprovalNeeded,
    KeysDaemonDown,
    KeysStore,
    NameTaken,
    StoreFailed,
)
from awscli.customizations.credential_daemon.messages import (
    daemon_down_message,
    keys_error,
)
from awscli.customizations.credential_daemon.model import CredentialRow

KEY_ID = 'AKIAIOSFODNN7EXAMPLE'
SECRET = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
DEVICE = 'arn:aws:iam::111122223333:mfa/ci'
NOT_STORED = (
    "The keys for profile 'ci' may not have been stored in the credential "
    'daemon, and nothing was saved to ~/.aws.'
)


# Answers each call from errors (method name to error) or as a credential
# daemon with rows, and keeps each call.
class FakeClient:
    def __init__(self, rows=(), errors=None, tagged=True):
        self._rows = [CredentialRow.from_wire(row) for row in rows]
        self._errors = errors or {}
        self._tagged = tagged
        self.calls = []

    def _call(self, method, *args, **kwargs):
        self.calls.append((method, args, kwargs))
        if method in self._errors:
            raise self._errors[method]

    def list_credentials(self):
        self._call('list_credentials')
        return self._rows

    def store_keys(self, *args, **kwargs):
        self._call('store_keys', *args, **kwargs)

    def mark_created_by_cli(self, name):
        self._call('mark_created_by_cli', name)
        return self._tagged


def store_new(client, region=None, device=None):
    KeysStore(client).store_new('keys.ci', KEY_ID, SECRET, region, device)


class TestStoreNew:
    def test_a_new_name_is_stored_and_tagged(self):
        client = FakeClient()
        store_new(client, 'us-west-2', DEVICE)
        assert client.calls == [
            ('list_credentials', (), {}),
            (
                'store_keys',
                ('keys.ci', KEY_ID, SECRET, 'us-west-2'),
                {'mfa_serial': DEVICE},
            ),
            ('mark_created_by_cli', ('keys.ci',), {}),
        ]

    @pytest.mark.parametrize('region', [None, ''])
    def test_no_region_is_the_default_region(self, region):
        client = FakeClient()
        store_new(client, region)
        assert client.calls[1][1][3] == DEFAULT_REGION == 'us-east-1'

    def test_ready_sends_nothing(self):
        client = FakeClient()
        KeysStore(client).ready()
        assert client.calls == []

    def test_a_tag_that_fails_still_stores(self, capsys):
        client = FakeClient(tagged=False)
        store_new(client)
        assert "didn't tag 'keys.ci'" in capsys.readouterr().err


class TestErrors:
    def test_a_taken_name_is_name_taken(self):
        client = FakeClient(rows=[{'credential': 'keys.ci'}])
        with pytest.raises(NameTaken) as e:
            store_new(client)
        assert [c[0] for c in client.calls] == ['list_credentials']
        assert keys_error(e.value, 'ci') == (
            "The credential daemon already has a credential named 'keys.ci'. "
            f'{NOT_STORED} Use another profile name.'
        )

    def test_a_taken_name_with_a_device_says_to_set_mfa_serial(self):
        client = FakeClient(rows=[{'credential': 'keys.ci'}])
        with pytest.raises(NameTaken) as e:
            store_new(client, device=DEVICE)
        assert keys_error(e.value, 'ci').endswith(
            'Use another profile name. Set mfa_serial on it first.'
        )

    @pytest.mark.parametrize(
        'device,hint', [(None, ''), (DEVICE, ' Set mfa_serial on it first.')]
    )
    def test_approval_is_said_as_a_taken_name(self, device, hint):
        error = CredentialDaemonApprovalRequiredError(error_msg='Approve.')
        client = FakeClient(errors={'store_keys': error})
        with pytest.raises(ApprovalNeeded) as e:
            store_new(client, device=device)
        assert e.value.error is error
        assert keys_error(e.value, 'ci') == (
            "The credential daemon already has a credential named 'keys.ci'. "
            f'{NOT_STORED} Use another profile name.{hint}'
        )

    @pytest.mark.parametrize(
        'method', ['list_credentials', 'store_keys', 'mark_created_by_cli']
    )
    def test_an_unavailable_daemon_is_daemon_down(self, method):
        error = CredentialDaemonNotRunningError(
            error_msg='Nothing at /run/creds.sock.'
        )
        with pytest.raises(KeysDaemonDown) as e:
            store_new(FakeClient(errors={method: error}))
        assert e.value.error is error
        assert keys_error(e.value, 'ci') == (
            f'{daemon_down_message(error)} {NOT_STORED}'
        )

    def test_another_error_is_store_failed_with_its_message(self):
        error = CredentialDaemonError(error_msg='Refused\x1b[2J')
        with pytest.raises(StoreFailed) as e:
            store_new(FakeClient(errors={'store_keys': error}))
        assert keys_error(e.value, 'ci') == f'Refused[2J. {NOT_STORED}'

    def test_the_profile_name_has_control_characters_removed(self):
        client = FakeClient(rows=[{'credential': 'keys.ci'}])
        with pytest.raises(NameTaken) as e:
            store_new(client)
        assert "profile 'c i'" in keys_error(e.value, 'c\ri')
