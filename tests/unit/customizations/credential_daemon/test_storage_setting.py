# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from awscli.customizations.credential_daemon.storage.setting import (
    FilesStorageOverride,
    files_storage_override,
)


@pytest.fixture
def credentials(tmp_path):
    path = tmp_path / 'credentials'
    path.write_text('')
    return path


def override(credentials, environ=None):
    return files_storage_override(str(credentials), 'dev', environ or {})


class TestFilesStorageOverride:
    @pytest.mark.parametrize('value', ['daemon', ' Daemon '])
    def test_the_variable_wins(self, credentials, value):
        environ = {'AWS_CREDENTIAL_STORAGE': value}
        assert override(credentials, environ) == FilesStorageOverride()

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
        assert override(credentials) == FilesStorageOverride(
            str(credentials)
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
        assert override(credentials) is None

    def test_no_credentials_file(self, tmp_path):
        assert override(tmp_path / 'none') is None

    @pytest.mark.parametrize('value', ['file', 'daemn'])
    def test_the_variable_wins_over_the_file(self, credentials, value):
        # With file, the keys go to files whatever the files say; an
        # invalid value refuses aws configure with its own message.
        credentials.write_text('[dev]\ncredential_storage = daemon\n')
        environ = {'AWS_CREDENTIAL_STORAGE': value}
        assert override(credentials, environ) is None

    def test_reads_only_the_environ_it_is_given(
        self, credentials, monkeypatch
    ):
        # The process's own variable doesn't count when the caller passes
        # an environ without it.
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'daemon')
        assert override(credentials, {'OTHER': 'x'}) is None
