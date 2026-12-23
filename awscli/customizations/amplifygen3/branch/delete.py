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
"""``aws amplifygen3 branch delete`` -- delete a branch and its data.

Maps to ``DeleteBranch``. Order mirrors ``env delete``: validate the
name shape, resolve the app, refuse the production branch, confirm, then
check credentials and call. The production guard runs before the
credentials check so the one branch that can never be deleted costs no
STS or service call.

The service deletes asynchronously, so a successful call means the
deletion was accepted, not finished -- the success line says so rather
than claiming the branch is gone.

Deleting the branch an environment's live deployment runs against takes
that deployment's data out from under it, so the command refuses unless
``--allow-deployed-branch`` is given. ``--yes`` alone is not enough:
agents always pass it, so it cannot carry this meaning too. Which branch
is live is read from ``GetDeployment.Branch`` of the deployments the
environment's alias serves, the same live set
``publishable-key revoke`` uses for the deployed key. The check fails
open: a read the caller may not be allowed, a throttle, or a region that
does not return ``Branch`` yet warns and proceeds rather than blocking a
deliberate cleanup.
"""

import sys

from botocore.exceptions import BotoCoreError

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.backend.publishable_key import (
    _live_deployment_ids,
)
from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    safe_stderr_write,
)
from awscli.customizations.amplifygen3.branch.utils import (
    PRODUCTION_BRANCH,
    build_branch_name_arg,
    build_branch_target_args,
    pick_branch_name,
    validate_branch_name,
)
from awscli.customizations.amplifygen3.env.utils import (
    _resolve_app_or_exit,
    validate_environment_name,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.multi_env import (
    IN_PROGRESS_MARK,
    build_yes_flag_argument,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.prompts import (
    confirm_deletion,
    require_interactive,
)

#: What deleting the live deployment's branch costs, named the same way
#: in the confirmation prompt, the refusal, and the override warning.
_DEPLOYED_BRANCH_CONSEQUENCE = (
    "the active deployment loses its backend data, and the app's requests "
    'against it fail'
)


def _live_branch_names(api, app_name, environment):
    """``(names, unread)``: branches the live deployments ran against.

    One ``GetDeployment`` per deployment the environment's alias serves
    (:func:`_live_deployment_ids`, shared with ``publishable-key
    revoke``, so both commands mean the same thing by "live"). A
    deployment whose read fails, or which returns no ``Branch``, lands in
    ``unread`` rather than being treated as "no branch": the service only
    sets ``Branch`` once the deployment's branch exists, and a region
    that has not picked the field up yet omits it entirely. The others
    are still read, so one unreadable end of a rollout does not hide the
    branch the other end runs against.
    """
    names, unread = set(), []
    for deployment_id in _live_deployment_ids(api, app_name, environment):
        try:
            deployment = api.get_deployment(
                app_name,
                environment,
                deployment_id,
            )
        except (AmplifyError, BotoCoreError) as e:
            unread.append(f"deployment '{deployment_id}': {e}")
            continue
        branch_name = ((deployment or {}).get('Branch') or {}).get(
            'BranchName'
        )
        if branch_name:
            names.add(branch_name)
        else:
            unread.append(
                f"deployment '{deployment_id}' does not report a branch"
            )
    return names, unread


class BranchDeleteCommand(AmplifyBaseCommand):
    NAME = 'delete'
    DESCRIPTION = (
        "Delete a branch of an environment's backend, after asking for "
        "confirmation. The branch's data is deleted with it, and the "
        'deletion cannot be undone. A branch can be deleted even while '
        'deployments still reference it.\n'
        '\n'
        'The production branch cannot be deleted.\n'
        '\n'
        'Deletion is asynchronous: a successful call means Amplify '
        'accepted the request, not that the branch is already gone.\n'
        '\n'
        'A deployment that would run against a deleted branch creates '
        'it again, with a new, empty database: for example, the next '
        '``deploy`` to an environment other than production recreates '
        '``source-upload``.\n'
        '\n'
        'The command asks y/N before deleting. Pass --yes to skip the '
        'prompt; it is required in a headless session such as CI '
        '(CI=true), where there is no prompt to answer.'
    )

    def _build_arg_table(self):
        arg_table = build_branch_target_args()
        arg_table.update(
            build_branch_name_arg(
                'Name of the branch to delete, as reported by ``branch list``.'
            )
        )
        arg_table['yes'] = build_yes_flag_argument('branch')
        arg_table['allow-deployed-branch'] = CustomArgument(
            name='allow-deployed-branch',
            help_text=(
                "Delete the branch even if it is the one the environment's "
                f'active deployment runs against; then '
                f'{_DEPLOYED_BRANCH_CONSEQUENCE}. --yes does not imply it.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        if parsed_args.name is None:
            require_interactive('--name')
            branch_name = None
        else:
            branch_name = validate_branch_name(parsed_args.name)
        env_name = validate_environment_name(
            parsed_args.env, flag_name='--env'
        )
        app_name = _resolve_app_or_exit(parsed_args)

        # Must run before validate_aws_credentials: the production
        # branch is refused by the service too, so no STS or service
        # call is ever issued for it.
        if branch_name == PRODUCTION_BRANCH:
            raise ValidationError(
                f"Branch '{branch_name}' is the production branch and "
                f"cannot be deleted."
            )

        api = None
        if branch_name is None:
            # Picking the branch needs the environment's branches, so only
            # this path calls the service before the confirmation. The
            # production branch is not offered.
            api = self._api(parsed_globals)
            branch_name = pick_branch_name(
                api,
                app_name,
                env_name,
                'delete',
                exclude=(PRODUCTION_BRANCH,),
            )

        # Confirm before any wire call. Declining is a clean no-op, not
        # an error -- the user asked not to delete anything. The
        # live-branch check reads, so it runs only after consent.
        if not confirm_deletion(
            f"Delete branch '{branch_name}' from environment "
            f"'{env_name}' of app '{app_name}'? Its data is deleted "
            f"too; if the active deployment runs against it, "
            f'{_DEPLOYED_BRANCH_CONSEQUENCE}. This action cannot be '
            f'undone.',
            skip=parsed_args.yes,
        ):
            self._render_declined(branch_name, parsed_globals)
            return 0

        if api is None:
            api = self._api(parsed_globals)

        label = f"environment '{env_name}' of app '{app_name}'"
        live = self._is_live_branch(
            api, app_name, env_name, branch_name, label
        )
        if live and not parsed_args.allow_deployed_branch:
            raise ValidationError(
                f"Branch '{branch_name}' is the one the active deployment of "
                f'{label} runs against: if it is deleted, '
                f'{_DEPLOYED_BRANCH_CONSEQUENCE}. Nothing was deleted.',
                hint=('Pass --allow-deployed-branch to delete it anyway.'),
            )

        api.delete_branch(app_name, env_name, branch_name)

        if live:
            safe_stderr_write(
                f"Warning: branch '{branch_name}' was the one the active "
                f'deployment of {label} runs against: '
                f'{_DEPLOYED_BRANCH_CONSEQUENCE}.\n'
            )

        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'BranchName': branch_name,
                    'EnvironmentName': env_name,
                    'AppName': app_name,
                    'deleted': True,
                },
                parsed_globals,
            )
            return 0

        # The arrow, as for a network connector or domain the service is
        # still deleting: the branch is there until it is removed.
        sys.stdout.write(
            f"{IN_PROGRESS_MARK} Deleting branch '{branch_name}' from "
            f"environment '{env_name}' of app '{app_name}'\n"
            f"  Deletion runs in the background; the branch and its data "
            f"are removed shortly.\n"
        )
        return 0

    def _api(self, parsed_globals):
        """The service client, once the credentials are checked."""
        validate_aws_credentials(self._session)
        return AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
        )

    def _is_live_branch(self, api, app_name, env_name, branch_name, label):
        """Whether ``branch_name`` is a live deployment's branch.

        Fails open, like ``publishable-key revoke``'s deployed-key
        check: the guard exists to stop an accident, so a read the caller
        may not be allowed, a throttle, or a region that does not return
        ``Branch`` yet must not block a deliberate delete. Returns
        ``False`` after a warning in that case, so the delete proceeds
        and the user is told the check did not run.
        """
        try:
            names, unread = _live_branch_names(api, app_name, env_name)
        except (AmplifyError, BotoCoreError) as e:
            safe_stderr_write(
                f"Warning: whether branch '{branch_name}' is the active "
                f'deployment\'s branch of {label} was not checked: {e}\n'
            )
            return False
        if branch_name in names:
            return True
        if unread:
            safe_stderr_write(
                f"Warning: whether branch '{branch_name}' is the active "
                f'deployment\'s branch of {label} was not fully checked: '
                f"{'; '.join(unread)}\n"
            )
        return False

    def _render_declined(self, branch_name, parsed_globals):
        """Emit the declined-confirmation output.

        A structured caller still gets exactly one JSON document on
        stdout, so a script never has to parse prose to learn nothing
        happened.
        """
        message = f"Branch '{branch_name}' was not deleted."
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'BranchName': branch_name,
                    'deleted': False,
                    'message': message,
                },
                parsed_globals,
            )
            return
        sys.stdout.write(message + '\n')
