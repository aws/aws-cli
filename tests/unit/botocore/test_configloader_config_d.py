# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import os

import botocore.exceptions
import pytest
from botocore.configloader import load_config
from botocore.credentials import ConfigProvider
from botocore.session import Session


@pytest.fixture
def config_dir(tmp_path):
    directory = tmp_path / '.aws'
    directory.mkdir()
    return directory


@pytest.fixture
def config_file(config_dir):
    return config_dir / 'config'


@pytest.fixture
def config_d(config_file):
    directory = config_file.parent / (config_file.name + '.d')
    directory.mkdir()
    return directory


def _write(path, contents):
    with open(path, 'w', encoding='utf-8') as f:
        f.write(contents)
    return path


class TestConfigDDirectory:
    def test_absent_config_d_does_not_change_loaded_config(self, config_file):
        _write(
            config_file,
            '[default]\nregion = us-west-2\n\n'
            '[profile work]\nregion = us-east-1\n',
        )
        assert not (config_file.parent / 'config.d').exists()
        loaded = load_config(str(config_file))
        assert loaded['profiles'] == {
            'default': {'region': 'us-west-2'},
            'work': {'region': 'us-east-1'},
        }
        assert loaded['sso_sessions'] == {}
        assert loaded['services'] == {}

    def test_missing_config_and_absent_config_d_raises_config_not_found(
        self, config_file
    ):
        with pytest.raises(botocore.exceptions.ConfigNotFound) as excinfo:
            load_config(str(config_file))
        assert str(config_file) in str(excinfo.value)

    def test_drop_in_files_are_merged_into_profiles(
        self, config_file, config_d
    ):
        _write(config_file, '[default]\nregion = us-west-2\n')
        _write(config_d / '10-work', '[profile work]\nregion = us-east-1\n')
        _write(
            config_d / '20-personal.ini',
            '[profile personal]\nregion = eu-west-1\n',
        )

        loaded = load_config(str(config_file))
        assert loaded['profiles'] == {
            'default': {'region': 'us-west-2'},
            'work': {'region': 'us-east-1'},
            'personal': {'region': 'eu-west-1'},
        }

    def test_primary_config_has_precedence_over_drop_ins(
        self, config_file, config_d
    ):
        _write(config_file, '[profile shared]\nregion = us-west-2\n')
        _write(
            config_d / '10-work',
            '[profile shared]\nregion = eu-west-1\noutput = json\n',
        )

        loaded = load_config(str(config_file))
        # Sections are not deep merged, so the primary config's shared
        # profile completely overrides the drop-in's shared profile.
        assert loaded['profiles'] == {'shared': {'region': 'us-west-2'}}

    def test_drop_in_files_merge_in_sorted_filename_order(
        self, config_file, config_d
    ):
        _write(config_file, '[default]\nregion = us-west-2\n')
        # Create the files out of order to verify that ordering is based on
        # file name rather than filesystem enumeration or creation order.
        _write(
            config_d / '30-third.conf',
            '[profile shared]\nregion = ap-south-1\n',
        )
        _write(config_d / '10-first', '[profile shared]\nregion = us-east-1\n')
        _write(
            config_d / '20-second.ini',
            '[profile shared]\nregion = eu-west-1\n',
        )

        loaded = load_config(str(config_file))
        assert loaded['profiles']['shared'] == {'region': 'us-east-1'}

    def test_hidden_files_are_ignored(self, config_file, config_d):
        _write(config_file, '[default]\nregion = us-west-2\n')
        _write(config_d / '.hidden', '[profile hidden]\nregion = us-east-1\n')
        _write(config_d / '.malformed', 'not a valid ini section\n')
        _write(config_d / '10-work', '[profile work]\nregion = eu-west-1\n')

        loaded = load_config(str(config_file))
        assert set(loaded['profiles']) == {'default', 'work'}

    def test_non_regular_files_are_ignored(self, config_file, config_d):
        _write(config_file, '[default]\nregion = us-west-2\n')
        nested = config_d / 'nested'
        nested.mkdir()
        _write(nested / 'config', '[profile nested]\nregion = us-east-1\n')
        _write(config_d / '10-work', '[profile work]\nregion = eu-west-1\n')

        loaded = load_config(str(config_file))
        assert set(loaded['profiles']) == {'default', 'work'}

    def test_config_d_loaded_when_primary_config_is_absent(self, config_d):
        _write(config_d / '10-work', '[profile work]\nregion = us-east-1\n')
        _write(config_d / '20-personal', '[default]\nregion = eu-west-1\n')

        loaded = load_config(str(config_d.parent / 'config'))
        assert loaded['profiles'] == {
            'default': {'region': 'eu-west-1'},
            'work': {'region': 'us-east-1'},
        }

    @pytest.mark.parametrize(
        'contents',
        [
            '[profile malformed\nregion = us-east-1\n',
            'not an ini section\n',
            '[profile malformed]\ns3 =\n  bad subsection line\n',
        ],
    )
    def test_malformed_drop_in_raises_config_parse_error(
        self, config_file, config_d, contents
    ):
        _write(config_file, '[default]\nregion = us-west-2\n')
        bad_file = _write(config_d / '20-bad', contents)

        with pytest.raises(botocore.exceptions.ConfigParseError) as excinfo:
            load_config(str(config_file))
        assert str(bad_file) in str(excinfo.value)

    def test_malformed_drop_in_bad_encoding_raises_config_parse_error(
        self, config_file, config_d
    ):
        _write(config_file, '[default]\nregion = us-west-2\n')
        bad_file = config_d / '20-bad-bytes'
        # 0x81 is invalid in UTF-8 and undefined in cp1252.
        bad_file.write_bytes(b'[profile bad]\nregion = \x81\x8d\n')

        with pytest.raises(botocore.exceptions.ConfigParseError) as excinfo:
            load_config(str(config_file))
        assert str(bad_file) in str(excinfo.value)

    def test_malformed_primary_config_still_raises(
        self, config_file, config_d
    ):
        _write(config_file, 'not an ini section\n')
        _write(config_d / '10-work', '[profile work]\nregion = us-east-1\n')

        with pytest.raises(botocore.exceptions.ConfigParseError) as excinfo:
            load_config(str(config_file))
        assert str(config_file) in str(excinfo.value)

    def test_empty_drop_in_file_is_ignored(self, config_file, config_d):
        _write(config_file, '[default]\nregion = us-west-2\n')
        _write(config_d / '00-empty', '')
        _write(config_d / '10-work', '[profile work]\nregion = us-east-1\n')

        loaded = load_config(str(config_file))
        assert set(loaded['profiles']) == {'default', 'work'}

    def test_sso_sessions_and_services_merge(self, config_file, config_d):
        _write(
            config_file,
            '[sso-session shared]\nsso_region = us-west-2\n'
            '[services main-services]\ns3 =\n  endpoint_url = https://main\n',
        )
        _write(
            config_d / '10-work',
            '[sso-session shared]\nsso_region = eu-west-1\n'
            '[sso-session work]\nsso_region = us-east-1\n'
            '[services dropin-services]\ns3 =\n  endpoint_url = https://dropin\n',
        )

        loaded = load_config(str(config_file))
        assert loaded['sso_sessions'] == {
            'shared': {'sso_region': 'us-west-2'},
            'work': {'sso_region': 'us-east-1'},
        }
        assert loaded['services'] == {
            'main-services': {'s3': {'endpoint_url': 'https://main'}},
            'dropin-services': {'s3': {'endpoint_url': 'https://dropin'}},
        }

    def test_custom_config_path_uses_matching_dot_d(self, tmp_path):
        custom_dir = tmp_path / 'custom'
        custom_dir.mkdir()
        config_file = custom_dir / 'myconfig'
        _write(config_file, '[default]\nregion = us-west-2\n')
        (custom_dir / 'myconfig.d').mkdir()
        _write(
            custom_dir / 'myconfig.d' / '10-work',
            '[profile work]\nregion = us-east-1\n',
        )
        # A sibling named config.d must not be read for a custom config path.
        (custom_dir / 'config.d').mkdir()
        _write(
            custom_dir / 'config.d' / '10-decoy',
            '[profile decoy]\nregion = eu-west-1\n',
        )

        loaded = load_config(str(config_file))
        assert set(loaded['profiles']) == {'default', 'work'}

    def test_home_expansion_uses_config_d(self, isolated_environ):
        aws_dir = os.path.join(isolated_environ, '.aws')
        os.makedirs(aws_dir)
        _write(
            os.path.join(aws_dir, 'config'), '[default]\nregion = us-west-2\n'
        )
        config_d = os.path.join(aws_dir, 'config.d')
        os.makedirs(config_d)
        _write(
            os.path.join(config_d, '10-work'),
            '[profile work]\nregion = us-east-1\n',
        )

        loaded = load_config('~/.aws/config')
        assert loaded['profiles'] == {
            'default': {'region': 'us-west-2'},
            'work': {'region': 'us-east-1'},
        }

    def test_env_var_expansion_uses_config_d(self, tmp_path, monkeypatch):
        monkeypatch.setenv('TEST_AWS_CONFIG_DIR', str(tmp_path))
        config_file = tmp_path / 'config'
        _write(config_file, '[default]\nregion = us-west-2\n')
        (tmp_path / 'config.d').mkdir()
        _write(
            tmp_path / 'config.d' / '10-work',
            '[profile work]\nregion = us-east-1\n',
        )

        loaded = load_config('$TEST_AWS_CONFIG_DIR/config')
        assert set(loaded['profiles']) == {'default', 'work'}

    def test_session_loads_profiles_from_config_d(
        self, config_file, config_d, monkeypatch, isolated_environ
    ):
        _write(config_file, '[default]\nregion = us-west-2\n')
        _write(
            config_d / '10-work',
            '[profile work]\nregion = us-east-1\noutput = json\n',
        )
        monkeypatch.setenv('AWS_CONFIG_FILE', str(config_file))

        session = Session()
        assert set(session.available_profiles) == {'default', 'work'}
        session.set_config_variable('profile', 'work')
        assert session.get_scoped_config() == {
            'region': 'us-east-1',
            'output': 'json',
        }
        assert session.get_config_variable('region') == 'us-east-1'

    def test_config_provider_reads_credentials_from_drop_in(
        self, config_file, config_d
    ):
        _write(config_file, '[default]\nregion = us-west-2\n')
        _write(
            config_d / '10-work',
            '[profile work]\n'
            'aws_access_key_id = dropin_key\n'
            'aws_secret_access_key = dropin_secret\n',
        )

        creds = ConfigProvider(str(config_file), 'work').load()
        assert creds.access_key == 'dropin_key'
        assert creds.secret_key == 'dropin_secret'

    def test_bytes_path_loads_config_d(self, config_file, config_d):
        _write(config_file, '[default]\nregion = us-west-2\n')
        drop_in = config_d / '10-work'
        _write(drop_in, '[profile work]\nregion = us-east-1\n')

        loaded = load_config(os.fsencode(str(config_file)))
        assert loaded['profiles'] == {
            'default': {'region': 'us-west-2'},
            'work': {'region': 'us-east-1'},
        }
