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
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.app.list import ListCommand
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
)


def _make_session():
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


_SAMPLE_APPS = [
    {
        'AppName': 'alpha-app',
        'CreatedAt': '2025-01-10T08:00:00Z',
        'UpdatedAt': '2025-04-01T09:15:00Z',
    },
    {
        'AppName': 'beta-service',
        'CreatedAt': '2025-02-20T12:30:00Z',
        'UpdatedAt': '2025-05-11T22:05:00Z',
    },
    {
        'AppName': 'gamma-site',
        'CreatedAt': '2025-03-05T16:45:00Z',
        'UpdatedAt': '2025-06-30T01:00:00Z',
    },
]


class TestListCommandTableOutput(unittest.TestCase):
    def _run(self, apps=None, parsed_globals=None):
        session = _make_session()
        cmd = ListCommand(session)
        if parsed_globals is None:
            parsed_globals = _make_parsed_globals()
        if apps is None:
            apps = _SAMPLE_APPS

        api_mock = MagicMock()
        api_mock.list_apps.return_value = apps

        stdout_capture = StringIO()
        stderr_capture = StringIO()

        with (
            patch(
                'awscli.customizations.amplifygen3.app.list.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.app.list.AmplifyApiClient',
                return_value=api_mock,
            ),
            patch('sys.stdout', stdout_capture),
            patch('sys.stderr', stderr_capture),
        ):
            rc = cmd._run_main(MagicMock(), parsed_globals)

        return rc, stdout_capture.getvalue(), stderr_capture.getvalue()

    def test_table_output_with_multiple_apps(self):
        rc, stdout, stderr = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        lines = stdout.strip().split('\n')
        self.assertEqual(len(lines), 4)
        self.assertIn('NAME', lines[0])
        self.assertIn('UPDATED AT', lines[0])
        self.assertIn('alpha-app', lines[1])
        self.assertIn('beta-service', lines[2])
        self.assertIn('gamma-site', lines[3])

    def test_updated_at_rendered_as_formatted_datetime(self):
        rc, stdout, stderr = self._run()
        self.assertEqual(rc, 0)
        lines = stdout.strip().split('\n')
        # format_timestamp renders "YYYY-MM-DD HH:MM TZ", not raw ISO
        self.assertNotIn('T09:15:00Z', lines[1])
        self.assertIn(format_timestamp('2025-04-01T09:15:00Z'), lines[1])

    def test_updated_at_is_shown_instead_of_created_at(self):
        rc, stdout, stderr = self._run()
        self.assertEqual(rc, 0)
        lines = stdout.strip().split('\n')
        # The CreatedAt value must not leak into the row now that the
        # column reports UpdatedAt.
        self.assertIn(format_timestamp('2025-04-01T09:15:00Z'), lines[1])
        self.assertNotIn(format_timestamp('2025-01-10T08:00:00Z'), lines[1])
        self.assertNotIn('CREATED AT', lines[0])

    def test_falls_back_to_created_at_when_updated_at_absent(self):
        # ``UpdatedAt`` is optional on the wire (AppSummary requires only
        # AppName / AppArn / CreatedAt). An app the service reports no
        # update for must still render a date rather than a blank cell.
        #
        # Expected text is computed with the same formatter rather than
        # hardcoded: format_timestamp renders in the host's local
        # timezone, so a literal would only hold in some timezones.
        created = '2025-01-10T08:00:00Z'
        rc, stdout, stderr = self._run(
            apps=[
                {'AppName': 'never-touched', 'CreatedAt': created},
            ]
        )
        self.assertEqual(rc, 0)
        lines = stdout.strip().split('\n')
        self.assertIn('never-touched', lines[1])
        self.assertIn(format_timestamp(created), lines[1])

    def test_blank_updated_at_falls_back_rather_than_rendering_empty(self):
        # An explicit empty/None UpdatedAt is treated the same as absent.
        created = '2025-02-02T02:02:00Z'
        for blank in (None, ''):
            with self.subTest(blank=blank):
                rc, stdout, _ = self._run(
                    apps=[
                        {
                            'AppName': 'blank-update',
                            'CreatedAt': created,
                            'UpdatedAt': blank,
                        }
                    ]
                )
                self.assertEqual(rc, 0)
                lines = stdout.strip().split('\n')
                self.assertIn(format_timestamp(created), lines[1])
                self.assertNotEqual(format_timestamp(created), '')

    def test_empty_results_say_there_are_no_apps(self):
        rc, stdout, stderr = self._run(apps=[])
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')
        self.assertEqual(
            stdout,
            'No apps found in this account and region.\n'
            "Create one with 'aws amplifygen3 create'.\n",
        )
        self.assertNotIn('NAME', stdout)


class TestListCommandJsonOutput(unittest.TestCase):
    def _run(self, apps=None):
        session = _make_session()
        cmd = ListCommand(session)
        parsed_globals = _make_parsed_globals(output='json')
        if apps is None:
            apps = _SAMPLE_APPS

        api_mock = MagicMock()
        api_mock.list_apps.return_value = apps

        stdout_capture = StringIO()

        with (
            patch(
                'awscli.customizations.amplifygen3.app.list.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.app.list.AmplifyApiClient',
                return_value=api_mock,
            ),
            patch('sys.stdout', stdout_capture),
            patch('sys.stderr', StringIO()),
        ):
            rc = cmd._run_main(MagicMock(), parsed_globals)

        return rc, stdout_capture.getvalue()

    def test_json_output_format(self):
        rc, stdout = self._run()
        self.assertEqual(rc, 0)
        data = json.loads(stdout)
        self.assertIn('apps', data)
        self.assertEqual(len(data['apps']), 3)
        self.assertEqual(data['apps'][0]['AppName'], 'alpha-app')
        self.assertEqual(data['apps'][2]['AppName'], 'gamma-site')

    def test_json_output_empty_list(self):
        rc, stdout = self._run(apps=[])
        self.assertEqual(rc, 0)
        data = json.loads(stdout)
        self.assertEqual(data, {'apps': []})


class TestListCommandPagination(unittest.TestCase):
    def test_displays_all_results_from_paginated_response(self):
        all_apps = [
            {'AppName': f'app-{i}', 'CreatedAt': f'2025-01-0{i + 1}T00:00:00Z'}
            for i in range(5)
        ]

        session = _make_session()
        cmd = ListCommand(session)
        parsed_globals = _make_parsed_globals()

        api_mock = MagicMock()
        api_mock.list_apps.return_value = all_apps

        stdout_capture = StringIO()

        with (
            patch(
                'awscli.customizations.amplifygen3.app.list.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.app.list.AmplifyApiClient',
                return_value=api_mock,
            ),
            patch('sys.stdout', stdout_capture),
            patch('sys.stderr', StringIO()),
        ):
            rc = cmd._run_main(MagicMock(), parsed_globals)

        self.assertEqual(rc, 0)
        output = stdout_capture.getvalue()
        for i in range(5):
            self.assertIn(f'app-{i}', output)


class TestListCommandErrorHandling(unittest.TestCase):
    def test_amplify_error_returns_rc1_with_stderr_message(self):
        session = _make_session()
        cmd = ListCommand(session)
        parsed_globals = _make_parsed_globals()

        api_mock = MagicMock()
        api_mock.list_apps.side_effect = AmplifyError('Access denied')

        stdout_capture = StringIO()
        stderr_capture = StringIO()

        with (
            patch(
                'awscli.customizations.amplifygen3.app.list.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.app.list.AmplifyApiClient',
                return_value=api_mock,
            ),
            patch('sys.stdout', stdout_capture),
            patch('sys.stderr', stderr_capture),
        ):
            rc = cmd._run_main(MagicMock(), parsed_globals)

        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout_capture.getvalue(), '')
        self.assertIn('Access denied', stderr_capture.getvalue())

    def test_any_region_is_used_for_the_service(self):
        # The region is the one the user configured, whichever it is: the
        # command calls the service there, not in a pinned region.
        session = _make_session()
        session.create_client.return_value.list_apps.return_value = {
            'Apps': []
        }
        cmd = ListCommand(session)
        parsed_globals = _make_parsed_globals(region='eu-west-1')

        with (
            patch(
                'awscli.customizations.amplifygen3.app.list.validate_aws_credentials'
            ),
            patch('sys.stdout', StringIO()),
            patch('sys.stderr', StringIO()),
        ):
            rc = cmd._run_main(MagicMock(), parsed_globals)

        self.assertEqual(rc, 0)
        amplify_calls = [
            c
            for c in session.create_client.call_args_list
            if c[0][0] == 'amplifygen3'
        ]
        self.assertEqual(len(amplify_calls), 1)
        self.assertEqual(amplify_calls[0][1]['region_name'], 'eu-west-1')
