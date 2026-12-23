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
"""``aws amplifygen3 env delete`` -- delete a named environment.

Deletes a custom environment via ``DeleteEnvironment``. Order: validate
the name shape, resolve the app, reject the built-in guard
(``preview``/``production``) before any credentials check, confirm the
deletion, then validate credentials and delete -- cleaning up the
environment's IAM role afterward if Amplify-managed.
"""

import sys

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    build_yes_flag_argument,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.prompts import confirm_deletion
from awscli.customizations.amplifygen3.env.utils import (
    BUILT_IN_ENVIRONMENTS,
    _build_env_arg_table,
    _build_app_config_args,
    _resolve_app_or_exit,
    validate_environment_name,
)
from awscli.customizations.amplifygen3.iam import (
    delete_iam_role_for_env,
    get_amplify_role_name_for_env,
)
from awscli.customizations.amplifygen3.logs.logs import (
    LOG_GROUP_PREFIX,
)
from awscli.customizations.amplifygen3.output import wants_structured_output


class EnvDeleteCommand(AmplifyBaseCommand):
    NAME = 'delete'
    DESCRIPTION = (
        'Delete an environment from an Amplify app, after asking for '
        'confirmation. This deletes the environment and its backend '
        'database, if it has one, including all of its tables, rows and '
        'auth users. No final snapshot is taken, and the data cannot be '
        'recovered. The database is deleted in the background, which can '
        'take a few minutes after the command returns. The output lists '
        'the backend branch being deleted.\n'
        '\n'
        'The IAM role Amplify created for the environment is deleted too; '
        'a role you supplied yourself is left in place. The '
        'environment\'s log groups, under '
        '/aws/amplifygen3/<app>/<env>/ in CloudWatch Logs, are kept. '
        'The preview and production environments cannot be deleted.\n'
        '\n'
        'The command asks y/N before deleting. Pass --yes to skip the '
        'prompt; it is required in a headless session such as CI '
        '(CI=true), where there is no prompt to answer.'
    )

    def _build_arg_table(self):
        # Defaulting to preview is inert, not dangerous: the built-in
        # guard below refuses to delete it, so a bare `env delete`
        # errors instead of removing anything.
        arg_table = _build_env_arg_table(
            help_text=(
                'Environment to delete. Defaults to preview, which '
                'cannot be deleted, so always pass this flag. '
                'Shorthand: -e.'
            ),
        )
        arg_table.update(_build_app_config_args())
        arg_table['yes'] = build_yes_flag_argument('environment')
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        env_name = validate_environment_name(
            parsed_args.env, flag_name='--env'
        )
        app_name = _resolve_app_or_exit(parsed_args)

        # Must run before validate_aws_credentials: no STS or service call is
        # ever issued for a reserved environment name.
        if env_name in BUILT_IN_ENVIRONMENTS:
            raise ValidationError(
                f"Environment '{env_name}' is built-in and cannot be deleted."
            )

        # Confirm before any wire call. Declining is a clean no-op, not
        # an error -- the user asked not to delete anything.
        if not confirm_deletion(
            f"Delete environment '{env_name}' from app '{app_name}'? "
            f"This deletes the environment and its backend database, if "
            f"it has one, including all of its tables, rows and auth "
            f"users. No final snapshot is taken, and the data cannot be "
            f"recovered. Log groups under "
            f"{_log_group_prefix(app_name, env_name)} are kept. This action "
            f"cannot be undone.",
            skip=parsed_args.yes,
        ):
            message = f"Environment '{env_name}' was not deleted."
            if wants_structured_output(parsed_globals):
                # A declined prompt still gives a structured caller one
                # document, as the other delete commands do.
                self._display_structured(
                    {
                        'EnvironmentName': env_name,
                        'AppName': app_name,
                        'deleted': False,
                        'message': message,
                    },
                    parsed_globals,
                )
                return 0
            sys.stdout.write(message + '\n')
            return 0

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # Fetch the role ARN before deletion so it can be cleaned up.
        env_response = api.get_environment(app_name, env_name)
        role_arn = (env_response or {}).get('EnvironmentRoleArn')
        role_name = get_amplify_role_name_for_env(role_arn, app_name, env_name)
        # Listed before the delete: the branches go with the environment.
        # Only the summary uses them, so a failure must not stop the delete.
        try:
            branch_arns = [
                b['BranchArn']
                for b in api.list_branches(app_name, env_name)
                if b.get('BranchArn')
            ]
        except Exception as e:
            sys.stderr.write(
                f"Warning: could not list the environment's backend "
                f"branches: {e}\n"
            )
            branch_arns = None

        api.delete_environment(app_name, env_name)

        role_deleted = False
        if role_name is not None:
            role_deleted = delete_iam_role_for_env(
                self._session,
                role_name,
                region_name=parsed_globals.region,
                parsed_globals=parsed_globals,
            )
        if wants_structured_output(parsed_globals):
            document = {
                'EnvironmentName': env_name,
                'AppName': app_name,
                'deleted': True,
                'EnvironmentRoleDeleted': role_deleted,
            }
            # Left out when the branches could not be listed (the warning
            # above said so), rather than claiming there were none.
            if branch_arns is not None:
                document['BranchArns'] = branch_arns
            self._display_structured(document, parsed_globals)
            return 0
        if role_deleted:
            sys.stdout.write(
                f"{CHECK_MARK} Deleted environment '{env_name}' from app "
                f"'{app_name}' and removed its Amplify-managed IAM role\n"
            )
        else:
            sys.stdout.write(
                f"{CHECK_MARK} Deleted environment '{env_name}' from app "
                f"'{app_name}'\n"
                f"\n"
                f"  Note: No Amplify-managed IAM role was found for this "
                f"environment; if you provided a custom role, remove it "
                f"manually.\n"
            )
        sys.stdout.write(_data_summary(app_name, env_name, branch_arns))
        return 0


def _log_group_prefix(app_name, env_name):
    return f'{LOG_GROUP_PREFIX}/{app_name}/{env_name}/'


def _data_summary(app_name, env_name, branch_arns):
    """What happens to the environment's data, after the success line.

    ``branch_arns`` is ``None`` when the branches could not be listed;
    an empty list means the environment has no backend.
    """
    lines = []
    if branch_arns != []:
        if branch_arns is None:
            subject = 'Its backend database, if it has one, is'
        elif len(branch_arns) > 1:
            subject = 'Its backend databases are'
        else:
            subject = 'Its backend database is'
        lines.append(
            f"  {subject} deleted with it, including all tables, rows "
            f"and auth users. No final snapshot is taken, and the data "
            f"cannot be recovered. Deletion finishes in the background "
            f"and can take a few minutes."
        )
        lines.extend(f'  Backend branch: {arn}' for arn in branch_arns or [])
    lines.append(
        f"  Log groups under {_log_group_prefix(app_name, env_name)} "
        f"are kept; delete them in CloudWatch Logs when you no longer "
        f"need them."
    )
    return '\n'.join(lines) + '\n'
