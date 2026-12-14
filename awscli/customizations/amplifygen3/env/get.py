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
"""``aws amplifygen3 env get`` -- display details for a named environment.

Fetches a single environment via ``GetEnvironment``, then enriches it
with the leader URL (from ``ListAliases``), the active deployment
(from the ENVIRONMENT alias's ``RoutingConfig`` + ``GetDeployment``),
and the backend settings that deployment's branch runs (``GetBranch``,
as ``AppliedBackendConfig``; see ``env.utils.applied_backend_config``).
"""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.env.utils import (
    _build_env_arg_table,
    _build_app_config_args,
    _resolve_app_or_exit,
    applied_backend_config,
    applied_backend_rows,
    backend_config_rows,
    deployment_branch_name,
    rows_section,
    SERVICE_TO_ROLLOUT_PRESET,
    INSTANT_ROLLOUT,
    validate_environment_name,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.logs.logs import (
    _BACKEND_LOG_PATHS,
    _dig_any,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.resource_tags import (
    TAGS_MEMBER,
    build_include_tags_argument,
    read_tags,
    tag_lines,
    wants_tags,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)


def _get_leader_url_and_active_deployment(api, app_name, env_name):
    """Return ``(url, deployment_id)`` from the ENVIRONMENT alias:
    ``Url`` (or ``'-'``) and ``RoutingConfig[0].DeploymentId`` (or
    ``None``). On any ``AmplifyError``, returns ``('-', None)`` so the
    command can still render partial output.
    """
    try:
        aliases = api.list_aliases(app_name, env_name)
    except AmplifyError:
        return '-', None

    for alias in aliases:
        if alias.get('Type') == 'ENVIRONMENT':
            url = alias.get('Url', '-') or '-'
            routing = alias.get('RoutingConfig') or []
            deployment_id = routing[0].get('DeploymentId') if routing else None
            return url, deployment_id

    return '-', None


def _fetch_deployment(api, app_name, env_name, deployment_id):
    """The active deployment's ``GetDeployment`` body: ``None`` if
    ``deployment_id`` is ``None``, ``{}`` if it can't be retrieved (e.g.
    404, auth error).
    """
    if deployment_id is None:
        return None
    try:
        return api.get_deployment(app_name, env_name, deployment_id)
    except AmplifyError:
        return {}


def _deployment_summary(deployment_id, deployment):
    """The ``ActiveDeployment`` entry for a :func:`_fetch_deployment`
    result: ``None`` with no deployment, ``Status: '-'`` when it could
    not be read.
    """
    if deployment is None:
        return None
    return {
        'DeploymentId': deployment.get('DeploymentId', deployment_id),
        'Status': deployment.get('Status', '-'),
    }


def _get_deployment_info(api, app_name, env_name, deployment_id):
    """Fetch the active deployment's state. Returns ``None`` if
    ``deployment_id`` is ``None``, or a dict with ``Status: '-'`` if
    the deployment can't be retrieved (e.g. 404, auth error).
    """
    return _deployment_summary(
        deployment_id,
        _fetch_deployment(api, app_name, env_name, deployment_id),
    )


#: The ``Rollout`` line's word for the instant preset, capitalized like
#: the view's other settings (``Enabled``, ``Scoped``). The gradual
#: presets keep their ``--rollout`` names (``canary-10pct-15m``), which
#: are identifiers to pass back to ``env edit``.
_INSTANT_ROLLOUT_DISPLAY = 'Instant'


def _rollout_display(response):
    """Return the friendly rollout preset name for the ``Rollout`` line.

    Reverse-maps ``GradualRolloutConfig.PresetConfig.Preset`` through
    ``SERVICE_TO_ROLLOUT_PRESET``. ``ALL_AT_ONCE`` or an absent config both
    render as ``Instant`` (the env default); an enum the reverse map
    doesn't recognize (a future preset) renders verbatim rather than
    raising.
    """
    config = response.get('GradualRolloutConfig') or {}
    preset_config = config.get('PresetConfig') or {}
    enum_value = preset_config.get('Preset')
    if not enum_value:
        preset = INSTANT_ROLLOUT
    else:
        preset = SERVICE_TO_ROLLOUT_PRESET.get(enum_value, enum_value)
    return _INSTANT_ROLLOUT_DISPLAY if preset == INSTANT_ROLLOUT else preset


#: ``EnvironmentRolePermissionMode`` -> the ``Permissions`` line's word,
#: capitalized like the view's other settings. An unrecognized mode
#: renders verbatim.
_PERMISSION_MODE_DISPLAY = {
    'SCOPED': 'Scoped',
    'FULL': 'Full',
}


#: ``EnvironmentAliasConfig.RoutingMode`` -> the ``Auto-promote`` line's
#: word, in the Enabled / Disabled of the view's other on/off settings.
_AUTO_PROMOTE_DISPLAY = {
    'AUTO_ROUTE_TO_LATEST': 'Enabled',
    'MANUAL': 'Disabled',
}


def _auto_promote_display(response):
    """Return the ``Auto-promote`` line's value, or ``None`` when the
    service sent no routing mode.

    ``env edit --auto-promote`` sets ``Web.EnvironmentAliasConfig
    .RoutingMode``. An unrecognized mode renders verbatim.
    """
    mode = _dig_any(
        response,
        ('Web', 'EnvironmentAliasConfig'),
    ).get('RoutingMode')
    if not mode:
        return None
    return _AUTO_PROMOTE_DISPLAY.get(mode, mode)


#: (line label, ``DeploymentTriggerEvents`` member) for the trigger
#: lines, in the order of ``env edit``'s ``--deploy-on-*`` flags.
_DEPLOY_TRIGGER_LINES = (
    ('Deploy on push:', 'PUSH'),
    ('Deploy on PR:', 'PULL_REQUEST'),
    ('Deploy on fork PR:', 'FORK_PULL_REQUEST'),
)


def _git_source_rows(response):
    """Return ``(label, value)`` rows for the tracked branches and the
    deploy triggers, the settings ``env edit --git-branch`` and
    ``--deploy-on-*`` set.

    Read from ``SourceConfig.GitSource``. An environment that tracks no
    branch comes back with no ``SourceConfig``; that renders as
    ``None`` with every trigger ``Disabled``, so "tracks nothing" is
    stated rather than left out. A ``SourceConfig`` without a
    ``GitSource`` (a union member this CLI does not know) is not proof
    that nothing is tracked, so every row renders ``-``.
    """
    labels = ['Git branches:'] + [label for label, _ in _DEPLOY_TRIGGER_LINES]
    source = response.get('SourceConfig')
    if not source:
        git = {}
    else:
        git = source.get('GitSource') if isinstance(source, dict) else None
        if not isinstance(git, dict):
            return [(label, '-') for label in labels]
    patterns = git.get('BranchMatchPatterns') or []
    events = git.get('DeploymentTriggerEvents') or []
    values = [', '.join(patterns) or 'None'] + [
        'Enabled' if event in events else 'Disabled'
        for _, event in _DEPLOY_TRIGGER_LINES
    ]
    return list(zip(labels, values))


def _first_waf_log_config(response):
    """Return the environment's WAF log config from ``WafLogConfigs``
    (index 0), or ``{}`` if absent/empty (bounded to one entry today).
    """
    configs = response.get('WafLogConfigs') or []
    return configs[0] or {} if configs else {}


def _waf_log_summary(firewall_log):
    """Return a one-line 'CloudWatch: <rate>%, S3: <rate>%' summary for
    the 'Firewall logs' line. A listed destination with no sampling
    rate renders '-' so both destinations line up consistently.
    """
    parts = []
    cwl = firewall_log.get('CloudWatchLogsConfig')
    if cwl is not None:
        rate = cwl.get('SamplingRate')
        parts.append(f"CloudWatch: {rate if rate is not None else '-'}%")
    s3 = firewall_log.get('S3Config')
    if s3 is not None:
        rate = s3.get('SamplingRate')
        parts.append(f"S3: {rate if rate is not None else '-'}%")
    return ', '.join(parts) if parts else '-'


# (line label, logs.logs._BACKEND_LOG_PATHS key) for the backend log types.
_BACKEND_LOG_LINES = (('Database logs:', 'DatabaseLogConfig'),)

_BACKEND_LOG_STATUS_DISPLAY = {'ENABLED': 'Enabled', 'DISABLED': 'Disabled'}


def _backend_log_status(response, member):
    """Return 'Enabled' / 'Disabled' for one backend log type's
    CloudWatch delivery, or ``None`` when it was never configured. An
    unrecognized enum member renders verbatim.

    ``member`` keys :data:`logs.logs._BACKEND_LOG_PATHS`, which gives
    the ``Backend``-nested path it is read from.
    """
    status = _dig_any(
        response,
        *(
            path + ('CloudWatchLogsConfig',)
            for path in _BACKEND_LOG_PATHS[member]
        ),
    ).get('Status')
    if not status:
        return None
    return _BACKEND_LOG_STATUS_DISPLAY.get(status, status)


def _print_environment_detail(response, app_name, tags=None):
    """Render the fixed-layout environment detail block to stdout.

    Missing optional fields render as ``'-'`` rather
    than raising. Pure (only ``sys.stdout.write``), so directly
    testable against fixture dicts. *tags* is ``None`` unless
    ``--include-tags`` was passed, and then ends the block with a Tags
    section.
    """
    env_name = response.get('EnvironmentName', '-')
    url = response.get('Url', '-') or '-'

    lines = [
        f'Environment: {env_name}',
        f'App:         {app_name}',
        f'URL:         {url}',
        '',
        'Active deployment:',
    ]

    active = response.get('ActiveDeployment') or {}
    dep_id = active.get('DeploymentId', None) if active else None
    dep_status = active.get('Status', None) if active else None
    lines.append(f"  ID:        {dep_id if dep_id is not None else '-'}")
    lines.append(
        f"  Status:    {dep_status if dep_status is not None else '-'}"
    )

    lines.append('')
    settings = [('Rollout:', _rollout_display(response))]
    auto_promote = _auto_promote_display(response)
    if auto_promote:
        settings.append(('Auto-promote:', auto_promote))
    # Only rendered when the service returns the field; no placeholder
    # line when absent.
    permission_mode = response.get('EnvironmentRolePermissionMode')
    if permission_mode:
        settings.append(
            (
                'Permissions:',
                _PERMISSION_MODE_DISPLAY.get(permission_mode, permission_mode),
            )
        )

    # Always rendered, unlike the log lines below: an environment that
    # tracks nothing shows that, rather than leaving the reader to infer
    # it from a missing line.
    settings.extend(_git_source_rows(response))

    firewall_log = _first_waf_log_config(response)
    if firewall_log:
        settings.append(('Firewall logs:', _waf_log_summary(firewall_log)))

    # Same rule as the firewall line: shown only once configured.
    for label, member in _BACKEND_LOG_LINES:
        status = _backend_log_status(response, member)
        if status:
            settings.append((label, status))

    # Every value starts in one column, one space past the longest label.
    width = max(len(label) for label, _ in settings) + 1
    lines.append('Settings:')
    lines.extend(f'  {label:<{width}}{value}' for label, value in settings)

    # What the backend runs, from GetBranch on the active deployment's
    # branch, then what env edit / env create stored on the environment
    # (GetEnvironment's Backend.Auth and Backend.Database, beside the
    # backend log configs). The two can differ, so each section names
    # its source.
    applied = response.get('AppliedBackendConfig')
    if applied:
        lines.extend(
            rows_section(
                f"Applied backend config (branch '{applied['BranchName']}'):",
                applied_backend_rows(applied),
            )
        )
    lines.extend(
        rows_section(
            'Stored backend config:',
            backend_config_rows(response.get('Backend')),
        )
    )
    if tags is not None:
        lines += ['', *tag_lines(tags, 'Tags:')]

    sys.stdout.write('\n'.join(lines) + '\n')


class EnvGetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Show one environment: its URL, its active deployment '
        'and that deployment\'s status, its rollout strategy, its '
        'permission mode, the git branches it tracks and which git '
        'events deploy it, its firewall log rates, and its backend '
        'config.\n'
        '\n'
        'The backend config is shown twice when both are known. '
        '"Applied" is what the backend of the active deployment\'s '
        'branch runs: the database capacity and backup retention '
        'applied to its database, and the auth config the active '
        'deployment sent. "Stored" is what '
        '``env edit`` or ``env create`` set on the environment. A '
        'setting the service has not reported shows ``(not reported)``.'
    )

    def _build_arg_table(self):
        arg_table = _build_env_arg_table(
            help_text=(
                'Environment to show. Defaults to preview. Shorthand: -e.'
            ),
        )
        arg_table.update(_build_app_config_args())
        arg_table['include-tags'] = build_include_tags_argument('environment')
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        return self._get(parsed_args, parsed_globals)

    def _get(self, parsed_args, parsed_globals):
        env_name = validate_environment_name(
            parsed_args.env, flag_name='--env'
        )
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        response = api.get_environment(app_name, env_name)

        # Enrich with leader URL and active deployment info -- not
        # part of GetEnvironmentResponse.
        url, active_dep_id = _get_leader_url_and_active_deployment(
            api,
            app_name,
            env_name,
        )
        response['Url'] = url

        deployment = _fetch_deployment(
            api,
            app_name,
            env_name,
            active_dep_id,
        )
        response['ActiveDeployment'] = _deployment_summary(
            active_dep_id,
            deployment,
        )
        response['AppliedBackendConfig'] = applied_backend_config(
            api,
            app_name,
            env_name,
            deployment_branch_name(deployment),
        )
        tags = None
        if wants_tags(parsed_args):
            tags = read_tags(
                api,
                response.get('EnvironmentArn'),
                f"environment '{env_name}' of app '{app_name}'",
            )

        if wants_structured_output(parsed_globals):
            response.pop("ResponseMetadata", None)
            if tags is not None:
                response[TAGS_MEMBER] = tags
            self._display_structured(response, parsed_globals)
            return 0

        _print_environment_detail(response, app_name, tags=tags)
        return 0
