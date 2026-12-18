# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import os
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
    KeysMove,
    Listed,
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
# No file there: the trial write adds the profile's section.
NO_CONFIG = {CONFIG_FILE: os.path.join(os.path.dirname(__file__), 'no-config')}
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
    kwargs.setdefault('paths', NO_CONFIG)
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


def check_files(facts, decision, known=True, named=True):
    return eligibility.check_files(facts, decision, known=known, named=named)


class TestCheckFiles:
    def test_unknown_profile(self):
        done = check_files(facts(), UNDECIDED, known=False)
        assert done == Done(Outcome.NO_PROFILE, ('ci',))
        assert done.fails

    def test_no_keys_needs_no_daemon(self):
        done = check_files(
            facts(credentials={'aws_session_token': 't'}), UNDECIDED
        )
        assert done.outcome is Outcome.NO_KEYS
        assert not done.fails

    def test_broken_pointer_without_keys(self):
        done = check_files(facts({'credential_daemon': 'my keys'}), UNDECIDED)
        assert done.outcome is Outcome.BROKEN_POINTER

    def test_a_pointer_without_keys_needs_the_list(self):
        assert check_files(facts(POINTER), UNDECIDED) == Listed()

    def test_a_pointer_without_keys_says_nothing_among_many(self):
        # One of every profile: nothing to move, and no daemon call.
        done = check_files(facts(POINTER), UNDECIDED, named=False)
        assert done.outcome is Outcome.NO_KEYS
        assert done.quiet
        assert not done.fails_a_run

    def test_a_pair_among_many_still_needs_the_list(self):
        assert check_files(facts({}, PAIR), UNDECIDED, named=False) == Listed()

    def test_two_config_sections(self):
        done = check_files(facts({}, PAIR, config_headers=2), UNDECIDED)
        assert done == Done(Outcome.TWO_SECTIONS, ('~/.aws/config', 'ci'))

    def test_a_split_pair(self):
        done = check_files(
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
        done = check_files(facts({}, PAIR), decision(refusal=refusal))
        assert done == Done(Outcome.REFUSED, (refusal,))

    def test_sso_without_role(self):
        done = check_files(
            facts({}, PAIR),
            decision(
                CredentialLocation.FILE,
                StorageDecisionSource.SSO_WITHOUT_ROLE,
                sso_key='sso_x',
            ),
        )
        assert done == Done(Outcome.SSO_WITHOUT_ROLE, ('ci', 'sso_x'))

    def test_saved_file_storage(self):
        done = check_files(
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
        assert check_files(facts({}, PAIR), storage) == Listed()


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
        assert eligibility.outcome_of(f, action) == KeysMove(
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

    @pytest.mark.parametrize(
        'text',
        [
            '[profile ci]\nregion = us-west-2\n',
            '[profile ci]\nregion = us-west-2\n[profile y]\n',
            '[default]\nregion = us-west-2',
        ],
        ids=['last-section', 'before-a-header', 'adds-a-section'],
    )
    def test_a_store_whose_setting_reads_back_moves(self, tmp_path, text):
        config = tmp_path / 'config'
        config.write_text(text)
        f = facts({}, PAIR, paths={CONFIG_FILE: str(config)})
        move = eligibility.outcome_of(f, Store('keys.ci'))
        assert isinstance(move, KeysMove)
        assert config.read_text() == text

    @pytest.mark.parametrize(
        'text',
        [
            '[profile ci]\nregion = us-west-2\n  [profile y]\n',
            # The writer's line would repeat an option in another case,
            # which the parser refuses.
            '[profile ci]\nCREDENTIAL_DAEMON = \n',
        ],
        ids=['indented-header', 'unparseable'],
    )
    def test_a_store_whose_setting_wouldnt_read_back(self, tmp_path, text):
        config = tmp_path / 'config'
        config.write_text(text)
        f = facts({}, PAIR, paths={CONFIG_FILE: str(config)})
        assert eligibility.outcome_of(f, Store('keys.ci')) == Done(
            Outcome.SETTING_UNREADABLE, ('ci', '~/.aws/config')
        )
        assert config.read_text() == text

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
        refuse = Refuse(KeysErrorCode.MOVE_BOTH_KEYS, ('ci',))
        assert eligibility.outcome_of(facts({}, PAIR), refuse) == Done(
            Outcome.KEYS_REFUSED, (refuse, 'ci')
        )

    def test_a_name_in_use_names_the_profile(self):
        refuse = Refuse(
            KeysErrorCode.NAME_IN_USE, ('keys.ci', ('other',), None, False)
        )
        assert eligibility.outcome_of(facts({}, PAIR), refuse) == Done(
            Outcome.NAME_IN_USE, ('ci', 'keys.ci', ('other',), False)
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


def refused(code):
    return Done(Outcome.KEYS_REFUSED, (Refuse(code, ('ci', 'login.ci')), 'ci'))


FINE_IN_A_RUN = [
    Outcome.NO_KEYS,
    Outcome.ALREADY,
    Outcome.SIGNS_IN,
    Outcome.OTHER_KEYS,
    Outcome.SSO_WITHOUT_ROLE,
    Outcome.FILE_STORAGE,
    Outcome.OTHER_SOURCE,
    Outcome.TEMPORARY,
    Outcome.MFA_NOT_YET,
]
NEEDS_FIXING = [
    Outcome.NO_PROFILE,
    Outcome.BROKEN_POINTER,
    Outcome.TWO_SECTIONS,
    Outcome.SPLIT_PAIR,
    Outcome.HALF_PAIR,
    Outcome.EMPTY_KEY,
    Outcome.NOT_ONE_VALUE,
    Outcome.SECTION_UNREADABLE,
    Outcome.SETTING_UNREADABLE,
    Outcome.NAME_IN_USE,
    Outcome.REFUSED,
    Outcome.POINTS_AT_NOTHING,
    Outcome.REPLACE_MISSING_NOT_YET,
    Outcome.CANT_MOVE,
]


class TestFailsARun:
    @pytest.mark.parametrize('outcome', FINE_IN_A_RUN)
    def test_fine_as_it_is(self, outcome):
        assert not Done(outcome).fails_a_run

    @pytest.mark.parametrize('outcome', NEEDS_FIXING)
    def test_needs_fixing(self, outcome):
        assert Done(outcome).fails_a_run

    def test_every_outcome_is_in_one_group(self):
        # KEYS_REFUSED depends on its error code: see the tests below.
        groups = [FINE_IN_A_RUN, NEEDS_FIXING, [Outcome.KEYS_REFUSED]]
        assert sorted(o.name for group in groups for o in group) == sorted(
            o.name for o in Outcome
        )

    @pytest.mark.parametrize(
        'code',
        [
            KeysErrorCode.DAEMON_SETTING_NOT_KEYS,
            KeysErrorCode.DAEMON_SETTING_OTHER_KEYS,
        ],
    )
    def test_a_pointer_elsewhere_with_keys_is_fine(self, code):
        assert not refused(code).fails_a_run
        assert refused(code).fails

    def test_another_keys_refusal_needs_fixing(self):
        assert refused(KeysErrorCode.MOVE_BOTH_KEYS).fails_a_run

    def test_only_no_keys_is_quiet(self):
        assert Done(Outcome.NO_KEYS).quiet
        assert not Done(Outcome.TEMPORARY).quiet


class TestExitFor:
    def test_every_profile_moved(self):
        assert eligibility.exit_for([], [0, 0]) == 0

    def test_fine_profiles_dont_fail(self):
        assert eligibility.exit_for([Done(Outcome.TEMPORARY)], [0]) == 0

    def test_a_profile_to_fix_fails(self):
        assert eligibility.exit_for([Done(Outcome.SPLIT_PAIR)], [0, 1]) == 253

    def test_a_move_that_failed_fails(self):
        assert eligibility.exit_for([], [0, 253, 1]) == 253

    def test_a_removal_left(self):
        assert eligibility.exit_for([Done(Outcome.TEMPORARY)], [1, 0]) == 1

    def test_nothing_tried(self):
        assert eligibility.exit_for([Done(Outcome.NO_KEYS)], []) == 0
