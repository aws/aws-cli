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
"""``aws amplifygen3 integration delete`` — remove an integration
configuration, after explicit confirmation.

Confirmation is the shared ``--yes``/``-y`` gate every ``delete``
command uses (see
:func:`~awscli.customizations.amplifygen3.prompts.confirm_deletion`):
without it, an interactive session is asked a plain ``y/N`` question
naming the integration; a headless (CI) session must pass ``--yes``/
``-y`` since there is no prompt to answer. Declining is a clean no-op
(RC 0), not an error.
"""

import sys

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.integration.utils import (
    _build_name_arg_table,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    build_yes_flag_argument,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.prompts import confirm_deletion


class IntegrationDeleteCommand(AmplifyBaseCommand):
    NAME = 'delete'
    DESCRIPTION = (
        'Delete an integration, after asking for confirmation. The AWS '
        'resource it points to, such as an S3 bucket, is not deleted.\n'
        '\n'
        'An integration that is still connected to an environment '
        'cannot be deleted. Run ``aws amplifygen3 integration get '
        '--name NAME`` to see where it is connected, and remove each '
        'connection with ``aws amplifygen3 integration disconnect``. '
        'Deleting an integration that does not exist does nothing and '
        'exits 0.\n'
        '\n'
        'The command asks y/N before deleting. Pass --yes (-y) to skip '
        'the '
        'prompt; it is required in a headless session such as CI '
        '(CI=true), where there is no prompt to answer.'
    )
    ARG_TABLE = [
        {
            'name': 'name',
            'help_text': ('Name of the integration to delete. Shorthand: -n.'),
            'required': True,
        },
    ]

    def _build_arg_table(self):
        # Swap the default CustomArgument binding for `name` with
        # _ShortAliasArgument so argparse recognizes both `--name` and
        # `-n` (matches IntegrationGetCommand).
        arg_table = _build_name_arg_table(
            help_text=self.ARG_TABLE[0]['help_text'],
        )
        arg_table['yes'] = build_yes_flag_argument('integration')
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        name = parsed_args.name

        # Confirm before any wire call. Declining is a clean no-op, not
        # an error -- the user asked not to delete anything.
        if not confirm_deletion(
            f"Delete integration '{name}'? This will permanently delete "
            f"it from Amplify. This action cannot be "
            f"undone.",
            skip=parsed_args.yes,
        ):
            self._render_declined(name, parsed_globals)
            return 0

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        response = api.delete_integration_configuration(name)

        # The API wrapper returns None on a 404. Exit 0, since the
        # integration is gone either way, but don't report a delete
        # that didn't happen.
        if response is None:
            self._render_not_found(name, parsed_globals)
            return 0

        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'IntegrationName': name,
                    'deleted': True,
                },
                parsed_globals,
            )
        else:
            sys.stdout.write(f"{CHECK_MARK} Deleted integration '{name}'\n")
        return 0

    def _render_not_found(self, name, parsed_globals):
        """Emit the "no such integration" no-op output block."""
        message = (
            f"Integration '{name}' does not exist in this account and "
            f"region. Nothing to do."
        )
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'IntegrationName': name,
                    'deleted': False,
                    'message': message,
                },
                parsed_globals,
            )
            return
        sys.stdout.write(message + '\n')

    def _render_declined(self, name, parsed_globals):
        """Emit the declined-confirmation ("not deleted") output block.

        Reached when :func:`confirm_deletion` returns ``False``. A
        structured caller (``--output json`` / ``--query``) still gets
        exactly one JSON document on stdout instead of the plain-text
        notice, which would otherwise break the JSON-only stdout
        contract.
        """
        message = f"Integration '{name}' was not deleted."
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'IntegrationName': name,
                    'deleted': False,
                    'message': message,
                },
                parsed_globals,
            )
            return
        sys.stdout.write(message + '\n')
