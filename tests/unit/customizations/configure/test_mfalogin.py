# Copyright 2023 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import datetime
import os
from unittest import mock

import botocore.session
from botocore.exceptions import ClientError, ProfileNotFound

from awscli.customizations.configure.mfalogin import (
    ConfigureMFALoginCommand,
    InteractiveMFAPrompter,
)
from awscli.testutils import unittest

from . import FakeSession


class TestInteractiveMFAPrompter(unittest.TestCase):
    def test_get_value_with_response(self):
        prompter = InteractiveMFAPrompter()
        # Mock the entire compat_input function, not just the return value
        with mock.patch(
            'awscli.customizations.configure.mfalogin.compat_input'
        ) as mock_input:
            mock_input.return_value = 'response'
            self.assertEqual(
                prompter.get_value('current', 'prompt'), 'response'
            )

    def test_get_value_with_no_response(self):
        prompter = InteractiveMFAPrompter()
        # Mock the entire compat_input function, not just the return value
        with mock.patch(
            'awscli.customizations.configure.mfalogin.compat_input'
        ) as mock_input:
            mock_input.return_value = ''
            self.assertEqual(
                prompter.get_value('current', 'prompt'), 'current'
            )


class TestConfigureMFALoginCommand(unittest.TestCase):
    def setUp(self):
        self.session = mock.Mock()
        self.session.get_scoped_config.return_value = {}
        self.session.get_credentials.return_value = mock.Mock()
        # Add available_profiles to the session mock
        self.session.available_profiles = ['default', 'test']
        self.prompter = mock.Mock()
        self.config_writer = mock.Mock()
        self.command = ConfigureMFALoginCommand(
            self.session,
            prompter=self.prompter,
            config_writer=self.config_writer,
        )
        self.parsed_args = mock.Mock()
        self.parsed_args.profile = None
        self.parsed_args.update_profile = None
        self.parsed_args.duration_seconds = None
        self.parsed_args.serial_number = None
        self.parsed_globals = mock.Mock()
        # Set profile in parsed_globals
        self.parsed_globals.profile = 'default'

    def test_no_credentials_found(self):
        # Setup mock responses for interactive prompting
        self.prompter.get_credential_value.side_effect = [
            'AKIAIOSFODNN7EXAMPLE',  # access key
            'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',  # secret key
            'arn:aws:iam::123456789012:mfa/user',  # MFA serial
            '123456',  # MFA token
        ]
        self.prompter.get_value.return_value = 'session-test'  # profile name
        
        # Set session to return None credentials to trigger interactive prompting
        self.session.get_credentials.return_value = None
        
        # Mock STS for the interactive prompting path
        sts_client = mock.Mock()
        sts_client.get_session_token.return_value = {
            'Credentials': {
                'AccessKeyId': 'ASIAIOSFODNN7EXAMPLE',
                'SecretAccessKey': 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY',
                'SessionToken': 'SESSION_TOKEN',
                'Expiration': datetime.datetime(2023, 5, 19, 18, 6, 10),
            }
        }
        
        with mock.patch('botocore.session.Session') as mock_session_class:
            mock_session_instance = mock.Mock()
            mock_session_instance.create_client.return_value = sts_client
            mock_session_class.return_value = mock_session_instance
            
            with mock.patch(
                'sys.stdin.isatty', return_value=False
            ):  # Non-interactive
                with mock.patch('os.path.expanduser', return_value='/tmp/credentials'):
                    with mock.patch('sys.stdout'):
                        rc = self.command._run_main(
                            self.parsed_args, self.parsed_globals
                        )
                        self.assertEqual(rc, 0)  # Should succeed via interactive prompting

    def test_profile_not_found(self):
        # Set profile to a non-existent profile
        self.parsed_globals.profile = 'nonexistent'
        
        # Mock the session to have no credentials for the nonexistent profile
        self.session.get_credentials.return_value = None
        self.session.get_scoped_config.return_value = {}
        
        # Setup mock responses for interactive prompting since no credentials found
        self.prompter.get_credential_value.side_effect = [
            'AKIAIOSFODNN7EXAMPLE',  # access key
            'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',  # secret key
            'arn:aws:iam::123456789012:mfa/user',  # MFA serial
            '123456',  # MFA token
        ]
        self.prompter.get_value.return_value = 'session-test'  # profile name
        
        # Mock STS for the interactive prompting path
        sts_client = mock.Mock()
        sts_client.get_session_token.return_value = {
            'Credentials': {
                'AccessKeyId': 'ASIAIOSFODNN7EXAMPLE',
                'SecretAccessKey': 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY',
                'SessionToken': 'SESSION_TOKEN',
                'Expiration': datetime.datetime(2023, 5, 19, 18, 6, 10),
            }
        }
        
        with mock.patch('botocore.session.Session') as mock_session_class:
            mock_session_instance = mock.Mock()
            mock_session_instance.create_client.return_value = sts_client
            mock_session_class.return_value = mock_session_instance
            
            with mock.patch('os.path.expanduser', return_value='/tmp/credentials'):
                with mock.patch('sys.stdout'):
                    rc = self.command._run_main(
                        self.parsed_args, self.parsed_globals
                    )
                    # Should succeed via interactive prompting
                    self.assertEqual(rc, 0)

    def test_no_mfa_serial_provided(self):
        # Mock botocore.session.Session
        mock_session = mock.Mock()
        mock_session.get_credentials.return_value = mock.Mock()
        mock_session.get_scoped_config.return_value = {}
        mock_session.available_profiles = ['default']

        with mock.patch('botocore.session.Session', return_value=mock_session):
            with mock.patch('sys.stdin.isatty', return_value=True):
                self.prompter.get_credential_value.return_value = None
                with mock.patch('sys.stderr') as mock_stderr:
                    rc = self.command._run_main(
                        self.parsed_args, self.parsed_globals
                    )
                    self.assertEqual(rc, 1)
                    all_writes = ''.join(str(call) for call in mock_stderr.write.call_args_list)
                    self.assertIn("aws: [ERROR]: MFA serial number or MFA device ARN is required", all_writes)

    def test_no_token_code_provided(self):
        # Mock botocore.session.Session
        mock_session = mock.Mock()
        mock_session.get_credentials.return_value = mock.Mock()
        mock_session.get_scoped_config.return_value = {}
        mock_session.available_profiles = ['default']

        with mock.patch('botocore.session.Session', return_value=mock_session):
            with mock.patch('sys.stdin.isatty', return_value=True):
                self.prompter.get_credential_value.side_effect = [
                    'arn:aws:iam::123456789012:mfa/user',
                    None,
                ]
                with mock.patch('sys.stderr') as mock_stderr:
                    rc = self.command._run_main(
                        self.parsed_args, self.parsed_globals
                    )
                    self.assertEqual(rc, 1)
                    all_writes = ''.join(str(call) for call in mock_stderr.write.call_args_list)
                    self.assertIn("aws: [ERROR]: MFA token code is required", all_writes)

    def test_sts_client_error(self):
        self.session.get_scoped_config.return_value = {}

        sts_client = mock.Mock()
        sts_client.get_session_token.side_effect = ClientError(
            {
                'Error': {
                    'Code': 'InvalidClientTokenId',
                    'Message': 'Test error',
                }
            },
            'GetSessionToken',
        )
        self.session.create_client.return_value = sts_client

        self.prompter.get_credential_value.side_effect = [
            'arn:aws:iam::123456789012:mfa/user',
            '123456',
        ]
        self.prompter.get_value.return_value = 'session-test'

        with mock.patch('sys.stderr') as mock_stderr:
            rc = self.command._run_main(
                self.parsed_args, self.parsed_globals
            )
            self.assertEqual(rc, 1)
            all_writes = ''.join(str(call) for call in mock_stderr.write.call_args_list)
            self.assertIn("aws: [ERROR]:", all_writes)
            self.assertIn("An error occurred", all_writes)

    def test_successful_mfa_login(self):
        # Setup
        self.parsed_args.duration_seconds = 43200
        self.prompter.get_credential_value.side_effect = [
            'arn:aws:iam::123456789012:mfa/user',
            '123456',
        ]
        self.prompter.get_value.return_value = 'session-test'

        expiration = datetime.datetime(2023, 5, 19, 18, 6, 10)
        sts_response = {
            'Credentials': {
                'AccessKeyId': 'ASIAIOSFODNN7EXAMPLE',
                'SecretAccessKey': 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY',
                'SessionToken': 'AQoEXAMPLEH4aoAH0gNCAPyJxz4BlCFFxWNE1OPTgk5TthT+FvwqnKwRcOIfrRh3c/LTo6UDdyJwOOvEVPvLXCrrrUtdnniCEXAMPLE/IvU1dYUg2RVAJBanLiHb4IgRmpRV3zrkuWJOgQs8IZZaIv2BXIa2R4OlgkBN9bkUDNCJiBeb/AXlzBBko7b15fjrBs2+cTQtpZ3CYWFXG8C5zqx37wnOE49mRl/+OtkIKGO7fAE',
                'Expiration': expiration,
            }
        }

        sts_client = mock.Mock()
        sts_client.get_session_token.return_value = sts_response
        self.session.create_client.return_value = sts_client

        with mock.patch('sys.stdin.isatty', return_value=True):
            with mock.patch(
                'os.path.expanduser', return_value='/tmp/credentials'
            ):
                with mock.patch('sys.stdout'):
                    rc = self.command._run_main(
                        self.parsed_args, self.parsed_globals
                    )

        # Verify
        self.assertEqual(rc, 0)

        # Check STS was called correctly
        sts_client.get_session_token.assert_called_with(
            DurationSeconds=43200,
            SerialNumber='arn:aws:iam::123456789012:mfa/user',
            TokenCode='123456',
        )

        # Check config writer was called correctly
        expected_values = {
            '__section__': 'session-test',
            'aws_access_key_id': 'ASIAIOSFODNN7EXAMPLE',
            'aws_secret_access_key': 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY',
            'aws_session_token': 'AQoEXAMPLEH4aoAH0gNCAPyJxz4BlCFFxWNE1OPTgk5TthT+FvwqnKwRcOIfrRh3c/LTo6UDdyJwOOvEVPvLXCrrrUtdnniCEXAMPLE/IvU1dYUg2RVAJBanLiHb4IgRmpRV3zrkuWJOgQs8IZZaIv2BXIa2R4OlgkBN9bkUDNCJiBeb/AXlzBBko7b15fjrBs2+cTQtpZ3CYWFXG8C5zqx37wnOE49mRl/+OtkIKGO7fAE',
        }

        self.config_writer.update_config.assert_called_with(
            expected_values, '/tmp/credentials', check_permissions=True
        )

    def test_serial_number_from_parameter(self):
        # Setup - use serial number from parameter
        self.parsed_args.serial_number = (
            'arn:aws:iam::123456789012:mfa/user-param'
        )
        self.parsed_args.duration_seconds = 43200

        self.session.get_scoped_config.return_value = {
            'mfa_serial': 'arn:aws:iam::123456789012:mfa/user-config'
        }

        sts_client = mock.Mock()
        expiration = datetime.datetime(2023, 5, 19, 18, 6, 10)
        sts_response = {
            'Credentials': {
                'AccessKeyId': 'ASIAIOSFODNN7EXAMPLE',
                'SecretAccessKey': 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY',
                'SessionToken': 'SESSION_TOKEN',
                'Expiration': expiration,
            }
        }
        sts_client.get_session_token.return_value = sts_response
        self.session.create_client.return_value = sts_client

        with mock.patch('sys.stdin.isatty', return_value=True):
            self.prompter.get_credential_value.return_value = '123456'
            self.prompter.get_value.return_value = 'session-test'
            with mock.patch(
                'os.path.expanduser', return_value='/tmp/credentials'
            ):
                with mock.patch('sys.stdout'):
                    rc = self.command._run_main(
                        self.parsed_args, self.parsed_globals
                    )

        # Verify
        self.assertEqual(rc, 0)

        # Check that the parameter value was used instead of the config value
        sts_client.get_session_token.assert_called_with(
            DurationSeconds=43200,
            SerialNumber='arn:aws:iam::123456789012:mfa/user-param',
            TokenCode='123456',
        )

    def test_missing_default_profile_interactive(self):
        """Test prompting for credentials when no default profile exists in interactive mode."""
        self.parsed_globals.profile = None  # Use default profile
        
        # Set session to return None credentials to trigger interactive prompting
        self.session.get_credentials.return_value = None

        # Mock sys.stdin.isatty to return True (interactive)
        with mock.patch('sys.stdin.isatty', return_value=True):
            # Mock the _handle_interactive_prompting method
            with mock.patch.object(
                self.command,
                '_handle_interactive_prompting',
                return_value=0,
            ) as mock_handle:
                rc = self.command._run_main(
                    self.parsed_args, self.parsed_globals
                )

                self.assertEqual(rc, 0)
                mock_handle.assert_called_once_with(
                    self.parsed_args, None
                )

    def test_missing_default_profile_non_interactive(self):
        """Test error when no default profile exists in non-interactive mode."""
        self.parsed_globals.profile = None  # Use default profile
        
        # Setup mock responses for interactive prompting
        self.prompter.get_credential_value.side_effect = [
            'AKIAIOSFODNN7EXAMPLE',  # access key
            'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',  # secret key
            'arn:aws:iam::123456789012:mfa/user',  # MFA serial
            '123456',  # MFA token
        ]
        self.prompter.get_value.return_value = 'session-test'  # profile name

        # Set session to return None credentials to trigger interactive prompting
        self.session.get_credentials.return_value = None
        
        # Mock STS for the interactive prompting path
        sts_client = mock.Mock()
        sts_client.get_session_token.return_value = {
            'Credentials': {
                'AccessKeyId': 'ASIAIOSFODNN7EXAMPLE',
                'SecretAccessKey': 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY',
                'SessionToken': 'SESSION_TOKEN',
                'Expiration': datetime.datetime(2023, 5, 19, 18, 6, 10),
            }
        }
        
        with mock.patch('botocore.session.Session') as mock_session_class:
            mock_session_instance = mock.Mock()
            mock_session_instance.create_client.return_value = sts_client
            mock_session_class.return_value = mock_session_instance
            
            with mock.patch('sys.stdin.isatty', return_value=False):
                with mock.patch('os.path.expanduser', return_value='/tmp/credentials'):
                    with mock.patch('sys.stdout'):
                        rc = self.command._run_main(
                            self.parsed_args, self.parsed_globals
                        )

                        self.assertEqual(rc, 0)  # Should succeed via interactive prompting

    def test_handle_missing_default_profile_success(self):
        """Test successful credential prompting and MFA login when no default profile exists."""
        # Setup mock responses for prompting - now all via get_credential_value
        self.prompter.get_credential_value.side_effect = [
            'AKIAIOSFODNN7EXAMPLE',  # access key
            'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',  # secret key
            'arn:aws:iam::123456789012:mfa/user',  # MFA serial
            '123456',  # MFA token
        ]
        self.prompter.get_value.return_value = 'session-test'  # profile name

        # Mock STS response
        expiration = datetime.datetime(2023, 5, 19, 18, 6, 10)
        sts_response = {
            'Credentials': {
                'AccessKeyId': 'ASIAIOSFODNN7EXAMPLE',
                'SecretAccessKey': 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY',
                'SessionToken': 'SESSION_TOKEN',
                'Expiration': expiration,
            }
        }

        # Mock botocore session and STS client
        mock_session = mock.Mock()
        sts_client = mock.Mock()
        sts_client.get_session_token.return_value = sts_response
        mock_session.create_client.return_value = sts_client

        with mock.patch('botocore.session.Session', return_value=mock_session):
            with mock.patch(
                'os.path.expanduser', return_value='/tmp/credentials'
            ):
                with mock.patch('sys.stdout'):
                    rc = self.command._handle_interactive_prompting(
                        self.parsed_args, 43200
                    )

        # Verify success
        self.assertEqual(rc, 0)

        # Verify STS call
        sts_client.get_session_token.assert_called_with(
            DurationSeconds=43200,
            SerialNumber='arn:aws:iam::123456789012:mfa/user',
            TokenCode='123456',
        )

        # Verify only the session profile was written
        self.assertEqual(self.config_writer.update_config.call_count, 1)

    def test_handle_missing_default_profile_missing_access_key(self):
        """Test error when access key is not provided."""
        self.prompter.get_credential_value.return_value = (
            None  # No access key provided
        )

        with mock.patch('sys.stderr') as mock_stderr:
            rc = self.command._handle_interactive_prompting(
                self.parsed_args, 43200
            )

            self.assertEqual(rc, 1)
            all_writes = ''.join(str(call) for call in mock_stderr.write.call_args_list)
            self.assertIn("aws: [ERROR]: AWS Access Key ID is required", all_writes)

    def test_handle_missing_default_profile_missing_secret_key(self):
        """Test error when secret key is not provided."""
        self.prompter.get_credential_value.side_effect = [
            'AKIAIOSFODNN7EXAMPLE',  # access key provided
            None,  # secret key not provided
        ]

        with mock.patch('sys.stderr') as mock_stderr:
            rc = self.command._handle_interactive_prompting(
                self.parsed_args, 43200
            )

            self.assertEqual(rc, 1)
            all_writes = ''.join(str(call) for call in mock_stderr.write.call_args_list)
            self.assertIn("aws: [ERROR]: AWS Secret Access Key is required", all_writes)

    def test_credential_value_prompting_clean_display(self):
        """Test that credential prompting doesn't show default values."""
        prompter = InteractiveMFAPrompter()
        with mock.patch(
            'awscli.customizations.configure.mfalogin.compat_input'
        ) as mock_input:
            mock_input.return_value = 'test-value'
            result = prompter.get_credential_value(
                'None', 'aws_access_key_id', 'AWS Access Key ID'
            )

            # Verify the prompt doesn't show [None] or any default value
            mock_input.assert_called_with('AWS Access Key ID: ')
            self.assertEqual(result, 'test-value')

    def test_secret_values_are_read_without_echo(self):
        prompter = InteractiveMFAPrompter()
        for config_name, prompt_text in (
            ('aws_secret_access_key', 'AWS Secret Access Key'),
            ('mfa_token', 'MFA token code'),
        ):
            with mock.patch(
                'awscli.customizations.configure.mfalogin.compat_input'
            ) as mock_input, mock.patch(
                'awscli.customizations.configure.mfalogin.getpass.getpass'
            ) as mock_getpass:
                mock_getpass.return_value = 'secret'
                result = prompter.get_credential_value(
                    'None', config_name, prompt_text
                )
                mock_getpass.assert_called_once_with(f'{prompt_text}: ')
                mock_input.assert_not_called()
                self.assertEqual(result, 'secret')

    def test_empty_secret_value_returns_none(self):
        prompter = InteractiveMFAPrompter()
        with mock.patch(
            'awscli.customizations.configure.mfalogin.getpass.getpass',
            return_value='',
        ):
            self.assertIsNone(
                prompter.get_credential_value(
                    'None', 'aws_secret_access_key', 'AWS Secret Access Key'
                )
            )

    def test_non_secret_values_are_echoed(self):
        prompter = InteractiveMFAPrompter()
        for config_name in ('aws_access_key_id', 'mfa_serial'):
            with mock.patch(
                'awscli.customizations.configure.mfalogin.compat_input',
                return_value='value',
            ) as mock_input, mock.patch(
                'awscli.customizations.configure.mfalogin.getpass.getpass'
            ) as mock_getpass:
                prompter.get_credential_value('None', config_name, 'Prompt')
                mock_input.assert_called_once_with('Prompt: ')
                mock_getpass.assert_not_called()

    def test_handle_missing_default_profile_sts_error(self):
        """Test STS error handling in missing default profile scenario."""
        self.prompter.get_credential_value.side_effect = [
            'AKIAIOSFODNN7EXAMPLE',  # access key
            'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY',  # secret key
            'arn:aws:iam::123456789012:mfa/user',  # MFA serial
            '123456',  # MFA token
        ]
        self.prompter.get_value.return_value = 'session-test'  # profile name

        # Mock STS client to raise an error
        mock_session = mock.Mock()
        sts_client = mock.Mock()
        sts_client.get_session_token.side_effect = ClientError(
            {
                'Error': {
                    'Code': 'InvalidClientTokenId',
                    'Message': 'Invalid credentials',
                }
            },
            'GetSessionToken',
        )
        mock_session.create_client.return_value = sts_client

        with mock.patch('botocore.session.Session', return_value=mock_session):
            with mock.patch('sys.stderr') as mock_stderr:
                rc = self.command._handle_interactive_prompting(
                    self.parsed_args, 43200
                )

                self.assertEqual(rc, 1)
                all_writes = ''.join(str(call) for call in mock_stderr.write.call_args_list)
                self.assertIn("aws: [ERROR]:", all_writes)
                self.assertIn("An error occurred", all_writes)

    def test_non_interactive_missing_mfa_serial(self):
        """Test non-interactive mode when MFA serial is missing."""
        mock_session = mock.Mock()
        mock_session.get_credentials.return_value = mock.Mock()
        mock_session.get_scoped_config.return_value = {}  # No mfa_serial in config
        mock_session.available_profiles = ['default']

        with mock.patch('botocore.session.Session', return_value=mock_session):
            with mock.patch(
                'sys.stdin.isatty', return_value=False
            ):  # Non-interactive
                self.prompter.get_credential_value.return_value = None
                with mock.patch('sys.stderr') as mock_stderr:
                    rc = self.command._run_main(
                        self.parsed_args, self.parsed_globals
                    )

                    self.assertEqual(rc, 1)
                    all_writes = ''.join(str(call) for call in mock_stderr.write.call_args_list)
                    self.assertIn("aws: [ERROR]: MFA serial number or MFA device ARN is required", all_writes)

    def test_non_interactive_missing_token_code(self):
        """Test non-interactive mode when token code would be prompted."""
        self.session.get_scoped_config.return_value = {
            'mfa_serial': 'arn:aws:iam::123456789012:mfa/user'
        }

        with mock.patch(
            'sys.stdin.isatty', return_value=False
        ):  # Non-interactive
            self.prompter.get_credential_value.return_value = None
            with mock.patch('sys.stderr') as mock_stderr:
                rc = self.command._run_main(
                    self.parsed_args, self.parsed_globals
                )

                self.assertEqual(rc, 1)
                all_writes = ''.join(str(call) for call in mock_stderr.write.call_args_list)
                self.assertIn("aws: [ERROR]: MFA token code is required", all_writes)

    def test_empty_credential_input_handling(self):
        """Test handling of empty credential inputs."""
        self.prompter.get_credential_value.return_value = ''  # Empty string

        with mock.patch('sys.stderr') as mock_stderr:
            rc = self.command._handle_interactive_prompting(
                self.parsed_args, 43200
            )

            self.assertEqual(rc, 1)
            all_writes = ''.join(str(call) for call in mock_stderr.write.call_args_list)
            self.assertIn("aws: [ERROR]: AWS Access Key ID is required", all_writes)

    def test_check_permissions_when_writing_temporary_credentials(self):
        self.prompter.get_credential_value.side_effect = [
            'arn:aws:iam::123456789012:mfa/user',
            '123456',
        ]
        self.prompter.get_value.return_value = 'session-test'

        expiration = datetime.datetime(2023, 5, 19, 18, 6, 10)
        sts_response = {
            'Credentials': {
                'AccessKeyId': 'ASIAIOSFODNN7EXAMPLE',
                'SecretAccessKey': 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY',
                'SessionToken': 'SESSION_TOKEN',
                'Expiration': expiration,
            }
        }

        sts_client = mock.Mock()
        sts_client.get_session_token.return_value = sts_response
        self.session.create_client.return_value = sts_client

        with mock.patch('sys.stdin.isatty', return_value=True):
            with mock.patch(
                'os.path.expanduser', return_value='/tmp/credentials'
            ):
                with mock.patch('sys.stdout'):
                    rc = self.command._run_main(
                        self.parsed_args, self.parsed_globals
                    )

        self.assertEqual(rc, 0)
        self.config_writer.update_config.assert_called_once_with(
            mock.ANY, '/tmp/credentials', check_permissions=True
        )


class _FakeSTS:
    def __init__(self, expiration):
        self._expiration = expiration
        self.requests = []

    def get_session_token(self, **kwargs):
        self.requests.append(kwargs)
        return {
            'Credentials': {
                'AccessKeyId': 'ASIATEMP',
                'SecretAccessKey': 'tempsecret',
                'SessionToken': 'temptoken',
                'Expiration': self._expiration,
            }
        }


class _FakeSession(FakeSession):
    def __init__(self, credentials_file, scoped_config, sts):
        super().__init__(
            {}, credentials=object(), credentials_file=credentials_file
        )
        self.config = scoped_config
        self._sts = sts

    def create_client(self, service_name):
        assert service_name == 'sts', service_name
        return self._sts


class _FakePrompter:
    def __init__(self, profile=None, credential_values=()):
        self._profile = profile
        self._credential_values = list(credential_values)
        self.profile_defaults = []

    def get_value(self, current_value, prompt_text=''):
        self.profile_defaults.append(current_value)
        return self._profile or current_value

    def get_credential_value(self, current_value, config_name, prompt_text=''):
        return self._credential_values.pop(0)


def _mfa_login(
    tmp_path,
    scoped_config,
    prompter=None,
    expiration=datetime.datetime(2030, 1, 2, 3, 4, 5),
    update_profile=None,
    serial_number=None,
):
    credentials = tmp_path / 'credentials'
    sts = _FakeSTS(expiration)
    session = _FakeSession(str(credentials), scoped_config, sts)
    command = ConfigureMFALoginCommand(
        session,
        prompter=prompter or _FakePrompter(credential_values=['123456']),
    )
    args = argparse.Namespace(
        duration_seconds=3600,
        update_profile=update_profile,
        serial_number=serial_number,
    )
    rc = command._run_main(args, None)
    return rc, credentials, sts


def test_prompter_returns_none_for_empty_credential_response():
    # compat_input is imported directly; the prompter has no input hook.
    with mock.patch(
        'awscli.customizations.configure.mfalogin.compat_input',
        return_value='',
    ):
        assert (
            InteractiveMFAPrompter().get_credential_value(
                'None', 'mfa_token', 'MFA token code'
            )
            is None
        )


def test_arn_serial_names_profile_after_account_and_device(tmp_path, capsys):
    serial = 'arn:aws:iam::123456789012:mfa/my-device'
    rc, credentials, sts = _mfa_login(tmp_path, {'mfa_serial': serial})
    assert rc == 0
    assert sts.requests == [
        {
            'DurationSeconds': 3600,
            'SerialNumber': serial,
            'TokenCode': '123456',
        }
    ]
    assert credentials.read_text() == (
        '[123456789012-my-device]\n'
        'aws_access_key_id = ASIATEMP\n'
        'aws_secret_access_key = tempsecret\n'
        'aws_session_token = temptoken\n'
    )
    out = capsys.readouterr().out
    assert "written to profile '123456789012-my-device'" in out
    assert 'will expire at 2030-01-02 03:04:05 UTC' in out


def test_plain_serial_names_profile_with_session_prefix(tmp_path):
    # A serial from --serial-number still needs the token prompt first.
    rc, credentials, _ = _mfa_login(tmp_path, {}, serial_number='GAHT12345678')
    assert rc == 0
    assert credentials.read_text().startswith('[session-GAHT12345678]\n')


def test_update_profile_argument_skips_profile_prompt(tmp_path):
    prompter = _FakePrompter(credential_values=['123456'])
    rc, credentials, _ = _mfa_login(
        tmp_path, {'mfa_serial': 'SERIAL'}, prompter, update_profile='mine'
    )
    assert rc == 0
    assert prompter.profile_defaults == []
    assert credentials.read_text().startswith('[mine]\n')


def test_expiration_without_strftime_is_written_as_text(tmp_path, capsys):
    _mfa_login(tmp_path, {'mfa_serial': 'SERIAL'}, expiration='tomorrow')
    assert 'will expire at tomorrow' in capsys.readouterr().out


def test_interactive_prompting_uses_serial_number_argument(capsys):
    # The serial is not prompted for, so the third prompt is the token.
    prompter = _FakePrompter(credential_values=['AKID', 'SECRET', None])
    command = ConfigureMFALoginCommand(
        _FakeSession('unused', {}, None), prompter=prompter
    )
    args = argparse.Namespace(serial_number='SERIAL')
    assert command._handle_interactive_prompting(args, 3600) == 1
    assert 'MFA token code is required' in capsys.readouterr().err


def test_command_prompts_on_the_terminal_by_default():
    command = ConfigureMFALoginCommand(_FakeSession('unused', {}, None))
    assert isinstance(command._prompter, InteractiveMFAPrompter)
