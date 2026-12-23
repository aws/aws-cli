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
"""``aws amplifygen3 integration disconnect`` — disconnect an
integration from an app environment."""

import sys

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import (
    AmplifyApiClient,
    resolve_sts_region,
)
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
    UnexpectedResponseError,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.arn_utils import build_environment_arn
from awscli.customizations.amplifygen3.integration.utils import (
    EFFECT_REMOVED,
    _ShortAliasArgument,
    _validate_connect_env,
    _validate_connect_name,
    render_redeploy_note,
    resolve_resource_region,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.clients import create_aux_client


class IntegrationDisconnectCommand(AmplifyBaseCommand):
    NAME = 'disconnect'
    DESCRIPTION = (
        'Disconnect an integration from an app\'s environment. The '
        'integration itself is kept and stays connected to any other '
        'environments. The app keeps the integration\'s environment '
        'variables until the environment is deployed again. If the '
        'integration is not connected to the environment, the command '
        'does nothing.'
    )
    ARG_TABLE = [
        {
            'name': 'name',
            'help_text': (
                'Name of the integration to disconnect. Shorthand: -n.'
            ),
            'required': True,
        },
        {
            'name': 'env',
            'help_text': (
                'Environment to disconnect the integration from, such '
                'as preview or production. Shorthand: -e.'
            ),
            'required': True,
        },
        {
            'name': 'app',
            'help_text': (
                'App name. If omitted, the name is read from the config '
                'file (amplify.jsonc by default, see --config), then '
                'package.json in the current directory, then the '
                'current directory name. Shorthand: -a.'
            ),
            'required': False,
        },
        {
            'name': 'config',
            'help_text': (
                'Path to the configuration file to read the app name '
                'from when --app is not passed. Defaults to '
                'amplify.jsonc in the current directory. Shorthand: -c.'
            ),
            'required': False,
        },
    ]

    # Flags that also accept a short form. ARG_TABLE stays the single
    # source of help text; _build_arg_table re-binds these entries in
    # place so argparse accepts both forms.
    _SHORT_ALIASES = {
        'name': '-n',
        'env': '-e',
        'app': '-a',
        'config': '-c',
    }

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
        name = _validate_connect_name(parsed_args.name)
        env = _validate_connect_env(parsed_args.env)

        try:
            app_name = resolve_app_name(
                parsed_args.app,
                parsed_args.config or 'amplify.jsonc',
            )
        except AmplifyError as e:
            raise ValidationError(
                'Could not resolve app name. Pass --app, run '
                "from a directory with amplify.jsonc, or run 'aws amplifygen3 "
                "create' first."
            ) from e

        validate_aws_credentials(self._session, parsed_globals)

        # Resource region used to build the EnvironmentArn.
        region = resolve_resource_region(parsed_globals, self._session)

        account_id = self._get_account_id(parsed_globals)
        if not account_id:
            raise AuthError(
                'Could not determine your AWS account ID.',
                hint='Check that your AWS credentials are configured.',
            )

        # parsed_globals.region is forwarded as-is (None leaves the
        # session's configured region, which is what ``region`` above
        # resolves to); ``region`` is only for the EnvironmentArn.
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        current = api.get_integration_configuration(name)

        if current is None:
            raise AmplifyResourceNotFoundError(
                f"Integration '{name}' not found."
            )

        integration_arn = current['IntegrationArn']
        environment_arn = build_environment_arn(
            region=region,
            account_id=account_id,
            app_name=app_name,
            env_name=env,
        )

        connections = api.list_integration_connections(
            integration_arn=integration_arn,
            environment_arn=environment_arn,
        )

        if len(connections) == 0:
            self._render_success(
                parsed_args,
                parsed_globals,
                response=None,
                name=name,
                env=env,
                app_name=app_name,
                idempotent_skip=True,
            )
            return 0

        if len(connections) > 1:
            # The call succeeded and returned a shape the API does not
            # allow, so it is the service's: the exit code stays
            # unclassified (there is no honest narrower one), and nothing
            # the caller can fix.
            raise UnexpectedResponseError(
                f"Multiple connections found for integration '{name}' "
                f"in environment '{env}'. This is unexpected; please "
                f"contact the Amplify service team.",
            )

        connection_id = connections[0]['ConnectionId']

        response = api.delete_integration_connection(connection_id)

        # Race: the connection was deleted between the lookup and the
        # delete. Wrapper returns None on 404. Treat as idempotent skip
        # so the user sees "Nothing to do." rather than a "Disconnected"
        # claim that would misrepresent what this CLI invocation did.
        idempotent_skip = response is None
        self._render_success(
            parsed_args,
            parsed_globals,
            response=response,
            name=name,
            env=env,
            app_name=app_name,
            idempotent_skip=idempotent_skip,
        )
        return 0

    def _get_account_id(self, parsed_globals=None):
        try:
            sts = create_aux_client(
                self._session,
                'sts',
                parsed_globals,
                region_name=resolve_sts_region(self._session),
            )
            return sts.get_caller_identity().get('Account', '')
        except Exception:
            return ''

    def _render_success(
        self,
        parsed_args,
        parsed_globals,
        response,
        *,
        name,
        env,
        app_name,
        idempotent_skip,
    ):
        if wants_structured_output(parsed_globals):
            if idempotent_skip:
                payload = {
                    'IntegrationName': name,
                    'Disconnected': False,
                    'Reason': 'NotConnected',
                }
            else:
                response.pop(
                    "ResponseMetadata", None
                )  # Remove AWS call metadata
                payload = response
            self._display_structured(payload, parsed_globals)
            return

        if idempotent_skip:
            sys.stdout.write(
                f"Integration '{name}' is not connected to environment "
                f"'{env}' in app '{app_name}'. Nothing to do.\n"
            )
        else:
            sys.stdout.write(
                f"{CHECK_MARK} Disconnected integration '{name}' from "
                f"environment '{env}' in app '{app_name}'\n"
            )
            # The running app keeps the integration's variables until
            # the environment is deployed again -- hence EFFECT_REMOVED
            # rather than the connect wording, which would claim they
            # are not there yet. Nothing to apply on the
            # idempotent-skip path, which changed nothing.
            render_redeploy_note(
                sys.stdout,
                envs=[env],
                effect=EFFECT_REMOVED,
            )
