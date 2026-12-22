# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.messages import (
    UNEDITABLE_SECTION_REASON,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.lines import (
    OLDER_SDKS_URL,
    KeysNote,
)


class TestKeptUneditable:
    def test_note(self):
        assert lines.keys_note(
            KeysNote.KEPT_UNEDITABLE, ('~/.aws/credentials [ci]',)
        ) == (
            'Note: The old keys stay in ~/.aws/credentials [ci]: the AWS CLI '
            "can't edit that section as it's written. Remove them yourself "
            "once you've checked the profile works."
        )


class TestPlanLines:
    def test_removed(self):
        assert lines.secure_keys_line(
            'ci', '~/.aws/credentials [ci]', removed=True
        ) == (
            '  ci: keys move into the credential daemon and are removed from '
            '~/.aws/credentials [ci].'
        )

    def test_kept_uneditable(self):
        assert lines.secure_keys_line(
            'ci',
            '~/.aws/credentials [ci]',
            removed=False,
            kept_because=UNEDITABLE_SECTION_REASON,
        ) == (
            '  ci: keys move into the credential daemon; they stay in '
            "~/.aws/credentials [ci]: the AWS CLI can't edit that section as "
            "it's written."
        )

    @pytest.mark.parametrize(
        'users, text',
        [
            (
                ('dev',),
                "Profile 'dev' uses these keys through source_profile "
                'and will get them',
            ),
            (
                ('dev', 'ops'),
                "Profiles 'dev' and 'ops' use these keys "
                'through source_profile and will get them',
            ),
        ],
    )
    def test_source_users(self, users, text):
        assert lines.secure_source_users_line(users) == (
            f'  {text} from the credential daemon too.'
        )

    @pytest.mark.parametrize(
        'count, subject', [(1, 'this profile'), (2, 'these profiles')]
    )
    def test_warning_as_the_storage_question_says_it(self, count, subject):
        assert lines.secure_warning(count) == (
            'Programs will get temporary credentials instead of these keys, '
            'so IAM calls without MFA fail and presigned URLs expire with '
            'the temporary credentials.\n'
            f"Older AWS SDKs can't use {subject}: they don't read the "
            f'credential daemon. For a workaround, see {OLDER_SDKS_URL}'
        )

    def test_control_characters_are_removed(self):
        assert lines.secure_moved_line('c\x1bi', '~/.aws/config') == (
            "Moved profile 'ci' to the credential daemon."
        )


class TestManyProfiles:
    def test_question_for_one(self):
        assert lines.secure_question(['ci']) == (
            "Move profile 'ci' into the credential daemon?"
        )

    def test_question_for_many(self):
        assert lines.secure_question(['ci', 'ci2']) == (
            'Move 2 profiles into the credential daemon?'
        )

    def test_picker_row_is_padded(self):
        assert lines.secure_picker_row(
            'ci', '~/.aws/credentials [ci]', ['ci', 'legacy']
        ) == ('ci       ~/.aws/credentials [ci]')

    def test_not_moved(self):
        assert lines.secure_not_moved_line(['ci'], 'Why.') == (
            "Not moved: Profile 'ci': Why."
        )

    @pytest.mark.parametrize(
        'text,line',
        [
            ("Profile 'ci' has role_arn.", 'It has role_arn.'),
            ("The keys for profile 'ci' are stored.", 'Its keys are stored.'),
            # Only the profile the line is about.
            ("Profile 'other' uses it.", "Profile 'other' uses it."),
        ],
    )
    def test_not_moved_doesnt_name_the_profile_twice(self, text, line):
        assert lines.secure_not_moved_line(['ci'], text) == (
            f"Not moved: Profile 'ci': {line}"
        )

    def test_stopped_one(self):
        assert lines.secure_not_moved_line(
            ['ci'], lines.SECURE_DAEMON_GONE
        ) == (
            "Not moved: Profile 'ci': The credential daemon stopped answering."
        )

    def test_stopped_many(self):
        assert lines.secure_not_moved_line(
            ['ci', 'ci2'], lines.SECURE_DAEMON_GONE
        ) == (
            "Not moved: Profiles 'ci' and 'ci2': The credential daemon "
            'stopped answering.'
        )

    @pytest.mark.parametrize(
        'moved,line',
        [
            (1, 'Moved 1 profile.'),
            (2, 'Moved 2 profiles.'),
        ],
    )
    def test_summary(self, moved, line):
        assert lines.secure_summary(moved) == line

    def test_nothing_to_move(self):
        assert lines.secure_nothing_to_move_line(
            '~/.aws/config', '~/.aws/credentials'
        ) == (
            'No profile has access keys in ~/.aws/config or '
            '~/.aws/credentials to move.'
        )

    def test_names_are_shown_without_control_characters(self):
        assert lines.secure_not_moved_line(['c\x1bi'], "Profile 'ci' x.") == (
            "Not moved: Profile 'ci': It x."
        )
        # Padded to the names as shown.
        assert lines.secure_picker_row('c\x1bi', 'w', ['c\x1bi', 'ab']) == (
            'ci   w'
        )

    def test_config_unwritable(self):
        assert lines.secure_unwritable('~/.aws/config') == (
            "~/.aws/config couldn't be written."
        )


@pytest.mark.parametrize(
    'count, message',
    [
        (1, 'This profile has access keys in plaintext files'),
        (2, 'These profiles have access keys in plaintext files'),
    ],
)
def test_picker_message(count, message):
    assert lines.secure_picker_message(count) == message
