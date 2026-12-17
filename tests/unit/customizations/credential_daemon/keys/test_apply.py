# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.keys import apply
from awscli.customizations.credential_daemon.keys.actions import (
    Replace,
    Store,
)
from awscli.customizations.credential_daemon.keys.apply import (
    Applied,
    Step,
    store_then_set,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
    KeyFacts,
)
from awscli.customizations.credential_daemon.keys.store import StoreFailed
from awscli.customizations.credential_daemon.keys.typed import (
    Typed,
    TypedKind,
)
from tests import mock

KEY_ID = 'AKIAIOSFODNN7EXAMPLE'
SECRET = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
PAIR = Typed(TypedKind.PAIR, key_id=KEY_ID, secret=SECRET)


def facts(region=None):
    config = {'region': region} if region else {}
    return KeyFacts(
        'dev',
        config=config,
        paths={CONFIG_FILE: '/home/me/.aws/config'},
    )


@pytest.fixture
def store():
    return mock.Mock()


@pytest.fixture
def writer():
    return mock.Mock()


class TestStoreThenSet:
    def test_a_store_sends_then_sets_the_daemon_setting(self, store, writer):
        applied = store_then_set(
            store, writer, facts('us-west-2'), Store('keys.dev'), PAIR
        )
        assert applied == Applied()
        store.store_new.assert_called_once_with(
            'keys.dev', KEY_ID, SECRET, 'us-west-2', None
        )
        writer.update_config.assert_called_once_with(
            {'__section__': 'profile dev', 'credential_daemon': 'keys.dev'},
            '/home/me/.aws/config',
        )

    def test_a_store_over_the_clis_keys_replaces(self, store, writer):
        store_then_set(
            store, writer, facts(), Store('keys.dev', replaces=True), PAIR
        )
        store.replace.assert_called_once_with(
            'keys.dev', KEY_ID, SECRET, None, None
        )

    def test_a_replace_writes_no_daemon_setting(self, store, writer):
        applied = store_then_set(
            store, writer, facts(), Replace('keys.dev', 'arn:d'), PAIR
        )
        assert applied.ok
        store.replace.assert_called_once_with(
            'keys.dev', KEY_ID, SECRET, None, 'arn:d'
        )
        writer.update_config.assert_not_called()

    def test_a_missing_credential_is_a_new_store(self, store, writer):
        store_then_set(
            store, writer, facts(), Replace('keys.dev', missing=True), PAIR
        )
        store.store_new.assert_called_once()
        store.replace.assert_not_called()

    def test_a_failed_store_writes_nothing(self, store, writer):
        failed = StoreFailed('keys.dev')
        store.store_new.side_effect = failed
        applied = store_then_set(
            store, writer, facts(), Store('keys.dev'), PAIR
        )
        assert applied == Applied(Step.STORE, failed)
        writer.update_config.assert_not_called()

    def test_a_failed_daemon_setting_write_is_named(self, store, writer):
        failed = PermissionError('read-only')
        writer.update_config.side_effect = failed
        applied = store_then_set(
            store, writer, facts(), Store('keys.dev'), PAIR
        )
        assert applied == Applied(Step.DAEMON_SETTING_WRITE, failed)
        assert not applied.ok

    def test_only_a_new_secret_goes_with_the_current_key_id(
        self, store, writer
    ):
        typed = Typed(TypedKind.ONE_KEY, secret=SECRET)
        store_then_set(
            store, writer, facts(), Store('keys.dev', key_id='AKIAOLD'), typed
        )
        store.store_new.assert_called_once_with(
            'keys.dev', 'AKIAOLD', SECRET, None, None
        )


class TestSend:
    def test_ready_is_checked_first(self, store):
        store.ready.side_effect = StoreFailed('keys.dev')
        with pytest.raises(StoreFailed):
            apply.send(store, Store('keys.dev'), KEY_ID, SECRET, None)
        store.store_new.assert_not_called()


class TestCheck:
    def test_the_check_runs_after_the_store_before_the_daemon_setting(
        self, store, writer
    ):
        order = []
        store.store_new.side_effect = lambda *a: order.append('store')
        writer.update_config.side_effect = lambda *a: order.append(
            'daemon setting'
        )
        applied = store_then_set(
            store,
            writer,
            facts(),
            Store('keys.dev'),
            PAIR,
            check=lambda: order.append('check'),
        )
        assert applied.ok
        assert order == ['store', 'check', 'daemon setting']

    def test_a_failed_check_writes_nothing(self, store, writer):
        why = RuntimeError('no credentials')

        def check():
            raise apply.CheckFailed(why)

        applied = store_then_set(
            store, writer, facts(), Store('keys.dev'), PAIR, check=check
        )
        assert applied == Applied(Step.CHECK, why)
        writer.update_config.assert_not_called()

    def test_no_check_after_a_failed_store(self, store, writer):
        store.store_new.side_effect = StoreFailed('keys.dev')
        check = mock.Mock()
        store_then_set(
            store, writer, facts(), Store('keys.dev'), PAIR, check=check
        )
        check.assert_not_called()

    def test_another_error_from_the_check_isnt_caught(self, store, writer):
        # Only CheckFailed is the check's answer; a bug in the check
        # still fails loudly, with nothing written.
        def check():
            raise KeyError('bug')

        with pytest.raises(KeyError):
            store_then_set(
                store, writer, facts(), Store('keys.dev'), PAIR, check=check
            )
        writer.update_config.assert_not_called()
