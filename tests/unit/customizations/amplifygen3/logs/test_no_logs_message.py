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
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.logs.get import _no_build_log_message
from awscli.customizations.amplifygen3.logs.logs import (
    _LOG_GROUP_TEMPLATES,
    _NO_LOGS_TEMPLATES,
    delivery_off_message,
    no_backend_logs_message,
    no_logs_message,
)

_LOG_TYPES = (
    'runtime',
    'access',
    'firewall',
    'deployment',
    'database',
)

# Log types whose group is named per environment, so the message names one.
# Build groups are per app and name a deployment instead.
_ENV_SCOPED_LOG_TYPES = (
    'runtime',
    'access',
    'firewall',
    'database',
)


class TestNoLogsMessage(unittest.TestCase):
    def test_each_message_names_its_log_type(self):
        for log_type in _LOG_TYPES:
            message = no_logs_message('my-app', 'preview', 'dep-1', log_type)
            self.assertIn(log_type, message.lower())

    def test_env_scoped_messages_name_the_environment(self):
        for log_type in _ENV_SCOPED_LOG_TYPES:
            message = no_logs_message('my-app', 'preview', 'dep-1', log_type)
            self.assertIn("environment 'preview'", message)

    def test_deployment_names_the_deployment_not_the_environment(self):
        message = no_logs_message('my-app', 'preview', 'dep-1', 'deployment')
        self.assertIn("deployment 'dep-1'", message)
        self.assertNotIn('preview', message)

    def test_no_message_mentions_sampling(self):
        # check_sampling owns the sampling rate, and it runs before the
        # fetch. A second source for one fact can contradict it.
        for log_type in _LOG_TYPES:
            message = no_logs_message('a', 'preview', 'dep-1', log_type)
            self.assertNotIn('sampl', message.lower())

    def test_no_unfilled_placeholders(self):
        for log_type in _LOG_TYPES:
            message = no_logs_message('a', 'preview', 'dep-1', log_type)
            self.assertNotIn('{', message)

    def test_every_message_ends_with_a_newline(self):
        for log_type in _LOG_TYPES:
            message = no_logs_message('a', 'preview', 'dep-1', log_type)
            self.assertTrue(message.endswith('\n'))

    def test_covers_every_resolvable_log_type(self):
        # Keyed alike on purpose: a log type that can be resolved must also
        # have something to say when its group is absent.
        self.assertEqual(set(_NO_LOGS_TEMPLATES), set(_LOG_GROUP_TEMPLATES))

    def test_unknown_log_type_falls_back_instead_of_raising(self):
        # Unlike LogGroupResolver.resolve, which raises. This runs only
        # after a read already failed, so it must not be what crashes.
        message = no_logs_message('my-app', 'preview', 'dep-1', 'bogus')
        self.assertIn('bogus', message)
        self.assertNotIn('{', message)
        self.assertTrue(message.endswith('\n'))

    def test_runtime_covers_a_static_site(self):
        # A static site has no server code, so requests never bring
        # runtime logs; the message must not say they will.
        message = no_logs_message('my-app', 'preview', None, 'runtime')
        self.assertIn('A static site has no server code', message)
        self.assertIn('--log-type access', message)
        self.assertNotIn('Runtime logging begins', message)

    def test_backend_logs_state_only_that_none_exist(self):
        # Customer-facing: say there are no logs, nothing about how they are
        # delivered.
        message = no_logs_message('my-app', 'preview', None, 'database')
        self.assertEqual(
            message,
            "No database logs exist for environment 'preview' yet.\n",
        )


_APP_WITH_BACKEND = {'AppName': 'a', 'Backend': {'Status': 'READY'}}


class _Api:
    def __init__(self, body=None, error=False, app=_APP_WITH_BACKEND):
        self.body, self.error, self.app = body or {}, error, app
        self.get_environment_calls = 0

    def get_environment(self, app_name, env):
        self.get_environment_calls += 1
        if self.error:
            raise AmplifyError('denied')
        return self.body

    def get_app(self, app_name):
        if self.error:
            raise AmplifyError('denied')
        return self.app


def _backend(log_type, status):
    member = {'database': 'DatabaseLogConfig'}[log_type]
    return {'Backend': {member: {'CloudWatchLogsConfig': {'Status': status}}}}


class TestNoBackendLogsMessage(unittest.TestCase):
    def test_app_without_a_backend_says_so_instead_of_delivery(self):
        # The delivery setting reads 'Not configured' on an app with no
        # backend, but there is no database to log: turning delivery on
        # would not bring any lines.
        for body in ({}, _backend('database', 'ENABLED')):
            for exists in (True, False):
                with self.subTest(body=body, exists=exists):
                    api = _Api(body, app={'AppName': 'a'})
                    message = no_backend_logs_message(
                        api, 'a', 'preview', 'database', exists
                    )
                    self.assertEqual(
                        message,
                        "No database logs for environment 'preview': app "
                        "'a' has no backend, so there is no database to "
                        'log.\n',
                    )
                    self.assertEqual(api.get_environment_calls, 0)

    def test_unreadable_app_falls_back_to_the_delivery_setting(self):
        for app in (None, 'not a body'):
            with self.subTest(app=app):
                message = no_backend_logs_message(
                    _Api({}, app=app), 'a', 'preview', 'database', False
                )
                self.assertIn("is 'Not configured'", message)

    def test_delivery_off_names_the_fix_and_no_retry(self):
        for log_type, flag in (
            ('database', 'database-log-cwl-sampling-rate'),
        ):
            for body, shown in (
                ({}, 'Not configured'),
                (_backend(log_type, 'DISABLED'), 'Disabled'),
            ):
                for exists in (True, False):
                    with self.subTest(
                        log_type=log_type, shown=shown, exists=exists
                    ):
                        message = no_backend_logs_message(
                            _Api(body),
                            'a',
                            'preview',
                            log_type,
                            exists,
                        )
                        self.assertIn(f"is '{shown}'", message)
                        self.assertIn(
                            f'logs-config edit -e preview --{flag} <rate>',
                            message,
                        )
                        self.assertNotIn('retry', message)

    def test_delivery_off_puts_the_fix_in_a_next_section(self):
        turn_on = (
            '\n'
            '\n'
            'Next:\n'
            '  Turn on delivery with a sampling rate from 1 to 100:\n'
            '    aws amplifygen3 logs-config edit -e preview --{} <rate>\n'
        )
        database = no_backend_logs_message(
            _Api(_backend('database', 'DISABLED')),
            'a',
            'preview',
            'database',
            True,
        )
        self.assertTrue(
            database.endswith(
                'Only lines written after it is turned on are delivered.'
                + turn_on.format('database-log-cwl-sampling-rate')
            ),
            database,
        )
        access = delivery_off_message(
            {
                'Web': {
                    'AccessLogConfig': {
                        'CloudWatchLogsConfig': {'Status': 'DISABLED'}
                    }
                }
            },
            'preview',
            'access',
        )
        self.assertTrue(
            access.endswith(
                'Only requests served after it is turned on are logged.'
                + turn_on.format('access-log-cwl-sampling-rate')
            ),
            access,
        )

    def test_delivery_on_and_no_group_says_retry_in_minutes(self):
        message = no_backend_logs_message(
            _Api(_backend('database', 'ENABLED')),
            'a',
            'prod',
            'database',
            False,
        )
        self.assertEqual(
            message,
            (
                "No database logs exist for environment 'prod' yet. Delivery is "
                'on; lines reach CloudWatch 1 to 3 minutes after the backend '
                'writes them, so retry in a few minutes.\n'
            ),
        )

    def test_unreadable_setting_says_where_to_check(self):
        message = no_backend_logs_message(
            _Api(error=True),
            'a',
            'prod',
            'database',
            False,
        )
        self.assertIn('logs-config get -e prod', message)

    def test_filter_with_no_match_names_filter_and_window_not_delay(self):
        # Lines in the window can all miss the filter; a delivery delay is
        # then not the cause, so waiting is not the advice.
        message = no_backend_logs_message(
            _Api(_backend('database', 'ENABLED')),
            'a',
            'prod',
            'database',
            True,
            user_filter='ERROR',
            start_ms=60000,
            end_ms=3660000,
        )
        self.assertEqual(
            message,
            (
                "No database lines for environment 'prod' matched the "
                f"filter 'ERROR' from {format_timestamp(60)} to "
                f'{format_timestamp(3660)}. Delivery is on. Try a broader '
                'filter, or widen the window with --since.\n'
            ),
        )

    def test_filter_with_unreadable_setting_says_where_to_check(self):
        message = no_backend_logs_message(
            _Api(error=True),
            'a',
            'prod',
            'database',
            True,
            user_filter='ERROR',
            start_ms=60000,
            end_ms=3660000,
        )
        self.assertEqual(
            message,
            (
                "No database lines for environment 'prod' matched the "
                f"filter 'ERROR' from {format_timestamp(60)} to "
                f'{format_timestamp(3660)}. The delivery setting could not '
                'be read; check that database logs are turned on with '
                "'aws amplifygen3 logs-config get -e prod'. Try a broader "
                'filter, or widen the window with --since.\n'
            ),
        )
        # The delay figure sends callers into a wait-and-retry loop.
        self.assertNotIn('minutes', message)
        self.assertNotIn('retry', message)

    def test_filter_with_delivery_off_still_names_the_fix(self):
        message = no_backend_logs_message(
            _Api(_backend('database', 'DISABLED')),
            'a',
            'prod',
            'database',
            True,
            user_filter='ERROR',
            start_ms=0,
            end_ms=1000,
        )
        self.assertIn('--database-log-cwl-sampling-rate <rate>', message)
        self.assertNotIn('matched', message)

    def test_filter_with_no_group_says_none_exist(self):
        message = no_backend_logs_message(
            _Api(_backend('database', 'ENABLED')),
            'a',
            'prod',
            'database',
            False,
            user_filter='ERROR',
            start_ms=0,
            end_ms=1000,
        )
        self.assertIn("No database logs exist for environment 'prod'", message)
        self.assertNotIn('matched', message)


_NOW = 10 * 60 * 1000


class TestNoBuildLogMessage(unittest.TestCase):
    def setUp(self):
        patcher = patch(
            'awscli.customizations.amplifygen3.logs.get._now_ms',
            return_value=_NOW,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _message(self, db_logs_off=False, retriever=None, **deployment):
        return _no_build_log_message(
            deployment,
            'dep-1',
            'my-app',
            'preview',
            db_logs_off=db_logs_off,
            retriever=retriever,
        )

    @staticmethod
    def _retriever(group_exists):
        retriever = MagicMock()
        retriever.log_group = '/aws/amplifygen3/my-app/build'
        retriever.region = 'us-east-1'
        retriever.log_group_exists.return_value = group_exists
        return retriever

    def test_running_deployment_says_retry(self):
        for status in ('QUEUED', 'IN_PROGRESS'):
            with self.subTest(status=status):
                self.assertEqual(
                    self._message(Status=status),
                    no_logs_message(
                        'my-app',
                        'preview',
                        'dep-1',
                        'deployment',
                    ),
                )

    def test_prebuilt_deployment_has_no_build(self):
        message = self._message(
            Status='SUCCEEDED',
            SourceConfig={
                'ManualUploadSource': {
                    'SourceUploadId': 'u',
                    'SourceType': 'PREBUILT_ARTIFACT',
                }
            },
        )
        self.assertEqual(
            message,
            (
                'Deployment dep-1 was deployed from prebuilt files, so it has no '
                'deployment log: prebuilt deployments skip the server-side '
                'build.\n'
            ),
        )

    def test_collapsed_deployment_never_built(self):
        message = self._message(
            Status='CANCELLED',
            StatusReasonCode='COLLAPSED',
        )
        self.assertIn('never built, so it has no deployment log', message)
        self.assertNotIn('retry', message.lower())

    def test_failed_before_build_points_at_status_reason(self):
        message = self._message(
            Status='FAILED',
            StatusReasonCode='INTERNAL_SERVICE_ERROR',
            EndedAt='1970-01-01T00:09:59Z',
        )
        self.assertEqual(
            message,
            (
                'Deployment dep-1 ended FAILED (INTERNAL_SERVICE_ERROR) before '
                'its build started, so it has no deployment log. Its StatusReason '
                "says why: 'aws amplifygen3 deployment get --id dep-1 -a my-app "
                "-e preview'\n"
            ),
        )

    def test_failed_migration_points_at_database_lines(self):
        message = self._message(
            Status='FAILED',
            StatusReasonCode='MIGRATION_FAILED',
        )
        self.assertIn(
            'aws amplifygen3 logs get --log-type database -d dep-1 '
            '-a my-app -e preview',
            message,
        )

    def test_failed_migration_with_database_logs_off_skips_that_pointer(self):
        message = self._message(
            db_logs_off=True,
            Status='FAILED',
            StatusReasonCode='MIGRATION_FAILED',
        )
        self.assertNotIn('--log-type database', message)
        self.assertIn('deployment get --id dep-1', message)

    def test_build_that_just_ended_may_still_arrive(self):
        message = self._message(
            Status='FAILED',
            StatusReasonCode='BUILD_FAILED',
            EndedAt='1970-01-01T00:09:00Z',
        )
        self.assertIn('up to 3 minutes after the deployment ends', message)

    def test_ended_long_ago_with_no_log_group(self):
        message = self._message(
            retriever=self._retriever(False),
            Status='SUCCEEDED',
            EndedAt='1970-01-01T00:01:00Z',
        )
        self.assertEqual(
            message,
            (
                'Deployment dep-1 ended SUCCEEDED, but log group '
                '/aws/amplifygen3/my-app/build does not exist in CloudWatch Logs '
                "(us-east-1). If it was deleted, the next deployment's build "
                'creates it again.\n'
            ),
        )

    def test_ended_long_ago_with_no_stream_in_the_group(self):
        message = self._message(
            retriever=self._retriever(True),
            Status='SUCCEEDED',
            EndedAt='1970-01-01T00:01:00Z',
        )
        self.assertEqual(
            message,
            (
                'Deployment dep-1 ended SUCCEEDED, but log group '
                '/aws/amplifygen3/my-app/build in CloudWatch Logs (us-east-1) '
                'has no stream dep-1.\n'
            ),
        )

    def test_ended_long_ago_when_the_group_cannot_be_checked(self):
        message = self._message(
            retriever=self._retriever(None),
            Status='SUCCEEDED',
            EndedAt='1970-01-01T00:01:00Z',
        )
        self.assertEqual(
            message,
            (
                'Deployment dep-1 ended SUCCEEDED without writing a deployment '
                'log, so there is none to show.\n'
            ),
        )

    def test_group_is_checked_only_once_the_log_is_overdue(self):
        cases = (
            dict(Status='IN_PROGRESS'),
            dict(Status='FAILED', StatusReasonCode='COLLAPSED'),
            dict(Status='FAILED', StatusReasonCode='MIGRATION_FAILED'),
            dict(
                Status='FAILED',
                StatusReasonCode='BUILD_FAILED',
                EndedAt='1970-01-01T00:09:00Z',
            ),
        )
        for deployment in cases:
            with self.subTest(**deployment):
                retriever = self._retriever(False)
                self._message(retriever=retriever, **deployment)
                retriever.log_group_exists.assert_not_called()

    def test_build_that_ended_long_ago_has_none(self):
        message = self._message(
            Status='SUCCEEDED',
            EndedAt='1970-01-01T00:01:00Z',
        )
        self.assertEqual(
            message,
            (
                'Deployment dep-1 ended SUCCEEDED without writing a deployment '
                'log, so there is none to show.\n'
            ),
        )
