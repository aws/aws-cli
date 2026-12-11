# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest import mock

import pytest

from awscli.customizations.credential_daemon.storage.snapshot import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
    ConfigSnapshot,
)
from awscli.customizations.credential_daemon.storage.values import (
    SectionKind,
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


def test_no_files_read_as_empty(tmp_path):
    snapshot = ConfigSnapshot(
        {
            CONFIG_FILE: str(tmp_path / 'none'),
            CREDENTIALS_FILE: str(tmp_path / 'none'),
        }
    )
    assert snapshot.config == {}
    assert snapshot.loaded['profiles'] == {}


def test_the_credentials_file_wins_in_the_merged_view(files):
    snapshot = files(
        '[profile dev]\nregion = us-west-2\ncredential_daemon = login.dev\n',
        '[dev]\ncredential_daemon = keys.dev\n',
    )
    assert snapshot.loaded['profiles']['dev'] == {
        'region': 'us-west-2',
        'credential_daemon': 'keys.dev',
    }
    # The config file's own view is kept apart.
    assert snapshot.config_profiles['profiles']['dev'] == {
        'region': 'us-west-2',
        'credential_daemon': 'login.dev',
    }


def test_locate_lists_every_header_botocore_reads_in_order(files):
    snapshot = files('[profile "dev"]\na = 1\n[profile dev]\nb = 2\n')
    assert snapshot.locate(SectionKind.PROFILE, 'dev') == [
        'profile "dev"',
        'profile dev',
    ]


@pytest.mark.parametrize(
    'config, kind, name, header',
    [
        ('[profile "my p"]\na = 1\n', SectionKind.PROFILE, 'my p', 'profile "my p"'),
        ('[profile default]\na = 1\n', SectionKind.PROFILE, 'default', 'profile default'),
        ('', SectionKind.PROFILE, 'my p', "profile 'my p'"),
        ('', SectionKind.PROFILE, 'default', 'default'),
        ('[sso-session "my s"]\na = 1\n', SectionKind.SSO_SESSION, 'my s', 'sso-session "my s"'),
        ('', SectionKind.SSO_SESSION, 'acme', 'sso-session acme'),
    ],
    ids=[
        'quoted', 'default as a profile', 'new quoted', 'new default',
        'quoted session', 'new session',
    ],
)  # fmt: skip
def test_write_header_is_the_one_botocore_reads(
    files, config, kind, name, header
):
    assert files(config).write_header(kind, name) == header


def test_write_header_is_the_last_of_two(files):
    snapshot = files('[default]\na = 1\n[profile default]\nb = 2\n')
    assert snapshot.write_header(SectionKind.PROFILE, 'default') == (
        'profile default'
    )


def test_users_of_counts_only_pointers_the_provider_reads(files):
    snapshot = files(
        '[profile dev]\ncredential_daemon = login.dev\n'
        '[profile dev2]\ncredential_daemon = login.dev\n'
        # An SSO profile with no account and no role: skipped.
        '[profile ci]\nsso_session = acme\ncredential_daemon = login.dev\n'
        # Refused next to role_arn: names nothing.
        '[profile ops]\nrole_arn = x\ncredential_daemon = login.dev\n'
        '[sso-session acme]\nsso_start_url = https://acme\n'
        'sso_region = us-east-1\n'
    )
    assert snapshot.users_of('login.dev') == ('dev', 'dev2')
    assert snapshot.users_of('login.dev', excluding={'dev'}) == ('dev2',)


def test_users_of_reads_the_credentials_file_too(files):
    snapshot = files('', '[dev]\ncredential_daemon = keys.dev\n')
    assert snapshot.users_of('keys.dev') == ('dev',)
    assert snapshot.resolve_ref('dev').name == 'keys.dev'


def test_from_session_reads_the_sessions_view(files):
    on_disk = files('[profile dev]\ncredential_daemon = login.dev\n')
    session = mock.Mock(full_config={'profiles': {'ci': {}}})
    session.get_config_variable.side_effect = on_disk.files.get
    snapshot = ConfigSnapshot.from_session(session)
    assert snapshot.users_of('login.dev') == ()
    assert snapshot.locate(SectionKind.PROFILE, 'dev') == ['profile dev']


def test_a_snapshot_keeps_what_it_read(files, tmp_path):
    snapshot = files('[profile dev]\ncredential_daemon = login.dev\n')
    assert snapshot.users_of('login.dev') == ('dev',)
    (tmp_path / 'config').write_text('[profile dev]\n')
    assert snapshot.users_of('login.dev') == ('dev',)
    assert ConfigSnapshot(snapshot.files).users_of('login.dev') == ()
