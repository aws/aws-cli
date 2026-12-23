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
"""Shared helpers for the ``aws amplifygen3 env`` subcommand group.

Used by ``env/create.py``, ``delete.py``, ``edit.py``, ``get.py``, and
``list.py`` so each leaf stays focused on its own orchestration.
"""

import json
import re
from collections import OrderedDict

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ConfigError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    stored_git_source,
)

BUILT_IN_ENVIRONMENTS = frozenset({'preview', 'production'})

# Same set as BUILT_IN_ENVIRONMENTS, kept under this name too so
# `create` (reserved names you cannot create) and `delete` (built-ins
# you cannot delete) can each read whichever name matches their intent.
RESERVED_ENVIRONMENT_NAMES = BUILT_IN_ENVIRONMENTS

PREVIEW_ENV = 'preview'

# Fixed rollout preset catalog, in display order. 'instant' is the
# default/immediate-100%-flip sentinel; every other preset is gradual
# (canary or linear). Non-'instant' presets are rejected only on the
# preview environment and ephemeral preview aliases -- see
# validate_rollout_target.
INSTANT_ROLLOUT = 'instant'
ROLLOUT_PRESETS = (
    'instant',
    'canary-10pct-5m',
    'canary-10pct-15m',
    'canary-10pct-30m',
    'linear-10pct-1m',
    'linear-10pct-3m',
    'linear-10pct-10m',
)

# Friendly preset name -> wire ``RolloutPreset`` enum member. Single
# source of truth: imported directly by the deploy command's per-deploy
# --rollout override so the two surfaces can't drift.
ROLLOUT_PRESET_TO_SERVICE = {
    'instant': 'ALL_AT_ONCE',
    'canary-10pct-5m': 'CANARY_10_PERCENT_5_MINUTES',
    'canary-10pct-15m': 'CANARY_10_PERCENT_15_MINUTES',
    'canary-10pct-30m': 'CANARY_10_PERCENT_30_MINUTES',
    'linear-10pct-1m': 'LINEAR_10_PERCENT_EVERY_1_MINUTE',
    'linear-10pct-3m': 'LINEAR_10_PERCENT_EVERY_3_MINUTES',
    'linear-10pct-10m': 'LINEAR_10_PERCENT_EVERY_10_MINUTES',
}

# Reverse map (service enum -> friendly) for rendering in `env get`.
SERVICE_TO_ROLLOUT_PRESET = {
    v: k for k, v in ROLLOUT_PRESET_TO_SERVICE.items()
}

# Friendly ``--firewall-log-scope`` value -> wire enum. Single source of
# truth shared by `env edit` and `logs-config edit`/`logs-config get`,
# so none of the three can drift from another.
FIREWALL_LOG_SCOPE_TO_SERVICE = {
    'all-requests': 'ALL_REQUESTS',
    'blocked-only': 'BLOCKED_ONLY',
}

# Reverse map (service enum -> friendly) for rendering in `logs-config get`
# and `env edit`'s interactive picker.
SERVICE_TO_FIREWALL_LOG_SCOPE = {
    v: k for k, v in FIREWALL_LOG_SCOPE_TO_SERVICE.items()
}

# Ephemeral preview aliases (e.g. PR previews) are detected by this
# prefix; see _is_preview_env.
PREVIEW_ENV_ALIAS_PREFIX = 'preview-'

# EnvironmentName shape: letters/digits/hyphens, cannot start or end
# with a hyphen, length 1-63.
_ENV_NAME_PATTERN = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$')
_ENV_NAME_MAX_LEN = 63

_ROLE_ARN_PATTERN = re.compile(
    r'^arn:aws:iam::\d{12}:role/[A-Za-z0-9+=,.@_/-]+$'
)

_APP_RESOLUTION_FAILURE_MESSAGE = (
    "Could not resolve app name. Pass --app, run from a "
    "directory with amplify.jsonc, or run 'aws amplifygen3 create' first."
)

# Verbatim service wording so the CLI's local rejection matches what the
# service itself would say.
_RESERVED_ENVIRONMENT_NAME_MESSAGE = (
    "'Production' and 'Preview' are reserved environment names."
)

_SETTING_DISPLAY_KEYS = OrderedDict(
    [
        ('role_arn', 'role-arn'),
        ('name', 'name'),
        ('skew_protection', 'skew-protection'),
        ('auto_promote', 'auto-promote'),
        ('access_control', 'access-control'),
        ('role_permissions_mode', 'role-permissions-mode'),
        ('rollout', 'rollout'),
        ('access_log_cwl_sampling_rate', 'access-log-cwl-sampling-rate'),
        ('access_log_s3_sampling_rate', 'access-log-s3-sampling-rate'),
        ('firewall_log_cwl_sampling_rate', 'firewall-log-cwl-sampling-rate'),
        ('firewall_log_s3_sampling_rate', 'firewall-log-s3-sampling-rate'),
        ('firewall_log_scope', 'firewall-log-scope'),
        ('database_log_cwl_sampling_rate', 'database-log-cwl-sampling-rate'),
        ('database_log_s3_sampling_rate', 'database-log-s3-sampling-rate'),
        # Summary rows only: the bucket flags are not interactive picker rows
        # (see logs.s3_buckets).
        ('access_log_s3_bucket', 'access-log-s3-bucket'),
        ('firewall_log_s3_bucket', 'firewall-log-s3-bucket'),
        ('database_log_s3_bucket', 'database-log-s3-bucket'),
        ('skew_cookie_max_age', 'skew-cookie-max-age'),
        ('auth_config', 'auth-config'),
        ('backup_retention_days', 'backup-retention-days'),
        ('max_backend_capacity_units', 'max-backend-capacity-units'),
        ('git_branch', 'git-branch'),
        ('deploy_on_push', 'deploy-on-push'),
        ('deploy_on_pull_request', 'deploy-on-pull-request'),
        ('deploy_on_fork_pull_request', 'deploy-on-fork-pull-request'),
    ]
)


def validate_environment_name(value, flag_name='--name'):
    """Validate and normalize the ``EnvironmentName`` shape locally.

    Returns the stripped name. Raises :class:`ValidationError` on
    failure, naming ``flag_name`` so the message points at what the
    user actually typed (``--name`` for ``create``, ``--env`` for
    commands that select an existing environment).

    Check order: empty -> too long -> leading/trailing hyphen -> full
    pattern, so the error names the most specific failing constraint.
    """
    stripped = (value or '').strip()
    if not stripped:
        raise ValidationError(f'{flag_name} must be a non-empty string.')
    if len(stripped) > _ENV_NAME_MAX_LEN:
        raise ValidationError(
            f'{flag_name} exceeds the {_ENV_NAME_MAX_LEN}-character limit '
            f'(got {len(stripped)} chars).'
        )
    if stripped.startswith('-') or stripped.endswith('-'):
        raise ValidationError(
            f"{flag_name} must not start or end with a hyphen "
            f"(got '{stripped}')."
        )
    if not _ENV_NAME_PATTERN.match(stripped):
        raise ValidationError(
            f"{flag_name} must contain only letters, digits, and hyphens "
            f"(got '{stripped}')."
        )
    return stripped


def validate_custom_environment_name(value):
    """Validate ``--name`` for a *custom* environment: wraps
    :func:`validate_environment_name` and also rejects names that
    collide with the reserved types (``preview``, ``production``),
    case-insensitively, with the service-verbatim message -- so ``create
    --name Production`` fails locally instead of after a round-trip.
    """
    stripped = validate_environment_name(value)
    if stripped.lower() in RESERVED_ENVIRONMENT_NAMES:
        raise ValidationError(_RESERVED_ENVIRONMENT_NAME_MESSAGE)
    return stripped


# BranchMatchPatterns: list of 1-50 members, each a 1-256 char string.
_MAX_BRANCH_PATTERNS = 50
_MAX_BRANCH_PATTERN_LEN = 256

# A branch-match pattern the service accepts on a custom
# environment: letters, digits, '-', '_', '.' and '/', with an optional
# trailing '*' (prefix match) and an optional leading '!' (exclude). A
# bare '*' matches every branch.
_BRANCH_PATTERN_RE = re.compile(r'!?(?:[A-Za-z0-9._/-]+\*?|\*)')


def _validate_git_branch_patterns(values):
    """Normalize the repeated ``--git-branch`` values into a pattern
    list, or ``[]`` to clear all tracked branches (the empty-string
    sentinel, which cannot be mixed with real patterns).

    Shared by ``env edit`` and ``env create``.
    """
    # A bare string can reach here if the flag is supplied once and
    # argparse's append was bypassed (e.g. a hand-built parsed_args).
    if isinstance(values, str):
        values = [values]

    stripped = [value.strip() for value in values]
    empties = [value for value in stripped if not value]
    if empties and len(empties) != len(stripped):
        raise ValidationError(
            '--git-branch "" clears all tracked branches and cannot be '
            'combined with a branch pattern. Pass either --git-branch "" '
            'on its own, or only non-empty patterns.'
        )
    if empties:
        return []

    patterns = []
    for pattern in stripped:
        if len(pattern) > _MAX_BRANCH_PATTERN_LEN:
            raise ValidationError(
                f'--git-branch patterns must be at most '
                f'{_MAX_BRANCH_PATTERN_LEN} characters '
                f'(got {len(pattern)}).'
            )
        # The supplied set replaces the stored set wholesale, so a repeat
        # of the same pattern is redundant rather than an error.
        if pattern not in patterns:
            patterns.append(pattern)

    if len(patterns) > _MAX_BRANCH_PATTERNS:
        raise ValidationError(
            f'--git-branch accepts at most {_MAX_BRANCH_PATTERNS} '
            f'patterns (got {len(patterns)}).'
        )
    return patterns


def check_branch_pattern_syntax(patterns):
    """Reject a pattern the service would refuse.

    ``env create`` runs this before it creates the environment's IAM
    role, so a typo fails at once instead of after the role is created,
    waited on and deleted again. ``env edit`` has nothing to undo and
    leaves the check to UpdateEnvironment.
    """
    for pattern in patterns:
        if not _BRANCH_PATTERN_RE.fullmatch(pattern):
            raise ValidationError(
                f"--git-branch '{pattern}' is not a valid branch pattern. "
                f'Use letters (a-z, A-Z), numbers (0-9), hyphens (-), '
                f'underscores (_), dots (.) and slashes (/). End it with * '
                f'to match a prefix (release/*), or start it with ! to '
                f'exclude branches (!main).'
            )


def _app_tracks_git(app_dict):
    """Return True when the app has git-based deploys enabled.

    Delegates to :func:`stored_git_source` -- the app-level union's git
    member is ``GitHubSource``/``GitLabSource``, distinct from the
    environment/deployment-level ``GitSource``.
    """
    return bool(stored_git_source(app_dict).get('RepositoryUrl'))


def validate_role_arn(value):
    """Validate an IAM role ARN locally for fast-fail UX. Returns the
    stripped ARN, or raises :class:`ValidationError`.
    """
    stripped = (value or '').strip()
    if not _ROLE_ARN_PATTERN.match(stripped):
        raise ValidationError(
            f"--role-arn must be a valid IAM role ARN (got '{stripped}')."
        )
    return stripped


def _is_preview_env(env_name):
    """Return True when ``env_name`` is the built-in preview env or a
    PR/ephemeral preview alias (detected by the ``preview-`` prefix) --
    the only environments that reject a non-instant rollout preset.
    """
    return env_name == PREVIEW_ENV or env_name.startswith(
        PREVIEW_ENV_ALIAS_PREFIX
    )


def validate_rollout_target(preset, env_name):
    """Enforce the rollout preview-only guard: ``instant`` is always
    accepted; any other preset is rejected on the preview environment
    or a preview alias (production and custom envs accept any preset).

    Returns ``preset`` unchanged on success, or raises
    :class:`ValidationError` -- checked locally, before any wire call.
    """
    if preset != INSTANT_ROLLOUT and _is_preview_env(env_name):
        raise ValidationError(
            f"Gradual rollouts are not supported on the preview "
            f"environment; '{env_name}' cannot set --rollout {preset}."
        )
    return preset


def _resolve_app_or_exit(parsed_args):
    """Resolve the app name or raise :class:`ConfigError`.

    Single defaulting site so every leaf picks up the same fallback
    message. ``ConfigError`` (not ``ValidationError``) because a
    missing/malformed config is a configuration problem, not a
    rejected parameter value.
    """
    app_arg = getattr(parsed_args, 'app', None)
    config = getattr(parsed_args, 'config', None) or 'amplify.jsonc'
    try:
        resolved = resolve_app_name(app_arg, config)
    except AmplifyError as e:
        raise ConfigError(_APP_RESOLUTION_FAILURE_MESSAGE) from e
    if not resolved:
        raise ConfigError(_APP_RESOLUTION_FAILURE_MESSAGE)
    return resolved


def _build_env_arg_table(*, help_text, default=PREVIEW_ENV):
    """Return the ``-e``/``--env`` arg-table fragment, used by leaves
    that target an existing environment (``get``, ``delete``, ``edit``).
    ``--name`` is reserved for ``create``, which names a new one.
    """
    arg_table = OrderedDict()
    arg_table['env'] = _ShortAliasArgument(
        name='env',
        short_name='-e',
        help_text=help_text,
        default=default,
        required=False,
    )
    return arg_table


def _build_name_arg_table(*, required, help_text):
    """Return the ``-n``/``--name`` arg-table fragment, used only by
    ``create`` (the value names the environment being created).
    """
    arg_table = OrderedDict()
    arg_table['name'] = _ShortAliasArgument(
        name='name',
        short_name='-n',
        help_text=help_text,
        required=required,
    )
    return arg_table


def _build_app_config_args():
    """Return the shared ``-a``/``--app`` and ``-c``/``--config``
    arg-table fragment used by every leaf.
    """
    arg_table = OrderedDict()
    arg_table['app'] = _ShortAliasArgument(
        name='app',
        short_name='-a',
        required=False,
        help_text=(
            'App name. If omitted, the name is read from the config '
            'file (amplify.jsonc by default, see --config), then '
            'package.json in the current directory, then the current '
            'directory name. Shorthand: -a.'
        ),
    )
    arg_table['config'] = _ShortAliasArgument(
        name='config',
        short_name='-c',
        required=False,
        help_text=(
            'Path to the configuration file to read the app name from '
            'when --app is not passed. Defaults to amplify.jsonc in the '
            'current directory. Shorthand: -c.'
        ),
    )
    return arg_table


def render_settings_summary(env_name, app_name, applied_changes):
    """Format the multi-flag ``edit`` success summary.

    ``applied_changes`` is an :class:`~collections.OrderedDict` of
    ``setting_label -> value``; its iteration order determines the
    bullet order, so output is deterministic with respect to the flags
    passed. Labels are mapped to display keys via
    ``_SETTING_DISPLAY_KEYS``. Returns the full string, newline-terminated.
    """
    display_pairs = []
    for label, value in applied_changes.items():
        display_label = _SETTING_DISPLAY_KEYS.get(label, label)
        display_pairs.append((display_label, value))

    if display_pairs:
        max_label_width = max(len(label) for label, _ in display_pairs)
    else:
        max_label_width = 0

    lines = [
        f"{CHECK_MARK} Updated environment '{env_name}' in app '{app_name}'",
    ]
    for label, value in display_pairs:
        padded_label = f'{label}:'.ljust(max_label_width + 2)
        lines.append(f'  \u2022 {padded_label}{value}')

    return '\n'.join(lines) + '\n'


def settings_document(env_name, app_name, applied_changes):
    """The ``--output`` / ``--query`` form of
    :func:`render_settings_summary`, for ``env edit`` and ``logs-config
    edit``.

    ``Changes`` maps each setting to the value sent, keyed by its option
    name (``auto-promote``, ``access-log-cwl-sampling-rate``), the
    labels the text summary uses. Values keep their type: a rate is a
    number and a branch pattern list a list. An edit that changed
    nothing has an empty ``Changes``.
    """
    return {
        'AppName': app_name,
        'EnvironmentName': env_name,
        'Changes': {
            _SETTING_DISPLAY_KEYS.get(label, label): value
            for label, value in applied_changes.items()
        },
    }


# The Backend member that holds the database settings.
DATABASE_MEMBER = 'Database'


def backend_config_rows(backend_config):
    """``(label, value)`` rows for a block carrying ``Auth`` and
    ``Database``, such as an environment's ``Backend``: the auth config
    as indented JSON and each database setting. Other members (the
    backend log configs) are ignored. Empty when nothing is set."""
    if not isinstance(backend_config, dict):
        return []
    rows = []
    auth = backend_config.get('Auth')
    if auth:
        try:
            auth = json.dumps(json.loads(auth), indent=2)
        except ValueError:
            pass
        rows.append(('Auth', auth))
    database = backend_config.get(DATABASE_MEMBER) or {}
    for label, member in (
        # BCUs, the unit the usage rows count in ("BCU-hours this month").
        ('Max capacity (BCU)', 'MaxBackendCapacityUnits'),
        ('Backup retention days', 'BackupRetentionDays'),
    ):
        if database.get(member) is not None:
            rows.append((label, database[member]))
    return rows


def deployment_branch_name(deployment):
    """The backend branch a ``GetDeployment`` body ran on, or ``None``.

    ``Branch.Backend`` is set once the branch has a URL or a publishable
    key, so a frontend-only deployment, or one whose branch is still
    being created, has no branch here to read.
    """
    if not isinstance(deployment, dict):
        return None
    branch = deployment.get('Branch')
    if not isinstance(branch, dict) or not branch.get('Backend'):
        return None
    return branch.get('BranchName') or None


def applied_backend_config(api, app_name, env_name, branch_name):
    """The backend settings ``branch_name`` runs, read with ``GetBranch``.

    Returned in the shape of an environment's ``Backend.Auth`` /
    ``Backend.Database`` plus the branch:
    ``{'BranchName', 'Database', 'Auth'}``. ``Database`` is the branch's
    ``Backend.DatabaseConfig``, the settings applied to its database
    cluster, and ``Auth`` is its ``Backend.Auth``, the auth config its
    live deployment sent. They are what the backend runs, unlike the
    environment's ``Backend.Auth`` and ``Backend.Database``, which hold
    what ``env edit`` or ``env create`` stored. A member is ``None``
    when the service reports none: before any deployment applied
    database settings, when the live deployment sent no auth config, or
    when the service could not read the branch's backend. The response
    does not say which.

    ``None`` when there is no branch to read. A failed ``GetBranch`` is
    returned as ``{'BranchName', 'Error'}`` rather than raised, so the
    caller can still show everything else.
    """
    if not branch_name:
        return None
    try:
        response = api.get_branch(app_name, env_name, branch_name)
    except AmplifyError as e:
        return {'BranchName': branch_name, 'Error': str(e)}
    backend = response.get('Backend') if isinstance(response, dict) else None
    if not isinstance(backend, dict):
        backend = {}
    return {
        'BranchName': branch_name,
        DATABASE_MEMBER: backend.get('DatabaseConfig') or None,
        'Auth': backend.get('Auth') or None,
    }


# Shown for an applied setting the service did not report.
NOT_REPORTED = '(not reported)'


def applied_database_rows(database):
    """``(label, value)`` rows for a branch's applied ``DatabaseConfig``:
    one per setting reported, or a single ``(not reported)`` row when the
    service reported none."""
    return backend_config_rows({DATABASE_MEMBER: database}) or [
        ('Database settings', NOT_REPORTED)
    ]


def applied_backend_rows(applied):
    """``(label, value)`` rows for :func:`applied_backend_config`'s result:
    the database settings, then the auth config as indented JSON, with
    ``(not reported)`` for each part the service left out."""
    if applied.get('Error'):
        return [('Error', applied['Error'])]
    rows = applied_database_rows(applied.get(DATABASE_MEMBER))
    auth_rows = backend_config_rows({'Auth': applied.get('Auth')})
    rows.extend(auth_rows or [('Auth', NOT_REPORTED)])
    return rows


def _usage_timestamp(value):
    # Imported here, as deploy/get.py imports this module and the deploy
    # package's __init__ imports deploy/get.py.
    from awscli.customizations.amplifygen3.deploy._timestamps import (
        format_timestamp,
    )

    return format_timestamp(value) if value else NOT_REPORTED


def format_storage_bytes(value):
    """``value`` bytes in binary units with one decimal (``1.5 GiB``)."""
    size = float(value)
    for unit in ('B', 'KiB', 'MiB', 'GiB'):
        if size < 1024:
            return f'{int(size)} B' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} TiB'


def backend_usage_rows(usage):
    """``(label, value)`` rows for GetApp's ``Backend.DatabaseUsage``.

    The service omits the whole member when it cannot read the backend's
    BCU-hours, and reports 0 for a backend with no use this month, so an
    absent member is ``(not reported)``, never 0.
    """
    if not isinstance(usage, dict):
        usage = {}
    return [
        _bcu_hours_row(usage),
        ('Last used', _usage_timestamp(usage.get('LastUsedAt'))),
    ]


def _bcu_hours_row(usage):
    """The ``BCU-hours this month`` row of a ``DatabaseUsage`` member,
    GetApp's or GetBranch's: 0 is reported use, absent is
    ``(not reported)``."""
    hours = usage.get('MonthlyBackendCapacityUnitHours')
    return (
        'BCU-hours this month',
        NOT_REPORTED if hours is None else f'{hours:.2f}',
    )


def branch_usage_rows(usage):
    """``(label, value)`` rows for GetBranch's ``Backend.DatabaseUsage``,
    each ``(not reported)`` when the service reported none."""
    if not isinstance(usage, dict):
        usage = {}
    storage = usage.get('StorageBytes')
    connections = usage.get('Connections')
    return [
        _bcu_hours_row(usage),
        (
            'Storage',
            NOT_REPORTED if storage is None else format_storage_bytes(storage),
        ),
        (
            'Connections',
            NOT_REPORTED if connections is None else str(connections),
        ),
        ('Last used', _usage_timestamp(usage.get('LastUsedAt'))),
        ('Sampled at', _usage_timestamp(usage.get('SampledAt'))),
    ]


def rows_section(title, rows):
    """Lines for a detail section: a blank line, ``title``, and one
    aligned line per ``(label, value)`` row, continuing a multi-line
    value under its first line. Empty when there are no rows.
    """
    if not rows:
        return []
    width = max(len(label) for label, _ in rows) + 2
    lines = ['', title]
    for label, value in rows:
        first, *rest = str(value).split('\n')
        lines.append(f'  {(label + ":"):<{width}}{first}')
        lines.extend(f'  {"":<{width}}{line}' for line in rest)
    return lines
