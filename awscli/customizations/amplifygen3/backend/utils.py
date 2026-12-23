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
"""Shared helpers for the ``aws amplifygen3 backend`` commands.

The service addresses a backend's branch with the branch ARN:

- ``seed`` and ``db`` read the branch's relay connection with
  ``GetBranch``, from a branch ARN
  (``.../environment/<env>/branch/<name>``). The CLI targets one outright
  with ``--branch-arn``, through a deployment with ``--deployment-id``, or
  the environment's single branch.
- ``ListApiKeys``, ``GetApiKey`` and ``RevokeApiKey`` take a branch ARN
  (``.../environment/<env>/branch/<name>``, names only). The CLI reads it
  from ``ListBranches`` of the environment; ``--branch-arn`` bypasses it.
"""

from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import check_deployment_environment
from awscli.customizations.amplifygen3.app.utils import APP_ARG_HELP_TEXT
from awscli.customizations.amplifygen3.cache.utils import (
    validate_deployment_id,
)
from awscli.customizations.amplifygen3.env.utils import (
    _resolve_app_or_exit,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.multi_env import _ShortAliasArgument
from awscli.customizations.amplifygen3.prompts import (
    is_headless,
    pick_required_option,
)


def _app_env_arg_table(env_help):
    """The ``--app`` / ``--env`` options every backend leaf takes."""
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
        help_text=env_help,
        default='preview',
        required=False,
    )
    return arg_table


def build_branch_arg_table(env_help):
    """Build the branch targeting options of the key read/revoke leaves."""
    arg_table = _app_env_arg_table(env_help)
    arg_table['branch-arn'] = CustomArgument(
        name='branch-arn',
        # The angle brackets are HTML-escaped because help text is fed to
        # bcdoc's DocStringParser, an HTMLParser: a bare <region> is read as
        # a start tag and dropped, which rendered the example as
        # "arn:aws:amplifygen3:::app//environment//branch/".
        help_text=(
            'Target this branch ARN directly '
            '(``arn:aws:amplifygen3:&lt;region&gt;:&lt;account&gt;:app/'
            '&lt;app&gt;/environment/&lt;env&gt;/branch/&lt;name&gt;``), '
            'skipping --app/--env resolution. '
            '``aws amplifygen3 branch get`` shows a branch ARN.'
        ),
        required=False,
    )
    return arg_table


def build_target_arg_table(env_help):
    """Build the branch targeting options of the database leaves.

    The relay connection belongs to a branch (``GetBranch``), and the
    relay checks ``amplifygen3:Connect`` on that branch, so these leaves
    target a branch: outright with ``--branch-arn``, through a deployment
    with ``--deployment-id``, or the environment's own.
    """
    arg_table = _app_env_arg_table(env_help)
    arg_table['branch-arn'] = CustomArgument(
        name='branch-arn',
        # Angle brackets HTML-escaped -- see build_branch_arg_table.
        help_text=(
            'Target this branch ARN directly '
            '(``arn:aws:amplifygen3:&lt;region&gt;:&lt;account&gt;:app/'
            '&lt;app&gt;/environment/&lt;env&gt;/branch/&lt;name&gt;``), '
            'skipping --app/--env resolution. '
            '``aws amplifygen3 branch get`` shows a branch ARN.'
        ),
        required=False,
    )
    arg_table['deployment-id'] = _ShortAliasArgument(
        name='deployment-id',
        short_name='-d',
        help_text=(
            'Target the branch this deployment ran against, rather than '
            "the environment's branch. Useful once an environment holds "
            'more than one branch, which ``backend restore`` creates. '
            'It must be a deployment of the --env environment; an ID of '
            'another environment fails with a not-found error. '
            'Shorthand: -d.'
        ),
        required=False,
    )
    return arg_table


def deployment_branch_arn(api, app_name, environment, deployment_id):
    """The ARN of the branch a given deployment ran against, or raise.

    ``GetDeployment.Branch`` names that deployment's own branch, which is
    what makes ``--deployment-id`` meaningful: an environment can hold
    more than one branch -- ``backend restore`` adds one -- so "the
    environment's branch" and "the branch this deployment used" are not
    the same question.

    Raises rather than falling back to the environment's branch when the
    deployment reports none. A fallback here is precisely the bug worth
    avoiding: a caller who named a deployment would silently be handed a
    different branch's data.
    """
    deployment_id = validate_deployment_id(deployment_id)
    deployment = api.get_deployment(app_name, environment, deployment_id)
    # GetDeployment answers for another environment's id too, and its
    # Branch would then be that environment's database.
    check_deployment_environment(
        deployment,
        app_name,
        environment,
        deployment_id,
    )
    arn = ((deployment or {}).get('Branch') or {}).get('BranchArn')
    if not arn:
        raise AmplifyResourceNotFoundError(
            f"Deployment '{deployment_id}' in environment '{environment}' "
            f'reports no branch, so the branch it ran against cannot be '
            f'identified. The app must have a backend and this '
            f'deployment must have provisioned its branch; otherwise '
            f'pass --branch-arn.'
        )
    return arn


def resolve_target_arn(api, parsed_args, environment):
    """Resolve a database leaf's target branch; return ``(arn, app_name)``.

    Three ways in, most specific first: ``--branch-arn`` names the
    branch outright, ``--deployment-id`` names a deployment whose branch
    is looked up, and otherwise the environment's single branch is used
    (:func:`resolve_branch_arn`).
    """
    if getattr(parsed_args, 'branch_arn', None):
        return parsed_args.branch_arn, None
    app_name = _resolve_app_or_exit(parsed_args)
    deployment_id = getattr(parsed_args, 'deployment_id', None)
    if deployment_id:
        return deployment_branch_arn(
            api,
            app_name,
            environment,
            deployment_id,
        ), app_name
    return single_branch_arn(api, app_name, environment, pick=True), app_name


def single_branch_arn(api, app_name, environment, *, pick=False):
    """The ARN of the one branch ``ListBranches`` reports, or raise.

    Split out of :func:`resolve_branch_arn` so a caller with no
    ``parsed_args`` can share it -- the post-deploy security lint
    resolves a branch the same way but is handed the app and
    environment directly.

    With several branches there is no safe pick, so each is named
    instead of guessing, unless ``pick`` lets the user choose one
    (:func:`branch_arn_from`).
    """
    return branch_arn_from(
        api.list_branches(app_name, environment),
        app_name,
        environment,
        pick=pick,
    )


def branch_arn_from(branches, app_name, environment, *, pick=False):
    """The ARN of the one branch in ``branches`` (a ``ListBranches`` result),
    or raise.

    :func:`single_branch_arn` without the listing, for a caller that already
    has the branches and must not list them twice.

    ``pick``: a command the user ran without ``--branch-arn`` lets them
    choose among several branches, unless the session is headless (``CI``
    set), where the branches are named in the error as before. Off for a
    caller that resolves a branch on its own behalf, such as the
    post-deploy security lint.
    """
    target = f"environment '{environment}' of app '{app_name}'"
    if not branches:
        raise AmplifyResourceNotFoundError(
            f'No branch found for {target}: the app has no backend, or no '
            "deployment of its backend has created the branch yet. Deploy "
            'the backend, then retry.'
        )
    if len(branches) > 1 and pick and not is_headless():
        return _pick_branch_arn(branches, target)
    if len(branches) > 1:
        lines = [
            f'The {target} has {len(branches)} branches. Pass --branch-arn '
            'with one of:'
        ]
        for branch in branches:
            line = f"  {branch['BranchArn']}"
            if branch.get('GitBranchName'):
                line += f" (git branch {branch['GitBranchName']})"
            lines.append(line)
        raise ValidationError('\n'.join(lines))
    return branches[0]['BranchArn']


def _pick_branch_arn(branches, target):
    """The ARN of the branch the user picks from ``branches``."""
    rows = OrderedDict()
    for branch in branches:
        arn = branch['BranchArn']
        row = branch.get('BranchName') or arn.rsplit('/', 1)[-1]
        if branch.get('GitBranchName'):
            row += f" (git branch {branch['GitBranchName']})"
        # GetBranch names a branch by app, environment and name, so a name
        # does not repeat here; the ARN keeps two rows apart if one did.
        if row in rows:
            row = f'{row} {arn}'
        rows[row] = arn
    return pick_required_option(
        f'The {target} has {len(branches)} branches. Select the one to use:',
        rows,
    )


def resolve_branch_arn(api, parsed_args, environment):
    """Resolve a leaf's target branch; return ``(arn, app_name)``.

    ``--branch-arn`` wins and skips resolution (``app_name`` is then None).
    Otherwise the app is resolved from ``--app`` / config files and the
    ARN comes from :func:`single_branch_arn`, which lets the user pick when
    the environment has several branches.
    """
    if parsed_args.branch_arn:
        return parsed_args.branch_arn, None
    app_name = _resolve_app_or_exit(parsed_args)
    return single_branch_arn(api, app_name, environment, pick=True), app_name
