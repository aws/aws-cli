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
"""Unit tests for ``aws amplifygen3 db`` and its cloud target."""

import ast
import errno
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import jmespath

from awscli.argparser import ArgTableArgParser
from awscli.customizations.amplifygen3 import db_commands_core, dbexec_core
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand
from awscli.customizations.amplifygen3.backend import _db
from awscli.customizations.amplifygen3.backend.db import _leaf, relay
from awscli.customizations.amplifygen3.backend.db import (
    inspect as inspect_mod,
)
from awscli.customizations.amplifygen3.backend.db import lint as lint_mod
from awscli.customizations.amplifygen3.backend.db.command import (
    BackendDbCommand,
)
from awscli.customizations.amplifygen3.backend.db.connect import (
    BackendDbConnectCommand,
)
from awscli.customizations.amplifygen3.backend.db.dump import (
    BackendDbDumpCommand,
)
from awscli.customizations.amplifygen3.backend.db.inspect import (
    BackendDbInspectCommand,
)
from awscli.customizations.amplifygen3.backend.db.lint import (
    BackendDbLintCommand,
)
from awscli.customizations.amplifygen3.backend.db.query import (
    BackendDbQueryCommand,
)
from awscli.customizations.amplifygen3.backend.db.report import (
    BackendDbReportCommand,
)
from awscli.customizations.amplifygen3.backend.db.token import (
    BackendDbTokenCommand,
)
from awscli.customizations.amplifygen3.backend.gen_types import (
    BackendGenTypesCommand,
)
from awscli.customizations.amplifygen3.backend.seed import BackendSeedCommand
from awscli.customizations.amplifygen3.error_category import CUSTOMER_ERROR
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AuthError,
    ConfigError,
    ReportedFailure,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.local import _image as local_image
from awscli.customizations.amplifygen3.local import _runtime as local_runtime
from awscli.customizations.amplifygen3.local.db import _leaf as local_leaf
from awscli.testutils import skip_if_windows
from tests.unit.customizations.amplifygen3 import (
    fake_pg_client,
    pg_dump_output,
    psql_output,
)
from tests.unit.customizations.amplifygen3.local.test_db_core import (
    override_read_at_import,
)
from tests.unit.customizations.amplifygen3.step_order import step

_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/'
    'preview/branch/main'
)
CONN = {
    'endpoint': 'db.example.com',
    'port': '5432',
    'username': 'u',
    'database': 'd',
    'token': 'tok/en+=',
    'expires_at': '2026-09-29T22:00Z',
}


def _missing_path_reason(path):
    """The OS's message for a stat of the missing *path*."""
    try:
        os.stat(path)
    except FileNotFoundError as e:
        return e.strerror
    raise AssertionError(f'{path} exists')


def make_args(**kwargs):
    args = MagicMock()
    defaults = {
        'env': None,
        'app': None,
        'config': None,
        'deployment_id': None,
        'psql': None,
        'pg_dump': None,
        'sql': None,
        'file': None,
        'schema': None,
        'level': None,
        'fail_on': None,
        'output_file': None,
        'data_only': False,
        'exclude': None,
        'table': None,
        'output_dir': None,
        'name': None,
        'all_results': False,
        # The relay flags: off. Every leaf connects through the relay
        # whatever they say (LeafCase's branch has one).
        'aws_signin': False,
        'remote': False,
        'service': None,
        'print': False,
        'branch_arn': None,
    }
    defaults.update(kwargs)
    for k, v in defaults.items():
        setattr(args, k, v)
    return args


def _globals(output=None):
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = output
    # Amplify errors follow --cli-error-format; pair it with --output here.
    pg.cli_error_format = output
    pg.query = None
    return pg


def assert_client_resolved(test, resolve, explicit, session):
    """``resolve`` (a ``resolve_psql``/``resolve_pg_dump`` mock) ran once with
    the flag's value, the command's session and its AmplifyOutput: the
    session pulls the image, the output reports the pull."""
    resolve.assert_called_once()
    test.assertEqual(resolve.call_args.args, (explicit,))
    test.assertEqual(set(resolve.call_args.kwargs), {'session', 'out'})
    test.assertIs(resolve.call_args.kwargs['session'], session)
    test.assertIsInstance(resolve.call_args.kwargs['out'], _leaf.AmplifyOutput)


def _relay_backend(conn=CONN, status='READY'):
    """A ``GetBranch`` ``Backend`` whose relay connection is ``conn``'s
    endpoint, port, user and database."""
    return {
        'Status': status,
        'DatabaseConnection': {
            'Host': conn['endpoint'],
            'Port': int(conn['port']),
            'Username': conn['username'],
            'DatabaseName': conn['database'],
        },
    }


class LeafCase(unittest.TestCase):
    """A branch with a relay connection matching ``CONN``, and a sign-in
    that mints ``CONN``'s token, so a leaf's login yields exactly
    ``CONN``. ``self.mint`` is the sign-in."""

    def setUp(self):
        self.api = MagicMock()
        self.api.get_branch.return_value = {
            'BranchArn': _ARN,
            'Backend': _relay_backend(),
        }
        patches = [
            patch.object(_leaf, 'AmplifyApiClient', return_value=self.api),
            patch.object(
                _leaf, 'resolve_target_arn', return_value=(_ARN, 'my-app')
            ),
            patch.object(
                relay,
                'ensure_signed_in',
                return_value={
                    'token': CONN['token'],
                    'expiresAt': CONN['expires_at'],
                },
            ),
            patch.object(_db, 'resolve_psql', return_value='/usr/bin/psql'),
            patch.object(
                _db, 'resolve_pg_dump', return_value='/usr/bin/pg_dump'
            ),
            patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
            # db connect asks the relay path first.
            patch.object(relay, 'AmplifyApiClient', return_value=self.api),
            patch.object(
                relay, 'resolve_target_arn', return_value=(_ARN, 'my-app')
            ),
            patch.object(relay, 'caller_arn', return_value=None),
        ]
        mocks = [p.start() for p in patches]
        self.addCleanup(patch.stopall)
        self.resolve_arn, self.mint, self.resolve_psql = mocks[1:4]
        self.resolve_pg_dump = mocks[4]

    def _record_steps(self, client_error=None, record_caller=False):
        """Make each step a leaf takes on its way to the database append its
        name to the returned list (:func:`step_order.step`), and succeed.

        ``client_error(program)``, when given, is what resolving the client
        raises, such as Docker being down. ``record_caller`` adds db
        connect's STS call as the step ``caller``.
        """
        order = []
        target = step(order, 'target', (_ARN, 'my-app'))
        self.resolve_arn.side_effect = target
        relay.resolve_target_arn.side_effect = target
        if record_caller:
            relay.caller_arn.side_effect = step(order, 'caller')
        self.api.get_branch.side_effect = step(
            order,
            'relay',
            {'BranchArn': _ARN, 'Backend': _relay_backend()},
        )
        for resolve, program, path in (
            (self.resolve_psql, 'psql', '/usr/bin/psql'),
            (self.resolve_pg_dump, 'pg_dump', '/usr/bin/pg_dump'),
        ):
            resolve.side_effect = step(
                order,
                'client',
                path,
                error=client_error(program) if client_error else None,
            )
        self.mint.side_effect = step(
            order,
            'mint',
            {'token': CONN['token'], 'expiresAt': CONN['expires_at']},
        )
        return order

    def _run(self, cmd_cls, args, output=None):
        """Run a leaf; ``output`` is the global --output (None = human)."""
        session = self.session = MagicMock()
        session.get_config_variable.return_value = None
        cmd = cmd_cls(session)
        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            rc = cmd._run_main(args, _globals(output))
        return rc, out.getvalue(), err.getvalue()


class TestWiring(unittest.TestCase):
    def test_db_group_is_top_level(self):
        groups = {
            e['name']: e['command_class'] for e in AmplifyCommand.SUBCOMMANDS
        }
        self.assertIs(groups['db'], BackendDbCommand)
        self.assertEqual(
            {e['name'] for e in BackendDbCommand.SUBCOMMANDS},
            {'token', 'connect', 'query', 'lint', 'dump', 'inspect', 'report'},
        )

    def test_backend_db_does_not_import_local(self):
        # The shared flows live in db_commands_core; the cloud leaves must
        # not reach into the local package.
        pkg = os.path.dirname(_leaf.__file__)
        for name in os.listdir(pkg):
            if name.endswith('.py'):
                with open(os.path.join(pkg, name)) as f:
                    self.assertNotIn('amplifygen3.local', f.read(), name)

    def test_reuses_shared_arg_table(self):
        table = BackendDbLintCommand(MagicMock())._build_arg_table()
        for name in (
            'app',
            'env',
            'deployment-id',
            'psql',
            'schema',
            'level',
            'fail-on',
        ):
            self.assertIn(name, table)
        self.assertNotIn('backend-branch-arn', table)
        # --output and --query choose the format; no db command takes --format.
        for cmd_cls in (
            BackendDbQueryCommand,
            BackendDbLintCommand,
            BackendDbInspectCommand,
            BackendDbTokenCommand,
        ):
            with self.subTest(cmd_cls.NAME):
                self.assertNotIn(
                    'format',
                    cmd_cls(MagicMock())._build_arg_table(),
                )
        dump = BackendDbDumpCommand(MagicMock())._build_arg_table()
        self.assertIn('pg-dump', dump)
        self.assertNotIn('psql', dump)
        self.assertNotIn(
            'psql',
            BackendDbTokenCommand(MagicMock())._build_arg_table(),
        )


class TestCloudTarget(unittest.TestCase):
    def _completed(self, stdout='', rc=0, stderr=''):
        # The clients run without text mode, so their output is bytes.
        return subprocess.CompletedProcess(
            [], rc, stdout=stdout.encode(), stderr=stderr.encode()
        )

    def test_run_sql_csv_passes_csv_and_token_in_env(self):
        target = _db.CloudDbTarget(dict(CONN), psql='psql')
        with patch.object(
            _db.subprocess, 'run', return_value=self._completed('a\n1\n')
        ) as run:
            self.assertEqual(target.run_sql_csv('select 1'), 'a\n1\n')
        argv = run.call_args[0][0]
        self.assertEqual(argv[-3:], ['--csv', '-c', 'select 1'])
        # The user's ~/.psqlrc never shapes the output the CLI parses.
        self.assertEqual(
            argv[1:10],
            [
                '-h',
                CONN['endpoint'],
                '-p',
                CONN['port'],
                '-U',
                CONN['username'],
                '-d',
                CONN['database'],
                '-w',
            ],
        )
        self.assertEqual(argv[10:15], list(dbexec_core.PSQL_SCRIPT_ARGS))
        self.assertNotIn('tok/en+=', ' '.join(argv))
        env = run.call_args[1]['env']
        self.assertEqual(env['PGPASSWORD'], 'tok/en+=')
        self.assertEqual(env['PGSSLMODE'], 'verify-full')

    def test_run_pg_dump_argv(self):
        target = _db.CloudDbTarget(dict(CONN), pg_dump='pg_dump')
        with patch.object(
            _db.subprocess, 'run', return_value=self._completed('-- dump')
        ) as run:
            self.assertEqual(target.run_pg_dump(['--data-only']), '-- dump')
        self.assertEqual(
            run.call_args[0][0],
            [
                'pg_dump',
                '-h',
                'db.example.com',
                '-p',
                '5432',
                '-U',
                'u',
                '-d',
                'd',
                '-w',
                '--data-only',
            ],
        )

    def test_run_pg_dump_reports_in_english(self):
        # dump_error_hint reads pg_dump's English message.
        target = _db.CloudDbTarget(dict(CONN), pg_dump='pg_dump')
        with (
            patch.dict(
                os.environ, {'LC_ALL': 'de_DE.UTF-8', 'LANG': 'de_DE.UTF-8'}
            ),
            patch.object(
                _db.subprocess, 'run', return_value=self._completed('-- dump')
            ) as run,
        ):
            target.run_pg_dump([])
        env = run.call_args[1]['env']
        self.assertEqual(env['LC_MESSAGES'], 'C')
        self.assertNotIn('LC_ALL', env)
        self.assertEqual(env['LANG'], 'de_DE.UTF-8')
        self.assertEqual(env['PGPASSWORD'], 'tok/en+=')

    def test_failure_raises_target_error(self):
        target = _db.CloudDbTarget(dict(CONN), pg_dump='pg_dump')
        with patch.object(
            _db.subprocess,
            'run',
            return_value=self._completed(rc=1, stderr='permission denied'),
        ):
            with self.assertRaises(target.error) as cm:
                target.run_pg_dump([])
        self.assertIn('permission denied', str(cm.exception))

    def test_run_sql_csv_explains_a_privilege_error(self):
        target = _db.CloudDbTarget(dict(CONN), psql='psql')
        for stderr in (
            'ERROR:  42501: permission denied for table user',
            'ERROR:  42501: must be owner of table orders',
        ):
            with (
                self.subTest(stderr=stderr),
                patch.object(
                    _db.subprocess,
                    'run',
                    return_value=self._completed(rc=1, stderr=stderr),
                ),
            ):
                with self.assertRaises(target.error) as cm:
                    target.run_sql_csv('select 1')
                self.assertIn(stderr, str(cm.exception))
                self.assertIn(_db.CLOUD_PRIVILEGE_NOTE, str(cm.exception))
                self.assertEqual(cm.exception.hint, 'psql exited 1.')

    def test_run_sql_csv_leaves_other_errors_unchanged(self):
        target = _db.CloudDbTarget(dict(CONN), psql='psql')
        with patch.object(
            _db.subprocess,
            'run',
            return_value=self._completed(
                rc=1, stderr='ERROR:  syntax error at or near "selec"'
            ),
        ):
            with self.assertRaises(target.error) as cm:
                target.run_sql_csv('selec 1')
        self.assertEqual(
            str(cm.exception),
            'ERROR:  syntax error at or near "selec"',
        )

    def test_interactive_returns_exit_code(self):
        target = _db.CloudDbTarget(dict(CONN), psql='psql')
        with patch.object(
            _db.subprocess, 'run', return_value=self._completed(rc=3)
        ) as run:
            self.assertEqual(target.interactive(), 3)
        self.assertEqual(run.call_args[1]['env']['PGPASSWORD'], 'tok/en+=')

    def test_resolve_pg_dump_env_and_version_gate(self):
        with (
            patch.dict(os.environ, {_db.PG_DUMP_ENV_VAR: '/env/pg_dump'}),
            patch.object(
                _db.subprocess,
                'check_output',
                return_value='pg_dump (PostgreSQL) 17.2\n',
            ),
        ):
            self.assertEqual(_db.resolve_pg_dump(), '/env/pg_dump')

    def test_pg_dump_16_is_refused_before_it_meets_a_postgres_17_server(self):
        with (
            patch.dict(os.environ, {_db.PG_DUMP_ENV_VAR: '/env/pg_dump'}),
            patch.object(
                _db.subprocess,
                'check_output',
                return_value='pg_dump (PostgreSQL) 16.15\n',
            ),
        ):
            with self.assertRaises(ConfigError) as cm:
                _db.resolve_pg_dump()
        self.assertEqual(
            str(cm.exception),
            'pg_dump at /env/pg_dump is version 16; need >= 17.',
        )
        self.assertIn('PostgreSQL 17+ pg_dump', cm.exception.hint)
        self.assertIn('--pg-dump', cm.exception.hint)
        self.assertIn(_db.PG_DUMP_ENV_VAR, cm.exception.hint)

    def test_a_client_is_named_only_by_its_flag_or_variable(self):
        for env_var in (_db.PSQL_ENV_VAR, _db.PG_DUMP_ENV_VAR):
            with patch.dict(os.environ, {env_var: ''}):
                self.assertFalse(_db._named_client(env_var, None))
                self.assertEqual(
                    _db._named_client(env_var, '/flag/bin'), '/flag/bin'
                )
            with patch.dict(os.environ, {env_var: '/env/bin'}):
                self.assertEqual(_db._named_client(env_var, None), '/env/bin')

    def test_no_container_runtime_names_the_runtime_and_the_host_flag(self):
        with (
            patch.dict(
                os.environ,
                {
                    'AWS_AMPLIFY_PG_DUMP_BIN': '',
                    'AWS_AMPLIFY_CONTAINER_RUNTIME': '',
                },
            ),
            patch('shutil.which', return_value=None),
        ):
            with self.assertRaises(ConfigError) as cm:
                _db.resolve_pg_dump()
        self.assertEqual(cm.exception.code, 'CONTAINER_RUNTIME_NOT_FOUND')
        self.assertEqual(
            str(cm.exception),
            'Docker is not running or not installed. The deployed database '
            'commands run pg_dump in a container.',
        )
        self.assertIn('Start Docker, which runs pg_dump.', cm.exception.hint)
        # The variable too, which a deploy's lint reads.
        self.assertIn(
            'Or pass --pg-dump (or AWS_AMPLIFY_PG_DUMP_BIN) with a pg_dump 17+',
            cm.exception.hint,
        )

    # A deploy's lint (``pull=False``) runs the psql the
    # variable names and never asks for a container, as its warning says.
    def test_the_psql_variable_needs_no_container_for_a_deploys_lint(self):
        with (
            patch.dict(os.environ, {_db.PSQL_ENV_VAR: '/env/psql'}),
            patch.object(
                _db.subprocess,
                'check_output',
                return_value='psql (PostgreSQL) 16.4\n',
            ),
            patch.object(_db.pg_container, 'container_client') as container,
        ):
            self.assertEqual(_db.resolve_psql(pull=False), '/env/psql')
        container.assert_not_called()

    # With an image recorded but no runtime answering, a
    # deploy's lint is told of the variable too: deploy takes no --psql.
    def test_a_stopped_runtime_names_the_psql_variable_for_a_deploy(self):
        from awscli.customizations.amplifygen3 import pg_container

        with (
            patch.dict(
                os.environ,
                {
                    _db.PSQL_ENV_VAR: '',
                    'AWS_AMPLIFY_CONTAINER_RUNTIME': '',
                },
            ),
            patch.object(
                pg_container,
                '_verified_recorded_image',
                return_value='repo@sha256:abc',
            ),
            patch('shutil.which', return_value=None),
        ):
            with self.assertRaises(ConfigError) as cm:
                _db.resolve_psql(pull=False)
        self.assertEqual(cm.exception.code, 'CONTAINER_RUNTIME_NOT_FOUND')
        self.assertIn(_db.PSQL_ENV_VAR, cm.exception.hint)

    def test_psql_16_is_still_enough(self):
        with (
            patch.dict(os.environ, {_db.PSQL_ENV_VAR: '/env/psql'}),
            patch.object(
                _db.subprocess,
                'check_output',
                return_value='psql (PostgreSQL) 16.15\n',
            ),
        ):
            self.assertEqual(_db.resolve_psql(), '/env/psql')


# A dump and a value that hold a lone carriage return and one before a line
# feed. pg_dump writes a CR in a function body, a view or a default as is.
_CR_DUMP = (
    b'CREATE FUNCTION public.cr_fn() RETURNS text\n'
    b"    LANGUAGE sql\n    AS $$select 'a\rb'$$;\n"
    b"COMMENT ON FUNCTION public.cr_fn() IS 'one\r\ntwo';\n"
)
_CR_VALUE = b'a\rb\r\nc'


@skip_if_windows('The stand-in client starts through a #! line.')
class TestClientOutputKeepsCarriageReturns(unittest.TestCase):
    """A carriage return psql or pg_dump writes is data, so the cloud target
    returns it as the client wrote it, run on this machine or in a
    container."""

    def _targets(self, program, output):
        """``(where, target)`` for ``program`` on this machine and in a
        container, each a stand-in that prints ``output``."""
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        host = fake_pg_client.write_fake_output_client(
            d.name, output, name=program
        )
        runtime = fake_pg_client.write_fake_output_client(
            d.name, output, name='docker'
        )
        container = _db.pg_container.ContainerClient(
            runtime, 'example.com/local@sha256:0', program
        )
        return [
            (where, _db.CloudDbTarget(dict(CONN), **{program: client}))
            for where, client in (('host', host), ('container', container))
        ]

    def _assert_kept(self, program, output, run, expected, what):
        """``run(target)`` returns ``expected`` when ``program`` prints
        ``output``, on this machine and in a container."""
        for where, target in self._targets(program, output):
            with self.subTest(where):
                self.assertEqual(
                    run(target),
                    expected,
                    f'{what}, {program} on the {where}: a carriage return '
                    'came back as a line feed',
                )

    def test_dump_keeps_carriage_returns(self):
        self._assert_kept(
            'pg_dump',
            _CR_DUMP,
            lambda target: target.run_pg_dump([]),
            _CR_DUMP.decode(),
            'db dump',
        )

    def test_query_result_keeps_carriage_returns(self):
        self._assert_kept(
            'psql',
            _CR_VALUE,
            lambda target: target.run_sql_results('select 1')[0]['rows'],
            [[_CR_VALUE.decode()]],
            'db query',
        )

    def test_csv_value_keeps_carriage_returns(self):
        self._assert_kept(
            'psql',
            _CR_VALUE,
            lambda target: dbexec_core.parse_csv(
                target.run_sql_csv('select 1')
            ),
            [{'value': _CR_VALUE.decode()}],
            'a --csv run',
        )

    def test_text_keeps_carriage_returns(self):
        self._assert_kept(
            'psql',
            _CR_VALUE,
            lambda target: target.run_sql_text('select 1'),
            _CR_VALUE.decode() + '\n',
            'a -tAq run',
        )

    def test_on_windows_only_a_host_clients_line_ends_become_newlines(self):
        # On Windows a client on this machine writes in text mode: its C
        # runtime writes each newline as \r\n and a lone \r as is. A client
        # in a container is Linux's, and the runtime passes its bytes on.
        written = b'one\r\ntwo\rthree\r\n'
        expected = {'host': 'one\ntwo\rthree\n', 'container': written.decode()}
        with patch.object(_db.os, 'linesep', '\r\n'):
            for where, target in self._targets('pg_dump', written):
                with self.subTest(where):
                    self.assertEqual(
                        target.run_pg_dump([]),
                        expected[where],
                        f'pg_dump on the {where} of a Windows machine: a '
                        'carriage return came back as a line feed',
                    )


class TestClientVersionsInHelp(unittest.TestCase):
    # No command asks for a PostgreSQL client on the host.
    def test_dump_runs_pg_dump_in_the_image_and_a_host_one_must_be_17(self):
        table = BackendDbDumpCommand(MagicMock())._build_arg_table()
        self.assertIn(
            'Runs pg_dump in a container from the local backend image',
            BackendDbDumpCommand.DESCRIPTION,
        )
        self.assertIn('pg_dump 17+', table['pg-dump'].documentation)
        self.assertIn('--pg-dump (pg_dump 17+)', BackendDbCommand.DESCRIPTION)

    def test_psql_runs_in_the_image_and_a_host_one_must_be_16(self):
        table = BackendDbQueryCommand(MagicMock())._build_arg_table()
        self.assertIn(
            'Runs psql in a container from the local backend image',
            BackendDbQueryCommand.DESCRIPTION,
        )
        self.assertIn('psql 16+', table['psql'].documentation)
        self.assertIn(
            'no PostgreSQL client on this machine',
            BackendDbCommand.DESCRIPTION,
        )
        self.assertIn('--psql (psql 16+)', BackendDbCommand.DESCRIPTION)

    def test_no_help_says_the_host_needs_a_client(self):
        for cmd in (
            BackendDbCommand,
            BackendDbQueryCommand,
            BackendDbDumpCommand,
            BackendDbLintCommand,
            BackendDbConnectCommand,
            BackendDbReportCommand,
        ):
            for phrase in ('on the host', 'on PATH'):
                self.assertNotIn(phrase, cmd.DESCRIPTION, cmd.__name__)


def _answers(csv_text):
    """A ``_db.run_sql`` stand-in that answers ``csv_text`` as psql prints it."""

    def run(psql, conn, sql, psql_args=None, user_sql=False):
        return psql_output.from_csv(psql_args or [], csv_text)

    return run


class TestQuery(LeafCase):
    def test_runs_over_cloud_target_and_renders(self):
        with patch.object(
            _db, 'run_sql', side_effect=_answers('a,b\n1,2\n')
        ) as run:
            rc, out, _ = self._run(
                BackendDbQueryCommand,
                make_args(sql='select 1', psql='/p'),
                output='json',
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), [{'a': '1', 'b': '2'}])
        assert_client_resolved(self, self.resolve_psql, '/p', self.session)
        self.api.get_branch.assert_called_once_with(
            'my-app', 'preview', 'main'
        )
        self.mint.assert_called_once()
        psql, conn, sql = run.call_args[0]
        self.assertEqual((psql, sql), ('/usr/bin/psql', 'select 1'))
        # psql prints every result set, in the format parse_results reads.
        self.assertIn('--field-separator-zero', run.call_args[1]['psql_args'])

    def _prints(self, *results):
        def run(psql, conn, sql, psql_args=None, user_sql=False):
            return psql_output.unaligned(psql_args, *results)

        return run

    def test_several_result_sets_need_all_results(self):
        results = ('BEGIN', (['a'], [['1']]), (['b'], [[None]]), 'ROLLBACK')
        with patch.object(_db, 'run_sql', side_effect=self._prints(*results)):
            rc, out, err = self._run(
                BackendDbQueryCommand,
                make_args(sql='x'),
                output='json',
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(out, '')
        self.assertEqual(json.loads(err)['Code'], 'MULTIPLE_RESULT_SETS')
        with patch.object(_db, 'run_sql', side_effect=self._prints(*results)):
            rc, out, _ = self._run(
                BackendDbQueryCommand,
                make_args(sql='x', all_results=True),
                output='json',
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out),
            [
                {'result': 1, 'command': 'BEGIN'},
                {
                    'result': 2,
                    'columns': ['a'],
                    'rows': [{'a': '1'}],
                    'rowCount': 1,
                },
                {
                    'result': 3,
                    'columns': ['b'],
                    'rows': [{'b': None}],
                    'rowCount': 1,
                },
                {'result': 4, 'command': 'ROLLBACK'},
            ],
        )

    def test_all_results_is_a_query_flag(self):
        self.assertIn(
            'all-results',
            BackendDbQueryCommand(MagicMock())._build_arg_table(),
        )

    def test_human_output_is_a_table(self):
        with patch.object(_db, 'run_sql', side_effect=_answers('a,b\n1,2\n')):
            rc, out, _ = self._run(BackendDbQueryCommand, make_args(sql='x'))
        self.assertEqual(rc, 0)
        self.assertIn('(1 row)', out)

    def test_no_sql_is_a_validation_error_before_connecting(self):
        rc, _, err = self._run(
            BackendDbQueryCommand, make_args(), output='json'
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(json.loads(err)['Code'], 'NO_SQL')
        self.mint.assert_not_called()

    def _on_a_terminal(self):
        tty = MagicMock()
        tty.isatty.return_value = True
        return patch('sys.stdin', tty)

    def test_no_sql_on_a_terminal_is_asked_for(self):
        with (
            self._on_a_terminal(),
            patch('builtins.input', return_value='select now()'),
            patch.object(
                _db, 'run_sql', side_effect=_answers('now\n1\n')
            ) as run,
        ):
            rc, _, err = self._run(BackendDbQueryCommand, make_args())
        self.assertEqual(rc, 0)
        self.assertIn('Enter the SQL to run', err)
        self.assertEqual(run.call_args[0][2], 'select now()')

    def test_no_sql_on_a_terminal_in_ci_is_refused_as_before(self):
        with (
            self._on_a_terminal(),
            patch.dict('os.environ', {'CI': 'true'}),
            patch('builtins.input', side_effect=AssertionError('asked')),
        ):
            rc, _, err = self._run(
                BackendDbQueryCommand,
                make_args(),
                output='json',
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(json.loads(err)['Code'], 'NO_SQL')
        self.mint.assert_not_called()

    def test_piped_standard_input_is_never_read_as_the_sql(self):
        # The prompt reads one line; SQL piped in would run only its first.
        with patch('builtins.input', side_effect=AssertionError('asked')):
            rc, _, err = self._run(
                BackendDbQueryCommand,
                make_args(),
                output='json',
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(json.loads(err)['Code'], 'NO_SQL')

    def test_unreadable_file_is_a_validation_error(self):
        with tempfile.TemporaryDirectory() as d:
            # A directory exists but cannot be read as a file.
            rc, _, err = self._run(
                BackendDbQueryCommand,
                make_args(file=d),
                output='json',
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(json.loads(err)['Code'], 'READ_ERROR')
        self.mint.assert_not_called()

    def test_sql_error_maps_to_structured_error(self):
        with patch.object(
            _db, 'run_sql', side_effect=_db.AmplifyError('syntax error')
        ):
            rc, _, err = self._run(
                BackendDbQueryCommand,
                make_args(sql='x'),
                output='json',
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'SQL_ERROR')
        self.assertEqual(error['Message'], 'syntax error')
        self.assertIn('env get', error['Hint'])

    def test_sql_the_database_refused_does_not_blame_the_deployment(self):
        refused = subprocess.CompletedProcess(
            [],
            1,
            stdout=b'',
            stderr=(
                b'ERROR:  42P01: relation "no_such_table_repro" does not '
                b'exist\nLOCATION:  parserOpenTable, parse_relation.c:1449\n'
            ),
        )
        with patch.object(_db.subprocess, 'run', return_value=refused):
            rc, _, err = self._run(
                BackendDbQueryCommand,
                make_args(sql='select * from no_such_table_repro'),
                output='json',
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'SQL_ERROR')
        self.assertNotIn('LOCATION', error['Message'])
        self.assertNotIn('env get', error['Hint'])
        self.assertIn('SQLSTATE 42P01', error['Hint'])

    def test_privilege_error_names_the_role_not_the_deployment(self):
        # A refusal is the database answering, so the backend is deployed: the
        # error explains the role and the hint does not send the caller to
        # check the deployment.
        refused = subprocess.CompletedProcess(
            [],
            1,
            stdout=b'',
            stderr=b'ERROR:  42501: permission denied for table user\n',
        )
        with patch.object(_db.subprocess, 'run', return_value=refused):
            rc, _, err = self._run(
                BackendDbQueryCommand,
                make_args(sql='select email from auth."user"'),
                output='json',
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'SQL_ERROR')
        self.assertIn('permission denied for table user', error['Message'])
        self.assertIn(_db.CLOUD_PRIVILEGE_NOTE, error['Message'])
        self.assertIn('createServerAdmin', error['Message'])
        self.assertEqual(error['Hint'], 'Check your SQL.')

    def test_a_refused_role_switch_points_at_the_data_api(self):
        # The cloud login cannot SET ROLE authenticated either,
        # so a policy is tested through the Data API, as its users.
        refused = subprocess.CompletedProcess(
            [],
            1,
            stdout=b'',
            stderr=b'ERROR:  42501: permission denied to set role '
            b'"authenticated"\n',
        )
        with patch.object(_db.subprocess, 'run', return_value=refused):
            rc, _, err = self._run(
                BackendDbQueryCommand,
                make_args(
                    sql='begin; set local role authenticated; select 1; '
                    'rollback;'
                ),
                output='json',
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        message = json.loads(err)['Message']
        self.assertIn('permission denied to set role', message)
        self.assertIn('cannot switch to another role', message)
        self.assertIn(
            'call the Data API as the owner, as a second signed-in user and '
            'signed out',
            message,
        )

    # The refusal reached the user
    # wrapped as "Check your SQL." with exit 255. It needs only
    # the SQL and whether a host psql is named, so it comes before the image
    # pull, the branch lookup and the login.
    def test_a_file_command_is_refused_before_the_image_or_the_login(self):
        with (
            patch.dict(os.environ, _NO_HOST_PSQL),
            patch.object(_db, 'run_sql') as run,
        ):
            rc, _, err = self._run(
                BackendDbQueryCommand,
                make_args(sql="\\copy (select 1) to 'ok.csv' csv"),
                output='json',
            )
        run.assert_not_called()
        self.resolve_psql.assert_not_called()
        self.resolve_arn.assert_not_called()
        self.mint.assert_not_called()
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'HOST_FILE_COMMAND')
        self.assertIn('--psql', error['Hint'])
        self.assertNotIn('Check your SQL', error['Hint'])

    def test_a_host_psql_runs_a_file_command(self):
        for flag, env in (
            ('/usr/bin/psql', {}),
            (None, {_db.PSQL_ENV_VAR: '/usr/bin/psql'}),
        ):
            with (
                self.subTest(flag=flag, env=env),
                patch.dict(os.environ, {**_NO_HOST_PSQL, **env}),
                patch.object(
                    _db, 'run_sql', side_effect=_answers('a\n1\n')
                ) as run,
            ):
                rc, _, err = self._run(
                    BackendDbQueryCommand,
                    make_args(sql="\\copy t to 'f.csv' csv", psql=flag),
                    output='json',
                )
            self.assertEqual(rc, 0, err)
            run.assert_called_once()

    def test_a_missing_client_fails_after_the_target_before_the_token(self):
        self.resolve_psql.side_effect = ConfigError('psql is not on PATH.')
        rc, _, _ = self._run(BackendDbQueryCommand, make_args(sql='select 1'))
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.resolve_arn.assert_called_once()
        self.mint.assert_not_called()

    @skip_if_windows('The stand-in psql starts through a #! line.')
    def test_file_larger_than_one_argv_string(self):
        # Through the real psql edge to a stand-in psql (fake_pg_client),
        # which reports the SQL it decoded from stdin and its argv size.
        with tempfile.TemporaryDirectory() as d:
            self.resolve_psql.return_value = (
                fake_pg_client.write_fake_pg_client(d)
            )
            for size in (
                fake_pg_client.OVER_ONE_ARGV_STRING,
                fake_pg_client.TWO_MIB,
            ):
                with self.subTest(size=size):
                    path = os.path.join(d, f'query-{size}.sql')
                    with open(path, 'w', encoding='utf-8') as f:
                        f.write(fake_pg_client.sql_of_size(size))
                    rc, out, err = self._run(
                        BackendDbQueryCommand,
                        make_args(file=path),
                        output='json',
                    )
                    self.assertEqual(rc, 0, err)
                    [row] = json.loads(out)
                    self.assertEqual(int(row['sql_bytes']), size)
                    self.assertLess(int(row['argv_bytes']), 4096)


def _runtime_down(program):
    """What resolving ``program`` in the local backend image raises with Docker
    down (:func:`amplifygen3.pg_container.container_client`)."""
    return ConfigError(
        'Docker is not running or not installed. The deployed database '
        f'commands run {program} in a container.',
        code='CONTAINER_RUNTIME_NOT_FOUND',
    )


class TestTargetBeforeTheImage(LeafCase):
    """Every check that needs no image comes before the client; only the
    token is minted after it.

    Resolving psql or pg_dump can pull the local backend image, which takes
    minutes on a machine without it and fails with Docker down, so an app that
    does not exist or a paused backend is reported before any pull. The token
    is minted after the client, so a pull never uses up the token's
    lifetime.
    """

    def _leaves(self, tmp):
        """Each cloud leaf that runs a client, with arguments that reach its
        connection."""
        return (
            (BackendDbQueryCommand, make_args(sql='select 1')),
            (BackendDbLintCommand, make_args()),
            (BackendDbInspectCommand, make_args(name='db-stats')),
            (BackendDbReportCommand, make_args(output_dir=tmp)),
            (BackendDbDumpCommand, make_args()),
            (
                BackendGenTypesCommand,
                make_args(
                    language='typescript',
                    default_schema=None,
                    postgrest_version=None,
                    output_file=os.path.join(tmp, 'types.ts'),
                ),
            ),
            (BackendDbConnectCommand, make_args()),
        )

    def test_the_target_comes_before_the_image_and_the_token_after_it(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(_db, 'run_sql', return_value=''),
            patch.object(_db, 'run_pg_dump', return_value=''),
            patch.object(relay.subprocess, 'call', return_value=0),
        ):
            for cmd_cls, args in self._leaves(tmp):
                with self.subTest(cmd_cls.NAME):
                    order = self._record_steps()
                    self._run(cmd_cls, args)
                    self.assertEqual(
                        order,
                        ['target', 'relay', 'client', 'mint'],
                        f'{cmd_cls.__name__} resolved its client (which can '
                        'pull the local backend image) before its target, '
                        'or minted the token before the client',
                    )

    def test_a_target_error_wins_over_docker_being_down(self):
        self.resolve_psql.side_effect = _runtime_down('psql')
        self.resolve_pg_dump.side_effect = _runtime_down('pg_dump')
        gone = AmplifyResourceNotFoundError("App with name 'gone' not found")
        paused = {'BranchArn': _ARN, 'Backend': {'Status': 'PAUSED'}}
        cases = (
            (
                'no such app',
                gone,
                None,
                "App with name 'gone' not found",
                SERVICE_NOT_FOUND_RC,
            ),
            (
                'paused backend',
                None,
                paused,
                'its backend is PAUSED',
                CONFIGURATION_ERROR_RC,
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for case, target_error, branch, expected, code in cases:
                for cmd_cls, args in self._leaves(tmp):
                    with self.subTest(case=case, leaf=cmd_cls.NAME):
                        self.resolve_arn.side_effect = target_error
                        relay.resolve_target_arn.side_effect = target_error
                        if branch is not None:
                            self.api.get_branch.return_value = branch
                        rc, _, err = self._run(cmd_cls, args)
                        self.assertIn(
                            expected,
                            err,
                            f'{cmd_cls.__name__} hid the {case} behind '
                            'Docker being down',
                        )
                        self.assertNotIn('Docker', err)
                        self.assertEqual(rc, code)
                        # db report makes its staging folder in tmp before
                        # it connects; a failed connection removes it.
                        self.assertEqual(
                            os.listdir(tmp),
                            [],
                            f'{cmd_cls.__name__} left files in its output '
                            'folder after its connection failed',
                        )

    def test_db_connect_refuses_another_accounts_branch_before_docker(self):
        # The caller's account against the branch's needs no image either, so
        # it comes before psql, and no token is minted for a refused branch.
        self.resolve_psql.side_effect = _runtime_down('psql')
        relay.caller_arn.return_value = (
            'arn:aws:sts::999999999999:assumed-role/Dev/alice'
        )
        rc, _, err = self._run(BackendDbConnectCommand, make_args())
        self.assertIn(
            'account 999999999999',
            err,
            'db connect hid the account mismatch behind Docker being down',
        )
        self.assertNotIn('Docker', err)
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.resolve_psql.assert_not_called()
        self.mint.assert_not_called()


# Neither an app nor a branch: an environment ARN, in another account than
# the caller's.
_NOT_A_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:999999999999:app/x/environment/y'
)


class TestArgumentsBeforeTheTarget(LeafCase):
    """A check that needs only the arguments and this machine runs before the
    target, so neither a target error nor Docker being down hides it, and no
    API call, image pull or token is spent on an invocation that cannot work.

    That covers an output path that cannot be written, whose result would
    otherwise be thrown away after the whole dump or catalog read, and a
    ``--service`` name that is not one. In ``db connect`` it also puts the
    target's own checks before the STS call, and the ``--branch-arn`` shape
    before the account check.
    """

    def _record_steps(self, client_error=_runtime_down, record_caller=True):
        """:meth:`LeafCase._record_steps` with Docker down and db connect's
        STS call recorded."""
        return super()._record_steps(client_error, record_caller)

    def test_an_output_file_that_cannot_be_written_wins_over_the_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, 'no-such-dir')
            # The OS's own words: "No such file or directory", or on Windows
            # "The system cannot find the file specified".
            missing_reason = _missing_path_reason(missing)
            a_file = os.path.join(tmp, 'a-file')
            Path(a_file).write_text('')
            cases = (
                (
                    BackendDbDumpCommand,
                    make_args(output_file=os.path.join(missing, 'dump.sql')),
                    missing_reason,
                ),
                (
                    BackendDbDumpCommand,
                    make_args(output_file=tmp),
                    'Is a directory',
                ),
                (
                    BackendDbDumpCommand,
                    make_args(output_file=os.path.join(a_file, 'dump.sql')),
                    'Not a directory',
                ),
                (
                    BackendGenTypesCommand,
                    make_args(
                        language='typescript',
                        default_schema=None,
                        postgrest_version=None,
                        output_file=os.path.join(missing, 'types.ts'),
                    ),
                    missing_reason,
                ),
            )
            for cmd_cls, args, expected in cases:
                with self.subTest(cmd_cls.NAME, output_file=args.output_file):
                    order = self._record_steps()
                    rc, _, err = self._run(cmd_cls, args)
                    self.assertEqual(
                        order,
                        [],
                        f'{cmd_cls.__name__} looked up its target and '
                        'resolved its client (which can pull the local '
                        'backend image) before it found that --output-file '
                        f'{args.output_file} cannot be written',
                    )
                    self.assertIn(expected, err)
                    self.assertIn('exists and is writable', err)
                    self.assertNotIn('Docker', err)
                    self.assertNotEqual(rc, 0)

    def test_a_path_under_a_file_is_refused_where_the_os_says_missing(self):
        # Windows reports a path under a file as missing, where POSIX says
        # "Not a directory". The refusal must not depend on which.
        with tempfile.TemporaryDirectory() as tmp:
            a_file = os.path.join(tmp, 'a-file')
            Path(a_file).write_text('')
            path = os.path.join(a_file, 'dump.sql')
            real_stat = os.stat

            def windows_stat(name, *args, **kwargs):
                if name == path:
                    raise FileNotFoundError(errno.ENOENT, 'not found', name)
                return real_stat(name, *args, **kwargs)

            with patch.object(
                db_commands_core, '_stat', side_effect=windows_stat
            ):
                reason = db_commands_core._output_file_refusal(path)
        self.assertIn(os.strerror(errno.ENOTDIR), reason)
        # The OSError text quotes the path with repr, which doubles each
        # backslash on Windows.
        self.assertIn(repr(a_file), reason)

    @skip_if_windows('Windows has no POSIX folder write bit.')
    def test_an_output_file_in_a_folder_it_cannot_write_wins(self):
        if os.geteuid() == 0:
            self.skipTest('root writes a read-only folder')
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o555)
            path = os.path.join(tmp, 'dump.sql')
            order = self._record_steps()
            rc, _, err = self._run(
                BackendDbDumpCommand, make_args(output_file=path)
            )
            os.chmod(tmp, 0o755)
        self.assertEqual(
            order,
            [],
            'db dump looked up its target and resolved its client before it '
            f'found that it cannot write --output-file {path}',
        )
        # os.access gives no reason, so the message names both causes.
        self.assertIn(
            f'{tmp} is not writable by this user, or is on a read-only '
            'file system',
            err,
        )
        self.assertNotIn('Docker', err)
        self.assertNotEqual(rc, 0)

    @skip_if_windows('Windows has no POSIX folder search bit.')
    def test_an_output_file_reports_the_error_the_os_gives(self):
        # A folder under one this user cannot search: its stat fails with
        # EACCES, which is the cause, not "No such file or directory".
        if os.geteuid() == 0:
            self.skipTest('root searches any folder')
        with tempfile.TemporaryDirectory() as tmp:
            locked = os.path.join(tmp, 'locked')
            os.mkdir(locked, 0o000)
            path = os.path.join(locked, 'sub', 'dump.sql')
            order = self._record_steps()
            rc, _, err = self._run(
                BackendDbDumpCommand, make_args(output_file=path)
            )
            os.chmod(locked, 0o755)
        self.assertEqual(order, [])
        self.assertIn('Permission denied', err)
        self.assertNotIn('No such file or directory', err)
        self.assertNotEqual(rc, 0)

    def test_an_output_dir_that_cannot_be_written_wins_over_the_target(self):
        # An existing folder: os.makedirs(exist_ok=True) passes on it, and
        # only making the staging folder in it finds it cannot be written.
        with tempfile.TemporaryDirectory() as tmp:
            denied = PermissionError(
                errno.EACCES, os.strerror(errno.EACCES), tmp
            )
            order = self._record_steps()
            with patch.object(
                db_commands_core.tempfile, 'mkdtemp', side_effect=denied
            ):
                rc, _, err = self._run(
                    BackendDbReportCommand, make_args(output_dir=tmp)
                )
        self.assertEqual(
            order,
            [],
            'db report looked up its target and resolved its client before '
            'it found that it cannot write in --output-dir',
        )
        self.assertIn('Permission denied', err)
        self.assertNotIn('Docker', err)
        self.assertNotEqual(rc, 0)

    def test_db_connect_refuses_a_service_name_before_the_target(self):
        order = self._record_steps()
        rc, _, err = self._run(
            BackendDbConnectCommand, make_args(service='bad name')
        )
        self.assertEqual(
            order,
            [],
            'db connect asked STS for the caller and looked up its target '
            "and relay before it refused the --service name 'bad name'",
        )
        self.assertIn("'bad name' is not a service name", err)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_db_connect_refuses_a_non_branch_arn_before_the_account(self):
        # As db query does: the ARN's shape is checked before anything is
        # compared with it, so an environment ARN in another account is
        # refused as not a branch ARN rather than as the wrong account.
        order = self._record_steps()
        relay.resolve_target_arn.side_effect = step(
            order, 'target', (_NOT_A_BRANCH_ARN, None)
        )
        relay.caller_arn.side_effect = step(
            order, 'caller', 'arn:aws:sts::123456789012:assumed-role/Dev/alice'
        )
        rc, _, err = self._run(
            BackendDbConnectCommand, make_args(branch_arn=_NOT_A_BRANCH_ARN)
        )
        self.assertIn(
            f'{_NOT_A_BRANCH_ARN} is not a branch ARN',
            err,
            'db connect compared the accounts of an ARN that is not a '
            'branch ARN instead of refusing its shape',
        )
        self.assertEqual(order, ['target'])
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_db_connect_asks_sts_for_the_caller_after_the_target(self):
        # The caller only checks the branch's account (and labels the
        # session), so the target's own checks, which need no call, go first.
        order = self._record_steps(client_error=None)
        with patch.object(relay.subprocess, 'call', return_value=0):
            rc, _, _ = self._run(BackendDbConnectCommand, make_args())
        self.assertEqual(rc, 0)
        self.assertEqual(
            order,
            ['target', 'caller', 'relay', 'client', 'mint'],
            'db connect called STS before it resolved its target',
        )


_RECORDED_IMAGE = 'public.ecr.aws/k2e6k2x7/local@sha256:' + 'a' * 64

# No host psql named: psql runs in the local backend image.
_NO_HOST_PSQL = {
    _db.PSQL_ENV_VAR: '',
}


def _verify_here(test, directory, image):
    """Point this user's verified record at ``directory`` for the test, with
    ``image`` (``<repo>@<digest>``) in it as ``local run`` would leave it."""
    test_file = os.path.join(directory, 'verified-image-tags.json')
    p = patch.object(local_image, 'VERIFIED_TAGS_FILE', Path(test_file))
    p.start()
    test.addCleanup(p.stop)
    if image is not None:
        repository, _, digest = image.partition('@')
        local_image.record(repository, 'current', digest)


class _ImageLeafCase(unittest.TestCase):
    """A leaf on a host with no psql: the client runs in the local backend
    image, through the container runtime (``docker``, the only thing on PATH).
    The branch has a relay connection matching ``CONN``. A subclass patches
    ``subprocess.run`` and records each call in ``self.calls``."""

    def setUp(self):
        self.api = MagicMock()
        self.api.get_branch.return_value = {
            'BranchArn': _ARN,
            'Backend': _relay_backend(),
        }
        for p in (
            patch.object(_leaf, 'AmplifyApiClient', return_value=self.api),
            patch.object(
                _leaf, 'resolve_target_arn', return_value=(_ARN, 'my-app')
            ),
            patch.object(
                relay,
                'ensure_signed_in',
                return_value={
                    'token': CONN['token'],
                    'expiresAt': CONN['expires_at'],
                },
            ),
            patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
            # Nothing on PATH but the container runtime.
            patch(
                'shutil.which',
                side_effect=lambda name, *a, **k: (
                    '/usr/bin/docker' if name == 'docker' else None
                ),
            ),
            patch.dict(os.environ, {}, clear=False),
        ):
            p.start()
        self.addCleanup(patch.stopall)
        for name in (
            'AWS_AMPLIFY_PSQL_BIN',
            'AWS_AMPLIFY_CONTAINER_RUNTIME',
        ):
            os.environ.pop(name, None)
        self.calls = []

    def _run(self, cmd_cls, args, output=None):
        """Run a leaf; ``output`` is the global --output (None = human)."""
        session = MagicMock()
        session.get_config_variable.return_value = None
        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            rc = cmd_cls(session)._run_main(args, _globals(output))
        return rc, out.getvalue(), err.getvalue()

    def _client_argv(self, program):
        """The one ``<runtime> run`` argv that ran ``program``."""
        [argv] = [
            argv
            for argv, _ in self.calls
            if argv[1:2] == ['run'] and program in argv
        ]
        return argv


class TestQueryWithoutHostPsql(_ImageLeafCase):
    """A host with no psql runs the client in the local backend image."""

    def setUp(self):
        super().setUp()
        # A project whose `local run` recorded, and verified on this machine,
        # an image the local store has.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, 'amplify.local.json'), 'w') as f:
            json.dump({'local': {'image': _RECORDED_IMAGE}}, f)
        _verify_here(self, tmp.name, _RECORDED_IMAGE)
        cwd = os.getcwd()
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, cwd)

        def fake_run(argv, **kwargs):
            self.calls.append((list(argv), kwargs))
            if argv[1:2] == ['run']:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=psql_output.from_csv(argv, 'ok\nyes\n').encode(),
                    stderr=b'',
                )
            if argv[1:2] == ['images']:  # the local store has it
                return subprocess.CompletedProcess(
                    argv, 0, stdout='0123abcd\n', stderr=''
                )
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

        self.run = patch('subprocess.run', side_effect=fake_run).start()

    def test_runs_psql_in_the_local_backend_image(self):
        rc, out, err = self._run(
            BackendDbQueryCommand, make_args(sql='select 1'), 'json'
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), [{'ok': 'yes'}])
        [(argv, kwargs)] = [c for c in self.calls if c[0][1:2] == ['run']]
        self.assertEqual(argv[:4], ['/usr/bin/docker', 'run', '--rm', '-i'])
        entry = argv.index('--entrypoint')
        self.assertEqual(
            argv[entry + 1 : entry + 3], ['psql', _RECORDED_IMAGE]
        )
        # It runs what the store has; the runtime never pulls it from the record.
        self.assertEqual(argv[4:6], ['--pull', 'never'])
        # The token and the TLS settings reach the container by NAME only.
        for name in (
            'PGPASSWORD',
            'PGSSLMODE',
            'PGSSLROOTCERT',
            'PGCONNECT_TIMEOUT',
        ):
            self.assertIn(name, argv[argv.index('-e', 0, entry) : entry])
        self.assertNotIn(CONN['token'], ' '.join(argv))
        self.assertEqual(kwargs['env']['PGPASSWORD'], CONN['token'])
        self.assertEqual(kwargs['env']['PGSSLROOTCERT'], 'system')
        self.assertIn(CONN['endpoint'], argv)


class TestColdImagePull(_ImageLeafCase):
    """A cloud leaf on a machine that verified no image pulls the
    release through ``local run``'s own pull, with ``pg_container``'s wrapper
    as its output. Only the registry reads, the login and the runtime are
    faked: the pull itself (``run._pull_image``) runs, so an attribute the
    pull reads that the wrapper lacks fails here."""

    DIGEST = 'sha256:' + 'cd' * 32
    DUMP = '-- PostgreSQL database dump\nCREATE TABLE public.t ();\n'

    def setUp(self):
        super().setUp()
        from awscli.customizations.amplifygen3 import pg_container
        from awscli.customizations.amplifygen3.local import run as local_run

        self.run_mod = local_run
        self.public = local_image.PUBLIC_IMAGE_REPOSITORY
        self.public_repo = local_run._split_image(f'{self.public}:x')[1]
        self.checks = {
            self.public_repo: local_image.Checked(
                self.DIGEST, '0.18.0', True, None
            ),
        }
        self.pull_errors = {}

        def check(client, repository, reference, trusts, session):
            result = self.checks[repository]
            if isinstance(result, Exception):
                raise result
            return result

        def fake_run(argv, **kwargs):
            self.calls.append((list(argv), kwargs))
            if argv[1:2] == ['pull']:
                error = self.pull_errors.get(argv[2])
                return subprocess.CompletedProcess(
                    argv, 1 if error else 0, stdout='', stderr=error or ''
                )
            if argv[1:2] == ['run']:
                if 'pg_dump' in argv:
                    out = self.DUMP
                else:
                    out = psql_output.from_csv(argv, 'ok\nyes\n')
                return subprocess.CompletedProcess(
                    argv, 0, stdout=out.encode(), stderr=b''
                )
            # info, login, and `images -q` (nothing in the local store).
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

        for p in (
            patch.object(pg_container, 'IMAGE_OVERRIDE', None),
            # No amplify.local.json: nothing recorded, so nothing to reuse.
            patch.object(
                pg_container.local_db,
                'recorded_project_image',
                return_value=None,
            ),
            patch.object(
                local_run,
                '_resolve_image_uri',
                return_value=f'{self.public}:current',
            ),
            # ECR Public is read anonymously; nothing else is asked.
            patch.object(
                local_run,
                '_registry_auth',
                side_effect=lambda image, session, out=None: (
                    local_run.RegistryAuth(
                        local_run.PUBLIC_REGISTRY, None, None
                    )
                    if image.startswith(f'{local_run.PUBLIC_REGISTRY}/')
                    else self.fail(f'asked for credentials for {image}')
                ),
            ),
            patch.object(local_run, '_registry_client'),
            patch.object(local_run._image, 'check', side_effect=check),
            patch.object(local_run.time, 'sleep'),
            patch('subprocess.run', side_effect=fake_run),
        ):
            p.start()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _verify_here(self, tmp.name, None)

    def _run(self, cmd_cls, args, output=None, terminal=False):
        """Run a leaf; ``terminal`` is whether its stdout is one."""
        with patch.object(
            self.run_mod, 'progress_enabled', return_value=terminal
        ):
            return super()._run(cmd_cls, args, output)

    def _pulls(self):
        """Each ``<runtime> pull``: (reference, whether its progress, on stdout, was
        captured). Its errors, on stderr, are captured either way."""
        pulls = [
            (argv[2], kwargs)
            for argv, kwargs in self.calls
            if argv[1:2] == ['pull']
        ]
        for _, kwargs in pulls:
            self.assertEqual(kwargs.get('stderr'), subprocess.PIPE)
        return [
            (ref, kwargs.get('stdout') == subprocess.PIPE)
            for ref, kwargs in pulls
        ]

    def test_db_query_in_json_mode_pulls_from_public_and_keeps_stdout_the_rows(
        self,
    ):
        # On a terminal: JSON mode alone captures the runtime's pull output.
        rc, out, err = self._run(
            BackendDbQueryCommand,
            make_args(sql='select 1'),
            output='json',
            terminal=True,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), [{'ok': 'yes'}])
        pinned = f'{self.public}@{self.DIGEST}'
        self.assertEqual(self._pulls(), [(pinned, True)])
        argv = self._client_argv('psql')
        entry = argv.index('--entrypoint')
        self.assertEqual(argv[entry + 1 : entry + 3], ['psql', pinned])
        self.assertEqual(argv[4:6], ['--pull', 'never'])

    def test_db_lint_on_a_terminal_shows_the_runtimes_own_pull_progress(self):
        def fake(psql, conn, sql, psql_args=None, user_sql=False):
            self.assertEqual(psql.image, f'{self.public}@{self.DIGEST}')
            return 'present\n' if 'pg_extension' in sql else 'schema,level\n'

        with patch.object(_db, 'run_sql', side_effect=fake) as run_sql:
            rc, out, err = self._run(
                BackendDbLintCommand, make_args(), terminal=True
            )
        self.assertEqual(rc, 0, err)
        run_sql.assert_called()
        # Not captured: Docker draws its layer progress on the terminal.
        self.assertEqual(
            self._pulls(), [(f'{self.public}@{self.DIGEST}', False)]
        )
        self.assertIn('Pulling the local backend image', err)
        self.assertNotIn('Pulling the local backend image', out)

    def test_db_dump_to_a_redirected_stdout_holds_only_the_dump(self):
        rc, out, err = self._run(
            BackendDbDumpCommand, make_args(), terminal=False
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, self.DUMP)
        self.assertEqual(
            self._pulls(), [(f'{self.public}@{self.DIGEST}', True)]
        )
        self.assertIn('pg_dump', self._client_argv('pg_dump'))

    def test_a_public_pull_that_fails_is_an_actionable_error(self):
        pinned = f'{self.public}@{self.DIGEST}'
        self.pull_errors[pinned] = (
            'Error response from daemon: toomanyrequests'
        )
        rc, out, err = self._run(
            BackendDbQueryCommand, make_args(sql='select 1'), output='json'
        )
        self.assertEqual(rc, GENERAL_ERROR_RC, err)
        self.assertEqual(out, '')
        error = json.loads(err[err.index('{') :])
        self.assertEqual(error['Code'], 'PULL_FAILED')
        self.assertIn(self.DIGEST, error['Message'])
        self.assertIn('toomanyrequests', err)
        self.assertEqual([c for c in self.calls if c[0][1:2] == ['run']], [])
        # Not only the registry: a host psql is the way around a failed pull.
        self.assertIn('Or pass --psql', err)
        self.assertIn('psql 16+', err)


class TestPullOutputContract(unittest.TestCase):
    """The cloud ``db`` commands hand ``run.pull_backend_image``
    ``pg_container._NotesToStderr``, not ``local run``'s output, so every
    attribute the pull reads on ``out`` must be one the wrapper has. Read from
    ``run.py``'s source: each function the pull can reach, by name."""

    def test_the_wrapper_has_every_attribute_the_pull_reads(self):
        from awscli.customizations.amplifygen3 import pg_container
        from awscli.customizations.amplifygen3.local import run as local_run

        with open(local_run.__file__) as f:
            tree = ast.parse(f.read())
        funcs = {
            n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)
        }
        reached, todo, reads, handed_on = set(), ['pull_backend_image'], {}, []
        while todo:
            name = todo.pop()
            if name in reached:
                continue
            reached.add(name)
            for node in ast.walk(funcs[name]):
                if isinstance(node, ast.Name) and node.id in funcs:
                    todo.append(node.id)
                elif (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == 'out'
                ):
                    reads.setdefault(node.attr, set()).add(name)
                elif isinstance(node, ast.Call) and not (
                    isinstance(node.func, ast.Name) and node.func.id in funcs
                ):
                    passed = [*node.args, *(k.value for k in node.keywords)]
                    if any(
                        isinstance(a, ast.Name) and a.id == 'out'
                        for a in passed
                    ):
                        handed_on.append((name, ast.unparse(node.func)))
        self.assertIn('json_mode', reads)  # the read that crashed
        missing = {
            attr: sorted(where)
            for attr, where in reads.items()
            if not hasattr(pg_container._NotesToStderr, attr)
        }
        self.assertEqual(
            missing, {}, 'read on the pull path, absent on _NotesToStderr'
        )
        # A function of another module would read `out` where this test cannot see.
        self.assertEqual(
            handed_on, [], '`out` handed outside run.py on the pull path'
        )


class TestContainerClient(unittest.TestCase):
    """The cloud clients run in the local backend image."""

    _CLIENT = None

    def setUp(self):
        from awscli.customizations.amplifygen3 import pg_container

        self.pg_container = pg_container
        self.client = pg_container.ContainerClient(
            '/usr/bin/docker',
            _RECORDED_IMAGE,
            'pg_dump',
        )

    def _completed(self, stdout='', rc=0, stderr=''):
        # The clients run without text mode, so their output is bytes.
        return subprocess.CompletedProcess(
            [], rc, stdout=stdout.encode(), stderr=stderr.encode()
        )

    def test_pg_dump_runs_in_the_image_with_english_messages(self):
        with patch.object(
            _db.subprocess, 'run', return_value=self._completed('-- dump')
        ) as run:
            self.assertEqual(
                _db.run_pg_dump(self.client, dict(CONN), ['--schema=public']),
                '-- dump',
            )
        argv, env = run.call_args[0][0], run.call_args[1]['env']
        entry = argv.index('--entrypoint')
        self.assertEqual(argv[:4], ['/usr/bin/docker', 'run', '--rm', '-i'])
        self.assertEqual(
            argv[entry + 1 : entry + 3], ['pg_dump', _RECORDED_IMAGE]
        )
        self.assertIn('LC_MESSAGES', argv[:entry])
        self.assertEqual(env['LC_MESSAGES'], 'C')
        self.assertEqual(argv[-1], '--schema=public')
        self.assertNotIn(CONN['token'], ' '.join(argv))

    def test_connect_gets_a_terminal_only_on_one(self):
        psql = self.client._replace(program='psql')
        for tty, flag in ((True, '-it'), (False, '-i')):
            with (
                self.subTest(tty=tty),
                patch.object(_db.sys.stdin, 'isatty', return_value=tty),
                patch.object(
                    _db.subprocess, 'run', return_value=self._completed(rc=0)
                ) as run,
            ):
                _db.CloudDbTarget(dict(CONN), psql=psql).interactive()
            argv = run.call_args[0][0]
            self.assertEqual(
                argv[:4], ['/usr/bin/docker', 'run', '--rm', flag]
            )
            self.assertNotIn(CONN['token'], ' '.join(argv))

    def test_a_dump_mismatch_names_the_image_not_an_install(self):
        hint = _db.CloudDbTarget(
            dict(CONN), pg_dump=self.client
        ).dump_error_hint(
            'pg_dump: error: aborting because of server version mismatch\n'
            'pg_dump: detail: server version: 18.1; pg_dump version: 17.6\n',
        )
        self.assertIn("local backend image's pg_dump is older", hint)
        self.assertIn('--pg-dump', hint)
        self.assertIn(self.pg_container.IMAGE_OVERRIDE_ENV, hint)

    def test_no_recorded_image_pulls_the_one_local_run_starts(self):
        from awscli.customizations.amplifygen3.local import run as local_run

        out = _leaf.AmplifyOutput(_globals(), lambda data: None)
        session = MagicMock()

        def pull(args, sink):
            self.assertIs(args.session, session)
            sink.info('Verified the local backend image 0.5.0 (sha256:abc)')
            return (_RECORDED_IMAGE, '0.5.0', None)

        with (
            patch.object(
                self.pg_container.local_db,
                'recorded_project_image',
                return_value=None,
            ),
            patch.object(
                self.pg_container,
                '_runtime_cli',
                return_value='/usr/bin/docker',
            ),
            patch.object(
                local_run, 'pull_backend_image', side_effect=pull
            ) as pulled,
            patch.dict(os.environ, _NO_HOST_PSQL),
            patch('sys.stdout', new_callable=io.StringIO) as stdout,
            patch('sys.stderr', new_callable=io.StringIO) as stderr,
        ):
            client = _db.resolve_psql(session=session, out=out)
        pulled.assert_called_once()
        self.assertEqual(client.image, _RECORDED_IMAGE)
        self.assertEqual(client.program, 'psql')
        # The note goes to stderr: stdout carries only the command's result.
        self.assertEqual(stdout.getvalue(), '')
        self.assertIn(
            'Verified the local backend image 0.5.0', stderr.getvalue()
        )

    def test_the_deploy_lint_never_pulls_an_image(self):
        with (
            patch.object(
                self.pg_container.local_db,
                'recorded_project_image',
                return_value=None,
            ),
            patch.dict(os.environ, _NO_HOST_PSQL),
        ):
            self.assertIsNone(_db.resolve_psql(pull=False))

    def test_override_is_read_from_its_variable(self):
        for env, expected in (
            ({'AWS_AMPLIFY_PSQL_IMAGE': 'new@sha256:1'}, 'new@sha256:1'),
            ({}, 'None'),
        ):
            self.assertEqual(
                override_read_at_import('pg_container', 'IMAGE_OVERRIDE', env),
                expected,
            )

    # --- which image gets the token -------------------------------------

    def _resolve(
        self, recorded, verified, in_store=True, pull=True, override=None
    ):
        """resolve_psql with ``recorded`` in amplify.local.json, ``verified``
        in this user's record, and the pull patched to a fresh release."""
        from awscli.customizations.amplifygen3.local import run as local_run

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _verify_here(self, tmp.name, verified)
        pulled_ref = _RECORDED_IMAGE.replace('a' * 64, 'b' * 64)
        out = _leaf.AmplifyOutput(_globals('json'), lambda data: None)
        with (
            patch.object(
                self.pg_container.local_db,
                'recorded_project_image',
                return_value=recorded,
            ),
            patch.object(self.pg_container, 'IMAGE_OVERRIDE', override),
            patch.object(
                self.pg_container,
                '_runtime_cli',
                return_value='/usr/bin/docker',
            ),
            patch.object(local_run, '_image_exists', return_value=in_store),
            patch.object(
                local_run,
                'pull_backend_image',
                return_value=(pulled_ref, '0.5.0', None),
            ) as pull_mock,
            patch.dict(os.environ, _NO_HOST_PSQL),
        ):
            client = _db.resolve_psql(session=MagicMock(), out=out, pull=pull)
        return client, pull_mock, pulled_ref

    # A committed
    # amplify.local.json must not choose the program that receives the token.
    def test_an_unverified_recorded_image_never_gets_the_token(self):
        evil = 'evil.example/pg@sha256:' + 'c' * 64
        client, pull, pulled_ref = self._resolve(recorded=evil, verified=None)
        pull.assert_called_once()
        self.assertEqual(client.image, pulled_ref)
        self.assertNotIn(evil, client.argv(_db._CLIENT_ENV))

    def test_a_verified_recorded_image_runs_from_the_store(self):
        client, pull, _ = self._resolve(_RECORDED_IMAGE, _RECORDED_IMAGE)
        pull.assert_not_called()
        self.assertEqual(client.image, _RECORDED_IMAGE)
        self.assertIn('--pull', client.argv(_db._CLIENT_ENV))

    def test_a_verified_image_the_store_lost_is_pulled_again(self):
        client, pull, pulled_ref = self._resolve(
            _RECORDED_IMAGE,
            _RECORDED_IMAGE,
            in_store=False,
        )
        pull.assert_called_once()
        self.assertEqual(client.image, pulled_ref)

    def test_the_deploy_lint_skips_an_unverified_record(self):
        client, pull, _ = self._resolve(
            'evil.example/pg@sha256:' + 'c' * 64,
            None,
            pull=False,
        )
        self.assertIsNone(client)
        pull.assert_not_called()

    def test_the_image_override_runs_as_is(self):
        client, pull, _ = self._resolve(
            _RECORDED_IMAGE,
            None,
            override='registry.example/psql:17',
        )
        pull.assert_not_called()
        self.assertEqual(client.image, 'registry.example/psql:17')
        # The user's own choice: the runtime may pull it.
        self.assertNotIn('--pull', client.argv(_db._CLIENT_ENV))

    def test_a_pull_needs_an_output_sink(self):
        with (
            patch.object(
                self.pg_container.local_db,
                'recorded_project_image',
                return_value=None,
            ),
            patch.object(
                self.pg_container,
                '_runtime_cli',
                return_value='/usr/bin/docker',
            ),
            patch.dict(os.environ, _NO_HOST_PSQL),
        ):
            with self.assertRaises(ValueError):
                _db.resolve_psql(session=MagicMock())

    # --- the runtime ------------------------------------------------------

    def _runtime_error(self, env, info_rc=0):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return subprocess.CompletedProcess(
                argv, info_rc, stdout='', stderr=''
            )

        with (
            patch.object(
                self.pg_container.local_db,
                'recorded_project_image',
                return_value=None,
            ),
            patch('shutil.which', return_value='/usr/bin/docker'),
            patch('subprocess.run', side_effect=fake_run),
            patch.dict(os.environ, {**_NO_HOST_PSQL, **env}),
        ):
            with self.assertRaises(ConfigError) as cm:
                _db.resolve_psql(session=MagicMock())
        self.assertNotIn('run', [argv[1] for argv in calls if len(argv) > 1])
        return cm.exception

    def test_an_engine_that_does_not_answer_is_a_missing_runtime(self):
        error = self._runtime_error(
            {'AWS_AMPLIFY_CONTAINER_RUNTIME': ''}, info_rc=1
        )
        self.assertEqual(error.code, 'CONTAINER_RUNTIME_NOT_FOUND')
        self.assertIn(
            'Or pass --psql (or AWS_AMPLIFY_PSQL_BIN) with a psql 16+',
            error.hint,
        )

    def test_an_unsupported_runtime_names_both_places_it_is_set(self):
        error = self._runtime_error(
            {'AWS_AMPLIFY_CONTAINER_RUNTIME': 'podman'}
        )
        self.assertEqual(error.code, 'UNSUPPORTED_CONTAINER_RUNTIME')
        self.assertEqual(
            error.hint, local_runtime.unsupported_runtime_resolution()
        )
        self.assertIn('"containerRuntime"', error.hint)

    # --- what the container can reach -------------------------------------

    def test_a_file_command_is_refused_in_the_container(self):
        psql = self.client._replace(program='psql')
        for sql, code, hint in (
            (
                "\\copy (select 1) to 'out.csv' csv",
                'HOST_FILE_COMMAND',
                '--psql',
            ),
            (
                "\\copy todos from 'todos.csv' csv",
                'HOST_FILE_COMMAND',
                'from stdin',
            ),
            ('\\i schema.sql', 'HOST_FILE_COMMAND', '--psql'),
            ('\\o result.txt', 'HOST_FILE_COMMAND', '--psql'),
        ):
            with (
                self.subTest(sql=sql),
                patch.object(_db.subprocess, 'run') as run,
            ):
                with self.assertRaises(_db.ValidationError) as cm:
                    _db.run_sql(psql, dict(CONN), sql, user_sql=True)
                run.assert_not_called()
                self.assertEqual(cm.exception.code, code)
                self.assertIn(hint, cm.exception.hint)

    def test_copy_from_stdin_reads_the_inherited_stdin(self):
        psql = self.client._replace(program='psql')
        with patch.object(
            _db.subprocess, 'run', return_value=self._completed('COPY 2\n')
        ) as run:
            _db.run_sql(
                psql, dict(CONN), '\\copy todos from stdin csv', user_sql=True
            )
        self.assertIsNone(run.call_args.kwargs['stdin'])
        # A host psql reads its own files: nothing is refused.
        with patch.object(
            _db.subprocess, 'run', return_value=self._completed('COPY 2\n')
        ):
            _db.run_sql('/usr/bin/psql', dict(CONN), "\\copy t to 'f.csv'")

    def _leftover_after(self, call):
        """What ``call`` (code over ``_db`` and ``runtime``, a stand-in that
        reads its input as ``run -i`` does) leaves unread of a child's
        standard input."""
        with tempfile.TemporaryDirectory() as d:
            runtime = fake_pg_client.write_fake_pg_client(
                d, name='docker', forwards_stdin=True
            )
            code = (
                'from awscli.customizations.amplifygen3 import pg_container\n'
                'from awscli.customizations.amplifygen3.backend import _db\n'
                f'runtime = {runtime!r}\n'
                f'client = pg_container.ContainerClient(runtime, '
                f'{_RECORDED_IMAGE!r}, "psql")\n'
                f'{call}\n'
            )
            return fake_pg_client.leftover_stdin(code)

    @skip_if_windows('The stand-in runtime starts through a #! line.')
    def test_sql_that_reads_no_stdin_leaves_the_callers_stdin_unread(self):
        for name, call in (
            (
                'db query',
                f"_db.run_sql(client, {dict(CONN)!r}, 'select 1', "
                "psql_args=['--csv'], user_sql=True)",
            ),
            (
                'the --version probe of a host psql wrapper',
                "_db._pg_client_version('psql', runtime, 'install psql')",
            ),
        ):
            with self.subTest(name):
                self.assertEqual(
                    self._leftover_after(call),
                    fake_pg_client.REST_OF_SCRIPT,
                    f"{name} handed psql this process's standard input, so "
                    'a script fed by a heredoc or a while-read loop loses '
                    'every line after this command',
                )

    @skip_if_windows('The stand-in runtime starts through a #! line.')
    def test_db_query_copy_from_stdin_reads_the_callers_stdin(self):
        call = (
            f'_db.run_sql(client, {dict(CONN)!r}, '
            "'copy todos from stdin csv', psql_args=['--csv'], user_sql=True)"
        )
        self.assertEqual(self._leftover_after(call), '')

    def test_only_sql_that_reads_stdin_gets_the_clis_stdin(self):
        psql = self.client._replace(program='psql')
        target = _db.CloudDbTarget(dict(CONN), psql=psql, pg_dump=self.client)
        with patch.object(
            _db.subprocess,
            'run',
            side_effect=lambda *args, **kwargs: self._completed(''),
        ) as run:
            for name, call, inherits in (
                (
                    'db query',
                    lambda: _db.run_sql(
                        psql, dict(CONN), 'select 1', user_sql=True
                    ),
                    False,
                ),
                (
                    'db query COPY FROM STDIN',
                    lambda: _db.run_sql(
                        psql,
                        dict(CONN),
                        'copy todos from stdin csv',
                        user_sql=True,
                    ),
                    True,
                ),
                (
                    'db query, a meta-command reading /dev/stdin',
                    lambda: _db.run_sql(
                        '/usr/bin/psql',
                        dict(CONN),
                        "\\copy todos from '/dev/stdin' csv",
                        user_sql=True,
                    ),
                    True,
                ),
                (
                    "the CLI's own COPY FROM STDIN",
                    lambda: target.run_sql_csv('copy todos from stdin csv'),
                    False,
                ),
                ('csv', lambda: target.run_sql_csv('select 1'), False),
                ('text', lambda: target.run_sql_text('select 1'), False),
                ('pg_dump', lambda: target.run_pg_dump([]), False),
            ):
                with self.subTest(name):
                    call()
                    stdin = run.call_args.kwargs.get('stdin')
                    self.assertEqual(stdin is None, inherits)
                    if not inherits:
                        self.assertIs(stdin, subprocess.DEVNULL)

    def test_db_query_passes_user_sql(self):
        target = _db.CloudDbTarget(dict(CONN), psql='/usr/bin/psql')
        with patch.object(
            _db,
            'run_sql',
            side_effect=lambda *a, **k: psql_output.unaligned(
                k['psql_args'], (['a'], [['1']])
            ),
        ) as run:
            target.run_sql_results('select 1 as a')
        self.assertTrue(run.call_args.kwargs['user_sql'])


class TestLint(LeafCase):
    def test_fail_on_exits_nonzero(self):
        def fake(psql, conn, sql, psql_args=None, user_sql=False):
            if 'pg_extension' in sql:
                return 'present\n'
            return 'schema,object,line,level,message\npublic,f,1,error,bad\n'

        with patch.object(_db, 'run_sql', side_effect=fake):
            rc, out, err = self._run(
                BackendDbLintCommand,
                make_args(fail_on='error'),
                output='json',
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(json.loads(out)[0]['message'], 'bad')
        self.assertEqual(json.loads(err)['Code'], 'LINT_FAILED')

    def test_fallback_warning_goes_to_stderr(self):
        def fake(psql, conn, sql, psql_args=None, user_sql=False):
            return '' if 'pg_extension' in sql else 'schema,level\n'

        with patch.object(_db, 'run_sql', side_effect=fake):
            rc, out, err = self._run(BackendDbLintCommand, make_args())
        self.assertEqual(rc, 0)
        self.assertIn('plpgsql_check', err)
        self.assertNotIn('plpgsql_check', out)


_SECURITY_CSV = (
    'schema,object,line,level,lint,message\n'
    'public,open_t,,error,rls_disabled_in_public,anon can access the table\n'
    'public,partial_a,,warning,rls_enabled_no_policy,anon see no rows\n'
    'public,gaps,,info,rls_enabled_no_policy,no policy\n'
)


class TestDeploySecurityLint(unittest.TestCase):
    """Deploy warns with the security lint db lint runs."""

    _RELAY_CONN = {
        'endpoint': 'br.relay',
        'port': '5432',
        'username': 'amplify_admin',
        'database': 'db',
    }

    def _warn(self, session='session', parsed_globals=None, **patches):
        """Run the deploy's lint. ``patches`` override the defaults: a
        branch with a relay connection (``relay``), a sign-in that mints
        ``ASOA`` (``mint``), a resolved psql (``psql``) and findings
        (``sql``). The deploy ran with ``--region ap-southeast-2`` unless
        ``parsed_globals`` says otherwise. Returns ``(stderr, resolve,
        run_sql, mint)``; the ``resolve_psql`` mock is
        ``self.resolve_psql``."""
        if parsed_globals is None:
            parsed_globals = MagicMock(region='ap-southeast-2')
        with (
            patch.object(
                lint_mod, 'deployment_branch_arn', return_value='arn:bb'
            ) as resolve,
            patch.object(
                _db,
                'relay_target',
                **patches.get(
                    'relay', {'return_value': dict(self._RELAY_CONN)}
                ),
            ),
            patch.object(
                lint_mod.psql_signin,
                'mint_access_token',
                **patches.get(
                    'mint',
                    {'return_value': {'token': 'ASOA', 'expiresAt': 'x'}},
                ),
            ) as mint,
            patch.object(
                _db,
                'resolve_psql',
                **patches.get('psql', {'return_value': 'psql'}),
            ) as resolve_psql,
            patch.object(
                _db,
                'run_sql',
                **patches.get('sql', {'return_value': _SECURITY_CSV}),
            ) as run,
            patch.object(
                relay,
                'caller_arn',
                **patches.get('caller', {'return_value': None}),
            ) as caller,
            patch('sys.stderr', new_callable=io.StringIO) as err,
        ):
            self.caller = caller
            lint_mod.warn_security_findings(
                'api',
                session,
                parsed_globals,
                'app',
                'preview',
                'd-1',
            )
        self.resolve_psql = resolve_psql
        return err.getvalue(), resolve, run, mint

    def test_warns_findings_at_db_lints_default_level(self):
        err, resolve, run, _ = self._warn()
        # The lint reports on the branch the deploy just migrated, so
        # the deployment id is part of the resolution.
        resolve.assert_called_once_with('api', 'app', 'preview', 'd-1')
        self.assertIn(
            dbexec_core.security_lint_sql(['public']),
            run.call_args[0][2],
        )
        self.assertIn(
            'Warning: error rls_disabled_in_public public.open_t: '
            'anon can access the table\n',
            err,
        )
        self.assertIn('warning rls_enabled_no_policy public.partial_a', err)
        self.assertNotIn('gaps', err)

    def test_logs_in_through_the_relay_with_a_sign_in_token(self):
        _, _, run, mint = self._warn()
        # Minted in the region the deploy ran in: --region here.
        mint.assert_called_once_with('session', region='ap-southeast-2')
        conn = run.call_args[0][1]
        self.assertEqual(conn['endpoint'], 'br.relay')
        self.assertEqual(conn['token'], 'ASOA')

    def test_without_region_the_token_is_minted_in_the_profiles_region(self):
        session = MagicMock()
        session.get_config_variable.side_effect = {
            'region': 'ap-southeast-2'
        }.get
        _, _, _, mint = self._warn(
            session=session, parsed_globals=MagicMock(region=None)
        )
        mint.assert_called_once_with(session, region='ap-southeast-2')

    def test_no_region_skips_the_lint_with_the_reason(self):
        session = MagicMock()
        session.get_config_variable.return_value = None
        err, _, run, mint = self._warn(
            session=session, parsed_globals=MagicMock(region=None)
        )
        mint.assert_not_called()
        run.assert_not_called()
        self.assertIn('Warning: Security lint NOT run', err)
        self.assertIn('No AWS region is configured.', err)

    def test_a_branch_without_a_relay_skips_the_lint_with_the_reason(self):
        no_relay = ConfigError(
            'Cannot connect to the database of arn:bb: the branch has no '
            'Postgres relay connection.',
            hint='Contact AWS Support with the branch ARN.',
        )
        err, _, run, mint = self._warn(relay={'side_effect': no_relay})
        mint.assert_not_called()
        run.assert_not_called()
        self.assertIn(
            'Warning: Security lint NOT run: row level security on the migrated '
            'tables was not checked.\n'
            '  Why: Cannot connect to the database of arn:bb',
            err,
        )
        self.assertIn('aws amplifygen3 db lint --env preview', err)

    def test_a_lapsed_sign_in_skips_the_lint_and_offers_no_login(self):
        lapsed = AmplifyError('Your AWS sign-in has expired.')
        err, _, run, _ = self._warn(mint={'side_effect': lapsed})
        run.assert_not_called()
        self.assertIn('Warning: ', err)
        self.assertIn('aws amplifygen3 db lint --env preview', err)

    def test_an_unreachable_database_fails_the_connect_in_seconds(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('PGCONNECT_TIMEOUT', None)
            self.assertEqual(_db._pg_env('t')['PGCONNECT_TIMEOUT'], '15')
            os.environ['PGCONNECT_TIMEOUT'] = '3'
            self.assertEqual(_db._pg_env('t')['PGCONNECT_TIMEOUT'], '3')

    def test_a_named_psql_runs_the_lint(self):
        _, _, run, _ = self._warn(psql={'return_value': '/env/psql'})
        self.assertEqual(run.call_args[0][0], '/env/psql')
        self.resolve_psql.assert_called_once_with(pull=False, has_flag=False)

    def test_an_image_verified_here_runs_the_lint_without_a_pull(self):
        err, _, run, _ = self._warn()
        self.resolve_psql.assert_called_once_with(pull=False, has_flag=False)
        self.assertEqual(run.call_args[0][0], 'psql')
        self.assertNotIn('Pulling', err)

    # The pull is opt-in: with no psql and no verified image, only
    # AWS_AMPLIFY_LINT_PULL pulls the image rather than skip the lint.
    def test_the_pull_variable_on_pulls_the_image(self):
        for value in ('1', 'true', 'Yes', ' on '):
            with patch.dict(os.environ, {'AWS_AMPLIFY_LINT_PULL': value}):
                err, _, run, _ = self._warn(
                    psql={'side_effect': [None, 'pulled']}
                )
            first, second = self.resolve_psql.call_args_list
            self.assertEqual(first.kwargs, {'pull': False, 'has_flag': False})
            self.assertEqual(second.kwargs['session'], 'session')
            self.assertFalse(second.kwargs['has_flag'])
            # The runtime's progress is captured, off the deploy's stdout.
            self.assertTrue(second.kwargs['out'].json_mode)
            self.assertEqual(run.call_args[0][0], 'pulled')
            self.assertIn(
                'Pulling the local backend image to run the security '
                'lint...\n',
                err,
            )
            self.assertIn('Warning: error rls_disabled_in_public', err)

    def test_without_the_pull_variable_the_lint_is_skipped_unpulled(self):
        for value in (None, '', '0', 'false', 'off', 'maybe'):
            with patch.dict(os.environ):
                os.environ.pop('AWS_AMPLIFY_LINT_PULL', None)
                if value is not None:
                    os.environ['AWS_AMPLIFY_LINT_PULL'] = value
                err, _, run, _ = self._warn(psql={'return_value': None})
            run.assert_not_called()
            self.resolve_psql.assert_called_once_with(
                pull=False, has_flag=False
            )
            self.assertNotIn('Pulling', err)
            self.assertIn('Security lint NOT run', err)
            self.assertIn('Set AWS_AMPLIFY_LINT_PULL=1', err)
            self.assertIn('AWS_AMPLIFY_PSQL_BIN', err)

    # A psql on PATH is never run: only one the variable names.
    def test_a_psql_on_path_alone_is_not_a_host_psql(self):
        with (
            patch.dict(os.environ),
            patch.object(_db.subprocess, 'check_output') as version,
            patch.object(
                _db.pg_container, 'container_client', return_value=None
            ) as container,
            patch('shutil.which', return_value='/usr/bin/psql'),
        ):
            os.environ.pop(_db.PSQL_ENV_VAR, None)
            self.assertIsNone(_db.resolve_psql(pull=False, has_flag=False))
        version.assert_not_called()
        container.assert_called_once()

    def test_has_flag_false_drops_the_flag_from_the_container_hint(self):
        with (
            patch.object(_db, '_host_client', return_value=None),
            patch.object(
                _db.pg_container, 'container_client', return_value='c'
            ) as container,
        ):
            _db.resolve_psql(pull=False, has_flag=False)
            self.assertIsNone(container.call_args[0][1])
            _db.resolve_psql(pull=False)
            self.assertEqual(container.call_args[0][1], '--psql')

    def test_the_pull_variable_on_leaves_a_found_psql_alone(self):
        with patch.dict(os.environ, {'AWS_AMPLIFY_LINT_PULL': '1'}):
            err, _, run, _ = self._warn(psql={'return_value': '/env/psql'})
        self.assertEqual(run.call_args[0][0], '/env/psql')
        self.resolve_psql.assert_called_once_with(pull=False, has_flag=False)
        self.assertNotIn('Pulling', err)

    def test_a_pull_that_fails_skips_the_lint_with_its_reason(self):
        failed = ConfigError(
            'Could not pull and verify the local backend image.',
            hint='Check the network, then retry.',
        )
        with patch.dict(os.environ, {'AWS_AMPLIFY_LINT_PULL': '1'}):
            err, _, run, _ = self._warn(psql={'side_effect': [None, failed]})
        run.assert_not_called()
        self.assertIn(
            'Warning: Security lint NOT run: row level security on the migrated '
            'tables was not checked.\n'
            '  Why: Could not pull and verify the local backend image. '
            'Check the network, then retry.\n'
            '  Run it: aws amplifygen3 db lint --env preview\n',
            err,
        )

    def test_a_lint_that_cannot_run_only_warns(self):
        err, _, run, _ = self._warn(
            psql={
                'side_effect': ConfigError(
                    'psql is not on PATH.',
                    hint='Install the PostgreSQL 16+ client.',
                )
            },
        )
        run.assert_not_called()
        self.assertIn(
            'Warning: Security lint NOT run: row level security on the migrated '
            'tables was not checked.\n'
            '  Why: psql is not on PATH. '
            'Install the PostgreSQL 16+ client.\n'
            '  Run it: aws amplifygen3 db lint --env preview\n',
            err,
        )

    # AG3QA-141: a refused login printed psql's error and "psql exited 2"
    # as one trailing line after "Deployment succeeded!", with no hint.
    def test_a_refused_login_names_the_caller_the_grant_and_the_branch(self):
        caller = 'arn:aws:sts::123456789012:assumed-role/Dev/alice'
        err, _, _, _ = self._warn(
            sql={
                'side_effect': AmplifyError(
                    _LOGIN_REFUSED + '\npsql exited 2.'
                )
            },
            caller={'return_value': caller},
        )
        self.assertTrue(
            err.startswith(
                'Warning: Security lint NOT run: row level security on the '
                'migrated tables was not checked.\n'
                '  Why: psql: error: connection to server at '
            ),
            err,
        )
        self.assertIn(
            'FATAL:  IAM authentication failed\n    psql exited 2. '
            f'If the relay refused the sign-in, check that {caller} is '
            'allowed amplifygen3:Connect on arn:bb.\n'
            '  Run it: aws amplifygen3 db lint --env preview\n',
            err,
        )
        self.caller.assert_called_once_with('session')

    def test_a_lint_that_ran_asks_sts_nothing(self):
        self._warn()
        self.caller.assert_not_called()


class TestDump(LeafCase):
    def test_uses_pg_dump_and_excludes_internal_schemas(self):
        with patch.object(_db, 'run_pg_dump', return_value='-- DUMP') as run:
            rc, out, _ = self._run(
                BackendDbDumpCommand,
                make_args(pg_dump='/x'),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(out, '-- DUMP')
        assert_client_resolved(self, self.resolve_pg_dump, '/x', self.session)
        self.resolve_psql.assert_not_called()
        pg_dump, _, dump_args = run.call_args[0]
        self.assertEqual(pg_dump, '/usr/bin/pg_dump')
        self.assertIn('--exclude-schema=auth', dump_args)

    def _dump_as(self, login, pg_dump_stdout, **args):
        """``db dump``'s output for a relay whose login is ``login``."""
        self.api.get_branch.return_value = {
            'BranchArn': _ARN,
            'Backend': _relay_backend({**CONN, 'username': login}),
        }
        with patch.object(_db, 'run_pg_dump', return_value=pg_dump_stdout):
            rc, out, _ = self._run(BackendDbDumpCommand, make_args(**args))
        self.assertEqual(rc, 0)
        return out

    def test_a_dump_leaves_out_what_only_the_backend_can_restore(self):
        # The backend's event triggers, its roles' default privileges and its
        # extensions schema's owner: a restore as the relay's login, the app's
        # own, would refuse each one.
        out = self._dump_as(
            pg_dump_output.LOGIN, pg_dump_output.WITH_EVENT_TRIGGERS
        )
        self.assertNotIn(
            '\nCREATE EVENT TRIGGER amplify_',
            out,
            "the dump holds the backend's event triggers, which only a "
            'superuser can restore',
        )
        self.assertEqual(out, pg_dump_output.RESTORABLE)

    def test_a_dump_keeps_the_default_privileges_of_the_relays_login(self):
        own = (
            '--\n-- Name: DEFAULT PRIVILEGES FOR TABLES; Type: DEFAULT ACL; '
            'Schema: public; Owner: u\n--\n\n'
            'ALTER DEFAULT PRIVILEGES FOR ROLE u IN SCHEMA public GRANT '
            'SELECT ON TABLES TO anon;\n\n\n'
        )
        other = own.replace('Owner: u', 'Owner: amplify').replace(
            'ROLE u ', 'ROLE amplify '
        )
        for scope in ({}, {'schema': 'public'}):
            with self.subTest(scope=scope):
                self.assertEqual(self._dump_as('u', own + other, **scope), own)

    def test_compat_flags_are_accepted_and_change_nothing(self):
        table = BackendDbDumpCommand(MagicMock())._build_arg_table()
        self.assertIn('use-copy', table)
        self.assertIn('keep-comments', table)
        with patch.object(_db, 'run_pg_dump', return_value='-- DUMP') as run:
            self._run(BackendDbDumpCommand, make_args())
            self._run(
                BackendDbDumpCommand,
                make_args(use_copy=True, keep_comments=True),
            )
        plain, compat = (c[0][2] for c in run.call_args_list)
        self.assertEqual(plain, compat)

    def test_table_reaches_pg_dump(self):
        with patch.object(_db, 'run_pg_dump', return_value='-- DUMP') as run:
            rc, _, _ = self._run(
                BackendDbDumpCommand,
                make_args(
                    data_only=True, table=['public.slots,public.teachers']
                ),
            )
        self.assertEqual(rc, 0)
        dump_args = run.call_args[0][2]
        self.assertIn('--table=public.slots', dump_args)
        self.assertIn('--table=public.teachers', dump_args)

    def test_unmatched_table_hint_names_the_table(self):
        failed = subprocess.CompletedProcess(
            [],
            1,
            stdout=b'',
            stderr=b'pg_dump: error: no matching tables were found for '
            b'pattern "public.teacher"\n',
        )
        with patch.object(_db.subprocess, 'run', return_value=failed):
            rc, _, err = self._run(
                BackendDbDumpCommand,
                make_args(table=['public.teacher']),
                output='json',
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertIn('public.teacher', error['Message'])
        self.assertIn('--table', error['Hint'])
        self.assertNotIn('env get', error['Hint'])

    def test_schema_with_table_is_refused_before_connecting(self):
        with patch.object(_db, 'run_pg_dump') as run:
            rc, _, err = self._run(
                BackendDbDumpCommand,
                make_args(schema=['shop'], table=['orders']),
                output='json',
            )
        self.assertNotEqual(rc, 0)
        self.assertEqual(json.loads(err)['Code'], 'SCHEMA_WITH_TABLE')
        run.assert_not_called()

    def _dump_error(self, stderr):
        failed = subprocess.CompletedProcess(
            [], 1, stdout=b'', stderr=stderr.encode()
        )
        with patch.object(_db.subprocess, 'run', return_value=failed):
            rc, _, err = self._run(
                BackendDbDumpCommand,
                make_args(),
                output='json',
            )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'DUMP_ERROR')
        return error

    def test_server_version_mismatch_names_the_client_not_the_deployment(self):
        error = self._dump_error(
            'pg_dump: error: aborting because of server version mismatch\n'
            'pg_dump: detail: server version: 18.1; pg_dump version: 17.6\n'
        )
        self.assertIn(
            'server version: 18.1; pg_dump version: 17.6',
            error['Message'],
        )
        self.assertNotIn('env get', error['Hint'])
        self.assertIn('PostgreSQL 18+ pg_dump', error['Hint'])
        self.assertIn('--pg-dump', error['Hint'])
        self.assertIn(_db.PG_DUMP_ENV_VAR, error['Hint'])

    def test_other_dump_failures_keep_the_deployment_hint(self):
        error = self._dump_error(
            'pg_dump: error: connection to server at "db.example.com" '
            'failed: Connection refused\n'
        )
        self.assertIn('Connection refused', error['Message'])
        self.assertIn('env get', error['Hint'])


class TestReport(LeafCase):
    def test_writes_one_csv_per_diagnostic(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(_db, 'run_sql', return_value='a\n1\n'),
        ):
            rc, out, _ = self._run(
                BackendDbReportCommand, make_args(output_dir=d)
            )
            self.assertEqual(rc, 0)
            self.assertIn('db-stats.csv', os.listdir(d))
        # One token, one ARN resolution for the whole report.
        self.mint.assert_called_once()

    def test_help_says_which_diagnostics_are_skipped(self):
        # `report` skips the pg_stat_statements
        # diagnostics and still writes the rest, so its help must not promise
        # no partial set.
        text = ' '.join(BackendDbReportCommand.DESCRIPTION.split())
        self.assertIn('calls and outliers are skipped with a warning', text)
        self.assertNotIn('leaves no partial output', text)


class TestInspect(LeafCase):
    """Without a name, outside CI, the diagnostic is picked from the fixed
    catalog; in CI the missing name is refused before connecting."""

    def test_no_name_picks_a_diagnostic(self):
        with (
            patch.object(
                inspect_mod, 'pick_required_option', return_value='locks'
            ) as pick,
            patch.object(_db, 'run_sql', return_value='a\n1\n') as run,
        ):
            rc, _, _ = self._run(BackendDbInspectCommand, make_args())
        self.assertEqual(rc, 0)
        title, rows = pick.call_args.args
        self.assertEqual(title, 'Select the diagnostic to run:')
        self.assertEqual(list(rows), dbexec_core.inspect_names())
        self.assertEqual(run.call_args[0][2], dbexec_core.INSPECT_SQL['locks'])

    def test_no_name_in_ci_is_refused_before_connecting(self):
        with (
            patch.dict('os.environ', {'CI': 'true'}),
            patch.object(inspect_mod, 'pick_required_option') as pick,
        ):
            rc, _, err = self._run(BackendDbInspectCommand, make_args())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('A diagnostic name is required', err)
        self.assertIn('db-stats', err)
        pick.assert_not_called()
        self.mint.assert_not_called()

    def test_the_name_is_optional_only_for_the_cloud_leaf(self):
        # local db inspect does not prompt, so its positional stays required.
        self.assertEqual(inspect_mod._INSPECT_ARGS[0]['nargs'], '?')
        self.assertNotIn('nargs', db_commands_core.INSPECT_ARGS[0])


class TestConnect(LeafCase):
    def test_help_names_db_query_to_run_sql(self):
        # A script needs `db query`, not only `db token`.
        self.assertIn(
            '``aws amplifygen3 db query``', BackendDbConnectCommand.DESCRIPTION
        )
        self.assertIn(
            '``aws amplifygen3 db token``', BackendDbConnectCommand.DESCRIPTION
        )

    def test_returns_psql_exit_code(self):
        with patch.object(relay.subprocess, 'call', return_value=7) as call:
            rc, _, _ = self._run(BackendDbConnectCommand, make_args())
        self.assertEqual(rc, 7)
        (argv,), kwargs = call.call_args
        self.assertEqual(argv[0], '/usr/bin/psql')
        self.assertEqual(kwargs['env']['PGPASSWORD'], CONN['token'])


class TestToken(LeafCase):
    def test_help_says_which_clients_cannot_use_the_uri(self):
        # f16 (2026-11-19): Node's pg reads sslrootcert=system as a file path.
        self.assertIn('sslrootcert=system', BackendDbTokenCommand.DESCRIPTION)
        self.assertIn("Node's pg", BackendDbTokenCommand.DESCRIPTION)
        self.assertIn(
            'host, port, user, database and token',
            BackendDbTokenCommand.DESCRIPTION,
        )

    _URI = (
        'postgresql://u:tok%2Fen%2B%3D@db.example.com:5432/d'
        '?sslmode=verify-full&sslrootcert=system'
    )

    def _run_query(self, args, query, output=None):
        """Run token with the global --query (and --output)."""
        cmd = BackendDbTokenCommand(self.session_with_no_config())
        parsed_globals = _globals(output)
        parsed_globals.query = jmespath.compile(query) if query else None
        out = io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', io.StringIO()):
            rc = cmd._run_main(args, parsed_globals)
        return rc, out.getvalue()

    def session_with_no_config(self):
        session = MagicMock()
        session.get_config_variable.return_value = None
        return session

    def test_output_json_prints_the_connection_record(self):
        rc, out, _ = self._run(
            BackendDbTokenCommand, make_args(), output='json'
        )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data['host'], 'db.example.com')
        self.assertEqual(data['sslmode'], 'verify-full')
        self.assertEqual(data['token'], 'tok/en+=')
        self.assertEqual(data['expiresAt'], '2026-09-29T22:00Z')
        # Token percent-encoded into the URI, with the TLS parameters.
        self.assertEqual(data['uri'], self._URI)
        self.resolve_psql.assert_not_called()

    def test_output_text_query_uri_prints_the_bare_url(self):
        rc, out = self._run_query(make_args(), 'uri', 'text')
        self.assertEqual((rc, out), (0, self._URI + '\n'))

    def test_query_alone_prints_json(self):
        rc, out = self._run_query(make_args(), 'expiresAt')
        self.assertEqual((rc, json.loads(out)), (0, '2026-09-29T22:00Z'))

    def test_psql_hint_keeps_token_in_env(self):
        rc, out, _ = self._run(BackendDbTokenCommand, make_args())
        self.assertEqual(rc, 0)
        self.assertIn(
            'PGPASSWORD=tok/en+= PGSSLMODE=verify-full '
            'PGSSLROOTCERT=system psql -h db.example.com -p 5432 -U u -d d',
            out,
        )
        self.assertNotRegex(out, r'(?mi)^\s*token:')

    def test_the_record_lines_its_values_up_under_labels_for_people(self):
        rc, out, _ = self._run(BackendDbTokenCommand, make_args())
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertIn('  Host:       db.example.com', lines)
        self.assertIn('  SSL mode:   verify-full', lines)
        self.assertIn('  Expires at: 2026-09-29T22:00Z', lines)

    def test_superuser_is_a_local_flag_only(self):
        # A cloud backend has no superuser login to hand out.
        self.assertNotIn(
            'superuser',
            {a['name'] for a in BackendDbTokenCommand.ARGS},
        )


class TestHumanBlock(unittest.TestCase):
    def test_a_progress_line_starts_at_column_0(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _leaf.AmplifyOutput(_globals(), lambda data: None).info(
                'Reading schema public...'
            )
        self.assertEqual(out.getvalue(), 'Reading schema public...\n')

    def test_a_result_block_lines_its_values_up_one_list_item_per_line(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _leaf.AmplifyOutput(_globals(), lambda data: None).success(
                'Wrote 2 report file(s) to out',
                data={
                    'output_dir': 'out',
                    'files': ['out/a.csv', 'out/b.csv'],
                    'skipped': [],
                },
            )
        self.assertEqual(
            out.getvalue().splitlines(),
            [
                '\u2713 Wrote 2 report file(s) to out',
                '  Output directory: out',
                '  Files:            out/a.csv',
                '                    out/b.csv',
                '  Skipped:          -',
            ],
        )


class TestLocalTargetUnchanged(unittest.TestCase):
    def test_local_target_error_and_hint(self):
        target = local_leaf.LocalDbTarget(
            local_leaf._db.StackConnection('amplify_demo', 'url', 'pw')
        )
        self.assertIs(target.error, local_leaf._db.LocalDbError)
        self.assertIn('local status', target.status_hint)
        self.assertEqual(
            target.dump_error_hint('pg_dump: error: connection refused'),
            target.status_hint,
        )


_RELAY = {
    'Host': 'br-1234.db.amplify.app',
    'Port': 5432,
    'Username': 'amplify_admin',
    'DatabaseName': 'br-1234',
}


_STATUS_COMMAND = (
    'aws amplifygen3 branch get --app my-app --env preview --name main'
)


class TestOpenLogin(unittest.TestCase):
    def setUp(self):
        self.api = MagicMock()
        self.api.get_branch.return_value = {
            'BranchArn': _ARN,
            'Backend': {'Status': 'READY', 'DatabaseConnection': dict(_RELAY)},
        }
        self.mint = MagicMock(
            return_value={
                'token': 'ASOAsignin',
                'expiresAt': '2026-11-07T20:00:00Z',
            }
        )

    def _login(self):
        return _db.open_login(self.api, _ARN, self.mint)

    def _no_relay(self, status):
        """Log in to a branch with no relay connection and ``status``;
        return the error, after checking nothing was minted."""
        backend = {'Status': status} if status else {}
        self.api.get_branch.return_value = {
            'BranchArn': _ARN,
            'Backend': backend,
        }
        self.mint.reset_mock()
        with self.assertRaises(ConfigError) as raised:
            self._login()
        self.mint.assert_not_called()
        return raised.exception

    def test_takes_the_relay_connection_and_a_sign_in_password(self):
        self.assertEqual(
            self._login(),
            {
                'endpoint': _RELAY['Host'],
                'port': '5432',
                'username': 'amplify_admin',
                'database': 'br-1234',
                'token': 'ASOAsignin',
                'expires_at': '2026-11-07T20:00:00Z',
                'branch_arn': _ARN,
            },
        )
        self.api.get_branch.assert_called_once_with(
            'my-app', 'preview', 'main'
        )

    def test_a_failed_lookup_propagates_and_mints_nothing(self):
        self.api.get_branch.side_effect = AmplifyError('AccessDenied')
        with self.assertRaises(AmplifyError):
            self._login()
        self.mint.assert_not_called()

    def test_no_database_auth_token_path_is_left(self):
        from awscli.customizations.amplifygen3.api import AmplifyApiClient

        self.assertFalse(
            hasattr(AmplifyApiClient, 'generate_database_auth_token'),
        )
        for name in ('mint_token', 'auth_mode', 'AUTH_MODE_ENV_VAR'):
            with self.subTest(name):
                self.assertFalse(hasattr(_db, name))

    def test_a_paused_backend_is_told_to_resume_it(self):
        for status in ('PAUSED', 'PAUSING'):
            with self.subTest(status=status):
                error = self._no_relay(status)
                self.assertIn(f'its backend is {status}', str(error))
                self.assertIn(
                    "Run 'aws amplifygen3 backend resume --app my-app', wait "
                    f"until '{_STATUS_COMMAND}' shows READY, then retry.",
                    error.hint,
                )

    def test_a_backend_still_coming_up_is_told_to_wait_for_ready(self):
        for status in ('CREATING', 'RESUMING'):
            with self.subTest(status=status):
                error = self._no_relay(status)
                self.assertIn(f'its backend is {status}', str(error))
                self.assertEqual(
                    error.hint,
                    f"Retry once '{_STATUS_COMMAND}' shows READY.",
                )

    def test_a_ready_backend_without_a_relay_is_told_to_contact_support(self):
        error = self._no_relay('READY')
        self.assertIn(
            'the branch has no Postgres relay connection', str(error)
        )
        self.assertIn('Contact AWS Support with the branch ARN.', error.hint)

    def test_any_other_state_points_at_the_status_command(self):
        for status, reason in (
            ('FAILED_TO_CREATE', 'its backend is FAILED_TO_CREATE'),
            ('DELETING', 'its backend is DELETING'),
            (None, 'it has no backend database'),
        ):
            with self.subTest(status=status):
                error = self._no_relay(status)
                self.assertIn(reason, str(error))
                self.assertIn(f"Run '{_STATUS_COMMAND}'", error.hint)
                self.assertIn('need it READY', error.hint)


class TestLeavesThroughTheRelay(LeafCase):
    def setUp(self):
        super().setUp()
        self.api.get_branch.return_value['Backend'] = {
            'Status': 'READY',
            'DatabaseConnection': dict(_RELAY),
        }
        self.mint.return_value = {
            'token': 'ASOAsignin',
            'expiresAt': '2026-11-07T20:00:00Z',
        }

    def test_a_query_runs_through_the_relay_with_a_sign_in_password(self):
        with patch.object(
            _db, 'run_sql', side_effect=_answers('a\n1\n')
        ) as run:
            rc, _, err = self._run(
                BackendDbQueryCommand, make_args(sql='select 1')
            )
        self.assertEqual(rc, 0, err)
        _, conn, _ = run.call_args[0]
        self.assertEqual(conn['endpoint'], _RELAY['Host'])
        self.assertEqual(conn['username'], 'amplify_admin')
        self.assertEqual(conn['token'], 'ASOAsignin')
        self.mint.assert_called_once()

    def test_db_token_prints_the_relay_connection(self):
        rc, out, err = self._run(
            BackendDbTokenCommand,
            make_args(),
            output='json',
        )
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc['host'], _RELAY['Host'])
        self.assertEqual(doc['user'], 'amplify_admin')
        self.assertEqual(doc['token'], 'ASOAsignin')


# The relay's refusal of a login (SQLSTATE 28000), as psql reports it.
_LOGIN_REFUSED = (
    'psql: error: connection to server at "br-1234.db.amplify.app" '
    '(10.0.0.1), port 5432 failed: FATAL:  IAM authentication failed'
)
_CONNECT_HINT = (
    'If the relay refused the sign-in, check that your AWS identity is '
    f'allowed amplifygen3:Connect on {_ARN}.'
)


def _every_db_leaf(d):
    """Each cloud db leaf that runs psql or pg_dump, with arguments that reach
    the client; ``d`` is a directory for the leaves that write files."""
    return (
        (BackendDbQueryCommand, make_args(sql='select 1')),
        (BackendDbLintCommand, make_args()),
        (BackendDbInspectCommand, make_args(name='db-stats')),
        (BackendDbReportCommand, make_args(output_dir=d)),
        (BackendDbDumpCommand, make_args()),
        (
            BackendGenTypesCommand,
            make_args(
                output_file=f'{d}/types.ts',
                default_schema=None,
                postgrest_version=None,
                language='typescript',
            ),
        ),
    )


# The relay refused the login, and the hint
# said "Check your SQL. Check the environment's backend is deployed".
class TestRelayRefusedLogin(LeafCase):
    def _refused(self, cmd_cls, args):
        """Run ``cmd_cls`` against a relay that refuses the login; return
        its structured error."""
        refusal = _db.AmplifyError(_LOGIN_REFUSED)
        with (
            patch.object(_db, 'run_sql', side_effect=refusal),
            patch.object(_db, 'run_pg_dump', side_effect=refusal),
        ):
            rc, _, err = self._run(cmd_cls, args, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC, err)
        return json.loads(err)

    def test_every_db_leaf_names_the_connect_grant(self):
        with tempfile.TemporaryDirectory() as d:
            for cmd_cls, args in _every_db_leaf(d):
                with self.subTest(cmd_cls.NAME):
                    error = self._refused(cmd_cls, args)
                    self.assertIn(
                        'IAM authentication failed', error['Message']
                    )
                    self.assertEqual(error['Hint'], _CONNECT_HINT)

    def test_every_db_leaf_names_the_caller(self):
        caller = f'arn:aws:sts::{_ARN.split(":")[4]}:assumed-role/Dev/alice'
        relay.caller_arn.return_value = caller
        with tempfile.TemporaryDirectory() as d:
            for cmd_cls, args in _every_db_leaf(d):
                with self.subTest(cmd_cls.NAME):
                    error = self._refused(cmd_cls, args)
                    self.assertEqual(
                        error['Hint'],
                        'If the relay refused the sign-in, check that '
                        f'{caller} is allowed amplifygen3:Connect on {_ARN}.',
                    )

    def test_a_caller_in_another_account_is_told_so(self):
        relay.caller_arn.return_value = (
            'arn:aws:sts::999999999999:assumed-role/Dev/alice'
        )
        error = self._refused(BackendDbQueryCommand, make_args(sql='select 1'))
        self.assertEqual(
            error['Hint'],
            'You are signed in to account 999999999999, but '
            f'{_ARN} is in account {_ARN.split(":")[4]}.',
        )

    def test_a_session_that_opens_asks_sts_nothing(self):
        with patch.object(
            _db,
            'run_sql',
            return_value='schema,object,line,level,lint,message\n',
        ):
            rc, _, err = self._run(
                BackendDbLintCommand, make_args(), output='json'
            )
        self.assertEqual(rc, 0, err)
        relay.caller_arn.assert_not_called()

    def test_the_target_asks_for_the_caller_once(self):
        ask = MagicMock(return_value=None)
        target = _db.CloudDbTarget(
            {**CONN, 'branch_arn': _ARN},
            caller_arn=ask,
        )
        self.assertEqual(target.login_refused_hint, _CONNECT_HINT)
        self.assertEqual(target.login_refused_hint, _CONNECT_HINT)
        ask.assert_called_once_with()

    def test_other_failures_keep_the_status_hint(self):
        with patch.object(
            _db, 'run_sql', side_effect=_db.AmplifyError('connection refused')
        ):
            rc, _, err = self._run(
                BackendDbLintCommand, make_args(), output='json'
            )
        self.assertEqual(rc, GENERAL_ERROR_RC, err)
        self.assertEqual(
            json.loads(err)['Hint'], _db.CloudDbTarget.status_hint
        )

    def test_a_target_with_no_branch_arn_still_names_the_grant(self):
        target = _db.CloudDbTarget(dict(CONN))
        self.assertIn(
            'amplifygen3:Connect on the branch',
            target.dump_error_hint(_LOGIN_REFUSED),
        )


_TLS_VERIFY_FAILED = (
    'psql: error: connection to server at "br-1234.db.amplify.app" '
    '(10.0.0.1), port 5432 failed: SSL error: certificate verify failed'
)


# Neither variable that replaces a host client's default trust store is set.
_NO_CERT_OVERRIDE = {'SSL_CERT_FILE': '', 'SSL_CERT_DIR': ''}


class TestServerCertificateNotVerified(LeafCase):
    """A failed certificate check is neither the SQL nor the
    deployment, so the hint names the trust store the client checked."""

    def _hint(self, cmd_cls, args, env):
        failure = _db.AmplifyError(_TLS_VERIFY_FAILED)
        with (
            patch.object(_db, 'run_sql', side_effect=failure),
            patch.object(_db, 'run_pg_dump', side_effect=failure),
            patch.dict(os.environ, env),
        ):
            rc, _, err = self._run(cmd_cls, args, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC, err)
        return json.loads(err)['Hint']

    def test_every_db_leaf_names_the_trust_store(self):
        with tempfile.TemporaryDirectory() as d:
            for cmd_cls, args in _every_db_leaf(d):
                with self.subTest(cmd_cls.NAME):
                    hint = self._hint(cmd_cls, args, _NO_CERT_OVERRIDE)
                    self.assertIn("this machine's default trust store", hint)
                    for wrong in (
                        'Check your SQL',
                        'env get',
                        'pg_stat_statements',
                    ):
                        self.assertNotIn(wrong, hint)

    def test_a_host_client_names_the_variable_that_replaced_the_store(self):
        for env, named in (
            (
                {'SSL_CERT_FILE': '/etc/rds-bundle.pem'},
                'SSL_CERT_FILE (/etc/rds-bundle.pem)',
            ),
            (
                {'SSL_CERT_DIR': '/etc/rds-certs'},
                'SSL_CERT_DIR (/etc/rds-certs)',
            ),
        ):
            with self.subTest(env=env):
                hint = self._hint(
                    BackendDbQueryCommand,
                    make_args(sql='select 1'),
                    {**_NO_CERT_OVERRIDE, **env},
                )
                self.assertIn(named, hint)

    def test_the_image_client_names_the_images_trust_store(self):
        from awscli.customizations.amplifygen3 import pg_container

        for image, source in (
            (_RECORDED_IMAGE, 'the local backend image'),
            (
                'registry.example/psql:17',
                'the image AWS_AMPLIFY_PSQL_IMAGE names',
            ),
        ):
            with (
                self.subTest(image=image),
                patch.object(
                    pg_container, 'IMAGE_OVERRIDE', 'registry.example/psql:17'
                ),
                patch.object(
                    pg_container,
                    'IMAGE_OVERRIDE_ENV',
                    'AWS_AMPLIFY_PSQL_IMAGE',
                ),
            ):
                self.resolve_psql.return_value = pg_container.ContainerClient(
                    '/usr/bin/docker',
                    image,
                    'psql',
                )
                hint = self._hint(
                    BackendDbQueryCommand,
                    make_args(sql='select 1'),
                    {'SSL_CERT_FILE': '/etc/rds-bundle.pem'},
                )
            self.assertIn(f'runs in a container from {source}', hint)
            self.assertIn('--psql', hint)
            # The container gets no SSL_CERT_FILE, so naming it would mislead.
            self.assertNotIn('SSL_CERT_FILE', hint)


# Every command that logs in to a cloud branch database.
_LOGIN_COMMANDS = (
    BackendDbTokenCommand,
    BackendDbConnectCommand,
    BackendDbQueryCommand,
    BackendDbLintCommand,
    BackendDbDumpCommand,
    BackendDbInspectCommand,
    BackendDbReportCommand,
    BackendGenTypesCommand,
    BackendSeedCommand,
)


class TestAwsSigninFlag(LeafCase):
    def test_every_login_command_takes_aws_signin_and_not_direct(self):
        for cmd_cls in _LOGIN_COMMANDS:
            with self.subTest(cmd_cls.NAME):
                table = cmd_cls(MagicMock())._build_arg_table()
                self.assertIn('aws-signin', table)
                self.assertNotIn('direct', table)

    def test_aws_signin_is_accepted_and_left_out_of_help(self):
        for cmd_cls in _LOGIN_COMMANDS:
            with self.subTest(cmd_cls.NAME):
                table = cmd_cls(MagicMock())._build_arg_table()
                self.assertIn(
                    '--aws-signin',
                    ArgTableArgParser(table)._option_string_actions,
                )
                self.assertTrue(table['aws-signin']._UNDOCUMENTED)

    def test_a_branch_without_a_relay_fails_with_the_next_step(self):
        # With or without --aws-signin: there is no other way in.
        self.api.get_branch.return_value['Backend'] = {'Status': 'READY'}
        for cmd_cls, extra in (
            (BackendDbTokenCommand, {}),
            (BackendDbQueryCommand, {'sql': 'select 1'}),
        ):
            for aws_signin in (False, True):
                with self.subTest(cmd_cls.NAME, aws_signin=aws_signin):
                    rc, _, err = self._run(
                        cmd_cls,
                        make_args(aws_signin=aws_signin, **extra),
                    )
                    self.assertEqual(rc, CONFIGURATION_ERROR_RC, err)
                    self.assertIn('no Postgres relay connection', err)
                    self.assertIn('Contact AWS Support', err)
        self.mint.assert_not_called()


class TestPsqlSessionExit(unittest.TestCase):
    """``db connect`` exits with psql's own code, and a failed session is
    the customer's in telemetry rather than a returned, unattributed code."""

    def test_a_clean_session_exits_zero(self):
        self.assertEqual(relay.psql_session_exit(0), 0)

    def test_a_failed_session_ends_with_psqls_code(self):
        for code in (1, 3, 130):
            with self.subTest(code=code):
                with self.assertRaises(ReportedFailure) as ctx:
                    relay.psql_session_exit(code)
                self.assertEqual(ctx.exception.exit_code, code)
                self.assertEqual(ctx.exception.reason, 'PsqlExited')
                self.assertEqual(ctx.exception.category, CUSTOMER_ERROR)

    def test_a_connection_failure_is_named(self):
        with self.assertRaises(ReportedFailure) as ctx:
            relay.psql_session_exit(relay.PSQL_CONNECTION_FAILED)
        self.assertEqual(ctx.exception.reason, 'PsqlConnectionFailed')


class TestEnsureSignedInFailures(unittest.TestCase):
    """A sign-in the customer has to redo is an :class:`AuthError`: it exits
    with the credentials code and is the customer's in telemetry."""

    def setUp(self):
        self.lapsed = AmplifyError('Your AWS sign-in has expired.')
        for target, kwargs in (
            ('mint_access_token', {'side_effect': self.lapsed}),
            ('needs_sign_in', {'return_value': True}),
        ):
            p = patch.object(relay.psql_signin, target, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        self.globals = MagicMock(profile='dev')

    def _uses_identity_center(self, value):
        p = patch.object(relay, '_uses_identity_center', return_value=value)
        p.start()
        self.addCleanup(p.stop)

    def test_an_expired_identity_center_sign_in(self):
        self._uses_identity_center(True)
        with self.assertRaises(AuthError) as ctx:
            relay.ensure_signed_in(MagicMock(), False, self.globals)
        self.assertEqual(ctx.exception.code, 'SIGN_IN_EXPIRED')
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)
        self.assertIn('aws sso login --profile dev', ctx.exception.hint)
        self.assertIs(ctx.exception.__cause__, self.lapsed)

    def test_a_sign_in_that_did_not_complete(self):
        self._uses_identity_center(False)
        for target, kwargs in (
            ('_offer', {'return_value': True}),
            ('LoginCommand', {}),
            ('_forget_cached_profiles', {}),
        ):
            p = patch.object(relay, target, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        with self.assertRaises(AuthError) as ctx:
            relay.ensure_signed_in(MagicMock(), False, self.globals)
        self.assertEqual(ctx.exception.code, 'SIGN_IN_INCOMPLETE')
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)
