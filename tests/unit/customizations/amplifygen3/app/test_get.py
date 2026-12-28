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
"""Tests for ``aws amplifygen3 app get``."""

import itertools
import json
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.app.command import AppCommand
from awscli.customizations.amplifygen3.app.get import (
    GetCommand,
    _get_leader_alias,
    _get_leader_url,
    _print_app_detail,
)
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyThrottledError,
    AuthError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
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


def _make_parsed_args(app=None, config='amplify.jsonc', include_tags=False):
    args = MagicMock()
    args.app = app
    args.config = config
    args.include_tags = include_tags
    return args


_SAMPLE_APP_DICT = {
    'AppName': 'my-app',
    'AppArn': 'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app',
    'SourceConfig': {
        'GitHubSource': {
            'RepositoryUrl': 'https://github.com/org/my-app',
        },
    },
    'Web': {
        'BuildConfig': {
            'InstallCommand': 'npm ci',
            'BuildCommand': 'npm run build',
            'OutputDirectory': '.next',
        },
    },
    'CreatedAt': '2025-01-15T10:30:00Z',
    'UpdatedAt': '2025-01-20T14:00:00Z',
}

_SAMPLE_ENVIRONMENTS = [
    {'EnvironmentName': 'preview', 'Type': 'PREVIEW'},
    {'EnvironmentName': 'production', 'Type': 'PRODUCTION'},
]

# Render-shaped environments as passed to ``_print_app_detail``.
_SAMPLE_ENVIRONMENTS_RENDER = [
    {'name': 'preview', 'type': 'PREVIEW', 'url': 'https://prev.com'},
    {'name': 'production', 'type': 'PRODUCTION', 'url': 'https://prod.com'},
]


class TestGetLeaderUrl(unittest.TestCase):
    def test_returns_url_when_environment_alias_exists(self):
        api = MagicMock()
        api.list_aliases.return_value = [
            {'Type': 'CUSTOM', 'Url': 'https://custom.com'},
            {'Type': 'ENVIRONMENT', 'Url': 'https://prod.example.com'},
        ]
        result = _get_leader_url(api, 'proj', 'production')
        self.assertEqual(result, 'https://prod.example.com')

    def test_returns_dash_when_no_environment_alias(self):
        api = MagicMock()
        api.list_aliases.return_value = [
            {'Type': 'CUSTOM', 'Url': 'https://custom.com'},
        ]
        result = _get_leader_url(api, 'proj', 'preview')
        self.assertEqual(result, '-')

    def test_returns_dash_when_aliases_empty(self):
        api = MagicMock()
        api.list_aliases.return_value = []
        result = _get_leader_url(api, 'proj', 'preview')
        self.assertEqual(result, '-')

    def test_failed_alias_lookup_renders_a_dash(self):
        # The lookup error must not be rendered in the URL column.
        api = MagicMock()
        api.list_aliases.side_effect = AuthError('You are not authorized.')
        self.assertEqual(_get_leader_url(api, 'proj', 'preview'), '-')


class TestPrintAppDetail(unittest.TestCase):
    def test_renders_all_fields_when_present(self):
        envs = [
            {'name': 'preview', 'type': 'PREVIEW', 'url': 'https://prev.com'},
            {
                'name': 'production',
                'type': 'PRODUCTION',
                'url': 'https://prod.com',
            },
        ]
        captured = StringIO()
        with patch('sys.stdout', captured):
            _print_app_detail(
                _SAMPLE_APP_DICT,
                envs,
                production_branch='main',
            )
        output = captured.getvalue()
        self.assertIn('my-app', output)
        self.assertIn('arn:aws:amplifygen3', output)
        self.assertIn('https://github.com/org/my-app', output)
        self.assertRegex(output, r'(?m)^  Branch: +main$')
        self.assertIn('npm ci', output)
        self.assertIn('npm run build', output)
        self.assertIn('.next', output)
        self.assertIn('2025-01-15', output)
        self.assertIn('NAME', output)
        self.assertIn('TYPE', output)
        self.assertIn('URL', output)
        self.assertIn('preview', output)
        self.assertIn('production', output)

    def test_overview_labels_are_sentence_case_with_a_colon(self):
        captured = StringIO()
        with patch('sys.stdout', captured):
            _print_app_detail(
                _SAMPLE_APP_DICT,
                [],
                production_branch='main',
            )
        overview = captured.getvalue().split('\n\n', 1)[0].splitlines()
        self.assertEqual(overview[0], 'App overview')
        rows = overview[1:]
        self.assertEqual(
            [row.split(':', 1)[0].strip() for row in rows],
            [
                'App name',
                'ARN',
                'Repository',
                'Branch',
                'Install command',
                'Build command',
                'Output dir',
                'CreatedAt',
                'UpdatedAt',
            ],
        )
        # Every value starts in one column, after the longest label.
        self.assertEqual(
            {len(row) - len(row.split(':', 1)[1].lstrip()) for row in rows},
            {len('  Install command:  ')},
        )

    def test_created_and_updated_are_formatted(self):
        captured = StringIO()
        with (
            patch('sys.stdout', captured),
            patch(
                'awscli.customizations.amplifygen3.output.format_timestamp',
                side_effect=lambda v: f'<{v}>',
            ),
        ):
            _print_app_detail(_SAMPLE_APP_DICT, [])
        output = captured.getvalue()
        self.assertRegex(
            output,
            rf"(?m)^  CreatedAt: +<{_SAMPLE_APP_DICT['CreatedAt']}>$",
        )
        self.assertRegex(
            output,
            rf"(?m)^  UpdatedAt: +<{_SAMPLE_APP_DICT['UpdatedAt']}>$",
        )

    def test_omits_optional_fields_when_absent(self):
        app_dict = {
            'AppName': 'bare-app',
            'AppArn': 'arn:aws:amplifygen3:us-east-1:123:app/bare-app',
            'CreatedAt': '2025-06-01T00:00:00Z',
        }
        captured = StringIO()
        with patch('sys.stdout', captured):
            _print_app_detail(app_dict, [])
        output = captured.getvalue()
        self.assertIn('bare-app', output)
        self.assertNotIn('repository', output)
        self.assertNotIn('branch', output)
        self.assertNotIn('build command', output)
        self.assertNotIn('install command', output)
        self.assertNotIn('output dir', output)

    def test_environment_table_lines_have_no_trailing_blanks(self):
        envs = [
            {'name': 'preview', 'type': 'PREVIEW', 'url': '-'},
            {
                'name': 'production',
                'type': 'PRODUCTION',
                'url': 'https://x.example',
            },
        ]
        captured = StringIO()
        with patch('sys.stdout', captured):
            _print_app_detail(_SAMPLE_APP_DICT, envs)
        table = captured.getvalue().partition('\nEnvironments\n')[2]
        lines = table.splitlines()
        self.assertEqual(lines[0].split(), ['NAME', 'TYPE', 'URL'])
        self.assertEqual(lines, [line.rstrip() for line in lines])

    def test_omits_environment_table_when_empty(self):
        captured = StringIO()
        with patch('sys.stdout', captured):
            _print_app_detail(_SAMPLE_APP_DICT, [])
        output = captured.getvalue()
        self.assertNotIn('NAME', output)
        self.assertNotIn('TYPE', output)
        self.assertNotIn('URL', output)

    def test_label_alignment(self):
        envs = [{'name': 'x', 'type': 'T', 'url': 'u'}]
        captured = StringIO()
        with patch('sys.stdout', captured):
            _print_app_detail(_SAMPLE_APP_DICT, envs)
        # Only the metadata block shares one value column; the Security
        # section and environment table have their own layouts.
        metadata_block = captured.getvalue().partition('\nSecurity\n')[0]
        kv_lines = [
            line for line in metadata_block.split('\n') if '  ' in line
        ]

        if kv_lines:
            # All values should start at the same column (rfind the separator)
            value_starts = set()
            for line in kv_lines:
                idx = line.rfind('  ')
                if idx != -1:
                    value_starts.add(idx + 2)
            self.assertEqual(len(value_starts), 1)


class TestPrintAppDetailFirewall(unittest.TestCase):
    """Security section rendering in the human-readable output."""

    _FIREWALL_ARN = (
        'arn:aws:wafv2:us-east-1:123456789012:regional/webacl/my-acl/abc'
    )

    def _render(self, app_dict):
        captured = StringIO()
        with patch('sys.stdout', captured):
            _print_app_detail(app_dict, [])
        return captured.getvalue()

    def test_renders_returned_config_when_present(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict['WafConfigs'] = [
            {
                'WebAclArn': self._FIREWALL_ARN,
                'WafStatus': 'ASSOCIATED',
            }
        ]
        output = self._render(app_dict)
        self.assertIn('Security', output)
        self.assertIn('Firewall ARN', output)
        self.assertIn(self._FIREWALL_ARN, output)
        self.assertIn('Firewall status', output)
        self.assertIn('ASSOCIATED', output)
        self.assertNotIn('Secured by default', output)

    def test_default_security_block_when_configuration_absent(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict.pop('WafConfigs', None)
        output = self._render(app_dict)
        self.assertIn('Security', output)
        self.assertIn('Secured by default', output)
        self.assertNotIn(self._FIREWALL_ARN, output)

    def test_default_security_block_when_configuration_null(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict['WafConfigs'] = None
        output = self._render(app_dict)
        self.assertIn('Secured by default', output)

    def test_default_security_block_when_config_fields_all_empty(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict['WafConfigs'] = [{'WebAclArn': '', 'WafStatus': None}]
        output = self._render(app_dict)
        self.assertIn('Secured by default', output)

    def test_renders_only_arn_when_status_absent(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict['WafConfigs'] = [{'WebAclArn': self._FIREWALL_ARN}]
        output = self._render(app_dict)
        self.assertIn('Firewall ARN', output)
        self.assertIn(self._FIREWALL_ARN, output)
        self.assertNotIn('Firewall status', output)
        self.assertNotIn('Secured by default', output)

    def test_renders_only_status_when_arn_absent(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict['WafConfigs'] = [{'WafStatus': 'ASSOCIATING'}]
        output = self._render(app_dict)
        self.assertIn('Firewall status', output)
        self.assertIn('ASSOCIATING', output)
        self.assertNotIn('Firewall ARN', output)
        self.assertNotIn('Secured by default', output)

    def test_config_branch_when_arn_empty_but_status_present(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict['WafConfigs'] = [
            {
                'WebAclArn': '',
                'WafStatus': 'ASSOCIATED',
            }
        ]
        output = self._render(app_dict)
        self.assertIn('Firewall status', output)
        self.assertIn('ASSOCIATED', output)
        self.assertNotIn('Firewall ARN', output)
        self.assertNotIn('Secured by default', output)

    def test_renders_status_reason_when_present(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict['WafConfigs'] = [
            {
                'WebAclArn': self._FIREWALL_ARN,
                'WafStatus': 'ASSOCIATION_FAILED',
                'StatusReason': 'WAFv2 quota exceeded',
            }
        ]
        output = self._render(app_dict)
        self.assertIn('Firewall status', output)
        self.assertIn('ASSOCIATION_FAILED', output)
        self.assertIn('Status reason', output)
        self.assertIn('WAFv2 quota exceeded', output)

    def test_omits_status_reason_when_absent_or_empty(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict['WafConfigs'] = [
            {
                'WebAclArn': self._FIREWALL_ARN,
                'WafStatus': 'ASSOCIATED',
                'StatusReason': '',
            }
        ]
        output = self._render(app_dict)
        self.assertNotIn('Status reason', output)

    def test_status_reason_alone_falls_back_to_default_block(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict['WafConfigs'] = [{'StatusReason': 'orphaned reason'}]
        output = self._render(app_dict)
        self.assertIn('Secured by default', output)
        self.assertNotIn('Status reason', output)

    def test_security_section_appears_after_metadata(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict.pop('WafConfigs', None)
        output = self._render(app_dict)
        self.assertLess(output.index('CreatedAt'), output.index('Security'))


class TestGetCommandRunMain(unittest.TestCase):
    def _run(self, parsed_args=None, parsed_globals=None, api_mock=None):
        session = _make_session()
        cmd = GetCommand(session)
        if parsed_args is None:
            parsed_args = _make_parsed_args(app='my-app')
        if parsed_globals is None:
            parsed_globals = _make_parsed_globals()
        if api_mock is None:
            api_mock = MagicMock()
            api_mock.get_app.return_value = _SAMPLE_APP_DICT
            api_mock.list_environments.return_value = _SAMPLE_ENVIRONMENTS
            api_mock.list_aliases.return_value = [
                {'Type': 'ENVIRONMENT', 'Url': 'https://env.example.com'},
            ]

        stdout_capture = StringIO()
        stderr_capture = StringIO()

        with (
            patch(
                'awscli.customizations.amplifygen3.app.get.resolve_app_name',
                return_value=parsed_args.app or 'my-app',
            ),
            patch(
                'awscli.customizations.amplifygen3.app.get.AmplifyApiClient',
                return_value=api_mock,
            ),
            patch('sys.stdout', stdout_capture),
            patch('sys.stderr', stderr_capture),
        ):
            rc = cmd._run_main(parsed_args, parsed_globals)

        return rc, stdout_capture.getvalue(), stderr_capture.getvalue()

    def test_happy_path_human_readable(self):
        rc, stdout, stderr = self._run()
        self.assertEqual(rc, 0)
        self.assertIn('my-app', stdout)
        self.assertIn('arn:aws:amplifygen3', stdout)
        self.assertNotIn('amplifygen3 access-control get', stdout)
        self.assertEqual(stderr, '')

    def test_branch_is_read_from_the_production_environment(self):
        # GetApp carries no production branch; it is the single branch the
        # PRODUCTION environment tracks.
        api = MagicMock()
        api.get_app.return_value = _SAMPLE_APP_DICT
        api.list_environments.return_value = [
            {
                'EnvironmentName': 'preview',
                'Type': 'PREVIEW',
                'SourceConfig': {
                    'GitSource': {
                        'BranchMatchPatterns': ['*', '!trunk'],
                    }
                },
            },
            {
                'EnvironmentName': 'production',
                'Type': 'PRODUCTION',
                'SourceConfig': {
                    'GitSource': {
                        'BranchMatchPatterns': ['trunk'],
                    }
                },
            },
        ]
        api.list_aliases.return_value = []
        rc, stdout, _ = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        self.assertRegex(stdout, r'(?m)^  Branch: +trunk$')

    def test_no_branch_row_when_production_tracks_a_pattern(self):
        api = MagicMock()
        api.get_app.return_value = _SAMPLE_APP_DICT
        api.list_environments.return_value = [
            {
                'EnvironmentName': 'production',
                'Type': 'PRODUCTION',
                'SourceConfig': {
                    'GitSource': {
                        'BranchMatchPatterns': ['release/*'],
                    }
                },
            }
        ]
        api.list_aliases.return_value = []
        rc, stdout, _ = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        self.assertNotRegex(stdout, r'\n  branch ')

    def test_happy_path_json_output(self):
        parsed_globals = _make_parsed_globals(output='json')
        rc, stdout, stderr = self._run(parsed_globals=parsed_globals)
        self.assertEqual(rc, 0)
        data = json.loads(stdout)
        self.assertIn('App', data)
        self.assertIn('Environments', data)
        self.assertEqual(data['App']['AppName'], 'my-app')
        self.assertEqual(len(data['Environments']), 2)
        self.assertEqual(stderr, '')

    def _json_with_environments(self, app_dict, env_summaries):
        api = MagicMock()
        api.get_app.return_value = app_dict
        api.list_environments.return_value = env_summaries
        api.list_aliases.return_value = []
        rc, stdout, _ = self._run(
            parsed_globals=_make_parsed_globals(output='json'),
            api_mock=api,
        )
        self.assertEqual(rc, 0)
        return json.loads(stdout)

    def test_json_output_puts_production_branch_on_the_git_source(self):
        # GetApp does not return it; it is read from the production
        # environment and shown on the app's git source.
        data = self._json_with_environments(
            _SAMPLE_APP_DICT,
            [
                {
                    'EnvironmentName': 'production',
                    'Type': 'PRODUCTION',
                    'SourceConfig': {
                        'GitSource': {
                            'BranchMatchPatterns': ['trunk'],
                        }
                    },
                }
            ],
        )
        self.assertEqual(
            data['App']['SourceConfig']['GitHubSource'],
            {
                'RepositoryUrl': 'https://github.com/org/my-app',
                'ProductionBranch': 'trunk',
            },
        )
        self.assertNotIn('ProductionBranch', data)
        # The GetApp response itself is not modified.
        self.assertNotIn(
            'ProductionBranch',
            _SAMPLE_APP_DICT['SourceConfig']['GitHubSource'],
        )

    def test_json_output_gitlab_source_gets_the_branch(self):
        app_dict = dict(
            _SAMPLE_APP_DICT,
            SourceConfig={
                'GitLabSource': {
                    'RepositoryUrl': 'https://gitlab.com/group/app',
                    'Owner': 'group',
                }
            },
        )
        data = self._json_with_environments(
            app_dict,
            [
                {
                    'EnvironmentName': 'production',
                    'Type': 'PRODUCTION',
                    'SourceConfig': {
                        'GitSource': {
                            'BranchMatchPatterns': ['main'],
                        }
                    },
                }
            ],
        )
        self.assertEqual(
            data['App']['SourceConfig']['GitLabSource']['ProductionBranch'],
            'main',
        )

    def test_json_output_omits_branch_when_none_is_tracked(self):
        data = self._json_with_environments(
            _SAMPLE_APP_DICT,
            [
                {
                    'EnvironmentName': 'production',
                    'Type': 'PRODUCTION',
                    'SourceConfig': {
                        'GitSource': {
                            'BranchMatchPatterns': ['release/*'],
                        }
                    },
                }
            ],
        )
        self.assertNotIn(
            'ProductionBranch',
            data['App']['SourceConfig']['GitHubSource'],
        )

    def test_json_output_unconnected_app_gets_no_source_config(self):
        app_dict = {
            k: v for k, v in _SAMPLE_APP_DICT.items() if k != 'SourceConfig'
        }
        data = self._json_with_environments(
            app_dict,
            [
                {
                    'EnvironmentName': 'production',
                    'Type': 'PRODUCTION',
                    'SourceConfig': {
                        'GitSource': {
                            'BranchMatchPatterns': ['main'],
                        }
                    },
                }
            ],
        )
        self.assertNotIn('SourceConfig', data['App'])

    def test_json_output_uses_standard_cli_indent(self):
        parsed_globals = _make_parsed_globals(output='json')
        rc, stdout, _ = self._run(parsed_globals=parsed_globals)
        self.assertEqual(rc, 0)
        # Rendered by awscli.formatter.JSONFormatter, same as any other
        # AWS CLI command: 4-space indent, trailing newline.
        self.assertIn('\n    "', stdout)
        self.assertNotIn('\n  "', stdout)
        self.assertTrue(stdout.endswith('\n'))

    def test_json_output_round_trips_firewall_configuration(self):
        app_dict = dict(_SAMPLE_APP_DICT)
        waf_config = {
            'WebAclArn': (
                'arn:aws:wafv2:us-east-1:123456789012:regional/webacl/a/b'
            ),
            'WafStatus': 'ENABLED',
        }
        app_dict['WafConfigs'] = [waf_config]
        api = MagicMock()
        api.get_app.return_value = app_dict
        api.list_environments.return_value = _SAMPLE_ENVIRONMENTS
        api.list_aliases.return_value = [
            {'Type': 'ENVIRONMENT', 'Url': 'https://env.example.com'},
        ]
        parsed_globals = _make_parsed_globals(output='json')
        rc, stdout, stderr = self._run(
            parsed_globals=parsed_globals, api_mock=api
        )
        self.assertEqual(rc, 0)
        data = json.loads(stdout)
        self.assertEqual(data['App']['WafConfigs'], [waf_config])
        # The 'security' key mirrors the human-readable Security section.
        self.assertEqual(data['Security'], waf_config)
        self.assertEqual(stderr, '')

    def test_json_output_reports_default_security_when_waf_absent(self):
        # The human view always renders a Security section, falling back
        # to the Amplify-managed default; --output json must report the
        # same state rather than omitting security entirely.
        app_dict = dict(_SAMPLE_APP_DICT)
        app_dict.pop('WafConfigs', None)
        api = MagicMock()
        api.get_app.return_value = app_dict
        api.list_environments.return_value = _SAMPLE_ENVIRONMENTS
        api.list_aliases.return_value = []
        parsed_globals = _make_parsed_globals(output='json')
        rc, stdout, stderr = self._run(
            parsed_globals=parsed_globals, api_mock=api
        )
        self.assertEqual(rc, 0)
        data = json.loads(stdout)
        self.assertEqual(data['Security'], {'Firewall': 'Secured by default'})
        self.assertEqual(stderr, '')

    def test_resolution_failure_reports_param_validation_rc(self):
        # An unresolvable app name is a usage error, the same
        # condition ``app delete`` has always exited 252 for, so
        # sibling commands agree on one code for one condition.
        with patch(
            'awscli.customizations.amplifygen3.app.get.resolve_app_name',
            return_value='',
        ):
            session = _make_session()
            cmd = GetCommand(session)
            stderr_capture = StringIO()
            with patch('sys.stderr', stderr_capture):
                rc = cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('Could not resolve', stderr_capture.getvalue())

    def test_app_not_found_returns_rc1(self):
        api = MagicMock()
        api.get_app.return_value = None
        rc, stdout, stderr = self._run(api_mock=api)
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('not found', stderr)
        self.assertIn('my-app', stderr)
        self.assertEqual(stdout, '')

    def test_auth_error_returns_rc1(self):
        api = MagicMock()
        api.get_app.side_effect = AmplifyError('Authentication failed: denied')
        rc, stdout, stderr = self._run(api_mock=api)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed', stderr)
        self.assertEqual(stdout, '')

    def test_empty_environments_no_table(self):
        api = MagicMock()
        api.get_app.return_value = _SAMPLE_APP_DICT
        api.list_environments.return_value = []
        rc, stdout, stderr = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        self.assertNotIn('NAME', stdout)
        self.assertNotIn('TYPE', stdout)
        self.assertIn('my-app', stdout)

    def test_alias_failure_does_not_leak_the_message_into_the_table(self):
        api = MagicMock()
        api.get_app.return_value = _SAMPLE_APP_DICT
        api.list_environments.return_value = [
            {'EnvironmentName': 'preview', 'Type': 'PREVIEW'},
        ]
        api.list_aliases.side_effect = AmplifyThrottledError('Slow down.')
        rc, stdout, stderr = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        self.assertNotIn('Slow down.', stdout)
        self.assertIn('-', stdout)

    def test_no_environment_alias_shows_dash(self):
        api = MagicMock()
        api.get_app.return_value = _SAMPLE_APP_DICT
        api.list_environments.return_value = [
            {'EnvironmentName': 'preview', 'Type': 'PREVIEW'},
        ]
        api.list_aliases.return_value = [
            {'Type': 'CUSTOM', 'Url': 'https://custom.com'},
        ]
        rc, stdout, stderr = self._run(api_mock=api)
        self.assertEqual(rc, 0)
        # The URL column should show "-" for this environment
        lines = stdout.split('\n')
        env_lines = [
            line for line in lines if 'preview' in line and 'PREVIEW' in line
        ]
        self.assertTrue(any('-' in line for line in env_lines))

    def test_json_output_no_stdout_on_error(self):
        api = MagicMock()
        api.get_app.return_value = None
        parsed_globals = _make_parsed_globals(output='json')
        rc, stdout, stderr = self._run(
            parsed_globals=parsed_globals, api_mock=api
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(stdout, '')
        self.assertIn('not found', stderr)

    def test_list_environments_error_returns_rc1(self):
        api = MagicMock()
        api.get_app.return_value = _SAMPLE_APP_DICT
        api.list_environments.side_effect = AmplifyError(
            "App 'my-app' not found."
        )
        rc, stdout, stderr = self._run(api_mock=api)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('not found', stderr)
        self.assertEqual(stdout, '')


class TestGetCommandRegistration(unittest.TestCase):
    def test_get_registered_in_subcommands(self):
        names = [s['name'] for s in AppCommand.SUBCOMMANDS]
        self.assertIn('get', names)

    def test_get_command_class_is_get_command(self):
        for entry in AppCommand.SUBCOMMANDS:
            if entry['name'] == 'get':
                self.assertIs(entry['command_class'], GetCommand)
                return
        self.fail("'get' not found in SUBCOMMANDS")


class TestPropertyRendering(unittest.TestCase):
    """Tests that verify structural rendering invariants."""

    def test_key_value_padding_consistent_across_varying_labels(self):
        """Human key/value rendering with optional field omission.

        For any app response dict with an arbitrary subset of optional
        metadata fields (repository, branch, install/build command,
        output/root dir) present or absent, the human-readable metadata block
        displays only the present fields, with every label left-aligned and
        padded to the width of the longest visible label, separated from its
        value by two spaces. The firewall is rendered in a dedicated Security section:
        the returned ``WafConfiguration`` (``WebAclArn`` / ``WafStatus``) is
        shown when present; otherwise the always-on Amplify-managed default
        block is shown.

        """
        _ABSENT = object()
        optional_fields = [
            'repository',
            'branch',
            'install command',
            'build command',
            'output dir',
            'root dir',
        ]
        values = {
            'app name': 'p',
            'arn': 'arn:aws:amplifygen3:us-east-1:123:app/p',
            'repository': 'https://github.com/org/p',
            'branch': 'main',
            'install command': 'npm ci',
            'build command': 'npm run build',
            'output dir': '.next',
            'root dir': '/',
            'firewall arn': 'arn:aws:wafv2:us-east-1:123:regional/webacl/My/abc',
            'firewall status': 'ASSOCIATED',
            'created': '2025-01-15T10:30:00Z',
            'updated': '2025-01-20T14:00:00Z',
        }

        def build_app(present, firewall_cfg):
            proj = {
                'AppName': values['app name'],
                'AppArn': values['arn'],
                'CreatedAt': values['created'],
                'UpdatedAt': values['updated'],
            }
            git = {}
            if 'repository' in present:
                git['RepositoryUrl'] = values['repository']
            if git:
                proj['SourceConfig'] = {'GitHubSource': git}
            build = {}
            if 'install command' in present:
                build['InstallCommand'] = values['install command']
            if 'build command' in present:
                build['BuildCommand'] = values['build command']
            if 'output dir' in present:
                build['OutputDirectory'] = values['output dir']
            if 'root dir' in present:
                build['RootDirectory'] = values['root dir']
            if build:
                # BuildConfig hangs off Web on the GetApp response.
                proj['Web'] = {'BuildConfig': build}
            if firewall_cfg is not _ABSENT:
                proj['WafConfigs'] = (
                    [firewall_cfg] if firewall_cfg is not None else None
                )
            return proj

        def expected_metadata_rows(present):
            rows = [
                ('App name:', values['app name']),
                ('ARN:', values['arn']),
            ]
            # The branch comes from the production environment and is
            # only shown for an app with a repository.
            if 'repository' in present:
                rows.append(('Repository:', values['repository']))
                if 'branch' in present:
                    rows.append(('Branch:', values['branch']))
            for field in (
                'install command',
                'build command',
                'output dir',
                'root dir',
            ):
                if field in present:
                    rows.append((field.capitalize() + ':', values[field]))
            rows.append(('CreatedAt:', format_timestamp(values['created'])))
            rows.append(('UpdatedAt:', format_timestamp(values['updated'])))
            return rows

        def build_firewall(arn_state, status_state):
            cfg = {}
            state_value = {'nonempty': None, 'empty': '', 'null': None}
            if arn_state != 'absent':
                cfg['WebAclArn'] = (
                    values['firewall arn']
                    if arn_state == 'nonempty'
                    else state_value[arn_state]
                )
            if status_state != 'absent':
                cfg['WafStatus'] = (
                    values['firewall status']
                    if status_state == 'nonempty'
                    else state_value[status_state]
                )
            return cfg

        field_states = ('nonempty', 'empty', 'null', 'absent')
        firewall_scenarios = [_ABSENT, None]
        for arn_state, status_state in itertools.product(
            field_states, field_states
        ):
            firewall_scenarios.append(build_firewall(arn_state, status_state))

        all_subsets = []
        for bits in itertools.product(
            (False, True), repeat=len(optional_fields)
        ):
            present = {f for f, b in zip(optional_fields, bits) if b}
            all_subsets.append(present)

        iterations = 0
        for present in all_subsets:
            for firewall_cfg in firewall_scenarios:
                iterations += 1
                with self.subTest(
                    present=sorted(present), firewall=firewall_cfg
                ):
                    proj = build_app(present, firewall_cfg)
                    rows = expected_metadata_rows(present)
                    width = max(len(label) for label, _ in rows)
                    expected_metadata = 'App overview\n' + ''.join(
                        f'  {label.ljust(width)}  {value}\n'
                        for label, value in rows
                    )
                    out = StringIO()
                    with patch('sys.stdout', out):
                        _print_app_detail(
                            proj,
                            [],
                            production_branch=(
                                values['branch']
                                if 'branch' in present
                                else None
                            ),
                        )
                    rendered = out.getvalue()

                    metadata_part, sep, security_part = rendered.partition(
                        '\nSecurity\n'
                    )
                    # The Security section always renders.
                    self.assertEqual(sep, '\nSecurity\n')
                    # Metadata block: left-aligned/two-space layout over
                    # exactly the visible metadata rows (no firewall rows here).
                    self.assertEqual(metadata_part, expected_metadata)

                    arn_visible = (
                        isinstance(firewall_cfg, dict)
                        and isinstance(firewall_cfg.get('WebAclArn'), str)
                        and firewall_cfg.get('WebAclArn') != ''
                    )
                    status_visible = (
                        isinstance(firewall_cfg, dict)
                        and isinstance(firewall_cfg.get('WafStatus'), str)
                        and firewall_cfg.get('WafStatus') != ''
                    )
                    self.assertEqual(
                        'Firewall ARN' in security_part, arn_visible
                    )
                    self.assertEqual(
                        'Firewall status' in security_part, status_visible
                    )
                    if not arn_visible and not status_visible:
                        self.assertIn('Secured by default', security_part)
                    else:
                        self.assertNotIn('Secured by default', security_part)

        self.assertGreaterEqual(iterations, 100)

    def test_table_columns_padded_to_longest_value(self):
        """Column widths accommodate the longest entry."""
        envs = [
            {'name': 'short', 'type': 'T', 'url': 'u'},
            {
                'name': 'very-long-environment-name',
                'type': 'PRODUCTION',
                'url': 'https://long.url.example.com/path',
            },
        ]
        captured = StringIO()
        with patch('sys.stdout', captured):
            _print_app_detail(
                {'AppName': 'p', 'AppArn': 'a', 'CreatedAt': 'c'}, envs
            )
        lines = captured.getvalue().split('\n')
        table_lines = [
            line
            for line in lines
            if 'NAME' in line or 'short' in line or 'very-long' in line
        ]
        self.assertEqual(len(table_lines), 3)  # header + 2 data rows
        header = table_lines[0]
        short_row = [row for row in table_lines if 'short' in row][0]
        long_row = [row for row in table_lines if 'very-long' in row][0]
        # All three columns should start at the same position across all rows
        self.assertEqual(header.index('NAME'), short_row.index('short'))
        self.assertEqual(header.index('NAME'), long_row.index('very-long'))
        self.assertEqual(header.index('TYPE'), short_row.index('T'))
        self.assertEqual(header.index('TYPE'), long_row.index('PRODUCTION'))
        self.assertEqual(header.index('URL'), short_row.index('u'))
        self.assertEqual(header.index('URL'), long_row.index('https://long'))

    def test_json_output_has_required_keys(self):
        """JSON always has 'App' and 'Environments' keys."""
        api = MagicMock()
        api.get_app.return_value = {
            'AppName': 'p',
            'AppArn': 'a',
            'CreatedAt': 'c',
        }
        api.list_environments.return_value = [
            {'EnvironmentName': 'e', 'Type': 'T'}
        ]
        api.list_aliases.return_value = []

        session = _make_session()
        cmd = GetCommand(session)
        stdout_capture = StringIO()

        with (
            patch(
                'awscli.customizations.amplifygen3.app.get.resolve_app_name',
                return_value='p',
            ),
            patch(
                'awscli.customizations.amplifygen3.app.get.AmplifyApiClient',
                return_value=api,
            ),
            patch('sys.stdout', stdout_capture),
            patch('sys.stderr', StringIO()),
        ):
            rc = cmd._run_main(
                _make_parsed_args(app='p'), _make_parsed_globals(output='json')
            )

        self.assertEqual(rc, 0)
        data = json.loads(stdout_capture.getvalue())
        self.assertIn('App', data)
        self.assertIn('Environments', data)
        self.assertIsInstance(data['Environments'], list)
        self.assertEqual(data['Environments'][0]['name'], 'e')
        self.assertEqual(data['Environments'][0]['url'], '-')

    def test_error_writes_nothing_to_stdout(self):
        """On AmplifyError, stdout is empty and stderr has message."""
        api = MagicMock()
        api.get_app.side_effect = AmplifyError('boom')

        session = _make_session()
        cmd = GetCommand(session)
        stdout_capture = StringIO()
        stderr_capture = StringIO()

        with (
            patch(
                'awscli.customizations.amplifygen3.app.get.resolve_app_name',
                return_value='p',
            ),
            patch(
                'awscli.customizations.amplifygen3.app.get.AmplifyApiClient',
                return_value=api,
            ),
            patch('sys.stdout', stdout_capture),
            patch('sys.stderr', stderr_capture),
        ):
            rc = cmd._run_main(
                _make_parsed_args(app='p'), _make_parsed_globals()
            )

        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout_capture.getvalue(), '')
        self.assertIn('boom', stderr_capture.getvalue())


class TestBackendStatusOutput(unittest.TestCase):
    """``app get`` surfaces the GetApp ``Backend.Status``.

    Human-readable: a 'backend status' row appears only when the app owns
    a backend (status present); a frontend-only app omits the row.
    Structured: a top-level 'Backend' object always carries the status
    (``null`` when frontend-only), while 'app' keeps Backend verbatim.
    """

    def _render_human(self, app_dict):
        captured = StringIO()
        with patch('sys.stdout', captured):
            _print_app_detail(app_dict, [])
        return captured.getvalue()

    def _run_json(self, app_dict):
        api = MagicMock()
        api.get_app.return_value = app_dict
        api.list_environments.return_value = []
        api.list_aliases.return_value = []
        session = _make_session()
        cmd = GetCommand(session)
        out = StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.get.resolve_app_name',
                return_value='p',
            ),
            patch(
                'awscli.customizations.amplifygen3.app.get.AmplifyApiClient',
                return_value=api,
            ),
            patch('sys.stdout', out),
            patch('sys.stderr', StringIO()),
        ):
            rc = cmd._run_main(
                _make_parsed_args(app='p'),
                _make_parsed_globals(output='json'),
            )
        return rc, json.loads(out.getvalue())

    def test_human_renders_backend_section_for_each_state(self):
        for status in ('READY', 'CREATING', 'PAUSED'):
            app_dict = dict(_SAMPLE_APP_DICT, Backend={'Status': status})
            output = self._render_human(app_dict)
            self.assertIn('\nBackend\n', output)
            self.assertIn(status, output)
            # The section sits before Security, like the other sections.
            self.assertGreater(
                output.index('Security'), output.index('Backend')
            )

    def test_human_omits_backend_section_when_frontend_only(self):
        output = self._render_human(_SAMPLE_APP_DICT)
        self.assertNotIn('Backend', output)

    def test_json_reports_backend_status_and_keeps_backend_config(self):
        app_dict = dict(_SAMPLE_APP_DICT, Backend={'Status': 'CREATING'})
        rc, data = self._run_json(app_dict)
        self.assertEqual(rc, 0)
        self.assertEqual(data['Backend'], {'Status': 'CREATING'})
        self.assertEqual(data['App']['Backend'], {'Status': 'CREATING'})

    def test_human_renders_database_usage_under_the_status(self):
        app_dict = dict(
            _SAMPLE_APP_DICT,
            Backend={
                'Status': 'READY',
                'DatabaseUsage': {
                    'MonthlyBackendCapacityUnitHours': 12.345,
                    'LastUsedAt': '2026-11-11T05:00:00Z',
                },
            },
        )
        backend = self._render_human(app_dict).partition('\nBackend\n')[2]
        self.assertRegex(
            backend,
            r'^  Status:  READY\n\n  Database usage:\n'
            r'    BCU-hours this month: +12\.35\n'
            r'    Last used: +2026-11-1[01] ',
        )

    def test_human_reports_a_zero_and_no_last_use(self):
        app_dict = dict(
            _SAMPLE_APP_DICT,
            Backend={
                'Status': 'READY',
                'DatabaseUsage': {'MonthlyBackendCapacityUnitHours': 0.0},
            },
        )
        output = self._render_human(app_dict)
        self.assertRegex(output, r'\n    BCU-hours this month: +0\.00\n')
        self.assertRegex(output, r'\n    Last used: +\(not reported\)\n')

    def test_human_unreported_usage_is_not_zero(self):
        app_dict = dict(_SAMPLE_APP_DICT, Backend={'Status': 'READY'})
        output = self._render_human(app_dict)
        self.assertRegex(
            output,
            r'\n    BCU-hours this month: +\(not reported\)\n',
        )
        self.assertNotIn('0.00', output)

    def test_json_reports_database_usage(self):
        usage = {'MonthlyBackendCapacityUnitHours': 0.0}
        app_dict = dict(
            _SAMPLE_APP_DICT,
            Backend={
                'Status': 'READY',
                'DatabaseUsage': usage,
            },
        )
        rc, data = self._run_json(app_dict)
        self.assertEqual(rc, 0)
        self.assertEqual(
            data['Backend'],
            {'Status': 'READY', 'DatabaseUsage': usage},
        )

    def test_bundled_model_keeps_monthly_backend_capacity_unit_hours(self):
        """GetApp parsed with the bundled model keeps the member, which
        botocore would otherwise drop."""
        from awscli.botocore.loaders import create_loader
        from awscli.botocore.model import ServiceModel
        from awscli.botocore.parsers import create_parser

        model = ServiceModel(
            create_loader().load_service_model(
                'amplifygen3', 'service-2', '2025-09-18'
            ),
            'amplifygen3',
        )
        shape = model.operation_model('GetApp').output_shape
        backend_member = next(
            name
            for name, member in shape.members.items()
            if 'DatabaseUsage' in getattr(member, 'members', {})
        )
        body = {
            backend_member: {
                'DatabaseUsage': {
                    'MonthlyBackendCapacityUnitHours': 7.5,
                }
            }
        }
        parsed = create_parser('rest-json').parse(
            {
                'status_code': 200,
                'headers': {},
                'body': json.dumps(body).encode('utf-8'),
            },
            shape,
        )
        self.assertEqual(
            parsed[backend_member]['DatabaseUsage'],
            {'MonthlyBackendCapacityUnitHours': 7.5},
        )

    def test_json_backend_null_when_frontend_only(self):
        rc, data = self._run_json(dict(_SAMPLE_APP_DICT))
        self.assertEqual(rc, 0)
        self.assertIn('Backend', data)
        self.assertIsNone(data['Backend'])


class TestGetLeaderAlias(unittest.TestCase):
    def test_url_and_served_deployment(self):
        api = MagicMock()
        api.list_aliases.return_value = [
            {
                'Type': 'ENVIRONMENT',
                'Url': 'https://e',
                'RoutingConfig': [{'DeploymentId': 'dep-1', 'Weight': 100}],
            }
        ]
        self.assertEqual(
            _get_leader_alias(api, 'a', 'preview'),
            ('https://e', 'dep-1'),
        )

    def test_no_deployment_without_routing_or_alias(self):
        api = MagicMock()
        api.list_aliases.return_value = [
            {'Type': 'ENVIRONMENT', 'Url': 'https://e'},
        ]
        self.assertEqual(
            _get_leader_alias(api, 'a', 'preview'),
            ('https://e', None),
        )
        api.list_aliases.return_value = []
        self.assertEqual(_get_leader_alias(api, 'a', 'preview'), ('-', None))

    def test_failed_list_aliases(self):
        api = MagicMock()
        api.list_aliases.side_effect = AmplifyError('boom')
        self.assertEqual(_get_leader_alias(api, 'a', 'preview'), ('-', None))


_BACKEND_APP_DICT = dict(_SAMPLE_APP_DICT, Backend={'Status': 'READY'})


def _branch_backend(max_units=None, retention=None, auth=None):
    database = {}
    if max_units is not None:
        database['MaxBackendCapacityUnits'] = max_units
    if retention is not None:
        database['BackupRetentionDays'] = retention
    backend = {'Url': 'https://b'}
    if database:
        backend['DatabaseConfig'] = database
    if auth is not None:
        backend['Auth'] = auth
    return {'Backend': backend}


class TestAppliedBackendSettings(unittest.TestCase):
    """For an app with a backend, ``app get`` reads each environment's
    serving deployment, then that deployment's branch."""

    def _api(
        self, app_dict=_BACKEND_APP_DICT, branches=None, branch_error=None
    ):
        api = MagicMock()
        api.get_app.return_value = dict(app_dict)
        api.list_environments.return_value = _SAMPLE_ENVIRONMENTS
        api.list_aliases.side_effect = lambda app, env: [
            {
                'Type': 'ENVIRONMENT',
                'Url': f'https://{env}.example',
                'RoutingConfig': [{'DeploymentId': f'dep-{env}'}],
            }
        ]
        api.get_deployment.side_effect = lambda app, env, dep: {
            'DeploymentId': dep,
            'Branch': {
                'BranchName': f'{env}-branch',
                'Backend': {'Url': 'https://b'},
            },
        }
        if branch_error is not None:
            api.get_branch.side_effect = branch_error
        else:
            branches = branches or {}
            api.get_branch.side_effect = lambda app, env, branch: branches.get(
                env, {}
            )
        return api

    def _run(self, api, output=None):
        cmd = GetCommand(_make_session())
        out = StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.app.get.resolve_app_name',
                return_value='my-app',
            ),
            patch(
                'awscli.customizations.amplifygen3.app.get.AmplifyApiClient',
                return_value=api,
            ),
            patch('sys.stdout', out),
            patch('sys.stderr', StringIO()),
        ):
            rc = cmd._run_main(
                _make_parsed_args(app='my-app'),
                _make_parsed_globals(output=output),
            )
        return rc, out.getvalue()

    def test_human_output_lists_each_environments_applied_settings(self):
        api = self._api(
            branches={
                'production': _branch_backend(8, 5, auth='{}'),
                'preview': _branch_backend(6),
            }
        )
        rc, out = self._run(api)
        self.assertEqual(rc, 0)
        backend = out.partition('\nBackend\n')[2].partition('\nSecurity\n')[0]
        self.assertIn('Status:  READY', backend)
        self.assertIn(
            "Applied settings, from the branch of each environment's "
            'active deployment:',
            backend,
        )
        self.assertRegex(
            backend,
            r'\n  production +production-branch +8 +5 +set\n',
        )
        # Retention and auth were not reported for preview.
        self.assertRegex(backend, r'\n  preview +preview-branch +6 +- +-\n')
        api.get_branch.assert_any_call(
            'my-app', 'production', 'production-branch'
        )

    # The ceiling is named in BCUs, the unit of the usage rows'
    # "BCU-hours this month", not in a second vocabulary.
    def test_capacity_column_names_the_bcu_unit(self):
        api = self._api(branches={'production': _branch_backend(8, 5)})
        _, out = self._run(api)
        self.assertRegex(
            out,
            r'\n  ENVIRONMENT +BRANCH +MAX CAPACITY \(BCU\) +'
            r'BACKUP RETENTION DAYS +AUTH\n',
        )
        self.assertIn('BCU-hours this month', out)
        self.assertNotIn('CAPACITY UNITS', out)

    def test_json_output_carries_applied_settings_per_environment(self):
        api = self._api(branches={'production': _branch_backend(8, 5)})
        rc, out = self._run(api, output='json')
        self.assertEqual(rc, 0)
        by_name = {env['name']: env for env in json.loads(out)['Environments']}
        self.assertEqual(
            by_name['production']['applied_backend_config'],
            {
                'BranchName': 'production-branch',
                'Database': {
                    'MaxBackendCapacityUnits': 8,
                    'BackupRetentionDays': 5,
                },
                'Auth': None,
            },
        )
        self.assertEqual(
            by_name['preview']['applied_backend_config'],
            {'BranchName': 'preview-branch', 'Database': None, 'Auth': None},
        )

    def test_frontend_only_app_reads_no_deployment_or_branch(self):
        api = self._api(app_dict=_SAMPLE_APP_DICT)
        rc, out = self._run(api, output='json')
        self.assertEqual(rc, 0)
        api.get_deployment.assert_not_called()
        api.get_branch.assert_not_called()
        for env in json.loads(out)['Environments']:
            self.assertNotIn('applied_backend_config', env)

    def test_unreadable_branch_is_a_note_not_a_failure(self):
        api = self._api(branch_error=AmplifyThrottledError('Slow down.'))
        rc, out = self._run(api)
        self.assertEqual(rc, 0)
        self.assertRegex(out, r'\n  preview +preview-branch +- +- +-\n')
        self.assertIn(
            "preview: could not read branch 'preview-branch': Slow down.",
            out,
        )

    def test_wire_responses_parsed_with_the_bundled_model(self):
        """GetApp, GetDeployment and GetBranch bodies as the service sends
        them, parsed with the bundled model, fill the table."""
        from awscli.botocore.loaders import create_loader
        from awscli.botocore.model import ServiceModel
        from awscli.botocore.parsers import create_parser

        model = ServiceModel(
            create_loader().load_service_model(
                'amplifygen3', 'service-2', '2025-09-18'
            ),
            'amplifygen3',
        )

        def parse(operation, body):
            parsed = create_parser('rest-json').parse(
                {
                    'status_code': 200,
                    'headers': {},
                    'body': json.dumps(body).encode('utf-8'),
                },
                model.operation_model(operation).output_shape,
            )
            parsed.pop('ResponseMetadata', None)
            return parsed

        api = self._api()
        api.get_app.return_value = parse(
            'GetApp',
            {
                'AppName': 'my-app',
                'AppArn': _SAMPLE_APP_DICT['AppArn'],
                'CreatedAt': 1736937000,
                'Backend': {'Status': 'READY'},
            },
        )
        api.get_deployment.side_effect = lambda app, env, dep: parse(
            'GetDeployment',
            {
                'DeploymentId': dep,
                'Branch': {
                    'BranchName': f'{env}-branch',
                    'Backend': {'Url': 'https://b'},
                },
            },
        )
        api.get_branch.side_effect = lambda app, env, branch: parse(
            'GetBranch',
            {
                'BranchName': branch,
                'Backend': {
                    'Url': 'https://b',
                    'DatabaseConfig': {
                        'MaxBackendCapacityUnits': 8,
                        'BackupRetentionDays': 5,
                    },
                    'Auth': '{"trustedOrigins":["https://shop.example"]}',
                },
            },
        )
        rc, out = self._run(api)
        self.assertEqual(rc, 0)
        self.assertRegex(
            out,
            r'\n  production +production-branch +8 +5 +set\n',
        )
        self.assertRegex(out, r'\n  preview +preview-branch +8 +5 +set\n')

    def test_environment_with_no_serving_deployment(self):
        api = self._api()
        api.list_aliases.side_effect = None
        api.list_aliases.return_value = []
        rc, out = self._run(api)
        self.assertEqual(rc, 0)
        api.get_deployment.assert_not_called()
        self.assertRegex(out, r'\n  production +- +- +- +-\n')


class TestIncludeTags(unittest.TestCase):
    """``--include-tags`` reads the app's tags with ListTagsForResource, and
    without it no tags are read."""

    def _api(self, tags=None, tags_error=None):
        api = MagicMock()
        api.get_app.return_value = dict(_SAMPLE_APP_DICT)
        api.list_environments.return_value = _SAMPLE_ENVIRONMENTS
        api.list_aliases.return_value = []
        if tags_error is not None:
            api.list_tags_for_resource.side_effect = tags_error
        else:
            api.list_tags_for_resource.return_value = tags or {}
        return api

    def _run(self, api, include_tags, output=None):
        return TestGetCommandRunMain._run(
            self,
            parsed_args=_make_parsed_args(
                app='my-app', include_tags=include_tags
            ),
            parsed_globals=_make_parsed_globals(output=output),
            api_mock=api,
        )

    def test_no_tags_call_without_the_flag(self):
        api = self._api()
        rc, stdout, _ = self._run(api, include_tags=False)
        self.assertEqual(rc, 0)
        api.list_tags_for_resource.assert_not_called()
        self.assertNotIn('Tags', stdout)

    def test_json_puts_the_tags_on_the_app(self):
        api = self._api(tags={'team': 'web'})
        rc, stdout, _ = self._run(api, include_tags=True, output='json')
        self.assertEqual(rc, 0)
        api.list_tags_for_resource.assert_called_once_with(
            _SAMPLE_APP_DICT['AppArn']
        )
        self.assertEqual(json.loads(stdout)['App']['Tags'], {'team': 'web'})

    def test_json_has_no_tags_member_without_the_flag(self):
        rc, stdout, _ = self._run(self._api(), False, output='json')
        self.assertEqual(rc, 0)
        self.assertNotIn('Tags', json.loads(stdout)['App'])

    def test_text_ends_with_the_tags_sorted_by_key(self):
        api = self._api(tags={'team': 'web', 'cost': '1234'})
        rc, stdout, _ = self._run(api, include_tags=True)
        self.assertEqual(rc, 0)
        self.assertTrue(
            stdout.endswith('\nTags\n  cost:  1234\n  team:  web\n'),
            stdout,
        )

    def test_text_says_none_for_an_untagged_app(self):
        rc, stdout, _ = self._run(self._api(tags={}), include_tags=True)
        self.assertEqual(rc, 0)
        self.assertTrue(stdout.endswith('\nTags\n  None\n'), stdout)

    def test_a_failed_tags_call_fails_the_command(self):
        api = self._api(tags_error=AmplifyError('User is not authorized.'))
        rc, stdout, stderr = self._run(api, include_tags=True)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')
        self.assertIn(
            "Could not read the tags of app 'my-app': User is not authorized.",
            stderr,
        )
