# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace

import pytest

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
from awscli.customizations.credential_daemon.keys.typed import TypedKind
from awscli.customizations.credential_daemon.messages import KeysErrorCode
from awscli.customizations.credential_daemon.names import CLI_TAGS
from awscli.customizations.credential_daemon.secure_credentials import (
    eligibility,
)
from awscli.customizations.credential_daemon.secure_credentials.eligibility import (
    Done,
    Listed,
    Move,
    Outcome,
    ToKeys,
)
from awscli.customizations.credential_daemon.storage.lines import KeysNote
from awscli.customizations.credential_daemon.storage.values import (
    CredentialLocation,
    StorageDecisionSource,
)

FILES = {
    CREDENTIALS_FILE: '~/.aws/credentials',
    CONFIG_FILE: '~/.aws/config',
}
PAIR = {'aws_access_key_id': 'AKIAEXAMPLE', 'aws_secret_access_key': 's'}
POINTER = {'credential_daemon': 'keys.ci'}
CLI_KEYS = SimpleNamespace(source='aws_iam_user', tags=dict(CLI_TAGS))
UNTAGGED_KEYS = SimpleNamespace(source='aws_iam_user', tags={})
SIGN_IN = SimpleNamespace(source='aws_login', tags=dict(CLI_TAGS))
DELETE = Delete(
    CREDENTIALS_FILE,
    'ci',
    ('aws_access_key_id', 'aws_secret_access_key'),
    (KeysNote.REMOVED, ('ci', '~/.aws/credentials [ci]')),
)


class Names:
    def __init__(self, rows=None):
        self._rows = rows or {}

    def row(self, name):
        return self._rows.get(name)

    def users(self, name):
        return ()


def facts(config=None, credentials=None, rows=None, **kwargs):
    kwargs.setdefault('config_headers', 0 if config is None else 1)
    kwargs.setdefault(
        'config_section', None if config is None else 'profile ci'
    )
    return KeyFacts(
        'ci',
        config=config,
        credentials=credentials,
        files=FILES,
        names=Names(rows),
        **kwargs,
    )


def decision(storage=None, source=None, refusal=None, sso_key=None):
    return SimpleNamespace(
        storage=storage,
        source=source,
        refusal=refusal,
        target=SimpleNamespace(sso_without_role_key=sso_key),
    )


UNDECIDED = decision()


class TestCheckFiles:
    def test_unknown_profile(self):
        done = eligibility.check_files(facts(), UNDECIDED, known=False)
        assert done == Done(Outcome.NO_PROFILE, ('ci',))
        assert done.fails

    def test_no_keys_needs_no_daemon(self):
        done = eligibility.check_files(
            facts(credentials={'aws_session_token': 't'}), UNDECIDED
        )
        assert done.outcome is Outcome.NO_KEYS
        assert not done.fails

    def test_broken_pointer_without_keys(self):
        done = eligibility.check_files(
            facts({'credential_daemon': 'my keys'}), UNDECIDED
        )
        assert done.outcome is Outcome.BROKEN_POINTER

    def test_a_pointer_without_keys_needs_the_list(self):
        assert eligibility.check_files(facts(POINTER), UNDECIDED) == Listed()

    def test_two_config_sections(self):
        done = eligibility.check_files(
            facts({}, PAIR, config_headers=2), UNDECIDED
        )
        assert done == Done(Outcome.TWO_SECTIONS, ('~/.aws/config', 'ci'))

    def test_a_split_pair(self):
        done = eligibility.check_files(
            facts(
                {'aws_access_key_id': 'AKIA'},
                {'aws_secret_access_key': 's'},
            ),
            UNDECIDED,
        )
        assert done == Done(
            Outcome.SPLIT_PAIR,
            ('ci', ('~/.aws/credentials [ci]', '~/.aws/config [profile ci]')),
        )

    def test_a_refusal(self):
        refusal = object()
        done = eligibility.check_files(
            facts({}, PAIR), decision(refusal=refusal)
        )
        assert done == Done(Outcome.REFUSED, (refusal,))

    def test_sso_without_role(self):
        done = eligibility.check_files(
            facts({}, PAIR),
            decision(
                CredentialLocation.FILE,
                StorageDecisionSource.SSO_WITHOUT_ROLE,
                sso_key='sso_x',
            ),
        )
        assert done == Done(Outcome.SSO_WITHOUT_ROLE, ('ci', 'sso_x'))

    def test_saved_file_storage(self):
        done = eligibility.check_files(
            facts({}, PAIR),
            decision(CredentialLocation.FILE, StorageDecisionSource.SAVED),
        )
        assert done == Done(Outcome.FILE_STORAGE, ('ci',))

    @pytest.mark.parametrize(
        'storage',
        [
            decision(),
            decision(CredentialLocation.DAEMON, StorageDecisionSource.SAVED),
        ],
    )
    def test_a_pair_needs_the_list(self, storage):
        assert eligibility.check_files(facts({}, PAIR), storage) == Listed()


class TestCheckListed:
    def test_already_the_clis_keys(self):
        done = eligibility.check_listed(
            facts(POINTER, rows={'keys.ci': CLI_KEYS})
        )
        assert done == Done(Outcome.ALREADY, ('ci', 'keys.ci'))
        assert not done.fails

    def test_already_notes_a_pair_left_in_the_files(self):
        done = eligibility.check_listed(
            facts(POINTER, PAIR, rows={'keys.ci': CLI_KEYS})
        )
        assert done.outcome is Outcome.ALREADY
        assert done.notes == (
            (
                KeysNote.UNUSED_LEFT,
                (
                    '~/.aws/credentials [ci]',
                    ('aws_access_key_id', 'aws_secret_access_key'),
                ),
            ),
        )

    def test_a_pointer_to_nothing_without_keys_fails(self):
        done = eligibility.check_listed(facts(POINTER))
        assert done == Done(Outcome.POINTS_AT_NOTHING, ('ci', 'keys.ci'))
        assert done.fails

    def test_a_pointer_to_a_sign_in_without_keys_is_fine(self):
        config = {'credential_daemon': 'login.ci'}
        done = eligibility.check_listed(
            facts(config, rows={'login.ci': SIGN_IN})
        )
        assert done == Done(Outcome.SIGNS_IN, ('ci', 'login.ci'))
        assert not done.fails

    def test_a_pointer_to_another_tools_keys_without_keys(self):
        done = eligibility.check_listed(
            facts(POINTER, rows={'keys.ci': UNTAGGED_KEYS})
        )
        assert done == Done(Outcome.OTHER_KEYS, ('ci', 'keys.ci'))

    def test_a_pointer_to_nothing_with_keys_goes_to_keys(self):
        listed = eligibility.check_listed(facts(POINTER, PAIR))
        assert isinstance(listed, ToKeys)
        assert listed.typed.kind is TypedKind.PAIR

    def test_the_files_pair_as_typed(self):
        listed = eligibility.check_listed(facts({}, PAIR))
        assert (listed.typed.key_id, listed.typed.secret) == (
            'AKIAEXAMPLE',
            's',
        )


class TestOutcomeOf:
    def test_a_store_moves(self):
        f = facts({}, PAIR)
        action = Store('keys.ci', removals=Removals(DELETE))
        assert eligibility.outcome_of(f, action) == Move(
            action, Removals(DELETE), None
        )

    def test_a_store_for_a_profile_without_a_section_adds_one(self):
        move = eligibility.outcome_of(facts(None, PAIR), Store('keys.ci'))
        assert move.added_section == 'profile ci'

    def test_a_store_with_a_device_isnt_moved_yet(self):
        done = eligibility.outcome_of(
            facts({}, PAIR), Store('keys.ci', device='arn:d')
        )
        assert done == Done(Outcome.MFA_NOT_YET, ('ci',))
        assert done.fails

    def test_a_replace_of_a_missing_name_isnt_done_yet(self):
        done = eligibility.outcome_of(
            facts(POINTER, PAIR), Replace('keys.ci', missing=True)
        )
        assert done == Done(Outcome.REPLACE_MISSING_NOT_YET, ('ci', 'keys.ci'))

    def test_temporary_keys(self):
        note = (KeysNote.TEMPORARY_IN_FILES, ('~/.aws/credentials',))
        assert eligibility.outcome_of(
            facts({}, PAIR), KeepFiles(note)
        ) == Done(Outcome.TEMPORARY, ('ci',))
        refuse = Refuse(KeysErrorCode.TEMP_TO_DAEMON, ('ci', 'keys.ci', None))
        assert eligibility.outcome_of(facts(POINTER, PAIR), refuse) == Done(
            Outcome.TEMPORARY, ('ci',)
        )

    def test_a_keys_refusal(self):
        refuse = Refuse(KeysErrorCode.NAME_IN_USE, ('keys.ci',))
        assert eligibility.outcome_of(facts({}, PAIR), refuse) == Done(
            Outcome.KEYS_REFUSED, (refuse, 'ci')
        )

    def test_another_source(self):
        done = eligibility.outcome_of(
            facts({'role_arn': 'arn:r'}, PAIR), Upstream()
        )
        assert done == Done(Outcome.OTHER_SOURCE, ('ci', 'role_arn'))

    @pytest.mark.parametrize(
        'action', [Upstream(), ToFiles('keys.ci'), Replace('keys.ci')]
    )
    def test_anything_else_isnt_moved(self, action):
        done = eligibility.outcome_of(facts({}, PAIR), action)
        assert done == Done(Outcome.CANT_MOVE, ('ci',))
        assert done.fails


class TestRemovalsFor:
    def test_keys_removals_as_they_are(self):
        keep = Keep((KeysNote.UNUSED_LEFT, ('x', ('a',))))
        removals = Removals(DELETE, (keep,))
        action = Store('keys.ci', removals=removals)
        move = eligibility.outcome_of(facts({}, PAIR), action)
        assert move.removals == removals

    def test_a_delete_the_writer_cant_do_is_kept(self):
        keep = Keep((KeysNote.UNUSED_LEFT, ('x', ('a',))))
        action = Store('keys.ci', removals=Removals(DELETE, (keep,)))
        f = facts({}, PAIR, uneditable=frozenset({CREDENTIALS_FILE}))
        assert eligibility.outcome_of(f, action).removals == Removals(
            keeps=(
                Keep((KeysNote.KEPT_UNEDITABLE, ('~/.aws/credentials [ci]',))),
                keep,
            )
        )
