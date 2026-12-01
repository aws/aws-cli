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
"""``aws amplifygen3 access-control list`` — list every environment with
access control enabled in an app. The client auto-paginates."""

from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.access_control.utils import (
    render_access_control_table,
    resolve_app_or_raise,
    reverse_summary_spellings,
)
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.app.utils import (
    APP_ARG_HELP_TEXT,
    validate_aws_credentials,
)


class ListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        'List the environments of an app that have access control on, '
        'with the identity provider, rule, scope, and status of each. '
        'Rule conditions are not shown; see them with '
        '``aws amplifygen3 access-control get -e NAME``.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()
        arg_table['app'] = _ShortAliasArgument(
            name='app',
            short_name='-a',
            help_text=APP_ARG_HELP_TEXT,
            required=False,
        )
        arg_table['max-results'] = CustomArgument(
            name='max-results',
            cli_type_name='integer',
            help_text=(
                'Number of environments to fetch per request, from 1 to '
                '100. All environments are listed either way.'
            ),
            required=False,
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        return self._list(parsed_args, parsed_globals)

    def _list(self, parsed_args, parsed_globals):
        app_name = resolve_app_or_raise(parsed_args.app)

        max_results = parsed_args.max_results
        if max_results is not None:
            try:
                max_results = int(max_results)
            except (TypeError, ValueError):
                raise ValidationError('--max-results must be an integer.')
            if not 1 <= max_results <= 100:
                raise ValidationError(
                    '--max-results must be between 1 and 100.'
                )

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        summaries = api.list_access_controls(
            app_name,
            max_results=max_results,
        )

        if wants_structured_output(parsed_globals):
            self._display_structured(
                reverse_summary_spellings(summaries), parsed_globals
            )
        else:
            render_access_control_table(summaries)
        return 0
