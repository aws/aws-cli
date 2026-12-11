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
    store_then_point,
)
from awscli.customizations.credential_daemon.keys.outcomes import StoreFailed
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
    KeyFacts,
)
from awscli.customizations.credential_daemon.keys.typed import (
    Typed,
    TypedKind,
)
from awscli.customizations.credential_daemon.plan import Edit, Stage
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


@pytest.fixture(autouse=True)
def plan_writer():
    # No test writes a real file: facts() names /home/me/.aws.
    with mock.patch(
        'awscli.customizations.credential_daemon.keys.apply.PlanWriter'
    ) as plan_writer:
        yield plan_writer


class TestStoreThenPoint:
    def test_a_store_sends_then_points(self, store, writer, plan_writer):
        f = facts('us-west-2')
        applied = store_then_point(store, writer, f, Store('keys.dev'), PAIR)
        assert applied == Applied()
        store.store_new.assert_called_once_with(
            'keys.dev', KEY_ID, SECRET, 'us-west-2', None
        )
        plan_writer.assert_called_once_with(f.paths, writer=writer)
        plan_writer.return_value.write.assert_called_once_with(
            Stage(
                (
                    Edit(
                        CONFIG_FILE,
                        'profile dev',
                        {'credential_daemon': 'keys.dev'},
                    ),
                )
            )
        )

    def test_a_store_over_the_clis_keys_replaces(self, store, writer):
        store_then_point(
            store, writer, facts(), Store('keys.dev', replaces=True), PAIR
        )
        store.replace.assert_called_once_with(
            'keys.dev', KEY_ID, SECRET, None, None
        )

    def test_a_replace_writes_no_pointer(self, store, writer, plan_writer):
        applied = store_then_point(
            store, writer, facts(), Replace('keys.dev', 'arn:d'), PAIR
        )
        assert applied.ok
        store.replace.assert_called_once_with(
            'keys.dev', KEY_ID, SECRET, None, 'arn:d'
        )
        plan_writer.assert_not_called()

    def test_a_missing_credential_is_a_new_store(self, store, writer):
        store_then_point(
            store, writer, facts(), Replace('keys.dev', missing=True), PAIR
        )
        store.store_new.assert_called_once()
        store.replace.assert_not_called()

    def test_a_failed_store_writes_nothing(self, store, writer, plan_writer):
        failed = StoreFailed('keys.dev')
        store.store_new.side_effect = failed
        applied = store_then_point(
            store, writer, facts(), Store('keys.dev'), PAIR
        )
        assert applied == Applied(Step.STORE, failed)
        plan_writer.assert_not_called()

    def test_a_failed_pointer_write_is_named(self, store, writer, plan_writer):
        failed = PermissionError('read-only')
        plan_writer.return_value.write.side_effect = failed
        applied = store_then_point(
            store, writer, facts(), Store('keys.dev'), PAIR
        )
        assert applied == Applied(Step.POINTER_WRITE, failed)
        assert not applied.ok

    def test_only_a_new_secret_goes_with_the_current_key_id(
        self, store, writer
    ):
        typed = Typed(TypedKind.ONE_KEY, secret=SECRET)
        store_then_point(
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
