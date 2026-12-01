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
"""``aws amplifygen3 access-control get`` — dual-scope view.

Without ``-e``/``--env`` (app scope) it renders the app's identity
provider plus every access-control-enabled environment; with ``-e``/
``--env`` (environment scope) it shows the config for that single environment
and exits 249 when access control is not enabled there. Neither path prints the
OIDC client secret."""

from collections import OrderedDict

from awscli.customizations.amplifygen3.access_control.utils import (
    render_access_control_detail,
    render_app_access_control_view,
    resolve_app_or_raise,
    reverse_spellings,
    reverse_summary_spellings,
    scrub_secrets,
)
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.output import (
    strip_response_metadata,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.app.utils import (
    APP_ARG_HELP_TEXT,
    validate_aws_credentials,
)


class GetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Show the access control setup of an app or of one environment.\n'
        '\n'
        "Without -e, shows the app's identity provider and every "
        'environment that has access control on. With -e, shows the '
        "environment's scope, rule, rule conditions, and status, and "
        'fails if access control is not on for it. The OIDC client '
        'secret is never shown.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()
        arg_table['app'] = _ShortAliasArgument(
            name='app',
            short_name='-a',
            help_text=APP_ARG_HELP_TEXT,
            required=False,
        )
        arg_table['env'] = _ShortAliasArgument(
            name='env',
            short_name='-e',
            help_text=(
                'Environment to show. If omitted, the command shows the '
                'identity provider and the environments that have access '
                'control on. Shorthand: -e.'
            ),
            required=False,
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        app_name = resolve_app_or_raise(parsed_args.app)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        if parsed_args.env:
            return self._get_env(api, app_name, parsed_args, parsed_globals)
        return self._get_app(api, app_name, parsed_globals)

    def _get_env(self, api, app_name, parsed_args, parsed_globals):
        response = api.get_access_control(app_name, parsed_args.env)

        if wants_structured_output(parsed_globals):
            # reverse_spellings so scripted output matches the human
            # renderer below, which reverse-maps Scope/Rule inline.
            self._display_structured(
                scrub_secrets(
                    reverse_spellings(strip_response_metadata(response))
                ),
                parsed_globals,
            )
        else:
            render_access_control_detail(response)
        return 0

    def _get_app(self, api, app_name, parsed_globals):
        try:
            idp_response = api.get_identity_provider_config(app_name)
        except AmplifyResourceNotFoundError:
            idp_response = None

        summaries = api.list_access_controls(app_name)

        if wants_structured_output(parsed_globals):
            # Same vocabulary as `access-control list` and as the human
            # view below: Scope/Rule in CLI spellings, not wire enums.
            payload = {
                'IdentityProvider': None,
                'AccessControls': reverse_summary_spellings(summaries),
            }
            if idp_response is not None:
                # Nested, so the formatter's top-level ResponseMetadata
                # strip does not reach it.
                payload['IdentityProvider'] = strip_response_metadata(
                    idp_response
                )
            self._display_structured(scrub_secrets(payload), parsed_globals)
        else:
            render_app_access_control_view(idp_response, summaries)
        return 0
