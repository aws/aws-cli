# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from botocore.exceptions import (
    CredentialDaemonApprovalRequiredError,
    CredentialDaemonError,
    CredentialDaemonNotRunningError,
)

from awscli.customizations.credential_daemon.keys.outcomes import (
    ApprovalNeeded,
    KeysDaemonDown,
    NameTaken,
    ReplaceApprovalNeeded,
    StoreFailed,
)
from awscli.customizations.credential_daemon.keys.store import (
    DEFAULT_REGION,
    KeysStore,
    Removal,
    remove_cli_keys,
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

    def remove(self, name):
        self._call('remove', name)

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


CLI_KEYS = {
    'credential': 'keys.ci',
    'source': 'aws_iam_user',
    'tags': {'created-by': 'aws-cli'},
}


class TestReplace:
    def test_stores_over_the_name_then_tags_it_with_no_list(self):
        client = FakeClient()
        KeysStore(client).replace('keys.ci', KEY_ID, SECRET, device=DEVICE)
        assert client.calls == [
            (
                'store_keys',
                ('keys.ci', KEY_ID, SECRET, DEFAULT_REGION),
                {'mfa_serial': DEVICE},
            ),
            ('mark_created_by_cli', ('keys.ci',), {}),
        ]

    def test_an_approval_says_to_run_it_again(self):
        approval = CredentialDaemonApprovalRequiredError(
            error_msg='Replacing keys.ci needs approval',
            data={'remediation': 'Approve request req-1.'},
        )
        client = FakeClient(errors={'store_keys': approval})
        with pytest.raises(ReplaceApprovalNeeded) as e:
            KeysStore(client).replace('keys.ci', KEY_ID, SECRET)
        assert keys_error(e.value, 'ci').endswith(
            'After you approve, run this command again with the same keys and '
            'region us-east-1.'
        )

    @pytest.mark.parametrize(
        'error, raised',
        [
            (
                CredentialDaemonNotRunningError(error_msg='down'),
                KeysDaemonDown,
            ),
            (CredentialDaemonError(error_msg='refused'), StoreFailed),
        ],
    )
    def test_other_errors(self, error, raised):
        client = FakeClient(errors={'store_keys': error})
        with pytest.raises(raised):
            KeysStore(client).replace('keys.ci', KEY_ID, SECRET)


class TestRows:
    def test_listed_once(self):
        client = FakeClient(rows=[CLI_KEYS])
        store = KeysStore(client)
        assert store.rows() is store.rows()
        assert [c[0] for c in client.calls] == ['list_credentials']

    def test_daemon_down(self):
        client = FakeClient(
            errors={
                'list_credentials': CredentialDaemonNotRunningError(
                    error_msg='down'
                )
            }
        )
        with pytest.raises(KeysDaemonDown):
            KeysStore(client).rows()


class TestRemoveCliKeys:
    def test_removes_the_clis_keys(self):
        client = FakeClient(rows=[CLI_KEYS])
        assert remove_cli_keys(client, 'keys.ci') is Removal.REMOVED
        assert client.calls[-1] == ('remove', ('keys.ci',), {})

    @pytest.mark.parametrize(
        'row',
        [
            {**CLI_KEYS, 'tags': {}},
            {**CLI_KEYS, 'source': 'aws_login'},
        ],
    )
    def test_keeps_anything_else(self, row):
        client = FakeClient(rows=[row])
        assert remove_cli_keys(client, 'keys.ci') is Removal.KEPT
        assert 'remove' not in [c[0] for c in client.calls]

    def test_a_missing_name(self):
        client = FakeClient()
        assert remove_cli_keys(client, 'keys.ci') is Removal.MISSING
