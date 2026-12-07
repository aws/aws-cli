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
"""``aws amplifygen3 domain list`` -- list an app's (or account's) domains.

Without ``--all-apps``: lists every domain in the resolved app via
the auto-paginating ``ListDomainAssociations``. With ``--all-apps``:
lists every domain across the account instead, with app resolution
skipped and an ``APP`` column prepended.

``TYPE`` names where a row came from (matching the console): ``Custom``
for a customer-added domain, ``Default`` for the URL Amplify provisions
per environment. ``TARGET`` names what the row routes to.

``Default`` rows are only collected for the single-app listing; see
:func:`collect_default_domains`.
"""

import sys

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.domain.utils import (
    _build_app_config_args,
    _resolve_app_or_exit,
    parse_env_from_alias_arn,
    status_code_from_wire,
    status_to_word,
    strip_protocol,
)
from awscli.customizations.amplifygen3.output import (
    wants_structured_output,
    write_table,
)


class DomainListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        'List the domains of an app: its custom domains and the default '
        'URL Amplify gives each environment. Shows each domain\'s '
        'environment, status, type (Custom or Default), and what it '
        'points to. With --all-apps, lists the custom domains of '
        'every app in your account instead.'
    )

    def _build_arg_table(self):
        arg_table = _build_app_config_args()
        arg_table['all-apps'] = CustomArgument(
            name='all-apps',
            help_text=(
                'List the custom domains of every app in your account, '
                'with an extra column for the app. Default domains are '
                'not included.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        all_apps = parsed_args.all_apps

        app_name = None
        if not all_apps:
            app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # Default domains are a second source (ListEnvironments + one
        # ListAliases per environment), so skipped for --all-apps
        # where that cost would multiply by the number of apps.
        default_domains = []
        if all_apps:
            domains = api.list_domain_associations_for_account()
        else:
            domains = api.list_domain_associations(app_name)
            default_domains = collect_default_domains(api, app_name)

        if wants_structured_output(parsed_globals):
            # Alias-derived rows are a different shape from a domain
            # association, so they get their own key.
            payload = {'domains': domains}
            if default_domains:
                payload['defaultDomains'] = default_domains
            self._display_structured(payload, parsed_globals)
            return 0

        _print_domain_table(domains, all_apps, default_domains, app_name)
        return 0


# ``TYPE`` values, matching the console's labels: provenance, not
# routing (a customer-added domain vs. an environment's own URL).
CUSTOM_TYPE = 'Custom'
DEFAULT_TYPE = 'Default'

_ENVIRONMENT_TARGET = '{environment} environment'
_REDIRECT_TARGET = '{status_code} redirect to {url}'

# Environment ordering used by the console's sort.
_ENV_SORT_PRIORITY = {'production': 0, 'preview': 1}
_OTHER_ENV_PRIORITY = 2


def routing_target(routing):
    """Return the ``TARGET`` cell for a domain's Routing union: ``<env>
    environment``, ``<code> redirect to <host>``, or ``-``.
    """
    routing = routing or {}
    redirect = routing.get('redirect') or {}
    if redirect:
        url = redirect.get('TargetUrl') or ''
        if not url:
            return '-'
        return _REDIRECT_TARGET.format(
            status_code=status_code_from_wire(redirect.get('StatusCode'))
            or '',
            url=strip_protocol(url),
        ).strip()
    alias = routing.get('alias') or {}
    if alias:
        env = parse_env_from_alias_arn(alias.get('AliasArn'))
        if env:
            return _ENVIRONMENT_TARGET.format(environment=env)
    return '-'


def collect_default_domains(api, app_name):
    """Return the Amplify-provided domain for each of ``app_name``'s envs,
    read from each environment's leader alias. An environment with no
    leader alias (never deployed) is omitted.

    Best-effort: a failure degrades to listing custom domains only.
    """
    try:
        environments = api.list_environments(app_name)
    except AmplifyError:
        return []

    default_domains = []
    for environment in environments:
        env_name = environment.get('EnvironmentName')
        if not env_name:
            continue
        try:
            alias = api.get_environment_alias(app_name, env_name)
        except AmplifyError:
            continue
        url = (alias or {}).get('Url')
        if not url:
            continue
        default_domains.append(
            {
                'DomainName': strip_protocol(url),
                'EnvironmentName': env_name,
                'Url': url,
            }
        )
    return default_domains


def _domain_row(domain, all_apps):
    """Return the ordered column tuple for one domain summary: DOMAIN
    ENVIRONMENT STATUS TYPE TARGET, plus a leading APP when
    ``all_apps``.
    """
    routing = domain.get('Routing') or {}
    alias = routing.get('alias') or {}
    redirect = routing.get('redirect') or {}

    environment = (
        '-'
        if redirect
        else parse_env_from_alias_arn(alias.get('AliasArn')) or '-'
    )
    status = status_to_word(domain.get('DomainStatus')).capitalize()
    cols = [
        domain.get('DomainName') or '',
        environment,
        status,
        CUSTOM_TYPE,
        routing_target(routing),
    ]
    if all_apps:
        cols = [domain.get('AppName') or ''] + cols
    return tuple(cols)


def _default_domain_row(default_domain, all_apps):
    """Return the ordered column tuple for one Amplify-provided domain.

    Built from a leader alias rather than a domain association, so
    there's no ``DomainStatus``: the URL only exists once serving, which
    is why ``Active`` is hardcoded here.
    """
    env = default_domain.get('EnvironmentName') or '-'
    cols = [
        default_domain.get('DomainName') or '',
        env,
        'Active',
        DEFAULT_TYPE,
        _ENVIRONMENT_TARGET.format(environment=env),
    ]
    if all_apps:
        cols = [default_domain.get('AppName') or ''] + cols
    return tuple(cols)


def _row_sort_key(row):
    """Order rows the way the console does: Custom before Default, then
    by environment (production, preview, other), then by domain name.
    Single-app rows only -- see :func:`_print_domain_table`.
    """
    domain_name, environment, _status, type_label = row[:4]
    return (
        0 if type_label == CUSTOM_TYPE else 1,
        _ENV_SORT_PRIORITY.get(environment, _OTHER_ENV_PRIORITY),
        domain_name,
    )


def _print_domain_table(domains, all_apps, default_domains=(), app_name=None):
    """Emit the aligned domain table to stdout, or a sentence saying there
    are no domains, as ``network list`` does."""
    if not domains and not default_domains:
        if all_apps:
            sys.stdout.write(
                'No custom domains in any app in this account and region.\n'
            )
        else:
            sys.stdout.write(
                f"No domains for app '{app_name}'.\n"
                "Add one with 'aws amplifygen3 domain add DOMAIN'.\n"
            )
        return
    if all_apps:
        headers = ['APP', 'DOMAIN', 'ENVIRONMENT', 'STATUS', 'TYPE', 'TARGET']
    else:
        headers = ['DOMAIN', 'ENVIRONMENT', 'STATUS', 'TYPE', 'TARGET']

    rows = [list(_domain_row(d, all_apps)) for d in domains]
    rows += [list(_default_domain_row(d, all_apps)) for d in default_domains]

    # Sorting is single-app only: it interleaves Custom/Default rows the
    # way the console does, which --all-apps has none of -- sorting
    # there would only scramble the per-app grouping the service returned.
    if not all_apps:
        rows.sort(key=_row_sort_key)

    write_table(sys.stdout, headers, rows)
