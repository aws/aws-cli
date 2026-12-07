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

from awscli.customizations.amplifygen3.logs.logs import (
    BRANCH_RECORD_FIELD,
    CloudWatchTarget,
    LogGroupResolver,
)


class TestLogGroupResolver(unittest.TestCase):
    def setUp(self):
        self.resolver = LogGroupResolver()

    def test_access_logs_returns_cloudwatch_target(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'access',
        )
        self.assertIsInstance(target, CloudWatchTarget)

    def test_runtime_logs_returns_cloudwatch_target(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'runtime',
        )
        self.assertIsInstance(target, CloudWatchTarget)

    def test_access_log_group_matches_convention(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'access',
        )
        self.assertEqual(
            target.log_group,
            '/aws/amplifygen3/sample-app/preview/access-logs',
        )

    def test_runtime_log_group_matches_convention(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'runtime',
        )
        self.assertEqual(
            target.log_group,
            '/aws/amplifygen3/sample-app/preview/runtime-logs.local',
        )

    # Golden-value tests: fixed inputs produce stable strings.
    # If the naming convention changes, these tests will fail loudly.
    def test_golden_value_access(self):
        target = self.resolver.resolve(
            'amplify-demo',
            'preview',
            'd-abc123',
            'access',
        )
        self.assertEqual(
            target.log_group,
            '/aws/amplifygen3/amplify-demo/preview/access-logs',
        )

    def test_golden_value_runtime(self):
        target = self.resolver.resolve(
            'amplify-demo',
            'production',
            'd-xyz789',
            'runtime',
        )
        self.assertEqual(
            target.log_group,
            '/aws/amplifygen3/amplify-demo/production/runtime-logs.local',
        )

    def test_deployment_log_group_matches_convention(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'deployment',
        )
        self.assertEqual(target.log_group, '/aws/amplifygen3/sample-app/build')

    def test_deployment_log_group_is_not_env_scoped(self):
        preview = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-1',
            'deployment',
        )
        production = self.resolver.resolve(
            'sample-app',
            'production',
            'dep-2',
            'deployment',
        )
        self.assertEqual(preview.log_group, production.log_group)

    def test_deployment_target_carries_deployment_stream(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'deployment',
        )
        self.assertEqual(target.log_stream, 'dep-123')

    def test_runtime_target_has_no_stream(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'runtime',
        )
        self.assertIsNone(target.log_stream)

    def test_access_target_has_no_stream(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'access',
        )
        self.assertIsNone(target.log_stream)

    def test_golden_value_deployment(self):
        target = self.resolver.resolve(
            'amplify-demo',
            'production',
            'd-xyz789',
            'deployment',
        )
        self.assertEqual(
            target.log_group, '/aws/amplifygen3/amplify-demo/build'
        )
        self.assertEqual(target.log_stream, 'd-xyz789')

    def test_unknown_log_type_raises_value_error(self):
        with self.assertRaises(ValueError) as ctx:
            self.resolver.resolve(
                'sample-app',
                'preview',
                'dep-123',
                'unknown',
            )
        self.assertIn('Unknown log_type', str(ctx.exception))
        self.assertIn('unknown', str(ctx.exception))

    def test_app_name_with_special_chars(self):
        target = self.resolver.resolve(
            'my-cool-app',
            'preview',
            'dep-1',
            'access',
        )
        self.assertEqual(
            target.log_group,
            '/aws/amplifygen3/my-cool-app/preview/access-logs',
        )

    def test_firewall_logs_returns_cloudwatch_target(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'firewall',
        )
        self.assertIsInstance(target, CloudWatchTarget)

    def test_firewall_log_group_matches_convention(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'firewall',
        )
        self.assertEqual(
            target.log_group,
            '/aws/amplifygen3/sample-app/preview/waf',
        )

    def test_firewall_target_has_no_stream(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'firewall',
        )
        self.assertIsNone(target.log_stream)

    def test_firewall_log_group_is_env_scoped(self):
        preview = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-1',
            'firewall',
        )
        production = self.resolver.resolve(
            'sample-app',
            'production',
            'dep-2',
            'firewall',
        )
        self.assertNotEqual(preview.log_group, production.log_group)

    # Golden value: the convention must match the service's own
    # firewall log-group pattern (^/aws/amplifygen3/.+/.+/waf$).
    def test_golden_value_firewall(self):
        target = self.resolver.resolve(
            'amplify-demo',
            'production',
            'd-xyz789',
            'firewall',
        )
        self.assertEqual(
            target.log_group,
            '/aws/amplifygen3/amplify-demo/production/waf',
        )

    def test_firewall_log_group_matches_the_service_pattern(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-1',
            'firewall',
        )
        self.assertRegex(target.log_group, r'^/aws/amplifygen3/.+/.+/waf$')

    # Golden value: the name of the log group the service creates.
    def test_golden_value_database(self):
        target = self.resolver.resolve(
            'amplify-demo',
            'production',
            'd-xyz789',
            'database',
        )
        self.assertEqual(
            target.log_group,
            '/aws/amplifygen3/amplify-demo/production/database-logs',
        )

    def test_database_target_has_no_stream(self):
        target = self.resolver.resolve(
            'sample-app',
            'preview',
            'dep-123',
            'database',
        )
        self.assertIsNone(target.log_stream)


if __name__ == '__main__':
    unittest.main()


class TestBranchStreamPrefix(unittest.TestCase):
    """A backend branch's database lines sit in the environment's stream,
    which holds every branch's."""

    def setUp(self):
        self.resolver = LogGroupResolver()

    def test_golden_value_database(self):
        # The service names the stream amplifygen3_database_logs/app/, then
        # the environment's ARN resource part, then /CWL.
        target = self.resolver.resolve(
            'my-app',
            'preview',
            'dep-1',
            'database',
            branch_id='br-0a1b2c3d',
        )
        self.assertEqual(
            target.log_stream_prefix,
            'amplifygen3_database_logs/app/my-app/environment/preview/CWL',
        )
        self.assertIsNone(target.log_stream)

    def test_branch_is_named_by_database_name(self):
        self.assertEqual(BRANCH_RECORD_FIELD, 'database_name')

    def test_no_branch_reads_the_whole_group(self):
        target = self.resolver.resolve(
            'my-app', 'preview', 'dep-1', 'database'
        )
        self.assertIsNone(target.log_stream_prefix)

    def test_other_log_types_ignore_the_branch(self):
        for log_type in ('runtime', 'access', 'firewall', 'deployment'):
            with self.subTest(log_type=log_type):
                target = self.resolver.resolve(
                    'my-app',
                    'preview',
                    'dep-1',
                    log_type,
                    branch_id='br-1',
                )
                self.assertIsNone(target.log_stream_prefix)
