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

import pytest

from awscli.compat import StringIO
from awscli.customizations.configure import SubsectionNotFoundError
from awscli.customizations.configure.get import ConfigureGetCommand
from awscli.testutils import unittest

from . import FakeSession


class TestConfigureGetCommand(unittest.TestCase):
    def create_command(self, session):
        stdout = StringIO()
        stderr = StringIO()
        command = ConfigureGetCommand(session, stdout, stderr)
        return stdout, stderr, command

    def test_configure_get_command(self):
        session = FakeSession({})
        session.config['region'] = 'us-west-2'
        stream, error_stream, config_get = self.create_command(session)
        config_get(args=['region'], parsed_globals=None)
        rendered = stream.getvalue()
        self.assertEqual(rendered.strip(), 'us-west-2')

    def test_configure_get_command_no_exist(self):
        no_vars_defined = {}
        session = FakeSession(no_vars_defined)
        stream, error_stream, config_get = self.create_command(session)
        rc = config_get(args=['region'], parsed_globals=None)
        rendered = stream.getvalue()
        # If a config value does not exist, we don't print any output.
        self.assertEqual(rendered, '')
        # And we exit with an rc of 1.
        self.assertEqual(rc, 1)

    def test_dotted_get(self):
        session = FakeSession({})
        session.full_config = {'plugins': {'bar': 'true'}}
        stream, error_stream, config_get = self.create_command(session)
        config_get(args=['plugins.bar'], parsed_globals=None)
        rendered = stream.getvalue()
        self.assertEqual(rendered.strip(), 'true')

    def test_dotted_get_with_profile(self):
        session = FakeSession({})
        session.full_config = {
            'profiles': {'emr-dev': {'emr': {'instance_profile': 'my_ip'}}}
        }
        session.config = {'emr': {'instance_profile': 'my_ip'}}
        stream, error_stream, config_get = self.create_command(session)
        config_get(args=['emr-dev.emr.instance_profile'], parsed_globals=None)
        rendered = stream.getvalue()
        self.assertEqual(rendered.strip(), 'my_ip')

    def test_get_from_profile(self):
        session = FakeSession({})
        session.full_config = {
            'profiles': {'testing': {'aws_access_key_id': 'access_key'}}
        }
        stream, error_stream, config_get = self.create_command(session)
        config_get = ConfigureGetCommand(session, stream)
        config_get(
            args=['profile.testing.aws_access_key_id'], parsed_globals=None
        )
        rendered = stream.getvalue()
        self.assertEqual(rendered.strip(), 'access_key')

    def test_get_nested_attribute(self):
        session = FakeSession({})
        session.full_config = {
            'profiles': {'testing': {'s3': {'signature_version': 's3v4'}}}
        }
        stream, error_stream, config_get = self.create_command(session)
        config_get(
            args=['profile.testing.s3.signature_version'], parsed_globals=None
        )
        rendered = stream.getvalue()
        self.assertEqual(rendered.strip(), 's3v4')

    def test_get_nested_attribute_from_default(self):
        session = FakeSession({})
        session.full_config = {
            'profiles': {'default': {'s3': {'signature_version': 's3v4'}}}
        }
        stream, error_stream, config_get = self.create_command(session)
        config_get(args=['default.s3.signature_version'], parsed_globals=None)
        rendered = stream.getvalue()
        self.assertEqual(rendered.strip(), 's3v4')

    def test_get_nested_attribute_from_default_does_not_exist(self):
        session = FakeSession({})
        session.full_config = {'profiles': {}}
        stream, error_stream, config_get = self.create_command(session)
        config_get(args=['default.s3.signature_version'], parsed_globals=None)
        rendered = stream.getvalue()
        self.assertEqual(rendered.strip(), '')

    def test_get_nested_attribute_from_implicit_default(self):
        session = FakeSession({})
        session.full_config = {
            'profiles': {'default': {'s3': {'signature_version': 's3v4'}}}
        }
        stream, error_stream, config_get = self.create_command(session)
        config_get(args=['s3.signature_version'], parsed_globals=None)
        rendered = stream.getvalue()
        self.assertEqual(rendered.strip(), 's3v4')

    def test_get_section_returns_error(self):
        session = FakeSession({})
        session.full_config = {
            'profiles': {'default': {'s3': {'signature_version': 's3v4'}}}
        }
        session.config = {'s3': {'signature_version': 's3v4'}}
        stream, error_stream, config_get = self.create_command(session)
        rc = config_get(args=['s3'], parsed_globals=None)
        self.assertEqual(rc, 1)

        error_message = error_stream.getvalue()
        expected_message = (
            'varname (s3) must reference a value, not a section or '
            'sub-section.'
        )
        self.assertEqual(error_message, expected_message)
        self.assertEqual(stream.getvalue(), '')

    def test_get_non_string_returns_error(self):
        # This should never happen, but we handle this case so we should
        # test it.
        session = FakeSession({})
        session.full_config = {'profiles': {'default': {'foo': object()}}}
        stream, error_stream, config_get = self.create_command(session)
        rc = config_get(args=['foo'], parsed_globals=None)
        self.assertEqual(rc, 1)
        self.assertEqual(stream.getvalue(), '')
        self.assertEqual(error_stream.getvalue(), '')


class TestConfigureGetCommandSubSections(unittest.TestCase):
    def create_command(self, session):
        stdout = StringIO()
        stderr = StringIO()
        command = ConfigureGetCommand(session, stdout, stderr)
        return stdout, stderr, command

    def test_get_simple_property(self):
        session = FakeSession({})
        session.full_config = {
            'sso_sessions': {
                'my-session': {
                    'sso_region': 'us-west-2',
                    'sso_start_url': 'https://example.awsapps.com/start',
                }
            }
        }
        stream, error_stream, config_get = self.create_command(session)
        rc = config_get(
            args=['--sso-session', 'my-session', 'sso_region'],
            parsed_globals=None,
        )
        rendered = stream.getvalue()
        self.assertEqual(rendered.strip(), 'us-west-2')
        self.assertEqual(rc, 0)

    def test_get_nested_property(self):
        session = FakeSession({})
        session.full_config = {
            'services': {
                'my-services': {
                    's3': {
                        'endpoint_url': 'http://localhost:4566',
                    }
                }
            }
        }
        stream, error_stream, config_get = self.create_command(session)
        rc = config_get(
            args=['--services', 'my-services', 's3.endpoint_url'],
            parsed_globals=None,
        )
        rendered = stream.getvalue()
        self.assertEqual(rendered.strip(), 'http://localhost:4566')
        self.assertEqual(rc, 0)

    def test_non_existent_property_returns_exit_code_1(self):
        session = FakeSession({})
        session.full_config = {
            'sso_sessions': {'my-session': {'sso_region': 'us-west-2'}}
        }
        stream, _, config_get = self.create_command(session)
        rc = config_get(
            args=['--sso-session', 'my-session', 'non_existent_property'],
            parsed_globals=None,
        )

        self.assertEqual(rc, 1)
        self.assertEqual(stream.getvalue(), '')


def _get_command(session):
    stdout = StringIO()
    stderr = StringIO()
    return stdout, stderr, ConfigureGetCommand(session, stdout, stderr)


def test_predefined_section_falls_back_to_profile_named_like_the_section():
    session = FakeSession({})
    session.full_config = {'profiles': {'plugins': {'foo': 'bar'}}}
    stdout, _, command = _get_command(session)
    rc = command(args=['plugins.foo'], parsed_globals=None)
    assert rc == 0
    assert stdout.getvalue() == 'bar\n'


def test_predefined_section_value_missing_everywhere_returns_1():
    session = FakeSession({})
    session.full_config = {'profiles': {}}
    stdout, _, command = _get_command(session)
    rc = command(args=['plugins.foo'], parsed_globals=None)
    assert rc == 1
    assert stdout.getvalue() == ''


def test_dotted_name_uses_the_session_profile_when_not_a_known_profile():
    session = FakeSession({'profile': 'dev'})
    session.full_config = {
        'profiles': {'dev': {'emr': {'instance_profile': 'my_ip'}}}
    }
    stdout, _, command = _get_command(session)
    rc = command(args=['emr.instance_profile'], parsed_globals=None)
    assert rc == 0
    assert stdout.getvalue() == 'my_ip\n'


def test_missing_subsection_type_raises():
    session = FakeSession({})
    session.full_config = {'profiles': {}}
    _, _, command = _get_command(session)
    with pytest.raises(SubsectionNotFoundError, match='my-session'):
        command(
            args=['--sso-session', 'my-session', 'sso_region'],
            parsed_globals=None,
        )


def test_missing_subsection_name_raises():
    session = FakeSession({})
    session.full_config = {'sso_sessions': {'other': {'sso_region': 'x'}}}
    _, _, command = _get_command(session)
    with pytest.raises(SubsectionNotFoundError, match='my-session'):
        command(
            args=['--sso-session', 'my-session', 'sso_region'],
            parsed_globals=None,
        )


@pytest.mark.parametrize(
    'varname, section',
    [
        ('s3.endpoint_url', {'s3': 'not-a-dict'}),
        ('s3.max.depth', {'s3': {'max': {'depth': '1'}}}),
    ],
)
def test_subsection_nested_lookup_without_a_two_part_dict_returns_1(
    varname, section
):
    session = FakeSession({})
    session.full_config = {'services': {'my-services': section}}
    stdout, _, command = _get_command(session)
    rc = command(
        args=['--services', 'my-services', varname], parsed_globals=None
    )
    assert rc == 1
    assert stdout.getvalue() == ''
