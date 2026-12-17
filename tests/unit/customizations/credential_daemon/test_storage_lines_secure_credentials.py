# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.messages import (
    UNEDITABLE_SECTION_REASON,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.lines import KeysNote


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
            'Programs will get temporary credentials, so some things stop '
            'working (IAM calls without MFA, long presigned URLs).\n'
            f"Older AWS SDKs can't use {subject} (see docs for a workaround)."
        )

    def test_control_characters_are_removed(self):
        assert lines.secure_moved_line('c\x1bi', '~/.aws/config') == (
            "Moved profile 'ci' to the credential daemon."
        )
