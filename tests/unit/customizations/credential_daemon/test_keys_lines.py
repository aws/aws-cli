# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.keys.actions import Refuse
from awscli.customizations.credential_daemon.messages import (
    KeysErrorCode,
    keys_error,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.lines import KeysNote


class TestKeysNote:
    def test_old_keys_stay(self):
        assert lines.keys_note(
            KeysNote.OLD_KEYS_STAY, ('dev', '~/.aws/credentials [dev]')
        ) == (
            "Note: The old keys for profile 'dev' stay in "
            '~/.aws/credentials [dev].'
        )

    def test_old_keys_stay_removes_control_characters(self):
        text = lines.keys_note(
            KeysNote.OLD_KEYS_STAY, ('d\x1bev', '~/.aws/credentials [dev]')
        )
        assert '\x1b' not in text

    @pytest.mark.parametrize(
        'users, text',
        [
            (('admin',), "profile 'admin' may still use them"),
            (
                ('admin', 'ops'),
                "profiles 'admin' and 'ops' may still use them",
            ),
        ],
    )
    def test_kept_for_source_users(self, users, text):
        assert lines.keys_note(
            KeysNote.KEPT_FOR_SOURCE_USERS,
            ('~/.aws/credentials [dev]', users),
        ) == (
            f'Note: The old keys stay in ~/.aws/credentials [dev]: {text} '
            'through source_profile.'
        )

    def test_unused_pieces(self):
        assert lines.keys_note(
            KeysNote.UNUSED_LEFT,
            (
                '~/.aws/config [profile dev]',
                ('aws_access_key_id', 'aws_secret_access_key'),
            ),
        ) == (
            'Note: ~/.aws/config [profile dev] still has aws_access_key_id '
            "and aws_secret_access_key, which the CLI doesn't use. Remove "
            'them if nothing else uses them.'
        )

    def test_one_unused_piece(self):
        assert lines.keys_note(
            KeysNote.UNUSED_LEFT,
            ('~/.aws/credentials [dev]', ('aws_secret_access_key',)),
        ).endswith('Remove it if nothing else uses it.')

    def test_temporary_in_files(self):
        assert lines.keys_note(
            KeysNote.TEMPORARY_IN_FILES, ('~/.aws/credentials',)
        ) == (
            "Note: The credential daemon doesn't store temporary keys, so "
            "they're in ~/.aws/credentials."
        )

    def test_where_removes_control_characters(self):
        assert lines.keys_where('~/x\x1b', 'd\rev') == '~/x [d ev]'


class TestInstallHint:
    def test_says_available_for_every_profile(self):
        assert lines.keys_install_hint('dev', '~/.aws/credentials') == (
            "Note: the IAM access keys for 'dev' are stored unencrypted in "
            '~/.aws/credentials. A developer preview of the AWS credential '
            'daemon is available (not for production use): aws configure '
            'credential-daemon install'
        )


class TestKeysError:
    def test_both_keys(self):
        refusal = Refuse(KeysErrorCode.BOTH_KEYS, ('dev',))
        assert keys_error(refusal, 'dev') == (
            "To store keys for profile 'dev' in the credential daemon, enter "
            'both the access key ID and the secret access key.'
        )

    def test_broken_pointer_is_the_config_error(self):
        refusal = Refuse(KeysErrorCode.BROKEN_POINTER, ('Bad name.',))
        assert keys_error(refusal, 'dev') == 'Bad name.'
