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
"""``aws amplifygen3 backend restore`` / ``restore-window``.

Point-in-time restore of the production branch, mapping to
``RestoreBranch`` and ``GetRestoreWindow``.

Only the production branch can be restored -- the branch named
``production`` in the ``production`` environment. Preview and custom
environments have no restore, so neither leaf takes ``--env``: the
branch is resolved from ``--app`` alone, and ``--branch-arn`` is the
escape hatch for an ARN the caller already has. Passing some other
branch's ARN is refused by the service, not here, so its wording is what
the user sees.

A restore is additive and non-destructive. It creates a NEW branch named
``production-{epoch seconds}`` holding the recovered data and leaves
production untouched; no deployment is repointed at it, past, present or
future. The new branch is for connecting to directly -- the ``db``
commands through its Postgres relay, or SigV4 through the data API -- and
reconciling by hand. There is no hot swap. It is visible to
``branch list``/``branch get`` and removed with ``branch delete``, and
it counts against the account's branch limit, so an exhausted limit is a
quota error rather than a silent failure.

Publishable keys are deliberately not part of this: the service supports
no anonymous-key operations on a restored branch.

Whether a restore is allowed at all, and how far back the window
reaches, are plan dimensions the service owns -- the free tier keeps a
one-day window and refuses the restore outright. The CLI surfaces no
plan state, so it does not pre-judge either; a refusal arrives as the
service's own error.
"""

import datetime
import sys

from botocore.exceptions import BotoCoreError

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    safe_stderr_write,
)
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.env.utils import (
    _build_app_config_args,
    _resolve_app_or_exit,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import (
    NextStep,
    next_steps_text,
    strip_response_metadata,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.prompts import (
    prompt_for_required_option,
    require_interactive,
)

#: The one environment whose branch can be restored, and the branch in
#: it. The service refuses every other branch.
#:
#: Spelled out here rather than imported from ``branch.utils``: that
#: module pulls in the ``branch`` package, whose ``delete`` leaf imports
#: back into ``backend`` for the live-branch guard, and the cycle breaks
#: importing ``backend`` at all. Two words are cheaper than the knot.
PRODUCTION_ENVIRONMENT = 'production'
PRODUCTION_BRANCH = 'production'

_BRANCH_ARN_HELP = (
    'ARN of the production branch to restore from, as reported by '
    '``aws amplifygen3 branch get --env production --name production``. '
    'Skips the lookup --app would do. Any branch other than production '
    'is refused by the service.'
)


def _build_restore_target_args():
    """``--app``/``--config`` plus the ``--branch-arn`` escape hatch.

    Deliberately no ``--env`` or ``--name``: restore applies to exactly
    one branch, so offering to name another would only invite the error
    the service returns.
    """
    arg_table = _build_app_config_args()
    arg_table['branch-arn'] = CustomArgument(
        name='branch-arn',
        help_text=_BRANCH_ARN_HELP,
        required=False,
    )
    return arg_table


def _resolve_production_branch_arn(api, parsed_args, app_name):
    """The production branch's ARN, from ``--branch-arn`` or a lookup.

    ``--branch-arn`` wins and costs no call. Otherwise one ``GetBranch``
    of ``production`` in the ``production`` environment resolves it,
    which also fails early and by name when the app has no production
    branch -- an app without a backend, or one whose production
    environment has never deployed.
    """
    if parsed_args.branch_arn:
        return parsed_args.branch_arn
    branch = api.get_branch(
        app_name,
        PRODUCTION_ENVIRONMENT,
        PRODUCTION_BRANCH,
    )
    arn = (branch or {}).get('BranchArn')
    if not arn:
        raise ValidationError(
            f"The production branch of app '{app_name}' has no ARN, so "
            f'there is nothing to restore from.',
            hint='Pass --branch-arn if you have the ARN already.',
        )
    return arn


def parse_restore_to_time(value):
    """Parse ``--restore-to-time`` into an aware ``datetime``, or raise.

    Accepts ISO 8601, including a trailing ``Z``. A value with no
    timezone is read as UTC and said to be, rather than silently taking
    the host's zone: the same string would then mean different instants
    on two machines, and the window this lands in is not the user's to
    guess.

    Only the shape is checked here. Whether the instant is inside the
    restorable window is the service's call, and it has the window;
    duplicating that rule would go stale. A pre-epoch value is the one
    exception, refused because it can never be in any window and has no
    valid restored branch name.
    """
    text = (value or '').strip()
    if not text:
        raise ValidationError('--restore-to-time must not be empty')
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise ValidationError(
            f"--restore-to-time '{value}' is not a valid timestamp.",
            hint=(
                'Use ISO 8601, for example 2026-11-03T14:30:00Z or '
                '2026-11-03T14:30:00+00:00.'
            ),
        )
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    if parsed.timestamp() < 0:
        raise ValidationError(
            f"--restore-to-time '{value}' is before 1970-01-01, which no "
            f'restore window can contain.'
        )
    return parsed


class BackendRestoreWindowCommand(AmplifyBaseCommand):
    NAME = 'restore-window'
    DESCRIPTION = (
        'Show the time range the production branch can be restored to: '
        'the earliest and latest points a ``backend restore`` may '
        'target.\n'
        '\n'
        'The latest bound advances continuously as backups accrue, so '
        'the window is read fresh on every call. A backend too new to '
        'have continuous backups, or a production branch with no '
        'completed deployment, has no window yet; that is reported as '
        'such rather than as an error.\n'
        '\n'
        'How far back the window reaches depends on the retention set '
        "on the production environment's database configuration "
        '(``env edit --backup-retention-days``). A change there is '
        'applied by the next deployment, so the window does not move '
        'until the environment deploys again.'
    )

    def _build_arg_table(self):
        return _build_restore_target_args()

    def _execute(self, parsed_args, parsed_globals):
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
        )
        arn = _resolve_production_branch_arn(api, parsed_args, app_name)
        response = strip_response_metadata(api.get_restore_window(arn))

        if wants_structured_output(parsed_globals):
            self._display_structured(response, parsed_globals)
            return 0

        _print_window(response, app_name)
        return 0


def _print_window(payload, app_name, stream=None):
    """The human ``restore-window``: the range, or why there is none."""
    out = stream if stream is not None else sys.stdout
    earliest = payload.get('EarliestRestorableTime')
    latest = payload.get('LatestRestorableTime')
    # The service documents both bounds as present together or absent
    # together, so one of them alone means the contract moved; report
    # what came back rather than inventing the other half.
    if not earliest and not latest:
        out.write(
            f"The production branch of app '{app_name}' has no restorable "
            f'window yet.\n'
            f'  A window appears once the backend has continuous backups '
            f'and production has a completed deployment.\n'
        )
        return
    out.write(
        f"Restore window for the production branch of app '{app_name}':\n"
        f'  Earliest: {format_timestamp(earliest)}\n'
        f'  Latest:   {format_timestamp(latest)}\n'
        '\n'
        + next_steps_text(
            [
                NextStep(
                    'Restore the production branch to a time in this window',
                    'aws amplifygen3 backend restore --restore-to-time <timestamp>',
                )
            ]
        )
    )


class BackendRestoreCommand(AmplifyBaseCommand):
    NAME = 'restore'
    DESCRIPTION = (
        'Restore the production branch to a point in time, into a new '
        'branch. Production itself is left untouched, and no deployment '
        'is repointed: the restored branch is there for you to connect '
        'to and reconcile data by hand.\n'
        '\n'
        'Only the production branch can be restored; preview and custom '
        'environments have no restore. Check the targetable range first '
        'with ``backend restore-window``.\n'
        '\n'
        'The new branch is named production-<epoch seconds> and counts '
        'against your branch limit. It shows up in ``branch list``, and '
        '``branch delete`` removes it. Connect to it with ``aws '
        'amplifygen3 db``; publishable keys are not supported on a '
        'restored branch.\n'
        '\n'
        'Restoring the same point twice returns the same branch rather '
        'than making a second. The restore runs in the background, so a '
        'successful call means it started.'
    )

    def _build_arg_table(self):
        arg_table = _build_restore_target_args()
        arg_table['restore-to-time'] = CustomArgument(
            name='restore-to-time',
            help_text=(
                'Point in time to restore to, in ISO 8601 (for example '
                '2026-11-03T14:30:00Z). Must fall inside the range '
                '``backend restore-window`` reports. A value with no '
                'timezone is read as UTC. If omitted, the command shows '
                'the restore window and prompts for it; in CI (CI=true) '
                'you must pass it.'
            ),
            required=False,
        )
        # Not required at the argparse layer so _execute can prompt;
        # flagged for the docs so the help shows [required].
        arg_table['restore-to-time']._DOCUMENT_AS_REQUIRED = True
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        # Parse before resolving anything: a malformed timestamp costs no
        # credentials check and no service call. Without one, a
        # headless run fails here too; an interactive one asks for it once
        # the branch is known, below.
        restore_to_time = None
        if parsed_args.restore_to_time is None:
            require_interactive('--restore-to-time')
        else:
            restore_to_time = parse_restore_to_time(
                parsed_args.restore_to_time,
            )
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
        )
        arn = _resolve_production_branch_arn(api, parsed_args, app_name)
        if restore_to_time is None:
            restore_to_time = _prompt_restore_to_time(api, arn, app_name)
        response = strip_response_metadata(
            api.restore_branch(arn, restore_to_time)
        )

        if wants_structured_output(parsed_globals):
            self._display_structured(response, parsed_globals)
            return 0

        _print_restore_started(response, restore_to_time)
        return 0


def _prompt_restore_to_time(api, arn, app_name):
    """Ask for ``--restore-to-time``, after showing the restore window.

    The window is one ``GetRestoreWindow`` call. It is only context for the
    answer: a read that fails, or a branch with no window yet, leaves it
    out, and the service judges the time given, as it does a flag's.
    """
    try:
        window = api.get_restore_window(arn) or {}
    except (AmplifyError, BotoCoreError):
        window = {}
    earliest = window.get('EarliestRestorableTime')
    latest = window.get('LatestRestorableTime')
    if earliest and latest:
        safe_stderr_write(
            f"Restore window for the production branch of app '{app_name}':\n"
            f'  Earliest: {format_timestamp(earliest)}\n'
            f'  Latest:   {format_timestamp(latest)}\n'
        )
    return parse_restore_to_time(
        prompt_for_required_option(
            '--restore-to-time',
            'the point in time to restore to (ISO 8601)',
            example='2026-11-03T14:30:00Z',
        )
    )


def _print_restore_started(payload, restore_to_time, stream=None):
    """The human ``restore``: the new branch, and what to do with it."""
    out = stream if stream is not None else sys.stdout
    arn = payload.get('BranchArn') or ''
    # The branch name is the ARN's last segment. Shown because every
    # follow-up command takes the name, not the ARN.
    branch_name = arn.rsplit('/', 1)[-1] if arn else ''
    out.write(
        f'{CHECK_MARK} Restoring the production branch to '
        f'{format_timestamp(restore_to_time)}\n'
        f'  New branch: {branch_name or arn}\n'
        f'  The restore runs in the background; production is unchanged '
        f'and no deployment uses the new branch.\n'
        '\n'
        # Only the step that follows the restore; deleting the branch is
        # cleanup once it has been used.
        + next_steps_text(
            [
                NextStep(
                    'Watch the new branch (Status: CREATING while it restores, '
                    'READY when done)',
                    f'aws amplifygen3 branch get --env {PRODUCTION_ENVIRONMENT} '
                    f'--name {branch_name or "<branch>"}',
                ),
            ]
        )
    )
