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
import argparse
import contextlib
import json
import os
import shlex
import sys
import time

from botocore.exceptions import BotoCoreError, ClientError

from pathlib import Path

from awscli.customizations.amplifygen3 import _localfs, email_templates
from awscli.customizations.amplifygen3._progress import (
    format_elapsed,
    progress_enabled,
)
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    APP_NAME_FROM_DIRECTORY,
    APP_NAME_FROM_PACKAGE_JSON,
    get_root_directory,
    resolve_app_name_and_source,
    resolve_filter,
    stored_backend_status,
    stored_build_config,
    validate_aws_credentials,
    validate_new_app_name,
)
from awscli.customizations.amplifygen3.arn_utils import (
    parse_branch_arn,
)
from awscli.customizations.amplifygen3.backend.db.lint import (
    warn_security_findings,
)
from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    AmplifyGroupCommand,
)
from awscli.customizations.amplifygen3.branch.utils import PRODUCTION_BRANCH
from awscli.customizations.amplifygen3.config import (
    AmplifyConfigWriter,
    backend_request,
    builds_with_adapter,
    default_env_config,
    lacks_frontend_build,
    refuse_missing_frontend,
    validate_deploy_block,
)
from awscli.customizations.amplifygen3.constants import (
    BACKEND_PUBLISHABLE_KEY_ENV,
    BACKEND_URL_ENV,
)
from awscli.customizations.amplifygen3.deploy._migration_step import (
    migration_step,
)
from awscli.customizations.amplifygen3.deploy.authorize import (
    DeploymentAuthorizeCommand,
)
from awscli.customizations.amplifygen3.deploy.control import (
    DeploymentAbortCommand,
    read_leader_alias,
    rollout_watch_hint,
)
from awscli.customizations.amplifygen3.deploy.deployer import (
    AmplifyDeployer,
    deployment_logs_hint,
    deployment_watch_hint,
    note_traffic_propagation,
)
from awscli.customizations.amplifygen3.deploy.disable import (
    DeploymentDisableCommand,
)
from awscli.customizations.amplifygen3.deploy.get import (
    DeploymentGetCommand,
    _build_payload,
)
from awscli.customizations.amplifygen3.deploy.list import DeploymentListCommand
from awscli.customizations.amplifygen3.deploy.prebuilt_backend import (
    warn_if_backend_url_missing,
)
from awscli.customizations.amplifygen3.deploy.promote import (
    DeploymentPromoteCommand,
)
from awscli.customizations.amplifygen3.deploy.readiness import (
    backend_url,
    report_readiness,
)
from awscli.customizations.amplifygen3.deploy.source import (
    prebuilt_path,
    resolve_deployment_source,
)
from awscli.customizations.amplifygen3.deploy.uploader import (
    CONFIG_ARCNAME,
    SourceUploader,
    format_symlink_notice,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.framework import (
    CONFIGURED_ADAPTERS,
    adapter_config_step,
    adapter_install_commands,
    adapter_install_offer,
    adapter_is_declared,
    adapter_is_wired,
    adapter_setup_steps,
    complete_build_config,
    detect_framework,
    install_adapter_package,
    is_static_site,
    pnpm_allow_builds_step,
    pnpm_ignored_builds_hint,
    prebuilt_deploy_command,
    resolve_build_config,
    server_rendering_notice,
    static_site_notice,
)
from awscli.customizations.amplifygen3.iam import (
    create_iam_roles,
    delete_iam_role_for_env,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.local._auth_config import (
    auth_config_problems,
    auth_config_warnings,
)
from awscli.customizations.amplifygen3.log_streamer import LogStreamer
from awscli.customizations.amplifygen3.logs.logs import LogGroupResolver
from awscli.customizations.amplifygen3.migration_core import MIGRATIONS_DIR
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    IN_PROGRESS_MARK,
)
from awscli.customizations.amplifygen3.output import (
    agent_skill_tip,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.prompts import (
    confirm_deletion,
    confirm_offer,
    is_headless,
)
from awscli.customizations.amplifygen3.resource_tags import (
    build_tags_argument,
    validate_tags,
)
from awscli.customizations.amplifygen3.app.utils import (
    APP_NAME_FROM_DIRECTORY,
    APP_NAME_FROM_PACKAGE_JSON,
    get_root_directory,
    resolve_filter,
    resolve_app_name_and_source,
    stored_backend_status,
    stored_build_config,
    validate_aws_credentials,
    validate_new_app_name,
)
from awscli.customizations.amplifygen3.waiter import BACKEND_FAILURE

# Even after ``iam.create_iam_roles`` / ``iam.create_iam_role_for_env``
# finish their IAM read-plane wait, STS-side replication of a freshly
# created role can lag by a few more seconds. The Amplify service
# goes through STS (not IAM read APIs) when it assumes the role inside
# ``CreateDeployment``, so any deploy against a recently created role can
# race that replication and surface ``RoleNotAssumableException`` -- not
# only when this ``deploy`` invocation just provisioned the app
# itself, but also e.g. right after a separate ``create`` or
# ``env create`` command (each its own process, so this command has no
# way to know the role is fresh other than the error itself). The retry
# is therefore unconditional: it is keyed off the specific error code, so
# a role that is genuinely misconfigured still fails after the backoff,
# just a few seconds slower, while deploys against an already-resolvable
# role pay nothing extra (the first attempt succeeds and the loop never
# sleeps).
#
# The backoff grows so the total budget covers more of the propagation
# tail without a linear increase in the worst-case wait: STS replication
# has no fixed upper bound, so any budget will occasionally exhaust, but a
# ~30s budget over 6 attempts clears the common case in-process and leaves
# only the genuine long tail to the "rerun" message.
_FRESH_ROLE_DEPLOYMENT_BACKOFFS_SECONDS = (2, 3, 5, 8, 12)

# In order to display the deployment source in the console, we include a
# specific description that the console can recognize as being generated
# by the CLI. If this value changes, the console must track that as well.
_CLI_DEPLOYMENT_DESCRIPTION = "SOURCE_CLI"


#: The environment in which a deployment runs only against the production
#: branch, whatever ``--branch-arn`` says.
_PRODUCTION_ENVIRONMENT = 'production'

#: The app name sources the user did not choose: a deploy with no config
#: file asks before using a name from one of these.
_INFERRED_NAME_SOURCES = (APP_NAME_FROM_PACKAGE_JSON, APP_NAME_FROM_DIRECTORY)


def check_backend_auth(config_data, config_path, environment=None):
    """Refuse the deploy when amplify.jsonc's ``backend.auth`` is not valid.

    The service reads ``backend.auth`` out of the uploaded amplify.jsonc
    and checks it only once the deployment runs, a minute or more after the
    app, its roles and the upload exist. This holds it to the same schema
    first. An absent, null or empty block is the default auth config.
    ``env.<environment>.backend.auth``, which replaces the root block for
    that environment, gets the same warnings but is not validated here.
    When it is set, the root block is still validated but not warned about,
    since it is not what this environment runs.
    """
    backend = (config_data or {}).get('backend')
    if not isinstance(backend, dict):
        return
    env_auth = _env_backend_auth(config_data, environment)
    _check_root_backend_auth(
        backend, config_path, warn=not isinstance(env_auth, dict)
    )
    if isinstance(env_auth, dict):
        _warn_backend_auth(
            config_path,
            auth_config_warnings(env_auth, default_applies=env_auth == {}),
            block=f'env.{environment}.backend.auth',
        )


def _check_root_backend_auth(backend, config_path, warn=True):
    """Refuse an invalid ``backend.auth`` and, when ``warn``, warn about a
    valid one."""
    auth = backend.get('auth')
    if auth is None:
        # No block: the deployment keeps the environment's current auth settings.
        return
    if auth == {}:
        # An empty block resets the environment to the default auth settings.
        if warn:
            _warn_backend_auth(
                config_path, auth_config_warnings(auth, default_applies=True)
            )
        return
    problems = auth_config_problems(auth)
    if problems:
        raise ValidationError(
            f'backend.auth in {config_path} is not valid, so nothing was '
            'deployed:\n' + '\n'.join(f'  - {p}' for p in problems),
            hint=f'Fix backend.auth in {config_path} and deploy again.',
            code='INVALID_AUTH_CONFIG',
        )
    if warn:
        _warn_backend_auth(config_path, auth_config_warnings(auth))


# The warning for a deploy that creates a backend from an amplify.jsonc with
# no backend.auth: the new backend starts on the default auth settings, which
# name the app "App". A later deploy with no block keeps the environment's
# settings, so only the first is warned about.
NEW_BACKEND_DEFAULT_AUTH = (
    'has no backend.auth, so the new backend uses the default auth settings '
    'and your users see "App" on the sign-in pages and in auth email. Add a '
    'backend.auth with an appName to set a friendly app name (recommended).'
)


def _new_backend_gets_default_auth(config_data, environment, app_dict):
    """Whether this deploy creates a backend that starts on the default auth
    settings: amplify.jsonc declares a ``backend`` and sets no ``auth`` for
    ``environment`` (neither ``backend.auth`` nor
    ``env.<environment>.backend.auth``), and the app (``app_dict``, None for
    one this deploy creates) has no backend yet."""
    config_data = config_data or {}
    backend = config_data.get('backend')
    if not isinstance(backend, dict) or backend.get('auth') is not None:
        return False
    if _env_backend_auth(config_data, environment) is not None:
        return False
    return app_dict is None or stored_backend_status(app_dict) is None


# The warning for a deploy whose amplify.jsonc auth config replaces a
# different one stored for the environment, ex: by env edit --auth-config.
STORED_AUTH_REPLACED = (
    'replaces the auth config stored for environment "{environment}", which '
    'differs from it (ex: one set with env edit --auth-config). Remove the '
    'block from amplify.jsonc to keep the stored one.'
)


def _stored_auth_replaced(api, app_name, environment, config_data, app_dict):
    """The amplify.jsonc block (``backend.auth`` or
    ``env.<environment>.backend.auth``) whose auth config this deploy puts in
    place of a different one stored for ``environment``, or None.

    Only a backend that exists can have one stored. A failure to read the
    environment, or a stored document that is not JSON, says nothing: this
    only decides a warning.
    """
    if app_dict is None or stored_backend_status(app_dict) is None:
        return None
    file_auth = _env_backend_auth(config_data, environment)
    block = f'env.{environment}.backend.auth'
    if file_auth is None:
        backend = (config_data or {}).get('backend')
        file_auth = backend.get('auth') if isinstance(backend, dict) else None
        block = 'backend.auth'
    if not isinstance(file_auth, dict):
        return None
    try:
        stored_env = api.get_environment(app_name, environment) or {}
    except Exception:
        return None
    stored_backend = stored_env.get('Backend')
    stored_document = (
        stored_backend.get('Auth')
        if isinstance(stored_backend, dict)
        else None
    )
    if not stored_document:
        return None
    try:
        stored_auth = json.loads(stored_document)
    except (TypeError, ValueError):
        return None
    return block if stored_auth != file_auth else None


def _env_backend_auth(config_data, environment):
    """``env.<environment>.backend.auth`` from amplify.jsonc, or None."""
    env = (config_data or {}).get('env')
    env_block = env.get(environment) if isinstance(env, dict) else None
    env_backend = (
        env_block.get('backend') if isinstance(env_block, dict) else None
    )
    return env_backend.get('auth') if isinstance(env_backend, dict) else None


def _warn_backend_auth(config_path, warnings, block='backend.auth'):
    """Print each of ``warnings`` about amplify.jsonc's ``block``."""
    for warning in warnings:
        sys.stderr.write(f'Warning: {block} in {config_path} {warning}\n')
    sys.stderr.flush()


def _uploads_config(prebuilt):
    """Whether the upload carries this amplify.jsonc: every source but a
    ``--prebuilt`` archive, which carries its own."""
    if not prebuilt:
        return True
    return not _localfs.localfs().is_file(prebuilt_path(prebuilt))


def _inferred_name_source(name_source, project_dir):
    """Where an app name from package.json or the directory name came
    from, as the confirmation prompt and its headless error word it.

    ``project_dir`` is the --filter directory (forward slashes), or None. A
    bare ``--filter .`` is the current directory, so it reads as one.
    """
    project_dir = get_root_directory(project_dir)
    if name_source == APP_NAME_FROM_PACKAGE_JSON:
        where = (
            f'{project_dir}/package.json' if project_dir else 'package.json'
        )
        return f'the "name" field in {where}'
    if project_dir:
        return f'the name of directory {project_dir}'
    return 'the name of the current directory'


# LOCALFS-GAP: kept instead of path_arg/PathArgument, which does not fit
# --prebuilt: a bare --prebuilt (nargs='?', const='') means "use
# deploy.output_directory", and PathArgument resolves '' to the current
# folder; `file://` with nothing after it is an argparse error here, and a
# folder there; ~ and $VAR are expanded only after a `file://` prefix (as
# awscli.paramfile does), where PathArgument expands every value or none;
# and PathArgument warns that the documented `file://` form is not needed.
# Proposed: PathArgument(empty_value=<sentinel passed through>,
# file_prefix='accept'|'warn'|'reject', expand_after_prefix=True).
class _PrebuiltPathAction(argparse.Action):
    """argparse ``store`` that keeps ``--prebuilt file://...`` a path.

    The AWS CLI replaces every ``file://`` value with the contents of the
    file it names (``awscli.paramfile``) once argparse is done, so
    ``--prebuilt file://dist`` failed reading a directory and a zip failed
    to decode as text. ``--prebuilt`` names what to upload, never contents,
    and an argument's ``no_paramfile`` is not honored in AWS CLI v2, so the
    value is turned into the path it names here, before that reader runs.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        path = prebuilt_path(values)
        # An empty value means "use deploy.output_directory", so a file://
        # whose path is missing (an unset shell variable after the prefix)
        # must not quietly deploy that directory instead.
        if not path and values:
            raise argparse.ArgumentError(
                self, f"'{values}' names no path: pass file://<path>."
            )
        setattr(namespace, self.dest, path)


class _BackendDeletionDeclined(Exception):
    """The user declined the ``--allow-destroy`` backend deletion."""


def _check_branch_arn(branch_arn, app_name, environment):
    """Return ``(arn, branch_name)`` for ``--branch-arn``, or raise.

    These are the rules ``CreateDeployment`` applies to ``BranchArn``
    that need no call: the ARN names a branch, not a backend branch, of
    the app and environment being deployed, and in the production
    environment it names the production branch. The service checks them
    again; checking here fails before the upload instead of after it.
    """
    arn = branch_arn.strip()
    parsed = parse_branch_arn(arn)
    if parsed is None:
        raise ValidationError(
            f'--branch-arn "{arn}" is not a branch ARN. Pass one such as '
            'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
            "environment/preview/branch/source-upload; 'aws amplifygen3 "
            "branch get' shows a branch's ARN."
        )
    _, arn_app, arn_env, branch_name = parsed
    if (arn_app, arn_env) != (app_name, environment):
        raise ValidationError(
            f'--branch-arn names a branch of environment "{arn_env}" of '
            f'app "{arn_app}", but this deploy is to environment '
            f'"{environment}" of app "{app_name}". A deployment can only '
            'run against a branch of its own app and environment.'
        )
    if (
        environment == _PRODUCTION_ENVIRONMENT
        and branch_name != PRODUCTION_BRANCH
    ):
        raise ValidationError(
            f'In the production environment a deployment runs only '
            f'against the "{PRODUCTION_BRANCH}" branch, so --branch-arn '
            f'cannot name branch "{branch_name}".'
        )
    return arn, branch_name


def _check_branch_exists(api, app_name, environment, branch_name):
    """Raise when the ``--branch-arn`` branch does not exist.

    A deployment with ``BranchArn`` never creates its branch, so a
    missing one fails ``CreateDeployment``. One ``GetBranch`` finds that
    before the upload. Any other failure of the read is left to
    ``CreateDeployment``, which checks the branch again.
    """
    try:
        api.get_branch(app_name, environment, branch_name)
    except AmplifyResourceNotFoundError:
        raise AmplifyResourceNotFoundError(
            f'Branch "{branch_name}" does not exist in environment '
            f'"{environment}" of app "{app_name}", and a deploy with '
            '--branch-arn never creates one. List the branches with '
            f"'aws amplifygen3 branch list --app {app_name} --env "
            f"{environment}', or deploy without --branch-arn."
        ) from None
    except (AmplifyError, BotoCoreError):
        pass


def _warn_allow_destroy_no_effect(reason):
    sys.stderr.write(f'Note: --allow-destroy has no effect: {reason}\n')
    sys.stderr.flush()


def _normalize_root(root):
    """A stored RootDirectory in the upload's layout (forward slashes, no
    leading ``./`` or trailing ``/``), or None for the upload root."""
    if not root:
        return None
    root = str(root).replace('\\', '/').strip('/')
    while root.startswith('./'):
        root = root[2:]
    return root if root and root != '.' else None


def _is_role_not_assumable(deploy_error):
    """True iff ``deploy_error`` was caused by a service-side
    ``RoleNotAssumableException``.

    The wire error code is read from the underlying ``ClientError``
    that ``api.create_deployment`` always chains via ``raise ... from e``,
    so detection is independent of the user-facing message string.
    """
    cause = getattr(deploy_error, '__cause__', None)
    if not isinstance(cause, ClientError):
        return False
    code = cause.response.get('Error', {}).get('Code', '')
    return code == 'RoleNotAssumableException'


def _wrap_role_not_assumable_exhaustion(error, environment, total_attempts):
    """Build a friendlier :class:`AmplifyError` for the case where every
    retry attempt failed with ``RoleNotAssumableException``.

    The user-facing message names the cause (cross-service replication
    of the freshly-created environment role) and points at the obvious
    next step (rerun the command). The underlying ``ClientError``
    -- and its request id -- is preserved through the cause chain so
    triage tooling and printed errors can still surface it.
    """
    cause = getattr(error, '__cause__', None)
    parts = []
    if isinstance(cause, ClientError):
        metadata = cause.response.get('ResponseMetadata', {})
        request_id = metadata.get('RequestId')
        apigw_request_id = metadata.get("HTTPHeaders", {}).get(
            "x-amz-apigw-id"
        )
        if request_id:
            parts.append(f'RequestId: {request_id}')
        if apigw_request_id:
            parts.append(f'ApiGwRequestId: {apigw_request_id}')

    suffix = f' ({"; ".join(parts)})' if parts else ''
    return AmplifyError(
        f'IAM role for "{environment}" environment is still propagating '
        f'to STS after {total_attempts} attempts. This is usually '
        f"transient; please rerun 'aws amplifygen3 deploy' in a few seconds."
        f'{suffix}'
    )


def _create_deployment(
    api,
    app_name,
    environment,
    deployment_source,
    branch_arn=None,
    publishable_key_action=None,
    tags=None,
):
    """Call ``api.create_deployment``, retrying on
    ``RoleNotAssumableException``.

    ``branch_arn`` is ``--branch-arn``, already checked by
    :func:`_check_branch_arn`; ``None`` lets the service pick the branch.
    ``publishable_key_action`` is ``'CREATE_NEW'`` when
    ``--create-publishable-key`` was passed and ``None`` otherwise,
    which leaves the service reusing the branch's current key.
    ``tags`` is ``--tags``, already checked by ``validate_tags``.

    All three are forwarded on every retry: a retry is the same deployment
    attempt, so dropping the key action on the second try would silently
    deploy without rotating.

    The call is retried on ``RoleNotAssumableException`` with the
    schedule defined by ``_FRESH_ROLE_DEPLOYMENT_BACKOFFS_SECONDS``,
    regardless of whether this ``deploy`` invocation provisioned the
    app/environment itself -- the role may have been created by a
    separate, prior ``create`` or ``env create`` command and still be
    propagating. If every attempt fails with the same code, the final
    error is replaced with a friendlier "rerun the command" message via
    :func:`_wrap_role_not_assumable_exhaustion` (the original error is
    preserved through the cause chain). Any other error code propagates
    immediately so unrelated failures aren't masked, retried, or
    rewritten. A role that is already resolvable pays no extra latency:
    the first attempt succeeds and the loop never sleeps.
    """
    backoffs = _FRESH_ROLE_DEPLOYMENT_BACKOFFS_SECONDS
    total_attempts = len(backoffs) + 1
    for attempt in range(1, total_attempts + 1):
        try:
            return api.create_deployment(
                app_name,
                environment,
                deployment_source,
                _CLI_DEPLOYMENT_DESCRIPTION,
                branch_arn=branch_arn,
                publishable_key_action=publishable_key_action,
                tags=tags,
            )
        except AmplifyError as e:
            if not _is_role_not_assumable(e):
                raise
            if attempt == total_attempts:
                raise _wrap_role_not_assumable_exhaustion(
                    e,
                    environment,
                    total_attempts,
                ) from e
            delay = backoffs[attempt - 1]
            sys.stderr.write(
                f'IAM role still propagating; retrying in {delay}s '
                f'(attempt {attempt + 1}/{total_attempts})\n'
            )
            sys.stderr.flush()
            time.sleep(delay)


class DeployCommand(AmplifyBaseCommand):
    NAME = 'deploy'
    DESCRIPTION = (
        'Deploy your app to an Amplify environment (preview by '
        'default). Use '
        '--prebuilt to upload output you have already built instead.\n'
        '\n'
        'If no app with the resolved name exists, the command creates '
        'it, along with its IAM roles, before deploying.\n'
        '\n'
        'The first line of output names the app being deployed to. When '
        'there is no config file (amplify.jsonc by default) and no --app, '
        'the name comes from package.json or the directory name, so the '
        'command says which and asks you to confirm it before deploying. '
        '--yes confirms it without asking. In a headless (CI=true) session, '
        'where there is nobody to ask, the deploy fails unless --app or '
        '--yes is passed.\n'
        '\n'
        'A source deploy is built in Amplify, so node_modules and the '
        'build output directory (deploy.output_directory) are left out '
        'of the upload even when .gitignore does not list them. Add a '
        '.amplifyignore file (same syntax as .gitignore) to exclude '
        'anything else.\n'
        '\n'
        'For an app with a backend, the deployment runs against one '
        "branch of the environment's backend, and each branch has its "
        'own database. Amplify picks the branch: production in the '
        'production environment, and source-upload in any other '
        'environment. It creates the branch, with a new database, the '
        'first time a deploy needs it, including after the branch was '
        'deleted with ``aws amplifygen3 branch delete``. To deploy against '
        'another branch of the environment that already exists, pass '
        '--branch-arn. Only that deployment uses it: the next deploy '
        'without --branch-arn goes back to the branch Amplify picks.\n'
        '\n'
        'Symbolic links that point outside the upload directory are left '
        'out with a warning unless you pass --follow-symlinks. A link to a '
        'file the upload excludes (for example under .git or '
        'node_modules) is always left out. A link to a directory inside '
        'the upload directory is uploaded as a copy of that directory; a '
        'link to a directory outside it is always left out with a '
        'warning.\n'
        '\n'
        'Once the deployment succeeds, the command reports whether the '
        "app's backend is READY, the branch the deployment ran against "
        'and which migrations it applied, then checks for up to a '
        'minute that the URL it printed '
        "(and the backend's /health) answers. A 401 or 403 counts as an "
        'answer: access control or a firewall rule refuses the check. The '
        'check only reports: the exit code is the deployment\'s, and it '
        'covers only the edge location this machine reaches. Ctrl-C stops '
        'the check, not the command.\n'
        '\n'
        'On an environment with a gradual rollout, a deployment that '
        'succeeded does not serve all traffic yet. The output then ends '
        'with the ``aws amplifygen3 deployment get --watch`` command that '
        'follows the rollout, and says whether traffic moves to the new '
        'deployment in stages or waits for another deployment that is '
        'still rolling out.\n'
        '\n'
        'With --output or --query, the progress goes to stderr and stdout '
        'carries one document: the deployment as '
        '``aws amplifygen3 deployment get --id <id> --output json`` shows '
        'it, plus Readiness (the backend status and each URL checked, with '
        'its Status of '
        'SERVING, REFUSED or NOT_SERVING). With --no-wait, it is the '
        'created deployment.'
    )
    ARG_TABLE = [
        {
            'name': 'app',
            'cli_type_name': 'string',
            'default': None,
            'required': False,
            'help_text': (
                'App name. If omitted, the name is read from the config '
                'file (amplify.jsonc by default, see --config), then '
                'package.json, then the directory name. Both are looked '
                'up in the current directory, or in the --filter '
                'directory when --filter is set. Shorthand: -a.'
            ),
        },
        {
            'name': 'env',
            'cli_type_name': 'string',
            'default': 'preview',
            'required': False,
            'help_text': (
                'Environment to deploy to. Defaults to preview. Shorthand: -e.'
            ),
        },
        {
            'name': 'branch-arn',
            'cli_type_name': 'string',
            'default': None,
            'required': False,
            'help_text': (
                'Deploy against this branch of the backend instead of '
                'the one Amplify picks. Pass the branch ARN that '
                '``aws amplifygen3 branch get`` shows, such as '
                'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
                'environment/preview/branch/feature-x. The branch must '
                'belong to the app and the --env environment, and must '
                'already exist: Amplify never creates a branch for it. In the '
                'production environment only the production branch is '
                'accepted. Requires an existing app with a backend, and '
                'cannot be combined with --allow-destroy.'
            ),
        },
        {
            'name': 'config',
            'cli_type_name': 'string',
            'default': 'amplify.jsonc',
            'required': False,
            'help_text': (
                'Path to the configuration file to read the app name and '
                'build settings from. Defaults to amplify.jsonc. The path '
                'is relative to the current directory, or to the --filter '
                'directory when --filter is set. The file is uploaded as '
                'amplify.jsonc, in place of any amplify.jsonc in the '
                'uploaded files, so the build uses it too; local files are '
                'not changed. Shorthand: -c.'
            ),
        },
        {
            'name': 'filter',
            'cli_type_name': 'string',
            'default': None,
            'required': False,
            'help_text': (
                'Deploy an app that lives in a subdirectory of a '
                'monorepo (e.g., apps/web). Files are still uploaded from '
                'the current directory (the workspace root), and the '
                'build runs from the subdirectory. For an existing app, '
                'a subdirectory other than the root directory already '
                'stored on the app is refused before anything is uploaded '
                '(a deploy can\'t change it); change it with '
                '``aws amplifygen3 app edit --root-dir``. Cannot be '
                'combined with --prebuilt.'
            ),
        },
        {
            'name': 'logs',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Stream the deployment log to the terminal while the '
                'deployment runs. Has no effect with --no-wait.'
            ),
        },
        {
            'name': 'prebuilt',
            'cli_type_name': 'string',
            'action': _PrebuiltPathAction,
            'nargs': '?',
            'const': '',
            'default': None,
            'required': False,
            'help_text': (
                'Deploy build output you already built locally, instead '
                'of uploading the source and building it in Amplify. '
                'Pass a directory (zipped for you) or a zip file, as a '
                'path or file:// URI. With no value, uses the directory '
                'set in deploy.output_directory in the config file. A '
                'node_modules folder inside the directory is always '
                'uploaded, even if .gitignore or .amplifyignore excludes '
                'it, because dependencies are not reinstalled for a '
                'prebuilt deploy. For an app with a backend, a directory '
                'upload also carries the migrations folder next to the '
                'config file, since build output does not contain it, '
                'unless the directory has a migrations folder of its own. '
                'A zip file is uploaded as it is, so it needs its own '
                'migrations folder at its root. Browser code keeps what '
                'the local build inlined, so for an app with a backend '
                f'build with {BACKEND_URL_ENV} and '
                f'{BACKEND_PUBLISHABLE_KEY_ENV} set; the deploy warns when '
                'no file it uploaded holds the backend URL the deployment '
                'injected.'
            ),
        },
        {
            'name': 'no-wait',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Exit as soon as the deployment is created instead of '
                'waiting for it to finish. The deployment ID, a console '
                'link to monitor it, and the '
                '``aws amplifygen3 deployment get --watch`` command that '
                'waits for its result are still printed.'
            ),
        },
        {
            'name': 'allow-destroy',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Allow the deploy to delete the app\'s backend when the cloud '
                'app has one but amplify.jsonc no longer declares a backend '
                'block. Deleting the backend deletes the database and sign-in '
                'users of every environment, production included, whatever '
                '--env says, and cannot be undone. The deploy lists what it '
                'would delete and asks for confirmation first (pass --yes to '
                'skip the prompt). In every other case the flag has no effect '
                'and the deploy says so. Without this flag the deploy proceeds '
                'normally and the backend is left in place.'
            ),
        },
        {
            'name': 'yes',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Confirm without being asked. With no config file '
                '(amplify.jsonc by default) and no --app, it confirms the app '
                'name taken from package.json or the directory name. With '
                '--allow-destroy, it skips the confirmation prompt and deletes '
                'the backend immediately. Required for either in a headless '
                '(CI=true) session, where there is no prompt to answer: '
                'without it the deploy fails before anything is created or '
                'uploaded. Shorthand: -y.'
            ),
        },
        {
            'name': 'allow-install',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Install the framework adapter without asking. Next.js, Nuxt, '
                'Astro and SvelteKit need an adapter package before the build '
                'can write its output directory, and deploy offers to install '
                'it when the app does not have it yet. Pass this to accept '
                'up front, which is the only way to accept in a headless '
                '(CI=true) session, where there is no prompt to answer; '
                'without it a headless run prints the steps and the deploy '
                'continues. Setting the adapter in the framework config is '
                'printed either way, to do by hand. No effect with '
                '--prebuilt, which runs no build. Named '
                'apart from --yes, which confirms the app name and backend '
                'deletion.'
            ),
        },
        {
            'name': 'create-publishable-key',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Mint a new publishable key for the backend branch and '
                'inject it into this deployment instead of reusing the '
                'branch\'s current key. This is the first half of a key '
                'rotation: the new key is what this deployment and every '
                'later one carry, while the old key keeps working until '
                'you revoke it with '
                '``aws amplifygen3 backend publishable-key revoke``. '
                'Revoking first instead would break the running app. '
                'Anything holding the old key -- '
                'a client you ship separately, another service -- has to '
                'be moved over before you revoke it. An app without a '
                'backend has no keys, and passing this flag there makes '
                'the service refuse the whole deploy, so only use it on '
                'an app with a backend.'
            ),
        },
        {
            # Command line only, never a config setting: the risk this
            # guards against is a committed symlink, and a committed
            # amplify.jsonc could switch the guard off in the same commit.
            'name': 'follow-symlinks',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Upload files that symbolic links point to outside the '
                'upload directory (the current directory, or the '
                '--prebuilt directory), under the name of the link. '
                'Without this flag those links are left out with a '
                'warning. The files are published at your deployment '
                'URL, so use this only for links you trust; each one is '
                'listed after the upload. Links to directories outside '
                'the upload directory, links whose target is missing, and '
                'links to files the upload excludes are always left out. '
                'Has no effect when --prebuilt is a zip file.'
            ),
        },
    ]

    # Flags that also accept a short form. ARG_TABLE stays the single
    # source of help text and defaults; _build_arg_table re-binds these
    # entries in place so argparse accepts both forms.
    _SHORT_ALIASES = {'app': '-a', 'env': '-e', 'config': '-c', 'yes': '-y'}

    _TAG_HELP_NOTE = (
        'The tags go on this deployment. When the deploy creates the app, '
        'they also go on the app, and Amplify adds them to the preview and '
        'production environments it creates with the app. The command adds '
        'them to the IAM role it creates for each of those environments, '
        'which needs the iam:TagRole permission. An existing app, its '
        'environments and their roles are not tagged.'
    )

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        specs = {arg['name']: arg for arg in self.ARG_TABLE}
        for name, short_name in self._SHORT_ALIASES.items():
            spec = {
                key: value
                for key, value in specs[name].items()
                if key != 'name'
            }
            arg_table[name] = _ShortAliasArgument(
                name=name, short_name=short_name, **spec
            )
        arg_table['tags'] = build_tags_argument(
            'deployment', note=self._TAG_HELP_NOTE
        )
        return arg_table

    INTERRUPT_MESSAGE = 'Deploy interrupted.'

    def _execute(self, parsed_args, parsed_globals):
        # A deploy error shows the deployment ID (once one exists) and the
        # failing call's request ID, so the customer can quote both.
        self._deployment_id = None
        try:
            if not wants_structured_output(parsed_globals):
                return self._deploy(parsed_args, parsed_globals)
            # Under --output the one document on stdout is the result, so
            # the progress a person reads goes to stderr.
            with contextlib.redirect_stdout(sys.stderr):
                rc = self._deploy(parsed_args, parsed_globals)
        except AmplifyError as e:
            e.show_ids = True
            if e.deployment_id is None:
                e.deployment_id = self._deployment_id
            raise
        self._display_structured(self._result, parsed_globals)
        return rc

    def _deploy(self, parsed_args, parsed_globals):
        """Deploy, print progress, and leave the ``--output`` document in
        ``self._result``: the created deployment with ``--no-wait``, else
        the final one plus its ``Readiness``."""
        account_id = validate_aws_credentials(self._session, parsed_globals)

        # --allow-destroy can delete the backend, and with it every branch
        # --branch-arn could name, before the deployment is created.
        if parsed_args.branch_arn is not None and parsed_args.allow_destroy:
            raise ValidationError(
                '--branch-arn cannot be combined with --allow-destroy: '
                '--branch-arn deploys against a branch of the backend, and '
                '--allow-destroy can delete the backend with all of its '
                'branches.'
            )
        # Before anything is created or uploaded: the first calls that send
        # the tags are the new app's CreateRole calls, or CreateDeployment
        # after the upload.
        tags = validate_tags(parsed_args.tags)

        # --filter targets a subdirectory of a monorepo. The config file is
        # read from inside that directory and the build is rooted there
        # (RootDirectory), while the upload still runs from cwd (the
        # workspace root) so the server-side package manager can walk up to
        # the workspace lock file. root_directory is normalised to forward
        # slashes with no leading './' so it matches the archive layout
        # (which is rooted at cwd).
        config_path = parsed_args.config
        # --filter and --prebuilt are mutually exclusive: a prebuilt deploy
        # skips the server-side build, so there is nothing for --filter's
        # RootDirectory to act on. Reject rather than silently ignore it.
        # (create has no --prebuilt, so this guard is deploy-specific and
        # lives here rather than in the shared resolve_filter.)
        if parsed_args.filter and parsed_args.prebuilt is not None:
            raise AmplifyError(
                '--filter cannot be combined with --prebuilt: a prebuilt '
                'deploy skips the server-side build, so there is nothing for '
                '--filter to build. Deploy the prebuilt artifact from the '
                'app directory instead, or target the app with --app.'
            )
        filter_dir = resolve_filter(parsed_args.filter)
        root_directory = get_root_directory(filter_dir)
        if root_directory is not None:
            config_path = os.path.join(filter_dir, parsed_args.config)

        environment = parsed_args.env

        fs = _localfs.localfs(self._session)
        config_writer = AmplifyConfigWriter(config_path)
        config_data = config_writer.read()
        config_missing = not fs.exists(config_path)
        need_fresh_config = config_missing

        # Resolve the app name. resolve_app_name's package.json and
        # directory-name fallbacks resolve against project_dir; with --filter
        # they must look in the app subdirectory, not cwd (the workspace
        # root), or a monorepo app with no explicit name would pick up the
        # root's package.json name (or the root directory name). Passing the
        # filter dir lets resolve_app_name apply its full precedence
        # (amplify.jsonc -> package.json -> dir name) there. parsed_args.filter
        # is None without --filter, so project_dir falls back to cwd and the
        # non-filter path is unchanged.
        app_name, name_source = resolve_app_name_and_source(
            parsed_args.app,
            config_path,
            project_dir=filter_dir,
        )
        name_needs_confirming = (
            config_missing and name_source in _INFERRED_NAME_SOURCES
        )
        # The first line of every deploy, so the target app is never a guess.
        sys.stdout.write(f'Deploying to App "{app_name}"\n')
        sys.stdout.flush()
        if (
            parsed_args.yes
            and not parsed_args.allow_destroy
            and not name_needs_confirming
        ):
            sys.stderr.write(
                'Note: --yes has no effect: there is no app name or backend '
                'deletion (--allow-destroy) to confirm.\n'
            )
        branch_arn = branch_name = None
        if parsed_args.branch_arn is not None:
            branch_arn, branch_name = _check_branch_arn(
                parsed_args.branch_arn,
                app_name,
                environment,
            )
        existing_config = config_data or {}
        # A ``deploy`` block already in amplify.jsonc is authoritative. Its
        # values are never re-detected or overwritten. Only when this deploy
        # creates the app are its missing build settings filled in
        # (_select_build_config).
        configured_deploy = existing_config.get('deploy')
        # When this deploy creates the app, the block is sent to create_app
        # with any missing build settings filled in
        # (framework.complete_build_config). Reject a block with the wrong
        # shape now, before any IAM role exists.
        validate_deploy_block(configured_deploy, config_path)
        # Before anything is created, written or uploaded: a backend.auth the
        # service will refuse fails here, not after the app exists.
        if _uploads_config(parsed_args.prebuilt):
            check_backend_auth(existing_config, config_path, environment)
        # So are the backend's email templates: a file the service would
        # refuse, or a prebuilt output that would collide with them. A
        # prebuilt .zip carries its own and is uploaded as it is.
        templates_dir = (
            self._email_templates_dir(
                existing_config,
                config_path,
                environment,
            )
            if _uploads_config(parsed_args.prebuilt)
            else None
        )
        if templates_dir is not None and parsed_args.prebuilt is not None:
            try:
                prebuilt_source = resolve_deployment_source(
                    parsed_args.prebuilt,
                    existing_config,
                    config_dir=os.path.dirname(parsed_args.config),
                )
            except AmplifyError:
                # The deploy reports an unusable --prebuilt in its own place.
                prebuilt_source = None
            if (
                prebuilt_source is not None
                and prebuilt_source.type == 'output'
            ):
                self._refuse_output_email_templates(prebuilt_source.value)
        # The legacy top-level ``build`` key is NOT a BuildConfig -- it only
        # carries output_directory -- so it is never forwarded to
        # CreateApp as one. It does still count as user configuration:
        # resolve_deployment_source falls back to ``build.output_directory``,
        # so writing or injecting a ``deploy`` block alongside it would
        # silently take precedence and change which directory --prebuilt
        # uploads.
        legacy_build = existing_config.get('build')
        has_configured_build = bool(configured_deploy or legacy_build)
        # A backend with no web frontend is not supported, so a backend with no
        # build is refused -- unless --prebuilt <dir> uploads the frontend. A
        # bare --prebuilt ('') has no deploy.output_directory to upload.
        # ``prebuilt_frontend_only``: that --prebuilt <dir> case, whose frontend
        # is the upload, so nothing detects or backfills a build for it.
        prebuilt_frontend_only = lacks_frontend_build(existing_config)
        if prebuilt_frontend_only and not parsed_args.prebuilt:
            refuse_missing_frontend(config_path)
        # An existing amplify.jsonc can be missing the block entirely
        # (a hand-written one, say). Backfill
        # it so the file always carries install/build commands -- except when
        # the frontend is a --prebuilt upload of a backend app with no build.
        need_deploy_block = (
            not need_fresh_config
            and not has_configured_build
            and not prebuilt_frontend_only
        )

        # A prebuilt deploy uploads output that is already built, so no build
        # runs and build commands do not apply to it: it writes no fresh
        # amplify.jsonc and backfills no deploy block, which also skips
        # framework detection for an existing app.
        if parsed_args.prebuilt is not None:
            need_fresh_config = need_deploy_block = False

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        app_dict = api.get_app(app_name)
        need_new_app = app_dict is None
        # Before anything is created, written or uploaded: a deploy with
        # --branch-arn can only run against a branch that exists.
        if branch_arn is not None:
            self._check_branch_target(
                api,
                app_name,
                environment,
                app_dict,
                branch_name,
            )
        if need_new_app:
            # Only a deploy that creates the app checks the name: an
            # existing app keeps the name the service accepted.
            validate_new_app_name(app_name, flag='--app')
        # With no config file and no --app, the name is a guess from
        # package.json or the directory, so confirm it before anything is
        # created, written or uploaded -- for an existing app and a new one
        # alike.
        if name_needs_confirming and not self._confirm_inferred_app_name(
            app_name,
            name_source,
            filter_dir,
            need_new_app,
            config_path,
            skip=parsed_args.yes,
        ):
            return self._cancel_unconfirmed_app_name(app_name, config_path)

        # Before anything is written or uploaded: --filter can't change an
        # existing app's stored root directory (CreateDeployment carries no
        # build config), so a --filter that names another one is refused.
        self._refuse_root_directory_mismatch(
            app_dict, app_name, root_directory
        )
        # A new backend starts on the default auth settings, which name the
        # app "App", when amplify.jsonc sets none for it.
        if _uploads_config(
            parsed_args.prebuilt
        ) and _new_backend_gets_default_auth(
            existing_config, environment, app_dict
        ):
            sys.stderr.write(
                f'Warning: {config_path} {NEW_BACKEND_DEFAULT_AUTH}\n'
            )
            sys.stderr.flush()
        # An auth config in amplify.jsonc replaces the environment's stored
        # one, so say so when they differ.
        replaced_block = (
            _stored_auth_replaced(
                api, app_name, environment, existing_config, app_dict
            )
            if _uploads_config(parsed_args.prebuilt)
            else None
        )
        if replaced_block:
            _warn_backend_auth(
                config_path,
                [STORED_AUTH_REPLACED.format(environment=environment)],
                block=replaced_block,
            )

        # Where the upload carries the config the CLI read, as amplify.jsonc
        # whatever --config called the local file (see SourceUploader): the
        # directory the server-side build reads it from. That is the app's
        # stored RootDirectory for an existing app, which a deploy cannot
        # change (--filter, when set, names that same directory: see above;
        # left off, the build still runs there, not in the upload root), and
        # --filter's for an app this deploy creates, which CreateApp stores.
        build_root = (
            _normalize_root(stored_build_config(app_dict).get('RootDirectory'))
            if app_dict is not None
            else root_directory
        )
        config_arcname = (
            f'{build_root}/{CONFIG_ARCNAME}' if build_root else CONFIG_ARCNAME
        )

        # Pick the build config (the configured deploy block, else a detected
        # one) and root it at the --filter subdirectory when set. None when
        # the frontend is a --prebuilt upload with no build.
        build_config, framework_result = self._select_build_config(
            configured_deploy,
            root_directory,
            filter_dir,
            need_new_app,
            need_fresh_config,
            need_deploy_block,
            prebuilt_frontend_only,
        )
        # Detection returns (name, version); None on every path that did not
        # detect a framework.
        detected_framework, framework_version = framework_result or (
            None,
            None,
        )

        # pnpm refuses to run a dependency's install script unless the
        # project allows it, and fails the install rather than warning, so a
        # pnpm app cannot deploy until it does: the same step create prints,
        # outside the adapter branch for the same reason. Said only on a
        # deploy that has just detected the framework, like the offer below,
        # so an app that is already set up is not told on every deploy, and
        # not for --prebuilt, which runs no install. It comes before the
        # offer, as in create: pnpm 11+ writes the adapter to package.json
        # and the lock file and then fails its install on a blocked build
        # script, so the install step only works once this one is done.
        if parsed_args.prebuilt is None and detected_framework is not None:
            pnpm_step = pnpm_allow_builds_step(detected_framework)
            if pnpm_step:
                sys.stderr.write(f'\n{pnpm_step}')
                sys.stderr.flush()
        # Offer to install the framework's adapter. Without it the build
        # cannot write .amplify, so the deploy would fail. What each
        # framework needs:
        #   - Next.js: the adapter package.
        #   - Nuxt, Astro, SvelteKit: the adapter package, set in the
        #     framework config.
        #   - Remix, TanStack Start, SolidStart, Analog: the Node.js adapter
        #     and a server set up.
        # Done here, right after detection and before anything is created
        # or uploaded. Nothing is offered when the app is already set up,
        # for --prebuilt (no build runs), or for a static build, which
        # deploys its framework's own output folder
        # (framework.static_output_directory).
        if parsed_args.prebuilt is None and builds_with_adapter(build_config):
            self._offer_adapter_install(
                detected_framework,
                filter_dir or '.',
                parsed_args.allow_install,
                framework_version,
            )
        # React Router's server rendering cannot be deployed yet: warn before
        # a deploy publishes pages that return 404. The framework is read
        # here because an app whose amplify.jsonc has a deploy block skips
        # detection above. A build that writes an adapter's output was set
        # up some other way, and --prebuilt uploads what was built.
        if parsed_args.prebuilt is None and not builds_with_adapter(
            build_config if build_config is not None else configured_deploy
        ):
            framework_here = detect_framework(filter_dir or '.')
            server_notice = server_rendering_notice(
                framework_here[0] if framework_here else None,
                filter_dir or '.',
            )
            if server_notice:
                sys.stderr.write(server_notice)
                sys.stderr.flush()

        # A static site (index.html, no package.json) has nothing to build,
        # and a source deploy would host the whole project: refuse before the
        # app, the file or the upload is made, and name --prebuilt. An existing
        # app that stores a build keeps it.
        # A legacy ``build`` block is not a BuildConfig, so it does not count.
        if (
            build_config is None
            and not prebuilt_frontend_only
            and not configured_deploy
            and parsed_args.prebuilt is None
            and (app_dict is None or not stored_build_config(app_dict))
            and is_static_site(filter_dir or '.')
        ):
            raise ValidationError(
                static_site_notice(filter_dir or '.')
                + 'Nothing was deployed.',
                hint=prebuilt_deploy_command(filter_dir or '.'),
                code='NOTHING_TO_BUILD',
            )

        # Persist the config. A new app leaves file authoring to
        # ``amplify create`` -- only inject the block in-memory when nothing
        # was configured. Otherwise write a fresh amplify.jsonc or backfill a
        # missing deploy block.
        if need_new_app:
            # Deploying against an app that does not exist yet leaves
            # config authoring to ``aws amplifygen3 create`` -- no
            # amplify.jsonc is written here. The build config is still
            # sent to CreateApp
            # below. It is injected into the in-memory config only when
            # nothing was configured, so an existing block -- and its
            # output_directory -- survives untouched.
            if not has_configured_build and build_config is not None:
                config_data = {**existing_config, 'deploy': build_config}
        elif need_fresh_config:
            fresh_config = {'name': app_name, 'env': default_env_config()}
            if build_config is not None:
                fresh_config['deploy'] = build_config
            config_writer.write(fresh_config)
            config_data = fresh_config
        elif need_deploy_block and build_config is not None:
            config_writer.update_build(build_config)
            config_data = {**config_data, 'deploy': build_config}

        if need_new_app:
            if parsed_args.allow_destroy:
                _warn_allow_destroy_no_effect(
                    f'app "{app_name}" does not exist yet, so there is '
                    'nothing to delete.'
                )
            # existing_config is {} when there's no file, so .get('backend')
            # is None (frontend-only) here without a separate existence check.
            self._ensure_app_exists(
                api,
                app_name,
                account_id,
                parsed_globals.region,
                build_config,
                backend_config=backend_request(existing_config.get('backend')),
                parsed_globals=parsed_globals,
                tags=tags,
            )

        # Manually adding 'CREATING' as initial status for a new app
        if need_new_app:
            backend_status = (
                'CREATING'
                if existing_config.get('backend') is not None
                else None
            )
        else:
            backend_status = stored_backend_status(app_dict)
            try:
                backend_status = self._reconcile_existing_backend(
                    api,
                    app_name,
                    cloud_backend_status=backend_status,
                    # existing_config is the parsed amplify.jsonc, so
                    # ``backend`` is read the same way as the create path --
                    # no second disk read.
                    local_backend_config=existing_config.get('backend'),
                    allow_destroy=parsed_args.allow_destroy,
                    skip_confirmation=parsed_args.yes,
                )
            except _BackendDeletionDeclined:
                return self._cancel_declined_deploy(app_name)
        self._fail_if_backend_failed(backend_status)

        # output_directory in the config is relative to the config file's
        # folder, not cwd. Pass that folder so --prebuilt finds the built
        # output next to a --config config in another directory.
        source = resolve_deployment_source(
            parsed_args.prebuilt,
            config_data,
            config_dir=os.path.dirname(parsed_args.config),
        )
        # The app keeps a backend that amplify.jsonc no longer declares (see
        # _reconcile_existing_backend). A prebuilt upload carries migrations
        # only for a declared backend, so say that this one applies none.
        if (
            source.type == 'output'
            and backend_status is not None
            and self._prebuilt_migrations_dir(config_data, config_path) is None
        ):
            self._warn_migrations_left_out(source.value, config_path)

        uploader = SourceUploader(
            api,
            follow_symlinks=parsed_args.follow_symlinks,
            localfs=_localfs.localfs(self._session),
        )
        source_type = (
            'SOURCE_CODE' if source.type == 'source' else 'PREBUILT_ARTIFACT'
        )
        sys.stdout.write(f'{IN_PROGRESS_MARK} Uploading files\n')
        sys.stdout.flush()
        # monotonic, not time(): this is an elapsed duration, so it must
        # not be skewed by a wall-clock adjustment (NTP step, DST) landing
        # mid-upload, which could otherwise print a negative time.
        upload_started = time.monotonic()
        if source.type == 'source':
            upload_id = uploader.upload_source(
                output_directory=self._source_upload_output_dir(
                    config_data, config_path
                ),
                config_path=config_path,
                config_arcname=config_arcname,
                email_templates_dir=templates_dir,
            )
        elif source.type == 'output':
            upload_id = uploader.upload_output_dir(
                source.value,
                config_path,
                migrations_dir=self._prebuilt_migrations_dir(
                    config_data, config_path
                ),
                email_templates_dir=templates_dir,
            )
        elif source.type == 'zip':
            upload_id = uploader.upload_zip(source.value)
        upload_seconds = time.monotonic() - upload_started
        # Skipped symlinks, and any followed out of the upload directory
        # under --follow-symlinks. Printed before the "uploaded" line so it
        # reads as part of the upload step.
        symlink_notice = format_symlink_notice(uploader.symlinks)
        if symlink_notice:
            sys.stdout.flush()
            sys.stderr.write(symlink_notice)
            sys.stderr.flush()
        # Same clock format as every other step line this command prints, so
        # "Files uploaded in 3.4s" sits beside "Built in 1m 04s" rather than
        # spelling out "seconds" on its own.
        sys.stdout.write(
            f'{CHECK_MARK} Files uploaded in {format_elapsed(upload_seconds)}\n'
        )
        sys.stdout.flush()
        deployment_source = {
            'ManualUploadSource': {
                'SourceUploadId': upload_id,
                'SourceType': source_type,
            }
        }

        deployment = _create_deployment(
            api,
            app_name,
            environment,
            deployment_source,
            branch_arn=branch_arn,
            publishable_key_action=(
                'CREATE_NEW' if parsed_args.create_publishable_key else None
            ),
            tags=tags,
        )
        deployment_id = deployment['DeploymentId']
        self._deployment_id = deployment_id

        # ``--logs`` streams the build output instead, so a spinner would be
        # redrawing a line under a scrolling log.
        progress_ticker_enabled = progress_enabled() and not parsed_args.logs
        deployer = AmplifyDeployer(
            api, progress_ticker_enabled=progress_ticker_enabled
        )

        # The deployment details -- and, on a repeat deploy into an
        # already-promoted environment, the environment URL -- are
        # available as soon as the deployment is created (not only on
        # completion), so surface them up front, before any progress
        # output. Read the freshly created deployment for its DomainName;
        # fall back to the CreateDeployment response if that read fails.
        try:
            created = api.get_deployment(app_name, environment, deployment_id)
        except AmplifyError:
            created = deployment
        # Announce the summary up front. On the first deploy into an
        # environment the service has not published the environment URL
        # yet, so a placeholder is shown and ``announced`` is False -- the
        # real URL is announced once the deployment completes below.
        # ``print_deployment_summary`` deliberately withholds a
        # provisional URL here rather than print one that the completion
        # announcement would contradict.
        announced = deployer.print_deployment_summary(
            created,
            app_name,
            environment,
            pending_ok=True,
        )

        # --no-wait: the upload is done and the deployment is created, and
        # the summary is already printed above. Skip the in-progress
        # polling and exit, naming the command that reports the result.
        if parsed_args.no_wait:
            sys.stdout.write(
                deployment_watch_hint(
                    app_name,
                    environment,
                    deployment_id,
                )
            )
            # This deploy set the app up, so it names the agent skill, as
            # create and local init do.
            if need_new_app:
                sys.stdout.write('\n' + agent_skill_tip())
            sys.stdout.flush()
            # Before the backend is ready the deployment names no URL yet,
            # and then this says nothing.
            if backend_status is not None:
                warn_if_backend_url_missing(
                    source,
                    backend_url(created),
                    app_name,
                    environment,
                    branch_arn=branch_arn,
                    archived=uploader.archived,
                )
            self._result = _build_payload(created, None)
            return 0

        streamer = None
        if parsed_args.logs:
            # Resolved through LogGroupResolver rather than formatted
            # inline so the deployment log-group convention lives in
            # exactly one place (logs/logs.py) and cannot drift from what
            # ``amplifygen3 logs get --log-type deployment`` reads.
            target = LogGroupResolver().resolve(
                app_name,
                environment,
                deployment_id,
                'deployment',
            )
            log_group = target.log_group
            log_stream = target.log_stream
            streamer = LogStreamer(
                self._session,
                region_name=parsed_globals.region,
                parsed_globals=parsed_globals,
            )
            streamer.start(log_group, log_stream)

        final_deployment = None
        try:
            # If a usable URL was already announced up front, suppress the
            # waiter's own end-of-deploy summary to avoid printing it
            # twice. Otherwise (first deploy: URL not ready at creation)
            # let the waiter announce the now-resolved URL on success.
            #
            # With --logs, both the up-front summary and any end-of-deploy
            # announcement scroll out of view behind the streamed build
            # output. Suppress the waiter's announcement entirely in that
            # case and reprint the resolved summary once the stream has
            # stopped (below), so the URLs stay the last thing on screen.
            final_deployment = deployer.wait_for_deployment(
                app_name,
                deployment_id,
                environment=parsed_args.env,
                announce_url=not announced and not parsed_args.logs,
            )
        except AmplifyError as e:
            # A source-code deploy runs a server-side build, so point the
            # user at the full build logs on failure. Prebuilt-artifact
            # deploys skip the build entirely, so the hint would be
            # misleading there and is omitted.
            if source_type == 'SOURCE_CODE':
                hint = deployment_logs_hint(
                    app_name, environment, deployment_id
                )
                # pnpm reports a blocked install script as a failed install,
                # and the service carries its output through, naming every
                # package it blocked. That is enough to say exactly what to
                # add and where, instead of only pointing at the logs.
                pnpm_hint = pnpm_ignored_builds_hint(str(e))
                if pnpm_hint:
                    hint = f'{pnpm_hint}\n\n{hint}'
                raise e.with_message(f'{e}\n\n{hint}')
            raise
        finally:
            if streamer is not None:
                # CloudWatch Logs can lag behind the deployment state. Give
                # the streamer up to 30 seconds to print the final "build
                # completed successfully" or "build failed: ..." line before
                # shutting down, so users always see why the build finished.
                streamer.wait_for_sentinel(timeout=8)
                streamer.stop()

        # With --logs the URL summary printed up front is buried under the
        # streamed build output. Now that the stream has been stopped,
        # reprint the resolved summary so the deployment URLs are the final
        # thing the user sees. ``final_deployment`` is only set when the
        # deployment succeeded (the waiter raises on failure), so nothing is
        # printed on a failed build.
        if parsed_args.logs and final_deployment is not None:
            deployer.print_deployment_summary(
                final_deployment,
                app_name,
                environment,
            )

        readiness = report_readiness(
            api,
            app_name,
            environment,
            final_deployment,
            # Every deploy that gets here has a site: a backend with no
            # frontend is refused unless --prebuilt <dir> uploads one.
            visit_url=deployer.visit_url,
            has_backend=backend_status is not None,
            ca_bundle=self._session.get_config_variable('ca_bundle'),
        )
        # A --prebuilt upload carries what the local build inlined, so say
        # when it has no trace of the backend URL the deployment injected:
        # /health answering above does not mean the page can reach it.
        if backend_status is not None:
            warn_if_backend_url_missing(
                source,
                backend_url(final_deployment),
                app_name,
                environment,
                branch_arn=branch_arn,
                archived=uploader.archived,
            )
        execution = migration_step(final_deployment) or {}
        if execution.get('AppliedMigrationNames'):
            warn_security_findings(
                api,
                self._session,
                parsed_globals,
                app_name,
                environment,
                deployment_id,
            )
        # "Deployment succeeded" is not "serving all traffic" on an
        # environment with a gradual rollout: say which rollout holds it
        # back, and name the command that follows it.
        alias = read_leader_alias(
            api,
            app_name,
            environment,
            deployer.leader_alias_name,
        )
        hint = rollout_watch_hint(
            app_name,
            environment,
            final_deployment,
            alias,
        )
        if hint:
            sys.stdout.write(hint)
            sys.stdout.flush()
        elif not deployer.environment_url_is_new:
            # The deployment now serves all traffic in place of an earlier
            # one. A first deploy has its own note about the new URL.
            note_traffic_propagation()
        # This deploy set the app up, so it names the agent skill, as create
        # and local init do.
        if need_new_app:
            sys.stdout.write('\n' + agent_skill_tip())
            sys.stdout.flush()
        self._result = {
            **_build_payload(final_deployment, alias),
            'Readiness': readiness,
        }
        return 0

    @staticmethod
    def _refuse_root_directory_mismatch(app_dict, app_name, root_directory):
        """Raise when --filter names another root than the existing app's.

        RootDirectory is written only at CreateApp (or via
        ``app edit --root-dir``); CreateDeployment carries no build
        config, so a deploy can't change it. The build would run in the
        stored directory, with --filter's config uploaded there, which is
        not the app --filter points at (a root with no build script of its
        own fails the build minutes later). So refuse before anything is
        written or uploaded, and name the ``app edit`` that changes it.
        No-op without --filter or for an app this deploy creates.
        """
        if root_directory is None or app_dict is None:
            return
        # BuildConfig hangs off Web on the GetApp response, so read it
        # through stored_build_config (matching app edit / app get)
        # rather than the top level, or the stored root always reads as
        # unset. Normalised as the upload's layout is, so a stored
        # ``apps/web/`` or ``./apps/web`` is the ``apps/web`` --filter names.
        stored = _normalize_root(
            stored_build_config(app_dict).get('RootDirectory')
        )
        if stored == root_directory:
            return
        where = stored if stored else 'the root of the upload'
        raise ValidationError(
            f'App "{app_name}" builds in {where}, but --filter names '
            f'{root_directory}. A deploy can\'t change an app\'s root '
            'directory, so nothing was deployed. Change it, then deploy '
            'again.',
            hint=(
                f'aws amplifygen3 app edit --app {shlex.quote(app_name)} '
                f'--root-dir {shlex.quote(root_directory)}'
            ),
            code='ROOT_DIRECTORY_MISMATCH',
        )

    @staticmethod
    def _source_upload_output_dir(config_data, config_path):
        """The build output directory, relative to the source upload root.

        Read from the final *config_data* with the same ``deploy`` -> legacy
        ``build`` precedence resolve_deployment_source applies, so a source
        deploy drops exactly the directory a ``--prebuilt`` deploy would have
        uploaded. config_data is authoritative by this point: the new-app,
        fresh-config and backfill paths have all already folded the detected
        block into it, so a project with no amplify.jsonc at all still
        resolves a detected output directory here.

        A source upload is always rooted at cwd, while ``output_directory``
        is relative to the config file's folder -- so under ``--filter
        apps/web`` a configured ``dist`` sits at ``apps/web/dist`` in the
        archive. The folder is taken from *config_path* (which carries the
        filter prefix), not from ``parsed_args.config`` as
        resolve_deployment_source does: that one can ignore the filter
        because ``--filter`` and ``--prebuilt`` are mutually exclusive, but
        the source path cannot.

        Returns None when no output directory is known, leaving the archive
        unchanged.
        """
        for key in ('deploy', 'build'):
            block = (config_data or {}).get(key)
            # A hand-written amplify.jsonc can put anything here. A non-dict
            # ``build`` is not rejected upfront (only ``deploy`` is), so
            # check rather than let .get traceback mid-deploy.
            if not isinstance(block, dict):
                continue
            output_dir = block.get('output_directory')
            if isinstance(output_dir, str) and output_dir:
                return os.path.join(os.path.dirname(config_path), output_dir)
        return None

    @staticmethod
    def _email_templates_dir(config_data, config_path, environment=None):
        """The project's email templates folder for a backend app, or None.

        Only an app with a ``backend`` block sends its auth emails through
        the service. Its templates folder sits beside the config file, where
        ``templates scaffold`` writes it, and is returned whether or not it
        exists: the upload then puts only that folder at the archive root's
        ``email-templates/``, where the service reads it (see
        :meth:`SourceUploader._email_templates_replaced`). The service sets
        the branch's templates to exactly the ``.html`` files there (a folder
        with none keeps the templates already deployed), so a file it would
        refuse fails the deploy here, before anything is uploaded
        (:func:`email_templates.deploy_problems`). Templates without a custom
        SMTP server in ``backend.auth`` are uploaded but not used, so the
        deploy warns (:func:`email_templates.templates_warning`). The root
        block covers every environment; otherwise the environment being
        deployed to counts through its own ``env.<name>`` block, and the
        others are not this deploy's to report.
        """
        if (config_data or {}).get('backend') is None:
            return None
        directory = os.path.join(
            os.path.dirname(config_path), email_templates.TEMPLATES_DIRNAME
        )
        fs = _localfs.localfs()
        if not fs.is_dir(directory):
            return directory
        shown = directory.replace(os.sep, '/')
        try:
            problems = email_templates.deploy_problems(Path(directory))
        except OSError as e:
            raise AmplifyError(
                f'Could not read {shown}/: {e}',
                hint='Check the folder is readable.',
                code='READ_FAILED',
            ) from e
        if problems:
            raise AmplifyError(
                f'The email templates in {shown}/ cannot be deployed, so '
                'nothing was deployed:\n  ' + '\n  '.join(problems),
                hint=(
                    'Fix the files above, then deploy again. Removing the '
                    'folder does not remove the templates already deployed.'
                ),
                code='INVALID_TEMPLATE',
            )
        if any(Path(directory).glob('*.html')):
            sys.stderr.write(
                email_templates.templates_warning(
                    shown,
                    config_data,
                    [environment] if environment else None,
                )
            )
        return directory

    @staticmethod
    def _refuse_output_email_templates(output_dir):
        """Refuse a backend app's prebuilt output that has an ``email-templates/``.

        The service reads a backend's templates from that folder at the
        archive root, which is the output's own root in a prebuilt upload.
        Uploading the output's folder would make its pages the branch's
        templates, and replacing it would drop them from the site.
        """
        folder = os.path.join(output_dir, email_templates.TEMPLATES_DIRNAME)
        if _localfs.localfs().is_dir(folder):
            shown = folder.replace(os.sep, '/')
            raise AmplifyError(
                f'{shown}/ cannot be deployed with a backend: the service '
                'reads its email templates from email-templates/ at the root '
                'of the upload.',
                hint=(
                    f'Rename {shown}/ in the build output. Put the email '
                    'templates in email-templates/ beside amplify.jsonc.'
                ),
                code='INVALID_TEMPLATE',
            )

    @staticmethod
    def _prebuilt_migrations_dir(config_data, config_path):
        """The migrations folder a prebuilt directory upload carries, or None.

        Only an app with a ``backend`` block has migrations. The folder sits
        beside the config file, where ``local init`` scaffolds it, and the
        folder ``deploy.output_directory`` is resolved against. A prebuilt
        upload zips the build output instead, which never contains it.
        """
        if (config_data or {}).get('backend') is None:
            return None
        return os.path.join(os.path.dirname(config_path), MIGRATIONS_DIR)

    @staticmethod
    def _warn_migrations_left_out(output_dir, config_path):
        """Warn that a prebuilt upload leaves the project's migrations out.

        For an app that keeps a backend amplify.jsonc no longer declares.
        Nothing is printed when there is no migrations folder beside the
        config file, or when the output has a ``migrations`` folder of its
        own, which is uploaded with the rest of the output.
        """
        folder = os.path.join(os.path.dirname(config_path), MIGRATIONS_DIR)
        fs = _localfs.localfs()
        if not fs.is_dir(folder) or fs.is_dir(
            os.path.join(output_dir, MIGRATIONS_DIR)
        ):
            return
        sys.stderr.write(
            f'Warning: {folder.replace(os.sep, "/")}/ is not uploaded, '
            'because amplify.jsonc declares no backend, so this deploy '
            'applies none of its migrations. Add the backend block back to '
            'apply them.\n'
        )
        sys.stderr.flush()

    def _offer_adapter_install(
        self, framework, app_dir, skip_prompt, version=None
    ):
        """Offer to install *framework*'s adapter before the build runs.

        Writes what is left to do to stderr and returns None. Nothing here
        fails the deploy: a declined offer, a headless run without
        ``--allow-install``, or a failed install all leave the user with the
        steps and the deploy proceeding, because the build is what actually
        enforces the adapter and the user may know something this does not.

        Silent for a framework with no adapter package and for an app
        already set up.

        *framework* is the framework name, not the ``(name, version)`` pair
        detection produces; *version* is the tuple from that pair. It
        decides which config file and lines the steps name, so a SvelteKit 3
        app is pointed at its Vite config rather than at the
        svelte.config.js that kit 3 refuses to run with.
        """
        commands = adapter_install_commands(framework, app_dir=app_dir)
        if not commands:
            return
        if adapter_is_declared(framework, app_dir=app_dir):
            if not adapter_is_wired(framework, app_dir=app_dir):
                sys.stderr.write(
                    f'\n{adapter_config_step(framework, app_dir, version)}'
                )
                sys.stderr.flush()
            return
        label = CONFIGURED_ADAPTERS[framework]['label']
        if confirm_offer(
            f'This app needs the {label} framework adapter. '
            f'{adapter_install_offer(framework, commands)}?',
            skip=skip_prompt,
        ):
            sys.stderr.write(f'Installing the {label} adapter...\n')
            sys.stderr.flush()
            if install_adapter_package(framework, app_dir=app_dir):
                # Nothing more to say for an app already wired, such as a
                # SolidStart template with its Nitro plugin, or an adapter
                # with nothing to set.
                if not adapter_is_wired(framework, app_dir=app_dir):
                    sys.stderr.write(
                        f'\n{adapter_config_step(framework, app_dir, version)}'
                    )
                    sys.stderr.flush()
                return
        sys.stderr.write(
            f'\n{adapter_setup_steps(framework, app_dir, version=version)}'
        )
        sys.stderr.flush()

    def _select_build_config(
        self,
        configured_deploy,
        root_directory,
        filter_arg,
        need_new_app,
        need_fresh_config,
        need_deploy_block,
        prebuilt_frontend_only=False,
    ):
        """Return ``(BuildConfig, framework)`` for this deploy.

        A full ``deploy`` block in amplify.jsonc is authoritative and sent to
        CreateApp, with any build setting it leaves out filled in from
        detection (a legacy ``build`` block is not a BuildConfig, so it
        doesn't qualify). Otherwise the framework is detected -- but only
        when something needs it (a fresh file, a missing block, or a new
        app), so the common path stays quiet. The BuildConfig is ``None``
        when the frontend is a --prebuilt upload of a backend app with no
        build. With --filter, RootDirectory is
        added so the server builds inside the app subdirectory. A copy is
        returned rather than mutating the shared ``configured_deploy``.

        The detected framework is returned alongside so the caller can offer
        to install its adapter, as the ``(name, version)`` pair
        :func:`resolve_build_config` produces -- not the name alone. It is
        ``None`` on every path that did not detect one, including an
        authoritative ``deploy`` block.
        """
        if prebuilt_frontend_only:
            return None, None
        build_config = None
        framework = None
        if need_new_app and configured_deploy:
            build_config = complete_build_config(configured_deploy, filter_arg)
        elif need_fresh_config or need_deploy_block or need_new_app:
            build_config, framework = resolve_build_config(filter_arg or '.')

        if root_directory is not None and build_config is not None:
            build_config = {**build_config, 'root_directory': root_directory}
        return build_config, framework

    def _check_branch_target(
        self,
        api,
        app_name,
        environment,
        app_dict,
        branch_name,
    ):
        """Raise unless ``--branch-arn`` names a branch that exists.

        Only an app with a backend has branches, and a deploy with
        ``--branch-arn`` never creates one: an app that does not exist
        yet, or has no backend yet, has no branch to name. This runs
        before the deploy would create the app or add its backend.
        """
        if app_dict is None:
            raise ValidationError(
                f'App "{app_name}" does not exist yet, so it has no '
                'branch for --branch-arn to name. Deploy without '
                '--branch-arn first.'
            )
        if stored_backend_status(app_dict) is None:
            raise ValidationError(
                f'App "{app_name}" has no backend, so it has no branch '
                'for --branch-arn to name. Deploy without --branch-arn.'
            )
        _check_branch_exists(api, app_name, environment, branch_name)

    def _ensure_app_exists(
        self,
        api,
        app_name,
        account_id,
        region_name,
        build_config,
        backend_config=None,
        parsed_globals=None,
        tags=None,
    ):
        """Create the app when the account has none by that name.

        Deploy is a create-if-absent operation: an app the caller named
        but that does not exist yet is provisioned inline rather than
        being turned into a question or an error. This runs only when
        ``api.get_app`` already returned ``None``, so it never
        touches an existing app.

        This step asks nothing itself. The one question before it is
        :meth:`_confirm_inferred_app_name`, asked only when there is no
        config file and no ``--app``; headless, that one fails unless
        ``--yes`` is passed. A named app (``--app`` or the config's
        ``name``) is created without a question in every session, since
        ``base._enable_ci_for_agentic_caller`` defaults ``CI=true`` for
        agentic callers and a CI-only error here would stop an agent-driven
        deploy from ever provisioning a new app.

        The trade-off is that a typo in ``--app`` (or in the resolved
        ``amplify.jsonc`` name) provisions a new app plus its IAM roles
        instead of stopping to ask. The creation is announced on stdout so
        it is at least visible in the output.

        ``backend_config`` is the app-level ``Backend`` request for the
        caller's ``amplify.jsonc`` (``config.backend_request``; None when
        there is no file or no ``backend`` section), the same one
        ``app create`` sends.

        ``tags`` is ``--tags``, already checked by ``validate_tags``. They
        go on the new app and its IAM roles as they do for ``app create
        --tags``, and the service also puts them on the two environments it
        creates with the app.
        """
        sys.stdout.write(
            f'{IN_PROGRESS_MARK} App "{app_name}" not found in '
            f'account {account_id}; creating it...\n'
        )
        sys.stdout.flush()

        # Provision the per-environment IAM roles the service requires.
        # CreateApp requires DefaultEnvironmentsConfiguration with exactly
        # two entries (production + preview), each carrying the execution
        # role ARN the runtime assumes. This mirrors what
        # ``aws amplifygen3 create`` does during full provisioning.
        sys.stdout.write(
            f'{IN_PROGRESS_MARK} Creating IAM roles for "{app_name}"...\n'
        )
        sys.stdout.flush()
        role_arns = create_iam_roles(
            self._session,
            app_name,
            region_name=region_name,
            account_id=account_id,
            parsed_globals=parsed_globals,
            tags=tags,
        )

        # The roles exist only for this app, so a failed CreateApp (or a
        # Ctrl-C during it) would orphan them; delete them, as app create
        # does, before the error propagates.
        try:
            api.create_app(
                app_name,
                role_arns=role_arns,
                build_config=build_config,
                backend_config=backend_config,
                tags=tags,
            )
        except BaseException:
            for role_info in role_arns:
                try:
                    delete_iam_role_for_env(
                        self._session,
                        role_info['role_name'],
                        region_name=region_name,
                        parsed_globals=parsed_globals,
                    )
                except Exception:
                    sys.stderr.write(
                        f"Warning: could not delete IAM role "
                        f"{role_info['role_name']} after the failure. Delete "
                        f"it with: aws iam delete-role --role-name "
                        f"{role_info['role_name']}\n"
                    )
            raise

    def _reconcile_existing_backend(
        self,
        api,
        app_name,
        *,
        cloud_backend_status,
        local_backend_config,
        allow_destroy,
        skip_confirmation=False,
    ):
        """Reconcile an existing app's backend with amplify.jsonc.

        Runs only on the existing-app deploy path. ``cloud_backend_status``
        is ``GetApp``'s ``Backend.Status`` (``None`` when the app has
        no backend); ``local_backend_config`` is the ``backend`` section
        from amplify.jsonc (``None`` when the file declares none). There are
        two drift cases:

          * cloud has none, file declares one -> add the backend via
            UpdateApp, on the same terms as a create-time backend. Returns
            ``'CREATING'``, mirroring the value the new-app path reports
            for a backend it just asked for.
          * cloud has one, file declares none -> this is a destructive
            removal, so it only happens when ``allow_destroy`` is set and
            the user confirms (or ``skip_confirmation`` is set) after seeing
            which environments lose their data. DeleteBackendFromApp then
            tears the backend down and ``None`` is returned. A declined
            confirmation raises :class:`_BackendDeletionDeclined` before any
            delete call, so the caller can cancel the whole deploy. Without
            the flag, the deploy proceeds normally and the backend is left
            in place (status unchanged), with a note on stderr so the
            ignored drift is visible.

        In every case where ``allow_destroy`` is set but there is nothing to
        delete, a note on stderr says the flag had no effect and why, so the
        flag is never silently ignored. Any other case (both present, both
        absent) is a no-op and the status is returned unchanged.
        """
        if cloud_backend_status is None:
            if local_backend_config is not None:
                if allow_destroy:
                    _warn_allow_destroy_no_effect(
                        f'app "{app_name}" has no backend yet; this deploy '
                        'creates one from amplify.jsonc, so there is nothing '
                        'to delete.'
                    )
                sys.stdout.write(
                    f'{IN_PROGRESS_MARK} App "{app_name}" has no backend; '
                    f'creating it from amplify.jsonc...\n'
                )
                sys.stdout.flush()
                api.update_app(
                    app_name,
                    backend_config=backend_request(local_backend_config),
                )
                return 'CREATING'
            if allow_destroy:
                _warn_allow_destroy_no_effect(
                    f'app "{app_name}" has no backend, so there is nothing '
                    'to delete.'
                )
            return cloud_backend_status

        # Cloud app already has a backend.
        if local_backend_config is None:
            if allow_destroy:
                self._confirm_backend_deletion(
                    api,
                    app_name,
                    skip=skip_confirmation,
                )
                sys.stdout.write(
                    f'{IN_PROGRESS_MARK} amplify.jsonc declares no backend; '
                    f'deleting the backend from app "{app_name}"...\n'
                )
                sys.stdout.flush()
                api.delete_backend_from_app(app_name)
                return None
            sys.stderr.write(
                f'Warning: app "{app_name}" has a backend but '
                'amplify.jsonc declares none. Pass --allow-destroy to delete '
                'the backend; leaving it in place for this deploy.\n'
            )
        elif allow_destroy:
            _warn_allow_destroy_no_effect(
                'amplify.jsonc still declares a backend, so nothing will be '
                'deleted. The flag deletes the backend only when '
                'amplify.jsonc no longer declares one. Deploy does not apply '
                'edits to the backend block\'s settings to an existing '
                'backend either.'
            )
        return cloud_backend_status

    def _confirm_backend_deletion(self, api, app_name, *, skip):
        """List what deleting the backend destroys, then confirm.

        The deletion is app-wide: every environment's database and sign-in
        users go, production included, whatever ``--env`` targets. The
        environments are named so that is explicit; a failure to list them
        falls back to "every environment" rather than dropping the warning.
        Raises :class:`_BackendDeletionDeclined` when the user declines;
        CI mode without ``--yes`` raises ``ValidationError`` (RC 252) from
        :func:`confirm_deletion` before anything is deleted.
        """
        try:
            env_names = sorted(
                env['EnvironmentName']
                for env in api.list_environments(app_name)
                if env.get('EnvironmentName')
            )
        except Exception:
            env_names = None

        lines = [
            f'--allow-destroy will delete the backend of app "{app_name}". '
            'This deletes, for every environment of the app (whatever '
            '--env says):',
        ]
        if env_names:
            for name in env_names:
                label = ' (production)' if name == 'production' else ''
                lines.append(
                    f'  - {name}{label}: its database and sign-in users'
                )
        else:
            unread = (
                ' (the list of environments could not be read)'
                if env_names is None
                else ''
            )
            lines.append(
                f'  - every environment, production included{unread}: its '
                'database and sign-in users'
            )
        lines.append(
            'This cannot be undone. The deploy then continues without a '
            'backend.'
        )
        sys.stderr.write('\n'.join(lines) + '\n')
        sys.stderr.flush()

        if not confirm_deletion(
            f'Delete the backend of app "{app_name}" and all of its data?',
            skip=skip,
        ):
            raise _BackendDeletionDeclined()

    def _confirm_inferred_app_name(
        self,
        app_name,
        name_source,
        project_dir,
        new_app,
        config_path,
        *,
        skip,
    ):
        """Confirm deploying to ``app_name``, naming where it came from.

        Only for a deploy with no config file and no ``--app``, whose name
        :func:`resolve_app_name_and_source` read from package.json or the
        directory name. ``skip`` is ``--yes``, which confirms without
        asking. Otherwise a bare Enter accepts and EOF declines.

        Headless (``CI`` set) there is nobody to answer, so without
        ``--yes`` this raises :class:`ValidationError` naming ``--app`` and
        ``--yes`` rather than deploying to a guessed name. That includes
        agentic callers, which run with ``CI=true`` (see
        ``base._enable_ci_for_agentic_caller``): the error tells the agent
        what to pass.

        The answer is not followed by a blank line, so the cancel message
        or the first deploy step comes straight after it.
        """
        if skip:
            return True
        source = _inferred_name_source(name_source, project_dir)
        if is_headless():
            new_app_note = (
                f' App "{app_name}" does not exist yet, so the deploy would '
                'create it.'
                if new_app
                else ''
            )
            raise ValidationError(
                f'Not deploying to app "{app_name}": with no {config_path} '
                f'and no --app, its name is taken from {source}, and a '
                'headless session (CI is set) cannot ask you to confirm '
                f'it.{new_app_note} Nothing was deployed.',
                hint=(
                    f'Pass --app {app_name} or --yes/-y to deploy to it, or '
                    '--app <name> to deploy to another app.'
                ),
                code='APP_NAME_NOT_CONFIRMED',
            )
        explanation = f'App name is taken from {source}.'
        if new_app:
            explanation = (
                f'App "{app_name}" does not exist yet, so this deploy '
                f'creates it. {explanation}'
            )
        return confirm_offer(
            f'{explanation}\n\nDeploy to app "{app_name}"?',
            skip=False,
            blank_line_after=False,
        )

    def _cancel_unconfirmed_app_name(self, app_name, config_path):
        message = (
            f'Deploy cancelled: nothing was deployed to app "{app_name}". '
            f'To deploy to another app, pass --app or set "name" in '
            f'{config_path}.'
        )
        sys.stdout.write(message + '\n')
        sys.stdout.flush()
        self._result = {
            'AppName': app_name,
            'Deployed': False,
            'Message': message,
        }
        return 0

    def _cancel_declined_deploy(self, app_name):
        message = (
            f'Deploy cancelled: the backend of app "{app_name}" was not '
            'deleted and nothing was deployed.'
        )
        sys.stdout.write(message + '\n')
        sys.stdout.flush()
        self._result = {
            'AppName': app_name,
            'Deployed': False,
            'BackendDeleted': False,
            'Message': message,
        }
        return 0

    def _fail_if_backend_failed(self, initial_status):
        """Raise if the app's backend cannot accept a deployment.

        ``initial_status`` is the backend ``Status`` from ``GetApp``,
        ``None`` for a frontend-only app. Only the states in
        ``BACKEND_FAILURE`` (``PAUSED`` / ``DELETING``) block the deploy;
        any other status is fine, since the service applies the
        deployment once the backend is ready.

        ``PAUSED`` is the ordinary resting state of a backend nobody has
        touched for a while, not damage, and it is recoverable in one
        command -- so the error names that command. Without the hint the
        status alone reads as a dead end, which is how it read before
        ``backend resume`` existed.
        """
        if initial_status is None:
            return
        status = initial_status.upper()
        if status in BACKEND_FAILURE:
            raise AmplifyError(
                f'Deployment failed. Backend status: {initial_status}',
                hint=(
                    "Resume it with 'aws amplifygen3 backend resume', wait "
                    "for 'aws amplifygen3 app get' to report READY, then "
                    'deploy again.'
                )
                if status == 'PAUSED'
                else None,
            )


class DeploymentCommand(AmplifyGroupCommand):
    NAME = 'deployment'
    DESCRIPTION = (
        'Manage the deployments of an Amplify app. Every deploy creates '
        'a new deployment, which you can list, inspect, and switch '
        'between.\n'
    )
    SUBCOMMANDS = [
        {'name': 'create', 'command_class': DeployCommand},
        {'name': 'list', 'command_class': DeploymentListCommand},
        {'name': 'get', 'command_class': DeploymentGetCommand},
        {'name': 'abort', 'command_class': DeploymentAbortCommand},
        {'name': 'promote', 'command_class': DeploymentPromoteCommand},
        {'name': 'disable', 'command_class': DeploymentDisableCommand},
        {'name': 'authorize', 'command_class': DeploymentAuthorizeCommand},
    ]
