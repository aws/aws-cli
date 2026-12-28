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
"""Unit tests for ``aws amplifygen3 backend seed`` and its relay edge."""

import io
import os
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3 import dbexec_core
from awscli.customizations.amplifygen3.backend import _db
from awscli.customizations.amplifygen3.backend.command import BackendCommand
from awscli.customizations.amplifygen3.backend.db import _leaf
from awscli.customizations.amplifygen3.backend.seed import BackendSeedCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    ConfigError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.testutils import skip_if_windows
from tests.unit.customizations.amplifygen3 import fake_pg_client
from tests.unit.customizations.amplifygen3.step_order import step

# The environment's single branch, as ``single_branch_arn`` resolves it.
# Deliberately a different branch from ``_BRANCH_ARN`` so a test can tell
# which resolution path ran.
_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/'
    'preview/branch/default'
)
_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app'
    '/environment/preview/branch/main'
)
# The branch's relay connection, as GetBranch reports it, and the Sign-In
# token the seed logs in with.
_RELAY_BACKEND = {
    'Status': 'READY',
    'DatabaseConnection': {
        'Host': 'db.example.com',
        'Port': 5432,
        'Username': 'amplify_admin',
        'DatabaseName': 'main',
    },
}
_SIGNED_IN = {'token': 'secret-token', 'expiresAt': '2026-09-29T22:00:00Z'}
_SEED = 'backend.seed'
# No host psql named: psql runs in the local backend image.
_NO_HOST_PSQL = {
    _db.PSQL_ENV_VAR: '',
}
# What resolving psql in the local backend image raises with Docker down
# (pg_container.container_client).
_RUNTIME_DOWN = ConfigError(
    'Docker is not running or not installed. The deployed database commands '
    'run psql in a container.',
    code='CONTAINER_RUNTIME_NOT_FOUND',
)


def _parsed_args(
    env=None,
    file=None,
    psql=None,
    branch_arn=None,
    branch_name=None,
    deployment_id=None,
    aws_signin=False,
):
    args = MagicMock()
    args.env = env
    args.app = None
    args.config = None
    args.file = file
    args.psql = psql
    args.branch_arn = branch_arn
    args.branch_name = branch_name
    args.deployment_id = deployment_id
    args.aws_signin = aws_signin
    return args


def _parsed_globals(output=None):
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = output
    pg.query = None
    pg.color = 'off'
    return pg


def _api(deployments=None, branch=True):
    api = MagicMock()
    api.list_deployments.return_value = (
        [{'DeploymentId': 'd1'}] if deployments is None else deployments
    )
    api.get_deployment.return_value = (
        {'Branch': {'BranchName': 'default', 'BranchArn': _ARN}}
        if branch
        else {}
    )
    api.get_branch.return_value = {'Backend': dict(_RELAY_BACKEND)}
    return api


def _run_seed(args=None, globals_=None, session=None):
    """Run ``backend seed``; return ``(rc, stdout, stderr)``."""
    cmd = BackendSeedCommand(session or MagicMock())
    out, err = io.StringIO(), io.StringIO()
    with (
        patch('sys.stdout', out),
        patch('sys.stderr', err),
        patch(
            'awscli.customizations.amplifygen3.base.TelemetryRecorder',
        ),
    ):
        rc = cmd._run_main(
            args or _parsed_args(), globals_ or _parsed_globals()
        )
    return rc, out.getvalue(), err.getvalue()


class TestResolvePsql(unittest.TestCase):
    def _run(
        self, banner=None, error=None, explicit='/usr/bin/psql', env=None
    ):
        check = MagicMock(return_value=banner, side_effect=error)
        container = MagicMock(return_value='container-client')
        with (
            patch.object(_db.subprocess, 'check_output', check),
            patch.object(_db.pg_container, 'container_client', container),
            patch.dict(_db.os.environ, env or {}, clear=False),
        ):
            if env is None:
                _db.os.environ.pop(_db.PSQL_ENV_VAR, None)
            return _db.resolve_psql(explicit), check

    def test_named_psql_16(self):
        path, _ = self._run('psql (PostgreSQL) 16.4\n')
        self.assertEqual(path, '/usr/bin/psql')

    def test_explicit_wins_over_env(self):
        path, check = self._run(
            'psql (PostgreSQL) 17.0\n',
            explicit='/opt/psql',
            env={_db.PSQL_ENV_VAR: '/env/psql'},
        )
        self.assertEqual(path, '/opt/psql')
        self.assertEqual(check.call_args[0][0][0], '/opt/psql')

    def test_env_names_the_host_psql(self):
        path, _ = self._run(
            'psql (PostgreSQL) 16.0\n',
            explicit=None,
            env={_db.PSQL_ENV_VAR: '/env/psql'},
        )
        self.assertEqual(path, '/env/psql')

    def test_unnamed_psql_runs_in_the_local_backend_image(self):
        # A psql on PATH is not consulted: only a named one runs on the host.
        with patch('shutil.which', return_value='/usr/bin/psql'):
            client, check = self._run(explicit=None)
        self.assertEqual(client, 'container-client')
        check.assert_not_called()

    def test_too_old(self):
        with self.assertRaises(ConfigError) as cm:
            self._run('psql (PostgreSQL) 15.2\n')
        self.assertIn('version 15', str(cm.exception))

    def test_unrunnable_names_the_os_error(self):
        with self.assertRaises(ConfigError) as cm:
            self._run(error=PermissionError(13, 'Permission denied'))
        self.assertIn('Permission denied', str(cm.exception))
        self.assertIn('PostgreSQL 16+ psql', cm.exception.hint)
        self.assertIn('local backend image', cm.exception.hint)

    def test_not_psql_banner_says_what_it_printed(self):
        with self.assertRaises(ConfigError) as cm:
            self._run('v20.1.0\n')
        self.assertIn('not a PostgreSQL client', str(cm.exception))
        self.assertIn(
            '"/usr/bin/psql --version" printed "v20.1.0"', str(cm.exception)
        )
        self.assertIn('PostgreSQL 16+ psql', cm.exception.hint)

    def test_probe_timeout_is_not_reported_as_a_missing_client(self):
        # A psql that starts but is slow to answer (a wrapper that starts a
        # container, a loaded host) is there: installing psql does not help.
        with self.assertRaises(ConfigError) as cm:
            self._run(
                error=subprocess.TimeoutExpired(
                    ['/usr/bin/psql', '--version'],
                    5,
                )
            )
        message = str(cm.exception)
        self.assertIn('did not print its version within', message)
        self.assertIn(f'{_db.VERSION_PROBE_TIMEOUT_SECS} seconds', message)
        self.assertNotIn('Install', cm.exception.hint)

    def test_probe_failure_carries_the_clients_own_error(self):
        with self.assertRaises(ConfigError) as cm:
            self._run(
                error=subprocess.CalledProcessError(
                    125,
                    ['/usr/bin/psql', '--version'],
                    output='',
                    stderr=(
                        "Unable to find image 'postgres:16' locally\n"
                        'docker: Cannot connect to the Docker daemon.\n'
                    ),
                )
            )
        message = str(cm.exception)
        self.assertIn('exited 125', message)
        self.assertIn('Cannot connect to the Docker daemon', message)
        self.assertNotIn('Install', cm.exception.hint)

    def test_probe_captures_stderr(self):
        # The client's stderr is read into the error, not left on the
        # user's terminal ahead of it.
        _, check = self._run('psql (PostgreSQL) 16.4\n')
        self.assertEqual(check.call_args[1]['stderr'], subprocess.PIPE)
        self.assertEqual(
            check.call_args[1]['timeout'],
            _db.VERSION_PROBE_TIMEOUT_SECS,
        )


class TestRunSql(unittest.TestCase):
    _CONN = {
        'endpoint': 'db.example.com',
        'port': '5432',
        'username': 'u',
        'database': 'd',
        'token': 'secret-token',
    }

    def test_argv_matches_the_backend_and_token_in_env(self):
        done = subprocess.CompletedProcess([], 0, stdout=b'', stderr=b'')
        with patch.object(_db.subprocess, 'run', return_value=done) as run:
            _db.run_sql(
                'psql',
                self._CONN,
                'insert 1;',
                psql_args=['--single-transaction'],
            )
        argv = run.call_args[0][0]
        kwargs = run.call_args[1]
        self.assertEqual(
            argv[:9],
            [
                'psql',
                '-h',
                'db.example.com',
                '-p',
                '5432',
                '-U',
                'u',
                '-d',
                'd',
            ],
        )
        self.assertIn('ON_ERROR_STOP=1', argv)
        self.assertIn('--single-transaction', argv)
        # The reference psql argv, plus -X (no ~/.psqlrc) and
        # VERBOSITY=verbose (the SQLSTATE in errors).
        self.assertEqual(
            argv[9:],
            [
                '-w',
                '-X',
                '-v',
                'ON_ERROR_STOP=1',
                '-v',
                'VERBOSITY=verbose',
                '--single-transaction',
                '-c',
                'insert 1;',
            ],
        )
        self.assertIsNone(kwargs['input'])
        # The token travels in the environment only, never in argv.
        self.assertNotIn('secret-token', ' '.join(argv))
        self.assertEqual(kwargs['env']['PGPASSWORD'], 'secret-token')
        self.assertEqual(kwargs['env']['PGSSLMODE'], 'verify-full')
        self.assertEqual(kwargs['env']['PGSSLROOTCERT'], 'system')

    def test_sql_too_large_for_argv_rides_stdin(self):
        sql = 'insert 1;' + ' ' * dbexec_core.ARGV_SQL_MAX_BYTES
        done = subprocess.CompletedProcess(
            [],
            0,
            stdout=b'',
            stderr=dbexec_core.PSQL_STDIN_READ.encode() + b'\n',
        )
        with patch.object(_db.subprocess, 'run', return_value=done) as run:
            _db.run_sql(
                'psql', self._CONN, sql, psql_args=['--single-transaction']
            )
        argv = run.call_args[0][0]
        self.assertEqual(
            argv[9:],
            [
                '-w',
                '-X',
                '-v',
                'ON_ERROR_STOP=1',
                '-v',
                'VERBOSITY=verbose',
                '--single-transaction',
                '-f',
                '-',
            ],
        )
        self.assertEqual(
            run.call_args[1]['input'],
            dbexec_core.encode_client_input(
                dbexec_core.psql_stdin_script(sql)
            ),
        )

    def test_a_client_that_reads_no_stdin_is_an_error_not_a_success(self):
        # A wrapper that never hands psql its standard input exits 0 having
        # run nothing; reporting that as applied would be wrong.
        sql = 'insert 1;' + ' ' * dbexec_core.ARGV_SQL_MAX_BYTES
        done = subprocess.CompletedProcess([], 0, stdout=b'', stderr=b'')
        with patch.object(_db.subprocess, 'run', return_value=done):
            with self.assertRaises(_db.AmplifyError) as cm:
                _db.run_sql('/opt/psql-wrapper', self._CONN, sql)
        self.assertEqual(str(cm.exception), dbexec_core.STDIN_UNREAD_MESSAGE)
        self.assertIn('/opt/psql-wrapper', cm.exception.hint)

    def test_sql_error_raises_with_stderr(self):
        done = subprocess.CompletedProcess(
            [],
            3,
            stdout=b'',
            stderr=b'ERROR: relation "x" does not exist',
        )
        with patch.object(_db.subprocess, 'run', return_value=done):
            with self.assertRaises(_db.AmplifyError) as cm:
                _db.run_sql('psql', self._CONN, 'insert 1;')
        self.assertIn('relation "x"', str(cm.exception))

    def test_stdin_sql_error_reads_as_psql_c_words_it(self):
        sql = 'select * from x;' + ' ' * dbexec_core.ARGV_SQL_MAX_BYTES
        done = subprocess.CompletedProcess(
            [],
            3,
            stdout=b'',
            stderr=(
                dbexec_core.PSQL_STDIN_READ + '\n'
                'psql:<stdin>:2: ERROR:  relation "x" does not exist\n'
                'LINE 1: select * from x;\n'
            ).encode(),
        )
        with patch.object(_db.subprocess, 'run', return_value=done):
            with self.assertRaises(_db.AmplifyError) as cm:
                _db.run_sql('psql', self._CONN, sql)
        self.assertEqual(
            str(cm.exception),
            'ERROR:  relation "x" does not exist\nLINE 1: select * from x;',
        )

    def test_stdin_run_killed_after_reading_reports_its_stdout(self):
        # Killed after reading the script (OOM, say), psql leaves only the
        # marker on stderr: the error is its stdout, as under -c.
        sql = 'insert 1;' + ' ' * dbexec_core.ARGV_SQL_MAX_BYTES
        done = subprocess.CompletedProcess(
            [],
            137,
            stdout=b'partial out\n',
            stderr=dbexec_core.PSQL_STDIN_READ.encode() + b'\n',
        )
        with patch.object(_db.subprocess, 'run', return_value=done):
            with self.assertRaises(_db.AmplifyError) as cm:
                _db.run_sql('psql', self._CONN, sql)
        self.assertEqual(str(cm.exception), 'partial out')
        self.assertEqual(cm.exception.hint, 'psql exited 137.')


class TestBackendSeedCommand(unittest.TestCase):
    def setUp(self):
        self.api = _api()
        self.seed_path = MagicMock()
        self.seed_path.name = 'seed.sql'
        patches = [
            patch(
                f'awscli.customizations.amplifygen3.{_SEED}.AmplifyApiClient',
                return_value=self.api,
            ),
            patch(
                'awscli.customizations.amplifygen3.backend.utils.'
                '_resolve_app_or_exit',
                return_value='my-app',
            ),
            patch(
                f'awscli.customizations.amplifygen3.{_SEED}.seed_core.'
                'resolve_seed_path',
                return_value=self.seed_path,
            ),
            patch.object(_db, 'resolve_psql', return_value='/usr/bin/psql'),
            patch(
                'awscli.customizations.amplifygen3.backend.utils.'
                'single_branch_arn',
                return_value=_ARN,
            ),
        ]
        mocks = [p.start() for p in patches]
        self.resolve_psql = mocks[3]
        self.resolve_arn = mocks[4]
        self.read = patch(
            f'awscli.customizations.amplifygen3.{_SEED}.seed_core.'
            'read_seed_file',
            return_value='insert into t values (1);',
        ).start()
        self.addCleanup(patch.stopall)
        self.run_sql = patch.object(_db, 'run_sql', return_value='').start()
        self.signin = patch(
            f'awscli.customizations.amplifygen3.{_SEED}.ensure_signed_in',
            return_value=dict(_SIGNED_IN),
        ).start()

    def _run(self, args=None, globals_=None):
        return _run_seed(args, globals_)

    def test_happy_path_defaults_to_preview(self):
        rc, out, _ = self._run()
        self.assertEqual(rc, 0)
        # pick: an interactive run with several branches lets the user choose.
        self.resolve_arn.assert_called_once_with(
            self.api,
            'my-app',
            'preview',
            pick=True,
            by_name=True,
        )
        # The relay connection of the resolved branch, signed in once.
        self.api.get_branch.assert_called_once_with(
            'my-app', 'preview', 'default'
        )
        self.signin.assert_called_once()
        psql, conn, sql = self.run_sql.call_args[0]
        self.assertEqual(psql, '/usr/bin/psql')
        self.assertEqual(conn['token'], 'secret-token')
        self.assertEqual(sql, 'insert into t values (1);')
        self.assertEqual(
            self.run_sql.call_args[1]['psql_args'],
            ['--single-transaction'],
        )
        self.assertIn("Applied seed.sql to environment 'preview'", out)
        self.assertNotIn('secret-token', out)

    def test_env_and_psql_forwarded(self):
        session = MagicMock()
        rc, _, _ = _run_seed(
            _parsed_args(
                env='production',
                psql='/opt/psql',
            ),
            session=session,
        )
        self.assertEqual(rc, 0)
        # The session pulls the image and the command's output reports it.
        self.resolve_psql.assert_called_once()
        self.assertEqual(self.resolve_psql.call_args.args, ('/opt/psql',))
        self.assertEqual(
            set(self.resolve_psql.call_args.kwargs), {'session', 'out'}
        )
        self.assertIs(self.resolve_psql.call_args.kwargs['session'], session)
        self.assertIsInstance(
            self.resolve_psql.call_args.kwargs['out'],
            _leaf.AmplifyOutput,
        )
        # Seed SQL is the user's: it may read standard input (COPY FROM STDIN).
        self.assertTrue(self.run_sql.call_args.kwargs['user_sql'])
        self.resolve_arn.assert_called_once_with(
            self.api,
            'my-app',
            'production',
            pick=True,
            by_name=True,
        )

    def test_seeds_through_the_relay_where_the_branch_has_one(self):
        self.api.get_branch.return_value = {
            'Backend': {
                'DatabaseConnection': {
                    'Host': 'relay.example',
                    'Port': 5432,
                    'Username': 'amplify_admin',
                    'DatabaseName': 'main',
                }
            }
        }
        with patch(
            f'awscli.customizations.amplifygen3.{_SEED}.ensure_signed_in',
            return_value={'token': 'ASOAsignin'},
        ):
            rc, out, _ = self._run()
        self.assertEqual(rc, 0)
        _, conn, _ = self.run_sql.call_args[0]
        self.assertEqual(conn['endpoint'], 'relay.example')
        self.assertEqual(conn['token'], 'ASOAsignin')
        self.assertNotIn('ASOAsignin', out)

    # A refused login said "psql exited 2."
    def test_a_refused_login_names_the_connect_grant(self):
        self.run_sql.side_effect = _db.AmplifyError(
            'psql: error: connection to server failed: FATAL:  IAM '
            'authentication failed',
            hint='psql exited 2.',
        )
        rc, _, err = self._run()
        self.assertNotEqual(rc, 0)
        self.assertIn('IAM authentication failed', err)
        self.assertIn(
            'Hint: If the relay refused the sign-in, check that your AWS '
            f'identity is allowed amplifygen3:Connect on {_ARN}.',
            err,
        )
        self.assertNotIn('psql exited 2.', err)

    def test_other_psql_failures_keep_their_hint(self):
        self.run_sql.side_effect = _db.AmplifyError(
            'ERROR:  42P01: relation "t" does not exist',
            hint='psql exited 3.',
        )
        rc, _, err = self._run()
        self.assertNotEqual(rc, 0)
        self.assertIn('Hint: psql exited 3.', err)

    def test_a_branch_without_a_relay_fails_with_the_next_step(self):
        self.api.get_branch.return_value = {'Backend': {'Status': 'PAUSED'}}
        for aws_signin in (False, True):
            with self.subTest(aws_signin=aws_signin):
                rc, _, err = self._run(_parsed_args(aws_signin=aws_signin))
                self.assertEqual(rc, CONFIGURATION_ERROR_RC, err)
                self.assertIn('its backend is PAUSED', err)
                self.assertIn(
                    'aws amplifygen3 backend resume --app my-app', err
                )
        self.signin.assert_not_called()
        self.run_sql.assert_not_called()

    def test_branch_arn_skips_resolution(self):
        rc, out, _ = self._run(_parsed_args(branch_arn=_BRANCH_ARN))
        self.assertEqual(rc, 0)
        self.resolve_arn.assert_not_called()
        self.api.get_branch.assert_called_once_with(
            'my-app', 'preview', 'main'
        )
        self.assertIn(f'Applied seed.sql to {_BRANCH_ARN}', out)

    def test_deployment_id_targets_that_deployments_branch(self):
        """-d selects the branch THAT deployment ran against.

        Not the environment's branch: an environment can hold more than
        one once ``backend restore`` has added one, and handing back a
        different branch's data would be silent corruption of intent.
        """
        self.api.get_deployment.return_value = {
            'Branch': {'BranchName': 'main', 'BranchArn': _BRANCH_ARN},
        }
        rc, _, _ = self._run(_parsed_args(deployment_id='abcde12345'))
        self.assertEqual(rc, 0)
        self.api.get_deployment.assert_called_once_with(
            'my-app',
            'preview',
            'abcde12345',
        )
        self.api.get_branch.assert_called_once_with(
            'my-app', 'preview', 'main'
        )
        # The environment-wide resolver is bypassed entirely.
        self.resolve_arn.assert_not_called()

    def test_deployment_without_a_branch_does_not_fall_back(self):
        """A deployment reporting no branch is an error, not a silent
        switch to the environment's branch."""
        self.api.get_deployment.return_value = {}
        rc, _, err = self._run(_parsed_args(deployment_id='abcde12345'))
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('reports no branch', err)
        self.api.get_branch.assert_not_called()
        self.signin.assert_not_called()

    def test_another_environments_deployment_is_not_found(self):
        """GetDeployment answers for another environment's id too, and its
        Branch is then that environment's database: refused, before any
        login or SQL."""
        self.api.get_deployment.return_value = {
            'EnvironmentName': 'production',
            'Branch': {'BranchName': 'main', 'BranchArn': _BRANCH_ARN},
        }
        rc, _, err = self._run(_parsed_args(deployment_id='abcde12345'))
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn(
            "Deployment 'abcde12345' was not found in environment "
            "'preview' of app 'my-app'. It is a deployment of environment "
            "'production'.",
            err,
        )
        self.api.get_branch.assert_not_called()
        self.signin.assert_not_called()
        self.run_sql.assert_not_called()

    def test_this_environments_deployment_is_used(self):
        self.api.get_deployment.return_value = {
            'EnvironmentName': 'preview',
            'Branch': {'BranchName': 'main', 'BranchArn': _BRANCH_ARN},
        }
        rc, _, _ = self._run(_parsed_args(deployment_id='abcde12345'))
        self.assertEqual(rc, 0)
        self.api.get_branch.assert_called_once_with(
            'my-app', 'preview', 'main'
        )

    def test_structured_output_omits_token(self):
        with (
            patch(
                f'awscli.customizations.amplifygen3.{_SEED}.'
                'wants_structured_output',
                return_value=True,
            ),
            patch.object(BackendSeedCommand, '_display_structured') as disp,
        ):
            rc, _, _ = self._run()
        self.assertEqual(rc, 0)
        payload = disp.call_args[0][0]
        self.assertEqual(payload['applied'], True)
        self.assertEqual(payload['branchArn'], _ARN)
        self.assertNotIn('backendBranchArn', payload)
        self.assertEqual(payload['environment'], 'preview')
        self.assertNotIn('secret-token', repr(payload))

    def test_missing_seed_file(self):
        self.read.side_effect = FileNotFoundError()
        rc, _, err = self._run()
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('No seed file found at seed.sql', err)
        self.resolve_arn.assert_not_called()

    def test_empty_seed_file_is_noop(self):
        self.read.return_value = '  \n'
        rc, out, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn('nothing to seed', out)
        self.resolve_psql.assert_not_called()
        self.resolve_arn.assert_not_called()

    def test_a_missing_client_fails_after_the_target_before_the_token(self):
        self.resolve_psql.side_effect = ConfigError('psql is not on PATH.')
        rc, _, err = self._run()
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('psql is not on PATH', err)
        self.resolve_arn.assert_called_once()
        self.signin.assert_not_called()

    # Resolving psql can pull the local backend image (minutes on a machine
    # without it) and fails with Docker down, so every check that needs no
    # image comes first and only the token is minted after it.
    def test_the_target_comes_before_the_image_and_the_token_after_it(self):
        order = []
        self.resolve_arn.side_effect = step(order, 'target', _ARN)
        self.api.get_branch.side_effect = step(
            order,
            'relay',
            {'Backend': dict(_RELAY_BACKEND)},
        )
        self.resolve_psql.side_effect = step(order, 'client', '/usr/bin/psql')
        self.signin.side_effect = step(order, 'mint', dict(_SIGNED_IN))
        rc, _, err = self._run()
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            order,
            ['target', 'relay', 'client', 'mint'],
            'seed resolved psql (which can pull the local backend image) '
            'before its target, or minted the token before psql',
        )

    def test_a_target_error_wins_over_docker_being_down(self):
        self.resolve_psql.side_effect = _RUNTIME_DOWN
        self.resolve_arn.side_effect = AmplifyResourceNotFoundError(
            "App with name 'gone' not found",
        )
        rc, _, err = self._run()
        self.assertIn(
            "App with name 'gone' not found",
            err,
            'seed hid the missing app behind Docker being down',
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.resolve_psql.assert_not_called()

    # psql in the container would run the file command on its own
    # filesystem. The refusal needs only the SQL and whether a host psql is
    # named, so it comes before the image pull, the branch lookup and the
    # login, as db query's does.
    def test_a_file_command_is_refused_before_the_image_or_the_login(self):
        self.read.return_value = "\\copy t to 'x.csv' csv"
        self.resolve_psql.side_effect = _RUNTIME_DOWN
        with patch.dict(os.environ, _NO_HOST_PSQL):
            rc, _, err = self._run()
        self.assertIn(
            'would use a file inside the container',
            err,
            'seed reached the image before refusing the file ' 'command',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--psql', err)
        self.resolve_psql.assert_not_called()
        self.resolve_arn.assert_not_called()
        self.signin.assert_not_called()
        self.run_sql.assert_not_called()

    def test_a_host_psql_runs_a_file_command(self):
        self.read.return_value = "\\copy t to 'x.csv' csv"
        with patch.dict(os.environ, _NO_HOST_PSQL):
            rc, _, err = self._run(_parsed_args(psql='/usr/bin/psql'))
        self.assertEqual(rc, 0, err)
        self.run_sql.assert_called_once()

    def test_no_backend_branch(self):
        self.resolve_arn.side_effect = AmplifyResourceNotFoundError(
            'has no backend branch',
        )
        rc, _, err = self._run()
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('has no backend branch', err)
        self.run_sql.assert_not_called()

    def test_sql_error(self):
        self.run_sql.side_effect = _db.AmplifyError('ERROR: boom')
        rc, out, err = self._run()
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('ERROR: boom', err)
        self.assertNotIn('Applied', out)


class TestBackendSeedLargeFile(unittest.TestCase):
    """``backend seed`` of files larger than one argv string may hold.

    Runs the real psql edge against a stand-in psql (see
    :mod:`fake_pg_client`) at the sizes the end-to-end evaluation used.
    """

    def setUp(self):
        self.api = _api()
        for p in (
            patch(
                f'awscli.customizations.amplifygen3.{_SEED}.AmplifyApiClient',
                return_value=self.api,
            ),
            patch(
                'awscli.customizations.amplifygen3.backend.utils.'
                '_resolve_app_or_exit',
                return_value='my-app',
            ),
            patch(
                'awscli.customizations.amplifygen3.backend.utils.'
                'single_branch_arn',
                return_value=_ARN,
            ),
            patch(
                f'awscli.customizations.amplifygen3.{_SEED}.ensure_signed_in',
                return_value=dict(_SIGNED_IN),
            ),
        ):
            p.start()
        self.addCleanup(patch.stopall)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.psql = fake_pg_client.write_fake_pg_client(self.dir)

    @skip_if_windows('The stand-in psql starts through a #! line.')
    def test_applies_files_larger_than_one_argv_string(self):
        for size in (
            fake_pg_client.OVER_ONE_ARGV_STRING,
            fake_pg_client.TWO_MIB,
        ):
            with self.subTest(size=size):
                path = os.path.join(self.dir, f'seed-{size}.sql')
                with open(path, 'w', encoding='utf-8') as f:
                    f.write(fake_pg_client.sql_of_size(size))
                rc, out, err = _run_seed(
                    _parsed_args(file=path, psql=self.psql),
                )
                self.assertEqual(rc, 0, err)
                self.assertIn(f'Applied seed-{size}.sql', out)
                self.assertEqual(
                    fake_pg_client.received_bytes(self.psql),
                    size,
                )

    @skip_if_windows('The stand-in psql starts through a #! line.')
    def test_a_wrapper_that_drops_stdin_does_not_report_applied(self):
        psql = fake_pg_client.write_fake_pg_client(
            self.dir,
            name='psql-no-stdin',
            drops_stdin=True,
        )
        path = os.path.join(self.dir, 'seed.sql')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(
                fake_pg_client.sql_of_size(
                    fake_pg_client.OVER_ONE_ARGV_STRING,
                )
            )
        rc, out, err = _run_seed(_parsed_args(file=path, psql=psql))
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('read no SQL on its standard input', err)
        self.assertNotIn('Applied', out)


class TestBackendCommand(unittest.TestCase):
    def test_registers_seed(self):
        names = [s['name'] for s in BackendCommand.SUBCOMMANDS]
        self.assertIn('seed', names)
