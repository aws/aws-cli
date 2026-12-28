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
import io
import json
import os
import shlex
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    LoginRefreshTokenExpired,
    ReadTimeoutError,
)

from awscli.customizations.amplifygen3 import pg_container
from awscli.customizations.amplifygen3.api import NO_REGION_MESSAGE
from awscli.customizations.amplifygen3.backend import _db, psql_signin
from awscli.customizations.amplifygen3.backend.db import relay
from awscli.customizations.amplifygen3.backend.db.command import (
    BackendDbCommand,
)
from awscli.customizations.amplifygen3.backend.db.connect import (
    BackendDbConnectCommand,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ConfigError,
    ValidationError,
)
from awscli.testutils import skip_if_windows

# A branch ARN, the form every database leaf resolves (no branch id in it).
_ARN = (
    'arn:aws:amplifygen3:us-west-2:123456789012:app/my-app/environment/'
    'preview/branch/feature-x'
)
_RELAY = {
    'Host': 'br-0a1b2c3d.db.amplify.app',
    'Port': 5432,
    'Username': 'amplify_admin',
    'DatabaseName': 'br-0a1b2c3d',
}
_CALLER = 'arn:aws:sts::123456789012:assumed-role/Dev/alice'
# The region the sessions below have configured (their profile's).
_PROFILE_REGION = 'us-west-2'


def _with_profile_region(session, region=_PROFILE_REGION):
    """``session`` with ``region`` configured and no other config variable."""
    session.get_config_variable.side_effect = {'region': region}.get
    return session


def _globals(output=None, profile=None, region=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = None
    pg.output = output
    pg.cli_error_format = output
    pg.query = None
    pg.profile = profile
    return pg


class TestAddressing(unittest.TestCase):
    def test_conninfo_verifies_tls_and_carries_no_password(self):
        info = psql_signin.conninfo(
            'relay.example',
            'amplify_admin',
            'db',
        )
        self.assertIn("host='relay.example'", info)
        self.assertIn("port='5432'", info)
        self.assertIn("user='amplify_admin'", info)
        self.assertIn("sslmode='verify-full'", info)
        self.assertIn("sslrootcert='system'", info)
        self.assertNotIn('password', info)
        self.assertNotIn('oauth', info)

    def test_conninfo_values_are_quoted(self):
        info = psql_signin.conninfo('h', "o'brien", 'a\\b')
        self.assertIn("user='o\\'brien'", info)
        self.assertIn("dbname='a\\\\b'", info)

    def test_with_root_cert_replaces_only_sslrootcert(self):
        fields = psql_signin.connection_fields('h', 'u', 'd')
        swapped = psql_signin.with_root_cert(fields, '/ca.pem')
        self.assertEqual(dict(swapped)['sslrootcert'], '/ca.pem')
        self.assertEqual(
            {k: v for k, v in swapped if k != 'sslrootcert'},
            {k: v for k, v in fields if k != 'sslrootcert'},
        )

    def test_duckdb_attach_is_read_only_and_doubles_quotes_for_sql(self):
        attach = psql_signin.duckdb_attach_sql("user='o\\'brien'")
        self.assertEqual(
            attach,
            "ATTACH 'user=''o\\''brien''' AS app (TYPE postgres, READ_ONLY)",
        )
        self.assertNotIn('password', attach)

    def test_the_psql_powershell_command_is_unchanged(self):
        self.assertEqual(
            psql_signin.powershell_connect_command('psql', "host='h'"),
            'try { $env:PGPASSWORD = ('
            + psql_signin.token_powershell_command()
            + "); & psql 'host=''h''' } finally { "
            'Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue }',
        )


class TestChildEnv(unittest.TestCase):
    """The PyInstaller-built CLI points LD_LIBRARY_PATH at its own bundle and
    keeps the user's value in LD_LIBRARY_PATH_ORIG; psql must not load the
    bundle's libraries."""

    def _env(self, frozen, base):
        with patch.object(psql_signin.sys, 'frozen', frozen, create=True):
            return psql_signin.child_env('t', base=base)

    def test_the_token_is_the_password(self):
        self.assertEqual(self._env(False, {})['PGPASSWORD'], 't')

    def test_the_frozen_cli_hands_psql_the_users_path_not_its_bundle(self):
        env = self._env(
            True,
            {'LD_LIBRARY_PATH': '/bundle', 'LD_LIBRARY_PATH_ORIG': '/user'},
        )
        self.assertEqual(env['LD_LIBRARY_PATH'], '/user')
        self.assertNotIn('LD_LIBRARY_PATH_ORIG', env)
        env = self._env(True, {'LD_LIBRARY_PATH': '/bundle'})
        self.assertNotIn('LD_LIBRARY_PATH', env)
        env = self._env(True, {'DYLD_LIBRARY_PATH': '/bundle'})
        self.assertNotIn('DYLD_LIBRARY_PATH', env)

    def test_an_installed_cli_keeps_the_users_path(self):
        env = self._env(False, {'LD_LIBRARY_PATH': '/user'})
        self.assertEqual(env['LD_LIBRARY_PATH'], '/user')


def _signin_session(response=None, error=None):
    client = MagicMock()
    if error is not None:
        client.create_o_auth2_token_with_iam.side_effect = error
    else:
        client.create_o_auth2_token_with_iam.return_value = response or {
            'accessToken': 'ASOAexample',
            'expiresIn': 3600,
        }
    session = _with_profile_region(MagicMock())
    session.create_client.return_value = client
    return session, client


class TestServiceFile(unittest.TestCase):
    def test_pgservicefile_wins_then_the_home_file(self):
        self.assertEqual(
            psql_signin.service_file({'PGSERVICEFILE': '/x/svc.conf'}),
            '/x/svc.conf',
        )
        with patch.object(
            psql_signin.platform, 'system', return_value='Linux'
        ):
            self.assertEqual(
                psql_signin.service_file({}),
                os.path.join(os.path.expanduser('~'), '.pg_service.conf'),
            )
        with patch.object(
            psql_signin.platform, 'system', return_value='Windows'
        ):
            self.assertEqual(
                psql_signin.service_file({'APPDATA': 'C:/u/AppData'}),
                os.path.join('C:/u/AppData', 'postgresql', '.pg_service.conf'),
            )

    def test_a_new_file_gets_one_entry_and_a_bad_name_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'sub', 'svc.conf')
            replaced = psql_signin.write_service('b', [('host', 'h')], path)
            self.assertFalse(replaced)
            with open(path) as f:
                self.assertEqual(f.read(), '[b]\nhost=h\n')
            with self.assertRaises(ValidationError):
                psql_signin.write_service('a]\n[b', [('host', 'h')], path)


class TestServiceFileWrite(unittest.TestCase):
    @skip_if_windows('Windows has no POSIX file mode bits.')
    def test_a_symlinked_file_is_written_through_and_keeps_its_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.join(tmp, 'dotfiles', 'pg_service.conf')
            os.makedirs(os.path.dirname(real))
            with open(real, 'w') as f:
                f.write('[other]\nhost=x\n')
            os.chmod(real, 0o600)
            link = os.path.join(tmp, '.pg_service.conf')
            os.symlink(real, link)
            psql_signin.write_service('b', [('host', 'h')], link)
            self.assertTrue(os.path.islink(link))
            with open(real) as f:
                self.assertIn('[b]\nhost=h\n', f.read())
            self.assertEqual(os.stat(real).st_mode & 0o777, 0o600)
            self.assertEqual(
                sorted(os.listdir(os.path.dirname(real))), ['pg_service.conf']
            )

    def test_an_empty_name_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValidationError):
                psql_signin.write_service(
                    '', [('host', 'h')], os.path.join(tmp, 'svc.conf')
                )


class TestMintAccessToken(unittest.TestCase):
    def test_mints_for_the_service_principal_in_the_sessions_region(self):
        session, client = _signin_session()
        minted = psql_signin.mint_access_token(session)
        session.create_client.assert_called_once_with(
            'signin',
            region_name=_PROFILE_REGION,
            config=psql_signin.SIGNIN_CLIENT_CONFIG,
        )
        client.create_o_auth2_token_with_iam.assert_called_once_with(
            grantType='client_credentials',
            resource='amplifygen3.amazonaws.com',
        )
        self.assertEqual(minted['token'], 'ASOAexample')
        self.assertEqual(minted['expiresIn'], 3600)
        self.assertEqual(minted['resource'], 'amplifygen3.amazonaws.com')

    def test_an_explicit_resource_and_region_win(self):
        session, client = _signin_session()
        psql_signin.mint_access_token(
            session,
            resource='other.example',
            region='eu-west-1',
        )
        self.assertEqual(
            session.create_client.call_args.kwargs['region_name'],
            'eu-west-1',
        )
        self.assertEqual(
            client.create_o_auth2_token_with_iam.call_args.kwargs['resource'],
            'other.example',
        )

    def test_no_region_is_refused_rather_than_guessed(self):
        session, client = _signin_session()
        session.get_config_variable.side_effect = None
        session.get_config_variable.return_value = None
        with self.assertRaises(ValidationError) as raised:
            psql_signin.mint_access_token(session)
        self.assertEqual(str(raised.exception), NO_REGION_MESSAGE)
        session.create_client.assert_not_called()

    def test_a_denied_mint_names_the_permission_and_the_resource(self):
        error = ClientError(
            {'Error': {'Code': 'AccessDeniedException', 'Message': 'no'}},
            'CreateOAuth2TokenWithIAM',
        )
        session, _ = _signin_session(error=error)
        with self.assertRaises(AmplifyError) as raised:
            psql_signin.mint_access_token(session)
        self.assertIn('amplifygen3.amazonaws.com', str(raised.exception))
        self.assertIn('CreateOAuth2TokenWithIAM', raised.exception.hint)
        self.assertIn('aws login', raised.exception.hint)
        self.assertFalse(psql_signin.needs_sign_in(raised.exception))

    def test_an_expired_login_reads_as_a_sign_in_to_offer(self):
        session, _ = _signin_session(error=LoginRefreshTokenExpired())
        with self.assertRaises(AmplifyError) as raised:
            psql_signin.mint_access_token(session)
        self.assertTrue(psql_signin.needs_sign_in(raised.exception))


class TestTokenCommands(unittest.TestCase):
    """The commands that mint a token outside the CLI, as it mints it."""

    def test_the_region_is_named_when_given(self):
        for command in (
            psql_signin.token_shell_command,
            psql_signin.token_powershell_command,
        ):
            with self.subTest(command=command):
                words = command('dev', 'ap-southeast-2').split()
                index = words.index('--region')
                self.assertEqual(words[index + 1], 'ap-southeast-2')

    def test_without_a_region_the_aws_cli_running_it_picks_one(self):
        self.assertNotIn('--region', psql_signin.token_shell_command('dev'))
        self.assertNotIn(
            '--region', psql_signin.token_powershell_command('dev')
        )


class TestMintUnreachable(unittest.TestCase):
    """A Sign-In endpoint that does not answer fails the mint fast, with
    what to check, rather than holding the command."""

    def _unreachable(self, error):
        session, client = _signin_session(error=error)
        client.meta.endpoint_url = 'https://signin.example.test'
        with self.assertRaises(AmplifyError) as raised:
            psql_signin.mint_access_token(session)
        return raised.exception

    def test_a_connect_timeout_names_the_endpoint_and_what_to_check(self):
        error = self._unreachable(
            ConnectTimeoutError(
                endpoint_url='https://signin.example.test',
            )
        )
        self.assertEqual(error.code, 'SIGN_IN_UNREACHABLE')
        self.assertIn('https://signin.example.test', str(error))
        self.assertIn('amplifygen3.amazonaws.com', str(error))
        self.assertIn('a proxy or firewall can block it', error.hint)
        # There is no other way in to point at.
        self.assertNotIn('--direct', error.hint)

    def test_a_read_timeout_is_unreachable_too(self):
        error = self._unreachable(
            ReadTimeoutError(
                endpoint_url='https://signin.example.test',
            )
        )
        self.assertEqual(error.code, 'SIGN_IN_UNREACHABLE')

    def test_an_unreachable_endpoint_offers_no_sign_in(self):
        # Signing in again cannot make the endpoint answer.
        error = self._unreachable(
            EndpointConnectionError(
                endpoint_url='https://signin.example.test',
            )
        )
        self.assertFalse(psql_signin.needs_sign_in(error))

    def test_the_client_is_bounded_below_botocores_defaults(self):
        config = psql_signin.SIGNIN_CLIENT_CONFIG
        self.assertEqual(
            config.connect_timeout,
            psql_signin.SIGNIN_CONNECT_TIMEOUT_SECS,
        )
        self.assertEqual(
            config.read_timeout,
            psql_signin.SIGNIN_READ_TIMEOUT_SECS,
        )
        self.assertEqual(
            config.retries['max_attempts'],
            psql_signin.SIGNIN_MAX_ATTEMPTS,
        )
        # botocore waits 60 s to connect, 60 s to read, three attempts.
        self.assertLess(psql_signin.SIGNIN_CONNECT_TIMEOUT_SECS, 60)
        self.assertLess(psql_signin.SIGNIN_READ_TIMEOUT_SECS, 60)
        self.assertLess(psql_signin.SIGNIN_MAX_ATTEMPTS, 3)


class TestMintEdges(unittest.TestCase):
    def test_a_lapsed_login_while_building_the_client_offers_a_sign_in(self):
        session = MagicMock()
        session.create_client.side_effect = LoginRefreshTokenExpired()
        with self.assertRaises(AmplifyError) as raised:
            psql_signin.mint_access_token(session)
        self.assertTrue(psql_signin.needs_sign_in(raised.exception))


class TestNeedsSignIn(unittest.TestCase):
    def test_only_sign_in_failures_count(self):
        def wrapped(cause):
            try:
                raise cause
            except Exception as e:
                try:
                    raise AmplifyError('refused') from e
                except AmplifyError as outer:
                    return outer

        self.assertTrue(
            psql_signin.needs_sign_in(
                wrapped(LoginRefreshTokenExpired()),
            )
        )
        self.assertFalse(psql_signin.needs_sign_in(wrapped(ValueError())))
        self.assertFalse(psql_signin.needs_sign_in(AmplifyError('x')))


class TestConnect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(patch.stopall)
        self.api = MagicMock()
        for p in (
            patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
            patch.object(_db, 'resolve_psql', return_value='/usr/bin/psql'),
            # --print names a host psql only, never the image.
            patch.object(_db, 'named_psql', return_value='/usr/bin/psql'),
            patch.object(relay, 'AmplifyApiClient', return_value=self.api),
            patch.object(
                psql_signin,
                'mint_access_token',
                return_value={'token': 'ASOAminted'},
            ),
            patch.object(relay, 'LoginCommand'),
            patch.object(relay, 'caller_arn', return_value=_CALLER),
            # The POSIX forms; the Windows tests patch it again.
            patch.object(relay.platform, 'system', return_value='Linux'),
        ):
            p.start()
        self.session = _with_profile_region(MagicMock())
        self.api.get_branch.return_value = {
            'BranchArn': _ARN,
            'Backend': {'DatabaseConnection': dict(_RELAY)},
        }

    def _args(self, **kwargs):
        args = MagicMock()
        # The real resolve_target_arn runs: --branch-arn names the branch.
        defaults = {
            'psql': None,
            'print': False,
            'format': None,
            'remote': False,
            'deployment_id': None,
            'service': None,
            'aws_signin': True,
            'branch_arn': _ARN,
            'branch_name': None,
        }
        for k, v in {**defaults, **kwargs}.items():
            setattr(args, k, v)
        return args

    def _run(self, args, output=None, profile=None, region=None):
        out = io.StringIO()
        with patch('sys.stdout', out):
            rc = BackendDbConnectCommand(self.session)._run_main(
                args,
                _globals(output, profile, region),
            )
        return rc, out.getvalue()

    def _run_err(self, args, **kwargs):
        err = io.StringIO()
        with patch('sys.stderr', err):
            rc, out = self._run(args, **kwargs)
        return rc, out, err.getvalue()

    def test_runs_psql_through_the_relay_with_the_token_as_the_password(self):
        with patch.object(relay.subprocess, 'call', return_value=0) as call:
            rc, _ = self._run(self._args(), profile='dev')
        self.assertEqual(rc, 0)
        (argv,), kwargs = call.call_args
        self.assertEqual(argv[0], '/usr/bin/psql')
        self.assertIn("dbname='br-0a1b2c3d'", argv[1])
        self.assertIn(
            "host='br-0a1b2c3d.db.amplify.app'",
            argv[1],
        )
        self.assertIn("sslmode='verify-full'", argv[1])
        self.assertNotIn('ASOAminted', argv[1])
        self.assertEqual(kwargs['env']['PGPASSWORD'], 'ASOAminted')

    def test_the_password_never_reaches_the_clis_own_environment(self):
        # Some machines already set PGPASSWORD (the GitHub Windows runner
        # does, for its own PostgreSQL), so start without it.
        with patch.dict(os.environ):
            os.environ.pop('PGPASSWORD', None)
            with patch.object(relay.subprocess, 'call', return_value=0):
                self._run(self._args())
            self.assertNotIn('PGPASSWORD', os.environ)

    def test_bare_connect_targets_the_apps_preview_environment(self):
        with (
            patch.object(
                relay, 'resolve_target_arn', return_value=(_ARN, 'my-app')
            ) as resolve,
            patch.object(relay.subprocess, 'call', return_value=0),
        ):
            self._run(self._args(env=None, app=None, branch_arn=None))
        (_, parsed_args, environment), _ = resolve.call_args
        self.assertEqual(environment, 'preview')

    def test_the_relay_connection_comes_from_get_branch(self):
        with patch.object(relay.subprocess, 'call', return_value=0) as call:
            rc, _ = self._run(self._args(aws_signin=False))
        self.assertEqual(rc, 0)
        self.api.get_branch.assert_called_once_with(
            'my-app',
            'preview',
            'feature-x',
        )
        (argv,), _ = call.call_args
        self.assertIn(f"host='{_RELAY['Host']}'", argv[1])

    def test_the_relay_port_comes_from_the_connection(self):
        self.api.get_branch.return_value['Backend']['DatabaseConnection'][
            'Port'
        ] = 6432
        with patch.object(relay.subprocess, 'call', return_value=0) as call:
            self._run(self._args())
        (argv,), _ = call.call_args
        self.assertIn("port='6432'", argv[1])

    def test_it_says_who_signed_in(self):
        with patch.object(relay.subprocess, 'call', return_value=0):
            _, _, err = self._run_err(self._args())
        self.assertIn(
            f'Signed in with AWS Sign-In as {_CALLER}, with a token as the '
            'password',
            err,
        )

    def test_a_failed_connection_names_the_grant_to_check(self):
        with patch.object(
            relay.subprocess, 'call', return_value=relay.PSQL_CONNECTION_FAILED
        ):
            rc, _, err = self._run_err(self._args())
        self.assertEqual(rc, relay.PSQL_CONNECTION_FAILED)
        self.assertIn(
            f'{_CALLER} is allowed amplifygen3:Connect on {_ARN}', err
        )
        with patch.object(relay.subprocess, 'call', return_value=0):
            _, _, err = self._run_err(self._args())
        self.assertNotIn('amplifygen3:Connect', err)

    def test_a_branch_in_another_account_is_refused_before_psql(self):
        relay.caller_arn.return_value = (
            'arn:aws:sts::999999999999:assumed-role/Dev/alice'
        )
        with patch.object(relay.subprocess, 'call') as call:
            rc, _, err = self._run_err(self._args(), profile='other')
        self.assertNotEqual(rc, 0)
        call.assert_not_called()
        self.assertIn('account 999999999999', err)
        self.assertIn('123456789012', err)

    def test_an_unknown_caller_does_not_stop_the_connect(self):
        relay.caller_arn.return_value = None
        with patch.object(relay.subprocess, 'call', return_value=0) as call:
            rc, _, err = self._run_err(self._args())
        self.assertEqual(rc, 0)
        call.assert_called_once()
        self.assertIn('as your AWS identity', err)

    def test_service_writes_a_pg_service_entry_and_runs_nothing(self):
        path = os.path.join(self.tmp.name, 'pg_service.conf')
        with open(path, 'w') as f:
            f.write(
                '# mine\n[other]\nhost=elsewhere\n\n[my-branch]\nhost=old\n'
            )
        with (
            patch.dict(os.environ, {'PGSERVICEFILE': path}),
            patch.object(relay.subprocess, 'call') as call,
        ):
            rc, out = self._run(self._args(service='my-branch'))
        self.assertEqual(rc, 0)
        call.assert_not_called()
        with open(path) as f:
            written = f.read()
        self.assertIn('# mine\n[other]\nhost=elsewhere\n', written)
        self.assertNotIn('host=old', written)
        self.assertIn(
            '[my-branch]\nhost=br-0a1b2c3d.db.amplify.app\n', written
        )
        self.assertNotIn('ASOAminted', written + out)
        self.assertNotIn('password', written)
        self.assertIn("Updated service 'my-branch'", out)
        self.assertIn('export PGPASSWORD="$(aws signin', out)
        self.assertIn('psql service=my-branch', out)

    def test_print_and_service_mint_no_token(self):
        path = os.path.join(self.tmp.name, 'pg_service.conf')
        for args in (self._args(print=True), self._args(service='svc')):
            with (
                self.subTest(args=args),
                patch.dict(os.environ, {'PGSERVICEFILE': path}),
                patch.object(relay.subprocess, 'call'),
            ):
                psql_signin.mint_access_token.reset_mock()
                rc, _ = self._run(args)
                self.assertEqual(rc, 0)
                psql_signin.mint_access_token.assert_not_called()
                relay.LoginCommand.assert_not_called()

    def test_service_needs_no_local_psql(self):
        path = os.path.join(self.tmp.name, 'pg_service.conf')
        _db.resolve_psql.side_effect = ConfigError('no psql here')
        with patch.dict(os.environ, {'PGSERVICEFILE': path}):
            rc, _ = self._run(self._args(service='svc'))
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isfile(path))
        _db.resolve_psql.assert_not_called()

    def test_a_psql_that_cannot_run_is_a_clean_error(self):
        err = io.StringIO()
        with (
            patch('sys.stderr', err),
            patch.object(
                relay.subprocess, 'call', side_effect=PermissionError('denied')
            ),
        ):
            rc, _ = self._run(self._args())
        self.assertNotEqual(rc, 0)
        self.assertIn('Failed to run psql at /usr/bin/psql', err.getvalue())

    def test_ctrl_c_belongs_to_psql_while_it_runs(self):
        import signal as signal_mod

        seen = []

        def call(*_args, **_kwargs):
            seen.append(signal_mod.getsignal(signal_mod.SIGINT))
            return 0

        before = signal_mod.getsignal(signal_mod.SIGINT)
        with patch.object(relay.subprocess, 'call', side_effect=call):
            self._run(self._args())
        self.assertEqual(seen, [signal_mod.SIG_IGN])
        self.assertEqual(signal_mod.getsignal(signal_mod.SIGINT), before)

    def test_a_psql_killed_by_a_signal_exits_as_a_shell_reports_it(self):
        with patch.object(relay.subprocess, 'call', return_value=-15):
            rc, _ = self._run(self._args())
        self.assertEqual(rc, 143)

    def test_an_empty_service_name_counts_as_given(self):
        # '' is not "no --service": it is refused by name rather than
        # falling through to running psql.
        err = io.StringIO()
        with (
            patch('sys.stderr', err),
            patch.object(relay.subprocess, 'call') as call,
        ):
            rc, _ = self._run(self._args(aws_signin=False, service=''))
        self.assertNotEqual(rc, 0)
        call.assert_not_called()
        self.assertIn("'' is not a service name", err.getvalue())

    def test_an_empty_service_name_is_refused_not_a_connect(self):
        err = io.StringIO()
        with (
            patch('sys.stderr', err),
            patch.object(relay.subprocess, 'call') as call,
        ):
            rc, _ = self._run(self._args(service=''))
        self.assertNotEqual(rc, 0)
        call.assert_not_called()
        psql_signin.mint_access_token.assert_not_called()
        self.assertIn('is not a service name', err.getvalue())

    def test_print_needs_no_local_psql(self):
        _db.resolve_psql.side_effect = ConfigError('no psql here')
        _db.named_psql.return_value = None
        with patch.object(relay.subprocess, 'call') as call:
            rc, out = self._run(self._args(print=True))
        self.assertEqual(rc, 0)
        call.assert_not_called()
        self.assertIn(' psql ', f' {out} ')

    def test_psql_exit_code_is_the_command_exit_code(self):
        with patch.object(relay.subprocess, 'call', return_value=2):
            rc, _ = self._run(self._args())
        self.assertEqual(rc, 2)

    def test_print_names_the_mint_never_the_token(self):
        with patch.object(relay.subprocess, 'call') as call:
            rc, out = self._run(self._args(print=True), profile='dev')
        self.assertEqual(rc, 0)
        call.assert_not_called()
        self.assertNotIn('ASOAminted', out)
        self.assertTrue(
            out.startswith(
                'PGPASSWORD="$(aws signin create-oauth2-token-with-iam '
                '--grant-type client_credentials --resource '
                'amplifygen3.amazonaws.com',
            ),
            out,
        )
        self.assertIn('--profile dev', out)
        self.assertIn('/usr/bin/psql', shlex.split(out))

    def test_print_and_service_mint_in_the_region_the_command_runs_in(self):
        path = os.path.join(self.tmp.name, 'pg_service.conf')
        for region, expected in (
            (None, _PROFILE_REGION),
            ('ap-southeast-2', 'ap-southeast-2'),
        ):
            for system in ('Linux', 'Windows'):
                for args in (
                    self._args(print=True),
                    self._args(service='svc'),
                ):
                    with (
                        self.subTest(region=region, system=system, args=args),
                        patch.dict(os.environ, {'PGSERVICEFILE': path}),
                        patch.object(
                            relay.platform, 'system', return_value=system
                        ),
                        patch.object(relay.subprocess, 'call'),
                    ):
                        rc, out = self._run(args, region=region)
                        self.assertEqual(rc, 0)
                        self.assertIn(f' --region {expected} ', out)
                        self.assertEqual(out.count('--region'), 1)

    def test_print_json_is_structured(self):
        with patch.object(relay.subprocess, 'call'):
            _, out = self._run(self._args(print=True), output='json')
        data = json.loads(out)
        self.assertEqual(data['psql'], '/usr/bin/psql')
        self.assertIn("host='br-0a1b2c3d.", data['conninfo'])
        self.assertTrue(data['passwordCommand'].startswith('aws signin '))

    def test_print_on_windows_is_a_powershell_command(self):
        with (
            patch.object(relay.platform, 'system', return_value='Windows'),
            patch.object(relay.subprocess, 'call') as call,
        ):
            rc, out = self._run(self._args(print=True), profile="o'dev")
        self.assertEqual(rc, 0)
        call.assert_not_called()
        self.assertNotIn('ASOAminted', out)
        self.assertTrue(
            out.startswith(
                'try { $env:PGPASSWORD = (aws signin '
                'create-oauth2-token-with-iam --grant-type client_credentials',
            ),
            out,
        )
        self.assertIn("--profile 'o''dev'", out)
        self.assertIn("& /usr/bin/psql 'host=''br-0a1b2c3d.", out)
        self.assertIn('} finally { Remove-Item Env:PGPASSWORD', out)
        self.assertNotIn('$(', out)

    def test_print_duckdb_attaches_the_branch_and_names_the_mint(self):
        with patch.object(relay.subprocess, 'call') as call:
            rc, out = self._run(
                self._args(print=True, format='duckdb'), profile='dev'
            )
        self.assertEqual(rc, 0)
        call.assert_not_called()
        psql_signin.mint_access_token.assert_not_called()
        self.assertNotIn('ASOAminted', out)
        self.assertTrue(
            out.startswith('PGPASSWORD="$(aws signin '),
            out,
        )
        self.assertIn('--profile dev', out)
        words = shlex.split(out)
        self.assertEqual(words[-3:-1], ['duckdb', '-cmd'])
        fields = psql_signin.connection_fields(
            _RELAY['Host'], _RELAY['Username'], _RELAY['DatabaseName']
        )
        self.assertEqual(
            words[-1],
            psql_signin.duckdb_attach_sql(
                psql_signin.conninfo_of(
                    psql_signin.with_root_cert(
                        fields, psql_signin.get_cert_path(True)
                    )
                )
            ),
        )
        self.assertIn("sslmode=''verify-full''", words[-1])
        self.assertIn('READ_ONLY', words[-1])
        # DuckDB's libpq reads sslrootcert=system as a file named "system".
        self.assertNotIn("sslrootcert=''system''", words[-1])

    def test_print_duckdb_verifies_against_the_profiles_ca_bundle(self):
        self.session.get_config_variable.side_effect = {
            'ca_bundle': '/etc/corp/ca.pem',
            'region': _PROFILE_REGION,
        }.get
        _, out = self._run(
            self._args(print=True, format='duckdb'), output='json'
        )
        attach = json.loads(out)['attach']
        self.assertIn("sslrootcert=''/etc/corp/ca.pem''", attach)
        self.assertIn("sslmode=''verify-full''", attach)

    def test_print_duckdb_falls_back_to_the_bundle_the_cli_trusts(self):
        with patch.object(
            psql_signin, 'get_cert_path', return_value='/cli/cacert.pem'
        ) as cert:
            _, out = self._run(
                self._args(print=True, format='duckdb'), output='json'
            )
        cert.assert_called_once_with(True)
        self.assertIn(
            "sslrootcert=''/cli/cacert.pem''", json.loads(out)['attach']
        )

    def test_print_psql_keeps_sslrootcert_system(self):
        _, out = self._run(self._args(print=True), output='json')
        self.assertIn("sslrootcert='system'", json.loads(out)['conninfo'])

    def test_print_duckdb_mints_in_the_region_the_command_runs_in(self):
        for region, expected in (
            (None, _PROFILE_REGION),
            ('ap-southeast-2', 'ap-southeast-2'),
        ):
            for system in ('Linux', 'Windows'):
                with (
                    self.subTest(region=region, system=system),
                    patch.object(
                        relay.platform, 'system', return_value=system
                    ),
                ):
                    rc, out = self._run(
                        self._args(print=True, format='duckdb'),
                        region=region,
                    )
                    self.assertEqual(rc, 0)
                    self.assertIn(f' --region {expected} ', out)
                    self.assertEqual(out.count('--region'), 1)

    def test_print_duckdb_needs_no_local_psql(self):
        _db.resolve_psql.side_effect = ConfigError('no psql here')
        _db.named_psql.side_effect = ConfigError('no psql here')
        rc, out = self._run(self._args(print=True, format='duckdb'))
        self.assertEqual(rc, 0)
        _db.resolve_psql.assert_not_called()
        _db.named_psql.assert_not_called()
        self.assertIn(' duckdb -cmd ', out)

    def test_print_duckdb_json_is_structured(self):
        _, out = self._run(
            self._args(print=True, format='duckdb'), output='json'
        )
        data = json.loads(out)
        self.assertEqual(data['duckdb'], 'duckdb')
        self.assertTrue(data['attach'].startswith("ATTACH 'host=''br-"))
        self.assertTrue(data['passwordCommand'].startswith('aws signin '))
        self.assertNotIn('psql', data)

    def test_print_duckdb_on_windows_is_a_powershell_command(self):
        with patch.object(relay.platform, 'system', return_value='Windows'):
            rc, out = self._run(
                self._args(print=True, format='duckdb'), profile="o'dev"
            )
        self.assertEqual(rc, 0)
        self.assertNotIn('ASOAminted', out)
        self.assertTrue(out.startswith('try { $env:PGPASSWORD = (aws signin '))
        self.assertIn("--profile 'o''dev'", out)
        self.assertIn("& duckdb -cmd 'ATTACH ''host=''''br-0a1b2c3d.", out)
        self.assertIn('} finally { Remove-Item Env:PGPASSWORD', out)

    def test_print_format_psql_is_the_plain_print(self):
        _, plain = self._run(self._args(print=True), profile='dev')
        _, named = self._run(
            self._args(print=True, format='psql'), profile='dev'
        )
        self.assertEqual(named, plain)

    def test_format_without_print_is_refused(self):
        for args in (
            self._args(format='duckdb'),
            self._args(format='duckdb', service='svc'),
        ):
            err = io.StringIO()
            with (
                self.subTest(args=args),
                patch('sys.stderr', err),
                patch.object(relay.subprocess, 'call') as call,
            ):
                rc, _ = self._run(args)
                self.assertNotEqual(rc, 0)
                call.assert_not_called()
                psql_signin.mint_access_token.assert_not_called()
                self.assertIn(
                    '--format duckdb applies only to --print', err.getvalue()
                )

    def test_print_json_on_windows_names_a_powershell_mint(self):
        with (
            patch.object(relay.platform, 'system', return_value='Windows'),
            patch.object(relay.subprocess, 'call'),
        ):
            _, out = self._run(
                self._args(print=True), output='json', profile='my dev'
            )
        data = json.loads(out)
        self.assertIn("--profile 'my dev'", data['passwordCommand'])

    def _sign_in_lapsed(self, times=1):
        """mint_access_token fails ``times`` times the way an expired
        "aws login" does, then succeeds."""

        def lapsed():
            try:
                raise LoginRefreshTokenExpired()
            except LoginRefreshTokenExpired as cause:
                raise AmplifyError(
                    'AWS Sign-In refused the token request'
                ) from cause

        effects = [lapsed] * times + [lambda: {'token': 'ASOAminted'}]
        psql_signin.mint_access_token.side_effect = (
            lambda *_, **__: effects.pop(0)()
        )

    def _connect(
        self, tty=True, reply='', sso=False, remote=False, region=None
    ):
        self.session.get_scoped_config.return_value = (
            {'sso_session': 'corp'} if sso else {}
        )
        with (
            patch.object(relay.subprocess, 'call', return_value=0) as call,
            patch.object(relay.sys, 'stdin') as stdin,
            patch('builtins.input', return_value=reply),
            patch.object(relay, '_is_ci_mode', return_value=False),
        ):
            stdin.isatty.return_value = tty
            rc, _ = self._run(
                self._args(remote=remote), profile='dev', region=region
            )
        return rc, [c.args[0] for c in call.call_args_list]

    def _mint_regions(self):
        return [
            c.kwargs['region']
            for c in psql_signin.mint_access_token.call_args_list
        ]

    def _logins(self):
        """The ``remote`` flag of each in-process sign-in."""
        return [
            c.args[0].remote
            for c in relay.LoginCommand.return_value._run_main.call_args_list
        ]

    def test_a_token_is_minted_before_psql_starts(self):
        rc, calls = self._connect()
        self.assertEqual(rc, 0)
        psql_signin.mint_access_token.assert_called_once()
        self.assertEqual(calls[0][0], '/usr/bin/psql')
        self.assertEqual(self._logins(), [])

    def test_a_lapsed_sign_in_is_offered_and_done_in_process(self):
        self._sign_in_lapsed()
        self.session._credentials = 'stale'
        rc, calls = self._connect(reply='')
        self.assertEqual(rc, 0)
        self.assertEqual(self._logins(), [False])
        relay.LoginCommand.assert_called_once_with(self.session)
        self.assertIsNone(self.session._credentials)
        self.assertEqual(psql_signin.mint_access_token.call_count, 2)
        self.assertEqual([c[0] for c in calls], ['/usr/bin/psql'])

    def test_the_token_is_minted_in_the_profiles_region(self):
        rc, _ = self._connect()
        self.assertEqual(rc, 0)
        psql_signin.mint_access_token.assert_called_once_with(
            self.session, region=_PROFILE_REGION
        )

    def test_region_wins_over_the_profiles_region(self):
        rc, _ = self._connect(region='ap-southeast-2')
        self.assertEqual(rc, 0)
        self.assertEqual(self._mint_regions(), ['ap-southeast-2'])

    def test_the_mint_after_a_sign_in_keeps_the_region(self):
        self._sign_in_lapsed()
        rc, _ = self._connect(region='ap-southeast-2')
        self.assertEqual(rc, 0)
        self.assertEqual(self._mint_regions(), ['ap-southeast-2'] * 2)

    def test_no_region_fails_before_psql_and_names_how_to_set_one(self):
        self.session.get_config_variable.side_effect = None
        self.session.get_config_variable.return_value = None
        err = io.StringIO()
        with patch('sys.stderr', err):
            rc, calls = self._connect()
        self.assertNotEqual(rc, 0)
        self.assertEqual(calls, [])
        psql_signin.mint_access_token.assert_not_called()
        self.assertIn('No AWS region is configured.', err.getvalue())
        self.assertIn('Pass --region', err.getvalue())

    def test_the_login_talks_to_sign_in_not_the_amplify_api_endpoint(self):
        self._sign_in_lapsed()
        with (
            patch.object(relay.subprocess, 'call', return_value=0),
            patch.object(relay.sys, 'stdin') as stdin,
            patch('builtins.input', return_value=''),
            patch.object(relay, '_is_ci_mode', return_value=False),
        ):
            stdin.isatty.return_value = True
            pg = _globals()
            pg.endpoint_url = 'https://amplify-api.example'
            out = io.StringIO()
            with patch('sys.stdout', out):
                BackendDbConnectCommand(self.session)._run_main(
                    self._args(),
                    pg,
                )
        login_globals = (
            relay.LoginCommand.return_value._run_main.call_args.args[1]
        )
        self.assertIsNone(login_globals.endpoint_url)
        self.assertEqual(pg.endpoint_url, 'https://amplify-api.example')

    def test_remote_signs_in_with_the_copy_paste_flow(self):
        self._sign_in_lapsed()
        rc, _ = self._connect(remote=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self._logins(), [True])

    def test_an_identity_center_profile_is_told_to_run_sso_login(self):
        self._sign_in_lapsed()
        err = io.StringIO()
        with patch('sys.stderr', err):
            rc, calls = self._connect(sso=True)
        self.assertNotEqual(rc, 0)
        self.assertEqual((calls, self._logins()), ([], []))
        self.assertIn('aws sso login --profile dev', err.getvalue())

    def test_a_declined_sign_in_fails_without_psql(self):
        self._sign_in_lapsed()
        rc, calls = self._connect(reply='n')
        self.assertNotEqual(rc, 0)
        self.assertEqual((calls, self._logins()), ([], []))

    def test_no_terminal_means_no_offer(self):
        self._sign_in_lapsed()
        rc, calls = self._connect(tty=False)
        self.assertNotEqual(rc, 0)
        self.assertEqual((calls, self._logins()), ([], []))

    def test_a_sign_in_that_does_not_complete_says_so(self):
        self._sign_in_lapsed(times=2)
        err = io.StringIO()
        with patch('sys.stderr', err):
            rc, calls = self._connect()
        self.assertNotEqual(rc, 0)
        self.assertEqual(calls, [])
        self.assertEqual(self._logins(), [False])
        self.assertIn('sign-in did not complete', err.getvalue())

    def test_print_and_service_together_are_refused(self):
        err = io.StringIO()
        with (
            patch('sys.stderr', err),
            patch.object(relay.subprocess, 'call') as call,
        ):
            rc, _ = self._run(self._args(print=True, service='svc'))
        self.assertNotEqual(rc, 0)
        call.assert_not_called()
        self.assertIn(
            '--print and --service cannot be used together', err.getvalue()
        )

    def test_a_failure_a_sign_in_does_not_fix_is_not_offered_one(self):
        psql_signin.mint_access_token.side_effect = AmplifyError(
            'AccessDenied'
        )
        with patch('builtins.input') as asked:
            rc, calls = self._connect()
        self.assertNotEqual(rc, 0)
        self.assertEqual((calls, self._logins()), ([], []))
        asked.assert_not_called()

    def test_relay_is_a_db_connect_flag_not_a_top_level_command(self):
        names = {
            e['name']: e['command_class'] for e in BackendDbCommand.SUBCOMMANDS
        }
        self.assertIs(names['connect'], BackendDbConnectCommand)
        table = BackendDbConnectCommand(self.session)._build_arg_table()
        for arg in (
            'aws-signin',
            'remote',
            'service',
            'print',
            'format',
            'psql',
        ):
            self.assertIn(arg, table)

    def test_connect_has_no_direct_flag(self):
        table = BackendDbConnectCommand(self.session)._build_arg_table()
        self.assertNotIn('direct', table)

    def test_without_aws_signin_it_still_goes_through_the_relay(self):
        with patch.object(relay.subprocess, 'call', return_value=0) as call:
            rc, _ = self._run(self._args(aws_signin=False))
        self.assertEqual(rc, 0)
        psql_signin.mint_access_token.assert_called_once()
        (argv,), kwargs = call.call_args
        self.assertIn(f"host='{_RELAY['Host']}'", argv[-1])
        self.assertEqual(kwargs['env']['PGPASSWORD'], 'ASOAminted')

    def test_a_failed_relay_lookup_fails_without_psql(self):
        self.api.get_branch.side_effect = AmplifyError('AccessDenied')
        for aws_signin in (False, True):
            with (
                self.subTest(aws_signin=aws_signin),
                patch.object(relay.subprocess, 'call') as call,
            ):
                rc, _ = self._run(self._args(aws_signin=aws_signin))
                self.assertNotEqual(rc, 0)
                call.assert_not_called()

    def test_a_branch_without_a_relay_fails_with_the_next_step(self):
        self.api.get_branch.return_value = {
            'BranchArn': _ARN,
            'Backend': {'Status': 'PAUSED'},
        }
        for aws_signin in (False, True):
            with (
                self.subTest(aws_signin=aws_signin),
                patch.object(relay.subprocess, 'call') as call,
            ):
                rc, _, err = self._run_err(self._args(aws_signin=aws_signin))
                self.assertNotEqual(rc, 0)
                call.assert_not_called()
                self.assertIn('its backend is PAUSED', err)
                self.assertIn('aws amplifygen3 backend resume --app', err)

    def test_print_on_a_branch_without_a_relay_fails_too(self):
        self.api.get_branch.return_value = {
            'BranchArn': _ARN,
            'Backend': {'Status': 'READY'},
        }
        rc, out, err = self._run_err(self._args(print=True))
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, '')
        self.assertIn('no Postgres relay connection', err)
        psql_signin.mint_access_token.assert_not_called()

    def test_an_unnamed_psql_runs_in_the_local_backend_image(self):
        _db.resolve_psql.return_value = pg_container.ContainerClient(
            'docker',
            'amplify-local@sha256:abc',
            'psql',
            local_only=True,
        )
        with (
            patch.object(relay.subprocess, 'call', return_value=0) as call,
            patch.object(relay.sys.stdin, 'isatty', return_value=False),
        ):
            rc, _ = self._run(self._args())
        self.assertEqual(rc, 0)
        (argv,), kwargs = call.call_args
        self.assertEqual(argv[:4], ['docker', 'run', '--rm', '-i'])
        self.assertEqual(argv[argv.index('-e') + 1], 'PGPASSWORD')
        entry = argv.index('--entrypoint')
        self.assertEqual(
            argv[entry + 1 : entry + 3], ['psql', 'amplify-local@sha256:abc']
        )
        self.assertIn("host='br-0a1b2c3d.db.amplify.app'", argv[-1])
        self.assertTrue(all('ASOAminted' not in a for a in argv))
        self.assertEqual(kwargs['env']['PGPASSWORD'], 'ASOAminted')

    def test_print_names_a_host_psql_and_never_resolves_the_image(self):
        with (
            patch.object(relay.subprocess, 'call') as call,
            patch.object(_db, 'named_psql', return_value='/opt/pg/bin/psql'),
        ):
            rc, out = self._run(self._args(print=True))
        self.assertEqual(rc, 0)
        call.assert_not_called()
        _db.resolve_psql.assert_not_called()
        self.assertIn('/opt/pg/bin/psql', out)
