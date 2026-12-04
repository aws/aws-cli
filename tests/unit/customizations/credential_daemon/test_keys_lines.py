# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.keys.actions import Refuse
from awscli.customizations.credential_daemon.messages import (
    KeysErrorCode,
    keys_error,
    keys_not_removed_error,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.decide import (
    Decision,
    StorageTarget,
)
from awscli.customizations.credential_daemon.storage.lines import (
    KeysNote,
    keys_note,
    keys_replaced_line,
)
from awscli.customizations.credential_daemon.storage.values import (
    Kind,
    Mode,
    Section,
    SectionKind,
)

DEVICE = 'arn:aws:iam::111122223333:mfa/dev'
TARGET = StorageTarget(
    profile='dev',
    answer_section=Section(SectionKind.PROFILE, 'dev'),
    env_raw=None,
    saved_raw=None,
    where='profile "dev"',
    own_key=False,
)


def question(**mode):
    decision = Decision(
        TARGET, Mode(kind=Kind.STATIC_KEYS, may_ask=True, **mode)
    )
    return lines.question(decision, '~/.aws/credentials')


class TestQuestion:
    def test_names_the_keys_a_yes_removes(self):
        assert question(replaces_file_keys='~/.aws/credentials [dev]') == (
            'Store these keys in the credential daemon instead of '
            '~/.aws/credentials?\n'
            'Programs will get temporary credentials, so some things stop '
            'working (IAM calls without MFA, long presigned URLs).\n'
            'The keys for this profile in ~/.aws/credentials [dev] will be '
            'removed.\n'
            "Older AWS SDKs can't use this profile (see docs for a "
            'workaround). [Y/n] '
        )

    def test_the_removal_line_goes_before_the_mfa_line(self):
        text = question(
            replaces_file_keys='~/.aws/credentials [dev]', mfa_device=DEVICE
        )
        assert text.index('will be removed') < text.index('MFA device')

    def test_no_removal_line_when_nothing_is_removed(self):
        assert 'removed' not in question()

    def test_control_characters_are_removed(self):
        text = question(replaces_file_keys='~/.aws/credentials [d\x1b[2Jev]')
        assert '\x1b' not in text


class TestKeysNote:
    def test_removed(self):
        assert lines.keys_note(
            KeysNote.REMOVED, ('dev', '~/.aws/credentials [dev]')
        ) == (
            "Removed the old keys for profile 'dev' from "
            '~/.aws/credentials [dev].'
        )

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

    def test_keys_not_removed(self):
        assert keys_not_removed_error(
            '~/.aws/credentials [dev]', PermissionError('Permission denied')
        ) == (
            "The old keys in ~/.aws/credentials [dev] couldn't be removed: "
            'Permission denied. Remove them from that section yourself.'
        )


class TestReplacedLine:
    def test_without_a_device(self):
        assert keys_replaced_line('dev', None) == (
            "Replaced the keys for profile 'dev' in the credential daemon."
        )

    def test_with_a_device(self):
        assert keys_replaced_line("my dev", 'arn:aws:iam::1:mfa/d') == (
            "Replaced the keys for profile 'my dev' in the credential daemon "
            'with MFA device arn:aws:iam::1:mfa/d.\n'
            "To start an MFA session: aws configure mfa-login --profile "
            f"{compat_shell_quote('my dev')}"
        )


class TestMoveLines:
    def test_moved(self):
        assert keys_note(
            KeysNote.MOVED_TO_FILES, ('dev', '~/.aws/credentials')
        ) == (
            "Moved profile 'dev' to files: its keys are in "
            '~/.aws/credentials.'
        )

    def test_stays_for_two_profiles(self):
        assert keys_note(
            KeysNote.STAYS_FOR_USERS, ('keys.dev', ('ci', 'ops'))
        ) == (
            "Note: keys.dev stays in the credential daemon: profiles 'ci' "
            "and 'ops' still use it."
        )

    def test_names_lose_control_characters(self):
        assert keys_note(
            KeysNote.REMOVED_FROM_DAEMON, ('keys.dev\x1b[2J',)
        ) == ('Removed keys.dev[2J from the credential daemon.')
