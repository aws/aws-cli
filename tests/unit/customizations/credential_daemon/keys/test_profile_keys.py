# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import os

import botocore.session
import pytest

from awscli.customizations.credential_daemon.keys import profile_keys
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
    KeyFacts,
    KeysAt,
    KeySection,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    BrokenCredentialDaemonSetting,
    CredentialDaemonSetting,
)
from tests.markers import skip_if_windows
from tests.utils.credential_daemon.skips import (
    skip_if_header_ends_at_first_bracket,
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
        # A key ID in ~/.aws/credentials [ci] means botocore reads the
        # keys there, so the config file's token isn't read with them.
        config, credentials = aws_files
        config.write_text(
            '[profile ci]\naws_access_key_id = AKIACONFIG\n'
            'aws_session_token = token\n'
        )
        credentials.write_text('[ci]\naws_access_key_id = ASIACREDS\n')
        result = profile_keys.key_section(botocore.session.Session(), 'ci')
        assert result == KeySection('ASIACREDS')

    @pytest.mark.parametrize(
        'config_text, credentials_text, expected',
        [
            # The pair in the credentials file, a token in the config file.
            (
                '[profile ci]\naws_session_token = stale\n',
                '[ci]\naws_access_key_id = AKIACREDS\n'
                'aws_secret_access_key = s\n',
                KeySection('AKIACREDS'),
            ),
            # The pair in the config file, a token alone in the credentials
            # file.
            (
                '[profile ci]\naws_access_key_id = AKIACONFIG\n'
                'aws_secret_access_key = s\n',
                '[ci]\naws_security_token = stale\n',
                KeySection('AKIACONFIG'),
            ),
            # The token next to the pair counts.
            (
                '[profile ci]\naws_access_key_id = AKIACONFIG\n'
                'aws_secret_access_key = s\naws_session_token = t\n',
                '',
                KeySection('AKIACONFIG', 't'),
            ),
            # No key ID anywhere: no section, so no token.
            ('[profile ci]\naws_session_token = stale\n', '', KeySection()),
        ],
    )
    def test_only_the_section_with_the_key_id_counts(
        self, aws_files, config_text, credentials_text, expected
    ):
        config, credentials = aws_files
        config.write_text(config_text)
        credentials.write_text(credentials_text)
        result = profile_keys.key_section(botocore.session.Session(), 'ci')
        assert result == expected

    @pytest.mark.parametrize(
        'config, token',
        [
            ({'aws_security_token': 'old'}, 'old'),
            # As botocore reads them: aws_security_token first, even when
            # it's empty.
            (
                {'aws_session_token': 'session', 'aws_security_token': 'x'},
                'x',
            ),
            ({'aws_session_token': 'session', 'aws_security_token': ''}, ''),
            ({}, None),
        ],
    )
    def test_the_token_under_either_name(self, config, token):
        section = KeySection.of({'aws_access_key_id': 'AKIAX', **config})
        assert section == KeySection('AKIAX', token)

    def test_none_is_the_default_profile(self, aws_files):
        _, credentials = aws_files
        credentials.write_text('[default]\naws_access_key_id = AKIADEF\n')
        result = profile_keys.key_section(botocore.session.Session(), None)
        assert result == KeySection('AKIADEF')

    def test_a_profile_in_neither_file_has_nothing(self, aws_files):
        result = profile_keys.key_section(botocore.session.Session(), 'ci')
        assert result == KeySection()


class TestUneditable:
    @pytest.mark.parametrize(
        'text, uneditable',
        [
            (
                '[dev]\naws_access_key_id = A\naws_secret_access_key = s\n',
                set(),
            ),
            (
                '  [dev]\naws_access_key_id = A\naws_secret_access_key = s\n',
                {CREDENTIALS_FILE},
            ),
            (
                '[dev]\nAWS_ACCESS_KEY_ID = A\naws_secret_access_key = s\n',
                {CREDENTIALS_FILE},
            ),
            # A key name under an indented block: the writer would edit
            # that line instead.
            (
                '[dev]\ns3 =\n    aws_access_key_id = x\n'
                'aws_access_key_id = A\naws_secret_access_key = s\n',
                {CREDENTIALS_FILE},
            ),
            # Only the pair's names count: a token under s3 isn't removed.
            (
                '[dev]\ns3 =\n    aws_session_token = x\n'
                'aws_access_key_id = A\naws_secret_access_key = s\n',
                set(),
            ),
            pytest.param(
                '[dev]]\nregion = x\n'
                '[dev]\naws_access_key_id = A\naws_secret_access_key = s\n',
                {CREDENTIALS_FILE},
                marks=skip_if_header_ends_at_first_bracket,
            ),
        ],
    )
    def test_sections_the_writer_cant_remove_keys_from(
        self, aws_files, text, uneditable
    ):
        _, credentials = aws_files
        credentials.write_text(text)
        facts = profile_keys.read(botocore.session.Session(), 'dev')
        assert facts.uneditable == uneditable

    def test_a_config_file_section(self, aws_files):
        config, credentials = aws_files
        config.write_text(
            '[profile dev]\nAWS_ACCESS_KEY_ID = A\naws_secret_access_key = s\n'
        )
        facts = profile_keys.read(botocore.session.Session(), 'dev')
        assert facts.uneditable == {CONFIG_FILE}

    def test_a_section_without_keys_isnt_checked(self, aws_files):
        # Only the credentials file has keys; the config section, which
        # the writer can't edit, has none to remove.
        config, credentials = aws_files
        config.write_text('  [profile dev]\nregion = x\n')
        credentials.write_text(
            '[dev]\naws_access_key_id = A\naws_secret_access_key = s\n'
        )
        facts = profile_keys.read(botocore.session.Session(), 'dev')
        assert facts.uneditable == frozenset()

    def test_a_reread_doesnt_check_the_writer(self, aws_files):
        _, credentials = aws_files
        credentials.write_text(
            '  [dev]\naws_access_key_id = A\naws_secret_access_key = s\n'
        )
        facts = profile_keys.read(botocore.session.Session(), 'dev')
        assert facts.uneditable == {CREDENTIALS_FILE}
        assert profile_keys.reread(facts).uneditable == frozenset()


class TestPaths:
    def test_variables_are_expanded_before_the_home_folder(
        self, tmp_path, monkeypatch
    ):
        # As the session reads the file: $X is expanded first, then ~.
        monkeypatch.setenv('HOME', str(tmp_path))
        # Where ~ is on Windows.
        monkeypatch.setenv('USERPROFILE', str(tmp_path))
        monkeypatch.setenv('X', '~')
        monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', '$X/creds')
        monkeypatch.setenv('AWS_CONFIG_FILE', str(tmp_path / 'config'))
        (tmp_path / 'creds').write_text('[dev]\naws_access_key_id = A\n')
        facts = profile_keys.read(botocore.session.Session(), 'dev')
        assert facts.credentials == {'aws_access_key_id': 'A'}

    def test_variables_are_expanded_once(self, tmp_path, monkeypatch):
        # As the session reads the file: a $ that a variable's value
        # holds stays as it is. For example, CREDS_DIR=/tmp/lit$B and
        # B=a is /tmp/lit$B/creds, not /tmp/lita/creds.
        folder = tmp_path / 'lit$B'
        folder.mkdir()
        (folder / 'creds').write_text('[dev]\naws_access_key_id = A\n')
        monkeypatch.setenv('B', 'a')
        monkeypatch.setenv('CREDS_DIR', str(folder))
        monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', '$CREDS_DIR/creds')
        monkeypatch.setenv('AWS_CONFIG_FILE', str(tmp_path / 'config'))
        facts = profile_keys.read(botocore.session.Session(), 'dev')
        assert facts.credentials == {'aws_access_key_id': 'A'}


class TestRegion:
    def test_the_credentials_file_wins(self):
        facts = KeyFacts(
            'ci',
            config={'region': 'us-west-2'},
            credentials={'region': 'eu-west-1'},
        )
        assert facts.region == 'eu-west-1'

    @pytest.mark.parametrize('config', [{}, {'region': ''}, {'region': {}}])
    def test_none_without_one_value(self, config):
        assert KeyFacts('ci', config=config).region is None


class TestDaemonSetting:
    def test_no_credential_daemon(self):
        facts = KeyFacts('ci', config={'region': 'x'})
        assert facts.daemon_setting == CredentialDaemonSetting(present=False)

    def test_a_profile_in_neither_file(self):
        assert KeyFacts('ci').daemon_setting == CredentialDaemonSetting(False)

    def test_the_config_files_daemon_setting(self):
        facts = KeyFacts('ci', config={'credential_daemon': 'keys.ci'})
        assert facts.daemon_setting == CredentialDaemonSetting(
            present=True, name='keys.ci'
        )

    def test_the_credentials_file_wins(self):
        facts = KeyFacts(
            'ci',
            config={'credential_daemon': 'keys.ci'},
            credentials={'credential_daemon': 'keys.other'},
        )
        assert facts.daemon_setting.name == 'keys.other'

    def test_a_daemon_setting_next_to_role_arn_is_broken(self):
        facts = KeyFacts(
            'ci',
            config={'credential_daemon': 'keys.ci', 'role_arn': 'arn'},
        )
        assert facts.daemon_setting.name is None
        assert isinstance(
            facts.daemon_setting.error, BrokenCredentialDaemonSetting
        )

    def test_an_sso_profile_reads_its_sso_session(self, aws_files):
        config, _ = aws_files
        config.write_text(
            '[profile ci]\nsso_session = acme\nsso_account_id = 111122223333\n'
            'sso_role_name = Admin\ncredential_daemon = sso.acme\n'
            '[sso-session acme]\nsso_start_url = https://x\n'
            'sso_region = us-east-1\n'
        )
        facts = profile_keys.read(botocore.session.Session(), 'ci')
        assert facts.daemon_setting == CredentialDaemonSetting(
            present=True, name='sso.acme'
        )

    def test_an_sso_profile_without_a_role_is_broken(self):
        facts = KeyFacts(
            'ci',
            config={
                'sso_session': 'acme',
                'sso_account_id': '111122223333',
                'credential_daemon': 'sso.acme',
            },
            sso_sessions={'acme': {'sso_start_url': 'https://x'}},
        )
        assert facts.daemon_setting.name is None
        assert 'sso_role_name' in facts.daemon_setting.error.message


def facts(config=None, credentials=None, section='profile ci'):
    return KeyFacts(
        'ci',
        config=config,
        credentials=credentials,
        config_headers=1,
        config_section=section,
    )


PAIR = {'aws_access_key_id': 'AKIAOLD', 'aws_secret_access_key': 'old'}


class TestUsedPair:
    def test_the_credentials_file_first(self):
        result = facts(PAIR, {**PAIR, 'aws_session_token': 't'}).used_pair
        assert result == KeysAt(
            CREDENTIALS_FILE, 'ci', {**PAIR, 'aws_session_token': 't'}
        )

    def test_the_config_file_when_the_credentials_file_has_no_key_id(self):
        result = facts(PAIR, {'aws_secret_access_key': 's'}).used_pair
        assert result == KeysAt(CONFIG_FILE, 'profile ci', PAIR)

    def test_a_key_id_without_its_secret_is_no_pair(self):
        # botocore fails with a partial credentials error there, rather
        # than reading the config file.
        result = facts(PAIR, {'aws_access_key_id': 'AKIAOLD'}).used_pair
        assert result is None

    def test_no_keys(self):
        assert facts({'region': 'x'}).used_pair is None

    def test_unused_pieces_are_the_rest(self):
        result = facts(PAIR, PAIR)
        assert result.unused_pieces == (
            KeysAt(CONFIG_FILE, 'profile ci', PAIR),
        )

    @pytest.mark.parametrize(
        'link',
        [
            None,
            pytest.param(os.symlink, marks=skip_if_windows),
            pytest.param(os.link, marks=skip_if_windows),
        ],
    )
    def test_one_file_named_for_both_has_no_unused_copy(self, tmp_path, link):
        # AWS_CONFIG_FILE and AWS_SHARED_CREDENTIALS_FILE name one file,
        # directly or through a link: its [default] is read for both.
        path = str(tmp_path / 'credentials')
        (tmp_path / 'credentials').write_text('[default]\n')
        config_path = path
        if link is not None:
            config_path = str(tmp_path / 'config')
            link(path, config_path)
        result = KeyFacts(
            'default',
            config=PAIR,
            credentials=PAIR,
            config_headers=1,
            config_section='default',
            paths={CREDENTIALS_FILE: path, CONFIG_FILE: config_path},
        )
        assert result.used_pair == KeysAt(CREDENTIALS_FILE, 'default', PAIR)
        assert result.unused_pieces == ()

    def test_the_same_section_name_in_two_files_is_unused(self, tmp_path):
        result = KeyFacts(
            'default',
            config=PAIR,
            credentials=PAIR,
            config_headers=1,
            config_section='default',
            paths={
                CREDENTIALS_FILE: str(tmp_path / 'credentials'),
                CONFIG_FILE: str(tmp_path / 'config'),
            },
        )
        assert result.unused_pieces == (KeysAt(CONFIG_FILE, 'default', PAIR),)

    def test_one_file_with_a_lone_key_id_lists_it_once(self, tmp_path):
        path = str(tmp_path / 'credentials')
        (tmp_path / 'credentials').write_text('[default]\n')
        lone = {'aws_access_key_id': 'AKIAOLD'}
        result = KeyFacts(
            'default',
            config=lone,
            credentials=lone,
            config_headers=1,
            config_section='default',
            paths={CREDENTIALS_FILE: path, CONFIG_FILE: path},
        )
        assert result.used_pair is None
        assert result.unused_pieces == (
            KeysAt(CREDENTIALS_FILE, 'default', lone),
        )


class TestOtherSource:
    @pytest.mark.parametrize(
        'config, key',
        [
            ({'role_arn': 'a'}, 'role_arn'),
            ({'credential_process': 'x'}, 'credential_process'),
            ({'sso_session': 's', 'sso_role_name': 'r'}, 'sso_session'),
            ({'sso_account_id': '1'}, 'sso_account_id'),
            ({'region': 'x'}, None),
            # Tools skip SSO for it and use its keys.
            ({'sso_session': 's'}, None),
        ],
    )
    def test_the_key_that_gives_credentials(self, config, key):
        assert facts(config).other_source == key

    def test_the_credentials_file_counts(self):
        assert facts({}, {'login_session': 'x'}).other_source == (
            'login_session'
        )


class TestMergedMfaSerial:
    def test_the_credentials_file_wins(self):
        result = facts({'mfa_serial': 'a'}, {'mfa_serial': 'b'})
        assert result.mfa_serial == 'b'

    def test_from_the_credentials_file_alone(self):
        assert facts(None, {'mfa_serial': 'b'}).mfa_serial == 'b'


class TestRead:
    def test_source_users_are_role_profiles_naming_it(self, aws_files):
        # botocore assumes a role only with role_arn, and not for a web
        # identity profile, one with its own credential_daemon, or one
        # with credential_source too, so only admin and ops use ci's keys.
        config, credentials = aws_files
        config.write_text(
            '[profile ci]\nregion = x\n'
            '[profile admin]\nrole_arn = a\nsource_profile = ci\n'
            '[profile nobody]\nsource_profile = ci\n'
            '[profile web]\nrole_arn = a\nsource_profile = ci\n'
            'web_identity_token_file = /t\n'
            '[profile daemon]\nrole_arn = a\nsource_profile = ci\n'
            'credential_daemon = x\n'
            '[profile both]\nrole_arn = a\nsource_profile = ci\n'
            'credential_source = Environment\n'
            '[profile other]\nrole_arn = a\nsource_profile = base\n'
        )
        credentials.write_text(
            '[ci]\naws_access_key_id = AKIA\n'
            '[ops]\nrole_arn = b\nsource_profile = ci\n'
        )
        result = profile_keys.read(botocore.session.Session(), 'ci')
        assert result.source_users == ('admin', 'ops')

    def test_the_paths_expand_variables(self, aws_files, monkeypatch):
        _, credentials = aws_files
        credentials.write_text('[ci]\naws_access_key_id = AKIA\n')
        monkeypatch.setenv('CREDS_DIR', str(credentials.parent))
        monkeypatch.setenv(
            'AWS_SHARED_CREDENTIALS_FILE', '$CREDS_DIR/credentials'
        )
        result = profile_keys.read(botocore.session.Session(), 'ci')
        assert result.files[CREDENTIALS_FILE] == '$CREDS_DIR/credentials'
        assert result.credentials == {'aws_access_key_id': 'AKIA'}

    def test_the_config_section_as_written(self, aws_files):
        config, _ = aws_files
        config.write_text('[profile default]\nregion = x\n')
        result = profile_keys.read(botocore.session.Session(), 'default')
        assert result.config_section == 'profile default'


class TestReread:
    def test_reads_the_files_as_they_are_now(self, aws_files):
        config, credentials = aws_files
        credentials.write_text('[ci]\naws_access_key_id = AKIA\n')
        before = profile_keys.read(botocore.session.Session(), 'ci')
        config.write_text('[profile ci]\ncredential_daemon = keys.ci\n')
        after = profile_keys.reread(before)
        assert before.daemon_setting.name is None
        assert after.daemon_setting.name == 'keys.ci'
        assert (after.files, after.paths) == (before.files, before.paths)

    def test_source_users_from_the_credentials_file_count(self, aws_files):
        _, credentials = aws_files
        credentials.write_text(
            '[ci]\naws_access_key_id = AKIA\n'
            '[ops]\nrole_arn = a\nsource_profile = ci\n'
        )
        result = profile_keys.read(botocore.session.Session(), 'ci')
        assert result.source_users == ('ops',)
