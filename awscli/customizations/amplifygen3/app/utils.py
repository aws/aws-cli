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
"""Shared utilities for AmplifyGen3 app commands.

Functions in this module are used across the app subcommands
(create, edit, delete) as well as by other amplifygen3 command groups
(deploy, env, var, integration, logs).

:func:`resolve_app_name` is the resolution chain;
:func:`app_arg_table_entry` is the CLI binding that feeds it. They
live together so the flag and the chain it overrides cannot drift
apart.
"""

import datetime
import email.utils
import json
import os
import re

from botocore.exceptions import ClientError

# ``botocore``, not ``awscli.botocore``: the alias finder loads the vendored
# package under both names as separate modules, and clients raise the
# ``botocore`` classes, so only these match in an ``except``.
import botocore.exceptions as botocore_exceptions
from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.api import resolve_sts_region
from awscli.customizations.amplifygen3.config import (
    AmplifyConfigWriter,
    json_type_name,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AuthError,
    ValidationError,
)
from awscli.customizations.amplifygen3.git import (
    production_branch_from_patterns,
)
from awscli.customizations.amplifygen3.multi_env import _ShortAliasArgument
from awscli.customizations.amplifygen3.clients import create_aux_client

# The deployment service validates amplify.jsonc's ``name`` against
# the amplify.jsonc schema's ``name`` pattern, and CreateApp's AppName shape
# caps the length at 40. CreateApp itself accepts any 1-40 characters, so
# without this check an app such as "MyApp" is created and then every
# deploy of it fails with CONFIG_RETRIEVAL_FAILED ("/name violates
# pattern"). botocore enforces neither ``pattern`` nor ``max``, so the
# check has to live here. Keep the pattern in sync with that schema.
APP_NAME_PATTERN = re.compile(r'^[a-z0-9][a-z0-9._-]*$')
APP_NAME_MAX_LENGTH = 40


def suggest_app_name(name):
    """A valid app name close to ``name``, or ``None`` if none is left.

    Lowercases, turns each run of other characters into ``-``, drops a
    leading run of ``.``, ``_`` and ``-``, and trims to the maximum length.
    """
    candidate = re.sub(r'[^a-z0-9._-]+', '-', name.lower())
    candidate = candidate.lstrip('._-')[:APP_NAME_MAX_LENGTH].rstrip('-')
    return candidate if APP_NAME_PATTERN.match(candidate) else None


def app_name_error(name):
    """Why ``name`` can't name a new app, or ``None`` when it can."""
    if not name:
        return 'App name must not be empty.'
    if len(name) > APP_NAME_MAX_LENGTH:
        return (
            f'App name "{name}" is {len(name)} characters; the maximum is '
            f'{APP_NAME_MAX_LENGTH}.'
        )
    if not APP_NAME_PATTERN.match(name):
        return (
            f'App name "{name}" is invalid: use lowercase letters, digits, '
            '".", "_" or "-", starting with a letter or digit.'
        )
    return None


def validate_new_app_name(name, *, flag='--name'):
    """Raise ``ValidationError`` (RC 252) unless ``name`` can name a new app.

    Only for paths that create an app: existing apps keep whatever name the
    service accepted, so commands that select one must not call this.
    ``flag`` is the option that sets the name on the calling command, named
    in the hint alongside amplify.jsonc's ``name``.
    """
    error = app_name_error(name)
    if error is None:
        return
    suggestion = suggest_app_name(name or '')
    where = f'pass it with {flag} or set "name" in amplify.jsonc'
    hint = (
        f'Try "{suggestion}" ({where}).'
        if suggestion
        else f'Choose a valid name ({where}).'
    )
    raise ValidationError(error, hint=hint)


#: Where :func:`resolve_app_name_and_source` found the app name, one value
#: per source in its priority order.
APP_NAME_FROM_ARG = 'argument'
APP_NAME_FROM_CONFIG = 'config'
APP_NAME_FROM_PACKAGE_JSON = 'package.json'
APP_NAME_FROM_DIRECTORY = 'directory'


def resolve_app_name(
    name_arg=None, config_path='amplify.jsonc', project_dir=None
):
    """Resolve the app name; see :func:`resolve_app_name_and_source`."""
    return resolve_app_name_and_source(
        name_arg,
        config_path,
        project_dir=project_dir,
    )[0]


def resolve_app_name_and_source(
    name_arg=None, config_path='amplify.jsonc', project_dir=None
):
    """Resolve the app name from four sources in priority order.

    Returns ``(name, source)``, where ``source`` is one of the
    ``APP_NAME_FROM_*`` values naming the source the name came from.

    1. name_arg -- the ``--app`` flag on the commands that select
       an existing app, or ``--name`` on ``app create``, where
       the value names the app being created rather than selecting
       one (see :func:`app_arg_table_entry`)
    2. 'name' field in the config file (amplify.jsonc)
    3. 'name' field in package.json in project_dir (strips @scope/ prefix)
    4. project_dir basename

    ``project_dir`` is where the package.json and directory-name fallbacks
    (sources 3 and 4) are resolved; it defaults to the current working
    directory. ``deploy --filter`` passes the app subdirectory so these
    fall back to the app rather than the workspace root -- otherwise a
    monorepo app with no explicit name would resolve the root's package.json
    name (or the root directory name) instead of its own.
    """
    if name_arg:
        return name_arg, APP_NAME_FROM_ARG

    config_name = AmplifyConfigWriter(config_path).read().get('name')
    if config_name and not isinstance(config_name, str):
        # Becomes AppName on the first call as it is, so a number here would
        # surface as a botocore type error, which reads as a CLI defect.
        raise ValidationError(
            f"'name' in {config_path} must be a string, got "
            f'{json_type_name(config_name)}.',
            hint='Put the app name in quotes, for example "name": "my-app".',
        )
    if config_name:
        return config_name, APP_NAME_FROM_CONFIG

    if project_dir is None:
        project_dir = os.getcwd()

    package_json = os.path.join(project_dir, 'package.json')
    fs = _localfs.localfs()
    if fs.exists(package_json):
        try:
            with _localfs.open_read(
                fs, package_json, binary=False, encoding='utf-8'
            ) as f:
                pkg = json.load(f)
            pkg_name = pkg.get('name', '') if isinstance(pkg, dict) else ''
            # A non-string name is not a valid package.json name; fall
            # through to the directory name, as for a missing one.
            if pkg_name and isinstance(pkg_name, str):
                # Strip @scope/ prefix (e.g. @org/my-app → my-app)
                if pkg_name.startswith('@') and '/' in pkg_name:
                    pkg_name = pkg_name.split('/', 1)[1]
                return pkg_name, APP_NAME_FROM_PACKAGE_JSON
        except (json.JSONDecodeError, OSError):
            pass

    return (
        os.path.basename(os.path.abspath(project_dir)),
        APP_NAME_FROM_DIRECTORY,
    )


def resolve_filter(filter_arg):
    """Validate and normalise the ``--filter`` path (shared by ``deploy`` and
    ``app create``).

    Returns the app subdirectory as a forward-slash string, or ``None`` when
    ``--filter`` is unused. A bare ``.`` is returned as-is; use
    :func:`get_root_directory` to map the no-op cases to "no RootDirectory".

    ``--filter`` uploads the whole workspace (rooted at cwd) and targets a
    subdirectory. The ``--filter`` / ``--prebuilt`` mutual-exclusion check is
    deploy-specific (``create`` has no ``--prebuilt``), so it lives in the
    deploy command rather than here.
    """
    if not filter_arg:
        return None
    if not _localfs.localfs().is_dir(filter_arg):
        raise AmplifyError(f'--filter path is not a directory: {filter_arg}')
    filter_path = os.path.normpath(filter_arg).replace(os.sep, '/')
    # Must name a subdirectory of cwd. An absolute path, or one with a leading
    # '..', would escape the uploaded workspace
    # (working_dir = <unpacked payload>/<path>), building against files that
    # were never uploaded. Reject rather than ship a broken build target.
    # On Windows, from Python 3.13, os.path.isabs is False for '\apps' (rooted
    # on the current drive) and it is False for 'D:apps' on every version, so
    # a leading slash and a drive are rejected separately.
    if (
        os.path.isabs(filter_path)
        or filter_path.startswith('/')
        or os.path.splitdrive(filter_arg)[0]
        or filter_path == '..'
        or filter_path.startswith('../')
    ):
        raise AmplifyError(
            '--filter must name a subdirectory of the current '
            'directory, not an absolute path or one that escapes it: '
            f'{filter_arg}'
        )
    return filter_path


def get_root_directory(filter_dir):
    """Return the ``BuildConfig`` RootDirectory value for a validated filter
    directory: the directory itself, or ``None`` when it is unused or the
    current directory (a no-op that sends no RootDirectory)."""
    if filter_dir is None or filter_dir == '.':
        return None
    return filter_dir


#: Default help text for :func:`app_arg_table_entry`. Callers with
#: a command-specific wording pass their own.
APP_ARG_HELP_TEXT = (
    'App name. If omitted, the name is read from amplify.jsonc in the '
    'current directory, then package.json, then the current directory '
    'name. Shorthand: -a.'
)


def app_arg_table_entry(help_text=None):
    """Return the ``(name, arg)`` pair for the shared ``--app`` arg.

    One registration site for the ``--app`` / ``-a`` flag that
    feeds :func:`resolve_app_name`, so every command group spells
    the override the same way (``deploy``, ``logs``, ``integration``,
    ``app``, ``var``).

    Declared here rather than as a plain ``ARG_TABLE`` dict because the
    ``-a`` short alias needs two option strings bound to one argparse
    dest, which :class:`~awscli.customizations.amplifygen3.multi_env.\
_ShortAliasArgument` does and a declarative entry cannot.

    Carries no argparse ``default``, so an omitted flag leaves
    ``parsed_args.app`` as ``None`` and
    :func:`resolve_app_name` falls through to amplify.jsonc /
    package.json / the current directory name. On the commands where
    the flag is purely additive that means behavior is unchanged when
    it is not passed.
    """
    return (
        'app',
        _ShortAliasArgument(
            name='app',
            short_name='-a',
            help_text=help_text or APP_ARG_HELP_TEXT,
            required=False,
        ),
    )


# STS codes for credentials it does not accept: an unknown access key
# (InvalidClientTokenId), an expired session token (ExpiredToken; the
# ...Exception form is another service's), and a secret that does not match
# the key (SignatureDoesNotMatch, when the clock is right).
_INVALID_CREDENTIAL_CODES = frozenset(
    {
        'InvalidClientTokenId',
        'AuthFailure',
        'ExpiredToken',
        'ExpiredTokenException',
        'SignatureDoesNotMatch',
    }
)

# Codes STS also uses when the request's timestamp is too far from its own
# clock: a signature it calls expired (SignatureDoesNotMatch), or a request
# that arrived too late (RequestExpired).
_CLOCK_CODES = frozenset({'SignatureDoesNotMatch', 'RequestExpired'})

# How far a request's timestamp may be from AWS's clock (SigV4).
_ALLOWED_SKEW_SECONDS = 15 * 60


def _clock_skew_seconds(error, now=None):
    """How far this machine's clock is ahead of AWS's (negative: behind), or None.

    Read from the response's ``Date`` header, which AWS sets from its own
    clock, so a skewed clock is told without reading the error message.
    """
    headers = (error.response.get('ResponseMetadata') or {}).get(
        'HTTPHeaders'
    ) or {}
    stamp = headers.get('date')
    if not stamp:
        return None
    try:
        server = email.utils.parsedate_to_datetime(stamp)
    except (TypeError, ValueError):
        return None
    if server.tzinfo is None:
        server = server.replace(tzinfo=datetime.timezone.utc)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return (now - server).total_seconds()


def _clock_error(skew):
    """The error for a request AWS refused because of this machine's clock."""
    if skew is None:
        where = "This machine's clock is too far from AWS's"
    else:
        minutes = round(abs(skew) / 60)
        side = 'ahead of' if skew > 0 else 'behind'
        where = f"This machine's clock is about {minutes} minutes {side} AWS's"
    return AuthError(
        f'{where}, so AWS refused the request: a signed request may be at '
        f'most 15 minutes off.',
        hint="Set this machine's date and time (turn on automatic time), then try again.",
        code='CLOCK_SKEW',
    )


def validate_aws_credentials(session, parsed_globals=None):
    """Validate AWS credentials by calling STS GetCallerIdentity.

    Returns the caller's account ID (or ``''`` if the response omits it) so
    callers can reuse it instead of making a second, identical STS call.

    Raises AuthError if credentials are missing or invalid.

    ``parsed_globals`` carries the global TLS verification options through
    to the STS client. It matters most here: this is the first call every
    command makes, so without it a custom CA bundle fails at the credential
    check and the user never reaches the Amplify call that honours it.
    """
    try:
        sts = create_aux_client(
            session,
            'sts',
            parsed_globals,
            region_name=resolve_sts_region(session),
        )
        identity = sts.get_caller_identity()
        return identity.get('Account', '')
    except (
        botocore_exceptions.NoCredentialsError,
        botocore_exceptions.PartialCredentialsError,
    ):
        raise AuthError(
            'AWS credentials not found. Configure credentials and try again.'
        )
    except (
        botocore_exceptions.TokenRetrievalError,
        botocore_exceptions.UnauthorizedSSOTokenError,
    ):
        raise AuthError(
            'AWS SSO session is expired or invalid. '
            'Run `aws sso login` to refresh and try again.'
        )
    except ClientError as e:
        error_code = e.response.get('Error', {}).get('Code', '')
        if error_code in _CLOCK_CODES:
            skew = _clock_skew_seconds(e)
            if error_code == 'RequestExpired' or (
                skew is not None and abs(skew) >= _ALLOWED_SKEW_SECONDS
            ):
                raise _clock_error(skew) from e
        if error_code in _INVALID_CREDENTIAL_CODES:
            raise AuthError(
                'AWS credentials are invalid or expired. '
                'Configure credentials and try again.'
            ) from e
        if error_code == 'AccessDenied':
            raise  # credentials are valid; blocked by SCP or VPC endpoint policy
        raise


def _is_ci_mode(environ=None):
    """Return ``True`` iff ``CI`` is the string ``'true'``
    (case-insensitive).

    Pure function of the environment. The exact-match-on-``'true'``
    (case-insensitive) is the entire CI mode contract used by the no-flag
    branch selector. Any other value (``""``, ``"false"``, ``"0"``,
    ``"1"``, ``"yes"``, ``"on"``, or unset) is treated as not-CI and
    therefore selects the interactive flow on a no-flag invocation.

    Agent sessions reach this through
    :func:`~awscli.customizations.amplifygen3.base._enable_ci_for_agentic_caller`,
    which defaults ``CI=true`` for a known agentic caller before any
    command body runs, so a single check covers CI and agents alike.

    ``environ`` defaults to :data:`os.environ` and is injectable for
    tests, mirroring
    :func:`~awscli.customizations.amplifygen3.prompts.is_headless`.
    """
    environ = environ if environ is not None else os.environ
    return environ.get('CI', '').lower() == 'true'


def stored_build_config(app_dict):
    """Return the app's stored ``BuildConfig``, or an empty dict.

    ``BuildConfig`` hangs off ``Web`` on the ``GetApp`` response rather
    than sitting at the top level. Reading the wrong level does not
    raise -- every build setting would simply render as "(not set)" and an
    interactive edit would offer empty defaults -- so the nesting is
    resolved in one place instead of at each call site.
    """
    if not isinstance(app_dict, dict):
        return {}
    web_config = app_dict.get('Web') or {}
    if not isinstance(web_config, dict):
        return {}
    return web_config.get('BuildConfig') or {}


def _stored_backend(app_dict):
    """``Backend`` from a ``GetApp`` response, or an empty dict."""
    if not isinstance(app_dict, dict):
        return {}
    backend = app_dict.get('Backend') or {}
    return backend if isinstance(backend, dict) else {}


def stored_database_usage(app_dict):
    """Return ``Backend.DatabaseUsage`` from a ``GetApp`` response, or
    ``None`` when the service did not report it."""
    return _stored_backend(app_dict).get('DatabaseUsage') or None


def stored_backend_status(app_dict):
    """Return ``Backend.Status`` from a ``GetApp`` response, or ``None``.

    ``None`` means the app is frontend-only (no backend) -- i.e. nothing to
    wait on.
    """
    return _stored_backend(app_dict).get('Status')


def stored_git_source(app_dict):
    """Return the app's stored git source member, or an empty dict.

    ``SourceConfig`` is a union whose git member is ``GitHubSource`` or
    ``GitLabSource`` depending on the provider. Only one member can be
    set, so the first one present wins. ``NoSource`` (a disconnected app)
    yields an empty dict.
    """
    if not isinstance(app_dict, dict):
        return {}
    source_config = app_dict.get('SourceConfig') or {}
    if not isinstance(source_config, dict):
        return {}
    for member in ('GitHubSource', 'GitLabSource'):
        stored = source_config.get(member)
        if stored:
            return stored
    return {}


def stored_production_branch(environments):
    """Return the app's production branch, read from its environments.

    GetApp carries no production branch: the app stores only the
    repository, and the production branch is the single branch the
    ``PRODUCTION`` environment tracks (``SourceConfig.GitSource.
    BranchMatchPatterns``). *environments* is a ``ListEnvironments`` /
    ``GetEnvironment`` result list. Returns None when there is no
    production environment or it does not track exactly one branch (see
    ``production_branch_from_patterns``).
    """
    for environment in environments or []:
        if not isinstance(environment, dict):
            continue
        if environment.get('Type') != 'PRODUCTION':
            continue
        source_config = environment.get('SourceConfig') or {}
        git_source = source_config.get('GitSource') or {}
        return production_branch_from_patterns(
            git_source.get('BranchMatchPatterns')
        )
    return None
