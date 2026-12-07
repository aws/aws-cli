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
"""Sampling reporting for ``logs get``.

The rate is read from the *environment*
(``GetEnvironment`` -> ``Web.AccessLogConfig.CloudWatchLogsConfig``
for access, ``WafLogConfigs[0].CloudWatchLogsConfig`` for firewall), so
these fixtures are wire-shaped GetEnvironment responses. The previous
version of this module fed deployment payloads carrying
``cloudwatch_sampling_rate``,
a key no response shape has, which is exactly how the hardcoded 5% claim
went unnoticed.
"""

import sys
import unittest
from io import StringIO
from unittest.mock import MagicMock

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.logs.logs import (
    check_sampling,
    current_cwl_sampling_rate,
    read_environment,
    waf_log_group,
)


def _access_env(rate=None, status=None):
    """A GetEnvironment response carrying an access-log CloudWatch config."""
    config = {}
    if rate is not None:
        config['SamplingRate'] = rate
    if status is not None:
        config['Status'] = status
    return {
        'AppName': 'my-app',
        'EnvironmentName': 'preview',
        'Web': {'AccessLogConfig': {'CloudWatchLogsConfig': config}},
    }


def _waf_env(rate=None, status=None, scope=None):
    """A GetEnvironment response carrying a WAF CloudWatch config."""
    config = {}
    if rate is not None:
        config['SamplingRate'] = rate
    if status is not None:
        config['Status'] = status
    if scope is not None:
        config['Scope'] = scope
    return {
        'AppName': 'my-app',
        'EnvironmentName': 'preview',
        'WafLogConfigs': [{'CloudWatchLogsConfig': config}],
    }


def _api(response=None, side_effect=None):
    api = MagicMock()
    if side_effect is not None:
        api.get_environment.side_effect = side_effect
    else:
        api.get_environment.return_value = response
    return api


def _capture(api, log_type, env='preview'):
    """Run check_sampling with stderr captured; return what it wrote."""
    captured = StringIO()
    old_stderr, sys.stderr = sys.stderr, captured
    try:
        check_sampling(api, 'my-app', env, log_type)
    finally:
        sys.stderr = old_stderr
    return captured.getvalue()


class TestUnsampledLogTypes(unittest.TestCase):
    """Runtime and deployment logs have no sampling concept."""

    def test_runtime_prints_nothing_and_makes_no_call(self):
        api = _api(_access_env(rate=0))
        self.assertEqual(_capture(api, 'runtime'), '')
        api.get_environment.assert_not_called()

    def test_deployment_prints_nothing_and_makes_no_call(self):
        api = _api(_access_env(rate=0))
        self.assertEqual(_capture(api, 'deployment'), '')
        api.get_environment.assert_not_called()


class TestAccessSampling(unittest.TestCase):
    def test_reports_the_configured_rate_not_a_default(self):
        # The whole point of the fix: a real 50 is reported as 50%.
        output = _capture(_api(_access_env(rate=50)), 'access')
        self.assertIn('Note', output)
        self.assertIn('50%', output)
        self.assertIn('results may not reflect all traffic', output)

    def test_never_invents_a_five_percent_rate(self):
        # The old code hardcoded DEFAULT_CW_SAMPLING_RATE when the key was
        # missing, so every access read claimed 5% whatever the truth was.
        # ``status='ENABLED'`` matters: it makes the delivery config
        # non-empty while still carrying no SamplingRate, so the rate
        # branch is actually reached rather than short-circuited by the
        # empty-config guard.
        for response in (
            _access_env(rate=100),
            _access_env(status='ENABLED'),
            _access_env(rate=''),
            _access_env(),
            {},
            None,
        ):
            output = _capture(_api(response), 'access')
            self.assertNotIn('5%', output)
            self.assertNotIn('sampled at', output)

    def test_configured_delivery_without_a_rate_says_nothing(self):
        # Delivery is on but no rate is set: unknown, so unclaimed.
        output = _capture(_api(_access_env(status='ENABLED')), 'access')
        self.assertEqual(output, '')

    def test_rate_zero_warns_and_names_historical_logs(self):
        output = _capture(
            _api(_access_env(rate=0)), 'access', env='production'
        )
        self.assertIn('Warning', output)
        self.assertIn('0%', output)
        self.assertIn('production', output)
        self.assertIn('not being delivered', output)
        self.assertIn('historical logs', output)

    def test_disabled_status_warns_even_with_a_nonzero_rate(self):
        # A 100% rate on a DISABLED delivery still delivers nothing.
        output = _capture(
            _api(_access_env(rate=100, status='DISABLED')),
            'access',
        )
        self.assertIn('Warning', output)
        self.assertIn('disabled', output)
        self.assertIn('not being delivered', output)
        self.assertIn('historical logs', output)

    def test_enabled_status_with_full_rate_is_silent(self):
        output = _capture(
            _api(_access_env(rate=100, status='ENABLED')),
            'access',
        )
        self.assertEqual(output, '')

    def test_boundary_rates_are_noted(self):
        for rate in (1, 99):
            output = _capture(_api(_access_env(rate=rate)), 'access')
            self.assertIn(f'{rate}%', output)

    def test_full_rate_is_silent(self):
        self.assertEqual(_capture(_api(_access_env(rate=100)), 'access'), '')

    def test_unset_rate_says_nothing(self):
        # Nothing is known, so nothing is claimed.
        self.assertEqual(_capture(_api(_access_env()), 'access'), '')

    def test_empty_rate_says_nothing(self):
        self.assertEqual(_capture(_api(_access_env(rate='')), 'access'), '')

    def test_environment_with_no_web_config_says_nothing(self):
        self.assertEqual(_capture(_api({'AppName': 'a'}), 'access'), '')

    def test_partially_configured_environment_does_not_raise(self):
        # Every level of the response is optional.
        for response in (
            {'Web': None},
            {'Web': {'AccessLogConfig': None}},
            {'Web': {'AccessLogConfig': {'CloudWatchLogsConfig': None}}},
            {'Web': 'not-a-dict'},
            None,
            'not-a-dict',
        ):
            self.assertEqual(_capture(_api(response), 'access'), '')

    def test_issues_exactly_one_get_environment(self):
        api = _api(_access_env(rate=50))
        _capture(api, 'access')
        api.get_environment.assert_called_once_with('my-app', 'preview')

    def test_reads_the_environment_it_was_given(self):
        api = _api(_access_env(rate=50))
        _capture(api, 'access', env='production')
        api.get_environment.assert_called_once_with('my-app', 'production')


class TestSamplingReadFailuresAreSilent(unittest.TestCase):
    """A sampling note must never fail the logs fetch it precedes."""

    def test_service_error_is_swallowed(self):
        api = _api(side_effect=AmplifyError('throttled'))
        self.assertEqual(_capture(api, 'access'), '')

    def test_missing_environment_is_swallowed(self):
        api = _api(side_effect=AmplifyResourceNotFoundError('no env'))
        self.assertEqual(_capture(api, 'access'), '')

    def test_firewall_read_failure_is_swallowed(self):
        api = _api(side_effect=AmplifyError('throttled'))
        self.assertEqual(_capture(api, 'firewall'), '')


class TestWafSampling(unittest.TestCase):
    """Firewall logs mirror the access rules, plus a Scope note."""

    def test_reports_the_configured_rate(self):
        output = _capture(_api(_waf_env(rate=25)), 'firewall')
        self.assertIn('Note', output)
        self.assertIn('WAF', output)
        self.assertIn('25%', output)
        self.assertIn('results may not reflect all traffic', output)

    def test_rate_zero_warns(self):
        output = _capture(
            _api(_waf_env(rate=0)),
            'firewall',
            env='production',
        )
        self.assertIn('Warning', output)
        self.assertIn('0%', output)
        self.assertIn('production', output)
        self.assertIn('not being delivered', output)

    def test_disabled_status_warns(self):
        output = _capture(_api(_waf_env(status='DISABLED')), 'firewall')
        self.assertIn('Warning', output)
        self.assertIn('disabled', output)

    def test_blocked_only_scope_is_noted(self):
        output = _capture(
            _api(_waf_env(rate=100, scope='BLOCKED_ONLY')),
            'firewall',
        )
        self.assertIn('blocked requests only', output)
        self.assertIn('allowed requests are not logged', output)

    def test_blocked_only_is_noted_independently_of_the_rate(self):
        # Scope and rate are separate facts: a fully sampled BLOCKED_ONLY
        # config still omits every allowed request.
        output = _capture(
            _api(_waf_env(rate=50, scope='BLOCKED_ONLY')),
            'firewall',
        )
        self.assertIn('blocked requests only', output)
        self.assertIn('50%', output)

    def test_all_requests_scope_prints_no_scope_note(self):
        output = _capture(
            _api(_waf_env(rate=100, scope='ALL_REQUESTS')),
            'firewall',
        )
        self.assertEqual(output, '')

    def test_full_rate_is_silent(self):
        self.assertEqual(_capture(_api(_waf_env(rate=100)), 'firewall'), '')

    def test_unconfigured_waf_says_nothing(self):
        self.assertEqual(_capture(_api({'AppName': 'a'}), 'firewall'), '')

    def test_returns_none(self):
        api = _api(_waf_env(rate=0))
        self.assertIsNone(check_sampling(api, 'my-app', 'preview', 'firewall'))

    def test_reads_waf_log_configs_not_the_deprecated_field(self):
        response = {
            'WafLogConfig': {
                'CloudWatchLogsConfig': {
                    'SamplingRate': 25,
                }
            }
        }
        self.assertEqual(_capture(_api(response), 'firewall'), '')


class TestSamplingWithAPrefetchedBody(unittest.TestCase):
    """``logs get`` passes the GetEnvironment body it already read."""

    def _capture_body(self, api, body, log_type):
        captured = StringIO()
        old_stderr, sys.stderr = sys.stderr, captured
        try:
            check_sampling(api, 'my-app', 'preview', log_type, body=body)
        finally:
            sys.stderr = old_stderr
        return captured.getvalue()

    def test_uses_the_body_without_reading_again(self):
        api = _api(_access_env(rate=100))
        output = self._capture_body(api, _waf_env(rate=25), 'firewall')
        self.assertIn('25%', output)
        api.get_environment.assert_not_called()

    def test_empty_body_from_a_failed_read_says_nothing(self):
        api = _api(_waf_env(rate=0))
        self.assertEqual(self._capture_body(api, {}, 'firewall'), '')
        api.get_environment.assert_not_called()


class TestReadEnvironment(unittest.TestCase):
    def test_returns_the_body(self):
        self.assertEqual(
            read_environment(_api(_waf_env(rate=5)), 'my-app', 'preview'),
            _waf_env(rate=5),
        )

    def test_read_failure_returns_empty(self):
        api = _api(side_effect=AmplifyError('throttled'))
        self.assertEqual(read_environment(api, 'my-app', 'preview'), {})


_WAF_ARN = (
    'arn:aws:logs:us-east-1:123456789012:log-group:'
    '/aws/amplifygen3/my-app/preview/waf'
)


class TestWafLogGroup(unittest.TestCase):
    """The firewall log group and its region come from LogGroupArn."""

    def test_firewall_arn_gives_name_and_region(self):
        body = {
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'LogGroupArn': _WAF_ARN,
                    }
                }
            ]
        }
        self.assertEqual(
            waf_log_group(body),
            ('/aws/amplifygen3/my-app/preview/waf', 'us-east-1'),
        )

    def test_disabled_delivery_is_not_used_even_with_an_arn(self):
        # A DISABLED config still returns its ARN; only ENABLED counts.
        body = {
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'DISABLED',
                        'SamplingRate': 0,
                        'LogGroupArn': _WAF_ARN,
                    }
                }
            ]
        }
        self.assertIsNone(waf_log_group(body))

    def test_real_response_skips_disabled_firewall_delivery(self):
        # GetEnvironment shape: firewall delivery off but still carrying
        # its ARN.
        waf_arn = _WAF_ARN.replace('us-east-1', 'us-east-2')
        body = {
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'LogGroupArn': waf_arn,
                        'LogGroupName': '/aws/amplifygen3/my-app/preview/waf',
                        'SamplingRate': 0,
                        'Scope': 'ALL_REQUESTS',
                        'Status': 'DISABLED',
                    },
                    'S3Config': {
                        'BucketArn': 'arn:aws:s3:::my-bucket',
                        'SamplingRate': 0,
                        'Scope': 'ALL_REQUESTS',
                        'Status': 'DISABLED',
                    },
                }
            ],
        }
        self.assertIsNone(waf_log_group(body))

    def test_arn_without_a_status_is_not_used(self):
        body = {
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'LogGroupArn': _WAF_ARN,
                    }
                }
            ]
        }
        self.assertIsNone(waf_log_group(body))

    def test_trailing_wildcard_is_dropped(self):
        body = {
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'LogGroupArn': _WAF_ARN + ':*',
                    }
                }
            ]
        }
        self.assertEqual(
            waf_log_group(body)[0],
            '/aws/amplifygen3/my-app/preview/waf',
        )

    def test_no_usable_arn_returns_none(self):
        for body in (
            {},
            {'WafLogConfigs': []},
            {
                'WafLogConfigs': [
                    {'CloudWatchLogsConfig': {'Status': 'ENABLED'}},
                ]
            },
            {
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'LogGroupArn': 'arn:aws:s3:::not-a-log-group',
                        }
                    }
                ]
            },
        ):
            self.assertIsNone(waf_log_group(body))

    def test_deprecated_waf_log_config_is_not_read(self):
        body = {
            'WafLogConfig': {
                'CloudWatchLogsConfig': {
                    'Status': 'ENABLED',
                    'LogGroupArn': _WAF_ARN,
                }
            }
        }
        self.assertIsNone(waf_log_group(body))


class TestCurrentCwlSamplingRate(unittest.TestCase):
    """The shared reader ``logs edit`` uses to show the current rate."""

    def test_returns_the_configured_rate(self):
        api = _api(_access_env(rate=42))
        self.assertEqual(
            current_cwl_sampling_rate(api, 'my-app', 'preview'),
            42,
        )

    def test_returns_none_when_unset(self):
        api = _api(_access_env())
        self.assertIsNone(current_cwl_sampling_rate(api, 'my-app', 'preview'))

    def test_returns_none_on_a_partial_response(self):
        for response in (None, {}, {'Web': None}, 'not-a-dict'):
            api = _api(response)
            self.assertIsNone(
                current_cwl_sampling_rate(api, 'my-app', 'preview')
            )

    def test_zero_is_returned_not_treated_as_unset(self):
        api = _api(_access_env(rate=0))
        self.assertEqual(
            current_cwl_sampling_rate(api, 'my-app', 'preview'),
            0,
        )


if __name__ == '__main__':
    unittest.main()
