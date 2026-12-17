# Copyright 2018 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import json
from argparse import Namespace

import jmespath
from ruamel.yaml import YAML

from awscli.compat import StringIO
from awscli.customizations.configure.listprofiles import ListProfilesCommand
from awscli.testutils import unittest

from . import FakeSession


class TestListProfilesCommand(unittest.TestCase):
    def _create_command(self, profiles=None, output=None):
        session_vars = {'output': output} if output is not None else {}
        session = FakeSession(session_vars, available_profiles=profiles)
        stdout = StringIO()
        command = ListProfilesCommand(session, out_stream=stdout)
        return stdout, command

    def _parsed_globals(self, output=None, query=None):
        return Namespace(output=output, query=query, color='off')

    def test_lists_profile_default(self):
        stdout, list_profiles = self._create_command()
        list_profiles(args=[], parsed_globals=None)
        self.assertEqual('default\n', stdout.getvalue())

    def test_lists_profile_multiple(self):
        profiles = [
            'default',
            'profile-foo',
            'profile-baz',
            'some profile',
        ]
        stdout, list_profiles = self._create_command(profiles=profiles)
        list_profiles(args=[], parsed_globals=None)
        self.assertEqual('\n'.join(profiles) + '\n', stdout.getvalue())

    def test_explicit_text_output_unchanged(self):
        # ``--output text`` (the default) must keep the historical
        # plain-text output: one profile per line.
        profiles = ['default', 'profile-foo']
        stdout, list_profiles = self._create_command(profiles=profiles)
        list_profiles(
            args=[], parsed_globals=self._parsed_globals(output='text')
        )
        self.assertEqual('default\nprofile-foo\n', stdout.getvalue())

    def test_json_output(self):
        profiles = ['default', 'profile-foo', 'some profile']
        stdout, list_profiles = self._create_command(profiles=profiles)
        list_profiles(
            args=[], parsed_globals=self._parsed_globals(output='json')
        )
        self.assertEqual(
            {'profiles': profiles}, json.loads(stdout.getvalue())
        )

    def test_yaml_output(self):
        profiles = ['default', 'profile-foo']
        stdout, list_profiles = self._create_command(profiles=profiles)
        list_profiles(
            args=[], parsed_globals=self._parsed_globals(output='yaml')
        )
        loaded = YAML(typ='safe').load(stdout.getvalue())
        self.assertEqual({'profiles': profiles}, loaded)

    def test_table_output(self):
        profiles = ['default', 'profile-foo']
        stdout, list_profiles = self._create_command(profiles=profiles)
        list_profiles(
            args=[], parsed_globals=self._parsed_globals(output='table')
        )
        table = stdout.getvalue()
        self.assertIn('profiles', table)
        self.assertIn('default', table)
        self.assertIn('profile-foo', table)

    def test_json_output_applies_query(self):
        profiles = ['default', 'profile-foo']
        stdout, list_profiles = self._create_command(profiles=profiles)
        query = jmespath.compile('profiles[0]')
        list_profiles(
            args=[],
            parsed_globals=self._parsed_globals(output='json', query=query),
        )
        self.assertEqual('default', json.loads(stdout.getvalue()))

    def test_output_flag_overrides_session_config(self):
        # An explicit ``--output`` flag wins over the output format
        # stored in the config.
        profiles = ['default', 'profile-foo']
        stdout, list_profiles = self._create_command(
            profiles=profiles, output='yaml'
        )
        list_profiles(
            args=[], parsed_globals=self._parsed_globals(output='json')
        )
        self.assertEqual(
            {'profiles': profiles}, json.loads(stdout.getvalue())
        )

    def test_default_output_unchanged_with_session_json_config(self):
        # The CLI's default output format is json, so the plain-text
        # output must be kept when ``--output`` is not passed,
        # regardless of the (implicit) session output config.
        profiles = ['default', 'profile-foo']
        stdout, list_profiles = self._create_command(
            profiles=profiles, output='json'
        )
        list_profiles(args=[], parsed_globals=self._parsed_globals())
        self.assertEqual('default\nprofile-foo\n', stdout.getvalue())

    def test_off_output_prints_nothing(self):
        profiles = ['default', 'profile-foo']
        stdout, list_profiles = self._create_command(profiles=profiles)
        list_profiles(
            args=[], parsed_globals=self._parsed_globals(output='off')
        )
        self.assertEqual('', stdout.getvalue())
