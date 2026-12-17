# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace

import pytest

from awscli.customizations.credential_daemon.keys import actions
from awscli.customizations.credential_daemon.keys.actions import (
    KeepFiles,
    Refuse,
    Replace,
    Store,
    ToFiles,
    Upstream,
)
from awscli.customizations.credential_daemon.keys.deletion import (
    Delete,
    Keep,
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
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.credential_daemon.storage.lines import KeysNote
from awscli.customizations.credential_daemon.storage.values import (
    CredentialLocation,
    StorageContext,
    StorageDecisionSource,
    StorageQuestionKind,
)

DEVICE = 'arn:aws:iam::111122223333:mfa/ci'
PAIR = Typed(TypedKind.PAIR, 'AKIAEXAMPLE', 'secret', files_complete=True)
TEMP = Typed(
    TypedKind.TEMP, 'ASIAEXAMPLE', 'secret', 'token', files_complete=True
)
ONE_KEY = Typed(TypedKind.ONE_KEY, secret='secret')
FILES = {
    CREDENTIALS_FILE: '~/.aws/credentials',
    CONFIG_FILE: '~/.aws/config',
}
OLD_PAIR = {'aws_access_key_id': 'AKIAOLD', 'aws_secret_access_key': 'old'}
REMOVED = (KeysNote.REMOVED, ('ci', '~/.aws/credentials [ci]'))


CLI_KEYS = SimpleNamespace(source='aws_iam_user', tags=dict(CLI_TAGS))
UNTAGGED_KEYS = SimpleNamespace(source='aws_iam_user', tags={})
SIGN_IN = SimpleNamespace(source='aws_login', tags=dict(CLI_TAGS))


class Names:
    """The credential daemon's rows by name, and the other profiles that
    name each; counts the row reads."""

    def __init__(self, rows=None, users=None):
        self._rows = rows or {}
        self._users = users or {}
        self.row_reads = 0

    def row(self, name):
        self.row_reads += 1
        return self._rows.get(name)

    def users(self, name):
        return tuple(self._users.get(name, ()))


def facts(config=None, credentials=None, **kwargs):
    kwargs.setdefault('names', Names())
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
    # As the commands run them: keys_context, the decision for its context (if
    # any), then keys_action with that choice.
    context = actions.keys_context(facts, typed, **kwargs)
    choice = None if context is None else decision_of(context)
    return actions.keys_action(facts, typed, choice, **kwargs)


# A decision_of that gives storage and keeps each context.
class DecisionOf:
    def __init__(
        self,
        storage=CredentialLocation.FILE,
        source=StorageDecisionSource.SAVED,
    ):
        self._storage = storage
        self._source = source
        self.contexts = []

    def __call__(self, context):
        self.contexts.append(context)
        return SimpleNamespace(storage=self._storage, source=self._source)


def keys_context(device=None, replaces=None, source_users=()):
    return StorageContext(
        kind=StorageQuestionKind.STATIC_KEYS,
        may_ask=True,
        mfa_device=device,
        replaces_file_keys=replaces,
        source_users=source_users,
    )


class TestNothingTyped:
    def test_nothing_typed_is_upstream_with_no_decision(self):
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(
            facts({'credential_daemon': 'my keys'}),
            Typed(TypedKind.NONE),
            decision_of,
        )
        assert action == Upstream()
        assert decision_of.contexts == []


class TestBrokenDaemonSetting:
    @pytest.mark.parametrize('typed', [PAIR, TEMP, ONE_KEY])
    def test_a_broken_daemon_setting_refuses_with_the_config_error(
        self, typed
    ):
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(
            facts({'credential_daemon': 'my keys'}), typed, decision_of
        )
        assert isinstance(action, Refuse)
        assert action.code is KeysErrorCode.BROKEN_DAEMON_SETTING
        (message,) = action.args
        assert 'my keys' in message
        assert decision_of.contexts == []

    def test_a_daemon_setting_next_to_role_arn_refuses(self):
        action = decide(
            facts({'credential_daemon': 'keys.ci', 'role_arn': 'arn'}),
            PAIR,
            DecisionOf(),
        )
        assert action.code is KeysErrorCode.BROKEN_DAEMON_SETTING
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
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(facts(config), typed, decision_of)
        assert action == Upstream()
        assert decision_of.contexts == []

    def test_another_source_in_the_credentials_file_too(self):
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(
            facts({}, {'credential_process': '/bin/creds'}), PAIR, decision_of
        )
        assert action == Upstream()
        assert decision_of.contexts == []

    def test_an_sso_profile_without_a_role_isnt_another_source(self):
        # Tools use its keys in the files, so the storage decides.
        decision_of = DecisionOf(CredentialLocation.FILE)
        action = decide(facts({'sso_session': 'acme'}), PAIR, decision_of)
        assert action == Upstream()
        assert len(decision_of.contexts) == 1


class TestTwoSections:
    def test_two_sections_are_upstream_with_no_decision(self):
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(
            facts({'mfa_serial': DEVICE}, config_headers=2),
            PAIR,
            decision_of,
        )
        assert action == Upstream()
        assert decision_of.contexts == []


class TestValidDaemonSetting:
    DAEMON_SETTING = {'credential_daemon': 'keys.ci'}

    @pytest.mark.parametrize('typed', [PAIR, TEMP])
    def test_file_storage_moves_back_with_no_daemon_call(self, typed):
        names = Names({'keys.ci': CLI_KEYS})
        decision_of = DecisionOf(CredentialLocation.FILE)
        action = decide(
            facts(self.DAEMON_SETTING, names=names), typed, decision_of
        )
        assert action == ToFiles('keys.ci')
        assert names.row_reads == 0
        assert decision_of.contexts == [
            StorageContext(kind=StorageQuestionKind.STATIC_KEYS)
        ]

    def test_file_storage_with_one_key_is_refused(self):
        decision_of = DecisionOf(CredentialLocation.FILE)
        action = decide(facts(self.DAEMON_SETTING), ONE_KEY, decision_of)
        assert action == Refuse(KeysErrorCode.MOVE_BOTH_KEYS, ('ci',))

    def test_a_pair_replaces_the_clis_keys(self):
        names = Names({'keys.ci': CLI_KEYS})
        action = decide(
            facts(self.DAEMON_SETTING, OLD_PAIR, names=names),
            PAIR,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Replace('keys.ci')
        assert names.row_reads == 1

    def test_other_profiles_that_name_it_are_kept(self):
        names = Names({'keys.ci': CLI_KEYS}, {'keys.ci': ['ops']})
        action = decide(
            facts(self.DAEMON_SETTING, names=names),
            PAIR,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Replace('keys.ci', users=('ops',))

    def test_the_replace_has_the_device(self):
        action = decide(
            facts(
                {**self.DAEMON_SETTING, 'mfa_serial': DEVICE},
                names=Names({'keys.ci': CLI_KEYS}),
            ),
            PAIR,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Replace('keys.ci', DEVICE)

    def test_a_missing_name_is_stored_and_keeps_the_file_keys(self):
        action = decide(
            facts(self.DAEMON_SETTING, OLD_PAIR),
            PAIR,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Replace(
            'keys.ci',
            removals=Removals(
                keeps=(
                    Keep(
                        (
                            KeysNote.UNUSED_LEFT,
                            (
                                '~/.aws/credentials [ci]',
                                (
                                    'aws_access_key_id',
                                    'aws_secret_access_key',
                                ),
                            ),
                        )
                    ),
                )
            ),
            missing=True,
        )

    @pytest.mark.parametrize(
        'row, code',
        [
            (SIGN_IN, KeysErrorCode.DAEMON_SETTING_NOT_KEYS),
            (UNTAGGED_KEYS, KeysErrorCode.DAEMON_SETTING_OTHER_KEYS),
        ],
    )
    @pytest.mark.parametrize('typed', [PAIR, TEMP, ONE_KEY])
    def test_only_the_clis_keys_are_replaced(self, row, code, typed):
        action = decide(
            facts(self.DAEMON_SETTING, names=Names({'keys.ci': row})),
            typed,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Refuse(code, ('ci', 'keys.ci'))

    @pytest.mark.parametrize(
        'source, credentials, set_in',
        [
            (StorageDecisionSource.SAVED, None, None),
            (StorageDecisionSource.ENV, None, 'env'),
            (
                StorageDecisionSource.SAVED,
                {'credential_storage': 'daemon'},
                '~/.aws/credentials [ci]',
            ),
        ],
    )
    def test_temporary_keys_are_refused(self, source, credentials, set_in):
        action = decide(
            facts(
                self.DAEMON_SETTING,
                credentials,
                names=Names({'keys.ci': CLI_KEYS}),
            ),
            TEMP,
            DecisionOf(CredentialLocation.DAEMON, source),
        )
        assert action == Refuse(
            KeysErrorCode.TEMP_TO_DAEMON, ('ci', 'keys.ci', set_in)
        )

    def test_one_key_is_refused(self):
        action = decide(
            facts(self.DAEMON_SETTING, names=Names({'keys.ci': CLI_KEYS})),
            ONE_KEY,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Refuse(KeysErrorCode.BOTH_KEYS, ('ci',))

    def test_an_sso_profile_without_a_role_ignores_its_daemon_setting(self):
        # Tools skip credential_daemon for it, so the storage decides.
        decision_of = DecisionOf(CredentialLocation.FILE)
        action = decide(
            facts({'sso_session': 'acme', 'credential_daemon': 'sso.acme'}),
            PAIR,
            decision_of,
        )
        assert action == Upstream()
        assert len(decision_of.contexts) == 1


class TestPair:
    def test_a_pair_asks_with_no_removal_for_a_new_profile(self):
        decision_of = DecisionOf(CredentialLocation.FILE)
        assert decide(NEW, PAIR, decision_of) == Upstream()
        assert decision_of.contexts == [keys_context()]

    def test_the_question_names_the_keys_a_yes_removes(self):
        decision_of = DecisionOf(CredentialLocation.FILE)
        decide(facts({}, OLD_PAIR), PAIR, decision_of)
        assert decision_of.contexts == [
            keys_context(replaces='~/.aws/credentials [ci]')
        ]

    def test_the_question_names_the_profiles_that_use_them_too(self):
        decision_of = DecisionOf(CredentialLocation.FILE)
        decide(facts({}, OLD_PAIR, source_users=('admin',)), PAIR, decision_of)
        assert decision_of.contexts == [
            keys_context(
                replaces='~/.aws/credentials [ci]', source_users=('admin',)
            )
        ]

    def test_a_new_profile_is_stored_under_its_keys_name(self):
        action = decide(NEW, PAIR, DecisionOf(CredentialLocation.DAEMON))
        assert action == Store('keys.ci')

    def test_an_existing_profile_is_stored_and_plans_the_removal(self):
        action = decide(
            facts({'region': 'us-west-2'}, OLD_PAIR),
            PAIR,
            DecisionOf(CredentialLocation.DAEMON),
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
            DecisionOf(CredentialLocation.DAEMON),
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
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(facts(config, credentials), PAIR, decision_of)
        assert action.device == DEVICE
        assert decision_of.contexts[0].mfa_device == DEVICE

    @pytest.mark.parametrize('device', ['', {'a': 'b'}])
    def test_a_device_that_names_none_is_none(self, device):
        action = decide(
            facts({'mfa_serial': device}),
            PAIR,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Store('keys.ci')

    def test_file_storage_for_a_pair_is_upstream(self):
        action = decide(facts({}, OLD_PAIR), PAIR, DecisionOf())
        assert action == Upstream()


class TestTakenName:
    def test_the_clis_keys_no_profile_names_are_replaced(self):
        action = decide(
            facts(names=Names({'keys.ci': CLI_KEYS})),
            PAIR,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Store('keys.ci', replaces=True)

    @pytest.mark.parametrize('row', [UNTAGGED_KEYS, SIGN_IN])
    def test_anything_else_is_refused(self, row):
        action = decide(
            facts(names=Names({'keys.ci': row})),
            PAIR,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Refuse(
            KeysErrorCode.NAME_IN_USE, ('keys.ci', (), None, True)
        )

    @pytest.mark.parametrize('rows', [{}, {'keys.ci': CLI_KEYS}])
    def test_a_name_another_profile_uses_is_refused(self, rows):
        names = Names(rows, {'keys.ci': ['dev']})
        action = decide(
            facts({'mfa_serial': DEVICE}, names=names),
            PAIR,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Refuse(
            KeysErrorCode.NAME_IN_USE,
            ('keys.ci', ('dev',), DEVICE, bool(rows)),
        )

    def test_a_lone_secret_replaces_too(self):
        action = decide(
            facts({}, OLD_PAIR, names=Names({'keys.ci': CLI_KEYS})),
            ONE_KEY,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action.replaces
        assert action.key_id == 'AKIAOLD'


class TestTemporary:
    def test_daemon_storage_keeps_them_in_files_with_a_note(self):
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(NEW, TEMP, decision_of)
        assert action == KeepFiles(
            (KeysNote.TEMPORARY_IN_FILES, ('~/.aws/credentials',))
        )
        assert decision_of.contexts == [
            StorageContext(kind=StorageQuestionKind.STATIC_KEYS)
        ]

    def test_file_storage_is_upstream(self):
        assert decide(NEW, TEMP, DecisionOf()) == Upstream()


class TestOneKey:
    def test_a_secret_is_stored_with_the_current_key_id(self):
        decision_of = DecisionOf(CredentialLocation.DAEMON)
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
        assert decision_of.contexts == [
            StorageContext(kind=StorageQuestionKind.STATIC_KEYS)
        ]

    def test_a_secret_is_stored_with_the_device(self):
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(
            facts({}, {'mfa_serial': DEVICE, **OLD_PAIR}),
            ONE_KEY,
            decision_of,
        )
        assert (action.key_id, action.device) == ('AKIAOLD', DEVICE)
        assert decision_of.contexts == [
            StorageContext(
                kind=StorageQuestionKind.STATIC_KEYS, mfa_device=DEVICE
            )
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
            facts({}, credentials),
            ONE_KEY,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Refuse(KeysErrorCode.BOTH_KEYS, ('ci',))

    def test_only_a_key_id_refuses(self):
        action = decide(
            facts({}, OLD_PAIR),
            Typed(TypedKind.ONE_KEY, key_id='AKIANEW'),
            DecisionOf(CredentialLocation.DAEMON),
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
        names=Names(),
    )


HIDDEN = Refuse(
    KeysErrorCode.DEFAULT_SECTION_HIDDEN, ('~/.aws/config', 'profile default')
)


class TestDefaultKeysInProfileDefault:
    @pytest.mark.parametrize('typed', [PAIR, ONE_KEY])
    def test_daemon_storage_refuses(self, typed):
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(
            default_facts('profile default', OLD_PAIR), typed, decision_of
        )
        assert action == HIDDEN
        # Not asked: a yes would only be refused.
        assert [context.may_ask for context in decision_of.contexts] == [False]

    def test_file_storage_is_upstream(self):
        action = decide(
            default_facts('profile default', OLD_PAIR), PAIR, DecisionOf()
        )
        assert action == Upstream()

    def test_keys_in_the_credentials_file_are_upstream(self):
        # A store would add [default] after [profile default]
        # (section_keeps_files).
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(
            default_facts('profile default', {'region': 'x'}, OLD_PAIR),
            PAIR,
            decision_of,
        )
        assert action == Upstream()
        assert decision_of.contexts == []

    def test_temporary_keys_stay_in_files(self):
        action = decide(
            default_facts('profile default', OLD_PAIR),
            TEMP,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert isinstance(action, KeepFiles)

    @pytest.mark.parametrize(
        'section, config, credentials, removed',
        [
            # [default] gets the write, so the session still reads it.
            ('default', OLD_PAIR, None, (CONFIG_FILE, 'default')),
            ('default', {}, OLD_PAIR, (CREDENTIALS_FILE, 'default')),
        ],
    )
    def test_other_layouts_are_stored(
        self, section, config, credentials, removed
    ):
        action = decide(
            default_facts(section, config, credentials),
            PAIR,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert isinstance(action, Store)
        delete = action.removals.delete
        assert (delete.file, delete.section) == removed


class TestDecisionRefusals:
    @pytest.mark.parametrize('typed', [PAIR, TEMP, ONE_KEY])
    def test_a_refused_decision_raises_through(self, typed):
        # Such as credential_storage = daemn: decision_of raises it.
        def decision_of(context):
            raise ValueError('refused')

        with pytest.raises(ValueError):
            decide(facts({}, OLD_PAIR), typed, decision_of)


DAEMON_SETTINGS = {
    'none': {},
    'valid': {'credential_daemon': 'keys.ci'},
    'broken': {'credential_daemon': 'my keys'},
}
OTHER_SOURCES = {'none': {}, 'role': {'credential_process': '/bin/creds'}}
KINDS = {'none': Typed(TypedKind.NONE), 'pair': PAIR, 'temp': TEMP}
KINDS['one_key'] = ONE_KEY


def expected_row(daemon_setting, other, headers, kind, storage):
    """The outcome that should match, in the order keys_action checks."""
    if kind == 'none':
        return 'nothing typed', Upstream
    if daemon_setting == 'broken':
        return 'broken daemon setting', Refuse
    if daemon_setting == 'none' and other != 'none':
        return 'other source', Upstream
    if headers > 1:
        return 'two sections', Upstream
    if daemon_setting == 'valid' and storage is not CredentialLocation.DAEMON:
        return 'storage: files, daemon setting', {
            'pair': ToFiles,
            'temp': ToFiles,
            'one_key': Refuse,
        }[kind]
    if daemon_setting == 'valid':
        # The fake has no keys.ci, so a pair stores it.
        return f'storage: daemon, daemon setting, {kind}', {
            'pair': Replace,
            'temp': Refuse,
            'one_key': Refuse,
        }[kind]
    if storage is not CredentialLocation.DAEMON:
        return 'storage: files', Upstream
    # A lone secret is paired with OLD_PAIR's key ID.
    return f'storage: daemon, {kind}', {
        'pair': Store,
        'temp': KeepFiles,
        'one_key': Store,
    }[kind]


@pytest.mark.parametrize(
    'storage', [CredentialLocation.FILE, CredentialLocation.DAEMON]
)
@pytest.mark.parametrize('kind', sorted(KINDS))
@pytest.mark.parametrize('headers', [1, 2])
@pytest.mark.parametrize('other', sorted(OTHER_SOURCES))
@pytest.mark.parametrize('daemon_setting', sorted(DAEMON_SETTINGS))
def test_every_combination_hits_one_row(
    daemon_setting, other, headers, kind, storage
):
    config = {**DAEMON_SETTINGS[daemon_setting], **OTHER_SOURCES[other]}
    decision_of = DecisionOf(storage)
    action = decide(
        facts(config, OLD_PAIR, config_headers=headers),
        KINDS[kind],
        decision_of,
    )
    row, outcome = expected_row(daemon_setting, other, headers, kind, storage)
    assert type(action) is outcome, row
    # Only the outcomes that depend on the storage read it, once.
    reads = 1 if row.startswith('storage') else 0
    assert len(decision_of.contexts) == reads, row


def section_facts(profile, section, credentials=None):
    # A profile with mfa_serial in one config file section, as written.
    return KeyFacts(
        profile,
        config={'mfa_serial': DEVICE},
        credentials=credentials,
        config_headers=1,
        config_section=section,
        files=FILES,
        names=Names(),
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
    @pytest.mark.parametrize('credentials', [None, OLD_PAIR])
    def test_a_pair_is_upstream_with_nothing_asked(
        self, profile, section, credentials
    ):
        decision_of = DecisionOf(CredentialLocation.DAEMON)
        action = decide(
            section_facts(profile, section, credentials), PAIR, decision_of
        )
        assert action == Upstream()
        assert decision_of.contexts == []

    @pytest.mark.parametrize(
        'profile, section',
        [('ci', 'profile  ci'), ('my dev', 'profile "my dev"')],
    )
    @pytest.mark.parametrize('credentials', [None, OLD_PAIR])
    def test_one_key_is_upstream(self, profile, section, credentials):
        action = decide(
            section_facts(profile, section, credentials),
            ONE_KEY,
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert action == Upstream()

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
            DecisionOf(CredentialLocation.DAEMON),
        )
        assert isinstance(action, Store)
        assert action.device == DEVICE
