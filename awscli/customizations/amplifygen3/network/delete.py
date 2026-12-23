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
"""``aws amplifygen3 network delete`` -- delete an egress network connector.

Deletes an account- and region-scoped egress connector via the
``DeleteNetworkConnector`` API operation. Deletion is asynchronous: on
acceptance the connector enters ``DELETING`` and the command returns
RC 0.

Confirmation is required before the wire call, via the shared
``--yes``/``-y`` gate (see
:func:`~awscli.customizations.amplifygen3.prompts.confirm_deletion`):
without it, an interactive session is asked a plain ``y/N`` question
naming the connector; a headless (CI) session must pass ``--yes``/``-y``
since there is no prompt to answer. Declining -- any reply other than
``y``/``yes``, including a blank line -- is a successful no-op (RC 0),
not a usage error.

Two behaviors distinguish ``delete`` from the other connector commands:

  * **Idempotent no-op on an unknown connector**:
    ``ResourceNotFoundException`` from the service is treated as success
    (RC 0) so deleting an already-absent connector is a no-op.
  * **Refuse while attached**: when the connector is still referenced
    by an environment the service returns ``ResourceConflictException``; the
    command surfaces the conflict, instructs the user to run
    ``amplifygen3 network disconnect`` first, and exits with the mapped
    conflict RC. The conflict message enumerates the blocking
    environments (name + owning app + how the connector is used) by
    calling ``GetEnvironmentsForNetworkConnector``. The enumeration is
    best-effort: if the lookup itself fails the generic service conflict
    reason is surfaced unchanged, so a secondary failure never masks the
    real error.

Options:

  * ``-n`` / ``--name`` -- name of the connector to delete (required).
  * ``-y`` / ``--yes``  -- skip the confirmation prompt.
"""

import sys
from collections import OrderedDict

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import (
    CROSS_MARK,
    IN_PROGRESS_MARK,
    build_yes_flag_argument,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.network.utils import (
    format_attachment_conflict,
    prompt_for_required_option,
    strip_transport_metadata,
    validate_connector_name,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.prompts import confirm_deletion


__all__ = [
    'NetworkDeleteCommand',
]


class NetworkDeleteCommand(AmplifyBaseCommand):
    NAME = 'delete'
    DESCRIPTION = (
        'Delete a network connector, after asking for confirmation. '
        'Deletion takes a while: the connector enters DELETING. Deleting '
        'a connector that does not exist does nothing. A connector that '
        'is still attached to environments cannot be deleted; the command '
        'lists those environments, and you detach it from each with '
        '``aws amplifygen3 network disconnect``.\n'
        '\n'
        'The command asks y/N before deleting. Pass --yes to skip the '
        'prompt; it is required in a headless session such as CI '
        '(CI=true), where there is no prompt to answer.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()

        # -n / --name: name of the connector to delete (required). Not
        # marked required at the argparse layer so a missing value can be
        # prompted for / headless-rejected in _execute, matching the
        # create / edit commands.
        arg_table['name'] = _ShortAliasArgument(
            name='name',
            short_name='-n',
            required=False,
            help_text=(
                'Name of the connector to delete. If omitted, the command '
                'prompts for it; in CI you must pass it. Shorthand: -n.'
            ),
        )
        # Not required at the argparse layer so _execute can prompt;
        # flagged for the docs so the help shows [required].
        arg_table['name']._DOCUMENT_AS_REQUIRED = True
        arg_table['yes'] = build_yes_flag_argument('network connector')

        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        """Delete a connector, honoring the idempotent / conflict semantics.

        Flow:

          1. Validate AWS credentials up front so a missing / expired
             credential fails with ``AuthError`` before any other work.
          2. Resolve ``--name`` -- prompt when interactive or fail fast
             with a specific stderr message when headless -- then
             shape-validate it.
          3. Confirm the deletion via the shared ``--yes``/``-y`` gate.
             Declining prints a cancellation notice and exits 0 without
             any wire call.
          4. Call ``DeleteNetworkConnector``. On acceptance the connector
             enters ``DELETING``; print the name and status ``deleting``
             and exit RC 0.
          5. ``ResourceNotFoundException`` (mapped by the API client to
             ``AmplifyResourceNotFoundError``) is treated as an
             idempotent no-op: print that there is nothing to delete and
             exit RC 0.

        Service-conflict surfacing: when the connector is still attached to
        one or more environments the service returns
        ``ResourceConflictException``, which the API client maps to
        ``AmplifyResourceConflictError``. That conflict is caught here
        only to enrich it: the reverse lookup
        (``GetEnvironmentsForNetworkConnector``) names the environments
        that block the delete, and the enumerated message is reworded
        onto the same ``AmplifyResourceConflictError`` so the class and
        its exit code survive the enrichment. When the reverse lookup
        fails, or reports no attachments, the original conflict error is
        re-raised unchanged so a secondary failure never masks or
        replaces the real error.
        """
        # (1) Credentials / region.
        validate_aws_credentials(self._session, parsed_globals)

        # (2) Resolve + validate the connector name. Prompt when
        # interactive or fail fast headless; then shape-validate.
        name = parsed_args.name or prompt_for_required_option(
            '--name',
            'the connector name',
            example='my-connector',
        )
        name = validate_connector_name(name)

        # (3) Confirm before any wire call. Declining is a clean no-op,
        # not an error -- the user asked not to delete anything.
        if not confirm_deletion(
            f"Delete network connector '{name}'? This action cannot be "
            f"undone.",
            skip=parsed_args.yes,
        ):
            self._print_declined(name, parsed_globals)
            return 0

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # (4) DeleteNetworkConnector. On acceptance the connector enters
        # DELETING (RC 0).
        try:
            response = api.delete_network_connector(name)
        except AmplifyResourceNotFoundError:
            # Idempotent no-op on an unknown connector: deleting an
            # already-absent connector is a success (RC 0).
            self._print_noop(name, parsed_globals)
            return 0
        except AmplifyResourceConflictError as conflict:
            # Still attached: enumerate the environments that block the
            # delete. Either way the command fails.
            self._raise_conflict(api, name, conflict)

        self._print_deleting(name, response, parsed_globals)
        return 0

    def _raise_conflict(self, api, name, conflict):
        """Raise the error for a "still attached" conflict.

        Calls ``GetEnvironmentsForNetworkConnector`` so the message names
        the environments (and their apps) still using the connector
        instead of the generic service reason, which names nothing. The
        enumeration is strictly best-effort: if the lookup raises, or comes
        back empty (the connector was detached between the two calls, or
        the conflict has another cause), the original conflict error is
        re-raised unchanged so the real error is never masked or replaced.
        Either way an ``AmplifyResourceConflictError`` reaches the base
        command envelope, which writes the reason to stderr and returns
        the mapped exit code.
        """
        try:
            attachments = api.get_environments_for_network_connector(name)
        except Exception:
            raise conflict
        if not attachments:
            raise conflict
        raise conflict.with_message(
            format_attachment_conflict(name, attachments)
        )

    def _print_deleting(self, name, response, parsed_globals):
        """Report a freshly accepted (``DELETING``) connector.

        Text form prints the connector name and status ``deleting``.
        ``--output json`` passes the ``DeleteNetworkConnector`` response
        through (transport metadata stripped), ensuring the connector name
        is present even though the delete response carries only the status.
        """
        if wants_structured_output(parsed_globals):
            payload = strip_transport_metadata(response)
            payload.setdefault('NetworkConnectorName', name)
            self._display_structured(payload, parsed_globals)
            return
        status = (response.get('Status') or 'DELETING').lower()
        sys.stdout.write(
            f"{IN_PROGRESS_MARK} Deleting network connector '{name}'\n"
        )
        sys.stdout.write(f'  Status: {status}\n')

    def _print_declined(self, name, parsed_globals):
        """Report a declined confirmation ("not deleted").

        Reached when :func:`confirm_deletion` returns ``False``. Mirrors
        the other two renderers' structured/text split so a structured
        caller (``--output json`` / ``--query``) still gets exactly one
        JSON document on stdout instead of the plain-text notice, which
        would otherwise break the JSON-only stdout contract.
        """
        if wants_structured_output(parsed_globals):
            payload = {
                'NetworkConnectorName': name,
                'deleted': False,
            }
            self._display_structured(payload, parsed_globals)
            return
        sys.stdout.write(f"Network connector '{name}' was not deleted.\n")

    def _print_noop(self, name, parsed_globals):
        """Report the idempotent no-op for an unknown connector.

        Deleting a connector that does not exist is treated as success:
        the text form states there is nothing to delete, and ``--output
        json`` emits a small payload carrying the connector name and a
        ``not_found`` status so scripted callers can distinguish the
        no-op from an actual ``DELETING`` acceptance.
        """
        if wants_structured_output(parsed_globals):
            payload = {
                'NetworkConnectorName': name,
                'Status': 'not_found',
            }
            self._display_structured(payload, parsed_globals)
            return
        sys.stdout.write(
            f"{CROSS_MARK} Network connector '{name}' does not exist; "
            f"nothing to delete.\n"
        )
