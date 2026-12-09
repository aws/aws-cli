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
"""``aws amplifygen3 env create`` -- create a new named environment.

Creates a custom environment via ``CreateEnvironment``. Order is fixed
so the cheapest check fails first: validate the name shape, any
``--git-branch`` patterns and any ``--tags``, resolve the app, validate
credentials, pre-flight check for a name collision, check the app is
connected to a repository when ``--git-branch`` is passed, then create
the IAM execution role and the environment.

The pre-flight ``get_environment`` check exists because creating the
role and waiting for it to propagate before letting the service reject a
duplicate name would waste that wait on an error that is knowable up
front; it's an optimization for the common case, not a guarantee
(another caller can still race it), so ``CreateEnvironment``'s own
conflict check remains the authoritative backstop. If the later wire
call fails for any reason, the freshly created role is deleted so
nothing is orphaned.

``--git-branch`` sets the environment's branch-match patterns in the
same ``CreateEnvironment`` call, as the console's create form does. The
service accepts patterns even for an app with no repository, but
``env edit`` can't change them then, so the CLI requires a connected
app, again before the role is created. No deploy triggers are sent, so
the service's defaults apply: a push to a matching branch
deploys, and pull requests don't.
"""

import sys

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import (
    ROLE_PERMISSIONS_MODE_HELP,
    AmplifyApiClient,
    normalize_role_permissions_mode,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.env.edit import (
    CAPACITY_UNIT_HELP,
    _DATABASE_CONFIG_MEMBERS,
    _read_auth_config_document,
    _validate_auth_config_path,
    _validate_database_config_value,
)
from awscli.customizations.amplifygen3.env.utils import (
    DATABASE_MEMBER,
    _MAX_BRANCH_PATTERNS,
    _app_tracks_git,
    _build_name_arg_table,
    _build_app_config_args,
    _resolve_app_or_exit,
    _validate_git_branch_patterns,
    check_branch_pattern_syntax,
    validate_environment_name,
)
from awscli.customizations.amplifygen3.iam import (
    create_iam_role_for_env,
    delete_iam_role_for_env,
)
from awscli.customizations.amplifygen3.output import (
    NextStep,
    next_steps_text,
    progress_to_stderr,
    strip_response_metadata,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.resource_tags import (
    build_tags_argument,
    validate_tags,
)


def _git_branch_patterns(values):
    """Validate ``--git-branch`` for a new environment.

    Returns the pattern list, or None when the flag was not passed.
    ``""`` clears the patterns on ``env edit``, but a new environment has
    none to clear, so it is rejected here. Every check is local, so a bad
    value fails before any API call.
    """
    if values is None:
        return None
    if isinstance(values, str):
        values = [values]
    if any(not value.strip() for value in values):
        raise ValidationError(
            '--git-branch needs a branch name or pattern. A new '
            'environment tracks no branches unless you pass one, so '
            'leave the flag out instead of passing "".'
        )
    patterns = _validate_git_branch_patterns(values)
    check_branch_pattern_syntax(patterns)
    return patterns


# How a ``_DATABASE_CONFIG_MEMBERS`` flag's help names its setting, where
# its flag name does not say it.
_DATABASE_SETTING_HELP = {
    'max_backend_capacity_units': f'capacity ceiling, in {CAPACITY_UNIT_HELP}',
}


class EnvCreateCommand(AmplifyBaseCommand):
    NAME = 'create'
    DESCRIPTION = (
        'Add an environment, such as staging or qa, to an Amplify app. '
        'Every app already has preview and production environments, '
        'created by ``aws amplifygen3 app create``. The command also '
        'creates an IAM role for the new environment. Deploy to it '
        'with ``aws amplifygen3 deploy -e NAME``. With --git-branch, a '
        'push to a matching branch also deploys to it.'
    )

    def _build_arg_table(self):
        arg_table = _build_name_arg_table(
            required=True,
            help_text=(
                'Name of the new environment. Up to 63 letters, digits, '
                'and hyphens, not starting or ending with a hyphen. '
                'Cannot be preview or production. Shorthand: -n.'
            ),
        )
        arg_table.update(_build_app_config_args())
        arg_table['role-permissions-mode'] = CustomArgument(
            name='role-permissions-mode',
            help_text=ROLE_PERMISSIONS_MODE_HELP,
            default=None,
            required=False,
        )
        arg_table['auth-config'] = CustomArgument(
            name='auth-config',
            help_text=(
                "Path to the new environment's auth config file, a JSONC "
                'file holding the same object as ``backend.auth`` in '
                '``amplify.jsonc``. It is checked against the '
                'auth config schema before anything is created. A secret is '
                'referenced as ``${env:NAME}``, which must name a backend '
                'secret variable, and a new environment has none yet, so set '
                'a config that names secrets with ``env edit`` after '
                '``var set``.'
            ),
            default=None,
            required=False,
        )
        for flag, (_, low, high) in _DATABASE_CONFIG_MEMBERS.items():
            name = flag.replace('_', '-')
            setting = _DATABASE_SETTING_HELP.get(flag, name.replace('-', ' '))
            arg_table[name] = CustomArgument(
                name=name,
                help_text=(
                    f"The backend database's {setting}, "
                    f"{low} to {high}. Omitted, the plan's default."
                ),
                default=None,
                required=False,
            )
        # Repeatable; argument_model is cleared so the appended list
        # passes BasicCommand's schema validation (same as env edit).
        git_branch_arg = CustomArgument(
            name='git-branch',
            help_text=(
                'Branch the new environment deploys from, or a pattern '
                'that matches several branches, such as ``release/*``. '
                'Start a pattern with ! to exclude branches. Repeat the flag '
                f'for more (up to {_MAX_BRANCH_PATTERNS}). A push to a '
                'matching branch deploys to the environment. To also '
                'build pull-request previews, run ``aws amplifygen3 env '
                'edit --deploy-on-pull-request enable`` afterwards. The '
                'app must be connected to a git repository. Without this '
                'flag, the environment tracks no branches.'
            ),
            action='append',
            required=False,
        )
        git_branch_arg.argument_model = None
        arg_table['git-branch'] = git_branch_arg
        arg_table['tags'] = build_tags_argument(
            'environment',
            note=(
                'The command also adds the tags to the IAM role it creates '
                'for the environment, which needs the iam:TagRole permission.'
            ),
        )
        return arg_table

    @staticmethod
    def _backend_config(parsed_args):
        """The ``Auth`` and ``Database`` the backend flags set, which
        ``api.create_environment`` sends in ``Backend``, checked before
        any call, or None when none is passed."""
        backend_config = {}
        if getattr(parsed_args, 'auth_config', None) is not None:
            backend_config['Auth'] = _read_auth_config_document(
                _validate_auth_config_path(parsed_args.auth_config)
            )
        database = {
            member: _validate_database_config_value(
                getattr(parsed_args, flag), flag
            )
            for flag, (member, _, _) in _DATABASE_CONFIG_MEMBERS.items()
            if getattr(parsed_args, flag, None) is not None
        }
        if database:
            backend_config[DATABASE_MEMBER] = database
        return backend_config or None

    def _execute(self, parsed_args, parsed_globals):
        env_name = validate_environment_name(parsed_args.name)
        git_branch = _git_branch_patterns(parsed_args.git_branch)
        tags = validate_tags(parsed_args.tags)
        app_name = _resolve_app_or_exit(parsed_args)

        role_permissions_mode = None
        if parsed_args.role_permissions_mode is not None:
            role_permissions_mode = normalize_role_permissions_mode(
                parsed_args.role_permissions_mode
            )
        backend_config = self._backend_config(parsed_args)

        account_id = validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # Pre-flight: reject a taken name before creating the execution
        # role, so a re-run against an existing environment doesn't sit
        # through a role create + propagation wait first. Best-effort --
        # CreateEnvironment's own conflict check is the real backstop.
        try:
            api.get_environment(app_name, env_name)
        except AmplifyResourceNotFoundError:
            pass  # name is free, carry on.
        else:
            raise AmplifyResourceConflictError(
                f"Environment '{env_name}' already exists in app "
                f"'{app_name}'. Pick a different --name, or deploy to the "
                f"existing environment with "
                f"'aws amplifygen3 deploy -e {env_name}'."
            )

        if git_branch:
            # Before the role, like the name check above. CreateEnvironment
            # would store the patterns on an app with no repository, where
            # nothing deploys from them and env edit can't change them.
            app_dict = api.get_app(app_name)
            if app_dict is None:
                raise AmplifyResourceNotFoundError(
                    f"App '{app_name}' does not exist."
                )
            if not _app_tracks_git(app_dict):
                raise AmplifyResourceConflictError(
                    f"App '{app_name}' is not connected to a Git "
                    f"repository, so the new environment can't track "
                    f'branches. No environment was created.\n'
                    "Connect a repository first with 'aws amplifygen3 "
                    "app edit --git <repo-url>', or leave out --git-branch."
                )

        role_result = None
        try:
            # Under --output the one document on stdout is the result, so
            # the IAM role wait a person reads goes to stderr.
            with progress_to_stderr(parsed_globals):
                role_result = create_iam_role_for_env(
                    self._session,
                    app_name,
                    env_name,
                    region_name=parsed_globals.region,
                    account_id=account_id,
                    parsed_globals=parsed_globals,
                    tags=tags,
                )
                response = api.create_environment(
                    app_name,
                    env_name,
                    role_result['role_arn'],
                    role_permissions_mode=role_permissions_mode,
                    backend_config=backend_config,
                    git_branch=git_branch,
                    tags=tags,
                )
        except BaseException:
            if role_result is not None:
                try:
                    delete_iam_role_for_env(
                        self._session,
                        role_result['role_name'],
                        region_name=parsed_globals.region,
                        parsed_globals=parsed_globals,
                    )
                except Exception:
                    pass
            raise

        if wants_structured_output(parsed_globals):
            # CreateEnvironment returns only EnvironmentArn; name the app and
            # environment too so the document identifies what was created.
            payload = {
                'AppName': app_name,
                'EnvironmentName': env_name,
                **strip_response_metadata(response),
            }
            self._display_structured(payload, parsed_globals)
            return 0

        sys.stdout.write(
            f"{CHECK_MARK} Created environment '{env_name}' in app "
            f"'{app_name}'\n"
        )
        if git_branch:
            sys.stdout.write(
                f"  Tracks branches: {', '.join(git_branch)}. A push to "
                f'a matching branch deploys here.\n'
            )
        sys.stdout.write(
            '\n'
            + next_steps_text(
                [
                    NextStep(
                        'Deploy to it',
                        f'aws amplifygen3 deploy -e {env_name}',
                    )
                ]
            )
        )
        return 0
