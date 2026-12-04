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
"""``aws amplifygen3 domain add`` -- associate a custom domain with an app.

Creates a DomainAssociation, mapping ``<domain>`` to an environment
(alias routing) or configuring a redirect (``--redirect-to``, whose kind
``--status-code`` sets; 301 when omitted), and prints the DNS records
the customer must configure.

``DnsManagementType`` is required on the wire. When ``--dns-type`` is
omitted it's auto-detected via a Route 53 walk-up: a matching public
hosted zone in the caller's account means ``route53`` (the service creates
the records automatically); otherwise it defaults to ``manual``.
``ns-delegation`` is never auto-selected.

The DNS records are usually generated a few seconds after create, so
``add`` polls ``GetDomainAssociation`` briefly (best-effort, bounded)
rather than requiring a follow-up ``amplifygen3 domain get``.
"""

import sys

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import (
    AmplifyApiClient,
    configured_region,
)
from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    safe_stderr_write,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.domain.utils import (
    DNS_TYPE_CHOICES,
    _build_domain_arg,
    _build_app_config_args,
    _build_status_code_arg,
    _resolve_app_or_exit,
    build_routing,
    format_status_code_suffix,
    poll_for_dns_records,
    render_dns_records,
    resolve_dns_type,
    status_to_word,
    validate_domain_name,
    validate_redirect_target,
)
from awscli.customizations.amplifygen3.exceptions import (
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    IN_PROGRESS_MARK,
)
from awscli.customizations.amplifygen3.output import (
    NextStep,
    next_steps_text,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.resource_tags import (
    build_tag_argument,
    parse_tag_args,
)


_DEFAULT_ENV = 'preview'


class DomainAddCommand(AmplifyBaseCommand):
    NAME = 'add'
    DESCRIPTION = (
        'Add a custom domain to an app. The domain either serves an '
        'environment (preview by default) or, with --redirect-to, '
        'redirects to another domain of the app.\n'
        '\n'
        'The command then prints the DNS records to set up. If the '
        'domain\'s hosted zone is in Route 53 in your account, Amplify '
        'creates the records for you; otherwise add them at your DNS '
        'provider. Check when the domain is ready with '
        '``aws amplifygen3 domain verify``.'
    )

    def _build_arg_table(self):
        arg_table = _build_domain_arg(
            help_text='Domain to add, for example www.example.com.'
        )
        arg_table['env'] = _ShortAliasArgument(
            name='env',
            short_name='-e',
            help_text=(
                'Environment the domain serves. Defaults to preview. '
                'Cannot be combined with --redirect-to. Shorthand: -e.'
            ),
            default=None,
            required=False,
        )
        arg_table['dns-type'] = CustomArgument(
            name='dns-type',
            help_text=(
                "How the domain's DNS records are managed: 'route53' "
                '(Amplify creates them in your Route 53 hosted zone), '
                "'manual' (you add them at your DNS provider), or "
                "'ns-delegation' (you point the domain to Amplify's "
                'nameservers at your registrar). If omitted, '
                "'route53' is used when a matching Route 53 hosted zone "
                "is in your account, otherwise 'manual'."
            ),
            choices=list(DNS_TYPE_CHOICES),
            default=None,
            required=False,
        )
        arg_table['redirect-to'] = CustomArgument(
            name='redirect-to',
            help_text=(
                'Redirect the domain to this domain instead of serving '
                'an environment. The target must be an active domain of '
                'the same app. Uses status code 301 unless you pass '
                '--status-code.'
            ),
            required=False,
        )
        arg_table.update(
            _build_status_code_arg('Requires --redirect-to. Defaults to 301.')
        )
        arg_table.update(_build_app_config_args())
        arg_table['tag'] = build_tag_argument(
            'domain',
            note=(
                'The tags go on the domain in Amplify, not on its Route 53 '
                'hosted zone.'
            ),
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        redirect_to = parsed_args.redirect_to
        status_code = parsed_args.status_code
        # Mutually exclusive: a redirect domain has no environment.
        if redirect_to and parsed_args.env:
            raise ValidationError(
                '--redirect-to and -e/--env are mutually exclusive (a '
                'redirect domain has no environment).'
            )
        # A new domain has no existing redirect whose code could be
        # changed, so a status code needs a target in the same command.
        if status_code and not redirect_to:
            raise ValidationError(
                '--status-code requires --redirect-to (only a redirect '
                'has a status code, and a new domain has no existing '
                'redirect to change).'
            )
        domain = validate_domain_name(parsed_args.domain)
        if redirect_to:
            redirect_to = validate_domain_name(redirect_to)
        tags = parse_tag_args(getattr(parsed_args, 'tag', None))
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # A redirect target must already be an active domain in this
        # app (matches the console).
        if redirect_to:
            validate_redirect_target(api, app_name, redirect_to)

        env = parsed_args.env or _DEFAULT_ENV
        region = configured_region(self._session, parsed_globals)

        dns_management_type = resolve_dns_type(
            parsed_args.dns_type,
            domain,
            self._session,
            region,
            parsed_globals,
        )
        routing = build_routing(
            api, app_name, env, redirect_to, status_code=status_code
        )

        response = api.create_domain_association(
            app_name, domain, routing, dns_management_type, tags=tags
        )

        if wants_structured_output(parsed_globals):
            _fill_dns_records(
                api, app_name, domain, dns_management_type, response
            )
            response.pop('ResponseMetadata', None)
            self._display_structured(response, parsed_globals)
            return 0

        # Print the confirmation before polling for records, so the
        # customer sees the domain was added immediately.
        _print_add_summary(
            domain,
            app_name,
            env,
            redirect_to,
            dns_management_type,
            response,
            status_code=(routing.get('redirect') or {}).get('StatusCode'),
        )
        if _needs_dns_records(dns_management_type, response):
            safe_stderr_write('\nWaiting for DNS records...\n')
            _fill_dns_records(
                api, app_name, domain, dns_management_type, response
            )
        _print_dns_records(domain, dns_management_type, response)
        return 0


def _needs_dns_records(dns_type, response):
    """Return True when the records to configure are still missing.
    ``ROUTE_53`` domains never need them -- the service creates them itself.
    """
    return dns_type != 'ROUTE_53' and not response.get('DnsRecords')


def _fill_dns_records(api, app_name, domain, dns_type, response):
    """Populate ``response['DnsRecords']`` by polling, if missing.
    Mutates ``response`` in place so both output modes see the records.
    """
    if not _needs_dns_records(dns_type, response):
        return
    records = poll_for_dns_records(api, app_name, domain)
    if records:
        response['DnsRecords'] = records


def _print_add_summary(
    domain, app_name, env, redirect_to, dns_type, response, status_code=None
):
    """Render the success confirmation block to stdout (everything known
    at create time; DNS records are rendered separately once resolved).
    """
    status_word = status_to_word(response.get('DomainStatus')).capitalize()

    lines = []
    if dns_type == 'ROUTE_53':
        lines.append(
            f'{CHECK_MARK} Detected Route 53 hosted zone for {domain}'
        )
        lines.append(
            f'{IN_PROGRESS_MARK} Creating DNS records in your hosted zone'
        )
        lines.append(f'{IN_PROGRESS_MARK} Certificate provisioning started')
    else:
        lines.append(f"{CHECK_MARK} Added {domain} to app '{app_name}'")
    lines.append('')
    lines.append(f'  Domain:       {domain}')
    if redirect_to:
        lines.append(
            f'  Redirect:     {redirect_to}'
            f'{format_status_code_suffix(status_code)}'
        )
    else:
        lines.append(f'  Environment:  {env}')
    lines.append(f'  Status:       {status_word}')
    sys.stdout.write('\n'.join(lines) + '\n')


def _print_dns_records(domain, dns_type, response):
    """Render the records to configure and the follow-up commands.

    ``route53`` prints nothing (the service creates the records itself); for
    other modes, points at ``get`` to retrieve the records if the poll
    didn't get them in time.
    """
    records = ''
    if dns_type != 'ROUTE_53':
        records = render_dns_records(response)
        if records:
            sys.stdout.write('\n' + records + '\n')

    if dns_type != 'ROUTE_53' and not records:
        first = 'Get your DNS records'
    else:
        first = 'Check status'
    sys.stdout.write(
        '\n'
        + next_steps_text(
            [
                NextStep(first, f'aws amplifygen3 domain get {domain}'),
                NextStep(
                    'Wait until done',
                    f'aws amplifygen3 domain verify {domain} --watch',
                ),
            ]
        )
    )
