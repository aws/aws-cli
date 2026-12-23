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
"""``aws amplifygen3 app get`` — show details for an app."""

import sys
from collections import OrderedDict

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.output import (
    strip_response_metadata,
    time_rows,
    wants_structured_output,
    write_detail,
    write_table,
)
from awscli.customizations.amplifygen3.resource_tags import (
    TAGS_MEMBER,
    build_include_tags_argument,
    read_tags,
    tag_block,
    wants_tags,
)
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    stored_backend_status,
    stored_build_config,
    stored_database_usage,
    stored_git_source,
    stored_production_branch,
)


def _get_leader_url(api, app_name, env_name):
    """Return the ENVIRONMENT alias URL for ``env_name``, or ``'-'``.

    ``'-'`` covers all three cases the display path treats alike: no
    leader alias, an alias with no URL, and a failed ``list_aliases``
    call. This mirrors ``env get``.
    """
    return _get_leader_alias(api, app_name, env_name)[0]


def _get_leader_alias(api, app_name, env_name):
    """Return ``(url, deployment_id)`` from the ENVIRONMENT alias.

    The URL follows :func:`_get_leader_url`. ``deployment_id`` is the
    alias's ``RoutingConfig[0].DeploymentId``, the deployment it serves,
    or ``None`` when there is no alias or ``list_aliases`` failed.
    """
    try:
        aliases = api.list_aliases(app_name, env_name)
    except AmplifyError:
        return '-', None
    for alias in aliases:
        if alias.get('Type') == 'ENVIRONMENT':
            routing = alias.get('RoutingConfig') or []
            deployment_id = routing[0].get('DeploymentId') if routing else None
            return alias.get('Url', '-'), deployment_id
    return '-', None


def _get_applied_backend(api, app_name, env_name, deployment_id):
    """The backend settings the deployment ``deployment_id`` runs on, in
    ``env.utils.applied_backend_config``'s shape, or ``None`` when there
    is no deployment, it cannot be read, or it ran on no backend branch.
    """
    # Imported here, as deploy/get.py imports env.utils: the env,
    # integration, app and deploy packages already import each other at
    # load time, and a module-level import would add another edge.
    from awscli.customizations.amplifygen3.env.utils import (
        applied_backend_config,
        deployment_branch_name,
    )

    if deployment_id is None:
        return None
    try:
        deployment = api.get_deployment(app_name, env_name, deployment_id)
    except AmplifyError:
        return None
    return applied_backend_config(
        api,
        app_name,
        env_name,
        deployment_branch_name(deployment),
    )


_DEFAULT_SECURITY = {'Firewall': 'Secured by default'}

_SECURITY_LABELS = {
    'WebAclArn': 'Firewall ARN',
    'WafStatus': 'Firewall status',
    'StatusReason': 'Status reason',
    'Firewall': 'Firewall',
}


def _first_waf_config(app_dict):
    """Return the app's WAF configuration dict from the ``WafConfigs``
    list (index 0), or ``{}`` if absent/empty.

    ``WafConfigs`` is bounded to at most one entry today (the frontend
    surface).
    """
    configs = app_dict.get('WafConfigs') or []
    return configs[0] or {} if configs else {}


def _security_payload(app_dict):
    """Return the Security state as a dict, in display order.

    The returned WAF configuration fields (from the ``WafConfigs`` list)
    are surfaced when the service provides them (each only when
    non-empty); otherwise the always-on managed default is reported.
    ``StatusReason`` is only meaningful alongside an ARN or a status, so
    a lone reason falls back to the default.
    """
    firewall = _first_waf_config(app_dict)
    web_acl = firewall.get('WebAclArn')
    status = firewall.get('WafStatus')
    reason = firewall.get('StatusReason')
    if web_acl or status:
        payload = {}
        if web_acl:
            payload['WebAclArn'] = web_acl
        if status:
            payload['WafStatus'] = status
        if reason:
            payload['StatusReason'] = reason
        return payload
    return dict(_DEFAULT_SECURITY)


def _security_rows(app_dict):
    return [
        (_SECURITY_LABELS[key], value)
        for key, value in _security_payload(app_dict).items()
    ]


def _print_security_section(app_dict):
    sys.stdout.write('\nSecurity\n')
    write_detail(sys.stdout, _security_rows(app_dict), indent='  ')


def _backend_payload(app_dict):
    """Return the backend state for structured output, or ``None``.

    ``None`` (a frontend-only app) renders as a ``null`` ``backend`` key
    rather than an object with a null ``Status``.
    """
    status = stored_backend_status(app_dict)
    if not status:
        return None
    payload = {'Status': status}
    usage = stored_database_usage(app_dict)
    if usage:
        payload['DatabaseUsage'] = usage
    return payload


#: Key of an environment entry that holds its applied backend settings.
APPLIED_BACKEND_KEY = 'applied_backend_config'

_APPLIED_HEADERS = (
    'ENVIRONMENT',
    'BRANCH',
    'MAX CAPACITY (BCU)',
    'BACKUP RETENTION DAYS',
    'AUTH',
)


def _applied_backend_row(env):
    """One table row for an environment entry, plus the note for a branch
    that could not be read (else ``None``).

    A setting the service did not report shows ``-``. AUTH is ``set``
    when the live deployment's auth config is reported; ``env get``
    prints the config itself.
    """
    applied = env.get(APPLIED_BACKEND_KEY) or {}
    database = applied.get('Database') or {}

    def value(member):
        number = database.get(member)
        return '-' if number is None else str(number)

    row = (
        env['name'],
        applied.get('BranchName') or '-',
        value('MaxBackendCapacityUnits'),
        value('BackupRetentionDays'),
        'set' if applied.get('Auth') else '-',
    )
    note = None
    if applied.get('Error'):
        note = (
            f"{env['name']}: could not read branch "
            f"'{applied['BranchName']}': {applied['Error']}"
        )
    return row, note


def _print_backend_section(app_dict, environments=()):
    """Print the Backend section, or nothing for a frontend-only app.

    The section renders only when the app owns a backend (``GetApp``
    reported a ``Backend.Status``); frontend-only apps have no
    backend to describe. Below the status come the backend's database
    usage (``Backend.DatabaseUsage``; ``(not reported)`` when the service
    could not read it, never 0), then a table that gives each
    environment's applied backend settings, when ``_get`` read them.
    """
    # Imported here for the reason _get_applied_backend gives.
    from awscli.customizations.amplifygen3.env.utils import (
        backend_usage_rows,
        rows_section,
    )

    status = stored_backend_status(app_dict)
    if not status:
        return
    sys.stdout.write('\nBackend\n')
    sys.stdout.write(f'  Status:  {status}\n')
    for line in rows_section(
        'Database usage:',
        backend_usage_rows(stored_database_usage(app_dict)),
    ):
        sys.stdout.write(f'  {line}'.rstrip() + '\n')

    read = [env for env in environments if APPLIED_BACKEND_KEY in env]
    if not read:
        return
    rows, notes = [], []
    for env in read:
        row, note = _applied_backend_row(env)
        rows.append(row)
        if note:
            notes.append(note)
    sys.stdout.write(
        "\n  Applied settings, from the branch of each environment's "
        'active deployment:\n'
    )
    write_table(sys.stdout, _APPLIED_HEADERS, rows, indent='  ')
    for note in notes:
        sys.stdout.write(f'  {note}\n')


def _app_payload(app_dict, production_branch):
    """Return the ``App`` object for structured output.

    GetApp doesn't return ``ProductionBranch`` on the git source; the
    branch is the one the production environment tracks. It is put back
    on the git source member (``GitHubSource`` / ``GitLabSource``), so
    ``--output json`` keeps parity with the human view. An app with no
    repository, or whose production environment tracks no single branch, gets
    no ``ProductionBranch``. The nested dicts are copied, so *app_dict* is left
    untouched.
    """
    app = strip_response_metadata(app_dict)
    if production_branch is None:
        return app
    source_config = dict(app.get('SourceConfig') or {})
    for member in ('GitHubSource', 'GitLabSource'):
        if source_config.get(member):
            source_config[member] = {
                **source_config[member],
                'ProductionBranch': production_branch,
            }
            app['SourceConfig'] = source_config
            break
    return app


def _print_app_detail(
    app_dict, environments, production_branch=None, tags=None
):
    """Print the human view. *tags* is ``None`` unless ``--include-tags``
    was passed, and then ends the view with a Tags section."""
    rows = [
        ('App name', app_dict.get('AppName', '')),
        ('ARN', app_dict.get('AppArn', '')),
    ]

    source = stored_git_source(app_dict)
    if source:
        optional_source = [
            ('Repository', source.get('RepositoryUrl')),
            ('Branch', production_branch),
        ]
        for label, value in optional_source:
            if value:
                rows.append((label, value))

    build = stored_build_config(app_dict)
    if build:
        optional_build = [
            ('Install command', build.get('InstallCommand')),
            ('Build command', build.get('BuildCommand')),
            ('Output dir', build.get('OutputDirectory')),
            ('Root dir', build.get('RootDirectory')),
        ]
        for label, value in optional_build:
            if value:
                rows.append((label, value))

    rows += time_rows(
        app_dict,
        ('CreatedAt', 'UpdatedAt'),
        always=('CreatedAt', 'UpdatedAt'),
    )

    sys.stdout.write('App overview\n')
    write_detail(sys.stdout, rows, indent='  ')

    _print_backend_section(app_dict, environments)
    _print_security_section(app_dict)

    if environments:
        sys.stdout.write('\nEnvironments\n')
        write_table(
            sys.stdout,
            ('NAME', 'TYPE', 'URL'),
            [(e['name'], e['type'], e['url']) for e in environments],
            indent='  ',
        )

    if tags is not None:
        sys.stdout.write('\n' + tag_block(tags))


class GetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Show an app: its name and ARN, its Git repository and '
        'production branch if one is connected, its build settings, its '
        'firewall, when it was created and last updated, and each '
        'environment with its URL.\n'
        '\n'
        'For an app with a backend, it also shows the backend status '
        'and, for each environment, the settings the backend of its '
        'active deployment\'s branch runs: the database capacity and '
        'backup retention applied to its database, and whether an auth '
        'config is set (``env get`` prints it). A setting the service '
        'has not reported shows ``-``.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()
        arg_table['app'] = _ShortAliasArgument(
            name='app',
            short_name='-a',
            help_text=(
                'App name. If omitted, the name is read from the config '
                'file (amplify.jsonc by default, see --config), then '
                'package.json in the current directory, then the '
                'current directory name. Shorthand: -a.'
            ),
            required=False,
        )
        arg_table['config'] = _ShortAliasArgument(
            name='config',
            short_name='-c',
            help_text=(
                'Path to the configuration file to read the app name '
                'from when --app is not passed. Defaults to '
                'amplify.jsonc in the current directory. Shorthand: -c.'
            ),
            default='amplify.jsonc',
            required=False,
        )
        arg_table['include-tags'] = build_include_tags_argument(
            'app', json_member=f'App.{TAGS_MEMBER}'
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        return self._get(parsed_args, parsed_globals)

    def _get(self, parsed_args, parsed_globals):
        app_name = resolve_app_name(
            parsed_args.app,
            parsed_args.config,
        )
        if not app_name:
            raise ValidationError(
                'Could not resolve an app name. Pass --app or '
                'ensure amplify.jsonc / package.json / directory name is '
                'non-empty.'
            )

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        app_dict = api.get_app(app_name)
        if app_dict is None:
            raise AmplifyResourceNotFoundError(f"App '{app_name}' not found.")

        env_summaries = api.list_environments(app_name)

        # Only an app with a backend has branches to read, so a
        # frontend-only app makes no extra calls.
        has_backend = bool(stored_backend_status(app_dict))
        environments = []
        for env in env_summaries:
            env_name = env.get('EnvironmentName', '')
            env_type = env.get('Type', '')
            url, deployment_id = _get_leader_alias(api, app_name, env_name)
            entry = {
                'name': env_name,
                'type': env_type,
                'url': url,
            }
            if has_backend:
                entry[APPLIED_BACKEND_KEY] = _get_applied_backend(
                    api,
                    app_name,
                    env_name,
                    deployment_id,
                )
            environments.append(entry)

        production_branch = stored_production_branch(env_summaries)

        # Only the app's own tags: its environments are separate
        # resources, with their own tags (``env get --include-tags``).
        tags = None
        if wants_tags(parsed_args):
            tags = read_tags(api, app_dict.get('AppArn'), f"app '{app_name}'")

        if wants_structured_output(parsed_globals):
            app_payload = _app_payload(app_dict, production_branch)
            if tags is not None:
                app_payload[TAGS_MEMBER] = tags
            # Nested one level down, so the formatter's top-level
            # ResponseMetadata strip does not reach it.
            data = {
                'App': app_payload,
                'Backend': _backend_payload(app_dict),
                'Security': _security_payload(app_dict),
                'Environments': environments,
            }
            self._display_structured(data, parsed_globals)
        else:
            _print_app_detail(
                app_dict,
                environments,
                production_branch=production_branch,
                tags=tags,
            )

        return 0
