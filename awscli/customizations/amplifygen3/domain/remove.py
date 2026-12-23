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
"""``aws amplifygen3 domain remove`` -- delete a custom domain
association, cascading to any other domain that redirects to it.

A "redirect" is just a ``DomainAssociation`` whose ``Routing`` union
points a ``TargetUrl`` at another domain in the same app. Deleting a
domain that others redirect to would otherwise leave those redirects
ACTIVE but pointing at a host that no longer resolves, so this command
finds and deletes those dependents first.

Order: validate/resolve -> credentials -> pre-flight read (DNS mode +
not-found check) -> find dependents -> confirm (naming any dependents)
-> delete dependents, then the target -> render summary + reminders.
Confirming only after dependents are known is why this command confirms
later than other ``delete`` commands -- there's nothing to name in the
prompt until a wire call finds them.
"""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    IN_PROGRESS_MARK,
    build_yes_flag_argument,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.prompts import confirm_deletion
from awscli.customizations.amplifygen3.domain.utils import (
    _build_domain_arg,
    _build_app_config_args,
    _resolve_app_or_exit,
    find_redirect_dependents,
    validate_domain_name,
)


class DomainRemoveCommand(AmplifyBaseCommand):
    NAME = 'remove'
    DESCRIPTION = (
        'Remove a custom domain from an app, after asking for '
        'confirmation. Any other domain of the app that redirects to '
        'this one is removed first, so no redirect is left pointing at a '
        'missing domain; the prompt names those domains. If you set up '
        'the DNS records yourself, the command reminds you to remove '
        'them.\n'
        '\n'
        'Pass --yes to skip the prompt; it is required in a headless '
        'session such as CI (CI=true), where there is no prompt to '
        'answer.'
    )

    def _build_arg_table(self):
        arg_table = _build_domain_arg(
            help_text='Domain to remove, for example www.example.com.'
        )
        arg_table.update(_build_app_config_args())
        arg_table['yes'] = build_yes_flag_argument('domain')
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

        # Pre-flight read for the DNS mode (the delete response doesn't
        # carry it) and to surface a not-found before any delete.
        existing = api.get_domain_association(app_name, domain)
        dns_type = existing.get('DnsManagementType')

        dependents = find_redirect_dependents(api, app_name, domain)
        dependent_names = [d.get('DomainName') for d in dependents]

        if not confirm_deletion(
            _confirmation_prompt(domain, app_name, dependent_names),
            skip=parsed_args.yes,
        ):
            message = f"Domain '{domain}' was not deleted."
            if wants_structured_output(parsed_globals):
                # A declined prompt still gives a structured caller one
                # document, as the other delete commands do.
                self._display_structured(
                    {
                        'DomainName': domain,
                        'AppName': app_name,
                        'deleted': False,
                        'message': message,
                    },
                    parsed_globals,
                )
                return 0
            sys.stdout.write(message + '\n')
            return 0

        dependent_dns_types = _delete_dependents(
            api, app_name, domain, dependents
        )

        response = _delete_target(api, app_name, domain, dependent_names)

        status = response.get('DomainStatus', 'DELETING')
        if wants_structured_output(parsed_globals):
            self._display_structured(
                _remove_document(
                    domain,
                    app_name,
                    status,
                    dns_type,
                    dependent_names,
                    dependent_dns_types,
                ),
                parsed_globals,
            )
            return 0
        _print_remove_summary(
            domain,
            app_name,
            status,
            dns_type,
            dependent_names,
            dependent_dns_types,
        )
        return 0


def _confirmation_prompt(domain, app_name, dependent_names):
    """Return the ``confirm_deletion`` prompt, naming any dependents that
    will be deleted first so the fan-out is disclosed up front.
    """
    if not dependent_names:
        return (
            f"Delete domain '{domain}' from app '{app_name}'? This action "
            f"cannot be undone."
        )
    listed = ', '.join(f"'{name}'" for name in dependent_names)
    plural = 's' if len(dependent_names) > 1 else ''
    return (
        f"Delete domain '{domain}' from app '{app_name}'? "
        f"{len(dependent_names)} domain{plural} currently redirect{'' if plural else 's'} "
        f"to it ({listed}) and will be deleted first, or they would be "
        f"left serving redirects to a domain that no longer resolves. "
        f"This action cannot be undone."
    )


def _delete_dependents(api, app_name, domain, dependents):
    """Delete every dependent before the target, in listing order,
    stopping at the first failure (a partial cascade is already worse
    than where the command started, so it doesn't continue). Raises
    :class:`AmplifyError` naming what was removed and what failed; the
    target is left untouched.

    Each dependent's ``DnsManagementType`` is read via a best-effort
    pre-flight call -- the listing shape doesn't carry it, and without
    this read a MANUAL/NS_DELEGATION dependent would be deleted with no
    cleanup reminder.

    Returns a ``{DomainName: DnsManagementType}`` dict for every
    dependent actually deleted, so the summary can render a reminder
    per dependent.
    """
    removed = []
    dns_types = {}
    for dependent in dependents:
        name = dependent.get('DomainName')
        try:
            existing = api.get_domain_association(app_name, name)
        except AmplifyError:
            existing = {}
        dns_types[name] = existing.get('DnsManagementType')

        try:
            api.delete_domain_association(app_name, name)
        except AmplifyError as e:
            removed_note = (
                f" (already removed: {', '.join(removed)})" if removed else ''
            )
            raise e.with_message(
                f"Failed to delete dependent redirect '{name}' while "
                f"removing '{domain}': {e}. '{domain}' was NOT deleted"
                f"{removed_note}."
            )
        removed.append(name)
    return dns_types


def _delete_target(api, app_name, domain, dependent_names):
    """Delete ``domain`` itself. On failure, reword the error to name
    any dependents already deleted by :func:`_delete_dependents` -- the
    raw error otherwise gives no indication of that partial progress.
    """
    try:
        return api.delete_domain_association(app_name, domain)
    except AmplifyError as e:
        if not dependent_names:
            raise
        raise e.with_message(
            f"Failed to delete '{domain}': {e}. Dependent redirect(s) "
            f"were already removed: {', '.join(dependent_names)}."
        )


# DNS-mode-specific cleanup sentences. Message fragments only (no
# leading "Reminder:") so _dns_reminder_line renders target and
# dependent reminders from one source of truth.
_DNS_REMINDER = {
    'MANUAL': (
        'remove the DNS records for this domain at your provider manually.'
    ),
    'NS_DELEGATION': (
        'remove the Amplify nameserver (NS) records for this domain at '
        'your registrar.'
    ),
}


def _dns_reminder_line(dns_type, *, domain_label=None):
    """Return the reminder line for ``dns_type``, or ``None`` if none
    applies (``ROUTE_53`` or an unrecognized/missing mode).
    ``domain_label``, when given, names a cascade-deleted dependent.
    """
    sentence = _DNS_REMINDER.get(dns_type)
    if not sentence:
        return None
    if domain_label:
        return f"  Reminder: for '{domain_label}', {sentence}"
    return f"  Reminder: {sentence}"


def _remove_document(
    domain,
    app_name,
    status,
    dns_type,
    dependent_names=(),
    dependent_dns_types=None,
):
    """The ``--output`` / ``--query`` form of :func:`_print_remove_summary`.

    Carries the facts the text summary is built from instead of its
    reminder sentences: each domain's ``DnsManagementType`` (left out
    when unknown, as a service response leaves out an absent member)
    tells a script which DNS records are its own to clean up.
    """
    dependent_dns_types = dependent_dns_types or {}
    document = {
        'DomainName': domain,
        'AppName': app_name,
        'deleted': True,
        'DomainStatus': status or 'DELETING',
    }
    if dns_type:
        document['DnsManagementType'] = dns_type
    deleted_redirects = []
    for name in dependent_names:
        entry = {'DomainName': name}
        if dependent_dns_types.get(name):
            entry['DnsManagementType'] = dependent_dns_types[name]
        deleted_redirects.append(entry)
    document['DeletedRedirects'] = deleted_redirects
    return document


def _print_remove_summary(
    domain,
    app_name,
    status,
    dns_type,
    dependent_names=(),
    dependent_dns_types=None,
):
    """Write the success summary plus a DNS-mode-specific reminder per
    domain that needs one (``route53`` needs none; ``manual`` and
    ``ns-delegation`` do). Names any cascade-deleted dependents first,
    each with its own reminder since DNS modes can differ.
    """
    status_label = (status or 'DELETING').replace('_', ' ').capitalize()
    dependent_dns_types = dependent_dns_types or {}
    lines = []
    if dependent_names:
        listed = ', '.join(f"'{name}'" for name in dependent_names)
        plural = 's' if len(dependent_names) > 1 else ''
        lines.append(
            f"{CHECK_MARK} Deleted dependent redirect{plural} first: {listed}"
        )
        for name in dependent_names:
            reminder = _dns_reminder_line(
                dependent_dns_types.get(name), domain_label=name
            )
            if reminder:
                lines.append(reminder)
    lines.append(
        f"{IN_PROGRESS_MARK} Removing {domain} from app '{app_name}' "
        f"(status: {status_label})"
    )
    reminder = _dns_reminder_line(dns_type)
    if reminder:
        lines.append(reminder)
    sys.stdout.write('\n'.join(lines) + '\n')
