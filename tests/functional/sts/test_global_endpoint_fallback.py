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
import json

from awscli.testutils import BaseAWSCommandParamsTest


class TestSTSGlobalEndpointFallback(BaseAWSCommandParamsTest):
    def setUp(self):
        super().setUp()
        self.environ.pop('AWS_DEFAULT_REGION', None)
        self.environ.pop('AWS_REGION', None)
        self.environ['AWS_EC2_METADATA_DISABLED'] = 'true'
        self.parsed_response = {
            'UserId': 'userid',
            'Account': '123456789012',
            'Arn': 'arn:aws:iam::123456789012:user/myuser',
        }

    def test_warns_when_falling_back_to_global_endpoint(self):
        stdout, stderr, _ = self.run_cmd('sts get-caller-identity')
        self.assertEqual(
            self.last_request_dict['url'], 'https://sts.amazonaws.com/'
        )
        self.assertEqual(json.loads(stdout), self.parsed_response)
        self.assertEqual(stderr.count('warning:'), 1)
        self.assertIn('global endpoint (sts.amazonaws.com)', stderr)
        self.assertIn('AWS_STS_DISALLOW_GLOBAL_ENDPOINT=true', stderr)

    def test_no_warning_when_region_is_set(self):
        _, stderr, _ = self.run_cmd(
            'sts get-caller-identity --region us-west-2'
        )
        self.assertEqual(stderr, '')

    def test_no_warning_when_endpoint_url_is_set(self):
        # No region is set, so only the endpoint URL keeps the global
        # endpoint fallback from being detected.
        _, stderr, _ = self.run_cmd(
            'sts get-caller-identity --endpoint-url https://custom.sts.aws'
        )
        self.assertEqual(stderr, '')
        self.assertEqual(
            self.last_request_dict['url'], 'https://custom.sts.aws/'
        )

    def test_env_var_disallows_global_endpoint(self):
        self.environ['AWS_STS_DISALLOW_GLOBAL_ENDPOINT'] = 'true'
        _, stderr, _ = self.run_cmd('sts get-caller-identity', expected_rc=253)
        self.assertIn('You must specify a region', stderr)
        self.assertNotIn('warning:', stderr)
