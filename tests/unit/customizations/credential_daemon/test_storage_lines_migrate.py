# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.lines import (
    KeysNote,
    MigrateNote,
)


class TestNoteLine:
    def test_a_keys_note_is_keys_own_line(self):
        args = ('ci', '~/.aws/credentials [ci]')
        assert lines.note_line(KeysNote.REMOVED, args) == lines.keys_note(
            KeysNote.REMOVED, args
        )

    def test_a_migrate_note(self):
        assert lines.note_line(
            MigrateNote.KEPT_UNEDITABLE, ('~/.aws/credentials [ci]',)
        ) == (
            'Note: The old keys stay in ~/.aws/credentials [ci]: the AWS CLI '
            "can't edit that section as it's written. Remove them yourself "
            "once you've checked the profile works."
        )


class TestPlanLines:
    def test_removed(self):
        assert lines.migrate_keys_line(
            'ci', '~/.aws/credentials [ci]', removed=True
        ) == (
            '  ci: keys move into the credential daemon and are removed from '
            '~/.aws/credentials [ci].'
        )

    def test_kept_uneditable(self):
        assert lines.migrate_keys_line(
            'ci',
            '~/.aws/credentials [ci]',
            removed=False,
            kept_because=lines.MIGRATE_UNEDITABLE_REASON,
        ) == (
            '  ci: keys move into the credential daemon; they stay in '
            "~/.aws/credentials [ci]: the AWS CLI can't edit that section."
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
        assert lines.migrate_source_users_line(users) == (
            f'  {text} from the credential daemon too.'
        )

    def test_control_characters_are_removed(self):
        assert lines.migrate_moved_line('c\x1bi', '~/.aws/config') == (
            "Moved profile 'ci' to the credential daemon."
        )


class TestManyProfiles:
    def test_question_for_one(self):
        assert lines.migrate_question(['ci']) == (
            "Move profile 'ci' into the credential daemon?"
        )

    def test_question_for_many(self):
        assert lines.migrate_question(['ci', 'ci2']) == (
            'Move 2 profiles into the credential daemon?'
        )

    def test_picker_row_is_padded(self):
        assert lines.migrate_picker_row(
            'ci', '~/.aws/credentials [ci]', ['ci', 'legacy']
        ) == ('ci       ~/.aws/credentials [ci]')

    def test_not_moved(self):
        assert lines.migrate_not_moved_line('Why.') == 'Not moved: Why.'

    def test_stopped_one(self):
        assert lines.migrate_stopped_line(
            ['ci'], lines.MIGRATE_DAEMON_GONE
        ) == (
            "Not moved: profile 'ci' (the credential daemon stopped "
            'answering).'
        )

    def test_stopped_many(self):
        assert lines.migrate_stopped_line(
            ['ci', 'ci2'], lines.MIGRATE_DAEMON_GONE
        ) == (
            "Not moved: profiles 'ci', 'ci2' (the credential daemon stopped "
            'answering).'
        )

    @pytest.mark.parametrize(
        'moved,line',
        [
            (1, 'Moved 1 profile.'),
            (2, 'Moved 2 profiles.'),
        ],
    )
    def test_summary(self, moved, line):
        assert lines.migrate_summary(moved) == line

    def test_nothing_to_move(self):
        assert lines.migrate_nothing_to_move_line(
            '~/.aws/config', '~/.aws/credentials'
        ) == (
            'No profile has access keys in ~/.aws/config or '
            '~/.aws/credentials to move.'
        )

    def test_names_are_shown_without_control_characters(self):
        assert lines.migrate_stopped_line(['c\x1bi'], 'why') == (
            "Not moved: profile 'ci' (why)."
        )
        # Padded to the names as shown.
        assert lines.migrate_picker_row('c\x1bi', 'w', ['c\x1bi', 'ab']) == (
            'ci   w'
        )

    def test_move_failed_names_the_profile(self):
        assert lines.migrate_move_failed_line('ci', 'Why.') == (
            "Not moved: profile 'ci': Why."
        )

    def test_config_unwritable(self):
        assert lines.migrate_config_unwritable('~/.aws/config') == (
            "~/.aws/config couldn't be written"
        )
