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
"""``aws amplifygen3 deployment list`` — list deployments for an app."""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.app.utils import resolve_app_name
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.deploy.rollback import (
    _current_leader_deployment_id,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.output import (
    CREATED_HEADER,
    wants_structured_output,
    write_table,
)


# Public re-export under the module-private name so existing tests
# (and any other consumer that imports it) keep working after the
# helper moved to ``_timestamps.py``. The shared module is the
# source of truth for rendering wire timestamps in any
# ``aws amplifygen3 deployment`` subcommand.
_format_created_at = format_timestamp


#: Marks an environment's active deployment, after its ID.
ACTIVE_MARK = '(ACTIVE)'


def _live_deployment_ids(api, app_name, deployments):
    """The active deployment of each environment in ``deployments``.

    Returns ``{environment: deployment id, or None when it has none}``.
    The active deployment is the one the environment's leader alias routes
    to (``rollback`` and ``env get`` read the same alias), which is what a
    rollback changes. An environment whose alias cannot be read is left out
    and named in a warning: the list is still worth printing, but without a
    mark it must not read as "nothing is active there".
    """
    live = {}
    environments = sorted(
        {d['EnvironmentName'] for d in deployments if d.get('EnvironmentName')}
    )
    for environment in environments:
        try:
            alias = api.get_environment_alias(app_name, environment)
        except AmplifyError as e:
            sys.stderr.write(
                f"Warning: could not tell which deployment of environment "
                f"'{environment}' is active: {e}\n"
            )
            continue
        live[environment] = (
            _current_leader_deployment_id(alias) if alias else None
        )
    return live


def _is_live(deployment, live):
    """Whether ``deployment`` is its environment's active deployment."""
    deployment_id = deployment.get('DeploymentId')
    return bool(deployment_id) and (
        live.get(deployment.get('EnvironmentName')) == deployment_id
    )


def _print_deployments_table(deployments, live=None):
    """Emit a DEPLOYMENT ID / ENVIRONMENT / STATUS / CREATED AT / URL table.

    Each environment's active deployment (``live``, from
    :func:`_live_deployment_ids`) reads ``<id> (ACTIVE)``, so a rollback shows
    in the list as the mark moving to another row.

    ``CREATED AT`` is rendered via :func:`format_timestamp` -- a
    human-readable local-timezone timestamp ``YYYY-MM-DD HH:MM TZ``
    instead of the raw wire value (which can be ISO-8601 or
    ``epochSeconds`` depending on the protocol layer). ``URL`` is the
    deployment-scoped ``DomainName``, shown as ``deployment get`` shows it:
    the deployment's own address, which bypasses the environment's traffic
    split. It is last because it is the widest value, and blank for a
    deployment the service has not given one. Column widths pad to the
    widest value so the header stays aligned even on empty batches.
    """
    headers = ('DEPLOYMENT ID', 'ENVIRONMENT', 'STATUS', CREATED_HEADER, 'URL')
    rows = []
    live = live or {}
    for item in deployments:
        deployment_id = item.get('DeploymentId', '')
        if _is_live(item, live):
            deployment_id = f'{deployment_id} {ACTIVE_MARK}'
        env = item.get('EnvironmentName', '')
        status = item.get('Status', '')
        created = format_timestamp(item.get('CreatedAt'))
        url = item.get('DomainName') or ''
        rows.append((deployment_id, env, status, created, url))

    write_table(sys.stdout, headers, rows)


def _parse_max_results(value):
    """``--max-results`` as an int of 1 or more, or None when it was left out."""
    if value is None:
        return None
    try:
        count = int(value)
    except (TypeError, ValueError):
        raise ValidationError('--max-results must be an integer.')
    if count < 1:
        raise ValidationError('--max-results must be 1 or more.')
    return count


class DeploymentListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        'List the deployments of an Amplify app, across all '
        'environments or for one environment with --env. Shows each '
        'deployment\'s ID, environment, status, creation time, and URL '
        '(the deployment\'s own address, which serves that deployment '
        'whichever one is active). Each environment\'s active '
        'deployment, the one its environment URL serves, is marked '
        '(ACTIVE) after its ID, so a rollback shows as the mark moving. '
        'Without --max-results every deployment is listed; the service '
        'returns the newest first.'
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
                'package.json in the current directory, then the '
                'current directory name. Shorthand: -a.'
            ),
        },
        {
            'name': 'env',
            'cli_type_name': 'string',
            'default': None,
            'required': False,
            'help_text': (
                'Only list deployments for this environment (e.g., '
                'preview, production). If omitted, deployments for all '
                'environments are listed. Shorthand: -e.'
            ),
        },
        {
            'name': 'max-results',
            # A string, checked by _parse_max_results: the CLI's own integer
            # conversion would reject "abc" with a Python error and exit 255.
            'cli_type_name': 'string',
            'default': None,
            'required': False,
            'help_text': (
                'List at most this many deployments (a whole number, 1 or '
                'more), then stop. '
                'The service returns the newest first, so --max-results 10 '
                'is the 10 latest. Without it, every deployment is listed.'
            ),
        },
        {
            'name': 'config',
            'cli_type_name': 'string',
            'default': 'amplify.jsonc',
            'required': False,
            'help_text': (
                'Path to the configuration file to read the app name '
                'from when --app is not passed. Defaults to '
                'amplify.jsonc in the current directory. Shorthand: -c.'
            ),
        },
    ]

    # Flags that also accept a short form. ARG_TABLE stays the single
    # source of help text and defaults; _build_arg_table re-binds these
    # entries in place so argparse accepts both forms.
    _SHORT_ALIASES = {'app': '-a', 'env': '-e', 'config': '-c'}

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
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        max_results = _parse_max_results(parsed_args.max_results)
        app_name = resolve_app_name(
            parsed_args.app,
            parsed_args.config,
        )
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        deployments = api.list_deployments(
            app_name,
            environment=parsed_args.env,
            max_results=max_results,
        )

        live = _live_deployment_ids(api, app_name, deployments)

        if wants_structured_output(parsed_globals):
            # ``Active`` is on every deployment of an environment whose
            # active deployment could be read (false unless it is that one),
            # and on none of an environment whose could not: absent says
            # "unknown".
            self._display_structured(
                {
                    'deployments': [
                        {**d, 'Active': _is_live(d, live)}
                        if d.get('EnvironmentName') in live
                        else d
                        for d in deployments
                    ]
                },
                parsed_globals,
            )
        elif not deployments:
            where = (
                f"environment '{parsed_args.env}' of app '{app_name}'"
                if parsed_args.env
                else f"app '{app_name}'"
            )
            sys.stdout.write(
                f'No deployments in {where}.\n'
                "Deploy with 'aws amplifygen3 deploy'.\n"
            )
        else:
            _print_deployments_table(deployments, live)
        return 0
