# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest

from awscli.customizations.credential_daemon.storage.snapshot import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
    ConfigSnapshot,
)
from awscli.customizations.credential_daemon.storage.values import (
    ConfigSectionKind,
)


@pytest.fixture
def files(tmp_path):
    config = tmp_path / 'config'
    credentials = tmp_path / 'credentials'

    def write(config_text='', credentials_text=None):
        config.write_text(config_text)
        if credentials_text is not None:
            credentials.write_text(credentials_text)
        return ConfigSnapshot(
            {CONFIG_FILE: str(config), CREDENTIALS_FILE: str(credentials)}
        )

    return write


def test_no_files_read_as_no_sections(tmp_path):
    snapshot = ConfigSnapshot(
        {
            CONFIG_FILE: str(tmp_path / 'none'),
            CREDENTIALS_FILE: str(tmp_path / 'none'),
        }
    )
    assert snapshot.config == {}
    assert snapshot.credentials == {}


def test_each_file_keeps_its_own_keys(files):
    snapshot = files(
        '[profile dev]\ncredential_daemon = login.dev\n',
        '[dev]\ncredential_daemon = keys.dev\n',
    )
    assert snapshot.config_profiles['profiles']['dev'] == {
        'credential_daemon': 'login.dev',
    }
    assert snapshot.credentials['dev'] == {'credential_daemon': 'keys.dev'}


def test_the_credentials_file_wins_in_the_merged_view(files):
    snapshot = files(
        '[profile dev]\nregion = us-west-2\ncredential_daemon = login.dev\n',
        '[dev]\ncredential_daemon = keys.dev\n[ci]\nregion = x\n',
    )
    assert snapshot.loaded['profiles'] == {
        'dev': {'region': 'us-west-2', 'credential_daemon': 'keys.dev'},
        'ci': {'region': 'x'},
    }


def test_a_file_is_read_once(files, tmp_path):
    snapshot = files('[profile dev]\na = 1\n')
    assert snapshot.config == {'profile dev': {'a': '1'}}
    (tmp_path / 'config').write_text('[profile dev]\na = 2\n')
    assert snapshot.config == {'profile dev': {'a': '1'}}


def test_locate_lists_every_header_botocore_reads_in_order(files):
    snapshot = files('[profile "dev"]\na = 1\n[profile dev]\nb = 2\n')
    assert snapshot.locate(ConfigSectionKind.PROFILE, 'dev') == [
        'profile "dev"',
        'profile dev',
    ]


def test_locate_finds_an_sso_session(files):
    snapshot = files('[sso-session "my s"]\na = 1\n[profile my s]\nb = 2\n')
    assert snapshot.locate(ConfigSectionKind.SSO_SESSION, 'my s') == [
        'sso-session "my s"'
    ]
