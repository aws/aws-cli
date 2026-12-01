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
"""``aws amplifygen3 deployment disable`` — remove the preview URLs that
point at a non-active deployment.

Deletes the routing alias(es) that point at the deployment (its branch
or pull-request preview URLs), so those URLs stop serving it. The
deployment record remains in history, and the deployment's own URL (the
``DomainName`` shown by ``deployment get``) is not an alias and is not
affected at all: it keeps serving the deployment.

The environment's currently active (leader) deployment cannot be
disabled — that would take the live environment offline. Move the
environment off it first (`aws amplifygen3 deployment promote --id <id>`
or `aws amplifygen3 rollback`), then disable the old one.
"""

import sys

from awscli.customizations.amplifygen3.api import (
    AmplifyApiClient,
    check_deployment_environment,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceConflictError,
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

_ENVIRONMENT_ALIAS_TYPE = 'ENVIRONMENT'


class DeploymentDisableCommand(AmplifyBaseCommand):
    NAME = 'disable'
    DESCRIPTION = (
        'Remove the branch and pull-request preview URLs that point at '
        'a deployment, so they stop serving it. Only those URLs '
        '(routing aliases) are deleted. The deployment stays in '
        'history, and the deployment\'s own URL, the DomainName shown '
        'by ``aws amplifygen3 deployment get``, is not affected at all '
        'and keeps working. This command does not take a deployment '
        'offline. If no preview URL points at the deployment, the '
        'command does nothing.\n'
        '\n'
        'You cannot disable the environment\'s active deployment, '
        'because the environment\'s own URL points at it '
        'and removing that would take the environment offline. Switch '
        'the environment to another deployment first with '
        '``aws amplifygen3 deployment promote`` or '
        '``aws amplifygen3 rollback``.'
    )
    ARG_TABLE = [
        {
            'name': 'id',
            'cli_type_name': 'string',
            'required': True,
            'help_text': (
                'ID of the deployment whose preview URLs to remove. It must '
                'be a deployment of the --env environment; an ID of another '
                'environment fails with a not-found error. Find IDs with '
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

        # Validates the deployment exists (raises AmplifyResourceNotFoundError
        # otherwise). The returned Aliases are exactly the aliases whose
        # routing points at this deployment.
        deployment = api.get_deployment(app_name, environment, deployment_id)
        # GetDeployment answers for another environment's id too. Its
        # Aliases are then that environment's, and the deletes below would
        # remove aliases of those names from this one.
        check_deployment_environment(
            deployment,
            app_name,
            environment,
            deployment_id,
        )
        aliases = deployment.get('Aliases') or []

        # Guard: an ENVIRONMENT-type alias among the deployment's aliases
        # means it is the environment's active/leader deployment.
        if any(a.get('Type') == _ENVIRONMENT_ALIAS_TYPE for a in aliases):
            raise AmplifyResourceConflictError(
                f"Deployment '{deployment_id}' is the active deployment "
                f"for environment '{environment}'; disabling it would take "
                f"the environment offline. Move the environment off it "
                f"first with 'aws amplifygen3 deployment promote --id <id>' "
                f"or 'aws amplifygen3 rollback', then disable this deployment."
            )

        # No routing alias points at a non-active deployment: it is not
        # reachable via a routed URL, so there is nothing to disable.
        if not aliases:
            return self._render_noop(
                deployment_id, environment, parsed_globals
            )

        removed = []
        for alias in aliases:
            alias_name = alias.get('AliasName')
            if not alias_name:
                continue
            api.delete_alias(app_name, environment, alias_name)
            removed.append(alias_name)

        return self._render_disabled(
            deployment_id, environment, removed, parsed_globals
        )

    def _render_noop(self, deployment_id, environment, parsed_globals):
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'DeploymentId': deployment_id,
                    'EnvironmentName': environment,
                    'RemovedAliases': [],
                    'Reason': (
                        'No routing alias points at this deployment, so '
                        'there is nothing to remove. The deployment\'s '
                        'own URL is not affected.'
                    ),
                },
                parsed_globals,
            )
        else:
            sys.stdout.write(
                f"Deployment '{deployment_id}' has no routing alias in "
                f"environment '{environment}', so there is no preview URL "
                f"to remove. Its own URL is not affected.\n"
            )
        return 0

    def _render_disabled(
        self, deployment_id, environment, removed, parsed_globals
    ):
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'DeploymentId': deployment_id,
                    'EnvironmentName': environment,
                    'RemovedAliases': removed,
                },
                parsed_globals,
            )
        else:
            sys.stdout.write(
                f"{CHECK_MARK} Removed the preview URLs of deployment "
                f"'{deployment_id}' in environment '{environment}'. The "
                f"deployment remains in history, and its own URL is not "
                f"affected.\n"
            )
            for alias_name in removed:
                sys.stdout.write(f'  Removed alias: {alias_name}\n')
        return 0
