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
"""``aws amplifygen3 deployment promote`` — make a past deployment active.

Repoints the environment's domain pointer (the ENVIRONMENT-type leader
alias) at the given deployment via ``UpdateAliasRouting``. The promoted
deployment serves traffic with no rebuild, and the change reaches all
visitors in about 5 to 10 seconds. The previously active deployment stays in
history and can be re-promoted, so this is the rollback / roll-forward path.
"""

import sys

from awscli.customizations.amplifygen3.api import (
    AmplifyApiClient,
    check_deployment_environment,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.deploy.control import (
    update_routing_outside_a_rollout,
)
from awscli.customizations.amplifygen3.deploy.deployer import (
    note_traffic_propagation,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)


class DeploymentPromoteCommand(AmplifyBaseCommand):
    NAME = 'promote'
    DESCRIPTION = (
        'Make an earlier deployment the environment\'s active '
        'deployment, the one its environment URL serves. Use this to '
        'roll back, or forward, to a specific deployment. Nothing is '
        'rebuilt, and the change reaches all visitors in about 5 to 10 '
        'seconds. The previously active deployment stays in history and '
        'can be promoted again later. The deployment you promote must '
        'have succeeded.\n'
        '\n'
        'To go back to the previous deployment without looking up its '
        'ID, use ``aws amplifygen3 rollback``.\n'
        '\n'
        'While a gradual rollout is in progress the command fails (exit '
        '251): stop the rollout first with ``aws amplifygen3 deployment '
        'abort``, or wait for it to finish.'
    )
    ARG_TABLE = [
        {
            'name': 'id',
            'cli_type_name': 'string',
            'required': True,
            'help_text': (
                'ID of the deployment to promote. It must be a deployment '
                'of the --env environment; an ID of another environment '
                'fails with a not-found error. Find IDs with '
                '``aws amplifygen3 deployment list``.'
            ),
        },
        {
            'name': 'env',
            'cli_type_name': 'string',
            'default': 'preview',
            'required': False,
            'help_text': (
                'Environment the deployment belongs to. Defaults to '
                'preview. Shorthand: -e.'
            ),
        },
        {
            'name': 'app',
            'cli_type_name': 'string',
            'default': None,
            'required': False,
            'help_text': (
                'App name. If omitted, the name is read from the config '
                'file (amplify.jsonc by default, see --config), then '
                'package.json in the current directory, then the '
                'current directory name. Shorthand: -a.'
            ),
        },
        {
            'name': 'config',
            'cli_type_name': 'string',
            'default': 'amplify.jsonc',
            'required': False,
            'help_text': (
                'Path to the configuration file to read the app name '
                'from when --app is not passed. Defaults to '
                'amplify.jsonc in the current directory. Shorthand: -c.'
            ),
        },
    ]

    # Flags that also accept a short form. ARG_TABLE stays the single
    # source of help text and defaults; _build_arg_table re-binds these
    # entries in place so argparse accepts both forms.
    _SHORT_ALIASES = {'env': '-e', 'app': '-a', 'config': '-c'}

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
        app_name = resolve_app_name(
            parsed_args.app,
            parsed_args.config,
        )
        environment = parsed_args.env
        deployment_id = parsed_args.id

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # UpdateAliasRouting accepts any succeeded deployment of the app,
        # so a preview build could serve production with preview's
        # variables. Refuse an id of another environment before the write.
        deployment = api.get_deployment(app_name, environment, deployment_id)
        check_deployment_environment(
            deployment,
            app_name,
            environment,
            deployment_id,
        )

        # Resolve the leader alias by TYPE (Type == 'ENVIRONMENT') to get
        # its real name, so custom environments (alias named
        # ``env-<name>``) promote correctly instead of guessing the name
        # from the environment string.
        alias = api.get_environment_alias(app_name, environment)
        alias_name = (alias or {}).get('AliasName')
        if not alias_name:
            raise AmplifyResourceNotFoundError(
                f"Environment '{environment}' has no active deployment "
                f'yet. Deploy to this environment before promoting.'
            )
        response = update_routing_outside_a_rollout(
            api,
            app_name,
            environment,
            alias_name,
            deployment_id,
            'promote',
        )

        # UpdateAliasRouting now returns only GradualRolloutState, so the
        # URL comes from the leader alias resolved above rather than from
        # the response. An alias URL is stable across a routing change, so
        # the pre-update read is still accurate. Both output modes read it
        # from here: dropping it from the JSON payload would silently
        # break scripts that pick ``Url`` out of the response.
        url = (alias or {}).get('Url')

        if wants_structured_output(parsed_globals):
            response.pop('ResponseMetadata', None)
            if url:
                response.setdefault('Url', url)
            self._display_structured(response, parsed_globals)
        else:
            sys.stdout.write(
                f"{CHECK_MARK} Promoted deployment '{deployment_id}' in "
                f"environment '{environment}'. It is now the active "
                f"deployment.\n"
            )
            if url:
                sys.stdout.write(f'  Visit:  {url}\n')
        note_traffic_propagation()
        return 0
