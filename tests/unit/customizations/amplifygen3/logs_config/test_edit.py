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
import os
import sys
import unittest
from io import StringIO
from unittest.mock import ANY, MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AuthError,
    SelectionCancelled,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.logs_config.edit import (
    LogsConfigEditCommand,
)

# A bucket for the tests that turn S3 delivery on, as typed and as sent.
# Every S3 delivery left on now sends a bucket (see logs.s3_buckets).
_BUCKET = 'my-log-bucket'
_BUCKET_ARN = 'arn:aws:s3:::my-log-bucket'
_STORED_ARN = 'arn:aws:s3:::stored-log-bucket'


def _parsed_args(**overrides):
    args = MagicMock()
    args.env = overrides.get('env', 'preview')
    args.access_log_cwl_sampling_rate = overrides.get(
        'access_log_cwl_sampling_rate', None
    )
    args.access_log_s3_sampling_rate = overrides.get(
        'access_log_s3_sampling_rate', None
    )
    args.firewall_log_cwl_sampling_rate = overrides.get(
        'firewall_log_cwl_sampling_rate', None
    )
    args.firewall_log_s3_sampling_rate = overrides.get(
        'firewall_log_s3_sampling_rate', None
    )
    args.firewall_log_scope = overrides.get('firewall_log_scope', None)
    args.database_log_cwl_sampling_rate = overrides.get(
        'database_log_cwl_sampling_rate', None
    )
    args.database_log_s3_sampling_rate = overrides.get(
        'database_log_s3_sampling_rate', None
    )
    args.access_log_s3_bucket = overrides.get('access_log_s3_bucket', None)
    args.firewall_log_s3_bucket = overrides.get('firewall_log_s3_bucket', None)
    args.database_log_s3_bucket = overrides.get('database_log_s3_bucket', None)
    args.managed_bucket = overrides.get('managed_bucket', False)
    args.app = overrides.get('app', None)
    args.config = overrides.get('config', None)
    return args


def _parsed_globals(**overrides):
    g = MagicMock()
    g.region = overrides.get('region', 'us-east-1')
    g.endpoint_url = overrides.get('endpoint_url', None)
    # Real parsed_globals always carry these; a bare MagicMock would make
    # `output` and `query` truthy Mocks and select structured output.
    g.output = overrides.get('output', None)
    g.query = None
    g.color = 'off'
    return g


_PATCHES = {
    'validate_creds': (
        'awscli.customizations.amplifygen3.logs_config.edit.validate_aws_credentials'
    ),
    'api_class': 'awscli.customizations.amplifygen3.logs_config.edit.AmplifyApiClient',
    'resolve_app': (
        'awscli.customizations.amplifygen3.logs_config.edit._resolve_app_or_exit'
    ),
    'render_summary': (
        'awscli.customizations.amplifygen3.logs_config.edit.render_settings_summary'
    ),
}


class _Base(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        self.cmd = LogsConfigEditCommand(self.session)
        self.patchers = {}
        self.mocks = {}
        for name, target in _PATCHES.items():
            p = patch(target)
            self.patchers[name] = p
            self.mocks[name] = p.start()

        self.mocks['resolve_app'].return_value = 'my-app'
        self.mocks['render_summary'].return_value = 'Updated.\n'

        self.mock_api = MagicMock()
        self.mocks['api_class'].return_value = self.mock_api
        # By default the environment has no existing access-log config,
        # so the CloudWatch default (5%) is injected when the flag is
        # absent.
        self.mock_api.get_environment.return_value = {}

        self.old_stdout = sys.stdout
        self.old_stderr = sys.stderr
        self.captured_stdout = StringIO()
        self.captured_stderr = StringIO()
        sys.stdout = self.captured_stdout
        sys.stderr = self.captured_stderr

    def tearDown(self):
        sys.stdout = self.old_stdout
        sys.stderr = self.old_stderr
        for p in self.patchers.values():
            p.stop()


class TestHappyPath(_Base):
    def test_cwl_rate_only_returns_rc_0(self):
        rc = self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='50'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_s3_rate_only_returns_rc_0(self):
        rc = self.cmd._run_main(
            _parsed_args(
                access_log_s3_sampling_rate='100', access_log_s3_bucket=_BUCKET
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_both_rates_returns_rc_0(self):
        rc = self.cmd._run_main(
            _parsed_args(
                access_log_cwl_sampling_rate='25',
                access_log_s3_sampling_rate='75',
                access_log_s3_bucket=_BUCKET,
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_update_environment_called_with_cwl_rate(self):
        self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='50'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            access_log_cwl_sampling_rate=50,
        )

    def test_update_environment_called_with_s3_rate(self):
        # CWL flag absent + env has no existing CWL value → default 5
        # is injected alongside the supplied S3 rate.
        self.cmd._run_main(
            _parsed_args(access_log_s3_sampling_rate='0'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            access_log_s3_sampling_rate=0,
            access_log_cwl_sampling_rate=5,
        )

    def test_update_environment_called_with_both_rates(self):
        self.cmd._run_main(
            _parsed_args(
                access_log_cwl_sampling_rate='10',
                access_log_s3_sampling_rate='90',
                access_log_s3_bucket=_BUCKET,
            ),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            access_log_cwl_sampling_rate=10,
            access_log_s3_sampling_rate=90,
            access_log_s3_bucket_arn=_BUCKET_ARN,
        )

    def test_custom_env_passed_through(self):
        self.cmd._run_main(
            _parsed_args(
                env='production',
                access_log_cwl_sampling_rate='100',
            ),
            _parsed_globals(),
        )
        call_args = self.mock_api.update_environment.call_args
        self.assertEqual(call_args[0][1], 'production')

    def test_success_summary_written_to_stdout(self):
        self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='50'),
            _parsed_globals(),
        )
        self.assertIn('Updated', self.captured_stdout.getvalue())

    def test_validate_credentials_called(self):
        self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='50'),
            _parsed_globals(),
        )
        self.mocks['validate_creds'].assert_called_once()


class TestValidation(_Base):
    def test_no_flags_in_ci_returns_rc_2(self):
        # Outside CI, a no-flag invocation opens the interactive picker
        # instead (see TestInteractiveFlow) -- only CI mode has no way
        # to prompt and therefore rejects outright.
        with patch.dict(os.environ, {'CI': 'true'}):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            "'aws amplifygen3 logs-config edit' requires",
            self.captured_stderr.getvalue(),
        )
        self.assertIn(
            '--firewall-log-cwl-sampling-rate',
            self.captured_stderr.getvalue(),
        )

    def test_no_flags_in_ci_does_not_call_api(self):
        with patch.dict(os.environ, {'CI': 'true'}):
            self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.mock_api.update_environment.assert_not_called()

    def test_invalid_rate_string_returns_rc_2(self):
        rc = self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='abc'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_rate_above_100_returns_rc_2(self):
        rc = self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='101'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_rate_below_0_returns_rc_2(self):
        rc = self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='-1'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_rate_0_is_valid(self):
        rc = self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='0'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_rate_100_is_valid(self):
        rc = self.cmd._run_main(
            _parsed_args(
                access_log_s3_sampling_rate='100', access_log_s3_bucket=_BUCKET
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)


class TestErrorPaths(_Base):
    def test_auth_error_returns_rc_1(self):
        self.mocks['validate_creds'].side_effect = AuthError('bad creds')
        rc = self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='50'),
            _parsed_globals(),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('bad creds', self.captured_stderr.getvalue())

    def test_amplify_error_from_api_returns_rc_1(self):
        self.mock_api.update_environment.side_effect = AmplifyError('api fail')
        rc = self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='50'),
            _parsed_globals(),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('api fail', self.captured_stderr.getvalue())

    def test_keyboard_interrupt_returns_rc_130(self):
        self.mocks['validate_creds'].side_effect = KeyboardInterrupt
        rc = self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='50'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 130)
        self.assertIn('Cancelled', self.captured_stderr.getvalue())


class TestCwlDefaultInjection(_Base):
    def test_cwl_absent_no_existing_value_injects_default_five(self):
        # Flag absent + env has no CWL value → inject 5.
        self.mock_api.get_environment.return_value = {}
        self.cmd._run_main(
            _parsed_args(
                access_log_s3_sampling_rate='30', access_log_s3_bucket=_BUCKET
            ),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            access_log_s3_sampling_rate=30,
            access_log_s3_bucket_arn=_BUCKET_ARN,
            access_log_cwl_sampling_rate=5,
        )

    def test_cwl_provided_does_not_inject_default(self):
        # A provided value is honored; default never applied and
        # the environment is not read.
        self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='40'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            access_log_cwl_sampling_rate=40,
        )
        self.mock_api.get_environment.assert_not_called()

    def test_cwl_provided_zero_is_not_overridden(self):
        # 0 is a valid provided value, not "absent".
        self.cmd._run_main(
            _parsed_args(access_log_cwl_sampling_rate='0'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            access_log_cwl_sampling_rate=0,
        )

    def test_cwl_absent_existing_value_preserved(self):
        # Env already has a CWL value → omit so it is unchanged.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 25}
                }
            },
        }
        self.cmd._run_main(
            _parsed_args(
                access_log_s3_sampling_rate='30', access_log_s3_bucket=_BUCKET
            ),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            access_log_s3_sampling_rate=30,
            access_log_s3_bucket_arn=_BUCKET_ARN,
        )

    def test_cwl_absent_existing_zero_value_preserved(self):
        # An existing rate of 0 is a real value → not defaulted.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 0}
                }
            },
        }
        self.cmd._run_main(
            _parsed_args(
                access_log_s3_sampling_rate='30', access_log_s3_bucket=_BUCKET
            ),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            access_log_s3_sampling_rate=30,
            access_log_s3_bucket_arn=_BUCKET_ARN,
        )


class TestFirewallLogSampling(_Base):
    """Firewall (WAF) log sampling-rate flags: forwarding, bounds, and
    independence from the access-log default-injection logic.
    """

    def test_firewall_cwl_rate_only_returns_rc_0(self):
        rc = self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='50'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_firewall_s3_rate_only_returns_rc_0(self):
        rc = self.cmd._run_main(
            _parsed_args(
                firewall_log_s3_sampling_rate='100',
                firewall_log_s3_bucket=_BUCKET,
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_update_environment_called_with_firewall_cwl_rate(self):
        # No default is injected for the access-log CWL rate here: the
        # environment already has an existing access-log CWL value, so
        # the read short-circuits without adding a key.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='40'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=40,
        )

    def test_update_environment_called_with_firewall_s3_rate(self):
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_s3_sampling_rate='0'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_s3_sampling_rate=0,
        )

    def test_update_environment_called_with_both_firewall_rates(self):
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
        }
        self.cmd._run_main(
            _parsed_args(
                firewall_log_cwl_sampling_rate='10',
                firewall_log_s3_sampling_rate='90',
                firewall_log_s3_bucket=_BUCKET,
            ),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=10,
            firewall_log_s3_sampling_rate=90,
            firewall_log_s3_bucket_arn=_BUCKET_ARN,
        )

    def test_firewall_rate_independent_of_access_log_default_injection(self):
        # Env has no existing access-log CWL value → supplying only a
        # firewall flag still injects the access-log default (it
        # applies regardless of which other sampling flags were given).
        self.mock_api.get_environment.return_value = {}
        self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='20'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=20,
            access_log_cwl_sampling_rate=5,
        )

    def test_firewall_and_access_log_rates_combined(self):
        self.cmd._run_main(
            _parsed_args(
                access_log_cwl_sampling_rate='60',
                firewall_log_cwl_sampling_rate='70',
                firewall_log_s3_sampling_rate='80',
                firewall_log_s3_bucket=_BUCKET,
            ),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            access_log_cwl_sampling_rate=60,
            firewall_log_cwl_sampling_rate=70,
            firewall_log_s3_sampling_rate=80,
            firewall_log_s3_bucket_arn=_BUCKET_ARN,
        )

    def test_firewall_rate_above_100_returns_rc_2(self):
        rc = self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='101'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_firewall_rate_below_0_returns_rc_2(self):
        rc = self.cmd._run_main(
            _parsed_args(firewall_log_s3_sampling_rate='-1'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_firewall_rate_invalid_string_returns_rc_2(self):
        rc = self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='abc'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_firewall_rate_0_is_valid(self):
        rc = self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='0'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_firewall_rate_100_is_valid(self):
        rc = self.cmd._run_main(
            _parsed_args(
                firewall_log_s3_sampling_rate='100',
                firewall_log_s3_bucket=_BUCKET,
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)


class TestFirewallLogScope(_Base):
    """``--firewall-log-scope``: translation, pairing with a rate flag in
    the same call, carrying an existing rate forward when given alone,
    and the "nothing to attach to" failure.
    """

    def test_scope_with_cwl_rate_returns_rc_0(self):
        rc = self.cmd._run_main(
            _parsed_args(
                firewall_log_cwl_sampling_rate='40',
                firewall_log_scope='blocked-only',
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)

    def test_scope_translated_to_wire_enum_on_cwl_destination(self):
        # Pre-seed an access-log CWL rate so the unrelated default
        # injection does not add a third kwarg to the expected call.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
        }
        self.cmd._run_main(
            _parsed_args(
                firewall_log_cwl_sampling_rate='40',
                firewall_log_scope='blocked-only',
            ),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=40,
            firewall_log_scope='BLOCKED_ONLY',
        )

    def test_scope_translated_to_wire_enum_all_requests(self):
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
        }
        self.cmd._run_main(
            _parsed_args(
                firewall_log_s3_sampling_rate='60',
                firewall_log_s3_bucket=_BUCKET,
                firewall_log_scope='all-requests',
            ),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_s3_sampling_rate=60,
            firewall_log_s3_bucket_arn=_BUCKET_ARN,
            firewall_log_scope='ALL_REQUESTS',
        )

    def test_summary_shows_friendly_scope_word_not_wire_enum(self):
        # render_settings_summary must receive the friendly word
        # ('blocked-only'), never the wire enum ('BLOCKED_ONLY'), so a
        # user reading the summary sees the same spelling they typed.
        # The key itself is the raw ``firewall_log_scope`` -- hyphenation
        # for display is env/utils.py's render_settings_summary's own
        # job now that its shared display-key map has an entry for it.
        self.mocks['render_summary'].reset_mock()
        self.cmd._run_main(
            _parsed_args(
                firewall_log_cwl_sampling_rate='40',
                firewall_log_scope='blocked-only',
            ),
            _parsed_globals(),
        )
        call_args = self.mocks['render_summary'].call_args
        summary_changes = call_args[0][2]
        self.assertEqual(
            summary_changes['firewall_log_scope'],
            'blocked-only',
        )

    def test_scope_alone_carries_forward_existing_cwl_rate(self):
        # No firewall rate flag supplied: the environment's existing WAF
        # CloudWatch rate is read and sent alongside the new Scope so
        # Status/SamplingRate are not silently dropped.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 30,
                    }
                },
            ],
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_scope='blocked-only'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=30,
            firewall_log_scope='BLOCKED_ONLY',
        )
        # The carried-forward rate is sent on the wire (above) but must
        # not be reported in the summary as something the user changed.
        summary_changes = self.mocks['render_summary'].call_args[0][2]
        self.assertNotIn('firewall_log_cwl_sampling_rate', summary_changes)
        self.assertNotIn('firewall-log-cwl-sampling-rate', summary_changes)

    def test_scope_alone_carries_forward_existing_s3_rate(self):
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
            'WafLogConfigs': [
                {
                    'S3Config': {
                        'Status': 'ENABLED',
                        'SamplingRate': 45,
                        'BucketArn': _STORED_ARN,
                    }
                },
            ],
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_scope='all-requests'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_s3_sampling_rate=45,
            firewall_log_s3_bucket_arn=_STORED_ARN,
            firewall_log_scope='ALL_REQUESTS',
        )
        summary_changes = self.mocks['render_summary'].call_args[0][2]
        self.assertNotIn('firewall_log_s3_sampling_rate', summary_changes)
        self.assertNotIn('firewall-log-s3-sampling-rate', summary_changes)

    def test_scope_alone_carries_forward_both_existing_rates(self):
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 30,
                    },
                    'S3Config': {
                        'Status': 'ENABLED',
                        'SamplingRate': 45,
                        'BucketArn': _STORED_ARN,
                    },
                }
            ],
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_scope='blocked-only'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=30,
            firewall_log_s3_sampling_rate=45,
            firewall_log_s3_bucket_arn=_STORED_ARN,
            firewall_log_scope='BLOCKED_ONLY',
        )
        summary_changes = self.mocks['render_summary'].call_args[0][2]
        self.assertNotIn('firewall_log_cwl_sampling_rate', summary_changes)
        self.assertNotIn('firewall_log_s3_sampling_rate', summary_changes)
        # The user's actual change -- the scope -- IS reported.
        self.assertEqual(
            summary_changes['firewall_log_scope'],
            'blocked-only',
        )

    def test_scope_alone_with_no_existing_waf_config_raises(self):
        # Nothing for Scope to attach to: environment has no WAF log
        # config on either destination.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
        }
        rc = self.cmd._run_main(
            _parsed_args(firewall_log_scope='blocked-only'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'no firewall log destination to apply to',
            self.captured_stderr.getvalue(),
        )
        self.mock_api.update_environment.assert_not_called()

    def test_scope_with_both_rates_supplied_reads_environment_at_most_once(
        self,
    ):
        # Both firewall rate flags already supplied: step 6b's WAF-rate
        # carry-forward has nothing to do and must not add a second
        # GetEnvironment call on top of step 6a's unrelated access-log
        # default-injection check.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
        }
        self.cmd._run_main(
            _parsed_args(
                firewall_log_cwl_sampling_rate='10',
                firewall_log_s3_sampling_rate='20',
                firewall_log_s3_bucket=_BUCKET,
                firewall_log_scope='all-requests',
            ),
            _parsed_globals(),
        )
        self.assertEqual(self.mock_api.get_environment.call_count, 1)
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=10,
            firewall_log_s3_sampling_rate=20,
            firewall_log_s3_bucket_arn=_BUCKET_ARN,
            firewall_log_scope='ALL_REQUESTS',
        )

    def test_scope_alone_summary_does_not_render_carried_forward_rate(self):
        # End-to-end check with the real render_settings_summary (not
        # mocked): the carried-forward CloudWatch rate must not appear
        # in the printed summary text, even though it was sent on the
        # wire, since the user never asked to change it.
        self.patchers['render_summary'].stop()
        try:
            self.mock_api.get_environment.return_value = {
                'Web': {
                    'AccessLogConfig': {
                        'CloudWatchLogsConfig': {'SamplingRate': 5}
                    }
                },
                'WafLogConfigs': [
                    {
                        'CloudWatchLogsConfig': {
                            'Status': 'ENABLED',
                            'SamplingRate': 30,
                        }
                    },
                ],
            }
            self.cmd._run_main(
                _parsed_args(firewall_log_scope='blocked-only'),
                _parsed_globals(),
            )
            output = self.captured_stdout.getvalue()
            self.assertIn('firewall-log-scope', output)
            self.assertIn('blocked-only', output)
            self.assertNotIn('firewall-log-cwl-sampling-rate', output)
            self.assertNotIn('30', output)
        finally:
            self.patchers['render_summary'].start()

    def test_rate_alone_keeps_stored_blocked_only_scope(self):
        # A WAF destination sent without Scope is reset to ALL_REQUESTS by
        # the service, so a rate-only edit must send the stored scope back.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 10,
                        'Scope': 'BLOCKED_ONLY',
                    }
                }
            ],
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='35'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=35,
            firewall_log_scope='BLOCKED_ONLY',
        )
        # Kept, not changed: the summary does not report it.
        summary_changes = self.mocks['render_summary'].call_args[0][2]
        self.assertNotIn('firewall_log_scope', summary_changes)

    def test_rate_alone_keeps_stored_scope_from_s3_destination(self):
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
            'WafLogConfigs': [
                {
                    'S3Config': {
                        'Status': 'ENABLED',
                        'SamplingRate': 50,
                        'Scope': 'BLOCKED_ONLY',
                        'BucketArn': _STORED_ARN,
                    }
                }
            ],
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_s3_sampling_rate='20'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_s3_sampling_rate=20,
            firewall_log_s3_bucket_arn=_STORED_ARN,
            firewall_log_scope='BLOCKED_ONLY',
        )

    def test_rate_alone_with_no_stored_scope_sends_none(self):
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 10,
                    }
                }
            ],
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='35'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=35,
        )

    def test_rate_alone_reads_environment_once(self):
        # The stored scope and the access-log default share one read.
        self.mock_api.get_environment.return_value = {
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 10,
                        'Scope': 'BLOCKED_ONLY',
                    }
                }
            ],
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='35'),
            _parsed_globals(),
        )
        self.assertEqual(self.mock_api.get_environment.call_count, 1)

    def test_scope_does_not_affect_access_log_default_injection(self):
        # --firewall-log-scope alone still triggers the unrelated
        # access-log CWL default-injection check (env has no access-log
        # CWL value), same as any other firewall-only edit.
        self.mock_api.get_environment.return_value = {
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 30,
                    }
                },
            ],
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_scope='blocked-only'),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=30,
            firewall_log_scope='BLOCKED_ONLY',
            access_log_cwl_sampling_rate=5,
        )

    def test_scope_alone_reads_environment_exactly_once(self):
        # The main case this guards: --firewall-log-scope given alone
        # triggers BOTH the access-log CWL default-injection check (step
        # 6a) AND the WAF-rate carry-forward for two destinations (step
        # 6b) -- naive per-reader fetching would cost up to three
        # GetEnvironment calls here. All three reads must share one.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 30,
                    },
                    'S3Config': {
                        'Status': 'ENABLED',
                        'SamplingRate': 45,
                        'BucketArn': _STORED_ARN,
                    },
                }
            ],
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_scope='blocked-only'),
            _parsed_globals(),
        )
        self.assertEqual(self.mock_api.get_environment.call_count, 1)
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=30,
            firewall_log_s3_sampling_rate=45,
            firewall_log_s3_bucket_arn=_STORED_ARN,
            firewall_log_scope='BLOCKED_ONLY',
        )

    def test_scope_alone_with_no_waf_config_reads_environment_exactly_once(
        self,
    ):
        # Same guard on the failure path: even though step 6b ends up
        # raising (no WAF config to attach Scope to), it must not have
        # issued its own separate reads to discover that.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_scope='blocked-only'),
            _parsed_globals(),
        )
        self.assertEqual(self.mock_api.get_environment.call_count, 1)

    def test_rate_flags_only_no_scope_reads_environment_at_most_once(self):
        # Sanity check on the laziness itself: with no
        # --firewall-log-scope at all, step 6b's condition never becomes
        # True. Step 6a's own read (for the unrelated access-log
        # default) still runs since --access-log-cwl-sampling-rate was
        # not supplied here -- one read total, not one from each step.
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
        }
        self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='40'),
            _parsed_globals(),
        )
        self.assertEqual(self.mock_api.get_environment.call_count, 1)


class TestDatabaseLogRates(_Base):
    """The database log rates work like the access and firewall ones: a
    rate above 0 turns that delivery on, 0 turns it off, and there is no
    separate status flag. A database rate never starts access-log
    delivery. Turning S3 delivery on sends a bucket (see
    ``TestS3Buckets``).
    """

    def test_cwl_rate_sends_only_the_database_rate(self):
        rc = self.cmd._run_main(
            _parsed_args(database_log_cwl_sampling_rate='25'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        # No access or firewall flag and no S3 delivery, so nothing to
        # read from the environment.
        self.mock_api.get_environment.assert_not_called()
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            database_log_cwl_sampling_rate=25,
        )

    def test_rate_zero_turns_delivery_off(self):
        for flag in (
            'database_log_cwl_sampling_rate',
            'database_log_s3_sampling_rate',
        ):
            with self.subTest(flag=flag):
                self.mock_api.reset_mock()
                rc = self.cmd._run_main(
                    _parsed_args(**{flag: '0'}),
                    _parsed_globals(),
                )
                self.assertEqual(rc, 0)
                # S3 delivery turned off needs no bucket, so no read.
                self.mock_api.get_environment.assert_not_called()
                self.mock_api.update_environment.assert_called_once_with(
                    'my-app',
                    'preview',
                    **{flag: 0},
                )

    def test_database_rate_with_firewall_flag_keeps_access_default(self):
        # The firewall flag still triggers the access-log default; the
        # database rate rides along unchanged.
        self.mock_api.get_environment.return_value = {}
        self.cmd._run_main(
            _parsed_args(
                firewall_log_cwl_sampling_rate='20',
                database_log_cwl_sampling_rate='50',
            ),
            _parsed_globals(),
        )
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=20,
            database_log_cwl_sampling_rate=50,
            access_log_cwl_sampling_rate=5,
        )

    def test_s3_rate_sends_rate_and_bucket(self):
        rc = self.cmd._run_main(
            _parsed_args(
                database_log_s3_sampling_rate='40',
                database_log_s3_bucket=_BUCKET,
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            database_log_s3_sampling_rate=40,
            database_log_s3_bucket_arn=_BUCKET_ARN,
        )

    def test_s3_rate_turns_disabled_delivery_back_on(self):
        # The stored status does not matter: a rate above 0 turns the
        # delivery on, to the bucket the environment kept.
        self.mock_api.get_environment.return_value = {
            'Backend': {
                'DatabaseLogConfig': {
                    'S3Config': {
                        'Status': 'DISABLED',
                        'BucketArn': _STORED_ARN,
                    },
                }
            },
        }
        rc = self.cmd._run_main(
            _parsed_args(database_log_s3_sampling_rate='10'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            database_log_s3_sampling_rate=10,
            database_log_s3_bucket_arn=_STORED_ARN,
        )

    def test_cwl_rate_needs_nothing_stored(self):
        # Without a status flag there is no stored status to carry
        # forward, so an environment with no database log config is
        # fine.
        self.mock_api.get_environment.return_value = {}
        rc = self.cmd._run_main(
            _parsed_args(database_log_cwl_sampling_rate='10'),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            database_log_cwl_sampling_rate=10,
        )

    def test_database_s3_rate_above_100_rejected(self):
        rc = self.cmd._run_main(
            _parsed_args(database_log_s3_sampling_rate='101'),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.mock_api.update_environment.assert_not_called()

    def test_summary_lists_database_settings(self):
        self.cmd._run_main(
            _parsed_args(
                database_log_s3_sampling_rate='40',
                database_log_s3_bucket=_BUCKET,
            ),
            _parsed_globals(),
        )
        self.mocks['render_summary'].assert_called_once_with(
            'preview',
            'my-app',
            {
                'database_log_s3_sampling_rate': 40,
                'database_log_s3_bucket': _BUCKET_ARN,
            },
        )

    def test_ci_message_names_the_rate_flags_only(self):
        with patch.dict(os.environ, {'CI': 'true'}):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        err = self.captured_stderr.getvalue()
        for flag in (
            '--database-log-cwl-sampling-rate',
            '--database-log-s3-sampling-rate',
        ):
            self.assertIn(flag, err)
        self.assertNotIn('-status', err)
        self.assertNotIn('backend-access', err)
        self.assertNotIn('--database-log-s3-bucket-arn', err)

    def test_arg_table_has_rate_flags_and_no_status_flags(self):
        arg_table = self.cmd._build_arg_table()
        for name in (
            'database-log-cwl-sampling-rate',
            'database-log-s3-sampling-rate',
        ):
            self.assertIn(name, arg_table)
            self.assertIn(
                '0 turns these logs off', arg_table[name].documentation
            )
        for name in (
            'database-log-cwl-status',
            'database-log-s3-status',
            'backend-access-log-cwl-status',
        ):
            self.assertNotIn(name, arg_table)
        # The bucket flag takes a name or an ARN, so it is not
        # spelled -arn.
        self.assertIn('database-log-s3-bucket', arg_table)
        self.assertNotIn('database-log-s3-bucket-arn', arg_table)


class TestInteractiveFlow(_Base):
    """A no-flag invocation outside CI opens the interactive picker,
    prompts per chosen field, and rejoins the flag-driven wire/summary
    path via ``_apply_and_summarize``.
    """

    def _select_patch(self, side_effect):
        return patch(
            'awscli.customizations.amplifygen3.logs_config.edit.select',
            side_effect=side_effect,
        )

    def test_no_flags_outside_ci_does_not_raise(self):
        # A non-empty GetEnvironment body: {} alone would read as "the
        # environment does not exist" (see _run_interactive's not-found
        # check), which is not what this test is exercising.
        self.mock_api.get_environment.return_value = {
            'EnvironmentName': 'preview',
        }

        def fake_select(prompt, items, multi=False, **kw):
            return set()

        with (
            patch.dict(os.environ, {'CI': ''}),
            self._select_patch(fake_select),
        ):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)
        self.assertIn('No changes.', self.captured_stdout.getvalue())
        self.mock_api.update_environment.assert_not_called()

    def test_cancelling_the_picker_makes_no_changes(self):
        # Cancelling (q/esc/ctrl+c) is the other way to select nothing;
        # select() raises SelectionCancelled on cancel, which must land on the
        # same "No changes." result as an empty selection rather than
        # propagating as an uncaught error.
        self.mock_api.get_environment.return_value = {
            'EnvironmentName': 'preview',
        }

        def fake_select(prompt, items, multi=False, **kw):
            raise SelectionCancelled('Selection cancelled.')

        with (
            patch.dict(os.environ, {'CI': ''}),
            self._select_patch(fake_select),
        ):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)
        self.assertEqual(self.captured_stderr.getvalue(), '')
        self.assertIn('No changes.', self.captured_stdout.getvalue())
        self.mock_api.update_environment.assert_not_called()

    def test_sampling_rate_field_prompted_and_forwarded(self):
        self.mock_api.get_environment.return_value = {
            'EnvironmentName': 'preview',
        }

        def fake_select(prompt, items, multi=False, **kw):
            # Only the multi-select field picker goes through `select`
            # for a sampling-rate field; its value comes from `input`.
            return {
                r
                for r in items
                if r.startswith('access-log-cwl-sampling-rate')
            }

        with (
            patch.dict(os.environ, {'CI': ''}),
            self._select_patch(fake_select),
            patch('builtins.input', return_value='42'),
        ):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            access_log_cwl_sampling_rate=42,
        )

    def test_firewall_log_scope_uses_choice_menu(self):
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5}
                }
            },
            'WafLogConfigs': [
                {
                    'CloudWatchLogsConfig': {
                        'Status': 'ENABLED',
                        'SamplingRate': 30,
                    }
                },
            ],
        }

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {r for r in items if r.startswith('firewall-log-scope')}
            return {'blocked-only'}

        with (
            patch.dict(os.environ, {'CI': ''}),
            self._select_patch(fake_select),
        ):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            firewall_log_cwl_sampling_rate=30,
            firewall_log_scope='BLOCKED_ONLY',
        )

    def test_database_rate_row_shows_disabled_as_zero(self):
        # The service stores no rate for a disabled destination; the row
        # shows 0, the value that turns it off, and a typed rate turns it
        # back on.
        self.mock_api.get_environment.return_value = {
            'Backend': {
                'DatabaseLogConfig': {
                    'CloudWatchLogsConfig': {'Status': 'DISABLED'},
                }
            },
        }
        seen_rows = []

        def fake_select(prompt, items, multi=False, **kw):
            seen_rows.extend(items)
            return {
                r
                for r in items
                if r.startswith('database-log-cwl-sampling-rate')
            }

        with (
            patch.dict(os.environ, {'CI': ''}),
            self._select_patch(fake_select),
            patch('builtins.input', return_value='30'),
        ):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)
        self.assertTrue(
            any(
                r.startswith('database-log-cwl-sampling-rate')
                and r.endswith(' 0')
                for r in seen_rows
            )
        )
        self.assertFalse(any('-status' in r for r in seen_rows))
        self.mock_api.update_environment.assert_called_once_with(
            'my-app',
            'preview',
            database_log_cwl_sampling_rate=30,
        )

    def test_invalid_typed_rate_returns_rc_2(self):
        self.mock_api.get_environment.return_value = {
            'EnvironmentName': 'preview',
        }

        def fake_select(prompt, items, multi=False, **kw):
            return {
                r for r in items if r.startswith('access-log-s3-sampling-rate')
            }

        with (
            patch.dict(os.environ, {'CI': ''}),
            self._select_patch(fake_select),
            patch('builtins.input', return_value='not-a-number'),
        ):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.mock_api.update_environment.assert_not_called()

    def test_ci_no_flag_errors_without_prompting(self):
        calls = []

        def fake_select(*a, **k):
            calls.append(a)
            return set()

        with (
            patch.dict(os.environ, {'CI': 'true'}),
            self._select_patch(fake_select),
        ):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(calls, [])
        self.mock_api.update_environment.assert_not_called()

    def test_no_environment_found_raises_not_found(self):
        self.mock_api.get_environment.return_value = None

        def fake_select(prompt, items, multi=False, **kw):
            return set()

        with (
            patch.dict(os.environ, {'CI': ''}),
            self._select_patch(fake_select),
        ):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertNotEqual(rc, 0)
        self.mock_api.update_environment.assert_not_called()


# Per log type: the flags that turn its S3 delivery on, its bucket flag
# (parsed_args attribute and option), and the update_environment kwarg
# its bucket is sent as. The three must behave the same way.
_S3_LOG_TYPES = (
    (
        'access',
        {'access_log_s3_sampling_rate': '10'},
        'access_log_s3_bucket',
        '--access-log-s3-bucket',
        'access_log_s3_bucket_arn',
    ),
    (
        'firewall',
        {'firewall_log_s3_sampling_rate': '10'},
        'firewall_log_s3_bucket',
        '--firewall-log-s3-bucket',
        'firewall_log_s3_bucket_arn',
    ),
    (
        'database',
        {'database_log_s3_sampling_rate': '10'},
        'database_log_s3_bucket',
        '--database-log-s3-bucket',
        'database_log_s3_bucket_arn',
    ),
)


def _managed_arn(key):
    return f'arn:aws:s3:::ag3-{key}-logs-app-111122223333-us-east-1-an'


class TestS3Buckets(_Base):
    """The S3 bucket flags and --managed-bucket, the same for the access,
    firewall and database logs (picked by ``logs.s3_buckets``)."""

    def setUp(self):
        super().setUp()
        patcher = patch(
            'awscli.customizations.amplifygen3.logs_config.edit.'
            'ManagedLogBuckets'
        )
        self.managed_cls = patcher.start()
        self.addCleanup(patcher.stop)
        self.managed = self.managed_cls.return_value
        self.managed.partition = 'aws'
        self.managed.side_effect = lambda lt: (_managed_arn(lt.key), True)
        self.managed.name.side_effect = lambda lt: _managed_arn(lt.key).split(
            ':::'
        )[1]
        self.managed.shared.return_value = False

    def _sent(self):
        return self.mock_api.update_environment.call_args.kwargs

    def _summary(self):
        return self.mocks['render_summary'].call_args[0][2]

    def test_a_bucket_name_is_sent_as_its_arn(self):
        for key, on, flag, _option, wire in _S3_LOG_TYPES:
            with self.subTest(log_type=key):
                self.mock_api.reset_mock()
                rc = self.cmd._run_main(
                    _parsed_args(**on, **{flag: _BUCKET}),
                    _parsed_globals(),
                )
                self.assertEqual(rc, 0)
                self.assertEqual(self._sent()[wire], _BUCKET_ARN)
                self.assertEqual(self._summary()[flag], _BUCKET_ARN)
                self.managed.assert_not_called()

    def test_a_bucket_arn_is_sent_as_given(self):
        rc = self.cmd._run_main(
            _parsed_args(
                firewall_log_s3_sampling_rate='10',
                firewall_log_s3_bucket='arn:aws:s3:::their.bucket',
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._sent()['firewall_log_s3_bucket_arn'],
            'arn:aws:s3:::their.bucket',
        )

    def test_s3_delivery_without_a_bucket_fails_before_any_write(self):
        for key, on, _flag, option, _wire in _S3_LOG_TYPES:
            with self.subTest(log_type=key):
                self.captured_stderr.truncate(0)
                rc = self.cmd._run_main(_parsed_args(**on), _parsed_globals())
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                err = self.captured_stderr.getvalue()
                self.assertIn('needs a bucket', err)
                self.assertIn(option, err)
                self.assertIn('--managed-bucket', err)
                self.mock_api.update_environment.assert_not_called()
                self.managed.assert_not_called()

    def test_the_stored_bucket_is_kept(self):
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 5},
                    'S3Config': {'BucketArn': _STORED_ARN},
                }
            },
            'WafLogConfigs': [{'S3Config': {'BucketArn': _STORED_ARN}}],
            'Backend': {
                'DatabaseLogConfig': {
                    'S3Config': {'BucketArn': _STORED_ARN},
                }
            },
        }
        for key, on, flag, _option, wire in _S3_LOG_TYPES:
            with self.subTest(log_type=key):
                rc = self.cmd._run_main(_parsed_args(**on), _parsed_globals())
                self.assertEqual(rc, 0)
                self.assertEqual(self._sent()[wire], _STORED_ARN)
                # Kept, not changed, so not in the summary.
                self.assertNotIn(flag, self._summary())

    def test_managed_bucket_for_every_log_type_delivered_to_s3(self):
        rc = self.cmd._run_main(
            _parsed_args(
                access_log_s3_sampling_rate='10',
                firewall_log_s3_sampling_rate='20',
                database_log_s3_sampling_rate='30',
                managed_bucket=True,
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.managed_cls.assert_called_once_with(
            self.session,
            ANY,
            'my-app',
            self.mock_api,
        )
        self.assertEqual(
            [c.args[0].key for c in self.managed.call_args_list],
            ['access', 'firewall', 'database'],
        )
        for key, _, flag, _, wire in _S3_LOG_TYPES:
            self.assertEqual(self._sent()[wire], _managed_arn(key))
            self.assertEqual(
                self._summary()[flag],
                f'{_managed_arn(key)} (new managed bucket)',
            )
        self.assertNotIn('managed_bucket', self._sent())
        self.assertNotIn('managed_bucket', self._summary())

    def test_a_named_bucket_wins_over_managed_bucket(self):
        rc = self.cmd._run_main(
            _parsed_args(
                firewall_log_s3_sampling_rate='20',
                firewall_log_s3_bucket=_BUCKET,
                database_log_s3_sampling_rate='30',
                managed_bucket=True,
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._sent()['firewall_log_s3_bucket_arn'],
            _BUCKET_ARN,
        )
        self.assertEqual(
            self._sent()['database_log_s3_bucket_arn'],
            _managed_arn('database'),
        )
        self.assertEqual(
            [c.args[0].key for c in self.managed.call_args_list],
            ['database'],
        )

    def test_managed_bucket_for_database_logs_does_not_start_access_logs(self):
        rc = self.cmd._run_main(
            _parsed_args(
                database_log_s3_sampling_rate='10',
                managed_bucket=True,
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('access_log_cwl_sampling_rate', self._sent())
        self.mock_api.get_environment.assert_not_called()

    def test_a_bucket_for_delivery_that_is_off_fails(self):
        for key, flag, off in (
            (
                'access',
                'access_log_s3_bucket',
                {'access_log_s3_sampling_rate': '0'},
            ),
            ('firewall', 'firewall_log_s3_bucket', {}),
            (
                'database',
                'database_log_s3_bucket',
                {'database_log_s3_sampling_rate': '0'},
            ),
        ):
            with self.subTest(log_type=key):
                rc = self.cmd._run_main(
                    _parsed_args(**off, **{flag: _BUCKET}),
                    _parsed_globals(),
                )
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.mock_api.update_environment.assert_not_called()

    def test_managed_bucket_with_no_s3_delivery_fails(self):
        rc = self.cmd._run_main(
            _parsed_args(
                access_log_cwl_sampling_rate='10',
                managed_bucket=True,
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--managed-bucket', self.captured_stderr.getvalue())
        self.mock_api.update_environment.assert_not_called()
        self.managed.assert_not_called()

    def test_an_invalid_bucket_fails_before_credentials(self):
        rc = self.cmd._run_main(
            _parsed_args(
                access_log_s3_sampling_rate='10',
                access_log_s3_bucket='Not_A_Bucket',
            ),
            _parsed_globals(),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            '--access-log-s3-bucket',
            self.captured_stderr.getvalue(),
        )
        self.mocks['validate_creds'].assert_not_called()

    def test_a_bucket_flag_alone_counts_as_a_flag_in_ci(self):
        # With only --managed-bucket, CI does not reject the call as
        # flagless; it fails because no S3 delivery is on.
        with patch.dict(os.environ, {'CI': 'true'}):
            rc = self.cmd._run_main(
                _parsed_args(managed_bucket=True),
                _parsed_globals(),
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        err = self.captured_stderr.getvalue()
        self.assertNotIn('requires at least one', err)
        self.assertIn('--managed-bucket has no log type', err)

    def test_arg_table_offers_the_bucket_flags(self):
        arg_table = self.cmd._build_arg_table()
        for name in (
            'access-log-s3-bucket',
            'firewall-log-s3-bucket',
            'database-log-s3-bucket',
            'managed-bucket',
        ):
            self.assertIn(name, arg_table)
        self.assertEqual(arg_table['managed-bucket']._action, 'store_true')

    def test_ci_message_names_the_bucket_flags(self):
        with patch.dict(os.environ, {'CI': 'true'}):
            self.cmd._run_main(_parsed_args(), _parsed_globals())
        err = self.captured_stderr.getvalue()
        for flag in (
            '--access-log-s3-bucket',
            '--firewall-log-s3-bucket',
            '--database-log-s3-bucket',
            '--managed-bucket',
        ):
            self.assertIn(flag, err)

    def test_interactive_s3_rate_asks_for_a_bucket(self):
        # Choosing an S3 rate opens the bucket menu; picking a managed
        # bucket there works as --managed-bucket does.
        self.mock_api.get_environment.return_value = {
            'EnvironmentName': 'preview',
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {
                        'SamplingRate': 5,
                    }
                }
            },
        }
        prompts = []

        def fake_select(prompt, items, multi=False, **kw):
            prompts.append(prompt)
            if multi:
                return {
                    r
                    for r in items
                    if r.startswith('firewall-log-s3-sampling-rate')
                }
            return {next(i for i in items if i.startswith('Create'))}

        with (
            patch.dict(os.environ, {'CI': ''}),
            patch(
                'awscli.customizations.amplifygen3.logs_config.edit.select',
                side_effect=fake_select,
            ),
            patch('builtins.input', return_value='25'),
        ):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)
        self.assertIn('S3 bucket for the firewall (AWS WAF) logs:', prompts)
        self.assertEqual(self._sent()['firewall_log_s3_sampling_rate'], 25)
        self.assertEqual(
            self._sent()['firewall_log_s3_bucket_arn'],
            _managed_arn('firewall'),
        )

    def test_interactive_keep_sends_the_stored_bucket(self):
        self.mock_api.get_environment.return_value = {
            'EnvironmentName': 'preview',
            'Backend': {
                'DatabaseLogConfig': {
                    'S3Config': {
                        'Status': 'DISABLED',
                        'BucketArn': _STORED_ARN,
                    }
                }
            },
        }

        def fake_select(prompt, items, multi=False, **kw):
            if multi:
                return {
                    r
                    for r in items
                    if r.startswith('database-log-s3-sampling-rate')
                }
            return {next(i for i in items if i.startswith('Keep'))}

        with (
            patch.dict(os.environ, {'CI': ''}),
            patch(
                'awscli.customizations.amplifygen3.logs_config.edit.select',
                side_effect=fake_select,
            ),
            patch('builtins.input', return_value='20'),
        ):
            rc = self.cmd._run_main(_parsed_args(), _parsed_globals())
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._sent()['database_log_s3_bucket_arn'],
            _STORED_ARN,
        )
        self.managed.assert_not_called()


if __name__ == '__main__':
    unittest.main()


class TestStructuredOutput(_Base):
    """``--output`` / ``--query`` print one document of the settings sent,
    keyed by option name, instead of the settings summary."""

    def setUp(self):
        super().setUp()
        # A real session resolves an unset ``output`` config to None.
        self.session.get_config_variable.return_value = None

    def test_json_document_lists_each_setting_sent(self):
        self.mock_api.get_environment.return_value = {
            'Web': {
                'AccessLogConfig': {
                    'CloudWatchLogsConfig': {'SamplingRate': 10},
                }
            },
        }
        rc = self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='100'),
            _parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(self.captured_stdout.getvalue()),
            {
                'AppName': 'my-app',
                'EnvironmentName': 'preview',
                'Changes': {'firewall-log-cwl-sampling-rate': 100},
            },
        )
        self.mocks['render_summary'].assert_not_called()

    def test_injected_access_log_default_is_listed(self):
        # The 5% CloudWatch default the text summary lists is in the
        # document too, so a script sees every setting that changed.
        rc = self.cmd._run_main(
            _parsed_args(firewall_log_cwl_sampling_rate='100'),
            _parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        changes = json.loads(self.captured_stdout.getvalue())['Changes']
        self.assertEqual(changes['access-log-cwl-sampling-rate'], 5)
