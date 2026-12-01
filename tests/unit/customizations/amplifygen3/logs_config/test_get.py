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
"""Unit tests for ``LogsConfigGetCommand`` (``aws amplifygen3 logs-config get``).

There is no dedicated log-configuration service API, so ``_get`` issues one
``GetEnvironment`` call and renders the sampling rates from
``Web.AccessLogConfig`` (access logs) and ``WafLogConfigs[0]``
(firewall logs). Coverage:

* Happy path with a full response — both access-log destinations and
  both firewall-log destinations render their rate and status.
* Sparse response — every optional field absent renders '-' placeholders
  without crashing.
* Structured (``--output json``) pass-through.
* Validation / app-resolution / auth failures short-circuit before
  any wire call.
* KeyboardInterrupt handling.
"""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AuthError,
    ConfigError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.logs_config.get import (
    LogsConfigGetCommand,
    _print_logs_config,
    _rate_display,
    _scope_display,
    _status_display,
)

FULL_ENV_RESPONSE = {
    'EnvironmentName': 'staging',
    'Web': {
        'AccessLogConfig': {
            'CloudWatchLogsConfig': {
                'Status': 'ENABLED',
                'SamplingRate': 25,
            },
            'S3Config': {
                'Status': 'ENABLED',
                'SamplingRate': 50,
            },
        },
    },
    'WafLogConfigs': [
        {
            'CloudWatchLogsConfig': {
                'Status': 'ENABLED',
                'SamplingRate': 10,
                'Scope': 'BLOCKED_ONLY',
            },
            'S3Config': {
                'Status': 'DISABLED',
                'SamplingRate': 0,
                'Scope': 'ALL_REQUESTS',
            },
        },
    ],
    'Backend': {
        'DatabaseLogConfig': {
            'CloudWatchLogsConfig': {
                'Status': 'ENABLED',
                'SamplingRate': 75,
                'LogGroupArn': (
                    'arn:aws:logs:us-east-1:123456789012:log-group:'
                    '/aws/amplifygen3/my-app/staging/database-logs'
                ),
            },
            'S3Config': {
                'Status': 'ENABLED',
                'SamplingRate': 60,
                'BucketArn': 'arn:aws:s3:::my-db-logs',
            },
        }
    },
    # Not a current setting; a response that carries it has it ignored.
    'BackendAccessLogConfig': {
        'CloudWatchLogsConfig': {'Status': 'DISABLED'},
    },
}

SPARSE_ENV_RESPONSE = {
    'EnvironmentName': 'preview',
}


def _make_session():
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    return session


def _make_command(session=None):
    return LogsConfigGetCommand(session or _make_session())


def _make_parsed_args(env='staging', app=None, config=None):
    args = MagicMock()
    args.env = env
    args.app = app
    args.config = config
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    pg.query = None
    pg.color = 'off'
    return pg


_DEFAULT = object()


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    get_result=_DEFAULT,
    get_side_effect=None,
    resolve_app_return='my-app',
    resolve_app_side_effect=None,
    creds_side_effect=None,
):
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.logs_config.get.AmplifyApiClient'
        ) as mock_api_cls,
        patch(
            'awscli.customizations.amplifygen3.logs_config.get.validate_aws_credentials'
        ) as mock_creds,
        patch(
            'awscli.customizations.amplifygen3.logs_config.get._resolve_app_or_exit'
        ) as mock_resolve,
    ):
        api = mock_api_cls.return_value

        if get_side_effect is not None:
            api.get_environment.side_effect = get_side_effect
        elif get_result is _DEFAULT:
            api.get_environment.return_value = dict(FULL_ENV_RESPONSE)
        else:
            api.get_environment.return_value = get_result

        if resolve_app_side_effect is not None:
            mock_resolve.side_effect = resolve_app_side_effect
        else:
            mock_resolve.return_value = resolve_app_return

        if creds_side_effect is not None:
            mock_creds.side_effect = creds_side_effect

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls, mock_creds


class TestHappyPathFullResponse(unittest.TestCase):
    def _run_full(self):
        cmd = _make_command()
        return _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            get_result=dict(FULL_ENV_RESPONSE),
            resolve_app_return='my-app',
        )

    def test_rc_0_on_success(self):
        rc, _, _, _, _ = self._run_full()
        self.assertEqual(rc, 0)

    def test_stderr_empty_on_success(self):
        _, _, stderr, _, _ = self._run_full()
        self.assertEqual(stderr, '')

    def test_env_and_app_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('staging', stdout)
        self.assertIn('my-app', stdout)

    def test_access_log_cwl_rate_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('25%', stdout)

    def test_access_log_s3_rate_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('50%', stdout)

    def test_firewall_cwl_rate_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('10%', stdout)

    def test_firewall_s3_rate_and_disabled_status_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('0%', stdout)
        self.assertIn('Disabled', stdout)

    def test_firewall_scope_in_output(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('blocked-only', stdout)
        self.assertIn('all-requests', stdout)

    def test_section_headers_rendered(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('Access logs', stdout)
        self.assertIn('Firewall (WAF) logs', stdout)

    def test_app_rendered_before_environment(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertLess(stdout.index('App:'), stdout.index('Environment:'))

    def test_table_headers_rendered(self):
        _, stdout, _, _, _ = self._run_full()
        self.assertIn('DESTINATION', stdout)
        self.assertIn('STATUS', stdout)
        self.assertIn('SAMPLING RATE', stdout)
        self.assertIn('SCOPE', stdout)

    def test_api_called_with_app_and_env_name(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env='staging'),
            resolve_app_return='my-app',
        )
        mock_api_cls.return_value.get_environment.assert_called_once_with(
            'my-app', 'staging'
        )


class TestHappyPathSparseResponse(unittest.TestCase):
    def _run_sparse(self):
        cmd = _make_command()
        return _run(
            cmd,
            parsed_args=_make_parsed_args(env='preview'),
            get_result=dict(SPARSE_ENV_RESPONSE),
            resolve_app_return='sample-app',
        )

    def test_rc_0_on_sparse_response(self):
        rc, _, _, _, _ = self._run_sparse()
        self.assertEqual(rc, 0)

    def test_no_crash_on_sparse_response(self):
        self._run_sparse()

    def test_dash_placeholders_rendered(self):
        _, stdout, _, _, _ = self._run_sparse()
        self.assertIn('-', stdout)

    def test_env_name_rendered(self):
        _, stdout, _, _, _ = self._run_sparse()
        self.assertIn('preview', stdout)


class TestPrintLogsConfig(unittest.TestCase):
    """Direct unit tests for the pure renderer."""

    def _capture(self, body, env_name='staging', app_name='my-app'):
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            _print_logs_config(body, env_name, app_name)
        return buf.getvalue()

    def test_app_before_environment(self):
        out = self._capture(FULL_ENV_RESPONSE)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith('App:'))
        self.assertTrue(lines[1].startswith('Environment:'))

    def test_access_log_table_rows(self):
        out = self._capture(FULL_ENV_RESPONSE)
        access_section = out.split('Firewall')[0]
        self.assertRegex(
            access_section,
            r'CloudWatch\s+Enabled\s+25%',
        )
        self.assertRegex(
            access_section,
            r'S3\s+Enabled\s+50%',
        )

    def test_firewall_log_table_rows(self):
        out = self._capture(FULL_ENV_RESPONSE)
        firewall_section = out.split('Firewall')[1]
        self.assertRegex(
            firewall_section,
            r'CloudWatch\s+Enabled\s+10%\s+blocked-only',
        )
        self.assertRegex(
            firewall_section,
            r'S3\s+Disabled\s+0%\s+all-requests',
        )

    def test_access_log_table_has_no_scope_column(self):
        # Access logs have no Scope concept; only the firewall table
        # has a Scope column.
        out = self._capture(FULL_ENV_RESPONSE)
        access_section = out.split('Firewall')[0]
        self.assertNotIn('Scope', access_section)

    def test_database_log_table_rows(self):
        out = self._capture(FULL_ENV_RESPONSE)
        database_section = out.split('Database logs')[1]
        # CloudWatch shows status + rate, no bucket.
        self.assertRegex(
            database_section,
            r'CloudWatch\s+Enabled\s+75%\s+-',
        )
        # S3 shows status, rate and the bucket ARN.
        self.assertRegex(
            database_section,
            r'S3\s+Enabled\s+60%\s+arn:aws:s3:::my-db-logs',
        )

    def test_database_log_table_has_bucket_column(self):
        out = self._capture(FULL_ENV_RESPONSE)
        database_section = out.split('Database logs')[1]
        self.assertIn('BUCKET', database_section)

    def test_sparse_body_renders_not_configured(self):
        out = self._capture(SPARSE_ENV_RESPONSE)
        self.assertRegex(out, r'CloudWatch\s+Not configured\s+-')

    def test_output_ends_with_newline(self):
        out = self._capture(FULL_ENV_RESPONSE)
        self.assertTrue(out.endswith('\n'))

    def test_rate_display_helper(self):
        self.assertEqual(_rate_display({'SamplingRate': 5}), '5%')
        self.assertEqual(_rate_display({}), '-')
        self.assertEqual(_rate_display(None), '-')

    def test_status_display_helper(self):
        self.assertEqual(_status_display({'Status': 'ENABLED'}), 'Enabled')
        self.assertEqual(_status_display({'Status': 'DISABLED'}), 'Disabled')
        self.assertEqual(_status_display({}), 'Not configured')
        self.assertEqual(_status_display(None), 'Not configured')

    def test_status_display_unknown_enum_shown_verbatim(self):
        self.assertEqual(
            _status_display({'Status': 'SOME_FUTURE_VALUE'}),
            'SOME_FUTURE_VALUE',
        )

    def test_scope_display_helper(self):
        self.assertEqual(
            _scope_display({'Scope': 'BLOCKED_ONLY'}),
            'blocked-only',
        )
        self.assertEqual(
            _scope_display({'Scope': 'ALL_REQUESTS'}),
            'all-requests',
        )
        self.assertEqual(_scope_display({}), '-')
        self.assertEqual(_scope_display(None), '-')

    def test_scope_display_unknown_enum_shown_verbatim(self):
        # Forward-compatible fallback: an enum member the reverse map
        # does not recognize is shown as-is rather than hidden.
        self.assertEqual(
            _scope_display({'Scope': 'SOME_FUTURE_VALUE'}),
            'SOME_FUTURE_VALUE',
        )


class TestBackendLogSections(unittest.TestCase):
    """Database logs: one CloudWatch row with Status only (no sampling
    rate or scope)."""

    def _capture(self, body):
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            _print_logs_config(body, 'staging', 'my-app')
        return buf.getvalue()

    def test_database_section_shows_both_destinations(self):
        section = self._capture(FULL_ENV_RESPONSE).split('Database logs')[1]
        # CloudWatch: status + rate, no bucket; S3: status + rate + bucket.
        self.assertRegex(section, r'CloudWatch\s+Enabled\s+75%\s+-')
        self.assertRegex(
            section,
            r'S3\s+Enabled\s+60%\s+arn:aws:s3:::my-db-logs',
        )
        # The CloudWatch LogGroupArn is not leaked into the table.
        self.assertNotIn('database-logs', section)

    def test_backend_access_config_is_not_shown(self):
        out = self._capture(FULL_ENV_RESPONSE)
        self.assertNotIn('Backend access logs', out)
        self.assertNotIn('Disabled', out.split('Database logs')[1])

    def test_sparse_body_renders_not_configured(self):
        section = self._capture(SPARSE_ENV_RESPONSE).split('Database logs')[1]
        self.assertRegex(section, r'CloudWatch\s+Not configured\s+-\s+-')
        self.assertRegex(section, r'S3\s+Not configured\s+-\s+-')

    def test_json_output_contains_backend_log_configs(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(FULL_ENV_RESPONSE),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(
            parsed['DatabaseLogConfig']['CloudWatchLogsConfig']['Status'],
            'ENABLED',
        )
        self.assertNotIn('BackendAccessLogConfig', parsed)


class TestStructuredOutput(unittest.TestCase):
    def test_json_output_contains_access_log_config(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(FULL_ENV_RESPONSE),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(
            parsed['AccessLogConfig']['CloudWatchLogsConfig']['SamplingRate'],
            25,
        )
        self.assertEqual(
            parsed['WafLogConfig']['CloudWatchLogsConfig']['SamplingRate'],
            10,
        )
        self.assertEqual(
            parsed['WafLogConfig']['CloudWatchLogsConfig']['Scope'],
            'BLOCKED_ONLY',
        )

    def test_json_output_no_human_layout(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(FULL_ENV_RESPONSE),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('Access logs', stdout)

    def test_non_json_output_is_human_layout(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            get_result=dict(FULL_ENV_RESPONSE),
            parsed_globals=_make_parsed_globals(output=None),
        )
        self.assertEqual(rc, 0)
        self.assertFalse(stdout.strip().startswith('{'))
        self.assertIn('Access logs', stdout)


class TestValidationFailures(unittest.TestCase):
    def test_empty_env_returns_rc2(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env=''),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('non-empty string', stderr)
        self.assertEqual(
            mock_api_cls.return_value.get_environment.call_count, 0
        )

    def test_no_stdout_on_validation_failure(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            parsed_args=_make_parsed_args(env=''),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(stdout, '')


class TestAppResolutionFailure(unittest.TestCase):
    def test_rc_on_unresolvable_app(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            resolve_app_side_effect=ConfigError("Could not resolve app name."),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('Could not resolve app name', stderr)
        self.assertEqual(
            mock_api_cls.return_value.get_environment.call_count, 0
        )


class TestAuthFailure(unittest.TestCase):
    def test_auth_error_returns_rc(self):
        cmd = _make_command()
        rc, _, stderr, mock_api_cls, _ = _run(
            cmd,
            creds_side_effect=AuthError('No credentials.'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('No credentials', stderr)
        self.assertEqual(
            mock_api_cls.return_value.get_environment.call_count, 0
        )


class TestCPErrors(unittest.TestCase):
    def test_amplify_error_from_api_returns_rc(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            get_side_effect=AmplifyError('Something went wrong.'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Something went wrong', stderr)


class TestKeyboardInterrupt(unittest.TestCase):
    def test_keyboard_interrupt_returns_rc_130(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            get_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)
        self.assertEqual(stderr, 'Cancelled.\n')


if __name__ == '__main__':
    unittest.main()
