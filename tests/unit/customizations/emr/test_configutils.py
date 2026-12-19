# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import pytest
from botocore.configloader import load_config

from awscli.customizations.emr.configutils import ConfigWriter
from awscli.testutils import mock


def _session(config_file, profile):
    session = mock.Mock()
    session.get_config_variable.side_effect = lambda key: {
        'config_file': str(config_file),
        'profile': profile,
    }[key]
    return session


@pytest.mark.parametrize(
    'existing_config', ['', "[profile 'my dev']\noutput = json\n"]
)
def test_profile_name_with_spaces_round_trips(tmp_path, existing_config):
    config_file = tmp_path / 'config'
    config_file.write_text(existing_config)

    ConfigWriter(_session(config_file, 'my dev')).update_config(
        'service_role', 'EMR_DefaultRole'
    )

    profiles = load_config(str(config_file))['profiles']
    assert list(profiles) == ['my dev']
    assert profiles['my dev']['emr'] == {'service_role': 'EMR_DefaultRole'}


@pytest.mark.parametrize(
    'profile, header',
    [
        (None, '[default]'),
        ('default', '[profile default]'),
        ('dev', '[profile dev]'),
    ],
)
def test_section_header_unchanged_without_spaces(tmp_path, profile, header):
    config_file = tmp_path / 'config'
    config_file.write_text('')

    ConfigWriter(_session(config_file, profile)).update_config(
        'service_role', 'EMR_DefaultRole'
    )

    assert config_file.read_text().splitlines()[0] == header
