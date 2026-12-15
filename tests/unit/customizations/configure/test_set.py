# Copyright 2016 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import os

import pytest

from awscli.customizations.configure.set import ConfigureSetCommand
from awscli.customizations.exceptions import ParamValidationError
from awscli.testutils import mock, unittest

from . import FakeSession


class TestConfigureSetCommand(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession({'config_file': 'myconfigfile'})
        self.fake_credentials_filename = os.path.expanduser(
            '~/fake_credentials_filename'
        )
        self.session.profile = None
        self.config_writer = mock.Mock()

    def test_configure_set_command(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['region', 'us-west-2'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'default', 'region': 'us-west-2'},
            'myconfigfile',
            check_permissions=False,
        )

    def test_configure_set_command_dotted(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['plugins.foo', 'true'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'plugins', 'foo': 'true'},
            'myconfigfile',
            check_permissions=False,
        )

    def test_configure_set_command_dotted_with_default_profile(self):
        self.session.variables['profile'] = 'default'
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(
            args=['emr.instance_profile', 'my_ip_emr'], parsed_globals=None
        )
        self.config_writer.update_config.assert_called_with(
            {
                '__section__': 'default',
                'emr': {'instance_profile': 'my_ip_emr'},
            },
            'myconfigfile',
            check_permissions=False,
        )

    def test_configure_set_handles_predefined_plugins_section(self):
        self.session.variables['profile'] = 'default'
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['plugins.foo', 'mypackage'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'plugins', 'foo': 'mypackage'},
            'myconfigfile',
            check_permissions=False,
        )

    def test_configure_set_command_dotted_with_profile(self):
        self.session.profile = 'emr-dev'
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(
            args=['emr.instance_profile', 'my_ip_emr'], parsed_globals=None
        )
        self.config_writer.update_config.assert_called_with(
            {
                '__section__': 'profile emr-dev',
                'emr': {'instance_profile': 'my_ip_emr'},
            },
            'myconfigfile',
            check_permissions=False,
        )

    def test_configure_set_with_profile(self):
        self.session.profile = 'testing'
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['region', 'us-west-2'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'profile testing', 'region': 'us-west-2'},
            'myconfigfile',
            check_permissions=False,
        )

    def test_configure_set_triple_dotted(self):
        # aws configure set default.s3.signature_version s3v4
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(
            args=['default.s3.signature_version', 's3v4'], parsed_globals=None
        )
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'default', 's3': {'signature_version': 's3v4'}},
            'myconfigfile',
            check_permissions=False,
        )

    def test_configure_set_with_profile_nested(self):
        # aws configure set default.s3.signature_version s3v4
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(
            args=['profile.foo.s3.signature_version', 's3v4'],
            parsed_globals=None,
        )
        self.config_writer.update_config.assert_called_with(
            {
                '__section__': 'profile foo',
                's3': {'signature_version': 's3v4'},
            },
            'myconfigfile',
            check_permissions=False,
        )

    def test_access_key_written_to_shared_credentials_file(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['aws_access_key_id', 'foo'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'default', 'aws_access_key_id': 'foo'},
            self.fake_credentials_filename,
            check_permissions=True,
        )

    def test_secret_key_written_to_shared_credentials_file(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['aws_secret_access_key', 'foo'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'default', 'aws_secret_access_key': 'foo'},
            self.fake_credentials_filename,
            check_permissions=True,
        )

    def test_session_token_written_to_shared_credentials_file(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['aws_session_token', 'foo'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'default', 'aws_session_token': 'foo'},
            self.fake_credentials_filename,
            check_permissions=True,
        )

    def test_security_token_written_to_shared_credentials_file(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['aws_security_token', 'foo'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'default', 'aws_security_token': 'foo'},
            self.fake_credentials_filename,
            check_permissions=True,
        )

    def test_access_key_written_to_shared_credentials_file_profile(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(
            args=['profile.foo.aws_access_key_id', 'bar'], parsed_globals=None
        )
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'foo', 'aws_access_key_id': 'bar'},
            self.fake_credentials_filename,
            check_permissions=True,
        )

    def test_credential_set_profile_with_space(self):
        self.session.profile = 'some profile'
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['aws_session_token', 'foo'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'some profile', 'aws_session_token': 'foo'},
            self.fake_credentials_filename,
            check_permissions=True,
        )

    def test_credential_set_profile_with_space_dotted(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(
            args=['profile.some profile.aws_session_token', 'foo'],
            parsed_globals=None,
        )
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'some profile', 'aws_session_token': 'foo'},
            self.fake_credentials_filename,
            check_permissions=True,
        )

    def test_configure_set_with_profile_with_space(self):
        self.session.profile = 'some profile'
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['region', 'us-west-2'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': "profile 'some profile'", 'region': 'us-west-2'},
            'myconfigfile',
            check_permissions=False,
        )

    def test_configure_set_with_profile_with_space_dotted(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(
            args=['profile.some profile.region', 'us-west-2'],
            parsed_globals=None,
        )
        self.config_writer.update_config.assert_called_with(
            {'__section__': "profile 'some profile'", 'region': 'us-west-2'},
            'myconfigfile',
            check_permissions=False,
        )

    def test_credential_set_profile_with_tab(self):
        self.session.profile = 'some\tprofile'
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(args=['aws_session_token', 'foo'], parsed_globals=None)
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'some\tprofile', 'aws_session_token': 'foo'},
            self.fake_credentials_filename,
            check_permissions=True,
        )

    def test_configure_set_with_profile_with_tab_dotted(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(
            args=['profile.some\tprofile.region', 'us-west-2'],
            parsed_globals=None,
        )
        self.config_writer.update_config.assert_called_with(
            {'__section__': "profile 'some\tprofile'", 'region': 'us-west-2'},
            'myconfigfile',
            check_permissions=False,
        )

    def test_set_top_level_property_in_subsection(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(
            args=['sso_region', 'us-west-2', '--sso-session', 'my-session'],
            parsed_globals=None,
        )
        self.config_writer.update_config.assert_called_with(
            {
                '__section__': 'sso-session my-session',
                'sso_region': 'us-west-2',
            },
            'myconfigfile',
        )

    def test_set_nested_property_in_subsection(self):
        set_command = ConfigureSetCommand(self.session, self.config_writer)
        set_command(
            args=[
                '--services',
                'my-services',
                's3.endpoint_url',
                'http://localhost:4566',
            ],
            parsed_globals=None,
        )
        self.config_writer.update_config.assert_called_with(
            {
                '__section__': 'services my-services',
                's3': {'endpoint_url': 'http://localhost:4566'},
            },
            'myconfigfile',
        )


class _FileSession(FakeSession):
    def __init__(self, config_file, credentials_file, **kwargs):
        super().__init__({'config_file': config_file}, **kwargs)
        self._credentials_file = credentials_file

    def get_config_variable(self, name, methods=None):
        if name == 'credentials_file':
            return self._credentials_file
        return super().get_config_variable(name, methods)


@pytest.fixture
def files(tmp_path):
    return tmp_path / 'config', tmp_path / 'credentials'


def _set(files, args, profile=None, profile_variable=None):
    config, credentials = files
    session = _FileSession(str(config), str(credentials), profile=profile)
    if profile_variable is not None:
        session.variables['profile'] = profile_variable
    return ConfigureSetCommand(session)(args=args, parsed_globals=None)


def test_set_creates_subsection_in_new_config_file(files):
    config, _ = files
    rc = _set(files, ['sso_region', 'us-west-2', '--sso-session', 'my sess'])
    assert rc == 0
    assert (
        config.read_text()
        == "[sso-session 'my sess']\nsso_region = us-west-2\n"
    )


def test_set_updates_only_the_named_subsection(files):
    config, _ = files
    config.write_text(
        '[sso-session a]\nsso_region = us-east-1\n\n'
        '[sso-session b]\nsso_region = us-east-1\n'
    )
    _set(files, ['sso_region', 'eu-west-1', '--sso-session', 'b'])
    assert config.read_text() == (
        '[sso-session a]\nsso_region = us-east-1\n\n'
        '[sso-session b]\nsso_region = eu-west-1\n'
    )


def test_set_nested_subsection_property_writes_indented_block(files):
    config, _ = files
    _set(files, ['--services', 'svc', 's3.endpoint_url', 'http://localhost'])
    assert config.read_text() == (
        '[services svc]\ns3 =\n    endpoint_url = http://localhost\n'
    )


def test_set_deeply_nested_subsection_property_is_rejected(files):
    config, _ = files
    with pytest.raises(ParamValidationError, match='Deep nesting'):
        _set(files, ['--services', 'svc', 'a.b.c', 'v'])
    assert not config.exists()


def test_set_rejects_invalid_subsection_name(files):
    config, _ = files
    with pytest.raises(ParamValidationError, match='--sso-session'):
        _set(files, ['sso_region', 'us-west-2', '--sso-session', '!bad'])
    assert not config.exists()


def test_set_dotted_name_uses_profile_variable_when_session_has_none(files):
    config, _ = files
    _set(files, ['emr.instance_profile', 'ip'], profile_variable='dev')
    assert config.read_text() == (
        '[profile dev]\nemr =\n    instance_profile = ip\n'
    )


def test_set_dotted_name_falls_back_to_default_profile(files):
    config, _ = files
    _set(files, ['emr.instance_profile', 'ip'])
    assert config.read_text() == (
        '[default]\nemr =\n    instance_profile = ip\n'
    )


def test_set_credentials_go_to_credentials_file_for_the_profile(files):
    config, credentials = files
    _set(files, ['aws_access_key_id', 'AKID'], profile='dev')
    assert credentials.read_text() == '[dev]\naws_access_key_id = AKID\n'
    assert not config.exists()
