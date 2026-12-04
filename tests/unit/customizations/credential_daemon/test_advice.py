# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.advice import (
    FilesStorageOverride,
    files_storage_override,
    files_way,
)


@pytest.fixture
def credentials(tmp_path, monkeypatch):
    monkeypatch.delenv('AWS_CREDENTIAL_STORAGE', raising=False)
    path = tmp_path / 'credentials'
    path.write_text('')
    return path


class TestFilesStorageOverride:
    @pytest.mark.parametrize('value', ['daemon', ' Daemon '])
    def test_the_variable_wins(self, credentials, monkeypatch, value):
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', value)
        assert files_storage_override(str(credentials), 'dev') == (
            FilesStorageOverride()
        )

    @pytest.mark.parametrize(
        'value',
        [
            'daemon',
            # Invalid, or not one line: aws configure refuses the profile
            # whatever the config file says, so that section is named too.
            'dameon',
            '\n  x = y',
        ],
    )
    def test_the_credentials_file(self, credentials, value):
        credentials.write_text(f'[dev]\ncredential_storage = {value}\n')
        assert files_storage_override(str(credentials), 'dev') == (
            FilesStorageOverride(str(credentials))
        )

    @pytest.mark.parametrize(
        'text',
        [
            '',
            '[dev]\ncredential_storage = file\n',
            '[other]\ncredential_storage = daemon\n',
            # Not parseable: the next command that reads it says so.
            'not a section\n',
        ],
    )
    def test_nothing_overrides(self, credentials, text):
        credentials.write_text(text)
        assert files_storage_override(str(credentials), 'dev') is None

    def test_no_credentials_file(self, tmp_path, credentials):
        assert files_storage_override(str(tmp_path / 'none'), 'dev') is None

    @pytest.mark.parametrize('value', ['file', 'daemn'])
    def test_the_variable_wins_over_the_file(
        self, credentials, monkeypatch, value
    ):
        # With file, the keys go to files whatever the files say; an
        # invalid value refuses aws configure with its own message.
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', value)
        credentials.write_text('[dev]\ncredential_storage = daemon\n')
        assert files_storage_override(str(credentials), 'dev') is None


class TestFilesWay:
    def test_names_are_quoted_and_stripped(self):
        way = files_way(
            'my dev\x1b[2K', FilesStorageOverride('~/.aws/cre\x1bdentials')
        )
        assert '\x1b' not in way
        assert way == (
            ', set credential_storage = file in ~/.aws/credentials '
            '[my dev[2K], and then run aws configure --profile '
            f"{compat_shell_quote('my dev[2K')} to enter its keys"
        )
