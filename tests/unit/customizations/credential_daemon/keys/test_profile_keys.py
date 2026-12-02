# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import botocore.session
import pytest

from awscli.customizations.credential_daemon.keys import profile_keys
from awscli.customizations.credential_daemon.keys.profile_keys import (
    KeyFacts,
    KeySection,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    BrokenPointer,
    Pointer,
)


@pytest.fixture
def aws_files(tmp_path, monkeypatch):
    config = tmp_path / 'config'
    credentials = tmp_path / 'credentials'
    monkeypatch.setenv('AWS_CONFIG_FILE', str(config))
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(credentials))
    return config, credentials


class TestKeySection:
    def test_the_credentials_file_wins_over_the_config_file(self, aws_files):
        config, credentials = aws_files
        config.write_text(
            '[profile ci]\naws_access_key_id = AKIACONFIG\n'
            'aws_session_token = token\n'
        )
        credentials.write_text('[ci]\naws_access_key_id = ASIACREDS\n')
        result = profile_keys.key_section(botocore.session.Session(), 'ci')
        assert result == KeySection('ASIACREDS', 'token')

    def test_none_is_the_default_profile(self, aws_files):
        _, credentials = aws_files
        credentials.write_text('[default]\naws_access_key_id = AKIADEF\n')
        result = profile_keys.key_section(botocore.session.Session(), None)
        assert result == KeySection('AKIADEF')

    def test_a_profile_in_neither_file_has_nothing(self, aws_files):
        result = profile_keys.key_section(botocore.session.Session(), 'ci')
        assert result == KeySection()


class TestPointer:
    def test_no_credential_daemon(self):
        facts = KeyFacts('ci', in_session=True, config={'region': 'x'})
        assert facts.pointer == Pointer(present=False)

    def test_a_profile_in_neither_file(self):
        assert KeyFacts('ci', in_session=False).pointer == Pointer(False)

    def test_the_config_files_pointer(self):
        facts = KeyFacts(
            'ci', in_session=True, config={'credential_daemon': 'keys.ci'}
        )
        assert facts.pointer == Pointer(present=True, name='keys.ci')

    def test_the_credentials_file_wins(self):
        facts = KeyFacts(
            'ci',
            in_session=True,
            config={'credential_daemon': 'keys.ci'},
            credentials={'credential_daemon': 'keys.other'},
        )
        assert facts.pointer.name == 'keys.other'

    def test_a_pointer_next_to_role_arn_is_broken(self):
        facts = KeyFacts(
            'ci',
            in_session=True,
            config={'credential_daemon': 'keys.ci', 'role_arn': 'arn'},
        )
        assert facts.pointer.name is None
        assert isinstance(facts.pointer.error, BrokenPointer)

    def test_an_sso_profile_reads_its_sso_session(self, aws_files):
        config, _ = aws_files
        config.write_text(
            '[profile ci]\nsso_session = acme\nsso_account_id = 111122223333\n'
            'sso_role_name = Admin\ncredential_daemon = sso.acme\n'
            '[sso-session acme]\nsso_start_url = https://x\n'
            'sso_region = us-east-1\n'
        )
        facts = profile_keys.read(botocore.session.Session(), 'ci')
        assert facts.pointer == Pointer(present=True, name='sso.acme')

    def test_an_sso_profile_without_a_role_is_broken(self):
        facts = KeyFacts(
            'ci',
            in_session=True,
            config={
                'sso_session': 'acme',
                'sso_account_id': '111122223333',
                'credential_daemon': 'sso.acme',
            },
            sso_sessions={'acme': {'sso_start_url': 'https://x'}},
        )
        assert facts.pointer.name is None
        assert 'sso_role_name' in facts.pointer.error.message
