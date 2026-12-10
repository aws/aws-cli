# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace

import pytest

from awscli.customizations.credential_daemon.keys import actions
from awscli.customizations.credential_daemon.keys.actions import (
    KeepFiles,
    Store,
    StoreNew,
    Upstream,
    typed_keys_action,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    NON_CREDENTIAL_KEYS,
    KeyFacts,
)
from awscli.customizations.credential_daemon.keys.typed import (
    Typed,
    TypedKind,
)
from awscli.customizations.credential_daemon.storage.values import (
    Kind,
    Mode,
    Storage,
)

DEVICE = 'arn:aws:iam::111122223333:mfa/ci'
PAIR = Typed(TypedKind.PAIR, 'AKIAEXAMPLE', 'secret', files_complete=True)


def facts(config=None, credentials=None, in_session=True):
    return KeyFacts(
        'ci', in_session=in_session, config=config, credentials=credentials
    )


class TestTypedKeysAction:
    def test_a_profile_in_neither_file_is_new_without_a_device(self):
        assert typed_keys_action(facts(in_session=False)) == StoreNew()

    def test_mfa_serial_alone_is_new_with_its_device(self):
        action = typed_keys_action(facts({'mfa_serial': DEVICE}))
        assert action == StoreNew(mfa_device=DEVICE)

    @pytest.mark.parametrize('key', sorted(NON_CREDENTIAL_KEYS))
    def test_each_non_credential_setting_keeps_it_new(self, key):
        action = typed_keys_action(facts({'mfa_serial': DEVICE, key: 'x'}))
        assert action == StoreNew(mfa_device=DEVICE)

    @pytest.mark.parametrize(
        'config',
        [
            {},
            {'region': 'us-west-2'},
            {'mfa_serial': ''},
            {'mfa_serial': {'nested': 'value'}},
        ],
    )
    def test_no_device_keeps_files(self, config):
        assert typed_keys_action(facts(config)) == KeepFiles()

    @pytest.mark.parametrize(
        'key',
        [
            'role_arn',
            'source_profile',
            'credential_process',
            'credential_daemon',
            'credential_storage',
            'sso_session',
            'login_session',
            'aws_access_key_id',
            'duration_seconds',
            's3',
        ],
    )
    def test_any_other_setting_keeps_files(self, key):
        action = typed_keys_action(facts({'mfa_serial': DEVICE, key: 'x'}))
        assert action == KeepFiles()

    @pytest.mark.parametrize(
        'credentials',
        [{}, {'mfa_serial': DEVICE}, {'aws_access_key_id': 'AKIAOLD'}],
    )
    def test_a_credentials_file_section_keeps_files(self, credentials):
        action = typed_keys_action(
            facts({'mfa_serial': DEVICE}, credentials=credentials)
        )
        assert action == KeepFiles()

    def test_a_profile_the_session_knows_with_no_section_keeps_files(self):
        assert typed_keys_action(facts()) == KeepFiles()

    @pytest.mark.parametrize(
        'profile,section',
        [
            ('default', 'default'),
            ('ci', 'profile ci'),
            ('my dev', "profile 'my dev'"),
        ],
    )
    def test_the_section_aws_configure_writes_stays_new(
        self, profile, section
    ):
        action = typed_keys_action(
            KeyFacts(
                profile,
                in_session=True,
                config={'mfa_serial': DEVICE},
                config_headers=1,
                config_section=section,
            )
        )
        assert action == StoreNew(mfa_device=DEVICE)

    @pytest.mark.parametrize(
        'profile,section',
        [
            ('default', 'profile default'),
            ('ci', 'profile  ci'),
            ('ci', 'profiles ci'),
            ('my dev', 'profile "my dev"'),
        ],
    )
    def test_another_section_header_keeps_files(self, profile, section):
        action = typed_keys_action(
            KeyFacts(
                profile,
                in_session=True,
                config={'mfa_serial': DEVICE},
                config_headers=1,
                config_section=section,
            )
        )
        assert action == KeepFiles()


def decide(facts, typed, decision_of):
    # As the commands run them: keys_mode, the decision for its mode (if
    # any), then keys_action with that choice.
    mode = actions.keys_mode(facts, typed)
    choice = None if mode is None else decision_of(mode)
    return actions.keys_action(facts, typed, choice)


# A decision_of that gives storage and keeps each mode.
class DecisionOf:
    def __init__(self, storage=Storage.FILE):
        self._storage = storage
        self.modes = []

    def __call__(self, mode):
        self.modes.append(mode)
        return SimpleNamespace(storage=self._storage)


class TestKeysAction:
    @pytest.mark.parametrize(
        'typed',
        [
            Typed(TypedKind.NONE),
            Typed(TypedKind.TEMP, 'ASIAEXAMPLE', 'secret', 'token'),
            Typed(TypedKind.ONE_KEY, secret='secret'),
        ],
    )
    def test_anything_but_a_pair_is_upstream_with_no_decision(self, typed):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(facts(in_session=False), typed, decision_of)
        assert action == Upstream()
        assert decision_of.modes == []

    def test_a_profile_that_isnt_new_is_upstream_with_no_decision(self):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(facts({'region': 'us-west-2'}), PAIR, decision_of)
        assert action == Upstream()
        assert decision_of.modes == []

    def test_daemon_storage_stores_a_new_profile_under_its_keys_name(self):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(facts(in_session=False), PAIR, decision_of)
        assert action == Store('keys.ci')
        assert decision_of.modes == [
            Mode(kind=Kind.STATIC_KEYS, may_ask=True, mfa_device=None)
        ]

    def test_the_device_goes_in_the_mode_and_the_store(self):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(facts({'mfa_serial': DEVICE}), PAIR, decision_of)
        assert action == Store('keys.ci', DEVICE)
        assert decision_of.modes == [
            Mode(kind=Kind.STATIC_KEYS, may_ask=True, mfa_device=DEVICE)
        ]

    def test_file_storage_is_upstream(self):
        decision_of = DecisionOf(Storage.FILE)
        action = decide(facts(in_session=False), PAIR, decision_of)
        assert action == Upstream()
        assert len(decision_of.modes) == 1
