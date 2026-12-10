# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import botocore.session
import pytest

from awscli.compat import compat_shell_quote
from awscli.customizations.configure.credential_daemon_keys import (
    KeepFiles,
    StoreNew,
    typed_keys_action,
)
from awscli.customizations.credential_daemon.keys import profile_keys
from awscli.customizations.credential_daemon.keys.profile_keys import (
    NON_CREDENTIAL_KEYS,
    KeyFacts,
)
from awscli.customizations.credential_daemon.storage import lines
from awscli.customizations.credential_daemon.storage.ask import Choice
from awscli.customizations.credential_daemon.storage.decide import (
    Decision,
    StorageTarget,
)
from awscli.customizations.credential_daemon.storage.values import (
    Kind,
    Mode,
    Section,
    SectionKind,
    Source,
    Storage,
)

DEVICE = 'arn:aws:iam::111122223333:mfa/ci'


def facts(config=None, credentials=None, in_session=True):
    return KeyFacts(
        'ci', in_session=in_session, config=config, credentials=credentials
    )


class TestTypedKeysAction:
    def test_a_profile_in_neither_file_is_new_without_a_device(self):
        assert typed_keys_action(facts(in_session=False)) == StoreNew()

    def test_mfa_serial_alone_is_new_with_its_device(self):
        action = typed_keys_action(facts({'mfa_serial': DEVICE}))
        assert action == StoreNew(mfa_device=DEVICE)

    @pytest.mark.parametrize('key', sorted(NON_CREDENTIAL_KEYS))
    def test_each_non_credential_setting_keeps_it_new(self, key):
        action = typed_keys_action(facts({'mfa_serial': DEVICE, key: 'x'}))
        assert action == StoreNew(mfa_device=DEVICE)

    @pytest.mark.parametrize(
        'config',
        [
            {},
            {'region': 'us-west-2'},
            {'mfa_serial': ''},
            {'mfa_serial': {'nested': 'value'}},
        ],
    )
    def test_no_device_keeps_files(self, config):
        assert typed_keys_action(facts(config)) == KeepFiles()

    @pytest.mark.parametrize(
        'key',
        [
            'role_arn',
            'source_profile',
            'credential_process',
            'credential_daemon',
            'credential_storage',
            'sso_session',
            'login_session',
            'aws_access_key_id',
            'duration_seconds',
            's3',
        ],
    )
    def test_any_other_setting_keeps_files(self, key):
        action = typed_keys_action(facts({'mfa_serial': DEVICE, key: 'x'}))
        assert action == KeepFiles()

    @pytest.mark.parametrize(
        'credentials',
        [{}, {'mfa_serial': DEVICE}, {'aws_access_key_id': 'AKIAOLD'}],
    )
    def test_a_credentials_file_section_keeps_files(self, credentials):
        action = typed_keys_action(
            facts({'mfa_serial': DEVICE}, credentials=credentials)
        )
        assert action == KeepFiles()

    def test_a_profile_the_session_knows_with_no_section_keeps_files(self):
        assert typed_keys_action(facts()) == KeepFiles()

    @pytest.mark.parametrize(
        'profile,section',
        [
            ('default', 'default'),
            ('ci', 'profile ci'),
            ('my dev', "profile 'my dev'"),
        ],
    )
    def test_the_section_aws_configure_writes_stays_new(
        self, profile, section
    ):
        action = typed_keys_action(
            KeyFacts(
                profile,
                in_session=True,
                config={'mfa_serial': DEVICE},
                config_headers=1,
                config_section=section,
            )
        )
        assert action == StoreNew(mfa_device=DEVICE)

    @pytest.mark.parametrize(
        'profile,section',
        [
            ('default', 'profile default'),
            ('ci', 'profile  ci'),
            ('ci', 'profiles ci'),
            ('my dev', 'profile "my dev"'),
        ],
    )
    def test_another_section_header_keeps_files(self, profile, section):
        action = typed_keys_action(
            KeyFacts(
                profile,
                in_session=True,
                config={'mfa_serial': DEVICE},
                config_headers=1,
                config_section=section,
            )
        )
        assert action == KeepFiles()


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
        assert result == KeyFacts(
            'ci',
            in_session=True,
            config={'mfa_serial': DEVICE},
            credentials={'region': 'us-west-2'},
            config_headers=1,
            config_section='profile ci',
        )
        assert result.mfa_serial == DEVICE

    def test_a_profile_in_neither_file(self, aws_files):
        result = profile_keys.read(botocore.session.Session(), 'ci')
        assert result == KeyFacts('ci', in_session=False)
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
        assert typed_keys_action(result) == KeepFiles()

    def test_the_header_is_read_as_written(self, aws_files):
        config, _ = aws_files
        config.write_text(f'[profile  ci]\nmfa_serial = {DEVICE}\n')
        result = profile_keys.read(botocore.session.Session(), 'ci')
        assert result.config_section == 'profile  ci'
        assert typed_keys_action(result) == KeepFiles()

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
        assert typed_keys_action(result) == KeepFiles()


def keys_choice(storage, mfa_device=None, profile='ci'):
    target = StorageTarget(
        profile=profile,
        answer_section=Section(SectionKind.PROFILE, profile),
        env_raw=None,
        saved_raw=None,
        where=f'profile "{profile}"',
        own_key=False,
    )
    mode = Mode(kind=Kind.STATIC_KEYS, may_ask=True, mfa_device=mfa_device)
    return Choice(Decision(target, mode), storage, Source.NEW_ANSWER)


class TestStoredLine:
    def test_keys_with_a_device_name_it_and_mfa_login(self):
        line = lines.storage_line(
            keys_choice(Storage.DAEMON, DEVICE), True, lambda: True
        )
        assert line == (
            f'Stored in the credential daemon with MFA device {DEVICE}.\n'
            'To start an MFA session: aws configure mfa-login --profile ci'
        )

    def test_the_command_quotes_the_profile_name(self):
        line = lines.storage_line(
            keys_choice(Storage.DAEMON, DEVICE, 'my dev'), True, lambda: True
        )
        name = compat_shell_quote('my dev')
        assert line.endswith(f'aws configure mfa-login --profile {name}')

    def test_keys_without_a_device(self):
        line = lines.storage_line(
            keys_choice(Storage.DAEMON), True, lambda: True
        )
        assert line == 'Stored in the credential daemon.'

    def test_keys_in_files_get_no_line(self):
        line = lines.storage_line(
            keys_choice(Storage.FILE, DEVICE), True, lambda: True
        )
        assert line is None

    def test_control_characters_are_removed(self):
        line = lines.storage_line(
            keys_choice(Storage.DAEMON, f'{DEVICE}\x1b[2J', 'c\ri'),
            True,
            lambda: True,
        )
        assert '\x1b' not in line
        assert '\r' not in line
        assert line.endswith(f"--profile {compat_shell_quote('c i')}")
