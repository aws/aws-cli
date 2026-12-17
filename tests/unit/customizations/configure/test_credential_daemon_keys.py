# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import botocore.session
import pytest

from awscli.compat import compat_shell_quote
from awscli.customizations.credential_daemon.keys import profile_keys
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
    KeyFacts,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.ask import Choice
from awscli.customizations.credential_daemon.storage.decide import (
    StorageDecision,
    StorageTarget,
)
from awscli.customizations.credential_daemon.storage.values import (
    ConfigSection,
    ConfigSectionKind,
    CredentialLocation,
    StorageContext,
    StorageDecisionSource,
    StorageQuestionKind,
)

DEVICE = 'arn:aws:iam::111122223333:mfa/ci'


@pytest.fixture
def aws_files(tmp_path, monkeypatch):
    config = tmp_path / 'config'
    credentials = tmp_path / 'credentials'
    monkeypatch.setenv('AWS_CONFIG_FILE', str(config))
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(credentials))
    return config, credentials


class TestRead:
    def test_each_file_is_read_on_its_own(self, aws_files):
        config, credentials = aws_files
        config.write_text(f'[profile ci]\nmfa_serial = {DEVICE}\n')
        credentials.write_text('[ci]\nregion = us-west-2\n')
        result = profile_keys.read(botocore.session.Session(), 'ci')
        files = {
            CREDENTIALS_FILE: str(credentials),
            CONFIG_FILE: str(config),
        }
        assert result == KeyFacts(
            'ci',
            config={'mfa_serial': DEVICE},
            credentials={'region': 'us-west-2'},
            config_headers=1,
            config_section='profile ci',
            files=files,
            paths=files,
        )
        assert result.mfa_serial == DEVICE

    def test_a_profile_in_neither_file(self, aws_files):
        config, credentials = aws_files
        result = profile_keys.read(botocore.session.Session(), 'ci')
        files = {
            CREDENTIALS_FILE: str(credentials),
            CONFIG_FILE: str(config),
        }
        assert result == KeyFacts('ci', files=files, paths=files)
        assert result.mfa_serial is None

    def test_none_is_the_default_profile(self, aws_files):
        config, _ = aws_files
        config.write_text(f'[default]\nmfa_serial = {DEVICE}\n')
        result = profile_keys.read(botocore.session.Session(), None)
        assert result.profile == 'default'
        assert result.mfa_serial == DEVICE
        assert result.credentials is None

    def test_both_default_headers_are_counted(self, aws_files):
        config, _ = aws_files
        config.write_text(
            '[default]\nregion = us-west-2\n'
            f'[profile default]\nmfa_serial = {DEVICE}\n'
        )
        result = profile_keys.read(botocore.session.Session(), 'default')
        assert result.config_headers == 2
        assert result.config_section is None

    def test_the_header_is_read_as_written(self, aws_files):
        config, _ = aws_files
        config.write_text(f'[profile  ci]\nmfa_serial = {DEVICE}\n')
        result = profile_keys.read(botocore.session.Session(), 'ci')
        assert result.config_section == 'profile  ci'

    def test_a_path_with_a_variable_is_expanded(self, aws_files, monkeypatch):
        config, _ = aws_files
        config.write_text(f'[profile ci]\nmfa_serial = {DEVICE}\n')
        monkeypatch.setenv('CONFIG_DIR', str(config.parent))
        monkeypatch.setenv('AWS_CONFIG_FILE', '$CONFIG_DIR/config')
        result = profile_keys.read(botocore.session.Session(), 'ci')
        assert result.mfa_serial == DEVICE

    def test_an_indented_block_is_not_a_device(self, aws_files):
        config, _ = aws_files
        config.write_text('[profile ci]\nmfa_serial =\n  a = b\n')
        result = profile_keys.read(botocore.session.Session(), 'ci')
        assert result.mfa_serial == {'a': 'b'}


def keys_choice(storage, mfa_device=None, profile='ci'):
    target = StorageTarget(
        profile=profile,
        answer_section=ConfigSection(ConfigSectionKind.PROFILE, profile),
        env_raw=None,
        saved_raw=None,
        where=f'profile "{profile}"',
        own_key=False,
    )
    context = StorageContext(
        kind=StorageQuestionKind.STATIC_KEYS,
        may_ask=True,
        mfa_device=mfa_device,
    )
    return Choice(
        StorageDecision(target, context),
        storage,
        StorageDecisionSource.NEW_ANSWER,
    )


class TestStoredLine:
    def test_keys_with_a_device_name_it_and_mfa_login(self):
        line = lines.storage_line(
            keys_choice(CredentialLocation.DAEMON, DEVICE), True, lambda: True
        )
        assert line == (
            f'Stored in the credential daemon with MFA device {DEVICE}.\n'
            'To start an MFA session: aws configure mfa-login --profile ci'
        )

    def test_the_command_quotes_the_profile_name(self):
        line = lines.storage_line(
            keys_choice(CredentialLocation.DAEMON, DEVICE, 'my dev'),
            True,
            lambda: True,
        )
        name = compat_shell_quote('my dev')
        assert line.endswith(f'aws configure mfa-login --profile {name}')

    def test_keys_without_a_device(self):
        line = lines.storage_line(
            keys_choice(CredentialLocation.DAEMON), True, lambda: True
        )
        assert line == 'Stored in the credential daemon.'

    def test_keys_in_files_get_no_line(self):
        line = lines.storage_line(
            keys_choice(CredentialLocation.FILE, DEVICE), True, lambda: True
        )
        assert line is None

    def test_control_characters_are_removed(self):
        line = lines.storage_line(
            keys_choice(CredentialLocation.DAEMON, f'{DEVICE}\x1b[2J', 'c\ri'),
            True,
            lambda: True,
        )
        assert '\x1b' not in line
        assert '\r' not in line
        assert line.endswith(f"--profile {compat_shell_quote('c i')}")
