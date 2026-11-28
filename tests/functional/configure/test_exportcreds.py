# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta

from botocore.credentials import SSOProvider
from botocore.tokens import SSOTokenProvider
from dateutil.parser import parse
from dateutil.tz import tzutc

import awscli.clidriver
from awscli.customizations import assumerole, sso
from awscli.customizations.configure.exportcreds import (
    ConfigureExportCredentialsCommand,
)
from awscli.testutils import (
    BaseAWSCommandParamsTest,
    create_clidriver,
    mock,
)


class TestExportCredentialsCredentialCache(BaseAWSCommandParamsTest):
    def setUp(self):
        super().setUp()
        # Role profiles only; keep env credentials out of the chain.
        del self.environ['AWS_ACCESS_KEY_ID']
        del self.environ['AWS_SECRET_ACCESS_KEY']
        self.config_file = os.path.join(self._config_dir, 'config')
        self.cache_dir = os.path.join(self._config_dir, 'cli-cache')
        cache_dir_patch = mock.patch.object(
            assumerole, 'CACHE_DIR', self.cache_dir
        )
        cache_dir_patch.start()
        self.addCleanup(cache_dir_patch.stop)

    def write_config(self, extra=''):
        with open(self.config_file, 'w') as f:
            f.write(
                '[profile A]\n'
                'role_arn = arn:aws:iam::123456789012:role/RoleA\n'
                'source_profile = B\n'
                f'{extra}\n'
                '[profile B]\n'
                'aws_access_key_id = abc123\n'
                'aws_secret_access_key = def456\n'
            )

    def assume_role_response(self, access_key):
        return {
            'Credentials': {
                'AccessKeyId': access_key,
                'SecretAccessKey': 'secret',
                'SessionToken': 'token',
                'Expiration': datetime.now(tzutc()) + timedelta(hours=1),
            },
            'AssumedRoleUser': {
                'AssumedRoleId': 'roleid',
                'Arn': 'arn:aws:sts::123456789012:assumed-role/RoleA/s',
            },
        }

    def export_credentials(self, access_key):
        # A new driver per command, as each aws invocation is a new process.
        # The command records its profile in the environment to catch
        # recursion; a new process wouldn't inherit it from a sibling.
        self.environ.pop(
            ConfigureExportCredentialsCommand._RECURSION_VAR, None
        )
        self.driver = create_clidriver()
        self.entry_point = awscli.clidriver.AWSCLIEntryPoint(self.driver)
        self.parsed_responses = [self.assume_role_response(access_key)]
        stdout, _, _ = self.run_cmd(
            'configure export-credentials --profile A --format process'
        )
        return json.loads(stdout)

    def assume_role_calls(self):
        return [
            model.name
            for model, _ in self.operations_called
            if model.name == 'AssumeRole'
        ]

    def cache_files(self):
        if not os.path.isdir(self.cache_dir):
            return []
        return os.listdir(self.cache_dir)

    def test_memory_profile_writes_no_cache_file(self):
        self.write_config('credential_cache = memory\n')
        first = self.export_credentials('first')
        second = self.export_credentials('second')
        self.assertEqual(first['AccessKeyId'], 'first')
        self.assertEqual(second['AccessKeyId'], 'second')
        self.assertEqual(len(self.assume_role_calls()), 2)
        self.assertEqual(self.cache_files(), [])

    def test_default_profile_writes_cache_file(self):
        self.write_config()
        first = self.export_credentials('first')
        second = self.export_credentials('second')
        self.assertEqual(first['AccessKeyId'], 'first')
        # The second command reads the cache file instead of calling STS.
        self.assertEqual(second['AccessKeyId'], 'first')
        self.assertEqual(len(self.assume_role_calls()), 1)
        self.assertEqual(len(self.cache_files()), 1)


class TestExportCredentialsProviders(BaseAWSCommandParamsTest):
    def setUp(self):
        super().setUp()
        # Keep env credentials out of the chain.
        del self.environ['AWS_ACCESS_KEY_ID']
        del self.environ['AWS_SECRET_ACCESS_KEY']
        self.config_file = os.path.join(self._config_dir, 'config')
        self.credentials_file = os.path.join(self._config_dir, 'credentials')
        self.environ['AWS_SHARED_CREDENTIALS_FILE'] = self.credentials_file
        self.cache_dir = os.path.join(self._config_dir, 'cli-cache')
        self.sso_cache_dir = os.path.join(self._config_dir, 'sso-cache')
        for patch in (
            mock.patch.object(assumerole, 'CACHE_DIR', self.cache_dir),
            # SSO role credentials are cached in the same directory.
            mock.patch.object(sso, 'AWS_CREDS_CACHE_DIR', self.cache_dir),
            mock.patch.object(
                SSOProvider, '_SSO_TOKEN_CACHE_DIR', self.sso_cache_dir
            ),
            mock.patch.object(
                SSOTokenProvider, '_SSO_TOKEN_CACHE_DIR', self.sso_cache_dir
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def write_file(self, filename, contents):
        with open(filename, 'w') as f:
            f.write(contents)

    def export_credentials(self, profile):
        self.driver = create_clidriver()
        self.entry_point = awscli.clidriver.AWSCLIEntryPoint(self.driver)
        stdout, _, _ = self.run_cmd(
            f'configure export-credentials --profile {profile} '
            '--format process'
        )
        return json.loads(stdout)

    def test_exports_keys_from_credentials_file(self):
        self.write_file(self.config_file, '[profile dev]\n')
        self.write_file(
            self.credentials_file,
            '[dev]\n'
            'aws_access_key_id = AKIDFROMFILE\n'
            'aws_secret_access_key = secret-from-file\n',
        )
        self.assertEqual(
            self.export_credentials('dev'),
            {
                'Version': 1,
                'AccessKeyId': 'AKIDFROMFILE',
                'SecretAccessKey': 'secret-from-file',
            },
        )

    def test_exports_keys_from_config_file(self):
        self.write_file(
            self.config_file,
            '[profile dev]\n'
            'aws_access_key_id = AKIDFROMCONFIG\n'
            'aws_secret_access_key = secret-from-config\n'
            'aws_session_token = token-from-config\n',
        )
        self.assertEqual(
            self.export_credentials('dev'),
            {
                'Version': 1,
                'AccessKeyId': 'AKIDFROMCONFIG',
                'SecretAccessKey': 'secret-from-config',
                'SessionToken': 'token-from-config',
            },
        )

    def test_exports_credential_process_credentials(self):
        credential_process = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            'botocore',
            'utils',
            'credentialprocess.py',
        )
        self.write_file(
            self.config_file,
            '[profile dev]\n'
            f'credential_process = {sys.executable} {credential_process}\n',
        )
        self.assertEqual(
            self.export_credentials('dev'),
            {'Version': 1, 'AccessKeyId': 'spam', 'SecretAccessKey': 'eggs'},
        )

    def test_exports_sso_role_credentials(self):
        os.makedirs(self.sso_cache_dir)
        expires_at = datetime.now(tzutc()) + timedelta(hours=1)
        self.write_file(
            os.path.join(
                self.sso_cache_dir,
                hashlib.sha1(b'dev-session').hexdigest() + '.json',
            ),
            json.dumps(
                {
                    'accessToken': 'sso.token',
                    'expiresAt': expires_at.strftime('%Y-%m-%dT%H:%M:%SZ'),
                }
            ),
        )
        self.write_file(
            self.config_file,
            '[profile dev]\n'
            'sso_session = dev-session\n'
            'sso_account_id = 123456789012\n'
            'sso_role_name = Admin\n'
            '[sso-session dev-session]\n'
            'sso_region = us-east-1\n'
            'sso_start_url = https://example.awsapps.com/start\n',
        )
        self.parsed_responses = [
            {
                'roleCredentials': {
                    'accessKeyId': 'ASIASSO',
                    'secretAccessKey': 'sso-secret',
                    'sessionToken': 'sso-session-token',
                    'expiration': int(expires_at.timestamp()) * 1000,
                }
            }
        ]

        exported = self.export_credentials('dev')

        self.assertEqual(exported['AccessKeyId'], 'ASIASSO')
        self.assertEqual(exported['SecretAccessKey'], 'sso-secret')
        self.assertEqual(exported['SessionToken'], 'sso-session-token')
        self.assertEqual(
            parse(exported['Expiration']), expires_at.replace(microsecond=0)
        )
        params = self.operations_called[0][1]
        self.assertEqual(
            params,
            {
                'roleName': 'Admin',
                'accountId': '123456789012',
                'accessToken': 'sso.token',
            },
        )
