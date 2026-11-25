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
"""``aws amplifygen3 env edit`` -- edit per-environment settings.

Edits one or more settings via ``UpdateEnvironment``. Supported flags
map to real fields on ``UpdateEnvironmentRequest``:

  * ``--role-arn``       -> ``EnvironmentRoleArn``
  * ``--auto-promote``   -> ``Web.EnvironmentAliasConfig.RoutingMode``
  * ``--skew-protection`` -> ``Web.SkewProtectionConfig.Status``
  * ``--role-permissions-mode`` -> ``EnvironmentRolePermissionMode``
  * ``--firewall-log-scope`` -> ``WafLogConfigs[0].{CloudWatchLogsConfig,
    S3Config}.Scope`` for whichever destination(s) also carry a rate in
    the same command (supplied here, or carried forward from the
    environment's existing rate so ``Scope`` has something to attach
    to -- never reported as a rate change when only carried forward)
  * ``--database-log-cwl-sampling-rate`` / ``--database-log-s3-sampling-rate``
    -> ``Backend.DatabaseLogConfig.{CloudWatchLogsConfig,S3Config}``
    ``.{Status,SamplingRate}``; 0 turns the destination off, as for the
    access and firewall log rates
  * ``--access-log-s3-bucket`` / ``--firewall-log-s3-bucket`` /
    ``--database-log-s3-bucket`` / ``--managed-bucket`` -> ``BucketArn``
    on each log type's ``S3Config``, picked by :mod:`logs.s3_buckets`
    exactly as ``logs-config edit`` picks it
  * ``--auth-config`` -> ``Backend.Auth``, the environment's auth
    settings. The flag names a JSONC file holding the same object as
    ``backend.auth`` in ``amplify.jsonc``; its comments are stripped and the
    document is sent as a JSON string, since the service parses
    ``Auth`` strictly
  * ``--backup-retention-days`` / ``--max-backend-capacity-units``
    -> ``Backend.Database.{BackupRetentionDays,
    MaxBackendCapacityUnits}``, the environment's backend database
    settings

All of these share the one ``Backend`` block. The service keeps
whichever of ``Auth`` and ``Database`` a request leaves out, so each is
sent only when one of its flags is given. A sent ``Database`` replaces
the stored one whole, so the database flags need a read-modify-write
(``_resolve_backend_config``) that carries forward the setting the
caller did not name; an omitted member would reset to the plan's.
  * ``--git-branch``     -> ``SourceConfig.GitSource.BranchMatchPatterns``
    (repeatable; ``""`` clears via ``SourceConfig.NoSource``)
  * ``--deploy-on-push`` / ``--deploy-on-pull-request`` /
    ``--deploy-on-fork-pull-request`` -> ``SourceConfig.GitSource.
    DeploymentTriggerEvents``, sent as a whole set, so untouched
    triggers are carried forward rather than omitted. An edit that names
    no trigger sends none: ``--git-branch`` alone sends only
    ``BranchMatchPatterns``

Rename (``--name``) is not supported -- the field doesn't exist on the
wire. Git branch tracking is per-environment and the wire's
``GitSource`` union member is replaced wholesale on every write, so the
git flags need a read-modify-write (``_resolve_git_source``): it
confirms the app is git-connected and carries forward whichever
patterns/triggers the caller didn't touch, before the single
``UpdateEnvironment`` call -- so a disconnected app fails without
partially applying the rest of the edit.

With no setting flags: CI mode raises a usage error (nothing to update,
no way to prompt); otherwise an interactive flow (``_run_interactive``)
shows every editable setting with its current value, lets the user pick
which to change via an arrow-key menu, prompts per field, then rejoins
the same validate -> resolve-git -> wire call -> summary path as the
flag-driven case.
"""

import json
import sys
from collections import OrderedDict
from pathlib import Path

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import (
    ROLE_PERMISSIONS_MODE_HELP,
    AmplifyApiClient,
    normalize_role_permissions_mode,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.env.utils import (
    _MAX_BRANCH_PATTERNS,
    _SETTING_DISPLAY_KEYS,
    SERVICE_TO_FIREWALL_LOG_SCOPE,
    SERVICE_TO_ROLLOUT_PRESET,
    FIREWALL_LOG_SCOPE_TO_SERVICE,
    PREVIEW_ENV,
    ROLLOUT_PRESETS,
    _app_tracks_git,
    _build_app_config_args,
    _resolve_app_or_exit,
    _validate_git_branch_patterns,
    render_settings_summary,
    settings_document,
    validate_role_arn,
    validate_rollout_target,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    SelectionCancelled,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.logs.logs import (
    DATABASE_LOG_GATE_HELP,
    _environment_body,
    database_log_rate,
)
from awscli.customizations.amplifygen3.logs.s3_buckets import (
    S3_BUCKET_KEYS,
    ManagedLogBuckets,
    apply_bucket_kwargs,
    build_s3_bucket_args,
    collect_s3_bucket_flags,
    command_partition,
    normalize_s3_bucket_flags,
    prompt_for_buckets,
)
from awscli.customizations.amplifygen3.local._auth_config import (
    app_name_warning,
    load_auth_config,
    validate_auth_config,
)
from awscli.customizations.amplifygen3.app.utils import (
    _is_ci_mode,
    stored_backend_status,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.output import (
    progress_to_stderr,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.prompts import select


def _validate_sampling_rate(value, flag_name):
    """Coerce a sampling-rate string to an int in [0, 100], or raise
    :class:`ValidationError` naming the offending flag.
    """
    display_flag = '--' + flag_name.replace('_', '-')
    try:
        rate = int(value)
    except (TypeError, ValueError):
        raise ValidationError(
            f'{display_flag} must be an integer between 0 and 100 '
            f"(got '{value}')."
        )
    if not 0 <= rate <= 100:
        raise ValidationError(
            f'{display_flag} must be between 0 and 100 (got {rate}).'
        )
    return rate


# AuthConfigDocument's length bounds. '{}' is 2 characters, so the
# minimum is exactly "an empty JSON object" -- the deliberate reset to
# the backend's defaults.
#: ``CookieMaxAgeSeconds`` bounds from the service model.
_SKEW_COOKIE_MAX_AGE_RANGE = (0, 604800)

_AUTH_CONFIG_MIN_LEN = 2
_AUTH_CONFIG_MAX_LEN = 32768


def _validate_auth_config_path(value):
    """Check that ``--auth-config`` names a readable, schema-valid auth
    config file, and return its path as a string.

    Validation runs before any write so an invalid document fails
    without the rest of the edit partially applying. The checks are the
    bundled copy of the service's ``AuthConfiguration`` JSON Schema, the same
    one ``aws amplifygen3 local run`` applies, so a config that boots
    locally is not rejected here. The service re-checks the
    document against its own copy, and additionally resolves every
    ``${env:NAME}`` reference against the environment's variables,
    requiring each to be scope ``BACKEND`` and type ``SENSITIVE``
    (``aws amplifygen3 var set NAME --secret --scope BACKEND``). Those
    live only in the service, so a missing or wrongly scoped variable
    surfaces as its error rather than as a local one.
    """
    path = Path(value).expanduser()
    if not path.is_file():
        raise ValidationError(
            f'--auth-config: no such file: {path}. Pass the path to an '
            'auth config file: a JSONC object like backend.auth in amplify.jsonc.'
        )
    problems = validate_auth_config(path)
    if problems:
        detail = '\n'.join(f'  - {problem}' for problem in problems)
        raise ValidationError(
            f'--auth-config: {path} is not a valid auth config:\n{detail}'
        )
    # An empty file sets the environment's auth config to the default settings.
    warning = app_name_warning(load_auth_config(path), default_applies=True)
    if warning:
        sys.stderr.write(f'Warning: --auth-config {path} {warning}\n')
        sys.stderr.flush()
    return str(path)


def _read_auth_config_document(value):
    """Read the file at ``value`` into the ``Auth`` document to send.

    Comments are stripped and the result re-serialized compactly: the
    service parses ``Auth`` as strict JSON (no comments, no
    duplicate keys, no trailing content), while the file itself is
    JSONC, holding the same object as ``backend.auth`` in
    ``amplify.jsonc``. An empty or all-comments file yields ``{}``, which
    resets the environment to the backend's default auth settings.
    """
    path = Path(value).expanduser()
    try:
        config = load_auth_config(path)
    except (OSError, ValueError) as e:
        raise ValidationError(f'--auth-config: cannot read {path}: {e}')
    document = json.dumps(config, separators=(',', ':'), ensure_ascii=False)
    if not _AUTH_CONFIG_MIN_LEN <= len(document) <= _AUTH_CONFIG_MAX_LEN:
        raise ValidationError(
            f'--auth-config: {path} is {len(document)} characters once '
            f'comments are stripped, outside the {_AUTH_CONFIG_MIN_LEN} '
            f'to {_AUTH_CONFIG_MAX_LEN} the service accepts.'
        )
    return document


def _auth_config_display(environment):
    """What the interactive picker shows for the current auth config.

    Deliberately not the document: it runs to 32 KB, would not fit one
    row, and names the environment variables holding the backend's
    secrets.
    """
    if not isinstance(environment, dict):
        return None
    stored = environment.get('Backend') or {}
    if not isinstance(stored, dict):
        return None
    return '(set)' if stored.get('Auth') else None


# CLI flag -> DatabaseConfigRequest member under Backend.Database, with
# the member's own bounds from the service model. These are the shape's
# absolute limits: a plan's allowance is lower, and exceeding it fails
# the environment's next deployment rather than this request.
_DATABASE_CONFIG_MEMBERS = OrderedDict(
    [
        ('backup_retention_days', ('BackupRetentionDays', 1, 35)),
        ('max_backend_capacity_units', ('MaxBackendCapacityUnits', 1, 256)),
    ]
)

# How help names the unit of --max-backend-capacity-units: the BCU, the unit
# output shows it and its usage ("BCU-hours this month") in.
CAPACITY_UNIT_HELP = 'backend capacity units (BCUs)'


def _validate_database_config_value(value, flag_name):
    """Coerce a backend database setting to an int within its modeled
    range, or raise :class:`ValidationError` naming the offending flag.
    """
    _, low, high = _DATABASE_CONFIG_MEMBERS[flag_name]
    display_flag = '--' + flag_name.replace('_', '-')
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValidationError(
            f'{display_flag} must be an integer between {low} and {high} '
            f"(got '{value}')."
        )
    if not low <= number <= high:
        raise ValidationError(
            f'{display_flag} must be between {low} and {high} (got {number}).'
        )
    return number


def _existing_git_source(environment):
    """Return the environment's stored ``GitSource``, or an empty dict."""
    if not isinstance(environment, dict):
        return {}
    return (environment.get('SourceConfig') or {}).get('GitSource') or {}


# Where each editable setting lives in a GetEnvironment response,
# mirroring how api.update_environment builds the request. The
# git-branch/deploy-trigger group is excluded -- it isn't part of this
# scalar interactive display.
_FIELD_PATHS = {
    'role_arn': ('EnvironmentRoleArn',),
    'role_permissions_mode': ('EnvironmentRolePermissionMode',),
    'skew_protection': ('Web', 'SkewProtectionConfig', 'Status'),
    'auto_promote': ('Web', 'EnvironmentAliasConfig', 'RoutingMode'),
    'rollout': ('GradualRolloutConfig', 'PresetConfig', 'Preset'),
    'access_log_cwl_sampling_rate': (
        'Web',
        'AccessLogConfig',
        'CloudWatchLogsConfig',
        'SamplingRate',
    ),
    'access_log_s3_sampling_rate': (
        'Web',
        'AccessLogConfig',
        'S3Config',
        'SamplingRate',
    ),
    'firewall_log_cwl_sampling_rate': (
        'WafLogConfigs',
        0,
        'CloudWatchLogsConfig',
        'SamplingRate',
    ),
    'firewall_log_s3_sampling_rate': (
        'WafLogConfigs',
        0,
        'S3Config',
        'SamplingRate',
    ),
    'skew_cookie_max_age': (
        'Web',
        'SkewProtectionConfig',
        'CookieMaxAgeSeconds',
    ),
    'backup_retention_days': (
        'Backend',
        'Database',
        'BackupRetentionDays',
    ),
    'max_backend_capacity_units': (
        'Backend',
        'Database',
        'MaxBackendCapacityUnits',
    ),
    # Scope is modeled per-destination on the wire but presented as one
    # flag here; CloudWatch is read first, falling back to S3 -- see
    # _firewall_log_scope_from_body / _resolve_firewall_log_scope.
}

# The database-log picker fields -> destination. Read through
# ``database_log_rate`` rather than a ``_FIELD_PATHS`` tuple:
# GetEnvironment returns the config under ``Backend.DatabaseLogConfig``,
# which that helper reads (as ``logs_config/get.py`` does), and it shows a
# disabled destination as rate 0, the value that turns it off.
_DATABASE_LOG_FIELDS = {
    'database_log_cwl_sampling_rate': 'CloudWatchLogsConfig',
    'database_log_s3_sampling_rate': 'S3Config',
}


def _read_nested(env, path):
    """Walk ``path`` (keys and/or list indices) into a nested dict,
    returning the value or ``None`` if any level is missing.
    """
    for key in path:
        if isinstance(key, int):
            if not isinstance(env, list) or len(env) <= key:
                return None
            env = env[key]
        else:
            if not isinstance(env, dict):
                return None
            env = env.get(key)
    return env


# Wire enum -> friendly flag word, per field, so the displayed value
# matches the choices offered for editing it. Unmapped values fall
# through unchanged so a future enum member still renders.
_DISPLAY_VALUE_MAPS = {
    'skew_protection': {'ENABLED': 'enable', 'DISABLED': 'disable'},
    'auto_promote': {'AUTO_ROUTE_TO_LATEST': 'enable', 'MANUAL': 'disable'},
    'role_permissions_mode': {'SCOPED': 'scoped', 'FULL': 'full'},
    'rollout': SERVICE_TO_ROLLOUT_PRESET,
}


def _friendly_value(flag, value):
    """Translate a raw response value to its friendly word, or return
    it unchanged for fields with no mapping.
    """
    if value is None:
        return None
    mapping = _DISPLAY_VALUE_MAPS.get(flag)
    if mapping is None:
        return value
    return mapping.get(value, value)


# CLI flag -> DeploymentTriggerEvents member for the deploy-on-* triggers.
_DEPLOY_TRIGGER_EVENTS = {
    'deploy_on_push': 'PUSH',
    'deploy_on_pull_request': 'PULL_REQUEST',
    'deploy_on_fork_pull_request': 'FORK_PULL_REQUEST',
}


def _trigger_option(flag):
    """Return the command-line spelling of a deploy-trigger flag."""
    return '--' + flag.replace('_', '-')


def _tracks_nothing(environment):
    """Whether a GetEnvironment response shows no Git source at all.

    An environment that tracks no branch comes back with no
    ``SourceConfig``: ``GitSource`` is the union's only member and needs
    at least one pattern. Anything else -- stored trigger events, or a
    union member this CLI's model does not know -- is not proof that the
    triggers are off.
    """
    if not isinstance(environment, dict):
        return False
    source = environment.get('SourceConfig')
    if not source:
        return True
    git = source.get('GitSource')
    return (
        set(source) == {'GitSource'}
        and isinstance(git, dict)
        and not git.get('BranchMatchPatterns')
        and not git.get('DeploymentTriggerEvents')
    )


def _join_words(words):
    """Join ``['a', 'b', 'c']`` as ``'a, b and c'``."""
    if len(words) <= 1:
        return ''.join(words)
    return f"{', '.join(words[:-1])} and {words[-1]}"


def _current_git_value(environment, flag):
    """Current value for a per-environment git setting, read from the
    stored ``SourceConfig.GitSource``. ``None`` if there's no git
    source at all (rendered as "(not set)").
    """
    git = _existing_git_source(environment)
    if not git:
        return None
    if flag == 'git_branch':
        patterns = git.get('BranchMatchPatterns') or []
        return ', '.join(patterns) if patterns else None
    events = set(git.get('DeploymentTriggerEvents') or [])
    return 'enable' if _DEPLOY_TRIGGER_EVENTS[flag] in events else 'disable'


def _firewall_log_scope_from_body(environment):
    """Return the environment's current ``--firewall-log-scope``
    friendly word, or ``None`` if no WAF destination has a Scope set.
    CloudWatch is read first, falling back to S3, matching
    ``_resolve_firewall_log_scope``.
    """
    if not isinstance(environment, dict):
        return None
    configs = environment.get('WafLogConfigs') or []
    waf_log = configs[0] if configs else {}
    if not isinstance(waf_log, dict):
        return None
    for destination_key in ('CloudWatchLogsConfig', 'S3Config'):
        destination = waf_log.get(destination_key) or {}
        scope = destination.get('Scope')
        if scope:
            return SERVICE_TO_FIREWALL_LOG_SCOPE.get(scope, scope)
    return None


# Fields whose interactive prompt is a pick-one menu, and their choices.
# Everything else (role_arn, sampling rates, git_branch) is free text.
_INTERACTIVE_CHOICES = {
    'skew_protection': ['enable', 'disable'],
    'auto_promote': ['enable', 'disable'],
    'deploy_on_push': ['enable', 'disable'],
    'deploy_on_pull_request': ['enable', 'disable'],
    'deploy_on_fork_pull_request': ['enable', 'disable'],
    'role_permissions_mode': ['scoped', 'full'],
    'rollout': list(ROLLOUT_PRESETS),
    'firewall_log_scope': list(FIREWALL_LOG_SCOPE_TO_SERVICE),
}


def _prompt_text(prompt):
    """Write a prompt and read one line of typed input, stripped."""
    sys.stdout.write(f'{prompt}: ')
    sys.stdout.flush()
    return input().strip()


class EnvEditCommand(AmplifyBaseCommand):
    NAME = 'edit'
    DESCRIPTION = (
        'Change the settings of one environment: its IAM role and '
        'permissions, how new deployments roll out, log sampling, its '
        'backend auth settings, database size and backup retention, and '
        'which Git branches it deploys from. Pass one or more setting '
        'flags to change them in a single update. With no setting '
        'flags, the command shows the current settings and lets you '
        'pick which to change; in CI (CI=true), where it cannot '
        'prompt, it fails instead.\n'
        '\n'
        'Logs delivered to Amazon S3 need a bucket: name your own with '
        '--access-log-s3-bucket, --firewall-log-s3-bucket or '
        '--database-log-s3-bucket, or pass --managed-bucket to use the '
        "app's managed bucket for each log type: the one its other "
        'environments deliver to, or a new one when none has it yet. '
        'Once an environment has a bucket, it is kept until you name '
        'another.\n'
        '\n'
        'The Git flags (--git-branch, --deploy-on-push, '
        '--deploy-on-pull-request, --deploy-on-fork-pull-request) need '
        'the app to be connected to a Git repository; connect one with '
        '``aws amplifygen3 app edit --git``.'
    )

    # Single source of truth for the zero-flag check and kwargs-forwarding.
    # Only flags that map to real UpdateEnvironmentRequest fields are listed.
    _PER_SETTING_FLAGS = (
        'role_arn',
        'skew_protection',
        'auto_promote',
        'access_log_cwl_sampling_rate',
        'access_log_s3_sampling_rate',
        'firewall_log_cwl_sampling_rate',
        'firewall_log_s3_sampling_rate',
        'firewall_log_scope',
        'database_log_cwl_sampling_rate',
        'database_log_s3_sampling_rate',
        'skew_cookie_max_age',
        'auth_config',
        'backup_retention_days',
        'max_backend_capacity_units',
        'rollout',
        'role_permissions_mode',
        'git_branch',
        'deploy_on_push',
        'deploy_on_pull_request',
        'deploy_on_fork_pull_request',
    )

    # Backend database settings, both landing under Backend.Database,
    # which the wire replaces wholesale, so they share one
    # read-modify-write (see _resolve_backend_config).
    _DATABASE_CONFIG_FLAGS = tuple(_DATABASE_CONFIG_MEMBERS)

    # Everything under Backend that is a stored setting rather than a
    # log config: the database settings plus the auth document.
    _BACKEND_CONFIG_FLAGS = ('auth_config',) + _DATABASE_CONFIG_FLAGS

    # Git branch tracking flags, all landing on the same SourceConfig
    # union member, so they share one resolution path and precondition.
    _DEPLOY_TRIGGER_FLAGS = (
        'deploy_on_push',
        'deploy_on_pull_request',
        'deploy_on_fork_pull_request',
    )
    _GIT_FLAGS = ('git_branch',) + _DEPLOY_TRIGGER_FLAGS

    # Sampling-rate flags share one validation/coercion path: the access
    # and firewall rates, plus the two database log rates.
    _SAMPLING_RATE_FLAGS = (
        'access_log_cwl_sampling_rate',
        'access_log_s3_sampling_rate',
        'firewall_log_cwl_sampling_rate',
        'firewall_log_s3_sampling_rate',
        'database_log_cwl_sampling_rate',
        'database_log_s3_sampling_rate',
    )

    # The two firewall (WAF) rate flags -- named separately since
    # --firewall-log-scope needs to know whether either rode along in
    # the same command (see _resolve_firewall_log_scope).
    _FIREWALL_LOG_RATE_FLAGS = (
        'firewall_log_cwl_sampling_rate',
        'firewall_log_s3_sampling_rate',
    )

    # The S3 bucket flags and --managed-bucket are deliberately not in
    # _PER_SETTING_FLAGS: they are not picker rows (the interactive flow
    # asks for a bucket once a chosen value delivers a log type to S3),
    # and --managed-bucket is a store_true that is never None. They are
    # collected by logs.s3_buckets.collect_s3_bucket_flags instead.

    # render_settings_summary falls back to the raw key when
    # _SETTING_DISPLAY_KEYS has no entry, so this one is substituted
    # locally for the summary only.
    _MODE_FLAG = 'role_permissions_mode'
    _MODE_DISPLAY = 'role-permissions-mode'
    # Set per run by _execute: whether --output / --query asked for a
    # document, and the document to write once the run is over.
    _structured = False
    _document = None

    def _build_arg_table(self):
        arg_table = OrderedDict()

        arg_table['env'] = _ShortAliasArgument(
            name='env',
            short_name='-e',
            help_text=(
                'Environment to edit. Defaults to preview. Shorthand: -e.'
            ),
            default=PREVIEW_ENV,
            required=False,
        )

        arg_table['role-arn'] = CustomArgument(
            name='role-arn',
            help_text=(
                'ARN of the IAM role your app runs as in this environment.'
            ),
            default=None,
            required=False,
        )

        arg_table['skew-protection'] = CustomArgument(
            name='skew-protection',
            help_text=(
                "'enable' or 'disable'. When enabled, a visitor keeps "
                'being served by the deployment their page was loaded '
                'from, so a new deployment does not break pages that '
                'are already open.'
            ),
            choices=['enable', 'disable'],
            default=None,
            required=False,
        )

        arg_table['auto-promote'] = CustomArgument(
            name='auto-promote',
            help_text=(
                "'enable' or 'disable'. When enabled, each new deployment "
                'becomes the active deployment once it succeeds. When '
                'disabled, a new deployment becomes active only after '
                'you run ``aws amplifygen3 deployment promote``.'
            ),
            choices=['enable', 'disable'],
            default=None,
            required=False,
        )

        arg_table['access-log-cwl-sampling-rate'] = CustomArgument(
            name='access-log-cwl-sampling-rate',
            help_text=(
                'Percentage of requests (0 to 100) recorded in the '
                'access logs sent to CloudWatch Logs. 0 turns these '
                'logs off.'
            ),
            default=None,
            required=False,
        )

        arg_table['access-log-s3-sampling-rate'] = CustomArgument(
            name='access-log-s3-sampling-rate',
            help_text=(
                'Percentage of requests (0 to 100) recorded in the '
                'access logs sent to Amazon S3. 0 turns these logs off.'
            ),
            default=None,
            required=False,
        )

        arg_table['firewall-log-cwl-sampling-rate'] = CustomArgument(
            name='firewall-log-cwl-sampling-rate',
            help_text=(
                'Percentage of requests (0 to 100) recorded in the '
                'firewall (AWS WAF) logs sent to CloudWatch Logs. 0 '
                'turns these logs off.'
            ),
            default=None,
            required=False,
        )

        arg_table['firewall-log-s3-sampling-rate'] = CustomArgument(
            name='firewall-log-s3-sampling-rate',
            help_text=(
                'Percentage of requests (0 to 100) recorded in the '
                'firewall (AWS WAF) logs sent to Amazon S3. 0 turns '
                'these logs off.'
            ),
            default=None,
            required=False,
        )

        arg_table['firewall-log-scope'] = CustomArgument(
            name='firewall-log-scope',
            help_text=(
                "Which requests the firewall logs record: "
                "'all-requests' or 'blocked-only'. The environment must "
                'have a firewall log sampling rate, set in this command '
                'or earlier.'
            ),
            choices=list(FIREWALL_LOG_SCOPE_TO_SERVICE),
            default=None,
            required=False,
        )

        arg_table['database-log-cwl-sampling-rate'] = CustomArgument(
            name='database-log-cwl-sampling-rate',
            help_text=(
                "Percentage of the backend's database (Postgres) log "
                'lines (0 to 100) delivered to CloudWatch Logs. 0 turns '
                'these logs off. ' + DATABASE_LOG_GATE_HELP
            ),
            default=None,
            required=False,
        )

        arg_table['database-log-s3-sampling-rate'] = CustomArgument(
            name='database-log-s3-sampling-rate',
            help_text=(
                "Percentage of the backend's database (Postgres) log "
                'lines (0 to 100) delivered to Amazon S3. 0 turns these '
                'logs off. ' + DATABASE_LOG_GATE_HELP
            ),
            default=None,
            required=False,
        )

        arg_table.update(build_s3_bucket_args())

        # Range-checked in _execute so the error names the flag.
        arg_table['skew-cookie-max-age'] = CustomArgument(
            name='skew-cookie-max-age',
            help_text=(
                'How long, in seconds (0 to 604800), a visitor keeps '
                'being served by the deployment their page was loaded '
                'from. Only meaningful with skew protection on. Supply '
                'it together with --skew-protection enable the first '
                'time you turn protection on for an environment that '
                'has no stored value, which the service rejects '
                'otherwise.'
            ),
            default=None,
            required=False,
        )

        arg_table['auth-config'] = CustomArgument(
            name='auth-config',
            help_text=(
                "Path to this environment's auth config file, the "
                'same JSONC object as ``backend.auth`` in ``amplify.jsonc``. The '
                'file is checked against the auth config schema before '
                'anything is sent, and its comments are stripped on the '
                'way. An empty file resets the environment to the '
                "backend's default auth settings. The setting is "
                'stored now and applied by the '
                "environment's next deployment.\n"
                '\n'
                'A secret belongs in a backend environment variable, '
                'referenced from the file as ``${env:NAME}``, never '
                'written in it. The variable has to exist in this '
                'environment already, and be both backend-scoped and '
                'secret, or the service rejects the config: create it '
                'first with ``aws amplifygen3 var set NAME --secret '
                '--scope BACKEND``.'
            ),
            default=None,
            required=False,
        )

        # Range-checked in _execute rather than via argparse, so the
        # error names the flag and its modeled bounds together.
        arg_table['backup-retention-days'] = CustomArgument(
            name='backup-retention-days',
            help_text=(
                'How many days of backups the backend database keeps '
                'in this environment, 1 to 35. Your plan may allow '
                'fewer than 35. Stored now and applied by the '
                "environment's next deployment, which is also when it "
                'starts widening what ``backend restore-window`` '
                'reports.'
            ),
            default=None,
            required=False,
        )

        arg_table['max-backend-capacity-units'] = CustomArgument(
            name='max-backend-capacity-units',
            help_text=(
                'Ceiling the backend database may scale up to in this '
                f'environment, in {CAPACITY_UNIT_HELP}, 1 to 256. '
                "The database's usage is reported in BCU-hours. Your plan "
                'may allow fewer than 256. Stored now and applied by '
                "the environment's next deployment."
            ),
            default=None,
            required=False,
        )

        # choices are the fixed rollout preset catalog; the preview-only
        # guard is a separate semantic check performed in _execute.
        arg_table['rollout'] = CustomArgument(
            name='rollout',
            help_text=(
                'How new deployments take over traffic in this '
                "environment. 'instant' moves all traffic at once. "
                "'canary-10pct-5m', 'canary-10pct-15m', and "
                "'canary-10pct-30m' send 10% of traffic to the new "
                'deployment for 5, 15, or 30 minutes, then the rest. '
                "'linear-10pct-1m', 'linear-10pct-3m', and "
                "'linear-10pct-10m' add 10% of traffic every 1, 3, or "
                "10 minutes. Only 'instant' is allowed on the preview "
                'environment.'
            ),
            choices=list(ROLLOUT_PRESETS),
            default=None,
            required=False,
        )

        # Validated/uppercased in _execute (case-insensitive input)
        # rather than via argparse choices, so 'full' and 'FULL' both work.
        arg_table['role-permissions-mode'] = CustomArgument(
            name='role-permissions-mode',
            help_text=ROLE_PERMISSIONS_MODE_HELP,
            default=None,
            required=False,
        )

        # Repeatable; argument_model is cleared so the appended list
        # passes BasicCommand's schema validation (see
        # multi_env.build_repeatable_env_argument for the same pattern).
        git_branch_arg = CustomArgument(
            name='git-branch',
            help_text=(
                'Branch this environment deploys from, or a pattern '
                'that matches several branches. Repeat the flag for '
                f'more (up to {_MAX_BRANCH_PATTERNS}); the values '
                'replace the current list rather than adding to it. '
                'Pass "" to stop tracking branches.'
            ),
            action='append',
            required=False,
        )
        git_branch_arg.argument_model = None
        arg_table['git-branch'] = git_branch_arg

        arg_table['deploy-on-push'] = CustomArgument(
            name='deploy-on-push',
            help_text=(
                "'enable' or 'disable'. Deploy automatically when "
                'commits are pushed to a tracked branch. To enable it, '
                'the environment must track a branch (--git-branch, in '
                'this command or earlier).'
            ),
            choices=['enable', 'disable'],
            default=None,
            required=False,
        )
        arg_table['deploy-on-pull-request'] = CustomArgument(
            name='deploy-on-pull-request',
            help_text=(
                "'enable' or 'disable'. Build a preview for each pull "
                'request from the same repository that targets a '
                'tracked branch. To enable it, the environment must '
                'track a branch (--git-branch, in this command or '
                'earlier).'
            ),
            choices=['enable', 'disable'],
            default=None,
            required=False,
        )
        arg_table['deploy-on-fork-pull-request'] = CustomArgument(
            name='deploy-on-fork-pull-request',
            help_text=(
                "'enable' or 'disable'. Build a preview for each pull "
                'request from a forked repository that targets a '
                'tracked branch. Because the code comes from outside '
                'your repository, each commit builds only after you run '
                '``aws amplifygen3 deployment authorize``. It takes effect '
                'only while --deploy-on-pull-request is also enabled. To '
                'enable it, the environment must track a branch '
                '(--git-branch, in this command or earlier). An app with a backend '
                "can't enable it, because a fork's code would run "
                "against the backend's databases."
            ),
            choices=['enable', 'disable'],
            default=None,
            required=False,
        )

        arg_table.update(_build_app_config_args())
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        # Under --output the menu, prompts and notes go to stderr, and the
        # one document (settings_document) is written after them.
        self._structured = wants_structured_output(parsed_globals)
        self._document = None
        with progress_to_stderr(parsed_globals):
            rc = self._edit(parsed_args, parsed_globals)
        if self._document is not None:
            self._display_structured(self._document, parsed_globals)
        return rc

    def _edit(self, parsed_args, parsed_globals):
        supplied = {
            flag: getattr(parsed_args, flag)
            for flag in self._PER_SETTING_FLAGS
            if getattr(parsed_args, flag) is not None
        }
        collect_s3_bucket_flags(parsed_args, supplied)

        # No setting flags: CI has nothing to update and no way to
        # prompt, so reject; otherwise open the interactive edit flow.
        if not supplied:
            if _is_ci_mode():
                raise ValidationError(
                    "'aws amplifygen3 env edit' requires at least one of "
                    '--role-arn, --skew-protection, --auto-promote, '
                    '--access-log-cwl-sampling-rate, '
                    '--access-log-s3-sampling-rate, '
                    '--firewall-log-cwl-sampling-rate, '
                    '--firewall-log-s3-sampling-rate, '
                    '--firewall-log-scope, '
                    '--database-log-cwl-sampling-rate, '
                    '--database-log-s3-sampling-rate, '
                    '--access-log-s3-bucket, --firewall-log-s3-bucket, '
                    '--database-log-s3-bucket, --managed-bucket, '
                    '--skew-cookie-max-age, --auth-config, '
                    '--backup-retention-days, '
                    '--max-backend-capacity-units, --rollout, '
                    '--role-permissions-mode, --git-branch, '
                    '--deploy-on-push, --deploy-on-pull-request, '
                    '--deploy-on-fork-pull-request.'
                )
            return self._run_interactive(parsed_args, parsed_globals)

        env_name = parsed_args.env or PREVIEW_ENV

        if 'role_arn' in supplied:
            supplied['role_arn'] = validate_role_arn(supplied['role_arn'])

        if self._MODE_FLAG in supplied:
            supplied[self._MODE_FLAG] = normalize_role_permissions_mode(
                supplied[self._MODE_FLAG]
            )

        for rate_flag in self._SAMPLING_RATE_FLAGS:
            if rate_flag in supplied:
                supplied[rate_flag] = _validate_sampling_rate(
                    supplied[rate_flag], rate_flag
                )
        normalize_s3_bucket_flags(
            supplied,
            command_partition(parsed_globals, self._session),
        )

        self._validate_backend_config_values(supplied)
        self._validate_skew_cookie_max_age(supplied)

        if 'git_branch' in supplied:
            supplied['git_branch'] = _validate_git_branch_patterns(
                supplied['git_branch']
            )
            # Clearing removes the GitSource union member outright, so
            # it cannot carry deploy triggers.
            if not supplied['git_branch'] and any(
                flag in supplied for flag in self._DEPLOY_TRIGGER_FLAGS
            ):
                raise ValidationError(
                    '--git-branch "" stops the environment tracking any '
                    'branch, so it cannot be combined with the '
                    '--deploy-on-* triggers.'
                )

        app_name = _resolve_app_or_exit(parsed_args)

        # Semantic eligibility check, separate from the argparse choices
        # check already run: a non-'instant' preset is rejected only on
        # the preview environment or a preview alias.
        if 'rollout' in supplied:
            validate_rollout_target(supplied['rollout'], env_name)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # Resolve the git branch-tracking settings before the single
        # UpdateEnvironment call, so a disconnected app fails without
        # partially applying the other edits in this invocation.
        #
        # Resolution can add keys to `supplied` (carried-forward patterns
        # and triggers) and remove keys (`disable` triggers that already
        # hold because no branch is tracked). The summary must report
        # only what the user actually asked to change, so the flags they
        # named are captured before resolution and re-intersected after.
        requested_flags = set(supplied)
        already_off = ()
        if any(flag in supplied for flag in self._GIT_FLAGS):
            already_off = self._resolve_git_source(
                api, app_name, env_name, supplied
            )
        if not supplied:
            self._write_triggers_already_off(
                env_name, already_off, nothing_else=True
            )
            self._record_no_changes(env_name, app_name)
            return 0

        # The firewall carry-forward, the database-log carry-forward, and
        # the backend-config read-modify-write all read the same
        # environment, so one GetEnvironment is made lazily and reused by
        # every reader (the interactive path reuses its picker read the
        # same way). Each reader still runs only when it needs the body,
        # so a command that touches none of these makes no read.
        env_body_cache = {}

        def get_env_body():
            if 'body' not in env_body_cache:
                env_body_cache['body'] = _environment_body(
                    api,
                    app_name,
                    env_name,
                )
            return env_body_cache['body']

        # Reads the environment only when neither firewall rate flag was
        # supplied (the case that needs an existing rate to carry forward).
        if 'firewall_log_scope' in supplied:
            needs_waf_read = not any(
                flag in supplied for flag in self._FIREWALL_LOG_RATE_FLAGS
            )
            self._resolve_firewall_log_scope(
                supplied,
                get_env_body() if needs_waf_read else None,
                env_name,
                requested_flags=requested_flags,
            )
        elif any(flag in supplied for flag in self._FIREWALL_LOG_RATE_FLAGS):
            self._carry_forward_firewall_log_scope(supplied, get_env_body())

        # `supplied` keeps the friendly --firewall-log-scope word for the
        # summary below; the wire enum is substituted only in a copy.
        wire_kwargs = dict(supplied)
        if 'firewall_log_scope' in wire_kwargs:
            wire_kwargs['firewall_log_scope'] = FIREWALL_LOG_SCOPE_TO_SERVICE[
                wire_kwargs['firewall_log_scope']
            ]
        self._carry_forward_role_arn(wire_kwargs, get_env_body)
        # Reuse the body if any reader above already fetched it; otherwise
        # pass None so _resolve_backend_config reads only when a database
        # setting actually needs it.
        self._resolve_backend_config(
            api,
            app_name,
            env_name,
            wire_kwargs,
            env_body=env_body_cache.get('body'),
        )
        self._apply_s3_buckets(
            supplied,
            requested_flags,
            wire_kwargs,
            get_env_body,
            ManagedLogBuckets(self._session, parsed_globals, app_name, api),
        )
        api.update_environment(app_name, env_name, **wire_kwargs)

        self._write_summary(env_name, app_name, supplied, requested_flags)
        self._write_fork_needs_pull_request_trigger(
            env_name, app_name, supplied, requested_flags
        )
        if already_off:
            self._write_triggers_already_off(
                env_name, already_off, nothing_else=False
            )
        return 0

    def _run_interactive(self, parsed_args, parsed_globals):
        """Interactive flow when no settable flags are supplied."""
        env_name = parsed_args.env or PREVIEW_ENV

        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        env = api.get_environment(app_name, env_name)
        if not env:
            raise AmplifyResourceNotFoundError(
                f"App '{app_name}' cannot find an environment with name {env_name}"
            )

        sys.stdout.write(f'App: {app_name}    Environment: {env_name}\n')

        # Pick which settings to edit, then map the chosen rows back to
        # flags (preserving _PER_SETTING_FLAGS order, since select returns
        # an unordered set).
        row_to_flag = self._generate_select_rows(env)
        try:
            # Empty selection on enter is accepted (not forced onto the
            # hovered row); cancelling raises SelectionCancelled, caught so
            # both paths land on the same "No changes." result.
            chosen_rows = select(
                'Select settings to edit:',
                list(row_to_flag),
                multi=True,
            )
        except SelectionCancelled:
            chosen_rows = set()
        chosen_flags = [
            flag for row, flag in row_to_flag.items() if row in chosen_rows
        ]
        if not chosen_flags:
            sys.stdout.write('No changes.\n')
            self._record_no_changes(env_name, app_name)
            return 0

        supplied = {
            flag: self._prompt_new_value(flag) for flag in chosen_flags
        }
        self._validate_interactive_values(supplied, env_name)

        # Each log type the chosen values deliver to S3 asks which bucket
        # to use, the menu's answers standing in for the bucket flags.
        # They are bucket choices, not settings the user picked, so the
        # summary lists them through _apply_s3_buckets.
        managed_buckets = ManagedLogBuckets(
            self._session,
            parsed_globals,
            app_name,
            api,
        )
        prompt_for_buckets(
            supplied,
            env,
            managed_buckets,
            select,
            _prompt_text,
        )

        # The git group rides the same read-modify-write as the flag path.
        requested_flags = set(supplied)
        already_off = ()
        if any(flag in supplied for flag in self._GIT_FLAGS):
            already_off = self._resolve_git_source(
                api, app_name, env_name, supplied
            )
        if not supplied:
            self._write_triggers_already_off(
                env_name, already_off, nothing_else=True
            )
            self._record_no_changes(env_name, app_name)
            return 0

        # `env` was already fetched above (to build the picker), so no
        # extra GetEnvironment call is needed here.
        if 'firewall_log_scope' in supplied:
            self._resolve_firewall_log_scope(
                supplied,
                env,
                env_name,
                requested_flags=requested_flags,
            )
        elif any(flag in supplied for flag in self._FIREWALL_LOG_RATE_FLAGS):
            self._carry_forward_firewall_log_scope(supplied, env)

        wire_kwargs = dict(supplied)
        if 'firewall_log_scope' in wire_kwargs:
            wire_kwargs['firewall_log_scope'] = FIREWALL_LOG_SCOPE_TO_SERVICE[
                wire_kwargs['firewall_log_scope']
            ]
        # `env` was read above for the picker, so the role carry-forward
        # and the backend config's read-modify-write ride on it rather
        # than reading again.
        self._carry_forward_role_arn(wire_kwargs, lambda: env)
        self._resolve_backend_config(
            api,
            app_name,
            env_name,
            wire_kwargs,
            env_body=env,
        )
        self._apply_s3_buckets(
            supplied,
            requested_flags,
            wire_kwargs,
            lambda: env,
            managed_buckets,
        )
        api.update_environment(app_name, env_name, **wire_kwargs)
        self._write_summary(env_name, app_name, supplied, requested_flags)
        self._write_fork_needs_pull_request_trigger(
            env_name, app_name, supplied, requested_flags
        )
        if already_off:
            self._write_triggers_already_off(
                env_name, already_off, nothing_else=False
            )
        return 0

    def _prompt_new_value(self, flag):
        """Prompt for a single field's new value: a pick-one menu for
        enum fields, space-separated patterns for ``git_branch``,
        free text otherwise.
        """
        label = _SETTING_DISPLAY_KEYS.get(flag, flag)
        choices = _INTERACTIVE_CHOICES.get(flag)
        if choices is not None:
            return next(iter(select(f'{label}:', choices)))
        if flag == 'git_branch':
            raw = _prompt_text(
                f'{label} (space-separated patterns, empty to stop tracking)'
            )
            return raw.split()
        if flag == 'auth_config':
            return _prompt_text(
                f'{label} (path to an auth config file, e.g., auth.jsonc)'
            )
        return _prompt_text(f'New value for {label}')

    def _validate_interactive_values(self, supplied, env_name):
        """Normalize/validate collected values, mirroring the flag path.

        Enum values already come from a fixed choice list, so only the
        free-text and semantic checks apply here: role ARN shape,
        permission mode case, sampling-rate range, git-branch pattern
        rules, and the rollout preview-only guard.
        """
        if 'role_arn' in supplied:
            supplied['role_arn'] = validate_role_arn(supplied['role_arn'])
        if self._MODE_FLAG in supplied:
            supplied[self._MODE_FLAG] = normalize_role_permissions_mode(
                supplied[self._MODE_FLAG]
            )
        for rate_flag in self._SAMPLING_RATE_FLAGS:
            if rate_flag in supplied:
                supplied[rate_flag] = _validate_sampling_rate(
                    supplied[rate_flag], rate_flag
                )
        self._validate_backend_config_values(supplied)
        self._validate_skew_cookie_max_age(supplied)
        if 'git_branch' in supplied:
            supplied['git_branch'] = _validate_git_branch_patterns(
                supplied['git_branch']
            )
            if not supplied['git_branch'] and any(
                flag in supplied for flag in self._DEPLOY_TRIGGER_FLAGS
            ):
                raise ValidationError(
                    '--git-branch "" stops the environment tracking any '
                    'branch, so it cannot be combined with the '
                    '--deploy-on-* triggers.'
                )
        if 'rollout' in supplied:
            validate_rollout_target(supplied['rollout'], env_name)

    def _record_no_changes(self, env_name, app_name):
        """Under --output, the document of an edit that sent nothing."""
        if self._structured:
            self._document = settings_document(env_name, app_name, {})

    def _write_summary(self, env_name, app_name, supplied, requested_flags):
        """Render the success summary, shared by the flag and
        interactive paths so their output can't drift. Under --output it
        records the document instead, with each value as sent (a branch
        pattern list stays a list).
        """
        if self._structured:
            self._document = settings_document(
                env_name,
                app_name,
                OrderedDict(
                    (
                        self._MODE_DISPLAY
                        if flag == self._MODE_FLAG
                        else flag,
                        value,
                    )
                    for flag, value in supplied.items()
                    if flag in requested_flags
                ),
            )
            return
        summary_changes = OrderedDict(
            (
                self._MODE_DISPLAY if flag == self._MODE_FLAG else flag,
                self._render_summary_value(flag, value),
            )
            for flag, value in supplied.items()
            if flag in requested_flags
        )
        sys.stdout.write(
            render_settings_summary(env_name, app_name, summary_changes)
        )

    def _generate_select_rows(self, env):
        """Build the picker rows and map each back to its flag.

        Returns an ``OrderedDict`` of ``row string -> flag``; each row
        shows a setting and its current value, labels padded to a
        common width.
        """
        width = len(max(_SETTING_DISPLAY_KEYS.values(), key=len)) + 2
        row_to_flag = OrderedDict()
        for flag in self._PER_SETTING_FLAGS:
            label = _SETTING_DISPLAY_KEYS.get(flag, flag)
            if flag in _DATABASE_LOG_FIELDS:
                value = database_log_rate(env, _DATABASE_LOG_FIELDS[flag])
            elif flag in _FIELD_PATHS:
                value = _friendly_value(
                    flag, _read_nested(env, _FIELD_PATHS[flag])
                )
            elif flag == 'firewall_log_scope':
                value = _firewall_log_scope_from_body(env)
            elif flag == 'auth_config':
                value = _auth_config_display(env)
            else:
                value = _current_git_value(env, flag)
            if value is None or value == '':
                value = '(not set)'
            row = f'{(label + ":"):<{width}}{value}'
            row_to_flag[row] = flag

        return row_to_flag

    @staticmethod
    def _carry_forward_firewall_log_scope(supplied, env_body):
        """If a firewall rate was given without ``--firewall-log-scope``,
        send the environment's stored scope back with it.

        A WAF destination sent without ``Scope`` is reset to
        ``ALL_REQUESTS`` by the service, so without this a rate-only
        edit would silently undo a stored ``blocked-only``. Mutates
        ``supplied`` but not ``requested_flags``, so the summary does
        not report a scope change the user never made.
        """
        stored_scope = _firewall_log_scope_from_body(env_body)
        if stored_scope in FIREWALL_LOG_SCOPE_TO_SERVICE:
            supplied['firewall_log_scope'] = stored_scope

    def _resolve_firewall_log_scope(
        self,
        supplied,
        env_body,
        env_name,
        *,
        requested_flags,
    ):
        """If ``--firewall-log-scope`` was given alone, carry forward the
        WAF rate(s) it needs to ride alongside on the wire.

        Both WAF destination shapes require ``Status``, which is only
        sent alongside a ``SamplingRate`` -- ``Scope`` can't be sent on
        its own. When neither rate flag was supplied, the environment's
        existing rate per destination is read from ``env_body`` and
        carried forward unchanged, so Scope changes without silently
        altering a rate the user didn't ask to change.

        Mutates ``supplied`` in place, adding any carried-forward rate
        but NOT adding it to ``requested_flags``, so the summary reports
        the scope change without reporting a rate change the user never
        made. Raises :class:`ValidationError` if the environment has no
        WAF log configuration at all -- Scope would have nothing to
        attach to.
        """
        if any(flag in supplied for flag in self._FIREWALL_LOG_RATE_FLAGS):
            return

        configs = (env_body or {}).get('WafLogConfigs') or []
        waf_log = configs[0] if configs else {}
        if not isinstance(waf_log, dict):
            waf_log = {}
        cwl_rate = (waf_log.get('CloudWatchLogsConfig') or {}).get(
            'SamplingRate'
        )
        s3_rate = (waf_log.get('S3Config') or {}).get('SamplingRate')
        if cwl_rate is None and s3_rate is None:
            raise ValidationError(
                "--firewall-log-scope has no firewall log destination "
                f"to apply to: environment '{env_name}' has no existing "
                'firewall (WAF) log configuration. Supply '
                '--firewall-log-cwl-sampling-rate and/or '
                '--firewall-log-s3-sampling-rate alongside it.'
            )
        if cwl_rate is not None:
            supplied['firewall_log_cwl_sampling_rate'] = cwl_rate
        if s3_rate is not None:
            supplied['firewall_log_s3_sampling_rate'] = s3_rate

    def _validate_skew_cookie_max_age(self, supplied):
        """Coerce ``--skew-cookie-max-age`` to an int in range."""
        if 'skew_cookie_max_age' not in supplied:
            return
        low, high = _SKEW_COOKIE_MAX_AGE_RANGE
        raw = supplied['skew_cookie_max_age']
        try:
            seconds = int(raw)
        except (TypeError, ValueError):
            raise ValidationError(
                f'--skew-cookie-max-age must be an integer between '
                f"{low} and {high} (got '{raw}')."
            )
        if not low <= seconds <= high:
            raise ValidationError(
                f'--skew-cookie-max-age must be between {low} and '
                f'{high} (got {seconds}).'
            )
        supplied['skew_cookie_max_age'] = seconds

    def _validate_backend_config_values(self, supplied):
        """Validate the backend settings flags, shared by the flag and
        interactive paths: the database settings are coerced to ints in
        their modeled ranges, and the auth config file is checked
        against the schema while its path is still what gets reported.
        """
        for flag in self._DATABASE_CONFIG_FLAGS:
            if flag in supplied:
                supplied[flag] = _validate_database_config_value(
                    supplied[flag], flag
                )
        if 'auth_config' in supplied:
            supplied['auth_config'] = _validate_auth_config_path(
                supplied['auth_config']
            )

    @staticmethod
    def _carry_forward_role_arn(wire_kwargs, body_getter):
        """Send the stored role ARN when the mode is set to FULL.

        The service rejects ``EnvironmentRolePermissionMode: FULL``
        unless ``EnvironmentRoleArn`` is in the same request, even when
        the role is not changing. So a mode-only edit reads the
        environment and sends the role it already has. An explicit
        ``--role-arn`` wins and costs no read. Only FULL is covered:
        nothing says SCOPED needs the role, and sending it there would
        change a request that works today.

        The role goes into ``wire_kwargs`` only. ``supplied`` drives the
        summary, which must not say the role changed. An environment
        with no stored role is sent unchanged, so the service's own
        message is what the user sees. ``body_getter`` returns the
        GetEnvironment body and is called only when a read is needed.
        """
        if wire_kwargs.get('role_permissions_mode') != 'FULL':
            return
        if wire_kwargs.get('role_arn'):
            return
        stored = _read_nested(body_getter() or {}, _FIELD_PATHS['role_arn'])
        if stored:
            wire_kwargs['role_arn'] = stored

    @staticmethod
    def _apply_s3_buckets(
        supplied,
        requested_flags,
        wire_kwargs,
        body_getter,
        managed_buckets,
    ):
        """Pick the bucket of every log type the call delivers to S3, the
        same way ``logs-config edit`` does (:mod:`logs.s3_buckets`).

        Runs once ``wire_kwargs`` holds every rate and status the call
        sends, carried-forward ones included. The bucket keys leave
        ``wire_kwargs`` for the ``*_s3_bucket_arn`` kwargs, and in
        ``supplied`` each bucket the user named or had created replaces
        the raw choice as its ARN, reported in the summary.
        """
        rows = apply_bucket_kwargs(
            supplied,
            wire_kwargs,
            body_getter,
            managed_buckets,
        )
        for key in S3_BUCKET_KEYS:
            supplied.pop(key, None)
            requested_flags.discard(key)
        supplied.update(rows)
        requested_flags.update(rows)

    def _resolve_backend_config(
        self,
        api,
        app_name,
        env_name,
        wire_kwargs,
        env_body=None,
    ):
        """Fold the backend flags into the ``Auth`` and ``Database``
        that ``api.update_environment`` sends in ``Backend``.

        ``UpdateEnvironment`` keeps whichever of the two a request
        leaves out, so each is sent only when one of its flags was
        given: an ``--auth-config`` edit carries no ``Database``, and a
        database edit no ``Auth``. That also keeps an edit from sending
        back stored settings the user did not touch, which the service
        would check again (a database setting above a since-lowered
        plan cap would fail an unrelated edit).

        A sent ``Database`` replaces the stored one whole, so a database
        edit reads the environment's ``Backend.Database`` first and
        carries forward every setting the user did not name. What is
        read is what the last Create/UpdateEnvironment stored, so
        carrying it forward reproduces it rather than pinning a default
        the plan may since have changed. An ``--auth-config`` edit needs
        no read: the file names the whole document.

        Mutates ``wire_kwargs``: the per-flag keys are replaced by the
        single ``backend_config`` kwarg, and ``--auth-config``'s path
        becomes the document it names. ``supplied`` keeps the per-flag
        values for the summary. ``env_body`` lets the interactive path
        reuse the read it already made; the flag path passes nothing
        and this reads for itself when a database flag needs it.
        """
        changed = {
            flag: wire_kwargs.pop(flag)
            for flag in self._BACKEND_CONFIG_FLAGS
            if flag in wire_kwargs
        }
        if not changed:
            return

        backend_config = {}
        if 'auth_config' in changed:
            backend_config['Auth'] = _read_auth_config_document(
                changed['auth_config']
            )

        database_changes = {
            _DATABASE_CONFIG_MEMBERS[flag][0]: changed[flag]
            for flag in self._DATABASE_CONFIG_FLAGS
            if flag in changed
        }
        if database_changes:
            if env_body is None:
                env_body = api.get_environment(app_name, env_name)
            stored = _read_nested(env_body, ('Backend', 'Database'))
            database_config = dict(stored) if isinstance(stored, dict) else {}
            database_config.update(database_changes)
            backend_config['Database'] = database_config

        wire_kwargs['backend_config'] = backend_config

    def _resolve_git_source(self, api, app_name, env_name, supplied):
        """Validate the git precondition and fill in the GitSource gaps.

        Mutates ``supplied`` so ``update_environment`` receives a
        complete ``SourceConfig``: the environment's stored patterns and
        untouched triggers are carried forward, since the whole
        ``GitSource`` member is replaced on every write and
        ``BranchMatchPatterns`` is required.

        An app with a backend can't deploy fork pull requests, and
        UpdateEnvironment refuses any request whose trigger set holds
        ``FORK_PULL_REQUEST`` for one. So for such an app, an unnamed fork
        trigger is sent off rather than carried forward: an app created
        with git before the service made that rule still stores it on for
        preview, and the service ignores it there.

        Every failure raises rather than returning a partial result, so
        the environment is never left partially edited:
        :class:`AmplifyResourceNotFoundError` if the app is absent,
        :class:`AmplifyResourceConflictError` if it has no Git repo
        connected, if ``--deploy-on-fork-pull-request enable`` is given
        for an app with a backend, or if the environment tracks no branch
        for a supplied ``enable`` trigger to act on.

        Returns the trigger flags removed from ``supplied`` because they
        already hold: ``disable`` on an environment that tracks no
        branch, which has no ``GitSource`` and so no trigger on
        (``BranchMatchPatterns`` has ``min: 1``). Empty otherwise.
        """
        app_dict = api.get_app(app_name)
        if app_dict is None:
            raise AmplifyResourceNotFoundError(
                f"App '{app_name}' does not exist."
            )
        if not _app_tracks_git(app_dict):
            raise AmplifyResourceConflictError(
                f"App '{app_name}' is not connected to a Git repository, "
                f'so branch tracking cannot be configured. --git-branch, '
                f'--deploy-on-push, --deploy-on-pull-request, and '
                f'--deploy-on-fork-pull-request require '
                f'git-based deploys. No settings were changed.\n'
                "Connect a repository first: 'aws amplifygen3 app edit --git "
                "<repo-url>'"
            )
        app_has_backend = stored_backend_status(app_dict) is not None
        if (
            app_has_backend
            and supplied.get('deploy_on_fork_pull_request') == 'enable'
        ):
            raise AmplifyResourceConflictError(
                f"App '{app_name}' has a backend, so environment "
                f"'{env_name}' can't deploy pull requests from forked "
                "repositories: a fork's code would run against the "
                "backend's databases. No settings were changed.",
                hint=(
                    'Pull requests from branches of the repository itself '
                    'can deploy: --deploy-on-pull-request enable.'
                ),
            )

        # Clearing needs nothing from the current state.
        if supplied.get('git_branch') == []:
            return ()

        environment = api.get_environment(app_name, env_name)
        if not environment:
            # Same guard as _run_interactive: an empty read is a missing
            # environment, never one that tracks no branch.
            raise AmplifyResourceNotFoundError(
                f"App '{app_name}' cannot find an environment with name "
                f'{env_name}'
            )
        existing = _existing_git_source(environment)

        if 'git_branch' not in supplied:
            # Only triggers were supplied: they act on whatever patterns
            # the environment already tracks, so carry those forward.
            patterns = list(existing.get('BranchMatchPatterns') or [])
            if not patterns:
                return self._resolve_triggers_without_branch(
                    app_name, env_name, environment, supplied
                )
            supplied['git_branch'] = patterns

        # A trigger flag makes the request carry DeploymentTriggerEvents, a
        # set sent whole (an event missing from it reads as disabled), so
        # each trigger the user did not name is resolved to an explicit
        # bool from the stored set. With no trigger flag, none is sent: the
        # request holds only the branches, and the stored set is not
        # rewritten from this read, where a concurrent trigger edit that
        # landed since would be undone.
        if not any(flag in supplied for flag in self._DEPLOY_TRIGGER_FLAGS):
            return ()
        stored_events = existing.get('DeploymentTriggerEvents')
        if stored_events is not None:
            stored_events = set(stored_events)
            for flag, event in (
                ('deploy_on_push', 'PUSH'),
                ('deploy_on_pull_request', 'PULL_REQUEST'),
                ('deploy_on_fork_pull_request', 'FORK_PULL_REQUEST'),
            ):
                if flag not in supplied:
                    supplied[flag] = event in stored_events and not (
                        app_has_backend and event == 'FORK_PULL_REQUEST'
                    )
        return ()

    def _resolve_triggers_without_branch(
        self,
        app_name,
        env_name,
        environment,
        supplied,
    ):
        """Handle deploy triggers on an environment that tracks no branch.

        When the environment has no Git source at all, no trigger is on,
        so ``disable`` already holds: those flags are removed from
        ``supplied`` and returned, and the rest of the edit goes ahead.
        ``enable`` has nothing to act on, so any ``enable`` refuses the
        whole edit rather than dropping it and exiting 0 for an edit that
        applied none of what was asked. So does a ``disable`` when the
        response does not prove the triggers are off.
        """
        triggers = [
            flag for flag in self._DEPLOY_TRIGGER_FLAGS if flag in supplied
        ]
        enabled = [flag for flag in triggers if supplied[flag] == 'enable']
        if enabled or not _tracks_nothing(environment):
            trigger_args = ' '.join(
                f'{_trigger_option(flag)} {supplied[flag]}'
                for flag in (enabled or triggers)
            )
            raise AmplifyResourceConflictError(
                f"Environment '{env_name}' does not track any branch, "
                f'so the deploy triggers have nothing to act on. No '
                f'settings were changed.',
                hint=(
                    'Set a branch in the same command, e.g., '
                    f"'aws amplifygen3 env edit --app {app_name} --env "
                    f"{env_name} --git-branch main {trigger_args}'."
                ),
            )
        for flag in triggers:
            del supplied[flag]
        return tuple(triggers)

    @staticmethod
    def _write_fork_needs_pull_request_trigger(
        env_name, app_name, supplied, requested_flags
    ):
        """Say that fork pull requests build nothing while the pull-request
        trigger is off, when this edit turned the fork trigger on.

        The service accepts the fork trigger on its own but checks the
        pull-request trigger first, so the edit would otherwise look like
        it worked. ``supplied`` holds every trigger the request sends: one
        the user did not name was carried forward from the stored set, and
        a trigger absent from it is sent as off. Only the fork trigger the
        user named counts as this edit turning it on, so
        ``requested_flags`` (the flags named before that resolution) gates
        the note: an edit of another setting on an environment that already
        has fork on and pull requests off is not what the note is about.
        """

        def is_on(flag):
            return supplied.get(flag) is True or supplied.get(flag) == 'enable'

        if (
            'deploy_on_fork_pull_request' not in requested_flags
            or not is_on('deploy_on_fork_pull_request')
            or is_on('deploy_on_pull_request')
        ):
            return
        sys.stdout.write(
            f"  Note: --deploy-on-pull-request is not enabled on environment "
            f"'{env_name}', and fork pull requests build only while it is. "
            f"Enable it with 'aws amplifygen3 env edit --app {app_name} "
            f"--env {env_name} --deploy-on-pull-request enable'.\n"
        )

    @staticmethod
    def _write_triggers_already_off(env_name, flags, *, nothing_else):
        """Say why the ``disable`` triggers in ``flags`` changed nothing."""
        names = _join_words([_trigger_option(flag) for flag in flags])
        message = (
            f"Environment '{env_name}' does not track any branch, so "
            f'{names} {"is" if len(flags) == 1 else "are"} already off.'
        )
        if nothing_else:
            sys.stdout.write(f'{message} Nothing to do.\n')
        else:
            sys.stdout.write(f'  Note: {message}\n')

    @staticmethod
    def _render_summary_value(flag, value):
        """Render a supplied value for the success summary. ``git_branch``
        holds a pattern list (empty when cleared); everything else
        renders verbatim.
        """
        if flag == 'git_branch':
            return ', '.join(value) if value else '(cleared)'
        return value
