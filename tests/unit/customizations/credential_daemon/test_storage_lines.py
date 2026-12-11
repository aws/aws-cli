# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.storage.lines import (
    SECTION_TEXTS,
    file_command,
    section_where,
)
from awscli.customizations.credential_daemon.storage.values import (
    ConfigSection,
    ConfigSectionKind,
)


def test_every_kind_of_section_has_its_texts():
    assert set(SECTION_TEXTS) == set(ConfigSectionKind)


@pytest.mark.parametrize(
    'section, where, command',
    [
        (
            ConfigSection(ConfigSectionKind.PROFILE, 'dev'),
            'profile "dev"',
            'aws configure set credential_storage file --profile dev',
        ),
        (
            ConfigSection(ConfigSectionKind.SSO_SESSION, 'acme'),
            'sso-session "acme"',
            'aws configure set credential_storage file --sso-session acme',
        ),
    ],
)
def test_section_texts(section, where, command):
    assert section_where(section) == where
    assert file_command(section) == command


def test_file_command_quotes_the_name_for_the_shell():
    # A name to paste into a shell: quoted, control characters removed.
    section = ConfigSection(ConfigSectionKind.SSO_SESSION, 'my team\x1b[2J')
    assert file_command(section) == (
        'aws configure set credential_storage file --sso-session '
        + compat_shell_quote('my team[2J')
    )


def test_section_where_keeps_the_name_as_read():
    # Messages remove control characters when they print it.
    section = ConfigSection(ConfigSectionKind.PROFILE, 'dev\x1b[2J')
    assert section_where(section) == 'profile "dev\x1b[2J"'
