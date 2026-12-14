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
"""``aws amplifygen3 domain get`` -- show the state of one custom domain.

Fetches a DomainAssociation and renders its status, routing,
DNS-management mode, ownership/certificate state, and the DNS records
the customer must configure. ``--output json`` passes the payload
through with ``ResponseMetadata`` removed.
"""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.domain.utils import (
    _build_domain_arg,
    _build_app_config_args,
    _resolve_app_or_exit,
    parse_env_from_alias_arn,
    format_status_code_suffix,
    render_dns_records,
    status_to_word,
    validate_domain_name,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.resource_tags import (
    TAGS_MEMBER,
    build_include_tags_argument,
    read_tags,
    tag_block,
    wants_tags,
)


# Reverse of the user-facing ``--dns-type`` choice -> enum map, for
# rendering the DNS-management mode back in the user's vocabulary.
_DNS_TYPE_TO_WORD = {
    'ROUTE_53': 'route53',
    'MANUAL': 'manual',
    'NS_DELEGATION': 'ns-delegation',
}


def _humanize_enum(value):
    """Render a status enum as a human phrase, e.g.
    ``PENDING_VALIDATION`` -> ``Pending validation``.
    """
    return (value or '').replace('_', ' ').capitalize()


class DomainGetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Show one custom domain: its status, the environment it serves '
        'or the domain it redirects to, how its DNS is managed, the '
        'state of its ownership check and certificate, and the DNS '
        'records to set up.'
    )

    def _build_arg_table(self):
        arg_table = _build_domain_arg(
            help_text='Domain to show, for example www.example.com.'
        )
        arg_table.update(_build_app_config_args())
        arg_table['include-tags'] = build_include_tags_argument('domain')
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        domain = validate_domain_name(parsed_args.domain)
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        response = api.get_domain_association(app_name, domain)
        tags = None
        if wants_tags(parsed_args):
            tags = read_tags(
                api,
                response.get('DomainAssociationArn'),
                f"domain '{domain}' of app '{app_name}'",
            )

        if wants_structured_output(parsed_globals):
            response.pop('ResponseMetadata', None)
            if tags is not None:
                response[TAGS_MEMBER] = tags
            self._display_structured(response, parsed_globals)
            return 0

        _print_domain_detail(response, app_name)
        if tags is not None:
            sys.stdout.write('\n' + tag_block(tags, 'Tags:'))
        return 0


def _routing_type_and_target(routing):
    """Return ``(type_label, target_or_None, status_code_or_None)`` for
    a ``Routing`` union: ``('Serving', None, None)`` for alias routing,
    or ``('Redirect', <url>, <code>)`` for redirect routing.
    """
    routing = routing or {}
    redirect = routing.get('redirect') or {}
    if redirect:
        return (
            'Redirect',
            redirect.get('TargetUrl', ''),
            redirect.get('StatusCode'),
        )
    return 'Serving', None, None


_SECTION_HEADER = 'Domain association:'
_SECTION_INDENT = '  '


def _indent_block(text):
    """Indent every non-empty line of ``text`` by ``_SECTION_INDENT``."""
    return '\n'.join(
        _SECTION_INDENT + line if line else line for line in text.split('\n')
    )


def _print_domain_detail(response, app_name):
    """Render the human-readable detail block to stdout. Missing
    optional fields render as ``-``.
    """
    routing = response.get('Routing') or {}
    alias = routing.get('alias') or {}
    type_label, target, status_code = _routing_type_and_target(routing)

    if type_label == 'Redirect':
        environment = '-'
        label = f'Redirect{format_status_code_suffix(status_code)}'
        type_display = f'{label} \u2192 {target}' if target else label
    else:
        environment = parse_env_from_alias_arn(alias.get('AliasArn')) or '-'
        type_display = 'Serving'

    status = response.get('DomainStatus', '')
    status_word = status_to_word(status).capitalize()
    dns_type = _DNS_TYPE_TO_WORD.get(
        response.get('DnsManagementType'),
        response.get('DnsManagementType') or '-',
    )

    # Width padding for the labels; must exceed 'Status detail:' (14).
    label = 15
    lines = [
        f"{'Domain:'.ljust(label)}{response.get('DomainName', '-')}",
        f"{'App:'.ljust(label)}{response.get('AppName', app_name)}",
        f"{'Environment:'.ljust(label)}{environment}",
        f"{'Status:'.ljust(label)}{status_word}",
        f"{'Type:'.ljust(label)}{type_display}",
        f"{'DNS type:'.ljust(label)}{dns_type}",
    ]
    # Ownership/certificate only shown when reported: the service omits
    # OwnershipVerificationStatus for ns-delegation domains, where a
    # bare '-' would look like missing data instead of not applicable.
    ownership_status = response.get('OwnershipVerificationStatus')
    if ownership_status:
        lines.append(
            f"{'Ownership:'.ljust(label)}{_humanize_enum(ownership_status)}"
        )
    certificate_status = response.get('CertificateStatus')
    if certificate_status:
        lines.append(
            f"{'Certificate:'.ljust(label)}"
            f"{_humanize_enum(certificate_status)}"
        )
    message = response.get('StatusMessage')
    if status_word == 'Error' and message:
        lines.append(f"{'Status detail:'.ljust(label)}{message}")

    sys.stdout.write(
        _SECTION_HEADER + '\n' + _indent_block('\n'.join(lines)) + '\n'
    )

    # Indented here rather than inside render_dns_records, which is
    # shared with add/edit and prints the block unindented there.
    records = render_dns_records(response)
    if records:
        sys.stdout.write('\nDNS records:\n' + _indent_block(records) + '\n')
