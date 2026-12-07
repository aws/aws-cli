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
"""``aws amplifygen3 branch list`` -- list an environment's branches.

Maps to ``ListBranches``, which auto-paginates in the API client. The
table shows the branch name, the git branch it came from (if any) and
when it was created. A summary carries no backend URL, so printing one
here would cost a ``GetBranch`` per row; ``branch get`` shows it.

``--all`` widens the listing to every environment of every app in the
account, adding APP and ENVIRONMENT columns. It walks ``ListApps`` ->
``ListEnvironments`` -> ``ListBranches``, so its cost grows with the
account (one call per environment) where the default path is a single
call. It takes no ``--app``/``--env``: those name one environment, which
is the opposite of what it does.
"""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.branch.utils import (
    build_branch_target_args,
)
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.env.utils import (
    PREVIEW_ENV,
    _resolve_app_or_exit,
    validate_environment_name,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.output import (
    CREATED_HEADER,
    wants_structured_output,
    write_table,
)

#: Keys the app and environment are stashed under on each summary copy
#: under ``--all``. ``BranchSummary`` carries neither, but
#: ``GetBranchResponse`` names them exactly this way, so the structured
#: output stays consistent with the shape ``branch get`` returns.
_APP_KEY = 'AppName'
_ENV_KEY = 'EnvironmentName'


def _print_branch_table(branches, app_name, env_name, stream=None):
    """Emit the NAME / GIT BRANCH / CREATED AT table.

    Column widths pad to the widest value with a minimum of the header
    label, so an empty or single-row batch still lines up. A branch with
    no git branch behind it (``production``, ``source-upload``) shows
    ``-`` rather than an empty cell.
    """
    out = stream if stream is not None else sys.stdout
    if not branches:
        out.write(
            f"No branches in environment '{env_name}' of app '{app_name}'.\n"
        )
        return
    headers = ('NAME', 'GIT BRANCH', CREATED_HEADER)
    rows = [
        (
            item.get('BranchName', ''),
            item.get('GitBranchName') or '-',
            format_timestamp(item.get('CreatedAt')),
        )
        for item in branches
    ]
    write_table(out, headers, rows)


def collect_account_branches(api):
    """Return every branch in the account, annotated and sorted.

    Walks ``ListApps`` -> ``ListEnvironments`` -> ``ListBranches``,
    tagging each summary copy with :data:`_APP_KEY` and
    :data:`_ENV_KEY`. Copies, so the API client's own dicts are never
    mutated.

    Sorted by app, then environment, then branch name: ``ListApps``
    promises no order, and an unstable listing is miserable to diff
    between runs.

    An app or environment that disappears mid-walk is skipped rather
    than failing the whole listing -- a delete racing a multi-call
    enumeration is expected, and the row is genuinely gone. Every other
    failure propagates: silently returning a short list would read as
    "this account has fewer branches", which is worse than an error.
    """
    collected = []
    for app in api.list_apps():
        app_name = app.get('AppName')
        if not app_name:
            continue
        try:
            environments = api.list_environments(app_name)
        except AmplifyResourceNotFoundError:
            continue
        for environment in environments:
            env_name = environment.get('EnvironmentName')
            if not env_name:
                continue
            try:
                branches = api.list_branches(app_name, env_name)
            except AmplifyResourceNotFoundError:
                continue
            for branch in branches:
                item = dict(branch or {})
                item[_APP_KEY] = app_name
                item[_ENV_KEY] = env_name
                collected.append(item)
    collected.sort(
        key=lambda item: (
            item[_APP_KEY],
            item[_ENV_KEY],
            item.get('BranchName') or '',
        )
    )
    return collected


def _print_account_branch_table(branches, stream=None):
    """Emit the APP / ENVIRONMENT / NAME / GIT BRANCH / CREATED AT table.

    Same column sizing as :func:`_print_branch_table`, with the app and
    environment in front since a row is only identifiable with them.
    """
    out = stream if stream is not None else sys.stdout
    if not branches:
        out.write('No branches in any app in this account.\n')
        return
    headers = ('APP', 'ENVIRONMENT', 'NAME', 'GIT BRANCH', CREATED_HEADER)
    rows = [
        (
            item.get(_APP_KEY, ''),
            item.get(_ENV_KEY, ''),
            item.get('BranchName', ''),
            item.get('GitBranchName') or '-',
            format_timestamp(item.get('CreatedAt')),
        )
        for item in branches
    ]
    write_table(out, headers, rows)


class BranchListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        "List the branches of an environment's backend. Shows each "
        'branch name, the git branch it was created for (if any), and '
        'its creation time.\n'
        '\n'
        'Pass --all to list every branch in the account instead, with '
        'the app and environment each one belongs to. That walks every '
        'app and environment, so it makes one call per environment '
        'rather than the single call this makes by default.\n'
        '\n'
        'Amplify names and creates branches; there is no command to '
        'create one. Use ``branch get --name <branch>`` for a single '
        "branch's detail, including its backend URL."
    )
    ARG_TABLE = [
        {
            'name': 'all',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'List every branch in the account, from every '
                'environment of every app, with an APP and ENVIRONMENT '
                'column. Cannot be combined with --app or --env, which '
                'name a single environment.'
            ),
        },
    ]

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        # ``--env`` is built with no default so an explicit ``--env
        # preview`` stays distinguishable from the fallback; without
        # that, --all could not tell "the user asked for one
        # environment" from "nobody passed anything". _execute applies
        # the documented preview fallback itself.
        arg_table.update(build_branch_target_args(env_default=None))
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        if parsed_args.all:
            return self._list_account(parsed_args, parsed_globals)
        return self._list_environment(parsed_args, parsed_globals)

    def _list_environment(self, parsed_args, parsed_globals):
        env_name = validate_environment_name(
            parsed_args.env if parsed_args.env is not None else PREVIEW_ENV,
            flag_name='--env',
        )
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session)

        api = self._make_api(parsed_globals)
        branches = api.list_branches(app_name, env_name)

        if wants_structured_output(parsed_globals):
            self._display_structured({'branches': branches}, parsed_globals)
            return 0

        _print_branch_table(branches, app_name, env_name)
        return 0

    def _list_account(self, parsed_args, parsed_globals):
        # Reject the targeting flags rather than ignoring them: --all
        # and --app/--env ask for opposite things, and silently
        # dropping the narrower one would answer a question the caller
        # did not ask.
        conflicting = []
        if getattr(parsed_args, 'app', None):
            conflicting.append('--app')
        if parsed_args.env is not None:
            conflicting.append('--env')
        if conflicting:
            raise ValidationError(
                f'--all cannot be combined with {" or ".join(conflicting)}.',
                hint=(
                    'Drop --all to list one environment, or drop '
                    f'{" and ".join(conflicting)} to list the whole '
                    'account.'
                ),
            )

        validate_aws_credentials(self._session)

        api = self._make_api(parsed_globals)
        branches = collect_account_branches(api)

        if wants_structured_output(parsed_globals):
            self._display_structured({'branches': branches}, parsed_globals)
            return 0

        _print_account_branch_table(branches)
        return 0

    def _make_api(self, parsed_globals):
        return AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
        )
