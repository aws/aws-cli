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
"""Unit tests for ``aws amplifygen3 migration list``."""

import io
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand
from awscli.customizations.amplifygen3.backend import migration
from awscli.customizations.amplifygen3.backend.migration import (
    BackendMigrationCommand,
    BackendMigrationListCommand,
    read_cloud_migration_state,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
)
from awscli.customizations.exceptions import ParamValidationError

_MOD = 'awscli.customizations.amplifygen3.backend.migration'


def _deployment(dep_id, created, execution=None, ended=None, **fields):
    """A GetDeployment record; ``execution`` is its ``Steps.Migration`` and
    ``fields`` adds wire keys such as ``Status``, ``StatusReasonCode`` or
    ``Branch``."""
    detail = {'DeploymentId': dep_id, 'CreatedAt': created, **fields}
    if ended is not None:
        detail['EndedAt'] = ended
    if execution is not None:
        detail['Steps'] = {'Migration': execution}
    return detail


_BRANCH = {
    'BranchName': 'source-upload',
    'BranchArn': (
        'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
        'environment/preview/branch/source-upload'
    ),
}


def _frontend_only_deployment(dep_id, created='2026-11-09T18:18:00Z'):
    """What GetDeployment returns for a deployment made while the app had no
    backend: no branch and no migration step."""
    detail = _deployment(dep_id, created, Status='SUCCEEDED')
    detail['Steps'] = {'Build': {'Status': 'SUCCEEDED'}}
    return detail


def _failed_before_migration_deployment(
    dep_id, created='2026-11-09T19:00:00Z'
):
    """A deployment that failed in its build: the migration step stays
    NOT_STARTED."""
    return _deployment(
        dep_id,
        created,
        {'Status': 'NOT_STARTED'},
        Status='FAILED',
        StatusReasonCode='BUILD_FAILED',
        StatusReason='npm run build exited with code 1.',
        Branch=_BRANCH,
    )


def _api(*deployments):
    """An API fake whose ListDeployments returns ``deployments`` unordered."""
    by_id = {d['DeploymentId']: d for d in deployments}
    api = MagicMock()
    api.list_deployments.return_value = [
        {'DeploymentId': d['DeploymentId'], 'CreatedAt': d['CreatedAt']}
        for d in reversed(deployments)
    ]
    api.get_deployment.side_effect = lambda app, env, dep_id: by_id[dep_id]
    return api


def _two_runs_deployments():
    """d1 applied init; d2 applied users and skipped init."""
    return (
        _deployment(
            'd1',
            '2026-10-01T00:00:00Z',
            {
                'Status': 'SUCCEEDED',
                'AppliedMigrationNames': ['20260101000000_init.sql'],
                'SkippedMigrationNames': [],
            },
            ended='2026-10-01T00:05:00Z',
        ),
        _deployment(
            'd2',
            '2026-10-02T00:00:00Z',
            {
                'Status': 'SUCCEEDED',
                'AppliedMigrationNames': ['20260102000000_users.sql'],
                'SkippedMigrationNames': ['20260101000000_init.sql'],
            },
            ended='2026-10-02T00:05:00Z',
        ),
    )


def _init_skipped_then_frontend_only(count):
    """``count`` deployments: the newest reports init as already applied,
    the ``count - 1`` older ones are frontend-only (CreatedAt in epoch
    seconds, one second apart)."""
    newest = _deployment(
        'd999',
        '2026-12-31T00:00:00Z',
        {
            'Status': 'SUCCEEDED',
            'AppliedMigrationNames': [],
            'SkippedMigrationNames': ['20260101000000_init.sql'],
        },
        ended='2026-12-31T00:05:00Z',
    )
    frontend_only = [
        _deployment(f'd{i:03d}', 1780000000 + i) for i in range(1, count)
    ]
    return [*frontend_only, newest]


def _parsed_args(env=None, app=None):
    args = MagicMock()
    args.env = env
    args.app = app
    args.config = None
    return args


def _parsed_globals():
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = None
    pg.query = None
    pg.color = 'off'
    return pg


def _parsing_session():
    """A session the ``BasicCommand.__call__`` parser can run against."""
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


class TestReadCloudMigrationState(unittest.TestCase):
    def test_applied_set_is_applied_plus_skipped_of_newest_terminal(self):
        api = _api(*_two_runs_deployments())
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            sorted(state['applied_at_by_id']),
            ['20260101000000_init', '20260102000000_users'],
        )
        self.assertEqual(
            state['source']['deployment']['DeploymentId'],
            'd2',
        )

    def test_each_migration_keeps_the_end_time_of_its_applying_run(self):
        # d2 skipped init because d1 had applied it: init's time is d1's.
        api = _api(*_two_runs_deployments())
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            state['applied_at_by_id'],
            {
                '20260101000000_init': '2026-10-01T00:05:00Z',
                '20260102000000_users': '2026-10-02T00:05:00Z',
            },
        )
        self.assertEqual(
            state['applied_by_id'],
            {
                '20260101000000_init': 'd1',
                '20260102000000_users': 'd2',
            },
        )
        self.assertFalse(state['history_truncated'])

    def test_a_failed_run_that_applied_nothing_keeps_the_earlier_time(self):
        api = _api(
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
                ended='2026-10-01T00:05:00Z',
            ),
            _deployment(
                'd2',
                '2026-10-02T00:00:00Z',
                {
                    'Status': 'FAILED',
                    'AppliedMigrationNames': [],
                    'SkippedMigrationNames': ['20260101000000_init.sql'],
                },
                ended='2026-10-02T00:05:00Z',
            ),
        )
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            state['applied_at_by_id'],
            {'20260101000000_init': '2026-10-01T00:05:00Z'},
        )
        self.assertEqual(state['applied_by_id'], {'20260101000000_init': 'd1'})
        self.assertEqual(state['latest']['execution']['Status'], 'FAILED')

    def test_a_failed_run_dates_the_migrations_it_committed(self):
        # A failed run keeps the files before the failing one applied.
        api = _api(
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'FAILED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
                ended='2026-10-01T00:05:00Z',
            ),
            _deployment(
                'd2',
                '2026-10-02T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260102000000_users.sql'],
                    'SkippedMigrationNames': ['20260101000000_init.sql'],
                },
                ended='2026-10-02T00:05:00Z',
            ),
        )
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            state['applied_at_by_id']['20260101000000_init'],
            '2026-10-01T00:05:00Z',
        )

    def test_a_reapplied_migration_takes_its_newest_application(self):
        # d2 applied users again (the branch's ledger no longer had it), so
        # d1's earlier application of users is not the one the branch holds.
        # init, which only d1 applied, makes the walk read d1 as well.
        api = _api(
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': [
                        '20260101000000_init.sql',
                        '20260102000000_users.sql',
                    ],
                },
                ended='2026-10-01T00:05:00Z',
            ),
            _deployment(
                'd2',
                '2026-10-02T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260102000000_users.sql'],
                    'SkippedMigrationNames': ['20260101000000_init.sql'],
                },
                ended='2026-10-02T00:05:00Z',
            ),
            _deployment(
                'd3',
                '2026-10-03T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': [],
                    'SkippedMigrationNames': [
                        '20260101000000_init.sql',
                        '20260102000000_users.sql',
                    ],
                },
                ended='2026-10-03T00:05:00Z',
            ),
        )
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            state['applied_at_by_id'],
            {
                '20260101000000_init': '2026-10-01T00:05:00Z',
                '20260102000000_users': '2026-10-02T00:05:00Z',
            },
        )
        self.assertEqual(
            state['applied_by_id'],
            {
                '20260101000000_init': 'd1',
                '20260102000000_users': 'd2',
            },
        )

    def test_the_walk_stops_once_every_migration_is_dated(self):
        api = _api(
            _deployment(
                'd0',
                '2026-09-30T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
                ended='2026-09-30T00:05:00Z',
            ),
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
                ended='2026-10-01T00:05:00Z',
            ),
            _deployment(
                'd2',
                '2026-10-02T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260102000000_users.sql'],
                    'SkippedMigrationNames': ['20260101000000_init.sql'],
                },
                ended='2026-10-02T00:05:00Z',
            ),
        )
        read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            [c.args[2] for c in api.get_deployment.call_args_list],
            ['d2', 'd1'],
        )

    def test_a_migration_applied_before_the_scan_window_has_no_time(self):
        # The applier is one deployment older than the window.
        applier = _deployment(
            'd000',
            '2026-01-01T00:00:00Z',
            {
                'Status': 'SUCCEEDED',
                'AppliedMigrationNames': ['20260101000000_init.sql'],
            },
            ended='2026-01-01T00:05:00Z',
        )
        api = _api(
            applier,
            *_init_skipped_then_frontend_only(
                migration.MAX_DEPLOYMENTS_SCANNED,
            ),
        )
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            state['applied_at_by_id'], {'20260101000000_init': ''}
        )
        self.assertEqual(state['applied_by_id'], {})
        self.assertTrue(state['history_truncated'])
        self.assertEqual(
            api.get_deployment.call_count,
            migration.MAX_DEPLOYMENTS_SCANNED,
        )

    def test_a_history_that_fills_the_window_exactly_is_not_truncated(self):
        # Every deployment is read, so none older can hold the applier.
        api = _api(
            *_init_skipped_then_frontend_only(
                migration.MAX_DEPLOYMENTS_SCANNED,
            )
        )
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(state['applied_by_id'], {})
        self.assertFalse(state['history_truncated'])
        self.assertEqual(
            api.get_deployment.call_count,
            migration.MAX_DEPLOYMENTS_SCANNED,
        )

    def test_in_flight_newer_deployment_is_latest_but_not_the_source(self):
        api = _api(
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
            ),
            _deployment(
                'd2',
                '2026-10-02T00:00:00Z',
                {
                    'Status': 'IN_PROGRESS',
                },
            ),
        )
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            list(state['applied_at_by_id']), ['20260101000000_init']
        )
        self.assertEqual(state['latest']['deployment']['DeploymentId'], 'd2')
        self.assertEqual(state['source']['deployment']['DeploymentId'], 'd1')

    def test_failed_with_names_defines_the_set(self):
        api = _api(
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'FAILED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
            ),
        )
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            list(state['applied_at_by_id']), ['20260101000000_init']
        )

    def test_failed_before_migration_does_not_empty_the_set(self):
        api = _api(
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
            ),
            _deployment('d2', '2026-10-02T00:00:00Z', {'Status': 'FAILED'}),
        )
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            list(state['applied_at_by_id']), ['20260101000000_init']
        )
        self.assertEqual(state['latest']['execution']['Status'], 'FAILED')

    def test_not_started_and_frontend_only_deployments_are_passed_over(self):
        api = _api(
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
            ),
            # A backend deployment whose migration step has not run is still
            # the latest run; it just doesn't define the applied set.
            _deployment(
                'd2',
                '2026-10-02T00:00:00Z',
                {'Status': 'NOT_STARTED'},
                Branch=_BRANCH,
            ),
            _frontend_only_deployment('d3', created='2026-10-03T00:00:00Z'),
        )
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(state['source']['deployment']['DeploymentId'], 'd1')
        self.assertEqual(state['latest']['deployment']['DeploymentId'], 'd2')

    def test_a_successful_deployment_without_a_backend_is_not_a_run(self):
        # A frontend-only deployment has no migration step.
        api = _api(_frontend_only_deployment('d1'))
        state = read_cloud_migration_state(api, 'my-app', 'production')
        self.assertIsNone(state['latest'])
        self.assertIsNone(state['source'])
        self.assertEqual(state['applied_at_by_id'], {})

    def test_a_backend_run_older_than_a_frontend_only_one_is_latest(self):
        api = _api(
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
                Status='SUCCEEDED',
                Branch=_BRANCH,
            ),
            _frontend_only_deployment('d2', created='2026-10-02T00:00:00Z'),
        )
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(state['latest']['deployment']['DeploymentId'], 'd1')

    def test_a_deployment_that_failed_before_migrating_is_still_latest(self):
        # Its migration step stays NOT_STARTED; the failure is what the user
        # needs to see.
        api = _api(_failed_before_migration_deployment('d1'))
        state = read_cloud_migration_state(api, 'my-app', 'production')
        self.assertEqual(state['latest']['deployment']['DeploymentId'], 'd1')

    def test_no_migration_history(self):
        api = _api(_deployment('d1', '2026-10-01T00:00:00Z'))
        state = read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(state['applied_at_by_id'], {})
        self.assertIsNone(state['source'])
        self.assertIsNone(state['latest'])

    def test_scan_is_bounded(self):
        many = [
            _deployment(f'd{i:03d}', f'2026-01-01T00:00:{i % 60:02d}Z')
            for i in range(migration.MAX_DEPLOYMENTS_SCANNED + 10)
        ]
        api = _api(*many)
        read_cloud_migration_state(api, 'my-app', 'preview')
        self.assertEqual(
            api.get_deployment.call_count,
            migration.MAX_DEPLOYMENTS_SCANNED,
        )


class TestBackendMigrationListCommand(unittest.TestCase):
    def setUp(self):
        self.client_cls = patch(f'{_MOD}.AmplifyApiClient').start()
        self._use_api(
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                    'SkippedMigrationNames': [],
                },
            ),
        )
        patch(f'{_MOD}._resolve_app_or_exit', return_value='my-app').start()
        self.local_ids = patch(
            f'{_MOD}.migration_core.read_local_migration_ids',
            return_value=['20260101000000_init', '20260102000000_users'],
        ).start()
        self.addCleanup(patch.stopall)

    def _use_api(self, *deployments):
        """Serve ``deployments`` from the API client the command builds."""
        self.api = _api(*deployments)
        self.api.get_app.return_value = {
            'AppName': 'my-app',
            'Backend': {'Status': 'READY'},
        }
        self.client_cls.return_value = self.api

    def _run(self, args=None, structured=False):
        cmd = BackendMigrationListCommand(MagicMock())
        out, err = io.StringIO(), io.StringIO()
        with (
            patch('sys.stdout', out),
            patch('sys.stderr', err),
            patch(
                'awscli.customizations.amplifygen3.base.TelemetryRecorder',
            ),
            patch(
                f'{_MOD}.wants_structured_output',
                return_value=structured,
            ),
            patch.object(
                BackendMigrationListCommand,
                '_display_structured',
            ) as disp,
        ):
            rc = cmd._run_main(args or _parsed_args(), _parsed_globals())
        return rc, out.getvalue(), err.getvalue(), disp

    def test_human_output(self):
        rc, out, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.api.list_deployments.assert_called_once_with('my-app', 'preview')
        self.assertIn(
            "environment 'preview' of app 'my-app': 1 applied, 1 pending",
            out,
        )
        self.assertIn('Latest migration run: SUCCEEDED (deployment d1)', out)
        self.assertIn(
            '  MIGRATION             STATUS   APPLIED AT  DEPLOYMENT\n',
            out,
        )
        self.assertRegex(
            out,
            r'20260101000000_init +applied +\(deployment d1, no end time yet\)',
        )
        self.assertRegex(out, r'20260102000000_users +pending\n')
        self.assertIn('aws amplifygen3 deploy --env preview', out)

    def test_blank_line_between_summary_and_table(self):
        _, out, _, _ = self._run()
        self.assertEqual(
            out.splitlines()[:4],
            [
                "Migrations for environment 'preview' of app 'my-app': "
                '1 applied, 1 pending',
                '  Latest migration run: SUCCEEDED (deployment d1)',
                '',
                '  MIGRATION             STATUS   APPLIED AT  DEPLOYMENT',
            ],
        )

    def test_structured_output(self):
        rc, _, _, disp = self._run(
            _parsed_args(env='production'), structured=True
        )
        self.assertEqual(rc, 0)
        payload = disp.call_args[0][0]
        self.assertEqual(payload['environment'], 'production')
        self.assertEqual(payload['applied'], ['20260101000000_init'])
        self.assertEqual(payload['pending'], ['20260102000000_users'])
        self.assertEqual(
            payload['latestMigration'],
            {'deploymentId': 'd1', 'status': 'SUCCEEDED'},
        )
        self.assertEqual(payload['backendStatus'], 'READY')

    def test_no_backend_says_deploy_will_not_apply(self):
        # A frontend-only app (the ``local init`` default): deploy alone
        # never applies migrations, so the hint must not suggest it does.
        self.api.get_app.return_value = {'AppName': 'my-app'}
        rc, out, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("App 'my-app' has no backend", out)
        self.assertIn('Enable the "backend" block in amplify.jsonc', out)
        self.assertNotIn('# apply pending migrations\n', out)

    def test_creating_backend_points_at_pending_deployment(self):
        self.api.get_app.return_value = {
            'AppName': 'my-app',
            'Backend': {'Status': 'CREATING'},
        }
        rc, out, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn('backend is still being created', out)
        self.assertIn('aws amplifygen3 deployment list --env preview', out)

    def test_no_pending_prints_no_hint(self):
        self.local_ids.return_value = ['20260101000000_init']
        rc, out, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertNotIn('Next:', out)

    def test_structured_applied_at_is_the_raw_wire_value(self):
        self.api.get_deployment.side_effect = None
        self.api.get_deployment.return_value = _deployment(
            'd1',
            '2026-10-01T00:00:00Z',
            {
                'Status': 'SUCCEEDED',
                'AppliedMigrationNames': ['20260101000000_init.sql'],
            },
            ended='2026-10-01T00:05:00Z',
        )
        _, _, _, disp = self._run(structured=True)
        rows = {r['id']: r for r in disp.call_args[0][0]['migrations']}
        self.assertEqual(
            rows['20260101000000_init']['applied_at'],
            '2026-10-01T00:05:00Z',
        )

    def test_human_rows_show_each_migrations_own_time_and_deployment(self):
        self._use_api(*_two_runs_deployments())
        with patch(f'{_MOD}.format_timestamp', side_effect=lambda v: f'<{v}>'):
            rc, out, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn(
            '  20260101000000_init   applied  <2026-10-01T00:05:00Z>  d1\n',
            out,
        )
        self.assertIn(
            '  20260102000000_users  applied  <2026-10-02T00:05:00Z>  d2\n',
            out,
        )
        self.assertNotIn('No applied time', out)

    def test_structured_rows_name_the_deployment_that_applied_each(self):
        self._use_api(*_two_runs_deployments())
        self.local_ids.return_value = [
            '20260101000000_init',
            '20260102000000_users',
            '20260103000000_posts',
        ]
        _, _, _, disp = self._run(structured=True)
        rows = {r['id']: r for r in disp.call_args[0][0]['migrations']}
        self.assertEqual(
            {
                mid: (r['applied_at'], r['applied_by'])
                for mid, r in rows.items()
            },
            {
                '20260101000000_init': ('2026-10-01T00:05:00Z', 'd1'),
                '20260102000000_users': ('2026-10-02T00:05:00Z', 'd2'),
                '20260103000000_posts': ('', ''),
            },
        )

    def test_an_undated_migration_missing_from_the_history(self):
        # Exactly MAX_DEPLOYMENTS_SCANNED deployments: every one was read and
        # none applied init, so no older deployment can hold its applier.
        self._use_api(
            *_init_skipped_then_frontend_only(
                migration.MAX_DEPLOYMENTS_SCANNED,
            )
        )
        rc, out, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertRegex(out, r'20260101000000_init +applied\n')
        self.assertIn(
            'No applied time for 1 migration: the deployment that applied '
            "it is not in this environment's deployment history.",
            out,
        )

    def test_an_undated_migration_older_than_the_scan(self):
        self._use_api(
            *_init_skipped_then_frontend_only(
                migration.MAX_DEPLOYMENTS_SCANNED + 1,
            )
        )
        rc, out, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn(
            'No applied time for 1 migration: the deployment that applied '
            'it is not among the newest '
            f'{migration.MAX_DEPLOYMENTS_SCANNED} deployments of this '
            'environment.',
            out,
        )

    def test_an_applying_deployment_with_no_end_time_says_so(self):
        self.api.get_deployment.side_effect = None
        self.api.get_deployment.return_value = _deployment(
            'd1',
            '2026-10-01T00:00:00Z',
            {
                'Status': 'SUCCEEDED',
                'AppliedMigrationNames': ['20260101000000_init.sql'],
            },
        )
        rc, out, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertRegex(
            out,
            r'20260101000000_init +applied +\(deployment d1, no end time yet\)\n',
        )
        self.assertNotIn('No applied time', out)

    def test_no_history_says_so(self):
        self.api.get_deployment.side_effect = None
        self.api.get_deployment.return_value = {'DeploymentId': 'd1'}
        rc, out, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn('has reported a migration run yet', out)
        self.assertIn('0 applied, 2 pending', out)

    def test_an_applied_migration_with_no_file_is_flagged_missing_locally(
        self,
    ):
        # init is applied, but its file is gone: a deploy refuses migrations
        # that leave out an applied one (MISSING_APPLIED), so the pending
        # users file must not get the plain deploy hint.
        self.local_ids.return_value = ['20260102000000_users']
        _, out, _, _ = self._run()
        self.assertRegex(
            out,
            r'\n  20260101000000_init +applied, missing locally +\(deployment d1',
        )
        self.assertRegex(out, r'\n  20260102000000_users +pending\n')
        self.assertIn(
            '  1 applied migration is missing locally: a deploy refuses '
            'migrations that leave out an applied one, so restore its file '
            'in migrations/ first.\n',
            out,
        )
        self.assertIn(
            '  Fix the migrations flagged above, then apply the pending '
            'migrations:\n    aws amplifygen3 deploy --env preview\n',
            out,
        )
        self.assertNotIn('  Apply the pending migrations:\n', out)

    def test_a_pending_file_before_the_newest_applied_is_flagged_out_of_order(
        self,
    ):
        # older sorts before init, which is applied: a deploy refuses it
        # ("migration '20251231000000_older' is out of order") before any
        # deploy has failed, so the hint must not be the plain deploy.
        self.local_ids.return_value = [
            '20251231000000_older',
            '20260101000000_init',
            '20260102000000_users',
        ]
        _, out, _, _ = self._run()
        self.assertRegex(
            out,
            r'\n  20251231000000_older +pending, out of order\n',
        )
        self.assertRegex(out, r'\n  20260102000000_users +pending\n')
        self.assertIn(
            '  1 pending migration is out of order: it sorts before '
            '20260101000000_init, the newest applied migration, so a deploy '
            'refuses it. Give it a timestamp later than 20260101000000, '
            'renaming only a file no other environment has applied.\n',
            out,
        )
        self.assertIn(
            '  Fix the migrations flagged above, then apply the pending '
            'migrations:\n    aws amplifygen3 deploy --env preview\n',
            out,
        )
        self.assertNotIn('  Apply the pending migrations:\n', out)

    def test_no_migration_files_says_a_deploy_applies_none(self):
        # A bundle with no .sql file deploys config only: no migration is
        # checked, so nothing is refused yet. Only adding a file would be.
        self.local_ids.return_value = []
        _, out, _, _ = self._run()
        self.assertRegex(
            out,
            r'\n  20260101000000_init +applied, missing locally +\(deployment d1',
        )
        self.assertIn(
            '  1 applied migration is missing locally, and migrations/ holds '
            'no migration file, so a deploy applies no migrations. Restore its '
            'file before adding one: a deploy refuses migrations that leave '
            'out an applied one.\n',
            out,
        )
        self.assertNotIn('so restore its file in migrations/ first', out)
        self.assertNotIn('Next:', out)

    def test_pending_order_is_by_id_as_a_deployment_orders_its_stack(self):
        # '_a-b' sorts after '_a' as an id, the order a deployment applies its
        # stack in, so it is in order here (the local list, by file name,
        # calls it out of order).
        self._use_api(
            _deployment(
                'd1',
                '2026-10-01T00:00:00Z',
                {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260101000000_a.sql'],
                    'SkippedMigrationNames': [],
                },
            )
        )
        self.local_ids.return_value = [
            '20260101000000_a',
            '20260101000000_a-b',
        ]
        _, out, _, _ = self._run()
        self.assertRegex(out, r'\n  20260101000000_a-b +pending\n')
        self.assertNotIn('out of order', out)
        self.assertIn('  Apply the pending migrations:\n', out)
        self.assertLess(
            out.index('  20260101000000_a '),
            out.index('  20260101000000_a-b '),
        )

    def test_structured_rows_carry_each_migrations_drift(self):
        self.local_ids.return_value = [
            '20251231000000_older',
            '20260102000000_users',
        ]
        _, _, _, disp = self._run(structured=True)
        payload = disp.call_args[0][0]
        rows = {r['id']: r for r in payload['migrations']}
        self.assertEqual(
            {mid: r.get('drift') for mid, r in rows.items()},
            {
                '20251231000000_older': 'out_of_order',
                '20260101000000_init': 'missing_locally',
                '20260102000000_users': None,
            },
        )
        # The fields a reader already parses keep their names and values.
        self.assertEqual(rows['20260101000000_init']['applied'], 'yes')
        self.assertEqual(rows['20251231000000_older']['applied'], 'no')
        self.assertEqual(
            payload['pending'],
            ['20251231000000_older', '20260102000000_users'],
        )

    def test_a_drift_free_list_prints_no_drift_note(self):
        _, out, _, _ = self._run()
        self.assertNotIn('missing locally', out)
        self.assertNotIn('out of order', out)
        self.assertIn('  Apply the pending migrations:\n', out)

    def test_bad_migration_name_fails_before_wire_calls(self):
        self.local_ids.side_effect = ValueError("doesn't follow naming")
        rc, _, err, _ = self._run()
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn("doesn't follow naming", err)
        self.api.list_deployments.assert_not_called()

    def test_branch_targeting_options_are_not_offered(self):
        cmd = BackendMigrationListCommand(MagicMock())
        table = cmd._build_arg_table()
        # Exactly these: the applied set is the environment's, so no option
        # that targets one deployment or branch is accepted.
        self.assertEqual(list(table), ['app', 'env'])
        self.assertNotIn('branch-arn', table)
        self.assertNotIn('deployment-id', table)
        self.assertNotIn('backend-branch-arn', table)

    def test_branch_arn_is_refused_by_the_parser(self):
        # The cloud list takes no --branch-arn: the parser refuses it
        # rather than ignore it and show another branch's migrations.
        cmd = BackendMigrationListCommand(_parsing_session())
        arn = (
            'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
            'environment/production/branch/production'
        )
        # The CLI driver reports this as a usage error, exit code 252.
        with (
            patch('sys.stdout', new_callable=io.StringIO),
            patch('sys.stderr', new_callable=io.StringIO),
        ):
            with self.assertRaises(ParamValidationError) as raised:
                cmd(['--branch-arn', arn], _parsed_globals())
        self.assertIn('Unknown options: --branch-arn', str(raised.exception))
        self.client_cls.assert_not_called()
        self.local_ids.assert_not_called()

    def test_env_is_still_accepted_by_the_parser(self):
        cmd = BackendMigrationListCommand(_parsing_session())
        with (
            patch('sys.stdout', new_callable=io.StringIO),
            patch('sys.stderr', new_callable=io.StringIO),
            patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
        ):
            rc = cmd(['--env', 'production'], _parsed_globals())
        self.assertEqual(rc, 0)
        self.api.list_deployments.assert_called_once_with(
            'my-app',
            'production',
        )


class TestMigrationListLatestDeploymentOutcome(unittest.TestCase):
    """The latest-run line reflects what the deployment actually did: a
    deployment made before the app had a backend is not a migration run, and
    a deployment that failed before migrating says why, not just
    NOT_STARTED."""

    setUp = TestBackendMigrationListCommand.setUp
    _use_api = TestBackendMigrationListCommand._use_api
    _run = TestBackendMigrationListCommand._run

    def test_frontend_only_production_deployment_is_not_reported(self):
        # my-app: production's only deployment predates the backend.
        self._use_api(_frontend_only_deployment('7f9wuvx1ud'))
        self.local_ids.return_value = ['20261109184140_create_notes']
        rc, out, _, _ = self._run(_parsed_args(env='production'))
        self.assertEqual(rc, 0)
        self.assertIn('0 applied, 1 pending', out)
        self.assertIn('has reported a migration run yet', out)
        self.assertNotIn('failed', out)
        self.assertNotIn('NOT_STARTED', out)
        self.assertRegex(out, r'20261109184140_create_notes +pending\n')
        self.assertIn(
            '  Apply the pending migrations:\n'
            '    aws amplifygen3 deploy --env production\n',
            out,
        )
        self.assertNotIn('deployment get', out)

    def test_frontend_only_deployment_has_no_structured_latest(self):
        self._use_api(_frontend_only_deployment('7f9wuvx1ud'))
        _, _, _, disp = self._run(
            _parsed_args(env='production'),
            structured=True,
        )
        self.assertIsNone(disp.call_args[0][0]['latestMigration'])

    def test_failed_deployment_names_its_own_failure(self):
        self._use_api(_failed_before_migration_deployment('dfail'))
        rc, out, _, _ = self._run(_parsed_args(env='production'))
        self.assertEqual(rc, 0)
        self.assertIn(
            '  Latest deployment dfail failed before running migrations '
            '(BUILD_FAILED): npm run build exited with code 1.\n'
            '  No migrations were applied.\n',
            out,
        )
        self.assertNotIn('Latest migration run', out)

    def test_failed_deployment_puts_deployment_get_before_redeploy(self):
        self._use_api(_failed_before_migration_deployment('dfail'))
        _, out, _, _ = self._run(_parsed_args(env='production'))
        get_line = (
            '  See why the latest deployment failed:\n'
            '    aws amplifygen3 deployment get --id dfail --env production\n'
        )
        deploy_line = (
            '  After fixing it, apply the pending migrations:\n'
            '    aws amplifygen3 deploy --env production\n'
        )
        self.assertIn(get_line, out)
        self.assertIn(deploy_line, out)
        self.assertLess(out.index(get_line), out.index(deploy_line))

    def test_failed_deployment_structured_carries_both_outcomes(self):
        self._use_api(_failed_before_migration_deployment('dfail'))
        _, _, _, disp = self._run(structured=True)
        self.assertEqual(
            disp.call_args[0][0]['latestMigration'],
            {
                'deploymentId': 'dfail',
                'status': 'NOT_STARTED',
                'deploymentStatus': 'FAILED',
                'deploymentStatusReasonCode': 'BUILD_FAILED',
                'deploymentStatusReason': 'npm run build exited with code 1.',
            },
        )

    def test_failed_deployment_without_details_still_says_it_failed(self):
        self._use_api(
            _deployment(
                'dfail',
                '2026-11-09T19:00:00Z',
                {'Status': 'NOT_STARTED'},
                Status='FAILED',
            )
        )
        _, out, _, _ = self._run()
        self.assertIn(
            '  Latest deployment dfail failed before running migrations\n',
            out,
        )

    def test_a_running_migration_is_the_latest_run_without_a_reason(self):
        self._use_api(
            _deployment(
                'd2',
                '2026-11-09T19:00:00Z',
                {'Status': 'IN_PROGRESS'},
                Status='RUNNING',
                Branch=_BRANCH,
            )
        )
        _, out, _, _ = self._run()
        self.assertIn(
            '  Latest migration run: IN_PROGRESS (deployment d2)\n',
            out,
        )
        self.assertNotIn('failed', out)

    def test_a_failed_migration_shows_the_deployment_reason(self):
        # The migration itself failed (not the deployment before it): the
        # step has no reason of its own, so the deployment's is shown.
        self._use_api(
            _deployment(
                'd1',
                '2026-11-09T19:00:00Z',
                {
                    'Status': 'FAILED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
                Status='FAILED',
                StatusReasonCode='MIGRATION_FAILED',
                StatusReason='Database migration 2 failed.',
                Branch=_BRANCH,
            )
        )
        _, out, _, _ = self._run()
        self.assertIn(
            '  Latest migration run: FAILED (Database migration 2 failed.) '
            '(deployment d1)\n',
            out,
        )
        self.assertNotIn('failed before running migrations', out)

    def test_a_failed_migration_run_points_at_its_failure_before_a_deploy(
        self,
    ):
        # An out-of-order file fails every deploy until it is
        # fixed, so "apply the pending migrations" alone sends the caller
        # into the same failure.
        self._use_api(
            _deployment(
                'd1',
                '2026-11-09T19:00:00Z',
                {
                    'Status': 'FAILED',
                    'AppliedMigrationNames': [],
                    'SkippedMigrationNames': ['20260101000000_init.sql'],
                },
                Status='FAILED',
                StatusReasonCode='MIGRATION_FAILED',
                StatusReason="migration '20251231000000_older' is out of order",
                Branch=_BRANCH,
            )
        )
        self.local_ids.return_value = [
            '20251231000000_older',
            '20260101000000_init',
        ]
        _, out, _, _ = self._run()
        get_line = (
            "  See the failed migration run's error and logs:\n"
            '    aws amplifygen3 deployment get --id d1 --env preview\n'
        )
        deploy_line = (
            '  Fix what it reports, then apply the pending migrations:\n'
            '    aws amplifygen3 deploy --env preview\n'
        )
        self.assertIn(get_line, out)
        self.assertIn(deploy_line, out)
        self.assertLess(out.index(get_line), out.index(deploy_line))
        self.assertNotIn('  Apply the pending migrations:\n', out)
        # The failed run's own steps come first; the row still says why.
        self.assertRegex(
            out,
            r'\n  20251231000000_older +pending, out of order\n',
        )
        self.assertNotIn('  Fix the migrations flagged above', out)

    def test_the_old_migration_execution_field_is_not_read(self):
        # The service replaced MigrationExecution with Steps.Migration.
        self._use_api(
            {
                'DeploymentId': 'd1',
                'CreatedAt': '2026-11-09T19:00:00Z',
                'Status': 'SUCCEEDED',
                'MigrationExecution': {
                    'Status': 'SUCCEEDED',
                    'AppliedMigrationNames': ['20260101000000_init.sql'],
                },
            }
        )
        _, out, _, _ = self._run()
        self.assertIn('0 applied, 2 pending', out)


class TestRegistration(unittest.TestCase):
    def test_top_level_registers_migration_list(self):
        groups = {
            s['name']: s['command_class'] for s in AmplifyCommand.SUBCOMMANDS
        }
        self.assertIs(groups['migration'], BackendMigrationCommand)
        leaves = [s['name'] for s in BackendMigrationCommand.SUBCOMMANDS]
        self.assertEqual(leaves, ['list'])
