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
"""``aws amplifygen3 deployment delete`` -- delete a deployment.

Maps to ``DeleteDeployment``. Order: resolve the app, check
credentials, read the deployment and refuse what cannot be deleted,
confirm, then delete. Unlike the other ``delete`` commands, the read
comes before the prompt: asking y/N and then refusing an active
deployment wastes the user's confirmation.

The service refuses (409) to delete a deployment that a routing alias
still points at, because the alias would be left routing to a
deployment that no longer exists. ``GetDeployment.Aliases`` lists those
aliases, so the command checks them itself and names the fix for the
case at hand: the environment's own alias (Type ``ENVIRONMENT``) means
the deployment is active or part of a gradual rollout, and the fix is
to move the environment off it; any other alias is a branch or
pull-request preview URL, which ``deployment disable`` removes. A 409
from the delete itself (an alias added after the read) gets the same
guidance without the alias names.
"""

import sys

from awscli.customizations.amplifygen3.api import (
    AmplifyApiClient,
    check_deployment_environment,
)
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceConflictError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    build_yes_flag_argument,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.prompts import confirm_deletion

_ENVIRONMENT_ALIAS_TYPE = 'ENVIRONMENT'


def _move_environment_hint(environment):
    return (
        f"Switch the environment to another deployment with "
        f"'aws amplifygen3 deployment promote --id <id> -e {environment}' "
        f"or 'aws amplifygen3 rollback -e {environment}', then retry the "
        f"delete. During a gradual rollout, wait for it to finish or stop "
        f"it with 'aws amplifygen3 deployment abort -e {environment}'."
    )


def _disable_command(deployment_id, environment):
    return (
        f"'aws amplifygen3 deployment disable --id {deployment_id} "
        f"-e {environment}'"
    )


class DeploymentDeleteCommand(AmplifyBaseCommand):
    NAME = 'delete'
    DESCRIPTION = (
        'Delete a deployment of an environment, after asking for '
        'confirmation. The deployment is removed from history and the '
        'deletion cannot be undone.\n'
        '\n'
        'A deployment that a URL still routes to cannot be deleted. For '
        'the environment\'s active deployment, switch the environment to '
        'another deployment first with ``aws amplifygen3 deployment '
        'promote`` or ``aws amplifygen3 rollback``. For a deployment that '
        'a branch or pull-request preview URL points at, remove those URLs '
        'first with ``aws amplifygen3 deployment disable``.\n'
        '\n'
        'The command asks y/N before deleting. Pass --yes to skip the '
        'prompt; it is required in a headless session such as CI '
        '(CI=true), where there is no prompt to answer.'
    )
    ARG_TABLE = [
        {
            'name': 'id',
            'cli_type_name': 'string',
            'required': True,
            'help_text': (
                'ID of the deployment to delete. It must be a deployment '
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
        arg_table['yes'] = build_yes_flag_argument('deployment')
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

        # Read before the prompt, so an unknown id, another environment's
        # id, or a deployment a URL still routes to is refused without
        # first asking the user to confirm a delete that cannot happen.
        # Raises AmplifyResourceNotFoundError for an unknown id. The
        # returned Aliases are the aliases whose routing points at this
        # deployment.
        deployment = api.get_deployment(app_name, environment, deployment_id)
        # GetDeployment answers for another environment's id too, and its
        # Aliases are then that environment's, so the guard below would
        # name the wrong environment.
        check_deployment_environment(
            deployment,
            app_name,
            environment,
            deployment_id,
        )
        self._refuse_if_routed(
            deployment.get('Aliases') or [], deployment_id, environment
        )

        # Declining is a clean no-op, not an error -- the user asked not
        # to delete anything.
        if not confirm_deletion(
            f"Delete deployment '{deployment_id}' from environment "
            f"'{environment}' of app '{app_name}'? It is removed from "
            f"history. This action cannot be undone.",
            skip=parsed_args.yes,
        ):
            self._render_declined(deployment_id, parsed_globals)
            return 0

        try:
            api.delete_deployment(app_name, environment, deployment_id)
        except AmplifyResourceConflictError as e:
            # An alias started routing here after the read above.
            raise e.with_message(
                f"Deployment '{deployment_id}' cannot be deleted because "
                f"a URL in environment '{environment}' still routes to "
                f"it. Nothing was deleted.",
                hint=(
                    f"Remove its preview URLs with "
                    f"{_disable_command(deployment_id, environment)}, then "
                    f"retry the delete. If it is the active deployment, "
                    f"that command refuses; instead: "
                    f"{_move_environment_hint(environment)}"
                ),
            )

        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'DeploymentId': deployment_id,
                    'EnvironmentName': environment,
                    'AppName': app_name,
                    'deleted': True,
                },
                parsed_globals,
            )
            return 0
        sys.stdout.write(
            f"{CHECK_MARK} Deleted deployment '{deployment_id}' from "
            f"environment '{environment}' of app '{app_name}'\n"
        )
        return 0

    def _refuse_if_routed(self, aliases, deployment_id, environment):
        """Raise before the delete when an alias still routes here.

        The service would refuse with a 409 naming one alias; this names
        every alias and the command that clears it.
        """
        if any(a.get('Type') == _ENVIRONMENT_ALIAS_TYPE for a in aliases):
            raise AmplifyResourceConflictError(
                f"Deployment '{deployment_id}' is the active deployment "
                f"of environment '{environment}', so the environment's "
                f"URL still routes to it. Nothing was deleted.",
                hint=_move_environment_hint(environment),
            )
        names = [a.get('AliasName') for a in aliases if a.get('AliasName')]
        if names:
            raise AmplifyResourceConflictError(
                f"Deployment '{deployment_id}' is still served by preview "
                f"URLs in environment '{environment}' "
                f"(aliases: {', '.join(names)}). Nothing was deleted.",
                hint=(
                    f"Remove them with "
                    f"{_disable_command(deployment_id, environment)}, then "
                    f"retry the delete."
                ),
            )

    def _render_declined(self, deployment_id, parsed_globals):
        """Emit the declined-confirmation output.

        A structured caller still gets exactly one JSON document on
        stdout, so a script never has to parse prose to learn nothing
        happened.
        """
        message = f"Deployment '{deployment_id}' was not deleted."
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'DeploymentId': deployment_id,
                    'deleted': False,
                    'message': message,
                },
                parsed_globals,
            )
            return
        sys.stdout.write(message + '\n')
