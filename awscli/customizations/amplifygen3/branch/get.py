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
"""``aws amplifygen3 branch get`` -- show one branch of an environment.

Maps to ``GetBranch``. This is the only place the branch's backend URL
is shown: ``ListBranches`` returns summaries without it. It also shows
``Backend.Status``, the branch's lifecycle status (``CREATING`` while a
``backend restore`` copies the data in), ``Backend.DatabaseConfig``, the
database settings applied to the branch's cluster, and
``Backend.DatabaseUsage``, which ``env get`` and ``app get`` show only for
the branch an environment serves. The structured form emits the
service response unwrapped, the same way ``env get`` does, so a
caller reads the service's own field names.
"""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.branch.utils import (
    build_branch_name_arg,
    build_branch_target_args,
    pick_branch_name,
    validate_branch_name,
)
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.env.utils import (
    NOT_REPORTED,
    _resolve_app_or_exit,
    applied_database_rows,
    branch_usage_rows,
    rows_section,
    validate_environment_name,
)
from awscli.customizations.amplifygen3.output import (
    detail_lines,
    strip_response_metadata,
    time_rows,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.prompts import require_interactive
from awscli.customizations.amplifygen3.resource_tags import (
    TAGS_MEMBER,
    build_include_tags_argument,
    read_tags,
    tag_lines,
    wants_tags,
)

_NONE = '-'


def _print_branch_detail(payload, app_name, env_name, stream=None, tags=None):
    """Write the fixed-label detail block for one branch.

    *tags* is ``None`` unless ``--include-tags`` was passed, and then ends
    the block with a Tags section.

    Every label is always printed, with a placeholder for an absent
    value, so the block's shape does not change between a git branch and
    a source-upload branch. ``Backend URL`` is absent until the
    environment's backend finishes provisioning.
    """
    out = stream if stream is not None else sys.stdout
    backend = payload.get('Backend')
    backend_url = (backend or {}).get('Url') or _NONE
    rows = [
        ('ARN', payload.get('BranchArn', '')),
        ('Git branch', payload.get('GitBranchName') or _NONE),
        *time_rows(payload, ('CreatedAt',), always=('CreatedAt',)),
        ('Backend URL', backend_url),
    ]
    # The branch's lifecycle status, as the service reports it: CREATING
    # while a restore copies the data in, READY once the branch serves.
    # Only a branch with a backend has one, so a branch without one gets
    # no line, like the database sections below.
    if isinstance(backend, dict) and backend:
        rows.append(('Status', backend.get('Status') or NOT_REPORTED))
    # This block is one space after the longest label, as the
    # rows_section blocks below it are.
    lines = [
        f"Branch '{payload.get('BranchName', '')}' in environment "
        f"'{env_name}' of app '{app_name}'",
        *detail_lines(rows, indent='  ', gap=1),
    ]
    # Only a branch made by `backend restore` carries this, so the two
    # lines are added rather than always printed with a placeholder:
    # their absence is what says "this branch was not restored". They
    # align with each other, apart from the block above.
    source = payload.get('SourceBranch') or {}
    if source:
        lines += detail_lines(
            [
                ('Restored from', source.get('BranchName', '')),
                ('Restored to', format_timestamp(source.get('RestoreToTime'))),
            ],
            indent='  ',
            gap=1,
        )
    # The settings applied to the branch's database cluster, in the
    # labels env get and app get use. Only a branch with a backend has a
    # cluster, so a branch without one gets no section rather than a
    # placeholder.
    if isinstance(backend, dict) and backend:
        lines += rows_section(
            'Applied database settings:',
            applied_database_rows(backend.get('DatabaseConfig')),
        )
        lines += rows_section(
            'Database usage:',
            branch_usage_rows(backend.get('DatabaseUsage')),
        )
    if tags is not None:
        lines += ['', *tag_lines(tags, 'Tags:')]
    out.write('\n'.join(lines) + '\n')


class BranchGetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        "Show one branch of an environment's backend: its ARN, the git "
        'branch it was created for, its creation time, its backend '
        'URL, its status (``CREATING`` while a ``backend restore`` copies '
        'the data in, ``READY`` once it serves; ``FAILED_TO_CREATE``, '
        '``PAUSING``, ``PAUSED``, ``RESUMING`` or ``DELETING`` otherwise), '
        'the database capacity and backup retention applied to '
        'its database, and its database usage (BCU-hours this month, '
        'storage, connections, last use, and when the service sampled '
        'them). A setting the '
        'service has not reported shows '
        '``(not reported)``.\n'
        '\n'
        'Find the branch name with ``branch list``. Amplify names '
        'branches: the production environment uses ``production``, and '
        'in any other environment a source upload uses '
        '``source-upload`` and a git push uses the sanitized git '
        'branch name of the push. The ARN shown is the one '
        '``deploy --branch-arn`` takes.'
    )

    def _build_arg_table(self):
        arg_table = build_branch_target_args()
        arg_table.update(
            build_branch_name_arg(
                'Name of the branch to show, as reported by ``branch list``.'
            )
        )
        arg_table['include-tags'] = build_include_tags_argument('branch')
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

        validate_aws_credentials(self._session)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
        )
        if branch_name is None:
            branch_name = pick_branch_name(api, app_name, env_name, 'show')
        response = strip_response_metadata(
            api.get_branch(app_name, env_name, branch_name)
        )
        tags = None
        if wants_tags(parsed_args):
            tags = read_tags(
                api,
                response.get('BranchArn'),
                f"branch '{branch_name}' of environment '{env_name}'",
            )

        if wants_structured_output(parsed_globals):
            if tags is not None:
                response[TAGS_MEMBER] = tags
            self._display_structured(response, parsed_globals)
            return 0

        _print_branch_detail(response, app_name, env_name, tags=tags)
        return 0
