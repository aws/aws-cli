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
"""Unit tests for ``BranchGetCommand`` (``aws amplifygen3 branch get``).

Coverage:
* Happy path -- one API call with ``(app, env, branch)``, the detail
  block, RC 0.
* The backend URL is rendered here and nowhere else, since
  ``ListBranches`` summaries do not carry one.
* Every label is printed even when its value is absent, so the block's
  shape does not change between a git branch and a source-upload
  branch; absent values show ``-``.
* ``--output json`` emits the service response *unwrapped* (unlike
  ``list``, which wraps) with ``ResponseMetadata`` stripped.
* ``--name`` is required and validated locally: a bad name returns 252
  and makes no API call, and the name is validated before the app is
  resolved so the cheapest rejection wins.
* A missing branch surfaces the service's 404 as RC 249.
* Other failures: unresolvable app (253), bad credentials (253),
  service error (255), ``KeyboardInterrupt`` (130).
"""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.branch.get import (
    BranchGetCommand,
    _print_branch_detail,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AuthError,
    ConfigError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)

_MODULE = 'awscli.customizations.amplifygen3.branch.get'

# ---------------------------------------------------------------------------
# Fixture data
# ---------------------------------------------------------------------------

BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-2:111122223333:'
    'app/demo/environment/preview/branch/feature-login'
)

GIT_BRANCH_RESPONSE = {
    'AppName': 'demo',
    'EnvironmentName': 'preview',
    'BranchName': 'feature-login',
    'BranchArn': BRANCH_ARN,
    'GitBranchName': 'feature/login',
    'CreatedAt': '2026-10-03T12:00:00Z',
    'Backend': {'Url': 'https://abc123.data.amplify.aws'},
    'ResponseMetadata': {'RequestId': 'req-1234', 'HTTPStatusCode': 200},
}

#: A source-upload branch: no originating git branch, and the backend
#: has not been provisioned yet, so neither optional field is present.
BARE_RESPONSE = {
    'AppName': 'demo',
    'EnvironmentName': 'preview',
    'BranchName': 'source-upload',
    'BranchArn': BRANCH_ARN.replace('feature-login', 'source-upload'),
    'CreatedAt': '2026-10-02T12:00:00Z',
}


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_session():
    """Return a minimal botocore session mock.

    ``get_config_variable`` answers from a real-looking map so the
    structured formatter can resolve a format when ``--output`` is
    absent.
    """
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    session.get_config_variable.side_effect = lambda name: {
        'output': 'json',
        'region': 'us-east-1',
    }.get(name)
    return session


def _make_command(session=None):
    return BranchGetCommand(session or _make_session())


def _make_parsed_args(
    name='feature-login',
    env='preview',
    app=None,
    config=None,
    include_tags=False,
):
    args = MagicMock()
    args.name = name
    args.env = env
    args.app = app
    args.config = config
    args.include_tags = include_tags
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare MagicMock would
    # make `query` truthy and flip every test into structured output.
    pg.query = None
    pg.color = 'off'
    return pg


_DEFAULT = object()


def _run(
    cmd,
    parsed_args=None,
    parsed_globals=None,
    *,
    get_return=_DEFAULT,
    get_side_effect=None,
    resolve_app_return='demo',
    resolve_app_side_effect=None,
    creds_side_effect=None,
):
    """Drive ``cmd._run_main`` with patched collaborators.

    Returns ``(rc, stdout_str, stderr_str, mock_api_cls, mock_creds)``.
    """
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(f'{_MODULE}.AmplifyApiClient') as mock_api_cls,
        patch(f'{_MODULE}.validate_aws_credentials') as mock_creds,
        patch(f'{_MODULE}._resolve_app_or_exit') as mock_resolve,
    ):
        api = mock_api_cls.return_value
        if get_side_effect is not None:
            api.get_branch.side_effect = get_side_effect
        elif get_return is _DEFAULT:
            api.get_branch.return_value = dict(GIT_BRANCH_RESPONSE)
        else:
            api.get_branch.return_value = get_return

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


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestHappyPath(unittest.TestCase):
    def test_rc_0_on_success(self):
        rc, _, _, _, _ = _run(_make_command())
        self.assertEqual(rc, 0)

    def test_single_api_call_with_app_env_and_branch(self):
        rc, _, _, mock_api_cls, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='feature-login', env='preview'),
            resolve_app_return='demo',
        )
        self.assertEqual(rc, 0)
        mock_api_cls.return_value.get_branch.assert_called_once_with(
            'demo', 'preview', 'feature-login'
        )

    def test_branch_name_is_stripped_before_the_call(self):
        _, _, _, mock_api_cls, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='  feature-login  '),
        )
        mock_api_cls.return_value.get_branch.assert_called_once_with(
            'demo', 'preview', 'feature-login'
        )

    def test_backend_url_is_rendered(self):
        # The one place the URL appears: list summaries omit it.
        _, stdout, _, _, _ = _run(_make_command())
        self.assertIn('https://abc123.data.amplify.aws', stdout)

    def test_arn_is_rendered(self):
        _, stdout, _, _, _ = _run(_make_command())
        self.assertIn(BRANCH_ARN, stdout)

    def test_git_branch_is_rendered(self):
        _, stdout, _, _, _ = _run(_make_command())
        self.assertIn('feature/login', stdout)

    def test_names_branch_environment_and_app(self):
        _, stdout, _, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='feature-login', env='qa'),
            resolve_app_return='my-app',
        )
        self.assertIn('feature-login', stdout)
        self.assertIn('qa', stdout)
        self.assertIn('my-app', stdout)


# ---------------------------------------------------------------------------
# Renderer
# ---------------------------------------------------------------------------


class TestRenderer(unittest.TestCase):
    """``_print_branch_detail`` against fixture dicts."""

    def _render(self, payload, app='demo', env='preview'):
        stream = io.StringIO()
        _print_branch_detail(payload, app, env, stream=stream)
        return stream.getvalue()

    def test_every_label_present_on_a_full_response(self):
        out = self._render(GIT_BRANCH_RESPONSE)
        for label in ('ARN:', 'Git branch:', 'CreatedAt:', 'Backend URL:'):
            self.assertIn(label, out)

    def test_every_label_present_when_optional_fields_absent(self):
        # The block's shape must not change with the branch's kind.
        out = self._render(BARE_RESPONSE)
        for label in ('ARN:', 'Git branch:', 'CreatedAt:', 'Backend URL:'):
            self.assertIn(label, out)

    def test_absent_git_branch_shows_placeholder(self):
        out = self._render(BARE_RESPONSE)
        git_line = next(
            line for line in out.splitlines() if 'Git branch:' in line
        )
        self.assertEqual(git_line, '  Git branch:  -')

    def test_absent_backend_shows_placeholder(self):
        out = self._render(BARE_RESPONSE)
        url_line = next(
            line for line in out.splitlines() if 'Backend URL:' in line
        )
        self.assertEqual(url_line, '  Backend URL: -')

    def test_backend_present_but_url_absent_shows_placeholder(self):
        # Backend can arrive as an empty structure before provisioning
        # finishes; that must not render an empty value.
        payload = dict(BARE_RESPONSE, Backend={})
        url_line = next(
            line
            for line in self._render(payload).splitlines()
            if 'Backend URL:' in line
        )
        self.assertEqual(url_line, '  Backend URL: -')

    def test_explicit_none_backend_shows_placeholder(self):
        payload = dict(BARE_RESPONSE, Backend=None)
        self.assertIn('  Backend URL: -', self._render(payload).splitlines())

    def test_values_start_in_one_column(self):
        # The labels differ in length, so the padding -- not the colon
        # position -- is what lines the values up. Only the fixed-label
        # block: the database section after the blank line aligns its
        # own, longer labels.
        out = self._render(GIT_BRANCH_RESPONSE).partition('\n\n')[0]
        offsets = set()
        for line in out.splitlines():
            if not line.startswith('  '):
                continue
            after_colon = line.index(':') + 1
            offsets.add(
                after_colon
                + (len(line[after_colon:]) - len(line[after_colon:].lstrip()))
            )
        self.assertEqual(len(offsets), 1)


#: A branch whose cluster reports the database settings applied to it.
BRANCH_WITH_DATABASE_RESPONSE = dict(
    GIT_BRANCH_RESPONSE,
    Backend={
        'Url': 'https://abc123.data.amplify.aws',
        'DatabaseConfig': {
            'MaxBackendCapacityUnits': 8,
            'BackupRetentionDays': 5,
        },
    },
)


class TestAppliedDatabaseSettings(unittest.TestCase):
    """The settings applied to the branch's cluster, in the labels
    ``env get`` and ``app get`` use."""

    def _render(self, payload):
        stream = io.StringIO()
        _print_branch_detail(payload, 'demo', 'preview', stream=stream)
        return stream.getvalue()

    def test_settings_follow_the_detail_block(self):
        out = self._render(BRANCH_WITH_DATABASE_RESPONSE)
        block, _, section = out.partition('\n\n')
        self.assertIn('Backend URL:', block)
        self.assertTrue(section.startswith('Applied database settings:\n'))
        self.assertRegex(section, r'\n  Max capacity \(BCU\): +8\n')
        self.assertRegex(section, r'\n  Backup retention days: +5\n')

    def test_one_reported_setting_shows_only_that_one(self):
        payload = dict(
            GIT_BRANCH_RESPONSE,
            Backend={
                'Url': 'https://b',
                'DatabaseConfig': {'BackupRetentionDays': 3},
            },
        )
        out = self._render(payload)
        self.assertRegex(out, r'\n  Backup retention days: +3\n')
        self.assertNotIn('Max capacity', out)

    def test_unreported_settings_say_so(self):
        out = self._render(GIT_BRANCH_RESPONSE)
        self.assertIn('Applied database settings:', out)
        self.assertRegex(out, r'\n  Database settings: +\(not reported\)\n')

    def test_branch_without_a_backend_has_no_section(self):
        for payload in (
            BARE_RESPONSE,
            dict(BARE_RESPONSE, Backend={}),
            dict(BARE_RESPONSE, Backend=None),
        ):
            with self.subTest(backend=payload.get('Backend', 'absent')):
                self.assertNotIn('database settings', self._render(payload))

    def test_restore_lines_stay_in_the_detail_block(self):
        payload = dict(
            BRANCH_WITH_DATABASE_RESPONSE,
            SourceBranch={
                'BranchName': 'production',
                'RestoreToTime': '2026-10-01T00:00:00Z',
            },
        )
        block, _, section = self._render(payload).partition('\n\n')
        self.assertIn('Restored from: production', block)
        self.assertNotIn('Restored', section)

    def test_wire_response_parsed_with_the_bundled_model(self):
        """A GetBranch body as the service sends it, parsed with the
        bundled model, renders the settings: the model must keep
        Backend.DatabaseConfig."""
        from awscli.botocore.loaders import create_loader
        from awscli.botocore.model import ServiceModel
        from awscli.botocore.parsers import create_parser

        model = ServiceModel(
            create_loader().load_service_model(
                'amplifygen3', 'service-2', '2025-09-18'
            ),
            'amplifygen3',
        )
        body = dict(BRANCH_WITH_DATABASE_RESPONSE)
        body.pop('ResponseMetadata')
        parsed = create_parser('rest-json').parse(
            {
                'status_code': 200,
                'headers': {},
                'body': json.dumps(body).encode('utf-8'),
            },
            model.operation_model('GetBranch').output_shape,
        )
        rc, stdout, _, _, _ = _run(_make_command(), get_return=parsed)
        self.assertEqual(rc, 0)
        self.assertRegex(stdout, r'\n  Max capacity \(BCU\): +8\n')
        self.assertRegex(stdout, r'\n  Backup retention days: +5\n')

    def test_structured_output_keeps_the_settings(self):
        rc, stdout, _, _, _ = _run(
            _make_command(),
            parsed_globals=_make_parsed_globals(output='json'),
            get_return=dict(BRANCH_WITH_DATABASE_RESPONSE),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout)['Backend']['DatabaseConfig'],
            {'MaxBackendCapacityUnits': 8, 'BackupRetentionDays': 5},
        )
        self.assertNotIn('Applied database settings', stdout)


class TestStatus(unittest.TestCase):
    """``Backend.Status``, the branch's lifecycle status, in the detail
    block."""

    def _render(self, payload):
        stream = io.StringIO()
        _print_branch_detail(payload, 'demo', 'preview', stream=stream)
        return stream.getvalue()

    def _status_line(self, payload):
        return next(
            line
            for line in self._render(payload).splitlines()
            if 'Status:' in line
        )

    def test_status_is_in_the_detail_block(self):
        payload = dict(
            GIT_BRANCH_RESPONSE,
            Backend={
                'Url': 'https://b',
                'Status': 'CREATING',
            },
        )
        block = self._render(payload).partition('\n\n')[0]
        self.assertRegex(block, r'\n  Status: +CREATING$')

    def test_unreported_status_says_so(self):
        self.assertIn('(not reported)', self._status_line(GIT_BRANCH_RESPONSE))

    def test_branch_without_a_backend_has_no_status_line(self):
        self.assertNotIn('Status:', self._render(BARE_RESPONSE))

    def test_wire_status_parsed_with_the_bundled_model(self):
        """A GetBranch body as the service sends it, parsed with the
        bundled model, keeps Backend.Status: botocore drops a member the
        model does not have."""
        from awscli.botocore.loaders import create_loader
        from awscli.botocore.model import ServiceModel
        from awscli.botocore.parsers import create_parser

        model = ServiceModel(
            create_loader().load_service_model(
                'amplifygen3', 'service-2', '2025-09-18'
            ),
            'amplifygen3',
        )
        body = dict(
            GIT_BRANCH_RESPONSE,
            Backend={
                'Url': 'https://b',
                'Status': 'FAILED_TO_CREATE',
            },
        )
        body.pop('ResponseMetadata')
        parsed = create_parser('rest-json').parse(
            {
                'status_code': 200,
                'headers': {},
                'body': json.dumps(body).encode('utf-8'),
            },
            model.operation_model('GetBranch').output_shape,
        )
        self.assertEqual(parsed['Backend']['Status'], 'FAILED_TO_CREATE')
        self.assertIn('FAILED_TO_CREATE', self._status_line(parsed))


class TestDatabaseUsage(unittest.TestCase):
    """``Backend.DatabaseUsage``, after the applied database settings."""

    def _render(self, payload):
        stream = io.StringIO()
        _print_branch_detail(payload, 'demo', 'preview', stream=stream)
        return stream.getvalue()

    def test_usage_follows_the_applied_settings(self):
        payload = dict(
            GIT_BRANCH_RESPONSE,
            Backend={
                'Url': 'https://b',
                'DatabaseUsage': {
                    'StorageBytes': 3 * 1024**3 // 2,
                    'Connections': 4,
                    'LastUsedAt': '2026-11-11T05:00:00Z',
                    'SampledAt': '2026-11-11T05:05:00Z',
                },
            },
        )
        out = self._render(payload)
        usage = out.partition('Database usage:\n')[2]
        self.assertGreater(
            out.index('Database usage:'),
            out.index('Applied database settings:'),
        )
        self.assertRegex(
            usage, r'^  BCU-hours this month: +\(not reported\)\n'
        )
        self.assertRegex(usage, r'\n  Storage: +1\.5 GiB\n')
        self.assertRegex(usage, r'\n  Connections: +4\n')
        self.assertRegex(usage, r'\n  Last used: +2026-11-1[01] ')
        self.assertRegex(usage, r'\n  Sampled at: +2026-11-1[01] ')

    def test_zero_connections_is_reported_not_placeholder(self):
        payload = dict(
            GIT_BRANCH_RESPONSE,
            Backend={
                'Url': 'https://b',
                'DatabaseUsage': {'StorageBytes': 512, 'Connections': 0},
            },
        )
        out = self._render(payload)
        self.assertRegex(out, r'\n  Storage: +512 B\n')
        self.assertRegex(out, r'\n  Connections: +0\n')
        self.assertRegex(out, r'\n  Last used: +\(not reported\)\n')

    def test_unreported_usage_says_so(self):
        out = self._render(GIT_BRANCH_RESPONSE)
        usage = out.partition('Database usage:\n')[2]
        for label in (
            'BCU-hours this month',
            'Storage',
            'Connections',
            'Last used',
            'Sampled at',
        ):
            self.assertRegex(usage, rf'  {label}: +\(not reported\)\n')

    def test_branch_without_a_backend_has_no_usage_section(self):
        self.assertNotIn('Database usage', self._render(BARE_RESPONSE))

    def _hours_line(self, usage):
        payload = dict(
            GIT_BRANCH_RESPONSE,
            Backend={
                'Url': 'https://b',
                'DatabaseUsage': usage,
            },
        )
        usage_block = self._render(payload).partition('Database usage:\n')[2]
        return usage_block.splitlines()[0]

    def test_bcu_hours_are_the_first_usage_row_to_two_places(self):
        # The label and rounding app get uses for the app's figure.
        self.assertRegex(
            self._hours_line({'MonthlyBackendCapacityUnitHours': 12.345}),
            r'^  BCU-hours this month: +12\.35$',
        )

    def test_zero_bcu_hours_is_reported_not_placeholder(self):
        self.assertRegex(
            self._hours_line({'MonthlyBackendCapacityUnitHours': 0.0}),
            r'^  BCU-hours this month: +0\.00$',
        )

    def test_absent_bcu_hours_is_not_reported_not_zero(self):
        # Absent for a month the backend did not count per branch (all of
        # November 2026), so it must not read as no use.
        self.assertRegex(
            self._hours_line({'StorageBytes': 512}),
            r'^  BCU-hours this month: +\(not reported\)$',
        )

    def test_bundled_model_keeps_bcu_hours(self):
        """GetBranch parsed with the bundled model keeps the member,
        which botocore would otherwise drop, so the JSON form carries it
        too."""
        from awscli.botocore.loaders import create_loader
        from awscli.botocore.model import ServiceModel
        from awscli.botocore.parsers import create_parser

        model = ServiceModel(
            create_loader().load_service_model(
                'amplifygen3', 'service-2', '2025-09-18'
            ),
            'amplifygen3',
        )
        body = dict(
            GIT_BRANCH_RESPONSE,
            Backend={
                'Url': 'https://b',
                'DatabaseUsage': {'MonthlyBackendCapacityUnitHours': 7.5},
            },
        )
        body.pop('ResponseMetadata')
        parsed = create_parser('rest-json').parse(
            {
                'status_code': 200,
                'headers': {},
                'body': json.dumps(body).encode('utf-8'),
            },
            model.operation_model('GetBranch').output_shape,
        )
        self.assertEqual(
            parsed['Backend']['DatabaseUsage'],
            {'MonthlyBackendCapacityUnitHours': 7.5},
        )


# ---------------------------------------------------------------------------
# Structured output
# ---------------------------------------------------------------------------


class TestStructuredOutput(unittest.TestCase):
    def _json(self, get_return=_DEFAULT):
        rc, stdout, _, _, _ = _run(
            _make_command(),
            parsed_globals=_make_parsed_globals(output='json'),
            get_return=get_return,
        )
        return rc, json.loads(stdout)

    def test_response_is_unwrapped(self):
        # Unlike `list`, `get` emits the service's own document so a
        # caller reads the service's field names.
        rc, doc = self._json()
        self.assertEqual(rc, 0)
        self.assertIn('BranchName', doc)
        self.assertNotIn('branch', doc)

    def test_response_metadata_is_stripped(self):
        _, doc = self._json()
        self.assertNotIn('ResponseMetadata', doc)

    def test_every_service_field_survives(self):
        _, doc = self._json()
        expected = {
            k: v
            for k, v in GIT_BRANCH_RESPONSE.items()
            if k != 'ResponseMetadata'
        }
        self.assertEqual(doc, expected)

    def test_backend_url_present_in_structured_form(self):
        _, doc = self._json()
        self.assertEqual(
            doc['Backend']['Url'], 'https://abc123.data.amplify.aws'
        )

    def test_detail_block_is_not_emitted(self):
        _, stdout, _, _, _ = _run(
            _make_command(),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertNotIn('Backend URL:', stdout)


# ---------------------------------------------------------------------------
# Local rejections
# ---------------------------------------------------------------------------


class TestLocalRejections(unittest.TestCase):
    """A locally-rejectable input must cost no wire call."""

    def _assert_rejected(self, parsed_args):
        rc, _, stderr, mock_api_cls, mock_creds = _run(
            _make_command(), parsed_args=parsed_args
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mock_api_cls.return_value.get_branch.assert_not_called()
        mock_creds.assert_not_called()
        return stderr

    def test_uppercase_name_returns_252(self):
        stderr = self._assert_rejected(_make_parsed_args(name='Production'))
        self.assertIn('lowercase', stderr)

    def test_empty_name_returns_252(self):
        self._assert_rejected(_make_parsed_args(name=''))

    def test_name_with_slash_returns_252(self):
        # The unsanitized git branch name is the likeliest bad input.
        self._assert_rejected(_make_parsed_args(name='feature/login'))

    def test_invalid_env_returns_252(self):
        stderr = self._assert_rejected(_make_parsed_args(env='Bad!Env'))
        self.assertIn('--env', stderr)

    def test_name_is_validated_before_the_app_is_resolved(self):
        # The cheapest rejection wins: a bad name must not depend on
        # config-file resolution succeeding.
        rc, _, _, _, _ = _run(
            _make_command(),
            parsed_args=_make_parsed_args(name='BAD'),
            resolve_app_side_effect=ConfigError('No app name found'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)


# ---------------------------------------------------------------------------
# Failure paths
# ---------------------------------------------------------------------------


class TestFailurePaths(unittest.TestCase):
    def test_missing_branch_returns_249(self):
        rc, _, stderr, _, _ = _run(
            _make_command(),
            get_side_effect=AmplifyResourceNotFoundError(
                "Branch 'nope' not found"
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('not found', stderr)

    def test_unresolvable_app_returns_253(self):
        rc, _, _, mock_api_cls, _ = _run(
            _make_command(),
            resolve_app_side_effect=ConfigError('No app name found'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        mock_api_cls.return_value.get_branch.assert_not_called()

    def test_auth_error_returns_253_and_makes_no_api_call(self):
        rc, _, _, mock_api_cls, _ = _run(
            _make_command(),
            creds_side_effect=AuthError('Invalid credentials'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        mock_api_cls.return_value.get_branch.assert_not_called()

    def test_service_error_returns_255(self):
        rc, stdout, stderr, _, _ = _run(
            _make_command(),
            get_side_effect=AmplifyError('Failed to get branch: boom'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Failed to get branch', stderr)
        self.assertNotIn('Backend URL:', stdout)

    def test_keyboard_interrupt_returns_130(self):
        rc, _, stderr, _, _ = _run(
            _make_command(), get_side_effect=KeyboardInterrupt()
        )
        self.assertEqual(rc, 130)
        self.assertIn('Cancelled.', stderr)


# ---------------------------------------------------------------------------
# Arg table
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    def setUp(self):
        self.table = _make_command()._build_arg_table()

    def test_exposes_target_args_and_name(self):
        self.assertEqual(
            list(self.table), ['env', 'app', 'config', 'name', 'include-tags']
        )

    def test_name_is_documented_as_required(self):
        self.assertFalse(self.table['name'].required)
        self.assertTrue(self.table['name']._DOCUMENT_AS_REQUIRED)

    def test_has_no_yes_arg(self):
        # Nothing destructive happens here.
        self.assertNotIn('yes', self.table)


class TestNamePicker(unittest.TestCase):
    """Without --name the branch is picked from the environment's list,
    outside CI; in CI the missing flag is refused before any call."""

    def test_the_picked_branch_is_shown(self):
        with patch(
            f'{_MODULE}.pick_branch_name',
            return_value='feature-login',
        ) as pick:
            rc, out, _, mock_api_cls, _ = _run(
                _make_command(),
                parsed_args=_make_parsed_args(name=None),
            )
        self.assertEqual(rc, 0)
        api = mock_api_cls.return_value
        pick.assert_called_once_with(api, 'demo', 'preview', 'show')
        api.get_branch.assert_called_once_with(
            'demo',
            'preview',
            'feature-login',
        )
        self.assertIn("Branch 'feature-login'", out)

    def test_ci_without_name_is_refused_before_any_call(self):
        with (
            patch.dict('os.environ', {'CI': 'true'}),
            patch(f'{_MODULE}.pick_branch_name') as pick,
        ):
            rc, _, err, mock_api_cls, mock_creds = _run(
                _make_command(),
                parsed_args=_make_parsed_args(name=None),
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--name is required', err)
        pick.assert_not_called()
        mock_creds.assert_not_called()
        mock_api_cls.assert_not_called()


class TestIncludeTags(unittest.TestCase):
    """``--include-tags`` adds the branch's tags; without it they are not
    read."""

    def _run(self, include_tags, output=None, tags=None):
        with patch(
            f'{_MODULE}.read_tags', return_value=tags or {}
        ) as read_tags:
            rc, out, _, api_cls, _ = _run(
                _make_command(),
                parsed_args=_make_parsed_args(include_tags=include_tags),
                parsed_globals=_make_parsed_globals(output=output),
            )
        return rc, out, read_tags, api_cls.return_value

    def test_no_tags_read_without_the_flag(self):
        rc, out, read_tags, _ = self._run(include_tags=False)
        self.assertEqual(rc, 0)
        read_tags.assert_not_called()
        self.assertNotIn('Tags:', out)

    def test_tags_are_read_for_the_branch_arn(self):
        _, _, read_tags, api = self._run(include_tags=True)
        read_tags.assert_called_once_with(
            api,
            BRANCH_ARN,
            "branch 'feature-login' of environment 'preview'",
        )

    def test_json_has_the_tags_beside_the_arn(self):
        rc, out, _, _ = self._run(True, output='json', tags={'team': 'web'})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Tags'], {'team': 'web'})

    def test_text_ends_with_the_tags(self):
        rc, out, _, _ = self._run(True, tags={'team': 'web'})
        self.assertEqual(rc, 0)
        self.assertTrue(out.endswith('\n\nTags:\n  team:  web\n'), out)
