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
"""The db commands mint the relay's AWS Sign-In token in the region the
command runs in, however that region is set (aws/aws-cli#11066)."""

from urllib.parse import urlparse

import awscli.clidriver
from awscli.testutils import BaseAWSCommandParamsTest, create_clidriver

_ARN = (
    'arn:aws:amplifygen3:ap-southeast-2:123456789012:app/my-app/'
    'environment/preview/branch/main'
)
_GET_BRANCH = {
    'BranchArn': _ARN,
    'Backend': {
        'DatabaseConnection': {
            'Host': 'br-0a1b2c3d.db.amplify.app',
            'Port': 5432,
            'Username': 'amplify_admin',
            'DatabaseName': 'br-0a1b2c3d',
        }
    },
}
_TOKEN = {'accessToken': 'ASOAexample', 'expiresIn': 900}
_DB_TOKEN = [
    'amplifygen3',
    'db',
    'token',
    '--branch-arn',
    _ARN,
    '--output',
    'json',
]


class TestDbTokenSignInRegion(BaseAWSCommandParamsTest):
    def setUp(self):
        super().setUp()
        self.environ['HOME'] = self._config_dir
        self.environ['USERPROFILE'] = self._config_dir
        # No region from the instance metadata service: only the ones a test
        # sets.
        self.environ['AWS_EC2_METADATA_DISABLED'] = 'true'
        self.environ.pop('AWS_DEFAULT_REGION')
        self.parsed_responses = [_GET_BRANCH, _TOKEN]
        self.hosts = {}

    def _record_host(self, params, model, **kwargs):
        service = model.service_model.service_name
        self.hosts[service] = urlparse(params['url']).hostname

    def _run(self, argv, profile_region=None, env_region=None):
        if profile_region:
            with open(self.environ['AWS_CONFIG_FILE'], 'a') as f:
                f.write(f'region = {profile_region}\n')
        if env_region:
            self.environ['AWS_DEFAULT_REGION'] = env_region
        # A fresh driver, so its session reads the config written above.
        self.driver = create_clidriver()
        self.entry_point = awscli.clidriver.AWSCLIEntryPoint(self.driver)
        self.driver.session.get_component('event_emitter').register(
            'before-call', self._record_host
        )
        self.run_cmd(argv)

    def assert_signs_in_in(self, region):
        self.assertIn('signin', self.hosts)
        self.assertIn(region, self.hosts['signin'].split('.'))

    def test_region_flag_alone_names_the_region(self):
        self._run(_DB_TOKEN + ['--region', 'ap-southeast-2'])
        self.assert_signs_in_in('ap-southeast-2')

    def test_region_flag_wins_over_the_environment_and_the_profile(self):
        self._run(
            _DB_TOKEN + ['--region', 'ap-southeast-2'],
            profile_region='eu-west-1',
            env_region='us-east-1',
        )
        self.assert_signs_in_in('ap-southeast-2')

    def test_the_profiles_region_without_the_flag(self):
        self._run(_DB_TOKEN, profile_region='ap-southeast-2')
        self.assert_signs_in_in('ap-southeast-2')

    def test_the_environments_region_without_the_flag(self):
        self._run(_DB_TOKEN, env_region='ap-southeast-2')
        self.assert_signs_in_in('ap-southeast-2')
