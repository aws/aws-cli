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
from argparse import Namespace

from botocore.exceptions import ConfigParseError

from awscli.compat import StringIO
from awscli.customizations.configure.list import ConfigureListCommand
from awscli.testutils import mock, unittest

from . import FakeSession


class TestConfigureListCommand(unittest.TestCase):
    def test_configure_list_command_nothing_set(self):
        # Test the case where the user only wants to change a single_value.
        session = FakeSession(
            all_variables={'config_file': '/config/location'}
        )
        session.full_config = {
            'profiles': {'default': {'region': 'AWS_DEFAULT_REGION'}}
        }
        stream = StringIO()
        self.configure_list = ConfigureListCommand(session, stream)
        self.configure_list(args=[], parsed_globals=None)
        rendered = stream.getvalue()
        self.assertRegex(rendered, r'profile\s+: <not set>')
        self.assertRegex(rendered, r'access_key\s+: <not set>')
        self.assertRegex(rendered, r'secret_key\s+: <not set>')
        self.assertRegex(rendered, r'region\s+: <not set>')

    def test_configure_from_env(self):
        env_vars = {'profile': 'myprofilename'}
        session = FakeSession(
            all_variables={'config_file': '/config/location'},
            environment_vars=env_vars,
        )
        session.session_var_map = {'profile': (None, "PROFILE_ENV_VAR")}
        session.full_config = {
            'profiles': {'default': {'region': 'AWS_DEFAULT_REGION'}}
        }
        stream = StringIO()
        self.configure_list = ConfigureListCommand(session, stream)
        self.configure_list(args=[], parsed_globals=None)
        rendered = stream.getvalue()
        self.assertRegex(
            rendered, r'profile\s+: myprofilename\s+: env\s+: PROFILE_ENV_VAR'
        )

    def test_configure_from_config_file(self):
        config_file_vars = {'region': 'us-west-2'}
        session = FakeSession(
            all_variables={'config_file': '/config/location'},
            config_file_vars=config_file_vars,
        )
        session.session_var_map = {'region': ('region', "AWS_DEFAULT_REGION")}
        session.full_config = {
            'profiles': {'default': {'region': 'AWS_DEFAULT_REGION'}}
        }
        stream = StringIO()
        self.configure_list = ConfigureListCommand(session, stream)
        self.configure_list(args=[], parsed_globals=None)
        rendered = stream.getvalue()
        self.assertRegex(
            rendered,
            r'region\s+: us-west-2\s+: config-file\s+: /config/location',
        )

    def test_configure_from_multiple_sources(self):
        # Here the profile is from an env var, the
        # region is from the config file, and the credentials
        # are from an iam-role.
        env_vars = {'profile': 'myprofilename'}
        config_file_vars = {'region': 'us-west-2'}
        credentials = mock.Mock()
        credentials.access_key = 'access_key'
        credentials.secret_key = 'secret_key'
        credentials.method = 'iam-role'
        session = FakeSession(
            all_variables={'config_file': '/config/location'},
            environment_vars=env_vars,
            config_file_vars=config_file_vars,
            credentials=credentials,
        )
        session.session_var_map = {
            'region': ('region', 'AWS_DEFAULT_REGION'),
            'profile': ('profile', 'AWS_DEFAULT_PROFILE'),
        }
        session.full_config = {
            'profiles': {'default': {'region': 'AWS_DEFAULT_REGION'}}
        }
        stream = StringIO()
        self.configure_list = ConfigureListCommand(session, stream)
        self.configure_list(args=[], parsed_globals=None)
        rendered = stream.getvalue()
        # The profile came from an env var.
        self.assertRegex(
            rendered,
            r'profile\s+: myprofilename\s+: env\s+: AWS_DEFAULT_PROFILE',
        )
        # The region came from the config file.
        self.assertRegex(
            rendered,
            r'region\s+: us-west-2\s+: config-file\s+: /config/location',
        )
        # The credentials came from an IAM role.  Note how we're
        # also checking that the access_key/secret_key are masked
        # with '*' chars except for the last 4 chars.
        self.assertRegex(rendered, r'access_key\s+: \*+_key\s+: iam-role')
        self.assertRegex(rendered, r'secret_key\s+: \*+_key\s+: iam-role')

    def test_configure_region_from_imds(self):
        session = FakeSession(all_variables={'region': 'from-imds'})
        stream = StringIO()
        self.configure_list = ConfigureListCommand(session, stream)
        self.configure_list(args=[], parsed_globals=None)
        rendered = stream.getvalue()
        self.assertRegex(rendered, r'region\s+: from-imds\s+: imds')

    def test_configure_from_args(self):
        parsed_globals = Namespace(profile='foo')
        env_vars = {'profile': 'myprofilename'}
        session = FakeSession(
            all_variables={'config_file': '/config/location'},
            profile='foo',
            environment_vars=env_vars,
        )
        session.session_var_map = {'profile': (None, ['AWS_PROFILE'])}
        session.full_config = {'profiles': {'foo': {'region': 'AWS_REGION'}}}
        stream = StringIO()
        self.configure_list = ConfigureListCommand(session, stream)
        self.configure_list(args=[], parsed_globals=parsed_globals)
        rendered = stream.getvalue()
        self.assertRegex(rendered, r'profile\s+: foo\s+: manual\s+: --profile')


class TestTypeColumn(unittest.TestCase):
    """The TYPE column lines up for a profile in the credential daemon,
    and every other profile prints as before."""

    DAEMON_PROFILE = {'credential_daemon': 'login.dev'}

    def session(self, method, profile_config=None):
        credentials = mock.Mock()
        credentials.access_key = 'AKIAEXAMPLEEXAMPLEAKJU'
        credentials.secret_key = 'secretEXAMPLEsecretBjsm'
        credentials.method = method
        session = FakeSession(
            all_variables={'config_file': '/config/location'},
            profile='dev',
            config_file_vars={'region': 'us-west-2'},
            credentials=credentials,
        )
        session.session_var_map = {
            'region': ('region', 'AWS_DEFAULT_REGION'),
            'profile': (None, ['AWS_PROFILE']),
        }
        session.full_config = {'profiles': {'dev': profile_config or {}}}
        return session

    def render(self, method, profile_config=None):
        stream = StringIO()
        ConfigureListCommand(self.session(method, profile_config), stream)(
            args=[], parsed_globals=Namespace(profile='dev')
        )
        return stream.getvalue()

    def printed_before_credentials(self, profile_config=None):
        # What was printed when the credential lookup started, which can
        # prompt, such as for an MFA code.
        session = self.session('credential-daemon', profile_config)
        stream = StringIO()
        credentials = session.get_credentials()
        seen = []

        def get_credentials():
            seen.append(stream.getvalue())
            return credentials

        session.get_credentials = get_credentials
        ConfigureListCommand(session, stream)(
            args=[], parsed_globals=Namespace(profile='dev')
        )
        return seen[0]

    def test_credential_daemon_rows_line_up(self):
        assert self.render('credential-daemon', self.DAEMON_PROFILE) == (
            'NAME       : VALUE                    : TYPE              : LOCATION\n'
            'profile    : dev                      : manual            : --profile\n'
            'access_key : ****************AKJU     : credential-daemon : \n'
            'secret_key : ****************Bjsm     : credential-daemon : \n'
            'region     : us-west-2                : config-file       : /config/location\n'
        )

    def test_other_types_print_as_before(self):
        assert self.render('iam-role') == (
            'NAME       : VALUE                    : TYPE             : LOCATION\n'
            'profile    : dev                      : manual           : --profile\n'
            'access_key : ****************AKJU     : iam-role         : \n'
            'secret_key : ****************Bjsm     : iam-role         : \n'
            'region     : us-west-2                : config-file      : /config/location\n'
        )

    def test_longer_upstream_types_print_as_before(self):
        # Only the credential daemon's type widens the column.
        rendered = self.render('shared-credentials-file')
        assert rendered.startswith(
            'NAME       : VALUE                    : TYPE             : LOCATION\n'
        )
        assert (
            'access_key : ****************AKJU     : shared-credentials-file : \n'
        ) in rendered

    def test_header_and_profile_print_before_the_credential_lookup(self):
        # As upstream: a prompt during the lookup comes after them.
        assert self.printed_before_credentials(self.DAEMON_PROFILE) == (
            'NAME       : VALUE                    : TYPE              : LOCATION\n'
            'profile    : dev                      : manual            : --profile\n'
        )

    def test_other_profiles_print_the_header_before_the_lookup(self):
        assert self.printed_before_credentials() == (
            'NAME       : VALUE                    : TYPE             : LOCATION\n'
            'profile    : dev                      : manual           : --profile\n'
        )

    def test_a_daemon_profile_whose_keys_come_from_elsewhere_lines_up(self):
        # The width comes from the profile's credential_daemon, before the
        # lookup. For example, with AWS_ACCESS_KEY_ID set for the default
        # profile, the env rows get the wider column.
        assert self.render('env', self.DAEMON_PROFILE) == (
            'NAME       : VALUE                    : TYPE              : LOCATION\n'
            'profile    : dev                      : manual            : --profile\n'
            'access_key : ****************AKJU     : env               : \n'
            'secret_key : ****************Bjsm     : env               : \n'
            'region     : us-west-2                : config-file       : /config/location\n'
        )

    def test_the_default_profile_lines_up_too(self):
        session = self.session('credential-daemon')
        session.profile = None
        session.full_config = {'profiles': {'default': self.DAEMON_PROFILE}}
        stream = StringIO()
        ConfigureListCommand(session, stream)(args=[], parsed_globals=None)
        assert stream.getvalue().startswith(
            'NAME       : VALUE                    : TYPE              : LOCATION\n'
        )

    def test_a_config_that_cant_be_read_fails_after_the_header(self):
        # The lookups raise the config's error, as before.
        error = ConfigParseError(path='/config/location')

        class UnreadableConfig(FakeSession):
            @property
            def full_config(self):
                raise error

            @full_config.setter
            def full_config(self, value):
                pass

        session = UnreadableConfig(
            all_variables={'config_file': '/config/location'}, profile='dev'
        )
        session.get_credentials = mock.Mock(side_effect=error)
        stream = StringIO()
        with self.assertRaises(ConfigParseError):
            ConfigureListCommand(session, stream)(
                args=[], parsed_globals=Namespace(profile='dev')
            )
        assert stream.getvalue() == (
            'NAME       : VALUE                    : TYPE             : LOCATION\n'
            'profile    : dev                      : manual           : --profile\n'
        )

    def test_a_failed_lookup_prints_the_rows_before_it(self):
        # As before: the header and the profile row, then the error.
        session = FakeSession(
            all_variables={'config_file': '/config/location'}, profile='dev'
        )
        session.get_credentials = mock.Mock(side_effect=RuntimeError('boom'))
        stream = StringIO()
        with self.assertRaises(RuntimeError):
            ConfigureListCommand(session, stream)(
                args=[], parsed_globals=Namespace(profile='dev')
            )
        assert stream.getvalue() == (
            'NAME       : VALUE                    : TYPE             : LOCATION\n'
            'profile    : dev                      : manual           : --profile\n'
        )
