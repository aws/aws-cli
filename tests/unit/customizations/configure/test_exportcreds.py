# Copyright 2022 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import io
import json
import os
from datetime import datetime, timedelta

import pytest
from botocore.credentials import Credentials as StaticCredentials
from botocore.credentials import ReadOnlyCredentials, RefreshableCredentials
from botocore.exceptions import ClientError
from botocore.session import Session
from botocore.utils import SSOTokenLoader
from dateutil.tz import tzutc

from awscli.customizations.configure import exportcreds as exportcreds_mod
from awscli.customizations.configure.exportcreds import (
    BaseCredentialFormatter,
    BashEnvVarFormatter,
    BashNoExportEnvFormatter,
    ConfigureExportCredentialsCommand,
    CredentialProcessFormatter,
    Credentials,
    FishShellFormatter,
    PowershellFormatter,
    WindowsCmdFormatter,
    convert_botocore_credentials,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.testutils import mock, unittest


class JSONValue:
    def __init__(self, json_str):
        self.json_str = json_str
        self.parsed_json = json.loads(json_str)

    def __eq__(self, other):
        if isinstance(other, str):
            other_parsed = json.loads(other)
            return self.parsed_json == other_parsed
        return self.parsed_json == other


@pytest.mark.parametrize(
    'format_cls, expected',
    [
        (
            BashEnvVarFormatter,
            (
                (
                    'export AWS_ACCESS_KEY_ID=access_key\n'
                    'export AWS_SECRET_ACCESS_KEY=secret_key\n'
                ),
                (
                    'export AWS_ACCESS_KEY_ID=access_key\n'
                    'export AWS_SECRET_ACCESS_KEY=secret_key\n'
                    'export AWS_SESSION_TOKEN=token\n'
                    'export AWS_CREDENTIAL_EXPIRATION=2023-01-01T00:00:00Z\n'
                ),
            ),
        ),
        (
            BashNoExportEnvFormatter,
            (
                (
                    'AWS_ACCESS_KEY_ID=access_key\n'
                    'AWS_SECRET_ACCESS_KEY=secret_key\n'
                ),
                (
                    'AWS_ACCESS_KEY_ID=access_key\n'
                    'AWS_SECRET_ACCESS_KEY=secret_key\n'
                    'AWS_SESSION_TOKEN=token\n'
                    'AWS_CREDENTIAL_EXPIRATION=2023-01-01T00:00:00Z\n'
                ),
            ),
        ),
        (
            PowershellFormatter,
            (
                (
                    '$Env:AWS_ACCESS_KEY_ID="access_key"\n'
                    '$Env:AWS_SECRET_ACCESS_KEY="secret_key"\n'
                ),
                (
                    '$Env:AWS_ACCESS_KEY_ID="access_key"\n'
                    '$Env:AWS_SECRET_ACCESS_KEY="secret_key"\n'
                    '$Env:AWS_SESSION_TOKEN="token"\n'
                    '$Env:AWS_CREDENTIAL_EXPIRATION="2023-01-01T00:00:00Z"\n'
                ),
            ),
        ),
        (
            WindowsCmdFormatter,
            (
                (
                    'set AWS_ACCESS_KEY_ID=access_key\n'
                    'set AWS_SECRET_ACCESS_KEY=secret_key\n'
                ),
                (
                    'set AWS_ACCESS_KEY_ID=access_key\n'
                    'set AWS_SECRET_ACCESS_KEY=secret_key\n'
                    'set AWS_SESSION_TOKEN=token\n'
                    'set AWS_CREDENTIAL_EXPIRATION=2023-01-01T00:00:00Z\n'
                ),
            ),
        ),
        (
            FishShellFormatter,
            (
                (
                    'set -gx AWS_ACCESS_KEY_ID "access_key"\n'
                    'set -gx AWS_SECRET_ACCESS_KEY "secret_key"\n'
                ),
                (
                    'set -gx AWS_ACCESS_KEY_ID "access_key"\n'
                    'set -gx AWS_SECRET_ACCESS_KEY "secret_key"\n'
                    'set -gx AWS_SESSION_TOKEN "token"\n'
                    'set -gx AWS_CREDENTIAL_EXPIRATION "2023-01-01T00:00:00Z"\n'
                ),
            ),
        ),
        (
            CredentialProcessFormatter,
            (
                JSONValue(
                    '{"Version": 1, "AccessKeyId": "access_key", '
                    '"SecretAccessKey": "secret_key"}'
                ),
                JSONValue(
                    '{"Version": 1, "AccessKeyId": "access_key", '
                    '"SecretAccessKey": "secret_key", "SessionToken": '
                    '"token", "Expiration": "2023-01-01T00:00:00Z"}'
                ),
            ),
        ),
    ],
)
def test_cred_formatter(format_cls, expected):
    stream = io.StringIO()
    expected_static, expected_temporary = expected
    formatter = format_cls(stream)

    # Static case, only access_key/secret_key
    creds = Credentials('access_key', 'secret_key', None, None)
    formatter.display_credentials(creds)
    assert stream.getvalue() == expected_static

    # Refreshable case, access_key/secret_key/token/expiration.
    # Reset back to an empty stream.
    stream.truncate(0)
    stream.seek(0)
    expiry = '2023-01-01T00:00:00Z'
    temp_creds = Credentials('access_key', 'secret_key', 'token', expiry)
    formatter.display_credentials(temp_creds)
    assert stream.getvalue() == expected_temporary


class TestCanConvertBotocoreCredentials(unittest.TestCase):
    def test_can_convert_static_creds_with_no_expiry(self):
        self.assertEqual(
            convert_botocore_credentials(
                StaticCredentials('access_key', 'secret_key')
            ),
            Credentials(
                'access_key', 'secret_key', token=None, expiry_time=None
            ),
        )

    def test_can_convert_creds_with_token_and_no_expiry(self):
        self.assertEqual(
            convert_botocore_credentials(
                StaticCredentials('access_key', 'secret_key', 'token')
            ),
            Credentials('access_key', 'secret_key', 'token', expiry_time=None),
        )

    def test_can_convert_refreshable_with_expiry(self):
        expiry = datetime.now(tzutc()) + timedelta(hours=12)
        self.assertEqual(
            convert_botocore_credentials(
                RefreshableCredentials(
                    'access_key',
                    'secret_key',
                    'token',
                    expiry_time=expiry,
                    refresh_using=None,
                    method='explicit',
                )
            ),
            Credentials(
                'access_key',
                'secret_key',
                'token',
                expiry_time=expiry.isoformat(),
            ),
        )

    def test_no_expiry_time_if_non_datetime_value(self):
        bad_creds = mock.Mock(spec=StaticCredentials)
        bad_creds.get_frozen_credentials.return_value = ReadOnlyCredentials(
            'access_key', 'secret_key', 'token'
        )
        bad_creds._expiry_time = 'not a datetime'
        self.assertEqual(
            convert_botocore_credentials(bad_creds),
            Credentials('access_key', 'secret_key', 'token', expiry_time=None),
        )


class TestConfigureExportCredentialsCommand(unittest.TestCase):
    def setUp(self):
        self.session = mock.Mock(spec=Session)
        self.session.emit_first_non_none_response.return_value = None
        self.out_stream = io.StringIO()
        self.err_stream = io.StringIO()
        self.os_env = {}
        self.session.get_config_variable.return_value = 'default'
        self.export_creds_cmd = ConfigureExportCredentialsCommand(
            self.session, self.out_stream, self.err_stream, env=self.os_env
        )
        self.global_args = mock.Mock()
        self.expiry = '2023-01-01T00:00:00Z'
        self.creds = StaticCredentials('access_key', 'secret_key')

    def test_can_export_creds(self):
        self.session.get_credentials.return_value = self.creds
        rc = self.export_creds_cmd(args=[], parsed_globals=self.global_args)
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.out_stream.getvalue(),
            JSONValue(
                '{"Version": 1, "AccessKeyId": "access_key", '
                '"SecretAccessKey": "secret_key"}'
            ),
        )

    def test_can_export_creds_explicit_format(self):
        self.session.get_credentials.return_value = self.creds
        rc = self.export_creds_cmd(
            args=['--format', 'env'], parsed_globals=self.global_args
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.out_stream.getvalue(),
            'export AWS_ACCESS_KEY_ID=access_key\n'
            'export AWS_SECRET_ACCESS_KEY=secret_key\n',
        )

    def test_show_error_when_no_cred(self):
        self.session.get_credentials.return_value = None
        with pytest.raises(ConfigurationError) as excinfo:
            self.export_creds_cmd(args=[], parsed_globals=self.global_args)
        self.assertIn('Unable to retrieve credentials', str(excinfo))

    def test_show_error_when_cred_resolution_errors(self):
        self.session.get_credentials.side_effect = Exception(
            "resolution failed"
        )
        with pytest.raises(ConfigurationError) as excinfo:
            self.export_creds_cmd(args=[], parsed_globals=self.global_args)
        self.assertIn('resolution failed', str(excinfo))

    def test_can_detect_recursive_resolution(self):
        self.os_env['_AWS_CLI_PROFILE_CHAIN'] = 'default'
        with pytest.raises(ConfigurationError) as excinfo:
            self.export_creds_cmd(args=[], parsed_globals=self.global_args)
        self.assertIn(
            'Credential process resolution detected an infinite loop',
            str(excinfo),
        )

    def test_nested_calls_not_recursive(self):
        self.session.get_credentials.return_value = self.creds
        # If we've seen the profiles foo and bar:
        self.os_env['_AWS_CLI_PROFILE_CHAIN'] = 'foo,bar'
        # And we're now on baz, then we shouldn't get an error
        # because there's no cycle.
        self.session.get_config_variable.return_value = 'baz'
        rc = self.export_creds_cmd(args=[], parsed_globals=self.global_args)
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.out_stream.getvalue(),
            JSONValue(
                '{"Version": 1, "AccessKeyId": "access_key", '
                '"SecretAccessKey": "secret_key"}'
            ),
        )

    def test_nested_calls_with_cycle(self):
        self.session.get_credentials.return_value = self.creds
        self.os_env['_AWS_CLI_PROFILE_CHAIN'] = 'foo,bar,baz'
        self.session.get_config_variable.return_value = 'bar'
        with pytest.raises(ConfigurationError) as excinfo:
            self.export_creds_cmd(args=[], parsed_globals=self.global_args)
        self.assertIn(
            'Credential process resolution detected an infinite loop',
            str(excinfo),
        )

    def test_handles_comma_char_in_profile_name_no_cycle(self):
        self.session.get_credentials.return_value = self.creds
        self.os_env['_AWS_CLI_PROFILE_CHAIN'] = 'foo,bar,baz'
        # Shouldn't be a cycle, the comma is part of the profile name.
        self.session.get_config_variable.return_value = 'bar,baz'
        rc = self.export_creds_cmd(args=[], parsed_globals=self.global_args)
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.out_stream.getvalue(),
            JSONValue(
                '{"Version": 1, "AccessKeyId": "access_key", '
                '"SecretAccessKey": "secret_key"}'
            ),
        )

    def test_detects_comma_char_with_cycle(self):
        self.session.get_credentials.return_value = self.creds
        # To test the round tripping of CSV writing/reading, we'll invoke
        # the command twice to ensure however it records the profiles
        # that it detects a cycle with names that need to be escaped/quoted.
        self.os_env['_AWS_CLI_PROFILE_CHAIN'] = 'foo,bar'
        self.session.get_config_variable.return_value = 'bar,baz'
        # First time it succeeds.
        rc = self.export_creds_cmd(args=[], parsed_globals=self.global_args)
        self.assertEqual(rc, 0)
        # Second time, it detects the cycle.
        second_invoke = ConfigureExportCredentialsCommand(
            self.session, self.out_stream, self.err_stream, env=self.os_env
        )
        with pytest.raises(ConfigurationError) as excinfo:
            second_invoke(args=[], parsed_globals=self.global_args)
        self.assertIn(
            'Credential process resolution detected an infinite loop',
            str(excinfo),
        )

    def test_max_recursion_limit(self):
        self.session.get_credentials.return_value = self.creds
        self.os_env['_AWS_CLI_PROFILE_CHAIN'] = ','.join(
            ['a', 'b', 'c', 'd', 'e', 'f', 'g']
        )
        with pytest.raises(ConfigurationError) as excinfo:
            self.export_creds_cmd(args=[], parsed_globals=self.global_args)
        self.assertIn(
            'Maximum recursive credential process resolution reached',
            str(excinfo),
        )


class TestRevokeSSOTokenFlag(unittest.TestCase):
    def setUp(self):
        self.session = mock.Mock(spec=Session)
        self.session.emit_first_non_none_response.return_value = None
        self.session.get_config_variable.return_value = 'default'
        self.session.get_credentials.return_value = StaticCredentials(
            'access_key', 'secret_key', 'token'
        )
        self.out_stream = io.StringIO()
        self.err_stream = io.StringIO()
        self.os_env = {}
        self.global_args = mock.Mock()
        self.tmpdir = mock.MagicMock()

        # Patch SSO_TOKEN_DIR to a temp dir for the duration of the test.
        self._tmp_token_dir = os.path.join(
            os.path.dirname(__file__), '_tmp_sso_cache_test'
        )
        os.makedirs(self._tmp_token_dir, exist_ok=True)
        self._token_dir_patcher = mock.patch.object(
            exportcreds_mod, 'SSO_TOKEN_DIR', self._tmp_token_dir
        )
        self._token_dir_patcher.start()

        self.export_creds_cmd = ConfigureExportCredentialsCommand(
            self.session, self.out_stream, self.err_stream, env=self.os_env
        )

    def tearDown(self):
        self._token_dir_patcher.stop()
        for name in os.listdir(self._tmp_token_dir):
            os.remove(os.path.join(self._tmp_token_dir, name))
        os.rmdir(self._tmp_token_dir)

    def _write_token_cache(self, start_url, session_name, contents):
        # Compute the cache filename via botocore's SSOTokenLoader, the
        # authority for where SSO tokens are written by ``aws sso login``.
        # Pinning the test to that contract — rather than to the command's
        # own cache-key helper — ensures we catch drift between this
        # command's lookup logic and botocore's storage logic.
        cache_key = SSOTokenLoader()._generate_cache_key(
            start_url, session_name
        )
        path = os.path.join(self._tmp_token_dir, cache_key + '.json')
        with open(path, 'w') as f:
            json.dump(contents, f)
        return path

    def _sso_session_profile_config(self):
        return {
            'scoped': {'sso_session': 'my-session'},
            'full': {
                'sso_sessions': {
                    'my-session': {
                        'sso_region': 'us-east-1',
                        'sso_start_url': 'https://example.awsapps.com/start',
                    }
                }
            },
        }

    def _legacy_profile_config(self):
        return {
            'scoped': {
                'sso_region': 'us-east-1',
                'sso_start_url': 'https://example.awsapps.com/start',
            },
            'full': {},
        }

    def _assume_role_chain_profile_config(self):
        # Active profile assumes a role and sources its SSO token from
        # another profile via ``source_profile``; that source profile is
        # the one holding the IAM Identity Center config.
        return {
            'scoped': {
                'role_arn': 'arn:aws:iam::123456789012:role/target',
                'source_profile': 'sso-base',
            },
            'full': {
                'profiles': {
                    'sso-base': {'sso_session': 'my-session'},
                },
                'sso_sessions': {
                    'my-session': {
                        'sso_region': 'us-east-1',
                        'sso_start_url': 'https://example.awsapps.com/start',
                    }
                },
            },
        }

    def _wire_profile(self, profile_config):
        self.session.get_scoped_config.return_value = profile_config['scoped']
        self.session.full_config = profile_config['full']

    def test_revokes_token_for_sso_session_profile(self):
        self._wire_profile(self._sso_session_profile_config())
        cache_path = self._write_token_cache(
            start_url='https://example.awsapps.com/start',
            session_name='my-session',
            contents={'accessToken': 'abc123', 'region': 'us-east-1'},
        )
        sso_client = mock.Mock()
        self.session.create_client.return_value = sso_client

        rc = self.export_creds_cmd(
            args=['--revoke-sso-token'], parsed_globals=self.global_args
        )

        self.assertEqual(rc, 0)
        self.session.create_client.assert_called_once_with(
            'sso',
            region_name='us-east-1',
            verify=self.global_args.verify_ssl,
        )
        sso_client.logout.assert_called_once_with(accessToken='abc123')
        self.assertFalse(os.path.exists(cache_path))

    def test_revokes_token_for_legacy_sso_profile(self):
        self._wire_profile(self._legacy_profile_config())
        cache_path = self._write_token_cache(
            start_url='https://example.awsapps.com/start',
            session_name=None,
            contents={'accessToken': 'legacy-token', 'region': 'us-east-1'},
        )
        sso_client = mock.Mock()
        self.session.create_client.return_value = sso_client

        rc = self.export_creds_cmd(
            args=['--revoke-sso-token'], parsed_globals=self.global_args
        )

        self.assertEqual(rc, 0)
        sso_client.logout.assert_called_once_with(accessToken='legacy-token')
        self.assertFalse(os.path.exists(cache_path))

    def test_no_op_for_non_sso_profile(self):
        self._wire_profile({'scoped': {}, 'full': {}})
        rc = self.export_creds_cmd(
            args=['--revoke-sso-token'], parsed_globals=self.global_args
        )
        self.assertEqual(rc, 0)
        self.session.create_client.assert_not_called()

    def test_no_op_when_cache_file_missing(self):
        self._wire_profile(self._sso_session_profile_config())
        # No cache file written.
        rc = self.export_creds_cmd(
            args=['--revoke-sso-token'], parsed_globals=self.global_args
        )
        self.assertEqual(rc, 0)
        self.session.create_client.assert_not_called()

    def test_revokes_token_via_source_profile_chain(self):
        # An assume-role profile resolves its SSO token through
        # ``source_profile``; the token under that source profile's session
        # must be the one revoked.
        self._wire_profile(self._assume_role_chain_profile_config())
        cache_path = self._write_token_cache(
            start_url='https://example.awsapps.com/start',
            session_name='my-session',
            contents={'accessToken': 'chained-token', 'region': 'us-east-1'},
        )
        sso_client = mock.Mock()
        self.session.create_client.return_value = sso_client

        rc = self.export_creds_cmd(
            args=['--revoke-sso-token'], parsed_globals=self.global_args
        )

        self.assertEqual(rc, 0)
        sso_client.logout.assert_called_once_with(accessToken='chained-token')
        self.assertFalse(os.path.exists(cache_path))

    def test_no_op_when_source_profile_chain_has_no_sso(self):
        # Assume-role chain that bottoms out at a non-SSO profile must not
        # revoke anything.
        self._wire_profile(
            {
                'scoped': {
                    'role_arn': 'arn:aws:iam::123456789012:role/target',
                    'source_profile': 'static-base',
                },
                'full': {
                    'profiles': {
                        'static-base': {'aws_access_key_id': 'AKID'},
                    },
                },
            }
        )
        rc = self.export_creds_cmd(
            args=['--revoke-sso-token'], parsed_globals=self.global_args
        )
        self.assertEqual(rc, 0)
        self.session.create_client.assert_not_called()

    def test_no_op_on_source_profile_cycle(self):
        # A malformed config where source_profile forms a cycle must
        # terminate and revoke nothing rather than loop forever.
        self._wire_profile(
            {
                'scoped': {'source_profile': 'a'},
                'full': {
                    'profiles': {
                        'a': {'source_profile': 'b'},
                        'b': {'source_profile': 'a'},
                    },
                },
            }
        )
        rc = self.export_creds_cmd(
            args=['--revoke-sso-token'], parsed_globals=self.global_args
        )
        self.assertEqual(rc, 0)
        self.session.create_client.assert_not_called()

    def test_swallows_non_client_error_from_revoke_call(self):
        # ``revoke_sso_token`` only catches ClientError. Non-ClientError
        # transport-level exceptions (BotoCoreError, EndpointResolutionError,
        # network failures, etc.) must not crash the export command, since
        # credentials have already been emitted.
        self._wire_profile(self._sso_session_profile_config())
        self._write_token_cache(
            start_url='https://example.awsapps.com/start',
            session_name='my-session',
            contents={'accessToken': 'abc123', 'region': 'us-east-1'},
        )
        self.session.create_client.side_effect = RuntimeError(
            'simulated transport failure'
        )

        rc = self.export_creds_cmd(
            args=['--revoke-sso-token'], parsed_globals=self.global_args
        )

        self.assertEqual(rc, 0)
        # Credentials must still have been emitted to stdout.
        emitted = json.loads(self.out_stream.getvalue())
        self.assertEqual(emitted['AccessKeyId'], 'access_key')

    def test_swallows_logout_api_error_and_still_removes_cache(self):
        self._wire_profile(self._sso_session_profile_config())
        cache_path = self._write_token_cache(
            start_url='https://example.awsapps.com/start',
            session_name='my-session',
            contents={'accessToken': 'abc123', 'region': 'us-east-1'},
        )
        sso_client = mock.Mock()
        sso_client.logout.side_effect = ClientError(
            {'Error': {'Code': 'UnauthorizedException', 'Message': 'expired'}},
            'Logout',
        )
        self.session.create_client.return_value = sso_client

        rc = self.export_creds_cmd(
            args=['--revoke-sso-token'], parsed_globals=self.global_args
        )

        self.assertEqual(rc, 0)
        sso_client.logout.assert_called_once()
        self.assertFalse(os.path.exists(cache_path))

    def test_credentials_still_emitted_when_revoke_fails(self):
        self._wire_profile(self._sso_session_profile_config())
        # Cache contents missing required keys -> revoke is a no-op, but
        # output must still be produced.
        self._write_token_cache(
            start_url='https://example.awsapps.com/start',
            session_name='my-session',
            contents={'accessToken': ''},
        )
        rc = self.export_creds_cmd(
            args=['--revoke-sso-token'], parsed_globals=self.global_args
        )
        self.assertEqual(rc, 0)
        emitted = json.loads(self.out_stream.getvalue())
        self.assertEqual(emitted['AccessKeyId'], 'access_key')
        self.assertEqual(emitted['SecretAccessKey'], 'secret_key')

    def test_flag_off_does_not_revoke(self):
        self._wire_profile(self._sso_session_profile_config())
        self._write_token_cache(
            start_url='https://example.awsapps.com/start',
            session_name='my-session',
            contents={'accessToken': 'abc123', 'region': 'us-east-1'},
        )
        rc = self.export_creds_cmd(args=[], parsed_globals=self.global_args)
        self.assertEqual(rc, 0)
        self.session.create_client.assert_not_called()


def test_formatters_write_to_stdout_by_default(capsys):
    BashEnvVarFormatter().display_credentials(
        Credentials('access_key', 'secret_key', None, None)
    )
    assert capsys.readouterr().out == (
        'export AWS_ACCESS_KEY_ID=access_key\n'
        'export AWS_SECRET_ACCESS_KEY=secret_key\n'
    )


def test_base_formatter_writes_nothing():
    stream = io.StringIO()
    BaseCredentialFormatter(stream).display_credentials(
        Credentials('access_key', 'secret_key', None, None)
    )
    assert stream.getvalue() == ''


def test_unset_profile_is_recorded_as_default_in_the_profile_chain():
    session = mock.Mock(spec=Session)
    session.emit_first_non_none_response.return_value = None
    session.get_config_variable.return_value = None
    session.get_credentials.return_value = StaticCredentials(
        'access_key', 'secret_key'
    )
    env = {}
    command = ConfigureExportCredentialsCommand(
        session, io.StringIO(), io.StringIO(), env=env
    )
    command(args=[], parsed_globals=mock.Mock())
    assert env['_AWS_CLI_PROFILE_CHAIN'] == 'default'
