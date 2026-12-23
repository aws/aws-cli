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
"""``aws amplifygen3 migration`` -- inspect a cloud backend's migrations.

``list``: the applied set comes from the environment's deployment history, compared
against the local ``migrations/*.sql`` files. Cloud migrations are applied by
``aws amplifygen3 deploy``, so there is no cloud ``apply`` or ``create``.

The applied set comes from the most recent completed deployment: the
newest deployment whose migration step
(``GetDeployment.Steps.Migration``, :func:`migration_step`) reached a terminal
outcome (``SUCCEEDED``, or ``FAILED`` once the migration names are known):
``AppliedMigrationNames`` + ``SkippedMigrationNames`` together are every
migration on the branch, since ``Skipped`` means "already applied". A newer
deployment that is still running or never reached the migration step is
surfaced as the latest status rather than redefining the applied set. A
deployment with no backend to migrate (one made while the app was
frontend-only) has no migration step and is passed over.

There is no database read: the customer role the ``db`` commands log in as
has no access to the backend's internal migrations ledger by design.

The service reports no per-migration timestamp, so a migration's
applied-at is the end time of the migration step that applied it (else of its
deployment): the newest deployment, from the one that defined the applied set
back, whose ``AppliedMigrationNames`` lists it (every later deployment reports
it as skipped). That end time comes shortly after the migration committed. A
migration whose deployment is not among the ``MAX_DEPLOYMENTS_SCANNED`` newest
has no applied-at. Structured output carries the raw wire value; only the
human view renders it with ``format_timestamp``.

A row is flagged (``drift``, :func:`migration_core.build_rows`) when a deploy
would refuse the folder for it: an applied migration with no file, or a pending
file that sorts before the newest applied one. The service reports no
checksums, so a file edited since it was applied is not flagged here.
"""

import sys
from datetime import timezone

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import stored_backend_status
from awscli.customizations.amplifygen3.backend.utils import (
    _app_env_arg_table,
)
from awscli.customizations.amplifygen3.backend_core import migration_core
from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    AmplifyGroupCommand,
)
from awscli.customizations.amplifygen3.deploy._migration_step import (
    migration_step,
)
from awscli.customizations.amplifygen3.deploy._timestamps import (
    _coerce_to_datetime,
    format_timestamp,
)
from awscli.customizations.amplifygen3.env.utils import _resolve_app_or_exit
from awscli.customizations.amplifygen3.exceptions import ConfigError
from awscli.customizations.amplifygen3.output import (
    NextStep,
    next_steps_text,
    plural,
    wants_structured_output,
    write_table,
)
from awscli.customizations.amplifygen3.var.utils import resolve_target_env

__all__ = ['BackendMigrationCommand', 'BackendMigrationListCommand']

# GetDeployment is called once per deployment, newest first, until one
# carries a terminal migration outcome and every migration it names is matched
# to the deployment that applied it. Bound the walk so a long-lived
# environment, or one with a long run of frontend-only or failed-early
# deployments, stays cheap.
MAX_DEPLOYMENTS_SCANNED = 25

_TERMINAL = ('SUCCEEDED', 'FAILED')


def _created_key(deployment):
    """Sort key: CreatedAt as an aware datetime; unusable values sort oldest."""
    dt = _coerce_to_datetime(deployment.get('CreatedAt'))
    if dt is None:
        return float('-inf')
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _defines_applied_set(execution):
    """True when the migration step ``execution`` names every migration on
    the branch.

    A FAILED outcome counts only once the names are present: a deployment
    that failed before the backend ran anything reports none, and must not read as
    "nothing applied".
    """
    if (execution or {}).get('Status') not in _TERMINAL:
        return False
    return (
        execution.get('AppliedMigrationNames') is not None
        or execution.get('SkippedMigrationNames') is not None
    )


def read_cloud_migration_state(api, app_name, environment):
    """Return the environment's migration state from its deployments.

    ``{'applied_at_by_id', 'applied_by_id', 'source', 'latest',
    'history_truncated'}``:

    * ``applied_at_by_id``: every applied id, mapped to the end time of the
      deployment that applied it ("" when that deployment was not found
      within the scan, or has not ended);
    * ``applied_by_id``: the id of that deployment, for each id it was found
      for;
    * ``source``: the deployment that defined the applied set (or None);
    * ``latest``: the newest deployment that reported any migration outcome
      (or None) -- its status is shown so an in-flight or failed deploy is
      visible;
    * ``history_truncated``: True when the environment has more deployments
      than the scan reads, so an undated id may have been applied by an older
      one.
    """
    deployments = sorted(
        api.list_deployments(app_name, environment),
        key=_created_key,
        reverse=True,
    )
    latest = source = None
    applied_at_by_id, applied_by_id = {}, {}
    for summary in deployments[:MAX_DEPLOYMENTS_SCANNED]:
        detail = (
            api.get_deployment(
                app_name,
                environment,
                summary['DeploymentId'],
            )
            or {}
        )
        execution = migration_step(detail)
        if not execution:
            continue
        if latest is None:
            latest = {'deployment': detail, 'execution': execution}
        if source is None:
            if not _defines_applied_set(execution):
                continue
            source = {'deployment': detail, 'execution': execution}
            names = (execution.get('AppliedMigrationNames') or []) + (
                execution.get('SkippedMigrationNames') or []
            )
            applied_at_by_id = {
                migration_core.migration_id(n): '' for n in names
            }
        # Newest first, so the first deployment found applying an id is the
        # application the branch holds; an older one predates a re-apply.
        for name in execution.get('AppliedMigrationNames') or []:
            mid = migration_core.migration_id(name)
            if mid in applied_at_by_id and mid not in applied_by_id:
                applied_at_by_id[mid] = (
                    execution.get('EndedAt') or detail.get('EndedAt') or ''
                )
                applied_by_id[mid] = summary['DeploymentId']
        if len(applied_by_id) == len(applied_at_by_id):
            break
    return {
        'applied_at_by_id': applied_at_by_id,
        'applied_by_id': applied_by_id,
        'source': source,
        'latest': latest,
        'history_truncated': len(deployments) > MAX_DEPLOYMENTS_SCANNED,
    }


def _read_local_ids():
    try:
        return migration_core.read_local_migration_ids()
    except ValueError as e:
        raise ConfigError(str(e))
    except OSError as e:
        raise ConfigError(f'Failed to read migration files: {e}')


def _summary(entry):
    """Structured view of a ``read_cloud_migration_state`` entry.

    Carries the deployment's own outcome next to the migration step's, so a
    reader can tell a migration that failed from a deployment that failed
    before reaching it.
    """
    if entry is None:
        return None
    deployment = entry['deployment']
    execution = entry['execution']
    data = {
        'deploymentId': deployment.get('DeploymentId'),
        'status': execution.get('Status'),
    }
    for wire_key, key in (
        ('Status', 'deploymentStatus'),
        ('StatusReasonCode', 'deploymentStatusReasonCode'),
        ('StatusReason', 'deploymentStatusReason'),
    ):
        if deployment.get(wire_key):
            data[key] = deployment[wire_key]
    return data


def _failed_before_migrating(latest):
    """True when the latest deployment failed and its migrations never ran."""
    return (
        latest is not None
        and latest.get('deploymentStatus') == 'FAILED'
        and latest['status'] not in _TERMINAL
    )


def _latest_line(latest):
    """The human "latest run" line for a ``_summary`` view."""
    deployment_id = latest['deploymentId']
    if _failed_before_migrating(latest):
        code = latest.get('deploymentStatusReasonCode')
        why = latest.get('deploymentStatusReason')
        detail = ''.join(
            (
                f' ({code})' if code else '',
                f': {why}' if why else '',
            )
        )
        return (
            f'  Latest deployment {deployment_id} failed before running '
            f'migrations{detail}\n'
            '  No migrations were applied.\n'
        )
    # The step carries no reason of its own: a failed migration's is the
    # deployment's.
    why = latest.get('deploymentStatusReason')
    reason = f' ({why})' if why and latest['status'] == 'FAILED' else ''
    return (
        f"  Latest migration run: {latest['status']}{reason} "
        f'(deployment {deployment_id})\n'
    )


def _drift_notes(rows, has_files):
    """The human lines that say why flagged rows block a deploy, and the fix.

    A deploy refuses migrations that leave out an applied one, and a new
    migration that sorts before an applied one. A deploy with no migration file
    (``has_files`` false) applies and checks no migrations, so an applied
    migration missing locally blocks only the deploy that adds one.
    """
    lines = []
    missing = [r for r in rows if r['drift'] == migration_core.MISSING_LOCALLY]
    if missing:
        one = len(missing) == 1
        files = 'its file' if one else 'their files'
        head = (
            f'  {plural(len(missing), "applied migration")} '
            f'{"is" if one else "are"} missing locally'
        )
        if has_files:
            lines.append(
                f'{head}: a deploy refuses migrations that leave out an '
                f'applied one, so restore {files} in '
                f'{migration_core.MIGRATIONS_DIR}/ first.\n'
            )
        else:
            lines.append(
                f'{head}, and {migration_core.MIGRATIONS_DIR}/ holds no '
                'migration file, so a deploy applies no migrations. Restore '
                f'{files} before adding one: a deploy refuses migrations that '
                'leave out an applied one.\n'
            )
    ahead = [r for r in rows if r['drift'] == migration_core.OUT_OF_ORDER]
    if ahead:
        one = len(ahead) == 1
        newest = migration_core.newest_applied_id(
            r['id'] for r in rows if r['applied'] == 'yes'
        )
        lines.append(
            f'  {plural(len(ahead), "pending migration")} '
            f'{"is" if one else "are"} out of order: '
            f'{"it sorts" if one else "they sort"} before {newest}, the newest '
            f'applied migration, so a deploy refuses {"it" if one else "them"}. '
            f'Give {"it" if one else "each"} a timestamp later than '
            f'{newest[:14]}, renaming only a file no other environment has '
            'applied.\n'
        )
    return ''.join(lines)


def _next_steps(
    app_name, env_name, backend_status, latest=None, blocked=False
):
    """The human "Next" hint for pending migrations.

    A deploy runs migrations only against the app's backend, so for an app
    with no backend (e.g. created from a frontend-only ``amplify.jsonc``,
    the ``local init`` default) "deploy" alone would never apply them. When
    the latest deployment failed before its migrations ran, redeploying
    would most likely fail the same way, so its details come first. A
    failed migration run gets the same order: a file it refused (out of
    order, or changed since it was applied) fails every deploy until the
    file is fixed. ``blocked`` (a row :func:`_drift_notes` explains) says a
    deploy would be refused before any has failed, so the fix comes first
    there too.
    """
    deploy = f'aws amplifygen3 deploy --env {env_name}'
    if backend_status is None:
        return (
            f"\nApp '{app_name}' has no backend, so deploys do not apply "
            'migrations.\n'
            + next_steps_text(
                [
                    NextStep(
                        'Enable the "backend" block in amplify.jsonc',
                        'aws amplifygen3 local init --type fullstack',
                    ),
                    NextStep(
                        'Then deploy, which adds the backend and applies the '
                        'pending migrations',
                        deploy,
                    ),
                ]
            )
        )
    if backend_status.upper() == 'CREATING':
        return (
            f"\nApp '{app_name}' backend is still being created; a deployment "
            'applies pending migrations once it is READY.\n'
            + next_steps_text(
                [
                    NextStep(
                        'Watch the pending deployment',
                        f'aws amplifygen3 deployment list --env {env_name}',
                    )
                ]
            )
        )
    if _failed_before_migrating(latest):
        see, then = (
            'See why the latest deployment failed',
            'After fixing it, apply the pending migrations',
        )
    elif latest is not None and latest['status'] == 'FAILED':
        see, then = (
            "See the failed migration run's error and logs",
            'Fix what it reports, then apply the pending migrations',
        )
    elif blocked:
        return '\n' + next_steps_text(
            [
                NextStep(
                    'Fix the migrations flagged above, then apply the pending '
                    'migrations',
                    deploy,
                )
            ]
        )
    else:
        return '\n' + next_steps_text(
            [NextStep('Apply the pending migrations', deploy)]
        )
    return '\n' + next_steps_text(
        [
            NextStep(
                see,
                f"aws amplifygen3 deployment get --id {latest['deploymentId']} "
                f'--env {env_name}',
            ),
            NextStep(then, deploy),
        ]
    )


class BackendMigrationListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        'Show applied vs. pending migrations for the backend of a cloud '
        'environment: compares the ``migrations/*.sql`` files against the '
        "migrations the environment's deployments report applied (the "
        'newest deployment with a completed migration run). Each applied '
        'migration shows the end time and id of the deployment that applied '
        'it. Pending migrations are applied by ``aws amplifygen3 deploy``. A '
        'row is flagged when a deploy would refuse it: an applied migration '
        'missing locally, or a pending one out of order (sorting before the '
        'newest applied migration). For the local stack, use '
        '``aws amplifygen3 local migration list``.'
    )

    def _build_arg_table(self):
        # Only --app and --env: the applied set is read from the
        # environment's deployment history, not one deployment or branch.
        # Built from the app/env pair rather than by deleting the shared
        # target table's branch options, so an option added there later
        # (as --branch-arn was) is not accepted here and silently ignored.
        return _app_env_arg_table(
            'Environment whose backend to list migrations for. Defaults '
            'to preview. Shorthand: -e.'
        )

    def _execute(self, parsed_args, parsed_globals):
        env_name = resolve_target_env(parsed_args)
        # Read the files before any wire call so a naming error fails fast.
        local_ids = _read_local_ids()
        app_name = _resolve_app_or_exit(parsed_args)
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
        )
        state = read_cloud_migration_state(api, app_name, env_name)
        # Deploy applies migrations only for an app with a backend, so the
        # "Next" hint depends on whether the app has one (and its state).
        backend_status = stored_backend_status(api.get_app(app_name))
        rows = migration_core.build_rows(state['applied_at_by_id'], local_ids)
        for r in rows:
            r['applied_by'] = state['applied_by_id'].get(r['id'], '')
        applied = [r['id'] for r in rows if r['applied'] == 'yes']
        pending = [r['id'] for r in rows if r['applied'] == 'no']

        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'app': app_name,
                    'environment': env_name,
                    'migrations': rows,
                    'applied': applied,
                    'pending': pending,
                    'latestMigration': _summary(state['latest']),
                    'backendStatus': backend_status,
                },
                parsed_globals,
            )
            return 0

        out = sys.stdout
        out.write(
            f"Migrations for environment '{env_name}' of app '{app_name}': "
            f'{len(applied)} applied, {len(pending)} pending\n'
        )
        latest = _summary(state['latest'])
        if latest is None:
            out.write(
                '  No deployment in this environment has reported a '
                'migration run yet.\n'
            )
        else:
            out.write(_latest_line(latest))
        if rows:
            table = []
            for r in rows:
                by = r['applied_by'] or ''
                if by and not r['applied_at']:
                    by = f'(deployment {by}, no end time yet)'
                table.append(
                    (
                        r['id'],
                        migration_core.status_text(r),
                        format_timestamp(r['applied_at'])
                        if r['applied_at']
                        else '',
                        by,
                    )
                )
            out.write('\n')
            write_table(
                out,
                ('MIGRATION', 'STATUS', 'APPLIED AT', 'DEPLOYMENT'),
                table,
                indent='  ',
            )
        undated = len(state['applied_at_by_id']) - len(state['applied_by_id'])
        if undated:
            where = (
                f'is not among the newest {MAX_DEPLOYMENTS_SCANNED} '
                'deployments of this environment'
                if state['history_truncated']
                else "is not in this environment's deployment history"
            )
            out.write(
                f'  No applied time for {plural(undated, "migration")}: the '
                f'deployment that applied {"it" if undated == 1 else "them"} {where}.\n'
            )
        out.write(_drift_notes(rows, has_files=bool(local_ids)))
        if pending:
            out.write(
                _next_steps(
                    app_name,
                    env_name,
                    backend_status,
                    latest,
                    blocked=any(r['drift'] for r in rows),
                )
            )
        return 0


class BackendMigrationCommand(AmplifyGroupCommand):
    NAME = 'migration'
    DESCRIPTION = (
        "Inspect a cloud environment's backend migrations. "
        '``aws amplifygen3 migration list`` shows applied vs. pending '
        'migrations. Migrations are applied to the cloud by '
        '``aws amplifygen3 deploy``; to author and apply them locally, use '
        '``aws amplifygen3 local migration``.'
    )
    SUBCOMMANDS = [
        {
            'name': 'list',
            'command_class': BackendMigrationListCommand,
            'summary': 'Show applied vs. pending migrations.',
        },
    ]
