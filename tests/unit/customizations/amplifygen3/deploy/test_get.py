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
"""End-to-end tests for the combined ``aws amplifygen3 deployment get``.

``get`` ALWAYS renders a deployment-detail block (from ``GetDeployment``) and
ADDITIONALLY appends a rollout block whenever the environment leader alias
(read via ``GetAlias``) carries a ``GradualRolloutState``. The target
deployment is the ``--id`` flag value, or — when ``--id`` is omitted — the
active deployment resolved from the highest-weight ``RoutingConfig`` entry on
the leader alias.

``AmplifyApiClient`` and ``resolve_app_name`` are mocked at the command's
import site (``...deploy.get``). ``get`` rendering is exercised
against a fixed table of representative example inputs (iterated with
``subTest``); the remaining classes are example/unit tests.
"""

import io
import itertools
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.deploy.control import (
    HANDOVER,
    ROLLOUT_HANDOVER_SECONDS,
    _render_rollout,
    _rollout_json,
    rollout_wait,
)
from awscli.customizations.amplifygen3.deploy.get import (
    DeploymentGetCommand,
    _active_deployment_id,
    _is_settled,
    _render_deployment_detail,
    _render_env_vars,
    _ViewPainter,
    _WATCH_BACKSTOP_SECONDS,
    _settled_note,
)
from awscli.customizations.amplifygen3.error_category import (
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.telemetry.error_classifier import (
    Outcome,
    classify_outcome,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
    SERVICE_NOT_FOUND_RC,
)

_PATCH_ROOT = 'awscli.customizations.amplifygen3.deploy.get'
from tests.unit.customizations.amplifygen3.local_tz import (
    utc_local_tz,
)


def _make_parsed_args(
    id=None,
    app=None,
    env='Preview',
    config='amplify.jsonc',
    watch=False,
    include_tags=False,
):
    args = MagicMock()
    args.id = id
    args.app = app
    args.env = env
    args.config = config
    # Set explicitly: a bare MagicMock yields a truthy attribute for every
    # name, which would send every snapshot test down the --watch loop.
    args.watch = watch
    args.include_tags = include_tags
    return args


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    g = MagicMock()
    g.region = region
    g.endpoint_url = endpoint_url
    g.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    g.query = None
    g.color = 'off'
    return g


def _run(
    deployment=None,
    alias=None,
    deployment_side_effect=None,
    alias_side_effect=None,
    parsed_args=None,
    parsed_globals=None,
    resolved_app='my-app',
    deployments=None,
):
    cmd = DeploymentGetCommand(MagicMock())
    parsed_args = parsed_args or _make_parsed_args()
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(f'{_PATCH_ROOT}.AmplifyApiClient') as mock_client_cls,
        patch(
            f'{_PATCH_ROOT}.resolve_app_name',
            return_value=resolved_app,
        ) as mock_resolve,
    ):
        api = mock_client_cls.return_value
        if alias_side_effect is not None:
            api.get_environment_alias.side_effect = alias_side_effect
        else:
            api.get_environment_alias.return_value = (
                alias if alias is not None else {}
            )
        # ``AliasSummary`` carries no rollout fields, so the
        # command resolves the leader's NAME from ListAliases and then reads
        # the full record with GetAlias. The fixture IS that full record, so
        # both reads return it.
        api.get_alias.return_value = alias if alias is not None else {}
        api.list_deployments.return_value = deployments or []
        if deployment_side_effect is not None:
            api.get_deployment.side_effect = deployment_side_effect
        else:
            api.get_deployment.return_value = deployment or {}
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)
    return (
        rc,
        stdout.getvalue(),
        stderr.getvalue(),
        mock_client_cls,
        mock_resolve,
    )


class _FakeClock:
    """A virtual ``time`` module for the ``--watch`` loop.

    Patched onto ``get.time`` as a whole so the real module is never
    mutated. ``monotonic`` only advances when the loop ``sleep``s, which
    makes the deadline arithmetic exactly as deterministic as the sleeps
    the loop chose and keeps the tests free of real waiting. The loop
    always clamps its sleep to the deadline, so a watch that never settles
    converges on ``sleep(0)`` and then exits on the deadline check rather
    than spinning forever.
    """

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += max(seconds, 0.0)


def _repeating(values):
    """Return a ``side_effect`` yielding ``values``, then the last one forever.

    A watch makes an unspecified number of reads -- one more or one fewer
    than a test scripted is not what the test is asserting -- so running off
    the end of the list must not raise ``StopIteration``.
    """
    remaining = list(values)

    def side_effect(*args, **kwargs):
        if len(remaining) > 1:
            return remaining.pop(0)
        return remaining[0]

    return side_effect


def _run_watch(
    aliases,
    deployments,
    parsed_args=None,
    parsed_globals=None,
    read_side_effect=None,
    listed=None,
):
    """Drive ``--watch`` over scripted ``(alias, deployment)`` reads.

    ``aliases`` / ``deployments`` are per-pass values; the last entry repeats
    once the script runs out. ``read_side_effect`` overrides
    ``get_deployment`` entirely (to inject a transient error mid-watch).
    """
    cmd = DeploymentGetCommand(MagicMock())
    parsed_args = parsed_args or _make_parsed_args(watch=True)
    parsed_globals = parsed_globals or _make_parsed_globals()
    clock = _FakeClock()

    with (
        patch(f'{_PATCH_ROOT}.AmplifyApiClient') as mock_client_cls,
        patch(
            f'{_PATCH_ROOT}.resolve_app_name',
            return_value='my-app',
        ),
        patch(
            f'{_PATCH_ROOT}.time',
            clock,
        ),
    ):
        api = mock_client_cls.return_value
        api.get_environment_alias.side_effect = _repeating(
            [{'AliasName': 'preview'}]
        )
        api.get_alias.side_effect = _repeating(aliases)
        api.list_deployments.return_value = listed or []
        if read_side_effect is not None:
            api.get_deployment.side_effect = read_side_effect
        else:
            api.get_deployment.side_effect = _repeating(deployments)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)
    return rc, stdout.getvalue(), stderr.getvalue(), clock, api


_DEPLOYMENT = {
    'AppName': 'my-app',
    'DeploymentId': 'd-canary456',
    'EnvironmentName': 'Preview',
    'Status': 'SUCCEEDED',
    'DomainName': 'https://d-canary456.my-app.example.com',
    'CreatedAt': '2025-09-18T14:32:10Z',
    'SourceConfig': {'GitSource': {'CommitId': 'a1b2c3d'}},
}

# A leader alias whose highest-weight routing entry is the canary deployment.
_ALIAS_WITH_ROUTING = {
    'AliasName': 'preview',
    'RoutingConfig': [
        {'DeploymentId': 'd-stable123', 'Weight': 90},
        {'DeploymentId': 'd-canary456', 'Weight': 10},
    ],
}

_ROLLOUT_STATUS = {
    'Status': 'IN_PROGRESS',
    'CurrentStageIndex': 1,
    'Schedule': [
        {'Weight': 5, 'EffectiveAt': '2025-09-18T14:30:00Z'},
        {'Weight': 10, 'EffectiveAt': '2025-09-18T14:32:10Z'},
        {'Weight': 50, 'EffectiveAt': '2025-09-18T14:47:10Z'},
    ],
    'StartedAt': '2025-09-18T14:32:10Z',
}

_ALIAS_WITH_ROLLOUT = {
    'AliasName': 'preview',
    'RoutingConfig': [{'DeploymentId': 'd-canary456', 'Weight': 100}],
    'GradualRolloutConfig': {
        'PresetConfig': {'Preset': 'CANARY_10_PERCENT_15_MINUTES'},
    },
    'GradualRolloutState': _ROLLOUT_STATUS,
}


# ---------------------------------------------------------------------------
# Deployment-detail block (always rendered)
# ---------------------------------------------------------------------------


class TestDeploymentDetailBlock(unittest.TestCase):
    def test_returns_rc_0(self):
        rc, _, stderr, _, _ = _run(
            deployment=_DEPLOYMENT,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, '')

    def test_renders_required_detail_fields(self):
        with utc_local_tz():
            _, stdout, _, _, _ = _run(
                deployment=_DEPLOYMENT,
                parsed_args=_make_parsed_args(id='d-canary456'),
            )
        self.assertIn('Deployment', stdout)
        self.assertIn('d-canary456', stdout)
        self.assertIn('SUCCEEDED', stdout)
        self.assertIn('2025-09-18 14:32 UTC', stdout)
        self.assertIn('a1b2c3d', stdout)
        self.assertIn('https://d-canary456.my-app.example.com', stdout)

    def test_commit_line_omitted_when_no_git_source(self):
        # The Commit line is omitted when the deployment
        # has no SourceConfig.GitSource.
        no_git = dict(_DEPLOYMENT)
        no_git.pop('SourceConfig')
        _, stdout, _, _, _ = _run(
            deployment=no_git,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertNotIn('Commit:', stdout)
        # The rest of the block still renders.
        self.assertIn('d-canary456', stdout)
        self.assertIn('SUCCEEDED', stdout)

    def test_omits_deployment_url_row_when_deployment_has_no_domain(self):
        collapsed = dict(
            _DEPLOYMENT,
            Status='CANCELLED',
            StatusReasonCode='COLLAPSED',
            DomainName='',
        )
        absent = dict(collapsed)
        absent.pop('DomainName')
        for case, deployment in (('empty', collapsed), ('absent', absent)):
            with self.subTest(domain=case):
                _, stdout, _, _, _ = _run(
                    deployment=deployment,
                    parsed_args=_make_parsed_args(id='d-canary456'),
                )
                self.assertNotIn('Deployment URL', stdout)
                self.assertIn('COLLAPSED', stdout)

    def test_no_rollout_block_when_status_absent(self):
        # Alias carries routing but no GradualRolloutState -> detail only.
        _, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(),
        )
        self.assertIn('Deployment', stdout)
        self.assertNotIn('Rollout', stdout)


# ---------------------------------------------------------------------------
# Env-var block (rendered only when GetDeployment returns env vars)
# ---------------------------------------------------------------------------

_ENV_VARS = [
    {
        'Key': 'BACKEND_QUEUE_URL',
        'Value': 'https://sqs.us-east-1.amazonaws.com/1234/q',
        'Type': 'PLAINTEXT',
    },
    {'Key': 'API_TOKEN', 'Type': 'SENSITIVE'},
]


class TestDeploymentEnvVarBlock(unittest.TestCase):
    """``GetDeployment`` returns the merged customer + binding env vars
    (``EnvVarOutput``: ``Key`` / ``Value`` / ``Type``, ``Value`` absent
    for SENSITIVE). The text view renders them as aligned
    ``KEY = VALUE`` lines with SENSITIVE values masked. There is no
    source attribution on the wire, so no Source column is rendered.
    """

    def _run_with_env_vars(self, entries):
        deployment = dict(_DEPLOYMENT)
        deployment['EnvironmentVariables'] = entries
        _, stdout, _, _, _ = _run(
            deployment=deployment,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        return stdout

    def test_block_omitted_when_env_vars_absent(self):
        _, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertNotIn('Environment variables', stdout)

    def test_block_omitted_when_env_vars_empty(self):
        stdout = self._run_with_env_vars([])
        self.assertNotIn('Environment variables', stdout)

    def test_block_omitted_when_env_vars_none(self):
        stdout = self._run_with_env_vars(None)
        self.assertNotIn('Environment variables', stdout)

    def test_block_renders_heading_and_aligned_values(self):
        stdout = self._run_with_env_vars(_ENV_VARS)
        self.assertIn('Environment variables\n', stdout)
        self.assertIn(
            '  BACKEND_QUEUE_URL = '
            'https://sqs.us-east-1.amazonaws.com/1234/q\n',
            stdout,
        )
        self.assertIn('  API_TOKEN         = ******** (SENSITIVE)\n', stdout)

    def test_block_follows_the_deployment_detail_block(self):
        stdout = self._run_with_env_vars(_ENV_VARS)
        self.assertLess(
            stdout.index('Deployment id'),
            stdout.index('Environment variables'),
        )

    def test_no_source_column_is_rendered(self):
        stdout = self._run_with_env_vars(_ENV_VARS)
        self.assertNotIn('Source', stdout)

    def test_sensitive_value_never_leaks(self):
        stdout = self._run_with_env_vars(
            [
                {
                    'Key': 'API_TOKEN',
                    'Value': 'super-secret',
                    'Type': 'SENSITIVE',
                },
            ]
        )
        self.assertNotIn('super-secret', stdout)
        self.assertIn('  API_TOKEN = ******** (SENSITIVE)\n', stdout)

    def test_renderer_returns_empty_string_without_env_vars(self):
        self.assertEqual(_render_env_vars(_DEPLOYMENT), '')

    def test_renderer_block_ends_with_a_single_newline(self):
        deployment = dict(_DEPLOYMENT)
        deployment['EnvironmentVariables'] = _ENV_VARS
        block = _render_env_vars(deployment)
        self.assertTrue(block.endswith('\n'))
        self.assertFalse(block.endswith('\n\n'))

    def test_json_output_passes_env_vars_through_verbatim(self):
        deployment = dict(_DEPLOYMENT)
        deployment['EnvironmentVariables'] = _ENV_VARS
        rc, stdout, _, _, _ = _run(
            deployment=deployment,
            parsed_args=_make_parsed_args(id='d-canary456'),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['EnvironmentVariables'], _ENV_VARS)
        # No text-mode rendering leaks into JSON.
        self.assertNotIn('SENSITIVE)', stdout)


# ---------------------------------------------------------------------------
# Status reason, migrations block, and the failure hint
# ---------------------------------------------------------------------------

_MIGRATION_REASON = (
    'Migration 20261029221030_bad failed at line 1: syntax error at or '
    'near "tabel" (SQLSTATE 42601).'
)

_FAILED_MIGRATION = dict(
    _DEPLOYMENT,
    Status='FAILED',
    StatusReason=_MIGRATION_REASON,
    StatusReasonCode='MIGRATION_FAILED',
    Steps={
        'Migration': {
            'Status': 'FAILED',
            'AppliedMigrationNames': ['20261020_a', '20261021_b'],
        }
    },
)

_HINT = (
    'Next:\n'
    '  See the full deployment log:\n'
    '    aws amplifygen3 logs get --log-type deployment --deployment-id '
    'd-canary456 --app my-app --env Preview\n'
)


class TestStatusReasonRows(unittest.TestCase):
    def test_reason_code_and_reason_follow_the_status(self):
        block = _render_deployment_detail(_FAILED_MIGRATION)
        lines = block.splitlines()
        status = next(i for i, l in enumerate(lines) if 'Status:' in l)
        self.assertEqual(
            lines[status + 1].split(),
            ['Reason', 'code:', 'MIGRATION_FAILED'],
        )
        self.assertTrue(lines[status + 2].strip().startswith('Reason:'))
        self.assertIn(_MIGRATION_REASON, lines[status + 2])

    def test_rows_aligned_with_the_rest_of_the_block(self):
        block = _render_deployment_detail(_FAILED_MIGRATION)
        # Every value starts in the same column, the new rows included.
        starts = {
            len(line) - len(line.split(':', 1)[1].lstrip())
            for line in block.splitlines()[1:]
            if line.split(':', 1)[1].strip()
        }
        self.assertEqual(len(starts), 1, block)

    def test_multi_line_reason_continues_in_the_value_column(self):
        failed = dict(
            _DEPLOYMENT,
            Status='FAILED',
            StatusReason='npm ERR! code 1\nnpm ERR! path /app',
        )
        lines = _render_deployment_detail(failed).splitlines()
        reason = next(i for i, l in enumerate(lines) if 'Reason:' in l)
        value_column = lines[reason].index('npm')
        self.assertEqual(lines[reason + 1].index('npm'), value_column)
        self.assertEqual(lines[reason + 1][:value_column].strip(), '')
        self.assertTrue(lines[reason + 2].strip().startswith('CreatedAt:'))

    def test_rows_omitted_when_the_service_returns_none(self):
        block = _render_deployment_detail(_DEPLOYMENT)
        self.assertNotIn('Reason', block)

    def test_shows_the_branch_the_deployment_ran_against(self):
        deployment = dict(
            _DEPLOYMENT,
            Branch={
                'BranchName': 'source-upload',
                'BranchArn': (
                    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
                    'environment/preview/branch/source-upload'
                ),
            },
        )
        block = _render_deployment_detail(deployment)
        self.assertRegex(block, r'\n  Branch: +source-upload\n')

    def test_branch_row_omitted_without_a_branch(self):
        # A frontend-only deployment, or one whose branch does not exist
        # yet, has no Branch.
        block = _render_deployment_detail(_DEPLOYMENT)
        self.assertNotIn('Branch:', block)


class TestMigrationsBlock(unittest.TestCase):
    def test_block_omitted_without_migration_execution(self):
        _, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertNotIn('Migrations', stdout)

    def test_applied_names_one_per_line_and_none_for_skipped(self):
        _, stdout, _, _, _ = _run(
            deployment=_FAILED_MIGRATION,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        block = stdout[stdout.index('Migrations\n') :].split('\n\n')[0]
        self.assertEqual(
            block.splitlines(),
            [
                'Migrations',
                '  Status:   FAILED',
                '  Applied:  20261020_a',
                '            20261021_b',
                '  Skipped:  -',
            ],
        )

    def test_succeeded_with_skipped_names(self):
        deployment = dict(
            _DEPLOYMENT,
            Steps={
                'Migration': {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20261022_c'],
                    'SkippedMigrationNames': ['20261020_a', '20261021_b'],
                }
            },
        )
        _, stdout, _, _, _ = _run(
            deployment=deployment,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertIn('  Status:   SUCCEEDED\n', stdout)
        self.assertIn('  Applied:  20261022_c\n', stdout)
        self.assertIn(
            '  Skipped:  20261020_a\n            20261021_b\n',
            stdout,
        )
        self.assertNotIn('See the full deployment log', stdout)

    def test_the_reason_is_the_deployment_one_shown_once(self):
        _, stdout, _, _, _ = _run(
            deployment=_FAILED_MIGRATION,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertEqual(stdout.count(_MIGRATION_REASON), 1)
        self.assertNotIn('Reason', stdout[stdout.index('Migrations') :])

    def test_the_old_migration_execution_field_is_not_rendered(self):
        deployment = dict(
            _DEPLOYMENT,
            MigrationExecution={
                'Status': 'SUCCEEDED',
                'AppliedMigrationNames': ['20261022_c'],
            },
        )
        _, stdout, _, _, _ = _run(
            deployment=deployment,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertNotIn('Migrations', stdout)

    def test_migration_reason_inside_the_deployment_reason_not_repeated(self):
        wrapped = dict(
            _FAILED_MIGRATION,
            StatusReason='Database migration failed: ' + _MIGRATION_REASON,
        )
        _, stdout, _, _, _ = _run(
            deployment=wrapped,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertEqual(stdout.count(_MIGRATION_REASON), 1)

    def test_block_sits_between_detail_and_env_vars(self):
        deployment = dict(_FAILED_MIGRATION, EnvironmentVariables=_ENV_VARS)
        _, stdout, _, _, _ = _run(
            deployment=deployment,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertLess(
            stdout.index('Deployment URL'), stdout.index('Migrations')
        )
        self.assertLess(
            stdout.index('Migrations'),
            stdout.index('Environment variables'),
        )

    def test_a_blank_line_sets_each_section_apart(self):
        # As app get, env get and branch get do.
        deployment = dict(_FAILED_MIGRATION, EnvironmentVariables=_ENV_VARS)
        _, stdout, _, _, _ = _run(
            deployment=deployment,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertIn('\n\nMigrations\n', stdout)
        self.assertIn('\n\nEnvironment variables\n', stdout)
        self.assertNotIn('\n\n\n', stdout)


class TestFailureHint(unittest.TestCase):
    def test_failed_deployment_ends_with_the_logs_command(self):
        rc, stdout, stderr, _, _ = _run(
            deployment=_FAILED_MIGRATION,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertEqual(rc, 0)
        self.assertTrue(stdout.endswith('\n\n' + _HINT), stdout)
        self.assertEqual(stderr, '')

    def test_hint_uses_the_resolved_app_and_the_env_flag(self):
        _, stdout, _, _, _ = _run(
            deployment=dict(_FAILED_MIGRATION, EnvironmentName='staging'),
            parsed_args=_make_parsed_args(id='d-canary456', env='staging'),
            resolved_app='shop',
        )
        self.assertIn(
            '--deployment-id d-canary456 --app shop --env staging\n',
            stdout,
        )

    def test_hint_quotes_values_the_shell_would_split(self):
        _, stdout, _, _, _ = _run(
            deployment=_FAILED_MIGRATION,
            parsed_args=_make_parsed_args(id='d-canary456'),
            resolved_app='my shop',
        )
        self.assertIn("--app 'my shop' --env Preview\n", stdout)

    def test_no_hint_unless_failed(self):
        for status in ('SUCCEEDED', 'IN_PROGRESS', 'CANCELLED', 'EXPIRED'):
            with self.subTest(status=status):
                _, stdout, _, _, _ = _run(
                    deployment=dict(_DEPLOYMENT, Status=status),
                    parsed_args=_make_parsed_args(id='d-canary456'),
                )
                self.assertNotIn('See the full deployment log', stdout)

    def test_json_output_is_the_service_record_without_the_hint(self):
        _, stdout, _, _, _ = _run(
            deployment=_FAILED_MIGRATION,
            parsed_args=_make_parsed_args(id='d-canary456'),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(json.loads(stdout), _FAILED_MIGRATION)
        self.assertNotIn('See the full deployment log', stdout)

    def test_failed_watch_writes_the_hint_after_the_cross_line(self):
        rc, stdout, stderr, _, _ = _run_watch(
            aliases=[_ALIAS_WITH_ROUTING],
            deployments=[_FAILED_MIGRATION],
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Reason code:     MIGRATION_FAILED', stdout)
        self.assertNotIn('See the full deployment log', stdout)
        self.assertLess(
            stderr.index('\u2717'), stderr.index('See the full deployment log')
        )
        self.assertTrue(stderr.endswith(_HINT), stderr)


# ---------------------------------------------------------------------------
# Target-deployment resolution (--id vs active deployment)
# ---------------------------------------------------------------------------


class TestDeploymentResolution(unittest.TestCase):
    def test_active_deployment_id_picks_highest_weight(self):
        self.assertEqual(
            _active_deployment_id(_ALIAS_WITH_ROUTING),
            'd-stable123',
        )

    def test_active_deployment_id_none_when_no_routing(self):
        self.assertIsNone(_active_deployment_id({}))
        self.assertIsNone(_active_deployment_id({'RoutingConfig': []}))

    def test_explicit_id_overrides_active_resolution(self):
        # --id wins even when the alias routing points elsewhere.
        _, _, _, mock_client_cls, _ = _run(
            deployment=_DEPLOYMENT,
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(id='d-explicit'),
        )
        api = mock_client_cls.return_value
        api.get_deployment.assert_called_once_with(
            'my-app',
            'Preview',
            'd-explicit',
        )

    def test_active_deployment_used_when_id_omitted(self):
        _, _, _, mock_client_cls, _ = _run(
            deployment=_DEPLOYMENT,
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(id=None),
        )
        api = mock_client_cls.return_value
        # Highest-weight routing entry (d-stable123, weight 90).
        api.get_deployment.assert_called_once_with(
            'my-app',
            'Preview',
            'd-stable123',
        )

    def test_unresolvable_deployment_exits_one(self):
        # get 6: no --id, no active deployment on the leader alias, and no
        # deployment in the environment at all.
        rc, stdout, stderr, _, _ = _run(
            alias={'AliasName': 'preview'},
            parsed_args=_make_parsed_args(id=None),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('No deployment to show', stderr)
        self.assertEqual(stdout, '')

    def test_with_nothing_routed_the_newest_deployment_is_shown(self):
        # Nothing is routed to any deployment before one first succeeds.
        from datetime import datetime, timezone

        rc, _, stderr, mock_client_cls, _ = _run(
            deployment=_DEPLOYMENT,
            alias={'AliasName': 'preview'},
            parsed_args=_make_parsed_args(id=None),
            deployments=[
                {
                    'DeploymentId': 'd-older',
                    'CreatedAt': datetime(2026, 11, 1, tzinfo=timezone.utc),
                },
                {
                    'DeploymentId': 'd-newest',
                    'CreatedAt': datetime(2026, 11, 12, tzinfo=timezone.utc),
                },
                {'DeploymentId': 'd-undated'},
            ],
        )
        self.assertEqual(rc, 0)
        api = mock_client_cls.return_value
        api.list_deployments.assert_called_once_with(
            'my-app', environment='Preview'
        )
        api.get_deployment.assert_called_once_with(
            'my-app', 'Preview', 'd-newest'
        )
        self.assertIn(
            "No deployment is routed in 'Preview'; showing its newest, d-newest.",
            stderr,
        )

    def test_a_routed_deployment_is_not_replaced_by_the_newest(self):
        _, _, stderr, mock_client_cls, _ = _run(
            deployment=_DEPLOYMENT,
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(id=None),
        )
        mock_client_cls.return_value.list_deployments.assert_not_called()
        self.assertNotIn('is routed', stderr)

    def test_json_marks_the_newest_deployment_as_not_serving(self):
        from datetime import datetime, timezone

        newest = [
            {
                'DeploymentId': 'd-newest',
                'CreatedAt': datetime(2026, 11, 12, tzinfo=timezone.utc),
            }
        ]
        _, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            alias={'AliasName': 'preview'},
            parsed_args=_make_parsed_args(id=None),
            parsed_globals=_make_parsed_globals(output='json'),
            deployments=newest,
        )
        self.assertIs(json.loads(stdout)['Active'], False)
        _, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(id=None),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertNotIn('Active', json.loads(stdout))

    def test_a_watch_with_nothing_routed_says_which_deployment_once(self):
        from datetime import datetime, timezone

        rc, _, stderr, _, api = _run_watch(
            aliases=[{'AliasName': 'preview'}],
            deployments=[
                dict(_DEPLOYMENT, Status='IN_PROGRESS'),
                dict(_DEPLOYMENT, Status='IN_PROGRESS'),
                dict(_DEPLOYMENT, Status='SUCCEEDED'),
            ],
            parsed_args=_make_parsed_args(id=None, watch=True),
            listed=[
                {
                    'DeploymentId': 'd-newest',
                    'CreatedAt': datetime(2026, 11, 12, tzinfo=timezone.utc),
                }
            ],
        )
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(api.get_deployment.call_count, 3)
        self.assertEqual(
            stderr.count("No deployment is routed in 'Preview'"), 1
        )

    def test_an_id_of_another_environment_is_not_found(self):
        # GetDeployment answers for another environment's id too; showing
        # it under --env would report another environment's deployment.
        rc, stdout, stderr, _, _ = _run(
            deployment=dict(_DEPLOYMENT, EnvironmentName='production'),
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(id='d-explicit'),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(
            "Deployment 'd-explicit' was not found in environment "
            "'Preview' of app 'my-app'. It is a deployment of environment "
            "'production'.",
            stderr,
        )
        # The hint names the environment the deployment belongs to.
        self.assertIn('deployment list --env production', stderr)
        self.assertEqual(stdout, '')

    def test_an_id_of_another_environment_prints_no_json(self):
        rc, stdout, _, _, _ = _run(
            deployment=dict(_DEPLOYMENT, EnvironmentName='production'),
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(id='d-explicit'),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertEqual(stdout, '')

    def test_the_served_deployment_is_shown_whatever_its_environment(self):
        # Without --id the id comes from the alias. An earlier promote may
        # have left it serving another environment's build: show it.
        rc, _, _, _, _ = _run(
            deployment=dict(_DEPLOYMENT, EnvironmentName='production'),
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(id=None),
        )
        self.assertEqual(rc, 0)

    def test_alias_read_once_by_app_and_environment(self):
        _, _, _, mock_client_cls, _ = _run(
            deployment=_DEPLOYMENT,
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(id='d-x', env='Production'),
        )
        api = mock_client_cls.return_value
        # Resolved by (app, environment) and matched by Type; the
        # environment is passed verbatim (no name rebuilding).
        api.get_environment_alias.assert_called_once_with(
            'my-app',
            'Production',
        )


# ---------------------------------------------------------------------------
# Rollout block (appended when a rollout is in progress)
# ---------------------------------------------------------------------------


class TestRolloutBlock(unittest.TestCase):
    def test_rollout_block_appended_when_status_present(self):
        _, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            alias=_ALIAS_WITH_ROLLOUT,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertIn('Deployment', stdout)
        self.assertIn('Rollout', stdout)
        self.assertIn('canary-10pct-15m', stdout)  # Strategy reverse-map
        self.assertIn('Stage:', stdout)
        self.assertIn('2 of 3', stdout)
        self.assertIn('canary: 10%  |  stable: 90%', stdout)
        # IN_PROGRESS renders as 'advancing' and must NOT fall back to
        # 'UNKNOWN' (the bug this test guards against).
        self.assertIn('advancing', stdout)
        self.assertNotIn('UNKNOWN', stdout)

    def test_terminal_state_renders_literal_state(self):
        # A COMPLETED / STOPPED status renders the literal state string in
        # the Status line, never the 'UNKNOWN' fallback.
        for terminal in ('COMPLETED', 'STOPPED'):
            status = dict(_ROLLOUT_STATUS)
            status['Status'] = terminal
            alias = dict(_ALIAS_WITH_ROLLOUT)
            alias['GradualRolloutState'] = status
            _, stdout, _, _, _ = _run(
                deployment=_DEPLOYMENT,
                alias=alias,
                parsed_args=_make_parsed_args(id='d-canary456'),
            )
            self.assertIn(f'Status:          {terminal}', stdout)
            self.assertNotIn('UNKNOWN', stdout)
            self.assertNotIn('advancing', stdout)

    def test_next_advance_omitted_on_final_stage(self):
        # Final stage: CurrentStageIndex == len(Schedule) - 1.
        final = dict(_ROLLOUT_STATUS)
        final['CurrentStageIndex'] = 2  # last of 3
        alias = dict(_ALIAS_WITH_ROLLOUT)
        alias['GradualRolloutState'] = final
        _, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            alias=alias,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertIn('Rollout', stdout)
        self.assertNotIn('Next advance', stdout)

    def test_next_advance_future_renders_in_prefix(self):
        from datetime import datetime, timezone

        # CurrentStageIndex 1 -> next stage index 2, EffectiveAt 14:47:10Z.
        status = dict(_ROLLOUT_STATUS)
        status['CurrentStageIndex'] = 1
        now = datetime(2025, 9, 18, 14, 40, 0, tzinfo=timezone.utc)
        out = _render_rollout(status, _ALIAS_WITH_ROLLOUT, now=now)
        self.assertIn('Next advance:    in ', out)
        self.assertNotIn('overdue', out)

    def test_next_advance_overdue_renders_overdue_prefix(self):
        from datetime import datetime, timezone

        # now is AFTER the next stage's EffectiveAt (14:47:10Z) -> overdue.
        status = dict(_ROLLOUT_STATUS)
        status['CurrentStageIndex'] = 1
        now = datetime(2025, 9, 18, 15, 0, 0, tzinfo=timezone.utc)
        out = _render_rollout(status, _ALIAS_WITH_ROLLOUT, now=now)
        self.assertIn('Next advance:    overdue by ', out)
        # Never the misleading future form for a past timestamp.
        self.assertNotIn('advance:    in ', out)

    def _render(self, alias, now):
        return _render_rollout(alias['GradualRolloutState'], alias, now=now)

    def test_a_rollout_in_progress_shows_the_stage_split(self):
        # The alias routing reads stable 100 / canary 0 throughout a
        # rollout, so the stage weight stays the source of the split.
        now = datetime(2026, 11, 6, 23, 35, 52, tzinfo=timezone.utc)
        out = self._render(_rollout_alias(_CANARY_ID, _STABLE_ID), now)
        self.assertIn('canary: 10%  |  stable: 90%', out)
        self.assertIn('Status:          advancing', out)
        self.assertIn('Elapsed:         1m0s', out)
        self.assertIn('Next advance:    in 4m0s', out)
        self.assertIn('As of:', out)
        self.assertNotIn('Ended', out)

    def test_an_aborted_rollout_shows_traffic_back_on_stable(self):
        with utc_local_tz():
            out = self._render(_ABORTED, _ENDED_LATER)
        # The stage it was stopped at, as the service keeps it.
        self.assertIn('Stage:           1 of 2', out)
        self.assertIn('canary: 0%  |  stable: 100%', out)
        self.assertIn('Status:          CANCELLED', out)
        # StartedAt to EndedAt, not to now.
        self.assertIn('Elapsed:         0m8s', out)
        self.assertIn('Ended:           2026-11-06 23:35 UTC', out)
        self.assertNotIn('Next advance', out)
        self.assertNotIn('As of:', out)

    def test_a_promote_after_an_abort_shows_the_promoted_routing(self):
        # The service leaves the CANCELLED record as it was and routes the
        # alias to the promoted canary.
        promoted = dict(
            _ABORTED,
            RoutingConfig=[{'DeploymentId': _CANARY_ID, 'Weight': 100}],
        )
        out = self._render(promoted, _ENDED_LATER)
        self.assertIn('canary: 100%  |  stable: 0%', out)
        self.assertIn('Status:          CANCELLED', out)
        self.assertIn('Elapsed:         0m8s', out)

    def test_a_completed_rollout_shows_all_traffic_on_the_canary(self):
        out = self._render(_CANARY_DONE, _ENDED_LATER)
        self.assertIn('Stage:           2 of 2', out)
        self.assertIn('canary: 100%  |  stable: 0%', out)
        self.assertIn('Status:          COMPLETED', out)
        self.assertIn('Elapsed:         5m0s', out)
        self.assertNotIn('Next advance', out)
        self.assertNotIn('As of:', out)

    def test_a_rollback_after_completion_shows_traffic_on_stable(self):
        rolled_back = dict(
            _CANARY_DONE,
            RoutingConfig=[{'DeploymentId': _STABLE_ID, 'Weight': 100}],
        )
        out = self._render(rolled_back, _ENDED_LATER)
        self.assertIn('canary: 0%  |  stable: 100%', out)

    def test_an_ended_rollout_routed_elsewhere_shows_no_split(self):
        # Another deployment promoted since: neither the canary nor the
        # stable serves, and the deployment block above names the one
        # that does.
        promoted = dict(
            _ABORTED,
            RoutingConfig=[{'DeploymentId': _QUEUED_ID, 'Weight': 100}],
        )
        out = self._render(promoted, _ENDED_LATER)
        self.assertNotIn('Traffic split', out)
        self.assertIn(f'Canary:          {_CANARY_ID}', out)
        self.assertIn(f'Stable:          {_STABLE_ID}', out)
        self.assertIn('Status:          CANCELLED', out)

    def test_an_ended_rollout_without_routing_shows_no_split(self):
        unrouted = dict(_ABORTED)
        del unrouted['RoutingConfig']
        self.assertNotIn('Traffic split', self._render(unrouted, _ENDED_LATER))

    def test_an_ended_rollout_reads_the_same_later(self):
        self.assertEqual(
            self._render(_ABORTED, _ENDED_LATER),
            self._render(_ABORTED, _ENDED_LATER + timedelta(days=3)),
        )

    def test_an_ended_rollout_without_ended_at_shows_no_elapsed(self):
        # Without EndedAt there is no fixed duration, and one measured to
        # now would keep growing.
        alias = _rollout_alias(_CANARY_ID, _STABLE_ID, status='CANCELLED')
        out = self._render(alias, _ENDED_LATER)
        self.assertIn('canary: 0%  |  stable: 100%', out)
        self.assertNotIn('Elapsed', out)
        self.assertNotIn('Ended', out)
        self.assertNotIn('As of:', out)

    def test_never_renders_paused_status(self):
        _, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            alias=_ALIAS_WITH_ROLLOUT,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertNotIn('PAUSED', stdout.upper())


# ---------------------------------------------------------------------------
# JSON output
# ---------------------------------------------------------------------------


class TestJsonOutput(unittest.TestCase):
    def test_deployment_only_when_no_rollout(self):
        rc, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['DeploymentId'], 'd-canary456')
        self.assertNotIn('Rollout', payload)

    def test_rollout_fields_included_when_present(self):
        rc, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            alias=_ALIAS_WITH_ROLLOUT,
            parsed_args=_make_parsed_args(id='d-canary456'),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['DeploymentId'], 'd-canary456')
        rollout = payload['Rollout']
        self.assertEqual(rollout['GradualRolloutState'], 'IN_PROGRESS')
        self.assertEqual(rollout['CurrentStageIndex'], 1)
        self.assertEqual(
            [s['Weight'] for s in rollout['Schedule']],
            [5, 10, 50],
        )

    def test_response_metadata_stripped(self):
        dep = dict(_DEPLOYMENT)
        dep['ResponseMetadata'] = {'RequestId': 'abc'}
        _, stdout, _, _, _ = _run(
            deployment=dep,
            parsed_args=_make_parsed_args(id='d-canary456'),
            parsed_globals=_make_parsed_globals(output='json'),
        )
        payload = json.loads(stdout)
        self.assertNotIn('ResponseMetadata', payload)


# ---------------------------------------------------------------------------
# Client wiring / app resolution / errors
# ---------------------------------------------------------------------------


class TestClientWiringAndErrors(unittest.TestCase):
    def test_passes_region_and_endpoint(self):
        globals_ = _make_parsed_globals(
            region='eu-west-1',
            endpoint_url='https://example.invalid',
        )
        _, _, _, mock_client_cls, _ = _run(
            deployment=_DEPLOYMENT,
            parsed_args=_make_parsed_args(id='d-x'),
            parsed_globals=globals_,
        )
        _, kwargs = mock_client_cls.call_args
        self.assertEqual(kwargs.get('region_name'), 'eu-west-1')
        self.assertEqual(
            kwargs.get('endpoint_url'),
            'https://example.invalid',
        )

    def test_resolve_called_with_app_and_config(self):
        args = _make_parsed_args(
            id='d-x',
            app='explicit',
            config='custom.jsonc',
        )
        _, _, _, _, mock_resolve = _run(
            deployment=_DEPLOYMENT,
            parsed_args=args,
        )
        mock_resolve.assert_called_once_with('explicit', 'custom.jsonc')

    def test_get_deployment_error_exits_one(self):
        rc, stdout, stderr, _, _ = _run(
            alias=_ALIAS_WITH_ROUTING,
            deployment_side_effect=AmplifyError(
                'Failed to get deployment: 404'
            ),
            parsed_args=_make_parsed_args(id='d-x'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Failed to get deployment', stderr)

    def test_alias_lookup_error_exits_one(self):
        rc, _, stderr, _, _ = _run(
            alias_side_effect=AmplifyError('Failed to list aliases: boom'),
            parsed_args=_make_parsed_args(id='d-x'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Failed to list aliases', stderr)


# ---------------------------------------------------------------------------
# Arg-table shape (--id flag, -p/-c/-e aliases)
# ---------------------------------------------------------------------------


class TestArgTable(unittest.TestCase):
    def _parse(self, *argv):
        import argparse

        cmd = DeploymentGetCommand(MagicMock())
        parser = argparse.ArgumentParser()
        for arg in cmd.arg_table.values():
            arg.add_to_parser(parser)
        return parser.parse_args(list(argv))

    def test_id_is_optional_flag(self):
        ns = self._parse('--app', 'my-app')
        self.assertIsNone(ns.id)
        self.assertEqual(ns.app, 'my-app')

    def test_id_flag_and_short_aliases(self):
        ns = self._parse(
            '--id',
            'd-abc',
            '-a',
            'my-app',
            '-c',
            'custom/amplify.jsonc',
            '-e',
            'Production',
        )
        self.assertEqual(ns.id, 'd-abc')
        self.assertEqual(ns.app, 'my-app')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')
        self.assertEqual(ns.env, 'Production')

    def test_env_defaults_to_preview(self):
        ns = self._parse('--id', 'd-abc')
        self.assertEqual(ns.env, 'preview')
        self.assertEqual(ns.config, 'amplify.jsonc')

    def test_watch_is_an_off_by_default_store_true_flag(self):
        self.assertFalse(self._parse('--id', 'd-abc').watch)
        self.assertIs(self._parse('--id', 'd-abc', '--watch').watch, True)

    def test_no_timeout_flag(self):
        # The backstop is derived from the rollout's schedule, so there is
        # nothing for a caller to configure and no flag to configure it with.
        arg_table = DeploymentGetCommand(MagicMock()).arg_table
        self.assertNotIn('timeout', arg_table)
        with patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit):
                self._parse('--watch', '--timeout', '5m')


# ---------------------------------------------------------------------------
# Snapshot marker: the rollout block dates its clock-derived values
# ---------------------------------------------------------------------------


class TestSnapshotMarker(unittest.TestCase):
    def test_as_of_line_dates_the_time_relative_values(self):
        from datetime import datetime, timezone

        now = datetime(2025, 9, 18, 14, 40, 0, tzinfo=timezone.utc)
        out = _render_rollout(_ROLLOUT_STATUS, _ALIAS_WITH_ROLLOUT, now=now)
        self.assertIn('Elapsed:', out)
        # The marker carries seconds: it dates a value that changes by the
        # second, so minute precision would not say how stale it is.
        self.assertRegex(out, r'As of:\s+\d{4}-\d\d-\d\d \d\d:\d\d:\d\d')
        self.assertIn('(pass --watch to follow)', out)

    def test_snapshot_hint_dropped_when_already_watching(self):
        # A watch IS the refresh, so telling the reader to pass --watch is
        # noise; the timestamp itself still renders, since it is what shows
        # the view advancing.
        from datetime import datetime, timezone

        now = datetime(2025, 9, 18, 14, 40, 0, tzinfo=timezone.utc)
        out = _render_rollout(
            _ROLLOUT_STATUS,
            _ALIAS_WITH_ROLLOUT,
            now=now,
            snapshot_hint=False,
        )
        self.assertIn('As of:', out)
        self.assertNotIn('--watch', out)

    def test_as_of_omitted_when_no_clock_derived_line_rendered(self):
        # Unparseable StartedAt / EffectiveAt suppress both Elapsed and Next
        # advance, leaving the marker nothing to date.
        status = {
            'Status': 'IN_PROGRESS',
            'CurrentStageIndex': 0,
            'Schedule': [{'Weight': 10, 'EffectiveAt': 'n/a'}],
            'StartedAt': 'n/a',
        }
        out = _render_rollout(status, _ALIAS_WITH_ROLLOUT)
        self.assertNotIn('As of:', out)


# ---------------------------------------------------------------------------
# --watch
# ---------------------------------------------------------------------------

_IN_PROGRESS_ROLLOUT_ALIAS = _ALIAS_WITH_ROLLOUT
_SETTLED_ROLLOUT_ALIAS = dict(
    _ALIAS_WITH_ROLLOUT,
    GradualRolloutState=dict(_ROLLOUT_STATUS, Status='COMPLETED'),
)
_BUILDING_DEPLOYMENT = dict(_DEPLOYMENT, Status='IN_PROGRESS')


class TestSettledPredicate(unittest.TestCase):
    def test_in_progress_rollout_is_not_settled(self):
        # However long ago the deployment succeeded, a rollout still shifting
        # traffic is something a watch has to keep observing.
        self.assertFalse(_is_settled(_IN_PROGRESS_ROLLOUT_ALIAS, _DEPLOYMENT))

    def test_building_deployment_is_not_settled_without_a_rollout(self):
        self.assertFalse(
            _is_settled(_ALIAS_WITH_ROUTING, _BUILDING_DEPLOYMENT)
        )


class TestSettledNoteAttribution(unittest.TestCase):
    """Who telemetry blames for a watch that settled on a failure."""

    def _attribution(self, alias, deployment, pinned=True):
        failure, _ = _settled_note(alias, deployment, pinned)
        if failure is None:
            return None
        return classify_outcome(failure.exit_code, failure)

    def test_a_failed_deployment_is_attributed_by_its_reason_code(self):
        # The same name and mapping as deployment create.
        cases = {
            'BUILD_FAILED': CUSTOMER_ERROR,
            'ROLE_NOT_ASSUMABLE': CUSTOMER_ERROR,
            'INTERNAL_SERVICE_ERROR': SERVICE_ERROR,
            None: SERVICE_ERROR,
        }
        for reason_code, category in cases.items():
            with self.subTest(reason_code=reason_code):
                failed = dict(_DEPLOYMENT, Status='FAILED')
                if reason_code is not None:
                    failed['StatusReasonCode'] = reason_code
                self.assertEqual(
                    self._attribution(_ALIAS_WITH_ROUTING, failed),
                    Outcome('Amplify/DeploymentFailedError', category),
                )

    def test_a_cancelled_rollout_is_the_customers(self):
        cancelled = dict(
            _ALIAS_WITH_ROLLOUT,
            GradualRolloutState=dict(_ROLLOUT_STATUS, Status='CANCELLED'),
        )
        self.assertEqual(
            self._attribution(cancelled, _DEPLOYMENT, pinned=False),
            Outcome('RolloutCancelled', CUSTOMER_ERROR),
        )

    def test_a_completed_rollout_is_not_a_failure(self):
        self.assertIsNone(
            self._attribution(_SETTLED_ROLLOUT_ALIAS, _DEPLOYMENT),
        )


class TestWatch(unittest.TestCase):
    def test_already_settled_exits_zero_without_sleeping(self):
        rc, stdout, stderr, clock, api = _run_watch(
            aliases=[_SETTLED_ROLLOUT_ALIAS],
            deployments=[_DEPLOYMENT],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(api.get_deployment.call_count, 1)
        self.assertIn('Deployment', stdout)

    def test_polls_until_the_rollout_settles(self):
        rc, stdout, _, clock, api = _run_watch(
            aliases=[
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _SETTLED_ROLLOUT_ALIAS,
            ],
            deployments=[_DEPLOYMENT],
        )
        self.assertEqual(rc, 0)
        self.assertGreater(api.get_deployment.call_count, 1)
        # The terminal rollout state is what the final paint reports, and the
        # watch left as soon as it saw it rather than waiting out the backstop.
        self.assertIn('COMPLETED', stdout)
        self.assertLess(clock.now, 60)

    def test_suppresses_clock_only_repaints(self):
        # Repeating a block whose only difference is the elapsed counter would
        # bury the passes that actually record a change.
        rc, stdout, _, _, _ = _run_watch(
            aliases=[
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _SETTLED_ROLLOUT_ALIAS,
            ],
            deployments=[_DEPLOYMENT],
        )
        self.assertEqual(rc, 0)
        # One block for the in-progress state, one for the terminal state --
        # not one per poll.
        self.assertEqual(stdout.count('Rollout\n'), 2)

    def test_follow_up_shows_only_the_rollout_section(self):
        # The deployment id / commit / URL do not change across a rollout, so
        # reprinting them under every status update buries the lines that did.
        rc, stdout, _, _, _ = _run_watch(
            aliases=[
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _SETTLED_ROLLOUT_ALIAS,
            ],
            deployments=[_DEPLOYMENT],
        )
        self.assertEqual(rc, 0)
        # Header once, up front; rollout block on both passes, separated by a
        # blank line.
        self.assertEqual(stdout.count('Deployment id:'), 1)
        self.assertEqual(stdout.count('Rollout\n'), 2)
        self.assertTrue(stdout.startswith('Deployment\n'))
        self.assertIn('\n\nRollout\n', stdout)

    def test_reprints_the_header_when_it_changes(self):
        # A deployment reaching SUCCEEDED mid-watch is exactly the case where
        # re-reading the detail block is the point.
        rc, stdout, _, _, _ = _run_watch(
            aliases=[_IN_PROGRESS_ROLLOUT_ALIAS, _SETTLED_ROLLOUT_ALIAS],
            deployments=[_BUILDING_DEPLOYMENT, _DEPLOYMENT],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stdout.count('Deployment id:'), 2)

    def test_backstop_ends_a_rollout_that_never_advances(self):
        # Nothing ever changes: the backstop is the only thing that can end
        # this watch, and it reports the state rather than success.
        rc, _, stderr, clock, _ = _run_watch(
            aliases=[_IN_PROGRESS_ROLLOUT_ALIAS],
            deployments=[_DEPLOYMENT],
        )
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertEqual(clock.now, _WATCH_BACKSTOP_SECONDS)
        self.assertIn('Stopped watching after', stderr)
        self.assertIn('still advancing', stderr)

    def test_failed_deployment_shows_the_status_then_exits_non_zero(self):
        # Mirrors domain verify --watch: render the terminal state, mark it
        # with a cross on stderr, exit non-zero.
        failed = dict(
            _DEPLOYMENT,
            Status='FAILED',
            StatusReason='npm run build exited 1',
            StatusReasonCode='BUILD_FAILED',
        )
        rc, stdout, stderr, _, _ = _run_watch(
            aliases=[_ALIAS_WITH_ROUTING],
            deployments=[failed],
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        # Shown before stopping.
        self.assertIn('FAILED', stdout)
        self.assertIn('\u2717', stderr)
        self.assertIn('Deployment failed: npm run build exited 1', stderr)
        self.assertIn('StatusReasonCode: BUILD_FAILED', stderr)

    def test_cancelled_rollout_exits_non_zero(self):
        # An aborted rollout rolled traffic back: the deployment succeeded but
        # is not serving, so this is not a success for a && chain.
        cancelled = dict(
            _ALIAS_WITH_ROLLOUT,
            GradualRolloutState=dict(_ROLLOUT_STATUS, Status='CANCELLED'),
        )
        rc, stdout, stderr, _, _ = _run_watch(
            aliases=[cancelled],
            deployments=[_DEPLOYMENT],
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('CANCELLED', stdout)
        self.assertIn('\u2717', stderr)
        self.assertIn('Rollout cancelled', stderr)

    def test_completed_rollout_exits_zero_with_a_check(self):
        rc, _, stderr, _, _ = _run_watch(
            aliases=[_SETTLED_ROLLOUT_ALIAS],
            deployments=[_DEPLOYMENT],
        )
        self.assertEqual(rc, 0)
        self.assertIn('\u2713', stderr)
        self.assertIn('Rollout complete', stderr)
        self.assertIn('d-canary456', stderr)

    def test_snapshot_still_exits_zero_on_a_failed_deployment(self):
        # A plain get is a read, not a verdict: only --watch composes with &&.
        rc, stdout, stderr, _, _ = _run(
            deployment=dict(_DEPLOYMENT, Status='FAILED'),
            alias=_ALIAS_WITH_ROUTING,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('FAILED', stdout)
        self.assertEqual(stderr, '')

    def test_transient_error_mid_watch_keeps_polling(self):
        calls = {'n': 0}

        def flaky(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] == 2:
                raise AmplifyError('Throttled')
            return _DEPLOYMENT

        rc, _, stderr, _, _ = _run_watch(
            aliases=[
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _SETTLED_ROLLOUT_ALIAS,
            ],
            deployments=[_DEPLOYMENT],
            read_side_effect=flaky,
        )
        self.assertEqual(rc, 0)
        self.assertIn('Transient error (retrying)', stderr)

    def test_json_watch_emits_one_document_at_the_end(self):
        rc, stdout, stderr, _, _ = _run_watch(
            aliases=[
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _SETTLED_ROLLOUT_ALIAS,
            ],
            deployments=[_DEPLOYMENT],
            parsed_globals=_make_parsed_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        # Exactly one parseable document: a stream of them would not be JSON.
        payload = json.loads(stdout)
        self.assertEqual(
            payload['Rollout']['GradualRolloutState'], 'COMPLETED'
        )
        self.assertIn('Watching the deployment', stderr)


# ---------------------------------------------------------------------------
# Whose rollout: the canary and stable ids, and a deployment queued behind it
# ---------------------------------------------------------------------------

# Shapes read live from GetAlias on 2026-11-06: during a canary
# the alias RoutingConfig still reads stable 100 / canary 0, and only the
# GradualRolloutState names which deployment is moving in.
_STABLE_ID = 'uc6z6xi84b'
_CANARY_ID = 'xgsai13yne'
_QUEUED_ID = '5b7rqqita2'


def _rollout_alias(
    target,
    source,
    status='IN_PROGRESS',
    stage=0,
    started='2026-11-06T23:34:52Z',
    ended=None,
):
    # Live: the canary reads 0 until its rollout completes, then 100; a
    # cancelled rollout leaves the stable at 100.
    routing = {
        'IN_PROGRESS': [
            {'DeploymentId': source, 'Weight': 100},
            {'DeploymentId': target, 'Weight': 0},
        ],
        'CANCELLED': [{'DeploymentId': source, 'Weight': 100}],
    }.get(status, [{'DeploymentId': target, 'Weight': 100}])
    alias = {
        'AliasName': 'production',
        'Type': 'ENVIRONMENT',
        'RoutingConfig': routing,
        'GradualRolloutConfig': {
            'PresetConfig': {'Preset': 'CANARY_10_PERCENT_5_MINUTES'},
        },
        'GradualRolloutState': {
            'Status': status,
            'SourceRoutingConfig': [{'DeploymentId': source, 'Weight': 100}],
            'TargetRoutingConfig': [{'DeploymentId': target, 'Weight': 100}],
            'Schedule': [
                {'Weight': 10, 'EffectiveAt': '2026-11-06T23:34:52Z'},
                {'Weight': 100, 'EffectiveAt': '2026-11-06T23:39:52Z'},
            ],
            'CurrentStageIndex': stage,
            'StartedAt': started,
        },
    }
    if ended:
        alias['GradualRolloutState']['EndedAt'] = ended
    return alias


def _succeeded(deployment_id, ended_at):
    return {
        'AppName': 'my-app',
        'DeploymentId': deployment_id,
        'EnvironmentName': 'production',
        'Status': 'SUCCEEDED',
        'DomainName': f'https://{deployment_id}--my-app.amplify.app',
        'CreatedAt': ended_at,
        'EndedAt': ended_at,
    }


_CANARY = _succeeded(_CANARY_ID, '2026-11-06T23:34:51Z')
_STABLE = _succeeded(_STABLE_ID, '2026-11-06T23:34:30Z')
# Finished after the canary's rollout started, so it waits for it.
_QUEUED = _succeeded(_QUEUED_ID, '2026-11-06T23:35:08Z')
_CANARY_ROLLING_OUT = _rollout_alias(_CANARY_ID, _STABLE_ID)
# The ~1.5 s, seen live, between the canary's rollout ending and the queued
# deployment's starting.
_CANARY_DONE = _rollout_alias(
    _CANARY_ID,
    _STABLE_ID,
    status='COMPLETED',
    stage=1,
    ended='2026-11-06T23:39:52Z',
)
_QUEUED_ROLLING_OUT = _rollout_alias(
    _QUEUED_ID,
    _CANARY_ID,
    started='2026-11-06T23:39:53Z',
)
_QUEUED_DONE = _rollout_alias(
    _QUEUED_ID,
    _CANARY_ID,
    status='COMPLETED',
    stage=1,
    started='2026-11-06T23:39:53Z',
    ended='2026-11-06T23:44:53Z',
)
# One second after the canary's rollout ended, inside the handover.
_HANDOVER_NOW = datetime(2026, 11, 6, 23, 39, 53, tzinfo=timezone.utc)
# Aborted 8 s in, at the first stage.
_ABORTED = _rollout_alias(
    _CANARY_ID,
    _STABLE_ID,
    status='CANCELLED',
    ended='2026-11-06T23:35:00Z',
)
# Read well after both rollouts ended, past their last stage.
_ENDED_LATER = datetime(2026, 11, 6, 23, 55, 0, tzinfo=timezone.utc)


def _at(now):
    """Pin the clock the rollout helpers read (``control._now_utc``)."""
    return patch(
        'awscli.customizations.amplifygen3.deploy.control._now_utc',
        return_value=now,
    )


_WAIT_NOTE = (
    f'{_CANARY_ID} is still rolling out; this deployment gets no traffic '
    'until it ends'
)


class TestRolloutOwnership(unittest.TestCase):
    def _get(self, deployment, alias, **globals_):
        return _run(
            deployment=deployment,
            alias=alias,
            parsed_args=_make_parsed_args(
                id=deployment['DeploymentId'],
                env='production',
            ),
            parsed_globals=_make_parsed_globals(**globals_),
        )

    def test_rollout_block_names_the_canary_and_the_stable_deployment(self):
        _, stdout, _, _, _ = self._get(_CANARY, _CANARY_ROLLING_OUT)
        self.assertIn(f'  Canary:          {_CANARY_ID}\n', stdout)
        self.assertIn(f'  Stable:          {_STABLE_ID}\n', stdout)

    def test_json_rollout_carries_the_source_and_target_routing(self):
        _, stdout, _, _, _ = self._get(
            _CANARY,
            _CANARY_ROLLING_OUT,
            output='json',
        )
        rollout = json.loads(stdout)['Rollout']
        self.assertEqual(
            rollout['TargetRoutingConfig'],
            [{'DeploymentId': _CANARY_ID, 'Weight': 100}],
        )
        self.assertEqual(
            rollout['SourceRoutingConfig'],
            [{'DeploymentId': _STABLE_ID, 'Weight': 100}],
        )

    def test_a_queued_deployment_says_it_waits_for_the_other_rollout(self):
        _, stdout, _, _, _ = self._get(_QUEUED, _CANARY_ROLLING_OUT)
        self.assertIn(f'  Queued:          {_WAIT_NOTE}.\n', stdout)

    def test_the_canary_itself_is_not_called_queued(self):
        _, stdout, _, _, _ = self._get(_CANARY, _CANARY_ROLLING_OUT)
        self.assertNotIn('Queued:', stdout)

    def test_the_stable_deployment_is_not_called_queued(self):
        _, stdout, _, _, _ = self._get(_STABLE, _CANARY_ROLLING_OUT)
        self.assertNotIn('Queued:', stdout)

    def test_an_older_deployment_is_not_called_queued(self):
        # Neither the rollout's source nor its target, and finished before it
        # started: an earlier deployment, not one waiting.
        older = _succeeded('olddep0001', '2026-11-06T23:30:00Z')
        _, stdout, _, _, _ = self._get(older, _CANARY_ROLLING_OUT)
        self.assertNotIn('Queued:', stdout)

    def test_a_failed_deployment_is_not_called_queued(self):
        failed = dict(_QUEUED, Status='FAILED')
        _, stdout, _, _, _ = self._get(failed, _CANARY_ROLLING_OUT)
        self.assertNotIn('Queued:', stdout)
        self.assertIsNone(rollout_wait(_CANARY_ROLLING_OUT, failed))

    def test_a_deployment_that_finished_after_the_rollout_ended_waits_for_none(
        self,
    ):
        # Nothing was running when it finished, so it waits for nothing, even
        # inside the handover window.
        late = _succeeded(_QUEUED_ID, '2026-11-06T23:39:54Z')
        during = _succeeded(_QUEUED_ID, '2026-11-06T23:39:51Z')
        now = datetime(2026, 11, 6, 23, 39, 55, tzinfo=timezone.utc)
        self.assertIsNone(rollout_wait(_CANARY_DONE, late, now=now))
        self.assertEqual(rollout_wait(_CANARY_DONE, during, now=now), HANDOVER)

    def test_the_handover_second_does_not_say_the_other_still_rolls_out(self):
        with _at(_HANDOVER_NOW):
            _, stdout, _, _, _ = self._get(_QUEUED, _CANARY_DONE)
        self.assertNotIn('Queued:', stdout)

    def test_a_deployment_promoted_since_is_not_queued(self):
        # It finished during the canary's rollout, then was promoted: the
        # alias serves it, whatever the old rollout record says.
        promoted = dict(
            _CANARY_DONE,
            RoutingConfig=[{'DeploymentId': _QUEUED_ID, 'Weight': 100}],
        )
        with _at(_HANDOVER_NOW):
            rc, _, stderr, _, _ = _run_watch(
                aliases=[promoted],
                deployments=[_QUEUED],
                parsed_args=_make_parsed_args(
                    id=_QUEUED_ID,
                    env='production',
                    watch=True,
                ),
            )
        self.assertEqual(rc, 0)
        self.assertIn(
            f"Deployment '{_QUEUED_ID}' is serving all traffic.",
            stderr,
        )

    def test_the_handover_lasts_rollout_handover_seconds(self):
        ended = datetime(2026, 11, 6, 23, 39, 52, tzinfo=timezone.utc)
        bound = timedelta(seconds=ROLLOUT_HANDOVER_SECONDS)
        self.assertEqual(
            rollout_wait(
                _CANARY_DONE,
                _QUEUED,
                now=ended + bound - timedelta(seconds=1),
            ),
            HANDOVER,
        )
        self.assertIsNone(
            rollout_wait(
                _CANARY_DONE,
                _QUEUED,
                now=ended + bound + timedelta(seconds=1),
            )
        )

    def test_a_handover_that_never_starts_a_rollout_ends_the_watch(self):
        # Past ROLLOUT_HANDOVER_SECONDS no rollout of its own is coming: the
        # watch reports what serves instead of waiting out the backstop.
        past = datetime(
            2026,
            11,
            6,
            23,
            39,
            52,
            tzinfo=timezone.utc,
        ) + timedelta(seconds=ROLLOUT_HANDOVER_SECONDS + 1)
        with _at(past):
            rc, _, stderr, clock, _ = _run_watch(
                aliases=[_CANARY_DONE],
                deployments=[_QUEUED],
                parsed_args=_make_parsed_args(
                    id=_QUEUED_ID,
                    env='production',
                    watch=True,
                ),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(clock.sleeps, [])
        self.assertIn(
            f"Rollout complete: deployment '{_CANARY_ID}' is serving all "
            'traffic.',
            stderr,
        )

    def test_another_deployments_cancelled_rollout_is_not_this_ones_failure(
        self,
    ):
        cancelled = _rollout_alias(_CANARY_ID, _STABLE_ID, status='CANCELLED')
        rc, _, stderr, _, _ = _run_watch(
            aliases=[cancelled],
            deployments=[_STABLE],
            parsed_args=_make_parsed_args(
                id=_STABLE_ID,
                env='production',
                watch=True,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            f"Deployment '{_STABLE_ID}' is serving all traffic.",
            stderr,
        )

    def test_watch_after_a_promote_names_the_promoted_deployment(self):
        # A promote is instant: the alias routes all traffic to it at once,
        # and the last rollout's record (to another deployment) stays behind.
        promoted = dict(
            _QUEUED_DONE,
            RoutingConfig=[{'DeploymentId': _STABLE_ID, 'Weight': 100}],
        )
        rc, _, stderr, _, _ = _run_watch(
            aliases=[promoted],
            deployments=[_STABLE],
            parsed_args=_make_parsed_args(
                id=_STABLE_ID,
                env='production',
                watch=True,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            f"Deployment '{_STABLE_ID}' is serving all traffic.",
            stderr,
        )
        self.assertNotIn(f"'{_QUEUED_ID}' is serving", stderr)

    def test_a_cancelled_canary_promoted_since_is_not_a_failure(self):
        promoted = dict(
            _rollout_alias(_CANARY_ID, _STABLE_ID, status='CANCELLED'),
            RoutingConfig=[{'DeploymentId': _CANARY_ID, 'Weight': 100}],
        )
        rc, _, stderr, _, _ = _run_watch(
            aliases=[promoted],
            deployments=[_CANARY],
            parsed_args=_make_parsed_args(
                id=_CANARY_ID,
                env='production',
                watch=True,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            f"Deployment '{_CANARY_ID}' is serving all traffic.",
            stderr,
        )

    def test_a_cancelled_canary_still_fails_its_watch(self):
        cancelled = _rollout_alias(_CANARY_ID, _STABLE_ID, status='CANCELLED')
        rc, _, stderr, _, _ = _run_watch(
            aliases=[cancelled],
            deployments=[_CANARY],
            parsed_args=_make_parsed_args(
                id=_CANARY_ID,
                env='production',
                watch=True,
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Rollout cancelled', stderr)

    def test_backstop_on_a_queued_deployment_names_whose_rollout(self):
        rc, _, stderr, _, _ = _run_watch(
            aliases=[_CANARY_ROLLING_OUT],
            deployments=[_QUEUED],
            parsed_args=_make_parsed_args(
                id=_QUEUED_ID,
                env='production',
                watch=True,
            ),
        )
        self.assertEqual(rc, IN_PROGRESS_RC)
        self.assertIn(
            f"The rollout of '{_CANARY_ID}' is still advancing",
            stderr,
        )

    def test_watch_without_id_fails_when_the_canary_is_cancelled(self):
        # Without --id the watch follows the environment: during the canary
        # it resolves to the stable, and an aborted canary is still a failure.
        cancelled = _rollout_alias(_CANARY_ID, _STABLE_ID, status='CANCELLED')
        rc, _, stderr, _, _ = _run_watch(
            aliases=[_CANARY_ROLLING_OUT, cancelled],
            deployments=[_STABLE],
            parsed_args=_make_parsed_args(env='production', watch=True),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Rollout cancelled', stderr)

    def test_a_queued_watch_gets_the_backstop_again_for_its_own_rollout(self):
        # The other rollout and its own together outlast one backstop.
        backstop = 60.0
        polls = int(backstop // 5) - 2
        with (
            _at(_HANDOVER_NOW),
            patch(
                f'{_PATCH_ROOT}._WATCH_BACKSTOP_SECONDS',
                backstop,
            ),
        ):
            rc, _, stderr, clock, _ = _run_watch(
                aliases=(
                    [_CANARY_ROLLING_OUT] * polls
                    + [_QUEUED_ROLLING_OUT] * polls
                    + [_QUEUED_DONE]
                ),
                deployments=[_QUEUED],
                parsed_args=_make_parsed_args(
                    id=_QUEUED_ID,
                    env='production',
                    watch=True,
                ),
            )
        self.assertEqual(rc, 0, stderr)
        self.assertGreater(clock.now, backstop)
        self.assertIn('Rollout complete', stderr)

    def test_watch_of_a_queued_deployment_follows_its_own_rollout(self):
        with _at(_HANDOVER_NOW):
            rc, stdout, stderr, _, api = _run_watch(
                aliases=[
                    _CANARY_ROLLING_OUT,
                    _CANARY_DONE,
                    _QUEUED_ROLLING_OUT,
                    _QUEUED_DONE,
                ],
                deployments=[_QUEUED],
                parsed_args=_make_parsed_args(
                    id=_QUEUED_ID,
                    env='production',
                    watch=True,
                ),
            )
        self.assertEqual(rc, 0)
        # The other deployment's rollout ending is not this one serving.
        self.assertEqual(api.get_alias.call_count, 4)
        self.assertIn(f'  Canary:          {_QUEUED_ID}\n', stdout)
        self.assertIn(
            f"Rollout complete: deployment '{_QUEUED_ID}' is serving all "
            'traffic.',
            stderr,
        )

    def test_watch_names_the_deployment_the_rollout_moved_traffic_to(self):
        # Watching the stable deployment while it is replaced: the rollout
        # that completes moved traffic to the canary, not to it.
        rc, _, stderr, _, _ = _run_watch(
            aliases=[_CANARY_ROLLING_OUT, _CANARY_DONE],
            deployments=[_STABLE],
            parsed_args=_make_parsed_args(
                id=_STABLE_ID,
                env='production',
                watch=True,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            f"Rollout complete: deployment '{_CANARY_ID}' is serving all "
            'traffic.',
            stderr,
        )
        self.assertNotIn(f"deployment '{_STABLE_ID}' is serving", stderr)


class TestViewPainter(unittest.TestCase):
    def test_falls_back_to_the_full_view_with_no_section(self):
        # No rollout: the header IS the update, so there is nothing to trim.
        # The only painter branch the end-to-end watch tests do not reach.
        stream = io.StringIO()
        painter = _ViewPainter(stream=stream)
        painter.paint('Deployment\n  Status:          IN_PROGRESS\n')
        painter.paint('Deployment\n  Status:          SUCCEEDED\n')
        self.assertEqual(stream.getvalue().count('Deployment\n'), 2)


# ===========================================================================
# ``get`` rendering
# ===========================================================================

_ROLLOUT_STATES = ['IN_PROGRESS', 'COMPLETED', 'STOPPED']

# Fixed, representative example inputs that replace the former Hypothesis
# strategies. They cover the same equivalence classes the property test
# cared about -- every deployment ``State``, an empty / short / long
# ``DomainName``, single- and multi-stage schedules, every rollout ``State``,
# and both a mid-run and a final ``CurrentStageIndex`` -- without the runtime
# cost of 100 generated examples or the random-text collisions (e.g. a
# generated ``DomainName`` equal to ``"Rollout"``) that made the property
# tests slow and flaky.
_EXAMPLE_DEPLOYMENTS = [
    {'DeploymentId': 'd-queued01', 'Status': 'QUEUED', 'DomainName': ''},
    {
        'DeploymentId': 'd-canary456',
        'Status': 'IN_PROGRESS',
        'DomainName': 'https://d-canary456.my-app.example.com',
    },
    {
        'DeploymentId': 'd-stable0123',
        'Status': 'SUCCEEDED',
        'DomainName': 'example.com',
    },
    {
        'DeploymentId': 'd-failed9',
        'Status': 'FAILED',
        'DomainName': 'a-longer-domain-name.preview.my-app.example.com',
    },
]

_EXAMPLE_ENVS = ['Preview', 'production', 'MyEnv123', 'x']

# Schedules use non-timestamp ``EffectiveAt`` / ``StartedAt`` values so the
# time-relative ``Elapsed`` / ``Next advance`` lines are omitted, keeping the
# ``_render_rollout`` substring assertion deterministic (the command and the
# test each render against the live wall clock, which would otherwise skew).
# The dedicated TestRolloutBlock example tests cover the time-relative
# formatting with an injected ``now``.
_EXAMPLE_SCHEDULE_1 = [{'Weight': 5, 'EffectiveAt': 'n/a'}]
_EXAMPLE_SCHEDULE_3 = [
    {'Weight': 5, 'EffectiveAt': 'n/a'},
    {'Weight': 10, 'EffectiveAt': 'n/a'},
    {'Weight': 50, 'EffectiveAt': 'n/a'},
]

_EXAMPLE_ROLLOUT_STATUSES = [
    {
        'Status': 'IN_PROGRESS',
        'CurrentStageIndex': 0,
        'Schedule': _EXAMPLE_SCHEDULE_1,  # single stage -> also final stage
        'StartedAt': 'n/a',
    },
    {
        'Status': 'IN_PROGRESS',
        'CurrentStageIndex': 1,
        'Schedule': _EXAMPLE_SCHEDULE_3,  # mid-run, a next stage exists
        'StartedAt': 'n/a',
    },
    {
        'Status': 'COMPLETED',
        'CurrentStageIndex': 2,
        'Schedule': _EXAMPLE_SCHEDULE_3,  # final stage of a multi-stage run
        'StartedAt': 'n/a',
    },
    {
        'Status': 'STOPPED',
        'CurrentStageIndex': 0,
        'Schedule': _EXAMPLE_SCHEDULE_3,
        'StartedAt': 'n/a',
    },
]


class TestGetRendering(unittest.TestCase):
    # Driven over a fixed table of representative examples (see
    # ``_EXAMPLE_*`` above) iterated with ``subTest`` so a single failing
    # combination is reported precisely.

    def test_detail_block_always_rendered_no_rollout(self):
        # No GradualRolloutState -> detail block only, no rollout block.
        for deployment, env in itertools.product(
            _EXAMPLE_DEPLOYMENTS,
            _EXAMPLE_ENVS,
        ):
            with self.subTest(deployment=deployment, env=env):
                alias = {
                    'RoutingConfig': [
                        {
                            'DeploymentId': deployment['DeploymentId'],
                            'Weight': 100,
                        },
                    ],
                }
                rc, stdout, stderr, _, _ = _run(
                    deployment=deployment,
                    alias=alias,
                    parsed_args=_make_parsed_args(env=env),
                )
                self.assertEqual(rc, 0)
                self.assertEqual(stderr, '')
                self.assertIn('Deployment', stdout)
                self.assertIn(deployment['DeploymentId'], stdout)
                self.assertIn(deployment['Status'], stdout)
                self.assertNotIn('Rollout\n', stdout)
                self.assertNotIn('PAUSED', stdout.upper())

    def test_rollout_block_appended_when_present(self):
        for status, deployment, env in itertools.product(
            _EXAMPLE_ROLLOUT_STATUSES,
            _EXAMPLE_DEPLOYMENTS,
            _EXAMPLE_ENVS,
        ):
            with self.subTest(status=status, deployment=deployment, env=env):
                alias = {
                    'RoutingConfig': [
                        {
                            'DeploymentId': deployment['DeploymentId'],
                            'Weight': 100,
                        },
                    ],
                    'GradualRolloutConfig': {
                        'PresetConfig': {
                            'Preset': 'CANARY_10_PERCENT_15_MINUTES',
                        },
                    },
                    'GradualRolloutState': status,
                }
                rc, stdout, stderr, _, _ = _run(
                    deployment=deployment,
                    alias=alias,
                    parsed_args=_make_parsed_args(env=env),
                )
                self.assertEqual(rc, 0)
                self.assertEqual(stderr, '')
                # Detail block always present.
                self.assertIn('Deployment', stdout)
                self.assertIn(deployment['DeploymentId'], stdout)
                # Rollout block appended; rendering matches the helper.
                self.assertIn('Rollout', stdout)
                self.assertIn(_render_rollout(status, alias), stdout)
                # Stage rendered from CurrentStageIndex + Schedule.
                index = status['CurrentStageIndex']
                total = len(status['Schedule'])
                self.assertIn(f'{index + 1} of {total}', stdout)
                # Next advance appears only when a next stage exists
                # (loosely: never on the final stage).
                if index + 1 >= total:
                    self.assertNotIn('Next advance', stdout)
                # GA never renders a paused status.
                self.assertNotIn('PAUSED', stdout.upper())

    def test_json_includes_rollout_fields_when_present(self):
        for status, deployment in itertools.product(
            _EXAMPLE_ROLLOUT_STATUSES,
            _EXAMPLE_DEPLOYMENTS,
        ):
            with self.subTest(status=status, deployment=deployment):
                alias = {
                    'RoutingConfig': [
                        {
                            'DeploymentId': deployment['DeploymentId'],
                            'Weight': 100,
                        },
                    ],
                    'GradualRolloutState': status,
                }
                rc, stdout, stderr, _, _ = _run(
                    deployment=deployment,
                    alias=alias,
                    parsed_args=_make_parsed_args(),
                    parsed_globals=_make_parsed_globals(output='json'),
                )
                self.assertEqual(rc, 0)
                self.assertEqual(stderr, '')
                payload = json.loads(stdout)
                self.assertEqual(
                    payload['Rollout'],
                    _rollout_json(status),
                )
                self.assertEqual(
                    payload['Rollout']['GradualRolloutState'],
                    status['Status'],
                )


if __name__ == '__main__':
    unittest.main()


class TestBackendConfigBlock(unittest.TestCase):
    def test_block_shows_the_config_the_deployment_sent(self):
        deployment = dict(
            _DEPLOYMENT,
            Backend={
                'MigrationsDirectory': 'migrations',
                'Auth': '{"appName":"shop"}',
                'Database': {'MaxBackendCapacityUnits': 4},
            },
        )
        _, stdout, _, _, _ = _run(
            deployment=deployment,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertIn('Backend config', stdout)
        self.assertIn('"appName": "shop"', stdout)
        self.assertRegex(stdout, r'Max capacity \(BCU\): +4\n')

    def test_block_omitted_without_backend_config(self):
        _, stdout, _, _, _ = _run(
            deployment=_DEPLOYMENT,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertNotIn('Backend config', stdout)

    def test_block_omitted_when_backend_has_only_the_migrations_directory(
        self,
    ):
        deployment = dict(
            _DEPLOYMENT, Backend={'MigrationsDirectory': 'migrations'}
        )
        _, stdout, _, _, _ = _run(
            deployment=deployment,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertNotIn('Backend config', stdout)

    def test_unknown_backend_config_key_is_ignored(self):
        deployment = dict(
            _DEPLOYMENT,
            BackendConfig={
                'Database': {'MaxBackendCapacityUnits': 4},
            },
        )
        _, stdout, _, _, _ = _run(
            deployment=deployment,
            parsed_args=_make_parsed_args(id='d-canary456'),
        )
        self.assertNotIn('Backend config', stdout)

    def test_bundled_model_keeps_what_the_deployment_sent(self):
        """GetDeployment's Backend must model Auth and Database, or the
        parser drops them and the block never renders."""
        from awscli.botocore.loaders import create_loader
        from awscli.botocore.model import ServiceModel
        from awscli.botocore.parsers import create_parser

        model = ServiceModel(
            create_loader().load_service_model(
                'amplifygen3', 'service-2', '2025-09-18'
            ),
            'amplifygen3',
        )
        backend = {
            'MigrationsDirectory': 'migrations',
            'Auth': '{"appName":"shop"}',
            'Database': {
                'MaxBackendCapacityUnits': 4,
                'BackupRetentionDays': 7,
            },
        }
        parsed = create_parser('rest-json').parse(
            {
                'status_code': 200,
                'headers': {},
                'body': json.dumps(
                    {'DeploymentId': 'd-1', 'Backend': backend}
                ).encode('utf-8'),
            },
            model.operation_model('GetDeployment').output_shape,
        )
        self.assertEqual(parsed['Backend'], backend)


class TestIncludeTags(unittest.TestCase):
    """``--include-tags`` adds the deployment's tags; without it they are not
    read, and a ``--watch`` reads them once per deployment."""

    _ARN = (
        'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
        'environment/Preview/deployment/d-canary456'
    )

    def _deployment(self, arn=_ARN):
        return dict(_DEPLOYMENT, DeploymentArn=arn)

    def _run(self, include_tags, output=None, tags=None):
        with patch(
            f'{_PATCH_ROOT}.read_tags', return_value=tags or {}
        ) as read_tags:
            rc, out, _, client_cls, _ = _run(
                deployment=self._deployment(),
                alias=_ALIAS_WITH_ROUTING,
                parsed_args=_make_parsed_args(include_tags=include_tags),
                parsed_globals=_make_parsed_globals(output=output),
            )
        return rc, out, read_tags, client_cls.return_value

    def test_no_tags_read_without_the_flag(self):
        rc, out, read_tags, _ = self._run(include_tags=False)
        self.assertEqual(rc, 0)
        read_tags.assert_not_called()
        self.assertNotIn('Tags', out)

    def test_tags_are_read_for_the_deployment_arn(self):
        _, _, read_tags, api = self._run(include_tags=True)
        read_tags.assert_called_once_with(
            api, self._ARN, "deployment 'd-canary456'"
        )

    def test_json_has_the_tags_beside_the_arn(self):
        rc, out, _, _ = self._run(True, output='json', tags={'team': 'web'})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Tags'], {'team': 'web'})

    def test_text_shows_the_tags_after_the_deployment(self):
        rc, out, _, _ = self._run(True, tags={'team': 'web'})
        self.assertEqual(rc, 0)
        self.assertIn('\n\nTags\n  team:  web\n', out)
        self.assertLess(out.index('Deployment id'), out.index('Tags'))

    def _watch(self, deployments, aliases):
        with patch(
            f'{_PATCH_ROOT}.read_tags', return_value={'team': 'web'}
        ) as read_tags:
            rc, out, _, _, _ = _run_watch(
                aliases=aliases,
                deployments=deployments,
                parsed_args=_make_parsed_args(watch=True, include_tags=True),
            )
        return rc, out, read_tags

    def test_a_watch_reads_the_tags_once_per_deployment(self):
        rc, out, read_tags = self._watch(
            [self._deployment()],
            [
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _IN_PROGRESS_ROLLOUT_ALIAS,
                _SETTLED_ROLLOUT_ALIAS,
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(read_tags.call_count, 1)
        self.assertIn('Tags\n  team:  web', out)

    def test_a_watch_reads_them_again_for_another_deployment(self):
        other = self._ARN.replace('d-canary456', 'd-next78901')
        _, _, read_tags = self._watch(
            [self._deployment(), self._deployment(other)],
            [_IN_PROGRESS_ROLLOUT_ALIAS, _SETTLED_ROLLOUT_ALIAS],
        )
        self.assertEqual(
            [c.args[1] for c in read_tags.call_args_list], [self._ARN, other]
        )
