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

import unittest

from awscli.customizations.amplifygen3.arn_utils import (
    build_environment_arn,
    parse_backend_branch_arn,
    parse_branch_arn,
    parse_environment_arn,
)


class TestBuildEnvironmentArn(unittest.TestCase):
    def test_happy_path_builds_expected_arn(self):
        self.assertEqual(
            build_environment_arn(
                'us-west-2',
                '123456789012',
                'my_app',
                'preview',
            ),
            'arn:aws:amplifygen3:us-west-2:123456789012:'
            'app/my_app/environment/preview',
        )

    def test_no_url_encoding_of_path_components(self):
        """Plain string concatenation — the env name ``pre_view-2``
        must appear verbatim in the ARN with no percent-encoding
        of the underscore, hyphen, or digit."""
        arn = build_environment_arn(
            'us-west-2',
            '123456789012',
            'my_app',
            'pre_view-2',
        )
        self.assertIn('environment/pre_view-2', arn)
        self.assertNotIn('%', arn)

    def test_no_case_folding_of_path_components(self):
        """An uppercase env name stays uppercase."""
        arn = build_environment_arn(
            'us-west-2',
            '123456789012',
            'my_app',
            'PREVIEW',
        )
        self.assertIn('environment/PREVIEW', arn)

    def test_round_trips_through_parse_environment_arn(self):
        """For three representative tuples, the parser recovers the
        original (app, env) pair from the built ARN."""
        for region, account_id, app, env in [
            ('us-west-2', '123456789012', 'my_app', 'preview'),
            ('eu-west-1', '000000000000', 'analytics-db', 'prod'),
            ('ap-northeast-1', '999999999999', 'proj_1', 'env_42'),
        ]:
            arn = build_environment_arn(
                region,
                account_id,
                app,
                env,
            )
            self.assertEqual(
                parse_environment_arn(arn),
                (app, env),
            )


class TestParseBackendBranchArn(unittest.TestCase):
    def test_app_environment_and_branch_id(self):
        self.assertEqual(
            parse_backend_branch_arn(
                'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/'
                'environment/preview/backend-branch/br-0123abcd_main'
            ),
            ('myapp', 'preview', 'br-0123abcd'),
        )

    def test_not_a_backend_branch_arn(self):
        for arn in (
            None,
            '',
            'main',
            'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/'
            'environment/preview/branch/source-upload',
            'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/'
            'environment/preview',
        ):
            self.assertIsNone(parse_backend_branch_arn(arn), arn)


class TestParseBranchArn(unittest.TestCase):
    def test_region_app_environment_and_branch_name(self):
        self.assertEqual(
            parse_branch_arn(
                'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/'
                'environment/preview/branch/source-upload'
            ),
            ('us-east-1', 'myapp', 'preview', 'source-upload'),
        )

    def test_not_a_branch_arn(self):
        for arn in (
            None,
            '',
            'main',
            'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/'
            'environment/preview/backend-branch/br-0123abcd_main',
            'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/'
            'environment/preview',
            'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/'
            'environment/preview/branch/a/b',
        ):
            self.assertIsNone(parse_branch_arn(arn), arn)
