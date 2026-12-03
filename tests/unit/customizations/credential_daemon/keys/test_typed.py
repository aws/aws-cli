# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.keys.profile_keys import (
    KeysAt,
    KeySection,
)
from awscli.customizations.credential_daemon.keys.typed import (
    CONFIGURE,
    IMPORT,
    Typed,
    TypedKind,
    from_files,
    typed_from,
)

KEY_ID = 'AKIAIOSFODNN7EXAMPLE'
TEMP_KEY_ID = 'ASIAIOSFODNN7EXAMPLE'
SECRET = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
NOTHING = KeySection()


def typed(new_values, section=NOTHING):
    return typed_from(CONFIGURE, new_values, section)


class TestTypedFrom:
    @pytest.mark.parametrize(
        'new_values', [{}, {'region': 'us-west-2', 'output': 'json'}]
    )
    def test_no_key_name_is_none(self, new_values):
        assert typed(new_values) == Typed(TypedKind.NONE)

    def test_a_long_term_id_and_secret_are_a_pair(self):
        result = typed(
            {
                'aws_access_key_id': KEY_ID,
                'aws_secret_access_key': SECRET,
                'region': 'us-west-2',
            }
        )
        assert result == Typed(
            TypedKind.PAIR, KEY_ID, SECRET, files_complete=True
        )

    def test_a_removed_token_still_leaves_a_pair(self):
        # aws configure sets the old token to None for a long-term ID.
        result = typed(
            {
                'aws_access_key_id': KEY_ID,
                'aws_secret_access_key': SECRET,
                'aws_session_token': None,
            },
            KeySection(TEMP_KEY_ID, 'old-token'),
        )
        assert result.kind is TypedKind.PAIR
        assert not result.temporary

    @pytest.mark.parametrize(
        'new_values,section',
        [
            (
                {
                    'aws_access_key_id': TEMP_KEY_ID,
                    'aws_secret_access_key': SECRET,
                },
                NOTHING,
            ),
            (
                {
                    'aws_access_key_id': KEY_ID,
                    'aws_secret_access_key': SECRET,
                    'aws_session_token': 'token',
                },
                NOTHING,
            ),
            ({'aws_secret_access_key': SECRET}, KeySection(TEMP_KEY_ID)),
            ({'aws_secret_access_key': SECRET}, KeySection(KEY_ID, 'token')),
            ({'aws_session_token': 'token'}, NOTHING),
        ],
    )
    def test_temporary_keys_once_written_are_temp(self, new_values, section):
        result = typed(new_values, section)
        assert result.kind is TypedKind.TEMP
        assert result.temporary

    @pytest.mark.parametrize(
        'new_values',
        [
            {
                'aws_access_key_id': TEMP_KEY_ID,
                'aws_secret_access_key': SECRET,
            },
            {
                'aws_access_key_id': KEY_ID,
                'aws_secret_access_key': SECRET,
                'aws_session_token': 'token',
            },
        ],
    )
    def test_temporary_keys_typed_as_a_pair_complete_the_files(
        self, new_values
    ):
        assert typed(new_values).files_complete

    @pytest.mark.parametrize(
        'new_values,section',
        [
            ({'aws_secret_access_key': SECRET}, KeySection(TEMP_KEY_ID)),
            ({'aws_secret_access_key': SECRET}, KeySection(KEY_ID, 'token')),
            ({'aws_session_token': 'token'}, NOTHING),
            ({'aws_access_key_id': TEMP_KEY_ID}, NOTHING),
        ],
    )
    def test_temporary_keys_without_a_typed_pair_dont_complete_the_files(
        self, new_values, section
    ):
        # Such as only a new session token: the run leaves no pair it
        # typed, though the profile's keys are temporary once written.
        result = typed(new_values, section)
        assert result.kind is TypedKind.TEMP
        assert not result.files_complete

    @pytest.mark.parametrize(
        'new_values,section',
        [
            ({'aws_access_key_id': KEY_ID}, NOTHING),
            ({'aws_secret_access_key': SECRET}, NOTHING),
            ({'aws_secret_access_key': SECRET}, KeySection(KEY_ID)),
            (
                {'aws_access_key_id': '', 'aws_secret_access_key': SECRET},
                NOTHING,
            ),
        ],
    )
    def test_one_long_term_key_is_one_key(self, new_values, section):
        result = typed(new_values, section)
        assert result.kind is TypedKind.ONE_KEY
        assert not result.temporary
        assert not result.files_complete

    def test_a_typed_id_wins_over_the_profiles(self):
        result = typed({'aws_access_key_id': KEY_ID}, KeySection(TEMP_KEY_ID))
        assert not result.temporary

    def test_no_key_typed_still_says_if_the_profiles_keys_are_temporary(
        self,
    ):
        assert typed({'region': 'us-west-2'}, KeySection(TEMP_KEY_ID)) == (
            Typed(TypedKind.NONE, temporary=True)
        )

    def test_another_command_is_refused(self):
        with pytest.raises(ValueError):
            typed_from('set', {}, NOTHING)

    def test_an_import_row_is_a_pair(self):
        assert typed_from(
            IMPORT,
            {'aws_access_key_id': KEY_ID, 'aws_secret_access_key': SECRET},
            KeySection(token='old'),
        ) == Typed(
            TypedKind.PAIR,
            key_id=KEY_ID,
            secret=SECRET,
            files_complete=True,
            temporary=True,
        )

    def test_an_import_row_with_a_temporary_key_id(self):
        result = typed_from(
            IMPORT,
            {
                'aws_access_key_id': TEMP_KEY_ID,
                'aws_secret_access_key': SECRET,
            },
            NOTHING,
        )
        assert result.kind is TypedKind.TEMP


class TestFromFiles:
    def test_a_long_term_pair(self):
        pair = KeysAt(
            'credentials_file',
            'ci',
            {'aws_access_key_id': 'AKIAX', 'aws_secret_access_key': 's'},
        )
        assert from_files(pair) == Typed(
            TypedKind.PAIR, 'AKIAX', 's', files_complete=True
        )

    @pytest.mark.parametrize(
        'token_key', ['aws_session_token', 'aws_security_token']
    )
    def test_a_pair_with_a_token_is_temporary(self, token_key):
        pair = KeysAt(
            'credentials_file',
            'ci',
            {
                'aws_access_key_id': 'AKIAX',
                'aws_secret_access_key': 's',
                token_key: 't',
            },
        )
        assert from_files(pair) == Typed(
            TypedKind.TEMP, 'AKIAX', 's', 't', True, True
        )
