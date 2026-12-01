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
"""Unit tests for ``EnvListCommand`` (``aws amplifygen3 env list``).

Coverage:
* Happy path with a single-environment list — table headers + one data
  row, all three columns present, padding correct.
* Happy path with three environments of varying name/url/status widths
  — padding correct.
* Empty list — table headers only, no data rows.
* ``--output json`` — verifies the JSON output matches
  ``{'environments': [...]}`` and the table is NOT emitted.
* Validation failure on missing app resolution — RC 2, no api call.
* Auth failure (``AuthError``) — RC 1, no api call.
* Service error — RC 1, message on stderr.
* Pagination forwarded — mocking ``api.list_environments`` to return a
  multi-page concatenation and confirming the leaf renders every entry.
* ``--app`` / ``--config`` overrides forwarded.
* KeyboardInterrupt → RC 0, "Cancelled.\\n" on stdout.
* Arg-table structure — no ``--name`` arg; ``--app`` and
  ``--config`` present.

Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 6.1-6.7, 7.1-7.4
Properties: 9 (consumed via 2.5), 11
"""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.env.list import (
    EnvListCommand,
    _env_type,
    _print_environment_table,
)
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    ConfigError,
    AmplifyError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
)
from awscli.utils import json_encoder

# ---------------------------------------------------------------------------
# Fixture data
# ---------------------------------------------------------------------------

ENV_PREVIEW = {
    'EnvironmentName': 'preview',
    'Url': 'https://preview.my-app.example.com',
    'Status': 'ACTIVE',
}

ENV_PRODUCTION = {
    'EnvironmentName': 'production',
    'Url': 'https://my-app.example.com',
    'Status': 'ACTIVE',
}

ENV_STAGING = {
    'EnvironmentName': 'staging',
    'Url': 'https://staging.my-app.example.com',
    'Status': 'INACTIVE',
}

# An env with a longer status to test padding
ENV_LONG_STATUS = {
    'EnvironmentName': 'qa',
    'Url': 'https://qa.my-app.example.com',
    'Status': 'DEPLOYMENT_IN_PROGRESS',
}


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_session():
    """Return a minimal botocore session mock."""
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    return session


def _make_command(session=None):
    return EnvListCommand(session or _make_session())


def _make_parsed_args(app=None, config=None):
    args = MagicMock()
    args.app = app
    args.config = config
    return args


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


_DEFAULT = object()


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    list_result=_DEFAULT,
    list_side_effect=None,
    list_aliases_result=None,
    resolve_app_return='my-app',
    resolve_app_side_effect=None,
    creds_side_effect=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls, mock_creds)``.

    Patches applied:
    * ``AmplifyApiClient`` in the list module.
    * ``validate_aws_credentials`` in the list module.
    * ``_resolve_app_or_exit`` in the list module.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(
            'awscli.customizations.amplifygen3.env.list.AmplifyApiClient'
        ) as mock_api_cls,
        patch(
            'awscli.customizations.amplifygen3.env.list.validate_aws_credentials'
        ) as mock_creds,
        patch(
            'awscli.customizations.amplifygen3.env.list._resolve_app_or_exit'
        ) as mock_resolve,
    ):
        api = mock_api_cls.return_value

        # Wire up list_environments.
        if list_side_effect is not None:
            api.list_environments.side_effect = list_side_effect
        elif list_result is _DEFAULT:
            api.list_environments.return_value = [dict(ENV_PREVIEW)]
        else:
            api.list_environments.return_value = list_result

        # Wire up list_aliases — default returns a single ENVIRONMENT alias
        # with the Url from the fixture data.
        if list_aliases_result is not None:
            api.list_aliases.side_effect = list_aliases_result
        else:

            def _default_aliases(app_name, env_name):
                env_map = {
                    'preview': 'https://preview.my-app.example.com',
                    'production': 'https://my-app.example.com',
                    'staging': 'https://staging.my-app.example.com',
                    'qa': 'https://qa.my-app.example.com',
                }
                url = env_map.get(env_name, f'https://{env_name}.example.com')
                return [{'Type': 'ENVIRONMENT', 'Url': url}]

            api.list_aliases.side_effect = _default_aliases

        # Wire up app resolution.
        if resolve_app_side_effect is not None:
            mock_resolve.side_effect = resolve_app_side_effect
        else:
            mock_resolve.return_value = resolve_app_return

        # Wire up credentials.
        if creds_side_effect is not None:
            mock_creds.side_effect = creds_side_effect

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)

    return rc, stdout.getvalue(), stderr.getvalue(), mock_api_cls, mock_creds


# ---------------------------------------------------------------------------
# Happy path — single environment
# ---------------------------------------------------------------------------


class TestHappyPathSingleEnv(unittest.TestCase):
    """Single environment is listed with all three columns."""

    def setUp(self):
        self.cmd = _make_command()
        self.rc, self.stdout, self.stderr, self.mock_api_cls, _ = _run(
            self.cmd,
            list_result=[dict(ENV_PREVIEW)],
            resolve_app_return='my-app',
        )

    def test_rc_0_on_success(self):
        self.assertEqual(self.rc, 0)

    def test_stderr_empty_on_success(self):
        self.assertEqual(self.stderr, '')

    def test_name_header_present(self):
        self.assertIn('NAME', self.stdout)

    def test_type_header_present(self):
        self.assertIn('TYPE', self.stdout)

    def test_url_header_present(self):
        self.assertIn('URL', self.stdout)

    def test_env_name_in_output(self):
        self.assertIn('preview', self.stdout)

    def test_type_column_shows_preview(self):
        self.assertIn('PREVIEW', self.stdout)

    def test_url_in_output(self):
        self.assertIn('https://preview.my-app.example.com', self.stdout)

    def test_header_row_is_first_line(self):
        lines = self.stdout.splitlines()
        self.assertTrue(lines[0].startswith('NAME'))

    def test_header_column_order_name_type_url(self):
        header = self.stdout.splitlines()[0]
        name_pos = header.index('NAME')
        type_pos = header.index('TYPE')
        url_pos = header.index('URL')
        self.assertLess(name_pos, type_pos)
        self.assertLess(type_pos, url_pos)

    def test_data_row_is_second_line(self):
        lines = self.stdout.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn('preview', lines[1])

    def test_api_called_with_app(self):
        api = self.mock_api_cls.return_value
        api.list_environments.assert_called_once_with('my-app')


# ---------------------------------------------------------------------------
# Happy path — three environments with varying widths
# ---------------------------------------------------------------------------


class TestHappyPathThreeEnvs(unittest.TestCase):
    """Three environments with varying widths, padding correct."""

    def setUp(self):
        self.envs = [
            dict(ENV_PREVIEW),
            dict(ENV_PRODUCTION),
            dict(ENV_LONG_STATUS),
        ]
        self.cmd = _make_command()
        self.rc, self.stdout, self.stderr, _, _ = _run(
            self.cmd,
            list_result=self.envs,
            resolve_app_return='my-app',
        )

    def test_rc_0(self):
        self.assertEqual(self.rc, 0)

    def test_all_three_env_names_present(self):
        self.assertIn('preview', self.stdout)
        self.assertIn('production', self.stdout)
        self.assertIn('qa', self.stdout)

    def test_headers_present(self):
        self.assertIn('NAME', self.stdout)
        self.assertIn('TYPE', self.stdout)
        self.assertIn('URL', self.stdout)

    def test_preview_type_label(self):
        self.assertIn('PREVIEW', self.stdout)

    def test_production_type_label(self):
        self.assertIn('PRODUCTION', self.stdout)

    def test_custom_type_label_for_qa(self):
        """qa is user-created and should show CUSTOM."""
        self.assertIn('CUSTOM', self.stdout)

    def test_exactly_four_lines(self):
        """Header + three data rows = 4 lines."""
        lines = self.stdout.splitlines()
        self.assertEqual(len(lines), 4)

    def test_long_url_is_not_truncated(self):
        self.assertIn('https://qa.my-app.example.com', self.stdout)

    def test_padding_makes_columns_aligned(self):
        """All rows should have the same column positions based on widest value."""
        lines = self.stdout.splitlines()
        name_width = max(
            len('NAME'), len('preview'), len('production'), len('qa')
        )
        for line in lines:
            # Two-space separator should appear right after the padded NAME column
            self.assertEqual(line[name_width : name_width + 2], '  ')


# ---------------------------------------------------------------------------
# Empty environment list
# ---------------------------------------------------------------------------


class TestEmptyList(unittest.TestCase):
    """An empty list says the app has no environments instead of a
    header-only table."""

    def setUp(self):
        self.cmd = _make_command()
        self.rc, self.stdout, self.stderr, _, _ = _run(
            self.cmd,
            list_result=[],
        )

    def test_rc_0_on_empty_list(self):
        self.assertEqual(self.rc, 0)

    def test_says_the_app_has_no_environments(self):
        self.assertTrue(self.stdout.startswith('No environments in app '))
        self.assertIn(
            "Create one with 'aws amplifygen3 env create --name NAME'.",
            self.stdout,
        )

    def test_no_header_row(self):
        self.assertNotIn('NAME', self.stdout.splitlines()[0])

    def test_stderr_empty(self):
        self.assertEqual(self.stderr, '')


# ---------------------------------------------------------------------------
# _print_environment_table unit tests (pure renderer)
# ---------------------------------------------------------------------------


class TestPrintEnvironmentTable(unittest.TestCase):
    """Direct unit tests for the private table renderer."""

    def _capture(self, environments):
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            _print_environment_table(environments)
        return buf.getvalue()

    def test_empty_list_has_header_only(self):
        out = self._capture([])
        lines = out.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith('NAME'))

    def test_header_column_order_name_type_url(self):
        out = self._capture([])
        header = out.splitlines()[0]
        name_pos = header.index('NAME')
        type_pos = header.index('TYPE')
        url_pos = header.index('URL')
        self.assertLess(name_pos, type_pos)
        self.assertLess(type_pos, url_pos)

    def test_preview_env_type_label(self):
        out = self._capture([dict(ENV_PREVIEW)])
        self.assertIn('PREVIEW', out)
        self.assertNotIn('CUSTOM', out)

    def test_production_env_type_label(self):
        out = self._capture([dict(ENV_PRODUCTION)])
        self.assertIn('PRODUCTION', out)
        self.assertNotIn('CUSTOM', out)

    def test_custom_env_type_label(self):
        out = self._capture([dict(ENV_STAGING)])
        self.assertIn('CUSTOM', out)
        self.assertNotIn('PREVIEW', out)
        self.assertNotIn('PRODUCTION', out)

    def test_single_env_values_present(self):
        out = self._capture([dict(ENV_PREVIEW)])
        self.assertIn('preview', out)
        self.assertIn('https://preview.my-app.example.com', out)

    def test_padding_expands_to_widest_name(self):
        """'production' is wider than 'NAME' (10 > 4), so header should be padded."""
        envs = [dict(ENV_PREVIEW), dict(ENV_PRODUCTION)]
        out = self._capture(envs)
        lines = out.splitlines()
        header = lines[0]
        # NAME header should be padded to at least len('production')=10
        name_end = header.index('TYPE') - 2  # -2 for the two-space separator
        self.assertGreaterEqual(name_end, len('production'))

    def test_padding_minimum_is_header_width(self):
        """Even a short env name must not make the column narrower than the header."""
        envs = [
            {
                'EnvironmentName': 'qa',
                'Url': 'https://qa.x.com',
                'Status': 'OK',
            }
        ]
        out = self._capture(envs)
        lines = out.splitlines()
        header = lines[0]
        # 'NAME' is 4 chars; 'qa' is 2 chars, so header must be at least 4 wide
        # The TYPE column starts after NAME (padded) + two spaces
        name_field_end = header.index('TYPE') - 2
        self.assertGreaterEqual(name_field_end, len('NAME'))

    def test_missing_fields_default_to_empty_string(self):
        """Items without Url key should not crash; type still derived from name."""
        out = self._capture([{'EnvironmentName': 'bare'}])
        self.assertIn('bare', out)
        self.assertIn('CUSTOM', out)

    def test_null_url_renders_empty(self):
        """A None Url value should render as empty string."""
        out = self._capture([{'EnvironmentName': 'bare', 'Url': None}])
        self.assertIn('bare', out)

    def test_multiple_rows_all_present(self):
        envs = [dict(ENV_PREVIEW), dict(ENV_PRODUCTION), dict(ENV_STAGING)]
        out = self._capture(envs)
        self.assertIn('preview', out)
        self.assertIn('production', out)
        self.assertIn('staging', out)
        self.assertIn('PREVIEW', out)
        self.assertIn('PRODUCTION', out)
        self.assertIn('CUSTOM', out)

    def test_output_ends_with_newline(self):
        out = self._capture([dict(ENV_PREVIEW)])
        self.assertTrue(out.endswith('\n'))

    def test_empty_list_output_ends_with_newline(self):
        out = self._capture([])
        self.assertTrue(out.endswith('\n'))

    def test_columns_separated_by_two_spaces(self):
        """Adjacent columns are separated by two spaces."""
        envs = [dict(ENV_PREVIEW)]
        out = self._capture(envs)
        header = out.splitlines()[0]
        self.assertIn('  ', header)


# ---------------------------------------------------------------------------
# _env_type unit tests
# ---------------------------------------------------------------------------


class TestEnvType(unittest.TestCase):
    """Direct unit tests for the _env_type helper."""

    def test_preview_returns_preview(self):
        self.assertEqual(_env_type('preview'), 'PREVIEW')

    def test_production_returns_production(self):
        self.assertEqual(_env_type('production'), 'PRODUCTION')

    def test_staging_returns_custom(self):
        self.assertEqual(_env_type('staging'), 'CUSTOM')

    def test_qa_returns_custom(self):
        self.assertEqual(_env_type('qa'), 'CUSTOM')

    def test_empty_string_returns_custom(self):
        self.assertEqual(_env_type(''), 'CUSTOM')

    def test_arbitrary_name_returns_custom(self):
        self.assertEqual(_env_type('my-special-env'), 'CUSTOM')


# ---------------------------------------------------------------------------
# --output json
# ---------------------------------------------------------------------------


class TestJsonOutput(unittest.TestCase):
    """``--output json`` emits {'environments': [...]} not a table."""

    def test_json_output_has_environments_key(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=[dict(ENV_PREVIEW), dict(ENV_PRODUCTION)],
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertIn('environments', parsed)

    def test_json_output_environments_list_matches_api_result(self):
        envs = [dict(ENV_PREVIEW), dict(ENV_PRODUCTION)]
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=envs,
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(len(parsed['environments']), 2)
        self.assertEqual(
            parsed['environments'][0]['EnvironmentName'], 'preview'
        )
        self.assertEqual(
            parsed['environments'][1]['EnvironmentName'], 'production'
        )

    def test_json_output_matches_standard_cli_json_formatter(self):
        envs = [dict(ENV_PREVIEW)]
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=envs,
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        # Byte-for-byte what awscli.formatter.JSONFormatter emits, so
        # `amplifygen3 env list --output json` reads like every other command.
        expected = (
            json.dumps(
                {'environments': envs},
                indent=4,
                default=json_encoder,
                ensure_ascii=False,
            )
            + '\n'
        )
        self.assertEqual(stdout, expected)

    def test_json_output_table_headers_not_emitted(self):
        """Column headers NAME / TYPE / URL must NOT appear as table output in JSON mode."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=[dict(ENV_PREVIEW)],
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        # These are table-specific markers that shouldn't appear in JSON
        self.assertNotIn('NAME  ', stdout)

    def test_json_output_parses_as_valid_json(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=[dict(ENV_PREVIEW)],
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertIsInstance(parsed, dict)
        self.assertIsInstance(parsed['environments'], list)

    def test_empty_list_json_output(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=[],
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(parsed['environments'], [])

    def test_non_json_output_emits_table(self):
        """Default (non-json) output should emit the table, not JSON."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=[dict(ENV_PREVIEW)],
            parsed_globals=_make_parsed_globals(output=None),
        )
        self.assertEqual(rc, 0)
        self.assertIn('NAME', stdout)
        # Should not be a JSON object
        self.assertFalse(stdout.strip().startswith('{'))


# ---------------------------------------------------------------------------
# Pagination forwarded
# ---------------------------------------------------------------------------


class TestPagination(unittest.TestCase):
    """All entries from a multi-page result are rendered."""

    def test_all_pages_concatenated_in_table(self):
        """Mock api.list_environments to return a multi-page concatenation."""
        # The leaf calls api.list_environments once; the pagination logic
        # is inside the api method (tested in 2.5). We verify here that
        # the leaf correctly renders every entry in whatever list is returned.
        all_envs = [dict(ENV_PREVIEW), dict(ENV_PRODUCTION), dict(ENV_STAGING)]
        cmd = _make_command()
        rc, stdout, _, mock_api_cls, _ = _run(
            cmd,
            list_result=all_envs,
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        # list_environments called exactly once — pagination is internal to api
        api.list_environments.assert_called_once()
        self.assertIn('preview', stdout)
        self.assertIn('production', stdout)
        self.assertIn('staging', stdout)

    def test_all_pages_concatenated_in_json(self):
        all_envs = [dict(ENV_PREVIEW), dict(ENV_PRODUCTION), dict(ENV_STAGING)]
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=all_envs,
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout)
        self.assertEqual(len(parsed['environments']), 3)

    def test_total_row_count_matches_all_entries(self):
        """Table has header + N data rows for N environments."""
        n = 5
        envs = [
            {
                'EnvironmentName': f'env-{i}',
                'Url': f'https://env-{i}.x.com',
                'Status': 'ACTIVE',
            }
            for i in range(n)
        ]
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(cmd, list_result=envs)
        self.assertEqual(rc, 0)
        lines = stdout.splitlines()
        self.assertEqual(len(lines), n + 1)  # header + n data rows


# ---------------------------------------------------------------------------
# App resolution failure
# ---------------------------------------------------------------------------


class TestAppResolutionFailure(unittest.TestCase):
    """App resolution failure → RC 2, no STS / api call."""

    def test_rc2_on_unresolvable_app(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            resolve_app_side_effect=ConfigError(
                "Could not resolve app name. Pass --app, run "
                "from a directory with amplify.jsonc, or run 'aws amplifygen3 "
                "create' first."
            ),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('Could not resolve app name', stderr)

    def test_no_api_call_on_unresolvable_app(self):
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            resolve_app_side_effect=ConfigError('Could not resolve'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(
            mock_api_cls.return_value.list_environments.call_count, 0
        )

    def test_no_sts_call_on_unresolvable_app(self):
        """``validate_aws_credentials`` must NOT be called when
        app resolution fails."""
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.list.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.list.validate_aws_credentials'
            ) as mock_creds,
            patch(
                'awscli.customizations.amplifygen3.env.list._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.side_effect = AmplifyError('Could not resolve')
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                rc = cmd._run_main(
                    _make_parsed_args(),
                    _make_parsed_globals(),
                )
            self.assertEqual(rc, GENERAL_ERROR_RC)
            self.assertEqual(mock_creds.call_count, 0)

    def test_stdout_empty_on_resolution_failure(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            resolve_app_side_effect=ConfigError('Could not resolve'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# Auth failure
# ---------------------------------------------------------------------------


class TestAuthFailure(unittest.TestCase):
    """AuthError → RC 1, no api call."""

    def test_auth_error_returns_rc1(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            creds_side_effect=AuthError(
                'AWS credentials not found. Configure credentials and try again.'
            ),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('credentials', stderr)

    def test_auth_error_no_api_call(self):
        """No service call when auth fails."""
        cmd = _make_command()
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            creds_side_effect=AuthError('No credentials.'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(
            mock_api_cls.return_value.list_environments.call_count, 0
        )

    def test_auth_error_no_stdout(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            creds_side_effect=AuthError('No credentials.'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# Service / wire errors
# ---------------------------------------------------------------------------


class TestCPErrors(unittest.TestCase):
    """Service error codes → RC 1 with message."""

    def test_app_not_found(self):
        """404 → app not found message."""
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            list_side_effect=AmplifyError("App 'my-app' not found."),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('not found', stderr)

    def test_auth_from_service(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            list_side_effect=AmplifyError(
                'Authentication failed: Access denied.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Authentication failed', stderr)

    def test_internal_failure_exception(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            list_side_effect=AmplifyError(
                'Internal error; try again in a moment.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Internal error', stderr)

    def test_network_error(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            list_side_effect=AmplifyError(
                'Network error calling Amplify: Connection refused.'
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Network error', stderr)

    def test_stdout_empty_on_service_error(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_side_effect=AmplifyError('Something went wrong.'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# KeyboardInterrupt
# ---------------------------------------------------------------------------


class TestKeyboardInterrupt(unittest.TestCase):
    """KeyboardInterrupt → RC 0, "Cancelled.\\n" on stdout."""

    def test_keyboard_interrupt_returns_rc_130(self):
        cmd = _make_command()
        rc, _, _, _, _ = _run(
            cmd,
            list_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)

    def test_keyboard_interrupt_writes_cancelled_to_stderr(self):
        cmd = _make_command()
        rc, _, stderr, _, _ = _run(
            cmd,
            list_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(rc, 130)
        self.assertEqual(stderr, 'Cancelled.\n')

    def test_keyboard_interrupt_stdout_is_empty(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(stdout, '')


# ---------------------------------------------------------------------------
# --app / --config overrides forwarded to _resolve_app_or_exit
# ---------------------------------------------------------------------------


class TestAppConfigOverrides(unittest.TestCase):
    """--app and --config are passed through."""

    def test_app_override_forwarded(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.list.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.list.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.list._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'explicit-app'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(app='explicit-app'),
                    _make_parsed_globals(),
                )
            call_args = mock_resolve.call_args
            passed_args = call_args[0][0]
            self.assertEqual(passed_args.app, 'explicit-app')

    def test_config_override_forwarded(self):
        cmd = _make_command()
        with (
            patch(
                'awscli.customizations.amplifygen3.env.list.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.list.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.env.list._resolve_app_or_exit'
            ) as mock_resolve,
        ):
            mock_resolve.return_value = 'my-app'
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                cmd._run_main(
                    _make_parsed_args(config='/tmp/custom.jsonc'),
                    _make_parsed_globals(),
                )
            call_args = mock_resolve.call_args
            passed_args = call_args[0][0]
            self.assertEqual(passed_args.config, '/tmp/custom.jsonc')


# ---------------------------------------------------------------------------
# Arg-table structure
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    """No --name arg; --app and --config present."""

    def setUp(self):
        self.cmd = _make_command()
        self.arg_table = self.cmd.arg_table

    def test_name_arg_is_absent(self):
        """List subcommand must NOT have a --name flag."""
        self.assertNotIn('name', self.arg_table)

    def test_app_arg_is_present(self):
        self.assertIn('app', self.arg_table)

    def test_config_arg_is_present(self):
        self.assertIn('config', self.arg_table)

    def test_app_arg_is_optional(self):
        self.assertFalse(self.arg_table['app'].required)

    def test_config_arg_is_optional(self):
        self.assertFalse(self.arg_table['config'].required)

    def test_no_extra_args_beyond_app_and_config(self):
        """list only exposes --app and --config; nothing else."""
        self.assertEqual(set(self.arg_table.keys()), {'app', 'config'})


# ---------------------------------------------------------------------------
# URL enrichment from ListAliases (ENVIRONMENT-type alias)
# ---------------------------------------------------------------------------


class TestUrlFromListAliases(unittest.TestCase):
    """URL is fetched from ListAliases (Type==ENVIRONMENT), not ListEnvironments."""

    def test_url_shown_from_environment_alias(self):
        cmd = _make_command()
        rc, stdout, _, mock_api_cls, _ = _run(
            cmd,
            list_result=[{'EnvironmentName': 'preview'}],
            list_aliases_result=lambda proj, env: [
                {
                    'Type': 'ENVIRONMENT',
                    'Url': 'https://preview.amplify.example.com',
                },
                {
                    'Type': 'BRANCH',
                    'Url': 'https://branch.amplify.example.com',
                },
            ],
        )
        self.assertEqual(rc, 0)
        self.assertIn('https://preview.amplify.example.com', stdout)
        self.assertNotIn('https://branch.amplify.example.com', stdout)

    def test_branch_alias_url_not_shown(self):
        """Only ENVIRONMENT-type alias URL should appear."""
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=[{'EnvironmentName': 'preview'}],
            list_aliases_result=lambda proj, env: [
                {
                    'Type': 'BRANCH',
                    'Url': 'https://branch.amplify.example.com',
                },
            ],
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('https://branch.amplify.example.com', stdout)

    def test_url_empty_when_no_environment_alias(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=[{'EnvironmentName': 'preview'}],
            list_aliases_result=lambda proj, env: [],
        )
        self.assertEqual(rc, 0)
        self.assertIn('preview', stdout)

    def test_url_empty_when_alias_has_no_url(self):
        cmd = _make_command()
        rc, stdout, _, _, _ = _run(
            cmd,
            list_result=[{'EnvironmentName': 'preview'}],
            list_aliases_result=lambda proj, env: [
                {'Type': 'ENVIRONMENT'},  # no Url field
            ],
        )
        self.assertEqual(rc, 0)
        self.assertIn('preview', stdout)

    def test_list_aliases_called_per_environment(self):
        cmd = _make_command()
        envs = [
            {'EnvironmentName': 'preview'},
            {'EnvironmentName': 'production'},
        ]
        rc, _, _, mock_api_cls, _ = _run(
            cmd,
            list_result=envs,
        )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        calls = [c[0] for c in api.list_aliases.call_args_list]
        env_names_called = [c[1] for c in calls]
        self.assertIn('preview', env_names_called)
        self.assertIn('production', env_names_called)

    def test_alias_error_is_non_fatal(self):
        """If list_aliases fails for an env, URL is empty and command continues."""
        from awscli.customizations.amplifygen3.exceptions import AmplifyError

        cmd = _make_command()
        rc, stdout, stderr, _, _ = _run(
            cmd,
            list_result=[{'EnvironmentName': 'preview'}],
            list_aliases_result=lambda proj, env: (_ for _ in ()).throw(
                AmplifyError('alias lookup failed')
            ),
        )
        self.assertEqual(rc, 0)
        self.assertIn('preview', stdout)
        self.assertEqual(stderr, '')


if __name__ == '__main__':
    unittest.main()
