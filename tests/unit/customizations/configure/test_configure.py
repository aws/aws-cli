# Copyright 2013 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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

from awscli.compat import StringIO
from awscli.customizations.configure import (
    NOT_SET,
    ConfigValue,
    configure,
    profile_to_section,
)
from awscli.testutils import mock, unittest

from . import FakeSession


class TestConfigureCommand(unittest.TestCase):
    def setUp(self):
        self.writer = mock.Mock()
        self.global_args = mock.Mock()
        self.global_args.profile = None
        self.precanned = PrecannedPrompter(value='new_value')
        self.session = FakeSession({'config_file': 'myconfigfile'})
        self.configure = configure.ConfigureCommand(
            self.session, prompter=self.precanned, config_writer=self.writer
        )

    def assert_credentials_file_updated_with(self, new_values):
        called_args = self.writer.update_config.call_args_list
        credentials_file_call = called_args[0]
        expected_creds_file = os.path.expanduser('~/fake_credentials_filename')
        self.assertEqual(
            credentials_file_call,
            mock.call(new_values, expected_creds_file, check_permissions=True),
        )

    def test_configure_command_sends_values_to_writer(self):
        self.configure(args=[], parsed_globals=self.global_args)
        # Credentials are always written to the shared credentials file.
        self.assert_credentials_file_updated_with(
            {
                'aws_access_key_id': 'new_value',
                'aws_secret_access_key': 'new_value',
            }
        )

        # Non-credentials config is written to the config file.
        self.writer.update_config.assert_called_with(
            {'region': 'new_value', 'output': 'new_value'}, 'myconfigfile'
        )

    def test_same_values_are_not_changed(self):
        # If the user enters the same value as the current value, we don't need
        # to write anything to the config.
        self.configure = configure.ConfigureCommand(
            self.session, prompter=EchoPrompter(), config_writer=self.writer
        )
        self.configure(args=[], parsed_globals=self.global_args)
        self.assertFalse(self.writer.update_config.called)

    def test_none_values_are_not_changed(self):
        # If a user hits enter, this will result in a None value which means
        # don't change the existing values.  In this case, we don't need
        # to write anything out to the config.
        user_presses_enter = None
        precanned = PrecannedPrompter(value=user_presses_enter)
        self.configure = configure.ConfigureCommand(
            self.session, prompter=precanned, config_writer=self.writer
        )
        self.configure(args=[], parsed_globals=self.global_args)
        self.assertFalse(self.writer.update_config.called)

    def test_create_configure_cmd_session_only(self):
        self.configure = configure.ConfigureCommand(self.session)
        self.assertIsInstance(self.configure, configure.ConfigureCommand)

    def test_some_values_changed(self):
        # Test the case where the user only wants to change a single_value.
        responses = {
            "AWS Access Key ID": None,
            "AWS Secret Access Key": None,
            "Default region name": None,
            "Default output format": "NEW OUTPUT FORMAT",
        }
        prompter = KeyValuePrompter(responses)
        self.configure = configure.ConfigureCommand(
            self.session, prompter=prompter, config_writer=self.writer
        )
        self.configure(args=[], parsed_globals=self.global_args)

        # We only need to write out the default output format.
        self.writer.update_config.assert_called_with(
            {'output': 'NEW OUTPUT FORMAT'}, 'myconfigfile'
        )

    def test_section_name_can_be_changed_for_profiles(self):
        # If the user specifies a profile we need to write this out to
        # the [profile myname] section.
        self.session.profile = 'myname'
        self.configure(args=[], parsed_globals=self.global_args)
        # Note the __section__ key name.
        self.assert_credentials_file_updated_with(
            {
                'aws_access_key_id': 'new_value',
                'aws_secret_access_key': 'new_value',
                '__section__': 'myname',
            }
        )
        self.writer.update_config.assert_called_with(
            {
                '__section__': 'profile myname',
                'region': 'new_value',
                'output': 'new_value',
            },
            'myconfigfile',
        )

    def test_session_says_profile_does_not_exist(self):
        # Whenever you try to get a config value from botocore,
        # it will raise an exception complaining about ProfileNotFound.
        # We should handle this case, and write out a new profile section
        # in the config file.
        session = FakeSession(
            {'config_file': 'myconfigfile'},
            profile_does_not_exist=True,
            profile='profile-does-not-exist',
        )
        self.configure = configure.ConfigureCommand(
            session, prompter=self.precanned, config_writer=self.writer
        )
        self.configure(args=[], parsed_globals=self.global_args)
        self.assert_credentials_file_updated_with(
            {
                'aws_access_key_id': 'new_value',
                'aws_secret_access_key': 'new_value',
                '__section__': 'profile-does-not-exist',
            }
        )
        self.writer.update_config.assert_called_with(
            {
                '__section__': 'profile profile-does-not-exist',
                'region': 'new_value',
                'output': 'new_value',
            },
            'myconfigfile',
        )

    def test_temporary_credentials_prompts_for_session_token(self):
        # When user enters temporary credentials (starting with ASIA),
        # should prompt for session token after secret key
        responses = {
            "AWS Access Key ID": "ASIATEMP123456789",
            "AWS Secret Access Key": "secret123",
            "AWS Session Token": "session_token_123",
            "Default region name": "us-west-2",
            "Default output format": "json",
        }
        prompter = KeyValuePrompter(responses)
        self.configure = configure.ConfigureCommand(
            self.session, prompter=prompter, config_writer=self.writer
        )
        self.configure(args=[], parsed_globals=self.global_args)

        # Should write all three credential values to credentials file
        self.assert_credentials_file_updated_with(
            {
                'aws_access_key_id': 'ASIATEMP123456789',
                'aws_secret_access_key': 'secret123',
                'aws_session_token': 'session_token_123',
            }
        )

        # Non-credentials config is written to the config file
        self.writer.update_config.assert_called_with(
            {'region': 'us-west-2', 'output': 'json'}, 'myconfigfile'
        )

    def test_regular_credentials_no_session_token_prompt(self):
        # When user enters regular credentials (not starting with ASIA),
        # should NOT prompt for session token
        responses = {
            "AWS Access Key ID": "AKIAREGULAR123456",
            "AWS Secret Access Key": "secret123",
            "Default region name": "us-west-2",
            "Default output format": "json",
        }
        prompter = KeyValuePrompter(responses)
        self.configure = configure.ConfigureCommand(
            self.session, prompter=prompter, config_writer=self.writer
        )
        self.configure(args=[], parsed_globals=self.global_args)

        # Should only write access key and secret key (no session token)
        self.assert_credentials_file_updated_with(
            {
                'aws_access_key_id': 'AKIAREGULAR123456',
                'aws_secret_access_key': 'secret123',
            }
        )

    def test_iam_user_credentials_remove_session_token(self):
        # When configuring IAM user credentials (AKIA), existing session token should be removed
        session = FakeSession({'config_file': 'myconfigfile'})
        session.config = {'aws_session_token': 'existing_token'}
        responses = {
            "AWS Access Key ID": "AKIAUSER123456789",
            "AWS Secret Access Key": "secret123",
            "Default region name": "us-west-2",
            "Default output format": "json",
        }
        prompter = KeyValuePrompter(responses)
        self.configure = configure.ConfigureCommand(
            session, prompter=prompter, config_writer=self.writer
        )
        self.configure(args=[], parsed_globals=self.global_args)

        # Should write credentials and remove session token (set to None)
        self.assert_credentials_file_updated_with(
            {
                'aws_access_key_id': 'AKIAUSER123456789',
                'aws_secret_access_key': 'secret123',
                'aws_session_token': None,
            }
        )

    def test_check_permissions_when_credential_values_provided(self):
        self.configure(args=[], parsed_globals=self.global_args)
        expected_creds_file = os.path.expanduser('~/fake_credentials_filename')
        self.writer.update_config.assert_any_call(
            mock.ANY, expected_creds_file, check_permissions=True
        )

    def test_no_check_permissions_when_no_credential_values_changed(self):
        user_presses_enter = None
        precanned = PrecannedPrompter(value=user_presses_enter)
        self.configure = configure.ConfigureCommand(
            self.session, prompter=precanned, config_writer=self.writer
        )
        self.configure(args=[], parsed_globals=self.global_args)
        self.writer.update_config.assert_not_called()


class TestInteractivePrompter(unittest.TestCase):
    def setUp(self):
        self.input_patch = mock.patch('awscli.compat.raw_input')
        self.mock_raw_input = self.input_patch.start()
        self.stdout = StringIO()
        self.stdout_patch = mock.patch('sys.stdout', self.stdout)
        self.stdout_patch.start()

    def tearDown(self):
        self.input_patch.stop()
        self.stdout_patch.stop()

    def test_access_key_is_masked(self):
        self.mock_raw_input.return_value = 'foo'
        prompter = configure.InteractivePrompter()
        response = prompter.get_value(
            current_value='myaccesskey',
            config_name='aws_access_key_id',
            prompt_text='Access key',
        )
        # First we should return the value from raw_input.
        self.assertEqual(response, 'foo')
        # We should also not display the entire access key.
        prompt_text = self.stdout.getvalue()
        self.assertNotIn('myaccesskey', prompt_text)
        self.assertRegex(prompt_text, r'\[\*\*\*\*.*\]')

    def test_access_key_not_masked_when_none(self):
        self.mock_raw_input.return_value = 'foo'
        prompter = configure.InteractivePrompter()
        response = prompter.get_value(
            current_value=None,
            config_name='aws_access_key_id',
            prompt_text='Access key',
        )
        # First we should return the value from raw_input.
        self.assertEqual(response, 'foo')
        prompt_text = self.stdout.getvalue()
        self.assertIn('[None]', prompt_text)

    def test_secret_key_is_masked(self):
        prompter = configure.InteractivePrompter()
        prompter.get_value(
            current_value='mysupersecretkey',
            config_name='aws_secret_access_key',
            prompt_text='Secret Key',
        )
        # We should also not display the entire secret key.
        prompt_text = self.stdout.getvalue()
        self.assertNotIn('mysupersecretkey', prompt_text)
        self.assertRegex(prompt_text, r'\[\*\*\*\*.*\]')

    def test_non_secret_keys_are_not_masked(self):
        prompter = configure.InteractivePrompter()
        prompter.get_value(
            current_value='mycurrentvalue',
            config_name='not_a_secret_key',
            prompt_text='Enter value',
        )
        # We should also not display the entire secret key.
        prompt_text = self.stdout.getvalue()
        self.assertIn('mycurrentvalue', prompt_text)
        self.assertRegex(prompt_text, r'\[mycurrentvalue\]')

    def test_session_token_is_masked(self):
        prompter = configure.InteractivePrompter()
        prompter.get_value(
            current_value='mysessiontoken123',
            config_name='aws_session_token',
            prompt_text='Session Token',
        )
        # Session token should be masked like other credentials
        prompt_text = self.stdout.getvalue()
        self.assertNotIn('mysessiontoken123', prompt_text)
        self.assertRegex(prompt_text, r'\[\*\*\*\*.*\]')

    def test_user_hits_enter_returns_none(self):
        # If a user hits enter, then raw_input returns the empty string.
        self.mock_raw_input.return_value = ''

        prompter = configure.InteractivePrompter()
        response = prompter.get_value(
            current_value=None,
            config_name='aws_access_key_id',
            prompt_text='Access key',
        )
        # We convert the empty string to None to indicate that there
        # was no input.
        self.assertIsNone(response)

    def test_compat_input_flushes_after_each_prompt(self):
        # Clear out the default patch
        self.stdout_patch.stop()

        # Create a mock stdout to record flush calls and replace stdout_patch
        self.stdout = mock.Mock()
        self.stdout_patch = mock.patch('sys.stdout', self.stdout)
        self.stdout_patch.start()

        # Make sure flush called at least once
        prompter = configure.InteractivePrompter()
        prompter.get_value(
            current_value='foo', config_name='bar', prompt_text='baz'
        )
        self.assertTrue(self.stdout.flush.called)

        # Make sure flush is called after *every* prompt
        self.stdout.reset_mock()
        prompter.get_value(
            current_value='foo2', config_name='bar2', prompt_text='baz2'
        )
        self.assertTrue(self.stdout.flush.called)

    @mock.patch('awscli.customizations.configure.sso.PTKPrompt.get_value')
    def test_region_uses_completions_when_interactive(self, mock_ptk):
        mock_ptk.return_value = 'us-west-2'
        prompter = configure.InteractivePrompter()
        with mock.patch.object(prompter, '_is_interactive', return_value=True):
            response = prompter.get_value(
                current_value='us-east-1',
                config_name='region',
                prompt_text='Default region name',
            )
        self.assertEqual(response, 'us-west-2')
        self.mock_raw_input.assert_not_called()
        _, kwargs = mock_ptk.call_args
        self.assertIn('us-west-2', kwargs['completions'])
        self.assertEqual(
            kwargs['prompt_fmt'], 'Default region name [us-east-1]: '
        )

    @mock.patch('awscli.customizations.configure.sso.PTKPrompt.get_value')
    def test_region_with_completions_enter_returns_none(self, mock_ptk):
        mock_ptk.return_value = ''
        prompter = configure.InteractivePrompter()
        with mock.patch.object(prompter, '_is_interactive', return_value=True):
            response = prompter.get_value(
                current_value='us-east-1',
                config_name='region',
                prompt_text='Default region name',
            )
        self.assertIsNone(response)

    @mock.patch('awscli.customizations.configure.sso.PTKPrompt.get_value')
    def test_region_falls_back_to_input_when_not_interactive(self, mock_ptk):
        self.mock_raw_input.return_value = 'us-west-2'
        prompter = configure.InteractivePrompter()
        with mock.patch.object(
            prompter, '_is_interactive', return_value=False
        ):
            response = prompter.get_value(
                current_value=None,
                config_name='region',
                prompt_text='Default region name',
            )
        self.assertEqual(response, 'us-west-2')
        mock_ptk.assert_not_called()


class TestConfigValueMasking(unittest.TestCase):
    def test_config_value_is_masked(self):
        config_value = ConfigValue(
            'fake_access_key', 'config_file', 'aws_access_key_id'
        )
        self.assertEqual(config_value.value, 'fake_access_key')
        config_value.mask_value()
        self.assertEqual(config_value.value, '****************_key')

    def test_dont_mask_unset_value(self):
        no_config = ConfigValue(NOT_SET, None, None)
        self.assertEqual(no_config.value, NOT_SET)
        no_config.mask_value()
        self.assertEqual(no_config.value, NOT_SET)


class TestProfileToSection(unittest.TestCase):
    def test_normal_profile(self):
        profile = 'my-profile'
        section = profile_to_section(profile)
        self.assertEqual('profile my-profile', section)

    def test_profile_with_spaces(self):
        profile = 'my spaced profile'
        section = profile_to_section(profile)
        self.assertEqual('profile \'my spaced profile\'', section)

    def test_profile_with_tab(self):
        profile = 'tab\ts'
        section = profile_to_section(profile)
        self.assertEqual('profile \'tab\ts\'', section)

    def test_profile_with_consecutive_spaces(self):
        profile = '    '
        section = profile_to_section(profile)
        self.assertEqual('profile \'    \'', section)

    def test_default_profile(self):
        profile = 'default'
        section = profile_to_section(profile)
        self.assertEqual(profile, section)


class PrecannedPrompter:
    def __init__(self, value):
        self._value = value

    def get_value(self, current_value, logical_name, prompt_text=''):
        return self._value


class EchoPrompter:
    def get_value(self, current_value, logical_name, prompt_text=''):
        return current_value


class KeyValuePrompter:
    def __init__(self, mapping):
        self.mapping = mapping

    def get_value(self, current_value, config_name, prompt_text=''):
        return self.mapping.get(prompt_text)


@pytest.fixture
def agent_toolkit_hint():
    with mock.patch.object(
        configure, 'maybe_prompt_agent_toolkit'
    ) as maybe_prompt:
        yield maybe_prompt


def _run_configure(session, responses):
    global_args = mock.Mock()
    global_args.profile = None
    command = configure.ConfigureCommand(
        session,
        prompter=KeyValuePrompter(responses),
        config_writer=mock.Mock(),
    )
    command(args=[], parsed_globals=global_args)
    return global_args


def _session_with_region(region, profile=None, profile_exists=True):
    session = FakeSession(
        {'config_file': 'myconfigfile', 'region': region},
        profile_does_not_exist=not profile_exists,
        profile=profile,
    )
    session.config = {'region': region}
    return session


@pytest.mark.parametrize(
    'entered_region,expected_region',
    [
        ('us-gov-east-1', 'us-gov-east-1'),
        (None, 'us-east-1'),
    ],
)
def test_agent_toolkit_hint_gets_configured_region(
    agent_toolkit_hint, entered_region, expected_region
):
    session = _session_with_region('us-east-1')
    global_args = _run_configure(
        session,
        {
            'Default region name': entered_region,
            'Default output format': 'json',
        },
    )
    agent_toolkit_hint.assert_called_once_with(
        session, global_args, region=expected_region
    )


def test_agent_toolkit_hint_region_falls_back_to_the_session(
    agent_toolkit_hint,
):
    # AWS_REGION/AWS_DEFAULT_REGION never reach the config file, so pressing
    # enter at the region prompt must still resolve the env var's region --
    # otherwise a GovCloud user looks region-less and gets the prompt.
    session = FakeSession(
        {'config_file': 'myconfigfile', 'region': 'us-gov-west-1'}
    )
    session.config = {}
    global_args = _run_configure(session, {'Default output format': 'json'})
    agent_toolkit_hint.assert_called_once_with(
        session, global_args, region='us-gov-west-1'
    )


def test_new_profile_is_registered_with_the_session(agent_toolkit_hint):
    session = _session_with_region(
        None, profile='brandnew', profile_exists=False
    )
    _run_configure(session, {'Default output format': 'json'})
    assert 'brandnew' in session._profile_map


def test_existing_profile_map_is_left_alone(agent_toolkit_hint):
    # A named profile that already exists must not be reset to {}, which would
    # drop the config the session had cached for it.
    session = _session_with_region('us-east-1', profile='existing')
    session._profile_map['existing'] = {'region': 'us-east-1'}
    _run_configure(session, {'Default output format': 'json'})
    assert session._profile_map['existing'] == {'region': 'us-east-1'}


def test_no_agent_toolkit_hint_when_nothing_is_written(agent_toolkit_hint):
    session = _session_with_region('us-east-1')
    _run_configure(session, {})
    agent_toolkit_hint.assert_not_called()


def test_configure_command_is_added_to_the_main_command_table():
    registered = []

    class FakeCLI:
        def register(self, event_name, handler):
            registered.append((event_name, handler))

    configure.register_configure_cmd(FakeCLI())
    assert registered == [
        ('building-command-table.main', configure.ConfigureCommand.add_command)
    ]


@pytest.mark.parametrize(
    'stdin_is_tty, stdout_is_tty, expected',
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_prompter_is_interactive_only_when_stdin_and_stdout_are_terminals(
    stdin_is_tty, stdout_is_tty, expected
):
    # The tty checks are imported functions with no injection point.
    with mock.patch.object(
        configure, 'is_stdin_a_tty', return_value=stdin_is_tty
    ):
        with mock.patch.object(
            configure, 'is_a_tty', return_value=stdout_is_tty
        ):
            assert (
                configure.InteractivePrompter()._is_interactive() is expected
            )
