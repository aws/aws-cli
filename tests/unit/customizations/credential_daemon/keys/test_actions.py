# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace

import pytest

from awscli.customizations.credential_daemon.keys import actions
from awscli.customizations.credential_daemon.keys.actions import (
    KeepFiles,
    Refuse,
    Store,
    Upstream,
)
from awscli.customizations.credential_daemon.keys.deletion import (
    Delete,
    Removals,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
    KeyFacts,
)
from awscli.customizations.credential_daemon.keys.typed import (
    Typed,
    TypedKind,
)
from awscli.customizations.credential_daemon.messages import KeysErrorCode
from awscli.customizations.credential_daemon.storage.lines import KeysNote
from awscli.customizations.credential_daemon.storage.values import (
    Kind,
    Mode,
    Storage,
)

DEVICE = 'arn:aws:iam::111122223333:mfa/ci'
PAIR = Typed(TypedKind.PAIR, 'AKIAEXAMPLE', 'secret', files_complete=True)
TEMP = Typed(TypedKind.TEMP, 'ASIAEXAMPLE', 'secret', 'token')
ONE_KEY = Typed(TypedKind.ONE_KEY, secret='secret')
FILES = {
    CREDENTIALS_FILE: '~/.aws/credentials',
    CONFIG_FILE: '~/.aws/config',
}
OLD_PAIR = {'aws_access_key_id': 'AKIAOLD', 'aws_secret_access_key': 'old'}
REMOVED = (KeysNote.REMOVED, ('ci', '~/.aws/credentials [ci]'))


def facts(config=None, credentials=None, **kwargs):
    kwargs.setdefault('config_headers', 0 if config is None else 1)
    kwargs.setdefault(
        'config_section', None if config is None else 'profile ci'
    )
    return KeyFacts(
        'ci',
        config=config,
        credentials=credentials,
        files=FILES,
        **kwargs,
    )


NEW = facts()


def decide(facts, typed, decision_of, **kwargs):
    # As the commands run them: keys_mode, the decision for its mode (if
    # any), then keys_action with that choice.
    mode = actions.keys_mode(facts, typed, **kwargs)
    choice = None if mode is None else decision_of(mode)
    return actions.keys_action(facts, typed, choice, **kwargs)


# A decision_of that gives storage and keeps each mode.
class DecisionOf:
    def __init__(self, storage=Storage.FILE):
        self._storage = storage
        self.modes = []

    def __call__(self, mode):
        self.modes.append(mode)
        return SimpleNamespace(storage=self._storage)


def keys_mode(device=None, replaces=None, source_users=()):
    return Mode(
        kind=Kind.STATIC_KEYS,
        may_ask=True,
        mfa_device=device,
        replaces_file_keys=replaces,
        source_users=source_users,
    )


class TestNothingTyped:
    def test_nothing_typed_is_upstream_with_no_decision(self):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(
            facts({'credential_daemon': 'my keys'}),
            Typed(TypedKind.NONE),
            decision_of,
        )
        assert action == Upstream()
        assert decision_of.modes == []


class TestBrokenPointer:
    @pytest.mark.parametrize('typed', [PAIR, TEMP, ONE_KEY])
    def test_a_broken_pointer_refuses_with_the_config_error(self, typed):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(
            facts({'credential_daemon': 'my keys'}), typed, decision_of
        )
        assert isinstance(action, Refuse)
        assert action.code is KeysErrorCode.BROKEN_POINTER
        (message,) = action.args
        assert 'my keys' in message
        assert decision_of.modes == []

    def test_a_pointer_next_to_role_arn_refuses(self):
        action = decide(
            facts({'credential_daemon': 'keys.ci', 'role_arn': 'arn'}),
            PAIR,
            DecisionOf(),
        )
        assert action.code is KeysErrorCode.BROKEN_POINTER
        assert 'role_arn' in action.args[0]


class TestOtherSource:
    @pytest.mark.parametrize(
        'config',
        [
            {'role_arn': 'arn', 'source_profile': 'base'},
            {'web_identity_token_file': '/token'},
            {'credential_source': 'Ec2InstanceMetadata'},
            {'credential_process': '/bin/creds'},
            {'login_session': 'arn:aws:sts::1:assumed-role/x/y'},
            {'sso_session': 'acme', 'sso_account_id': '1'},
            {'sso_start_url': 'https://x', 'sso_role_name': 'r'},
        ],
    )
    @pytest.mark.parametrize('typed', [PAIR, TEMP, ONE_KEY])
    def test_another_source_is_upstream_with_no_decision(self, config, typed):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(facts(config), typed, decision_of)
        assert action == Upstream()
        assert decision_of.modes == []

    def test_another_source_in_the_credentials_file_too(self):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(
            facts({}, {'credential_process': '/bin/creds'}), PAIR, decision_of
        )
        assert action == Upstream()
        assert decision_of.modes == []

    def test_an_sso_profile_without_a_role_isnt_another_source(self):
        # Tools use its keys in the files, so the storage decides.
        decision_of = DecisionOf(Storage.FILE)
        action = decide(facts({'sso_session': 'acme'}), PAIR, decision_of)
        assert action == Upstream()
        assert len(decision_of.modes) == 1


class TestTwoSections:
    def test_two_sections_are_upstream_with_no_decision(self):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(
            facts({'mfa_serial': DEVICE}, config_headers=2),
            PAIR,
            decision_of,
        )
        assert action == Upstream()
        assert decision_of.modes == []


class TestValidPointer:
    @pytest.mark.parametrize('name', ['keys.ci', 'login.ci'])
    @pytest.mark.parametrize('typed', [PAIR, TEMP, ONE_KEY])
    def test_keys_go_to_the_files_as_before(self, name, typed):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(facts({'credential_daemon': name}), typed, decision_of)
        assert action == Upstream()
        assert decision_of.modes == []

    def test_an_sso_profile_without_a_role_ignores_its_pointer(self):
        # Tools skip credential_daemon for it, so the storage decides.
        decision_of = DecisionOf(Storage.FILE)
        action = decide(
            facts({'sso_session': 'acme', 'credential_daemon': 'sso.acme'}),
            PAIR,
            decision_of,
        )
        assert action == Upstream()
        assert len(decision_of.modes) == 1


class TestPair:
    def test_a_pair_asks_with_no_removal_for_a_new_profile(self):
        decision_of = DecisionOf(Storage.FILE)
        assert decide(NEW, PAIR, decision_of) == Upstream()
        assert decision_of.modes == [keys_mode()]

    def test_the_question_names_the_keys_a_yes_removes(self):
        decision_of = DecisionOf(Storage.FILE)
        decide(facts({}, OLD_PAIR), PAIR, decision_of)
        assert decision_of.modes == [
            keys_mode(replaces='~/.aws/credentials [ci]')
        ]

    def test_the_question_names_the_profiles_that_use_them_too(self):
        decision_of = DecisionOf(Storage.FILE)
        decide(facts({}, OLD_PAIR, source_users=('admin',)), PAIR, decision_of)
        assert decision_of.modes == [
            keys_mode(
                replaces='~/.aws/credentials [ci]', source_users=('admin',)
            )
        ]

    def test_a_new_profile_is_stored_under_its_keys_name(self):
        action = decide(NEW, PAIR, DecisionOf(Storage.DAEMON))
        assert action == Store('keys.ci')

    def test_an_existing_profile_is_stored_and_plans_the_removal(self):
        action = decide(
            facts({'region': 'us-west-2'}, OLD_PAIR),
            PAIR,
            DecisionOf(Storage.DAEMON),
        )
        assert action == Store(
            'keys.ci',
            removals=Removals(
                Delete(
                    CREDENTIALS_FILE,
                    'ci',
                    ('aws_access_key_id', 'aws_secret_access_key'),
                    REMOVED,
                )
            ),
        )

    def test_the_store_removes_keys_another_profile_uses(self):
        action = decide(
            facts({}, OLD_PAIR, source_users=('admin',)),
            PAIR,
            DecisionOf(Storage.DAEMON),
        )
        assert action.removals == Removals(
            Delete(
                CREDENTIALS_FILE,
                'ci',
                ('aws_access_key_id', 'aws_secret_access_key'),
                REMOVED,
                ((KeysNote.SOURCE_USERS_SERVED, (('admin',),)),),
            )
        )

    @pytest.mark.parametrize(
        'config, credentials',
        [
            # A new profile set up with only its device.
            ({'mfa_serial': DEVICE}, None),
            # An existing profile's device in ~/.aws/credentials.
            ({}, {'mfa_serial': DEVICE, **OLD_PAIR}),
        ],
    )
    def test_the_device_from_either_file(self, config, credentials):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(facts(config, credentials), PAIR, decision_of)
        assert action.device == DEVICE
        assert decision_of.modes[0].mfa_device == DEVICE

    @pytest.mark.parametrize('device', ['', {'a': 'b'}])
    def test_a_device_that_names_none_is_none(self, device):
        action = decide(
            facts({'mfa_serial': device}), PAIR, DecisionOf(Storage.DAEMON)
        )
        assert action == Store('keys.ci')

    def test_file_storage_for_a_pair_is_upstream(self):
        action = decide(facts({}, OLD_PAIR), PAIR, DecisionOf())
        assert action == Upstream()


class TestTemporary:
    def test_daemon_storage_keeps_them_in_files_with_a_note(self):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(NEW, TEMP, decision_of)
        assert action == KeepFiles(
            (KeysNote.TEMPORARY_IN_FILES, ('~/.aws/credentials',))
        )
        assert decision_of.modes == [Mode(kind=Kind.STATIC_KEYS)]

    def test_file_storage_is_upstream(self):
        assert decide(NEW, TEMP, DecisionOf()) == Upstream()


class TestOneKey:
    def test_a_secret_is_stored_with_the_current_key_id(self):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(facts({}, OLD_PAIR), ONE_KEY, decision_of)
        assert action == Store(
            'keys.ci',
            removals=Removals(
                Delete(
                    CREDENTIALS_FILE,
                    'ci',
                    ('aws_access_key_id', 'aws_secret_access_key'),
                    REMOVED,
                )
            ),
            key_id='AKIAOLD',
        )
        assert decision_of.modes == [Mode(kind=Kind.STATIC_KEYS)]

    def test_a_secret_is_stored_with_the_device(self):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(
            facts({}, {'mfa_serial': DEVICE, **OLD_PAIR}),
            ONE_KEY,
            decision_of,
        )
        assert (action.key_id, action.device) == ('AKIAOLD', DEVICE)
        assert decision_of.modes == [
            Mode(kind=Kind.STATIC_KEYS, mfa_device=DEVICE)
        ]

    @pytest.mark.parametrize(
        'credentials',
        [
            # No keys at all.
            None,
            # A key ID with no secret: botocore resolves no pair.
            {'aws_access_key_id': 'AKIAOLD'},
            # A pair with an old-style token: temporary keys.
            {**OLD_PAIR, 'aws_security_token': 'token'},
        ],
    )
    def test_a_secret_without_a_long_term_key_id_refuses(self, credentials):
        action = decide(
            facts({}, credentials), ONE_KEY, DecisionOf(Storage.DAEMON)
        )
        assert action == Refuse(KeysErrorCode.BOTH_KEYS, ('ci',))

    def test_only_a_key_id_refuses(self):
        action = decide(
            facts({}, OLD_PAIR),
            Typed(TypedKind.ONE_KEY, key_id='AKIANEW'),
            DecisionOf(Storage.DAEMON),
        )
        assert action == Refuse(KeysErrorCode.BOTH_KEYS, ('ci',))

    def test_file_storage_is_upstream(self):
        action = decide(facts({}, OLD_PAIR), ONE_KEY, DecisionOf())
        assert action == Upstream()


def default_facts(section, config=None, credentials=None):
    # The default profile, with one config file section, as written.
    return KeyFacts(
        'default',
        config=config,
        credentials=credentials,
        config_headers=1,
        config_section=section,
        files=FILES,
    )


HIDDEN = Refuse(
    KeysErrorCode.DEFAULT_SECTION_HIDDEN, ('~/.aws/config', 'profile default')
)


class TestDefaultKeysInProfileDefault:
    @pytest.mark.parametrize('typed', [PAIR, ONE_KEY])
    def test_daemon_storage_refuses(self, typed):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(
            default_facts('profile default', OLD_PAIR), typed, decision_of
        )
        assert action == HIDDEN
        # Not asked: a yes would only be refused.
        assert [mode.may_ask for mode in decision_of.modes] == [False]

    def test_file_storage_is_upstream(self):
        action = decide(
            default_facts('profile default', OLD_PAIR), PAIR, DecisionOf()
        )
        assert action == Upstream()

    def test_temporary_keys_stay_in_files(self):
        action = decide(
            default_facts('profile default', OLD_PAIR),
            TEMP,
            DecisionOf(Storage.DAEMON),
        )
        assert isinstance(action, KeepFiles)

    @pytest.mark.parametrize(
        'section, config, credentials, removed',
        [
            # [default] gets the write, so the session still reads it.
            ('default', OLD_PAIR, None, (CONFIG_FILE, 'default')),
            # The keys botocore uses are in ~/.aws/credentials [default].
            (
                'profile default',
                {'region': 'us-west-2'},
                OLD_PAIR,
                (CREDENTIALS_FILE, 'default'),
            ),
        ],
    )
    def test_other_layouts_are_stored(
        self, section, config, credentials, removed
    ):
        action = decide(
            default_facts(section, config, credentials),
            PAIR,
            DecisionOf(Storage.DAEMON),
        )
        assert isinstance(action, Store)
        delete = action.removals.delete
        assert (delete.file, delete.section) == removed


class TestDecisionRefusals:
    @pytest.mark.parametrize('typed', [PAIR, TEMP, ONE_KEY])
    def test_a_refused_decision_raises_through(self, typed):
        # Such as credential_storage = daemn: decision_of raises it.
        def decision_of(mode):
            raise ValueError('refused')

        with pytest.raises(ValueError):
            decide(facts({}, OLD_PAIR), typed, decision_of)


POINTERS = {
    'none': {},
    'valid': {'credential_daemon': 'keys.ci'},
    'broken': {'credential_daemon': 'my keys'},
}
OTHER_SOURCES = {'none': {}, 'role': {'credential_process': '/bin/creds'}}
KINDS = {'none': Typed(TypedKind.NONE), 'pair': PAIR, 'temp': TEMP}
KINDS['one_key'] = ONE_KEY


def expected_row(pointer, other, headers, kind, storage):
    """The outcome that should match, in the order keys_action checks."""
    if kind == 'none':
        return 'nothing typed', Upstream
    if pointer == 'broken':
        return 'broken pointer', Refuse
    if pointer == 'none' and other != 'none':
        return 'other source', Upstream
    if headers > 1:
        return 'two sections', Upstream
    if pointer == 'valid':
        return 'pointer', Upstream
    if storage is not Storage.DAEMON:
        return 'storage: files', Upstream
    # A lone secret is paired with OLD_PAIR's key ID.
    return f'storage: daemon, {kind}', {
        'pair': Store,
        'temp': KeepFiles,
        'one_key': Store,
    }[kind]


@pytest.mark.parametrize('storage', [Storage.FILE, Storage.DAEMON])
@pytest.mark.parametrize('kind', sorted(KINDS))
@pytest.mark.parametrize('headers', [1, 2])
@pytest.mark.parametrize('other', sorted(OTHER_SOURCES))
@pytest.mark.parametrize('pointer', sorted(POINTERS))
def test_every_combination_hits_one_row(
    pointer, other, headers, kind, storage
):
    config = {**POINTERS[pointer], **OTHER_SOURCES[other]}
    decision_of = DecisionOf(storage)
    action = decide(
        facts(config, OLD_PAIR, config_headers=headers),
        KINDS[kind],
        decision_of,
    )
    row, outcome = expected_row(pointer, other, headers, kind, storage)
    assert type(action) is outcome, row
    # Only the outcomes that depend on the storage read it, once.
    reads = 1 if row.startswith('storage') else 0
    assert len(decision_of.modes) == reads, row


def section_facts(profile, section, credentials=None):
    # A profile with mfa_serial in one config file section, as written.
    return KeyFacts(
        profile,
        config={'mfa_serial': DEVICE},
        credentials=credentials,
        config_headers=1,
        config_section=section,
        files=FILES,
    )


class TestSectionAwsConfigureWouldNotEdit:
    @pytest.mark.parametrize(
        'profile, section',
        [
            ('default', 'profile default'),
            ('ci', 'profile  ci'),
            ('ci', 'profiles ci'),
            ('my dev', 'profile "my dev"'),
        ],
    )
    def test_a_profile_with_no_keys_is_upstream_with_nothing_asked(
        self, profile, section
    ):
        decision_of = DecisionOf(Storage.DAEMON)
        action = decide(section_facts(profile, section), PAIR, decision_of)
        assert action == Upstream()
        assert decision_of.modes == []

    @pytest.mark.parametrize(
        'profile, section',
        [
            ('default', 'default'),
            ('ci', 'profile ci'),
            ('my dev', "profile 'my dev'"),
        ],
    )
    def test_the_section_aws_configure_writes_is_stored(
        self, profile, section
    ):
        action = decide(
            section_facts(profile, section),
            PAIR,
            DecisionOf(Storage.DAEMON),
        )
        assert isinstance(action, Store)
        assert action.device == DEVICE
