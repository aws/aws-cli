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
"""``aws amplifygen3 db connect`` through the relay -- psql into a branch, signed in with AWS.

Glues the pieces of psql sign-in together
(:mod:`amplifygen3.backend.psql_signin`): resolves the branch and its relay
connection (``GetBranch`` ``Backend.DatabaseConnection``), and runs the host's psql against the branch through the Postgres relay,
with an AWS Sign-In token minted here as PGPASSWORD. The token opens new
connections until it expires. ``--service`` saves the same connection as a
pg_service.conf entry instead.

The relay checks ``amplifygen3:Connect`` on the branch before it passes the
session through to the database.

``connect`` finds the branch, its relay connection and psql before it mints
the token, so a sign-in that is already missing or expired fails on the first
API call, with botocore's credential error. One that lapses after
that, during a long image pull say, shows at the mint, where ``connect``
offers an AWS Sign-In login (what "aws login" does, in this process;
``--remote`` for the copy-paste flow).
"""

import argparse
import copy
import platform
import shlex
import signal
import subprocess
import sys

from botocore.exceptions import BotoCoreError, ClientError, ProfileNotFound

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import (
    AmplifyApiClient,
    configured_region,
)
from awscli.customizations.amplifygen3.app.utils import _is_ci_mode
from awscli.customizations.amplifygen3.backend import _db, psql_signin
from awscli.customizations.amplifygen3.backend.db._leaf import (
    AmplifyOutput,
    aws_signin_argument,
)
from awscli.customizations.amplifygen3.backend.utils import resolve_target_arn
from awscli.customizations.amplifygen3.backend_core.db_commands_core import (
    PSQL_CONNECTION_FAILED,
    psql_session_exit,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AuthError,
    ConfigError,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.var.utils import resolve_target_env
from awscli.customizations.login.login import LoginCommand

__all__ = [
    'PRINT_FORMATS',
    'RelayConnectMixin',
    'add_relay_args',
    'caller_arn',
    'ensure_signed_in',
]

# The clients --print --format can print a command for; the first is the
# default.
PRINT_FORMATS = ('psql', 'duckdb')


def caller_arn(session, parsed_globals=None):
    """The caller's ARN, or None when STS cannot say (it only labels output
    and checks the account, so it never stops a connect)."""
    try:
        sts = session.create_client(
            'sts',
            region_name=getattr(parsed_globals, 'region', None),
        )
        return sts.get_caller_identity().get('Arn')
    except (BotoCoreError, ClientError):
        return None


def _check_account(caller, branch_arn, profile):
    """Refuse a branch in another account than the caller's: the relay would
    refuse it with the same message as every other IAM failure."""
    mismatch = psql_signin.account_mismatch(caller, branch_arn)
    if mismatch:
        branch_account = branch_arn.split(':')[4]
        raise ConfigError(
            mismatch,
            hint='Use a --profile for account '
            + branch_account
            + (f' (not {profile!r})' if profile else '')
            + '.',
        )


def _offer(prompt):
    """Ask a yes-by-default question on the terminal; never in CI or without one."""
    if _is_ci_mode() or not sys.stdin.isatty():
        return False
    sys.stderr.write(f'{prompt} [Y/n]: ')
    sys.stderr.flush()
    try:
        reply = input()
    except EOFError:
        return False
    return reply.strip().lower() in ('', 'y', 'yes')


def _uses_identity_center(session):
    """Whether the session's profile signs in through IAM Identity Center,
    which "aws sso login" renews rather than AWS Sign-In."""
    try:
        config = session.get_scoped_config()
    except ProfileNotFound:
        return False
    return 'sso_session' in config or 'sso_start_url' in config


def _forget_cached_profiles(session):
    """Drop the session's cached config and credentials, so it reads the
    login_session a sign-in just wrote to the config file."""
    # botocore has no public reload; LoginCommand edits _profile_map the same way.
    session._config = None
    session._profile_map = None
    session._credentials = None


def add_relay_args(arg_table):
    """Add ``--aws-signin`` and the relay flow's own arguments to
    ``arg_table``."""
    arg_table['aws-signin'] = aws_signin_argument()
    arg_table['remote'] = CustomArgument(
        name='remote',
        action='store_true',
        required=False,
        help_text=(
            'If a sign-in is needed, show the sign-in URL and read the '
            'authorization code you paste from it, instead of opening a '
            'local browser (as "aws login --remote"). For hosts reached '
            'over SSH.'
        ),
    )
    arg_table['service'] = CustomArgument(
        name='service',
        required=False,
        help_text=(
            'Write this connection as a pg_service.conf entry with this name '
            '(in $PGSERVICEFILE, else ~/.pg_service.conf) instead of running '
            'psql, so any libpq tool connects with service=NAME.'
        ),
    )
    arg_table['print'] = CustomArgument(
        name='print',
        action='store_true',
        required=False,
        help_text=(
            'Print the psql command, with the command that mints its '
            'password, instead of running it.'
        ),
    )
    arg_table['format'] = CustomArgument(
        name='format',
        required=False,
        choices=list(PRINT_FORMATS),
        help_text=(
            'With --print, the client the printed command runs: psql (the '
            'default), or duckdb, which attaches the branch as catalog "app" '
            'through DuckDB\'s postgres extension. The attach is READ_ONLY, '
            'which DuckDB enforces on its side: the login is the same '
            'owner-level user as psql\'s, so the database does not. Its '
            'libpq predates sslrootcert=system, so the attach verifies the '
            'server against a CA file: the profile\'s ca_bundle when set, '
            'else the bundle the CLI trusts. DuckDB '
            'opens new connections as it needs them, and each one needs a '
            'token that has not expired, so run the command again after an '
            'hour.'
        ),
    )
    return arg_table


def ensure_signed_in(session, remote, parsed_globals):
    """Mint one Sign-In token, so a lapsed sign-in or a missing grant
    fails here rather than inside psql, and return it
    (:func:`psql_signin.mint_access_token`). A lapsed AWS sign-in is offered
    an AWS Sign-In login first (never in CI or without a terminal).

    The token is minted in the region the command runs in: ``--region``,
    else the session's (:func:`configured_region`)."""
    region = configured_region(session, parsed_globals)
    try:
        return psql_signin.mint_access_token(session, region=region)
    except AmplifyError as e:
        if not psql_signin.needs_sign_in(e):
            raise
        if _uses_identity_center(session):
            profile = parsed_globals.profile
            raise AuthError(
                'Your IAM Identity Center sign-in has expired.',
                hint='Run "aws sso login'
                + (f' --profile {profile}' if profile else '')
                + '" and try again.',
                code='SIGN_IN_EXPIRED',
            ) from e
        how = (
            'a code you paste from another device'
            if remote
            else 'your browser'
        )
        if not _offer(
            'Your AWS sign-in is missing or has expired. Sign in with '
            f'AWS now, using {how}?'
        ):
            raise
    # --endpoint-url here is the Amplify API's; the login talks to Sign-In,
    # at its standard endpoint, as the token mint does.
    login_globals = copy.copy(parsed_globals)
    login_globals.endpoint_url = None
    LoginCommand(session)._run_main(
        argparse.Namespace(remote=remote, redirect_port=None),
        login_globals,
    )
    _forget_cached_profiles(session)
    try:
        return psql_signin.mint_access_token(session, region=region)
    except AmplifyError as e:
        # LoginCommand returns without signing in when the user keeps the
        # profile's existing login_session.
        if not psql_signin.needs_sign_in(e):
            raise
        raise AuthError(
            'The AWS sign-in did not complete, so no token could be minted.',
            hint='Run "aws login" (and accept updating the profile), then '
            'try again.',
            code='SIGN_IN_INCOMPLETE',
        ) from e


class RelayConnectMixin:
    """The relay flow of a command that has ``_session`` and
    ``_display_structured`` (an :class:`AmplifyBaseCommand`)."""

    def _relay_connect(self, parsed_args, parsed_globals):
        """Connect through the relay; end with psql's exit code.

        A branch without a relay connection fails with
        :func:`amplifygen3.backend._db.relay_target`'s error, which names
        the next step.
        """
        writes_service = parsed_args.service is not None
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
        )
        arn, _ = resolve_target_arn(
            api,
            parsed_args,
            resolve_target_env(parsed_args),
        )
        # STS only after the target, whose own checks (the app name,
        # --deployment-id, the ARN's shape) need no call. The shape comes
        # before the account check, so an ARN that is not a branch's is
        # refused as such, as the other db commands refuse it, rather than
        # compared with the caller's account.
        _db.branch_arn_parts(arn)
        caller = caller_arn(self._session, parsed_globals)
        _check_account(caller, arn, parsed_globals.profile)
        login = _db.relay_target(api, arn)
        fields = psql_signin.connection_fields(
            login['endpoint'],
            login['username'],
            login['database'],
            port=login['port'],
        )
        # --print and --service only show or save the connection: they need no
        # local psql and mint no token.
        if writes_service:
            return self._write_service(
                parsed_args.service,
                fields,
                parsed_globals,
            )
        if parsed_args.print and parsed_args.format == 'duckdb':
            root_cert = psql_signin.duckdb_root_cert(self._session)
            return self._print_duckdb(
                psql_signin.conninfo_of(
                    psql_signin.with_root_cert(fields, root_cert)
                ),
                parsed_globals,
            )
        conninfo = psql_signin.conninfo_of(fields)
        if parsed_args.print:
            # The printed command runs elsewhere, so it names a host psql (the
            # flag or AWS_AMPLIFY_PSQL_BIN) or plain psql, and never the image.
            try:
                psql = _db.named_psql(parsed_args.psql) or 'psql'
            except ConfigError:
                psql = parsed_args.psql or 'psql'
            return self._print(psql, conninfo, parsed_globals)
        # As for every other db command: psql in the local backend image,
        # unless a host psql is named. It comes after the target, the account
        # and the relay connection, so neither an image pull nor Docker being
        # down hides a branch that does not exist or cannot be reached, and
        # before the token, so the pull ends before the token's lifetime
        # starts. A sign-in already lapsed has failed on the first API call
        # above; one that lapsed since then is offered a login here.
        psql = _db.resolve_psql(
            parsed_args.psql,
            session=self._session,
            out=AmplifyOutput(
                parsed_globals,
                lambda d: self._display_structured(d, parsed_globals),
            ),
        )
        minted = self._ensure_signed_in(parsed_args.remote, parsed_globals)
        env = psql_signin.child_env(minted['token'])
        sys.stderr.write(psql_signin.signed_in_line(caller) + '\n')
        # Ctrl-C belongs to psql (it cancels the running query); ignored here,
        # it would otherwise raise KeyboardInterrupt and kill psql.
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            # The Sign-In token reaches a container by name (PGPASSWORD) only.
            code = subprocess.call(
                [
                    *_db.client_argv(
                        psql, env_names=('PGPASSWORD',), tty=sys.stdin.isatty()
                    ),
                    conninfo,
                ],
                env=env,
            )
        except OSError as e:
            raise AmplifyError(
                f'Failed to run {_db.client_label(psql, "psql")}: {e}',
            ) from e
        finally:
            signal.signal(signal.SIGINT, previous)
        if code < 0:
            # psql was killed by a signal: report it the way a shell does.
            code = 128 - code
        if code == PSQL_CONNECTION_FAILED:
            sys.stderr.write(
                psql_signin.connect_failure_hint(caller, arn) + '\n',
            )
        return psql_session_exit(code)

    def _write_service(self, name, fields, parsed_globals):
        """Write ``fields`` as service ``name`` and say how to use it."""
        path = psql_signin.service_file()
        replaced = psql_signin.write_service(name, fields, path)
        profile = parsed_globals.profile
        # The region this command mints in, so the saved command does too.
        region = configured_region(self._session, parsed_globals)
        if platform.system() == 'Windows':
            mint = psql_signin.token_powershell_command(profile, region)
            first = f'$env:PGPASSWORD = ({mint})'
        else:
            mint = psql_signin.token_shell_command(profile, region)
            first = f'export PGPASSWORD="$({mint})"'
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'service': name,
                    'serviceFile': path,
                    'replaced': replaced,
                    'setup': first,
                },
                parsed_globals,
            )
            return 0
        verb = 'Updated' if replaced else 'Wrote'
        print(f'{verb} service {name!r} in {path}.')
        print('Then, in each shell:')
        print(f'  {first}')
        print(f'  psql service={name}')
        return 0

    def _ensure_signed_in(self, remote, parsed_globals):
        return ensure_signed_in(self._session, remote, parsed_globals)

    def _print(self, psql, conninfo, parsed_globals):
        """Show the command, with the command that mints the password. Never
        a token."""
        windows = platform.system() == 'Windows'
        profile = parsed_globals.profile
        # The region this command mints in, so the printed command does too.
        region = configured_region(self._session, parsed_globals)
        mint = (
            psql_signin.token_powershell_command
            if windows
            else psql_signin.token_shell_command
        )(profile, region)
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'psql': psql,
                    'conninfo': conninfo,
                    'passwordCommand': mint,
                },
                parsed_globals,
            )
            return 0
        if windows:
            print(
                psql_signin.powershell_connect_command(
                    psql,
                    conninfo,
                    profile,
                    region,
                )
            )
            return 0
        print(
            f'PGPASSWORD="$({mint})" '
            f'{shlex.quote(psql)} {shlex.quote(conninfo)}'
        )
        return 0

    def _print_duckdb(self, conninfo, parsed_globals):
        """Show a duckdb command that attaches the branch (READ_ONLY in DuckDB), with
        the command that mints the password. Never a token."""
        attach = psql_signin.duckdb_attach_sql(conninfo)
        windows = platform.system() == 'Windows'
        profile = parsed_globals.profile
        # The region this command mints in, so the printed command does too.
        region = configured_region(self._session, parsed_globals)
        mint = (
            psql_signin.token_powershell_command
            if windows
            else psql_signin.token_shell_command
        )(profile, region)
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'duckdb': 'duckdb',
                    'attach': attach,
                    'passwordCommand': mint,
                },
                parsed_globals,
            )
            return 0
        if windows:
            print(
                psql_signin.powershell_duckdb_command(
                    'duckdb',
                    attach,
                    profile,
                    region,
                )
            )
            return 0
        print(f'PGPASSWORD="$({mint})" duckdb -cmd {shlex.quote(attach)}')
        return 0
