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
import argparse
import os

from awscli.customizations.configure.set import ConfigureSetCommand, SetTarget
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


class TestResolveTarget(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession({'config_file': 'myconfigfile'})
        self.session.profile = None
        self.command = ConfigureSetCommand(self.session, mock.Mock())

    def resolve(self, varname, value, sso_session=None, services=None):
        args = argparse.Namespace(
            varname=varname,
            value=value,
            sso_session=sso_session,
            services=services,
        )
        return self.command._resolve_target(args)

    def test_unqualified_name_uses_the_default_profile(self):
        self.assertEqual(
            self.resolve('region', 'us-west-2'),
            SetTarget(
                'default', 'region', 'us-west-2', 'config_file', 'default'
            ),
        )

    def test_unqualified_name_uses_the_session_profile(self):
        self.session.profile = 'dev'
        self.assertEqual(
            self.resolve('credential_storage', 'daemon'),
            SetTarget(
                'profile dev',
                'credential_storage',
                'daemon',
                'config_file',
                'dev',
            ),
        )

    def test_profile_qualified_name(self):
        self.assertEqual(
            self.resolve('profile.dev.s3.addressing_style', 'path'),
            SetTarget(
                'profile dev',
                's3',
                {'addressing_style': 'path'},
                'config_file',
                'dev',
            ),
        )

    def test_key_goes_to_the_credentials_file(self):
        self.session.profile = 'dev'
        self.assertEqual(
            self.resolve('aws_access_key_id', 'AKID'),
            SetTarget('dev', 'aws_access_key_id', 'AKID', 'credentials_file'),
        )

    def test_plugins_section_is_not_a_profile(self):
        self.assertEqual(
            self.resolve('plugins.foo', 'true'),
            SetTarget('plugins', 'foo', 'true', 'config_file'),
        )

    def test_sso_session(self):
        self.assertEqual(
            self.resolve('sso_region', 'us-east-1', sso_session='acme'),
            SetTarget(
                'sso-session acme',
                'sso_region',
                'us-east-1',
                'config_file',
                subsection=('sso-session', 'acme'),
            ),
        )

    def test_services_nested(self):
        self.assertEqual(
            self.resolve(
                's3.endpoint_url', 'http://localhost', services='local'
            ),
            SetTarget(
                'services local',
                's3',
                {'endpoint_url': 'http://localhost'},
                'config_file',
                subsection=('services', 'local'),
            ),
        )


class TestSetCredentialStorage(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession(
            {
                'config_file': 'myconfigfile',
                'credentials_file': 'does-not-exist-credentials',
            }
        )
        self.session.profile = 'dev'
        self.config_writer = mock.Mock()
        self.command = ConfigureSetCommand(self.session, self.config_writer)

    def test_invalid_value_writes_nothing(self):
        with self.assertRaises(ParamValidationError):
            self.command(
                args=['credential_storage', 'daemn'], parsed_globals=None
            )
        self.config_writer.update_config.assert_not_called()

    def test_valid_value_is_written_as_typed(self):
        self.command(
            args=['credential_storage', 'Daemon'], parsed_globals=None
        )
        self.config_writer.update_config.assert_called_with(
            {'__section__': 'profile dev', 'credential_storage': 'Daemon'},
            'myconfigfile',
            check_permissions=False,
        )

    def test_sso_session_invalid_value_writes_nothing(self):
        with self.assertRaises(ParamValidationError):
            self.command(
                args=['credential_storage', 'daemn', '--sso-session', 'acme'],
                parsed_globals=None,
            )
        self.config_writer.update_config.assert_not_called()
