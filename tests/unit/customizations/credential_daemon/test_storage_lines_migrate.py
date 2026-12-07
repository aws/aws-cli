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
