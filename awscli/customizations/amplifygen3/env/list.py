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
"""``aws amplifygen3 env list`` -- list all environments for the resolved
app.

Fetches every environment via the auto-paginating ``ListEnvironments``
and renders a NAME / TYPE / URL / FIREWALL LOGS table (or JSON with
``--output json``). TYPE is derived client-side from the name:
``PREVIEW``/``PRODUCTION`` for the built-ins, ``CUSTOM`` otherwise.
"""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.env.utils import (
    BUILT_IN_ENVIRONMENTS,
    _build_app_config_args,
    _resolve_app_or_exit,
)
from awscli.customizations.amplifygen3.env.get import (
    _first_waf_log_config,
    _waf_log_summary,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.output import (
    wants_structured_output,
    write_table,
)


def _get_environment_url(api, app_name, env_name):
    """Return the URL of the ENVIRONMENT-type alias, or ``''`` if none."""
    try:
        aliases = api.list_aliases(app_name, env_name)
    except AmplifyError:
        return ''
    env_alias = next(
        (a for a in aliases if a.get('Type') == 'ENVIRONMENT'),
        None,
    )
    if env_alias is None:
        return ''
    return env_alias.get('Url') or ''


_BUILTIN_TYPE_LABELS = {
    'preview': 'PREVIEW',
    'production': 'PRODUCTION',
}


def _env_type(env_name):
    """Return the display type label: built-in label, or ``CUSTOM``."""
    return _BUILTIN_TYPE_LABELS.get(env_name, 'CUSTOM')


def _print_environment_table(environments):
    """Emit the NAME / TYPE / URL / FIREWALL LOGS table to stdout.

    Column widths pad to the widest value, with a minimum of the header
    label so an empty or single-row batch still renders cleanly.
    FIREWALL LOGS reports each environment's WAF sampling rates (same
    source as ``env get``), or ``-`` if unconfigured.
    """
    headers = ('NAME', 'TYPE', 'URL', 'FIREWALL LOGS')
    rows = []
    for item in environments:
        name = item.get('EnvironmentName', '')
        env_type = _env_type(name)
        url = item.get('Url', '') or ''
        firewall_log = _first_waf_log_config(item)
        firewall_logs = _waf_log_summary(firewall_log) if firewall_log else '-'
        rows.append((name, env_type, url, firewall_logs))

    write_table(sys.stdout, headers, rows)


class EnvListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        'List the environments of an Amplify app. Shows each '
        'environment\'s name, type (preview, production, or custom), '
        'URL, and firewall log rates.'
    )

    def _build_arg_table(self):
        return _build_app_config_args()

    def _execute(self, parsed_args, parsed_globals):
        return self._list(parsed_args, parsed_globals)

    def _list(self, parsed_args, parsed_globals):
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        environments = api.list_environments(app_name)

        # Enrich each environment with its ENVIRONMENT-alias URL.
        for env in environments:
            env_name = env.get('EnvironmentName', '')
            env['Url'] = _get_environment_url(api, app_name, env_name)

        if wants_structured_output(parsed_globals):
            self._display_structured(
                {'environments': environments}, parsed_globals
            )
            return 0

        if not environments:
            sys.stdout.write(
                f"No environments in app '{app_name}'.\n"
                "Create one with 'aws amplifygen3 env create --name NAME'.\n"
            )
            return 0
        _print_environment_table(environments)
        return 0
