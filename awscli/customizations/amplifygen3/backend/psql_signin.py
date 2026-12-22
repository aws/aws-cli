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
"""psql sign-in to a branch through the Postgres relay.

The relay asks for a password and takes an AWS Sign-In access token minted
with the caller's AWS credentials (``CreateOAuth2TokenWithIAM``). This module
holds what ``connect`` needs:

* the libpq connection string and the child environment;
* minting a token, and telling a lapsed sign-in from other failures;
* the commands that mint a token outside the CLI.
"""

import datetime
import os
import platform
import re
import shlex
import stat
import sys

from botocore.config import Config
from botocore.httpsession import get_cert_path
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionError as BotoConnectionError,
    LoginError,
    NoCredentialsError,
    ReadTimeoutError,
    SSOError,
    TokenRetrievalError,
)

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.api import configured_region
from awscli.customizations.amplifygen3.constants import SERVICE_PRINCIPAL
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ConfigError,
    ValidationError,
)

__all__ = [
    'account_mismatch',
    'check_service_name',
    'child_env',
    'conninfo',
    'conninfo_of',
    'connection_fields',
    'connect_failure_hint',
    'duckdb_attach_sql',
    'duckdb_root_cert',
    'with_root_cert',
    'mint_access_token',
    'needs_sign_in',
    'powershell_connect_command',
    'powershell_duckdb_command',
    'service_file',
    'signed_in_line',
    'token_powershell_command',
    'token_shell_command',
    'write_service',
]

# The relay's Postgres port.
RELAY_PORT = 5432

# How long the token mint may wait on AWS Sign-In, and how often it tries.
# botocore's defaults (60 s to connect, 60 s to read, three attempts) let a
# network that silently drops the request (a proxy, a firewall, a VPC with no
# route to the endpoint) hold a db command for minutes with no output.
SIGNIN_CONNECT_TIMEOUT_SECS = 10
SIGNIN_READ_TIMEOUT_SECS = 20
SIGNIN_MAX_ATTEMPTS = 2
SIGNIN_CLIENT_CONFIG = Config(
    connect_timeout=SIGNIN_CONNECT_TIMEOUT_SECS,
    read_timeout=SIGNIN_READ_TIMEOUT_SECS,
    retries={'max_attempts': SIGNIN_MAX_ATTEMPTS, 'mode': 'standard'},
)


def _quote(value):
    """A libpq conninfo value, single-quoted with ``\\`` and ``'`` escaped."""
    escaped = str(value).replace('\\', '\\\\').replace("'", "\\'")
    return f"'{escaped}'"


def connection_fields(host, username, database, port=RELAY_PORT):
    """The libpq connection settings, as ``(key, value)`` pairs, for a branch
    through the relay at ``host``. The password, a Sign-In token, comes from
    PGPASSWORD."""
    return [
        ('host', host),
        ('port', port),
        ('dbname', database),
        ('user', username),
        ('sslmode', 'verify-full'),
        ('sslrootcert', 'system'),
    ]


def conninfo_of(fields):
    """:func:`connection_fields`' pairs as a libpq connection string."""
    return ' '.join(f'{key}={_quote(value)}' for key, value in fields)


def conninfo(host, username, database, port=RELAY_PORT):
    """:func:`connection_fields` as a libpq connection string."""
    return conninfo_of(connection_fields(host, username, database, port))


def service_file(env=None):
    """The connection service file libpq reads: ``$PGSERVICEFILE``, else
    ``~/.pg_service.conf`` (``%APPDATA%\\postgresql\\.pg_service.conf`` on
    Windows)."""
    env = os.environ if env is None else env
    if env.get('PGSERVICEFILE'):
        return env['PGSERVICEFILE']
    if platform.system() == 'Windows' and env.get('APPDATA'):
        return os.path.join(env['APPDATA'], 'postgresql', '.pg_service.conf')
    return os.path.join(os.path.expanduser('~'), '.pg_service.conf')


def check_service_name(name):
    """Raise :class:`ValidationError` unless ``name`` can name a service file
    entry. It needs only the name, so ``connect --service`` checks it before
    any call."""
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', name or ''):
        raise ValidationError(
            f'{name!r} is not a service name.',
            hint='Use letters, digits, ".", "_" and "-".',
        )


def write_service(name, fields, path):
    """Write the ``[name]`` entry of the service file at ``path`` with
    ``fields``, replacing an entry of that name and keeping every other line.
    Returns whether an entry was replaced."""
    check_service_name(name)
    lines = []
    fs = _localfs.localfs()
    if fs.is_file(path):
        lines = _localfs.read_text(fs, path, encoding='utf-8').splitlines()
    kept, replaced, skipping = [], False, False
    for line in lines:
        header = re.fullmatch(r'\s*\[([^\]]*)\]\s*', line)
        if header:
            skipping = header.group(1).strip() == name
            replaced = replaced or skipping
        if not skipping:
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    if kept:
        kept.append('')
    # A value runs to the end of its line, so nothing here is quoted.
    kept += [f'[{name}]', *(f'{key}={value}' for key, value in fields)]
    # Write through a symlink (a dotfiles repo) and keep the file's mode.
    # Not LocalFS.open_write(atomic=True), which would also fsync and, on
    # Windows, fall back to an in-place copy when the rename is refused.
    target = _localfs.write_target(fs, path)
    fs.makedirs(os.path.dirname(target))
    partial = target + '.partial'
    try:
        _localfs.write_text(
            fs,
            partial,
            '\n'.join(kept) + '\n',
            encoding='utf-8',
            atomic=False,
        )
        if fs.is_file(target):
            # shutil.copymode(target, partial)
            fs.chmod(partial, stat.S_IMODE(fs.stat(target).st_mode))
        _localfs.replace(fs, partial, target)
    finally:
        if fs.exists(partial):
            fs.remove(partial)
    return replaced


def signed_in_line(caller_arn):
    """The line ``connect`` writes before psql starts, naming who signed in."""
    who = caller_arn or 'your AWS identity'
    return (
        f'Signed in with AWS Sign-In as {who}, with a token as the password.'
    )


def _account_of(arn):
    """The account field of ``arn``, or '' when it has none."""
    fields = (arn or '').split(':')
    return fields[4] if len(fields) > 4 else ''


def account_mismatch(caller_arn, branch_arn):
    """The sentence saying ``caller_arn`` is signed in to another account
    than ``branch_arn``'s, or None when the accounts match or either ARN
    does not say. The relay refuses that like every other IAM failure."""
    caller_account = _account_of(caller_arn)
    branch_account = _account_of(branch_arn)
    if not caller_account or not branch_account:
        return None
    if caller_account == branch_account:
        return None
    return (
        f'You are signed in to account {caller_account}, but '
        f'{branch_arn} is in account {branch_account}.'
    )


def connect_failure_hint(caller_arn, branch_arn):
    """What to check when psql could not connect: the relay refuses every IAM
    failure the same way, so name the grant it checks."""
    who = caller_arn or 'your AWS identity'
    return (
        'If the relay refused the sign-in, check that '
        f'{who} is allowed amplifygen3:Connect on {branch_arn}.'
    )


GRANT_TYPE = 'client_credentials'


def _token_words(profile=None, region=None):
    words = [
        'aws',
        'signin',
        'create-oauth2-token-with-iam',
        '--grant-type',
        GRANT_TYPE,
        '--resource',
        SERVICE_PRINCIPAL,
    ]
    if region:
        words += ['--region', region]
    if profile:
        words += ['--profile', profile]
    words += ['--query', 'accessToken', '--output', 'text']
    return words


def token_shell_command(profile=None, region=None):
    """A POSIX shell command that prints a Sign-In token the relay takes as
    the password, as :func:`mint_access_token` mints it: in ``region`` when
    given, else in the region the shell's AWS CLI resolves."""
    return ' '.join(shlex.quote(w) for w in _token_words(profile, region))


def _powershell_quote(word):
    if re.fullmatch(r'[\w@%+=:,./-]+', word):
        return word
    return "'" + word.replace("'", "''") + "'"


def token_powershell_command(profile=None, region=None):
    """:func:`token_shell_command` for PowerShell."""
    return ' '.join(
        _powershell_quote(w) for w in _token_words(profile, region)
    )


def _powershell_with_token(words, profile=None, region=None):
    """A PowerShell command that runs ``words`` with a freshly minted token
    as PGPASSWORD, and clears it from the session afterwards (``$env:`` sets
    it for the whole PowerShell process)."""
    return (
        'try { $env:PGPASSWORD = '
        f'({token_powershell_command(profile, region)}); '
        f'& {" ".join(_powershell_quote(w) for w in words)} '
        '} finally { '
        'Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue }'
    )


def powershell_connect_command(psql, conninfo, profile=None, region=None):
    """A PowerShell command that runs ``psql`` against ``conninfo`` with a
    freshly minted token as PGPASSWORD."""
    return _powershell_with_token((psql, conninfo), profile, region)


# The schema name a DuckDB ATTACH gives the branch.
DUCKDB_ALIAS = 'app'


def duckdb_root_cert(session):
    """The CA file DuckDB verifies the relay's certificate against: the
    profile's ``ca_bundle`` (or AWS_CA_BUNDLE) when set, else the bundle the
    CLI's own AWS calls trust.

    DuckDB's postgres extension ships a libpq older than 16, which reads
    ``sslrootcert=system`` as a file named "system" and fails, so the DuckDB
    conninfo names a file instead."""
    configured = session.get_config_variable('ca_bundle')
    # Checked hand-off: DuckDB (libpq) opens the file.
    fs = _localfs.localfs(session)
    if isinstance(configured, str) and configured:
        return fs.for_native(configured, consumer='DuckDB')
    cert = get_cert_path(True)
    return cert and fs.for_native(cert, consumer='DuckDB')


def with_root_cert(fields, root_cert):
    """:func:`connection_fields`' pairs with ``sslrootcert`` set to
    ``root_cert``."""
    return [
        (key, root_cert if key == 'sslrootcert' else value)
        for key, value in fields
    ]


def duckdb_attach_sql(conninfo, alias=DUCKDB_ALIAS):
    """A DuckDB statement that attaches the branch at ``conninfo`` through
    DuckDB's postgres extension. The extension connects with libpq, so the
    password, a Sign-In token, comes from PGPASSWORD as it does for psql.

    ``READ_ONLY`` is DuckDB's own check: the login is the relay's user for the
    branch, which may write, so the database does not enforce it.

    ``conninfo`` is a SQL string literal here, so its ``'`` are doubled;
    DuckDB keeps ``\\`` as is, and libpq then reads the value it quoted."""
    literal = conninfo.replace("'", "''")
    return f"ATTACH '{literal}' AS {alias} (TYPE postgres, READ_ONLY)"


def powershell_duckdb_command(duckdb, attach, profile=None, region=None):
    """A PowerShell command that runs ``duckdb`` with ``attach`` as its first
    statement and a freshly minted token as PGPASSWORD."""
    return _powershell_with_token((duckdb, '-cmd', attach), profile, region)


# Credential failures a fresh sign-in fixes: no credentials at all, or an
# expired "aws login" or IAM Identity Center session.
SIGN_IN_ERRORS = (
    NoCredentialsError,
    TokenRetrievalError,
    SSOError,
    LoginError,
)


def needs_sign_in(error):
    """Whether ``error`` (from :func:`mint_access_token`) is one a sign-in
    fixes."""
    return isinstance(error.__cause__, SIGN_IN_ERRORS)


def _token_failed(resource, error):
    return AmplifyError(
        f'AWS Sign-In refused the token request for {resource}: {error}',
        hint=(
            'Check that your AWS credentials are valid ("aws sts '
            'get-caller-identity"), or sign in with "aws login" '
            '("aws login --remote" without a local browser).'
        ),
        code='OAUTH_TOKEN_FAILED',
    )


def _sign_in_unreachable(resource, endpoint, error):
    return AmplifyError(
        f'Could not reach AWS Sign-In at {endpoint} to mint the token for '
        f'{resource}: {error}',
        hint=(
            'The Postgres relay takes an AWS Sign-In token as the password, '
            'so database commands need that endpoint. Check that this '
            'network reaches it (a proxy or firewall can block it), then '
            'retry.'
        ),
        code='SIGN_IN_UNREACHABLE',
    )


def mint_access_token(session, resource=None, region=None):
    """Mint a Sign-In access token for ``resource`` (default: the service
    principal), the password the relay takes.

    Minted in ``region``: callers pass the region the command runs in
    (:func:`configured_region` of their ``parsed_globals``, so ``--region``
    counts), and without one it is the session's. Sign-In mints the token in
    every region and the relay takes it from any, while an account an SCP
    limits to one region can call Sign-In only there.

    Returns ``{'token', 'expiresIn', 'expiresAt', 'resource'}``.
    """
    resource = resource or SERVICE_PRINCIPAL
    region = region or configured_region(session)
    client = None
    try:
        # create_client resolves credentials, so a lapsed sign-in can fail here.
        client = session.create_client(
            'signin',
            region_name=region,
            config=SIGNIN_CLIENT_CONFIG,
        )
        response = client.create_o_auth2_token_with_iam(
            grantType=GRANT_TYPE,
            resource=resource,
        )
    except (BotoConnectionError, ReadTimeoutError) as e:
        # A connect or read timeout, a refused connection, a failed name
        # lookup: nothing answered, which a sign-in does not fix.
        endpoint = (
            client.meta.endpoint_url if client is not None else 'AWS Sign-In'
        )
        raise _sign_in_unreachable(resource, endpoint, e) from e
    except ClientError as e:
        if 'AccessDenied' in e.response.get('Error', {}).get('Code', ''):
            raise AmplifyError(
                f'AWS Sign-In refused the token request for {resource}: {e}',
                hint=(
                    'Either your AWS identity is not allowed to call AWS '
                    'Sign-In\'s CreateOAuth2TokenWithIAM (ask your account '
                    'administrator, or use a --profile that is), or its '
                    'credentials are stale: sign in again with "aws login" '
                    '("aws login --remote" without a local browser).'
                ),
                code='OAUTH_TOKEN_DENIED',
            ) from e
        raise _token_failed(resource, e) from e
    except BotoCoreError as e:
        raise _token_failed(resource, e) from e
    expires_in = int(response.get('expiresIn', 0))
    expires_at = datetime.datetime.now(datetime.timezone.utc) + (
        datetime.timedelta(seconds=expires_in)
    )
    return {
        'token': response['accessToken'],
        'expiresIn': expires_in,
        'expiresAt': expires_at.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'resource': resource,
    }


# The library path variables PyInstaller points at its bundle in a frozen CLI,
# keeping the user's own value in <name>_ORIG.
_LIBRARY_PATH_VARS = ('LD_LIBRARY_PATH', 'DYLD_LIBRARY_PATH')


def _without_bundle_paths(env):
    """``env`` with each library path variable the user's own: a frozen CLI's
    values point at its bundle, whose libssl and libz psql must not load."""
    for variable in _LIBRARY_PATH_VARS:
        if f'{variable}_ORIG' in env:
            original = env.pop(f'{variable}_ORIG')
        elif getattr(sys, 'frozen', False):
            original = None
        else:
            continue
        if original:
            env[variable] = original
        else:
            env.pop(variable, None)
    return env


def child_env(password, base=None):
    """The environment psql runs in: ``password`` as PGPASSWORD, without the
    CLI's bundle on its library path."""
    env = _without_bundle_paths(dict(os.environ if base is None else base))
    env['PGPASSWORD'] = password
    return env
