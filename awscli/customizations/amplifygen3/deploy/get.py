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
"""``aws amplifygen3 deployment get`` — combined deployment + rollout view.

A single ``aws amplifygen3 deployment get`` ALWAYS renders a
deployment-detail block and ADDITIONALLY appends a rollout block whenever
a gradual rollout is in progress on the target environment.

* The target deployment is the one named by the optional ``--id
  <deployment-id>`` flag, or — when ``--id`` is omitted — the environment's
  active deployment, resolved from the highest-weight entry of the
  environment leader alias ``RoutingConfig``. With nothing routed (before a
  first deployment succeeds) it is the environment's newest deployment,
  marked ``"Active": false`` under ``--output json``. An environment with
  no deployment at all reports an error and exits 249.
* The deployment-detail block (``api.get_deployment``) shows the deployment
  id, status, created timestamp, commit (when the deployment has a git
  source), and the deployment-scoped ``DomainName`` (when it has one) — the
  direct URL that bypasses the environment traffic split so a canary can be
  smoke-tested.
  It also shows ``StatusReasonCode`` / ``StatusReason`` when present, and a
  migrations block (``Steps.Migration``) when the deployment has a backend.
* A ``FAILED`` deployment ends with the ``logs get`` command that shows its
  full build and migration log (on stderr under ``--watch``).
* An env-var block is appended when ``GetDeployment`` returns
  ``EnvironmentVariables`` — the merged customer + binding vars for this
  deployment, with SENSITIVE values masked. Omitted when the list is empty.
* The rollout block is appended only when the environment leader alias
  (read via ``api.get_alias``, since ``AliasSummary`` does not carry
  the rollout fields) has a ``GradualRolloutState``. It is
  rendered by the ``control.py`` helpers, which are the single source of
  truth for rollout rendering.

``get`` is read-only: it issues only the ``ListAliases``, ``GetAlias`` and
``GetDeployment`` reads, plus ``ListDeploymentsForEnvironment`` when nothing
is routed and ``ListTagsForResource`` with ``--include-tags``, and performs
no mutation. Pause/resume are deferred to P1; GA has no
``PAUSED`` state, so a paused status is never rendered.
"""

import sys
import time

from awscli.customizations.amplifygen3.api import (
    AmplifyApiClient,
    check_deployment_environment,
)
from awscli.customizations.amplifygen3.app.utils import resolve_app_name
from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    safe_stderr_write,
)
from awscli.customizations.amplifygen3.deploy._migration_step import (
    migration_step,
)
from awscli.customizations.amplifygen3.deploy.control import (
    QUEUED,
    _render_rollout,
    _rollout_json,
    format_duration,
    queued_note,
    read_leader_alias,
    rollout_target_id,
    rollout_wait,
    routed_deployment_id,
)
from awscli.customizations.amplifygen3.deploy.deployer import (
    TERMINAL_FAILURE,
    TERMINAL_STATES,
    deployment_logs_step,
)
from awscli.customizations.amplifygen3.deploy.readiness import (
    deployment_branch,
)
from awscli.customizations.amplifygen3.error_category import CUSTOMER_ERROR
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    DeploymentFailedError,
    ReportedFailure,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
    render_env_var_lines,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK as _CHECK,
)
from awscli.customizations.amplifygen3.multi_env import (
    CROSS_MARK as _CROSS,
)
from awscli.customizations.amplifygen3.output import (
    detail_lines,
    time_rows,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.resource_tags import (
    TAGS_MEMBER,
    build_include_tags_argument,
    read_tags,
    tag_block,
    wants_tags,
)

#: How often ``--watch`` re-reads ``GetAlias`` + ``GetDeployment``.
_POLL_SECONDS = 5.0

#: Upper bound on a single ``--watch``. Sized to
#: outlast the longest GA preset (``linear-10pct-every-10m``, ten stages) with
#: room for the build ahead of it, so it never cuts off a healthy rollout. A
#: queued deployment's watch gets it again when its own rollout starts.
_WATCH_BACKSTOP_SECONDS = 7200.0


def _active_deployment_id(alias):
    """Return the active deployment id from the leader alias ``RoutingConfig``.

    The active deployment is the single highest-weight entry in the alias
    ``RoutingConfig`` (the deployment currently serving the environment).
    Returns ``None`` when the alias carries no routing entries (or none with a
    ``DeploymentId``), so the caller can fall back to requiring ``--id``.
    """
    return routed_deployment_id((alias or {}).get('RoutingConfig'))


def _newest_deployment_id(api, app_name, environment):
    """The id of *environment*'s most recently created deployment, or ``None``."""
    deployments = [
        d
        for d in api.list_deployments(app_name, environment=environment) or []
        if d.get('DeploymentId')
    ]
    if not deployments:
        return None
    # CreatedAt is required on the wire; one without it sorts first rather
    # than being compared with a value of another type.
    return max(
        deployments,
        key=lambda d: (d.get('CreatedAt') is not None, d.get('CreatedAt')),
    )['DeploymentId']


def _render_rows(heading, rows):
    """Render ``heading`` and its ``(label, value)`` rows, values aligned.

    A multi-line value (a list of names, a reason carrying a build-log tail)
    continues on the following lines in the value column.
    """
    return '\n'.join([heading, *detail_lines(rows, indent='  ')]) + '\n'


def _render_deployment_detail(deployment):
    """Render the always-on deployment-detail block.

    Prints the deployment id, status (``State``), the ``StatusReasonCode``
    and ``StatusReason`` when the service returns them, created timestamp
    (``CreatedAt`` via :func:`format_timestamp`), commit
    (``SourceConfig.GitSource.CommitId``, omitting the line when the
    deployment has no git source), the backend branch it ran against
    (``Branch.BranchName``, omitted for a frontend-only deployment or one
    whose branch does not exist yet), and the deployment URL (the
    deployment-scoped ``DomainName`` that bypasses the environment traffic
    split; omitted when the deployment has none, e.g. one cancelled while
    queued).
    """
    source_config = deployment.get('SourceConfig') or {}
    git_source = source_config.get('GitSource') or {}
    commit = git_source.get('CommitId')

    rows = [
        ('Deployment id', deployment.get('DeploymentId', '')),
        ('Status', deployment.get('Status', '')),
    ]
    if deployment.get('StatusReasonCode'):
        rows.append(('Reason code', deployment['StatusReasonCode']))
    if deployment.get('StatusReason'):
        rows.append(('Reason', deployment['StatusReason']))
    rows += time_rows(deployment, ('CreatedAt',), always=('CreatedAt',))
    if commit:
        rows.append(('Commit', str(commit)))
    branch = deployment_branch(deployment)
    if branch:
        rows.append(('Branch', branch))
    if deployment.get('DomainName'):
        rows.append(('Deployment URL', deployment['DomainName']))

    return _render_rows('Deployment', rows)


def _render_env_vars(deployment):
    """Render the deployment's env-var block, or ``''`` when it has none.

    ``GetDeployment`` returns ``EnvironmentVariables`` (``EnvVarOutput``
    entries: ``Key``, ``Value`` — absent for SENSITIVE — and ``Type``)
    carrying the merged customer + binding vars the orchestrator
    persisted for this deployment. Rendering reuses
    :func:`render_env_var_lines` so the masking and alignment match
    ``integration get``. There is no per-integration source attribution
    on the wire, so no Source column is rendered.
    """
    entries = deployment.get('EnvironmentVariables') or []
    if not entries:
        return ''
    lines = ['Environment variables']
    lines.extend(render_env_var_lines(entries))
    return '\n'.join(lines) + '\n'


def _render_migrations(deployment):
    """Render the migration step's block, or ``''`` when there is none.

    Shows the step's status and the applied and skipped migration names,
    one per line. Why a migration failed is the deployment's own
    ``StatusReason``, which the detail block already shows.
    """
    execution = migration_step(deployment)
    if not execution:
        return ''
    rows = [('Status', execution.get('Status', ''))]
    for label, key in (
        ('Applied', 'AppliedMigrationNames'),
        ('Skipped', 'SkippedMigrationNames'),
    ):
        rows.append((label, '\n'.join(execution.get(key) or ['-'])))
    return _render_rows('Migrations', rows)


def _render_backend_config(deployment):
    """Render the backend config this deployment sent, or ``''``.

    ``GetDeployment`` returns it as ``Backend.Auth`` and
    ``Backend.Database``, beside the ``MigrationsDirectory`` the
    deployment read; the rows show only the first two.
    """
    from awscli.customizations.amplifygen3.env.utils import backend_config_rows

    rows = backend_config_rows(deployment.get('Backend'))
    return _render_rows('Backend config', rows) if rows else ''


def _render_failure_hint(deployment, app_name, environment):
    """Render the pointer to the full deployment log, or ``''``.

    Only a ``FAILED`` deployment gets it: that is the one whose log explains
    what went wrong.
    """
    if deployment.get('Status') != 'FAILED':
        return ''
    hint = deployment_logs_step(
        app_name,
        environment,
        deployment.get('DeploymentId', ''),
    )
    return f'\n{hint}\n'


def _render_header(deployment, tags=None):
    """Render the parts of the view that a refresh almost never changes.

    The deployment detail and its env vars are fixed properties of one
    deployment: across a whole rollout only ``Status`` can move, and env vars
    not at all. Kept separate from the rollout block so ``--watch`` can reprint
    the part that is actually advancing without dragging this along with it.
    *tags* is ``None`` unless ``--include-tags`` was passed, and then adds a
    Tags section after the env vars.
    """
    return _join_sections(
        _render_deployment_detail(deployment),
        _render_migrations(deployment),
        _render_backend_config(deployment),
        _render_env_vars(deployment),
        _render_tags(tags),
    )


def _render_tags(tags):
    """Render the Tags section, or ``''`` without ``--include-tags``."""
    return '' if tags is None else tag_block(tags)


def _join_sections(*sections):
    """The non-empty ``sections`` with a blank line between them, as app
    get, env get and branch get set theirs apart. Each section ends in a
    newline."""
    return '\n'.join(section for section in sections if section)


def _render_rollout_section(alias, deployment, live=False):
    """Render the rollout block, or ``''`` when no rollout is in progress.

    The rollout is the environment's, and may move traffic to a deployment
    other than ``deployment``: the block names its canary and stable, and a
    deployment queued behind it says so under it.

    ``live`` drops the ``pass --watch to follow`` hint, which is already being
    acted on when a watch is what is doing the rendering.
    """
    status = (alias or {}).get('GradualRolloutState')
    if not status:
        return ''
    section = _render_rollout(status, alias, snapshot_hint=not live)
    if rollout_wait(alias, deployment) == QUEUED:
        section += f'  Queued:          {queued_note(status)}.\n'
    return section


def _render_view(deployment, alias, live=False, tags=None):
    """Render the whole human view: detail, env vars, and rollout when present.

    Assembled here rather than written straight to stdout so ``--watch`` can
    repaint the identical text a snapshot would have printed.
    """
    return _join_sections(
        _render_header(deployment, tags),
        _render_rollout_section(alias, deployment, live),
    )


def _build_payload(deployment, alias, routed=True, tags=None):
    """Build the ``--output json`` payload for a deployment + optional rollout.

    Mirrors :func:`_render_view` so both output modes surface the same fields
    from the same pair of reads. ``routed=False`` (nothing routed, so this is
    the environment's newest deployment) adds ``"Active": false``. *tags*
    (``--include-tags``) is added as ``Tags`` when given.
    """
    payload = dict(deployment)
    payload.pop('ResponseMetadata', None)
    if not routed:
        payload['Active'] = False
    if tags is not None:
        payload[TAGS_MEMBER] = tags
    status = (alias or {}).get('GradualRolloutState')
    if status:
        payload['Rollout'] = _rollout_json(status)
    return payload


def _settled_note(alias, deployment, pinned=True):
    """Return ``(failure, note)`` describing how a settled watch ended.

    ``failure`` is ``None`` when the watch ended well, else the
    :class:`ReportedFailure` that ends the command once ``note`` is shown.

    :func:`_is_settled` answers "can this change any more?", which is the right
    question for loop control and the wrong one for an exit code: it is true
    for ``SUCCEEDED`` and ``FAILED`` alike. This draws the distinction the
    service already makes, so the two are never conflated.

    Failed when the deployment reached a
    :data:`~awscli.customizations.amplifygen3.deploy.deployer.TERMINAL_FAILURE`
    status, or when its own rollout was ``CANCELLED`` -- aborted, with
    traffic rolled back to the previous deployment (any cancelled rollout
    when not ``pinned`` with ``--id``, since the watch then follows the
    environment). A failure note carries the service's
    ``StatusReason`` / ``StatusReasonCode``, worded the way ``deployment
    create`` words the same failure, because a watch that ends on ``FAILED``
    is close to useless without the reason.

    A failed deployment is attributed by its ``StatusReasonCode``, the same
    way ``deployment create`` attributes it. A cancelled rollout is the
    customer's: someone stopped it, or the app tripped its own rollback.
    """
    deployment_id = deployment.get('DeploymentId') or 'the deployment'
    status = deployment.get('Status')
    if status in TERMINAL_FAILURE:
        reason = deployment.get('StatusReason', 'Unknown error')
        note = f'Deployment {status.lower()}: {reason}'
        reason_code = deployment.get('StatusReasonCode')
        if reason_code:
            note += f' (StatusReasonCode: {reason_code})'
        # The same error ``deployment create`` raises for the same failure,
        # so both commands report it under one name and one reason-code
        # mapping.
        return ReportedFailure(
            GENERAL_ERROR_RC,
            errors=[DeploymentFailedError(note, reason_code=reason_code)],
        ), note
    state = (alias or {}).get('GradualRolloutState') or {}
    rollout = state.get('Status')
    target = rollout_target_id(state)
    # A promote or rollback routes all traffic in one step and leaves the last
    # rollout's record behind, so the note names the deployment served.
    serving = _active_deployment_id(alias) if target else None
    # A watch without --id follows the environment, so any cancelled rollout
    # is its failure; one pinned with --id fails only on its own rollout.
    if rollout == 'CANCELLED' and (
        not pinned
        or (target in (None, deployment_id) and serving != deployment_id)
    ):
        return ReportedFailure(
            GENERAL_ERROR_RC,
            reason='RolloutCancelled',
            category=CUSTOMER_ERROR,
        ), (
            'Rollout cancelled: traffic was rolled back to the previously '
            'deployed version.'
        )
    if rollout == 'COMPLETED' and serving in (None, target):
        return None, (
            f"Rollout complete: deployment '{target or deployment_id}' is "
            'serving all traffic.'
        )
    if rollout in ('COMPLETED', 'CANCELLED') and serving:
        return None, f"Deployment '{serving}' is serving all traffic."
    return None, f"Deployment '{deployment_id}' succeeded."


def _is_settled(alias, deployment):
    """Return ``True`` when there is nothing left for ``--watch`` to observe.

    Both halves of the view have to come to rest, because either one can still
    be moving while the other looks finished:

    * A rollout in ``IN_PROGRESS`` is still shifting traffic, however long ago
      its deployment succeeded.
    * A ``QUEUED`` / ``IN_PROGRESS`` deployment is still building, and on an
      environment with no rollout configured that build is the only thing a
      watch has to wait for.

    * A deployment queued behind another's rollout gets its own once that
      one ends: the moment between the two is not the end of the watch
      (bounded by ``control.ROLLOUT_HANDOVER_SECONDS``).

    A terminal rollout (``COMPLETED`` / ``CANCELLED``) plus a terminal
    deployment status means the view can no longer change, so the watch stops.

    Deliberately says nothing about whether the outcome was GOOD -- a
    ``FAILED`` deployment settles just as firmly as a ``SUCCEEDED`` one. The
    exit code comes from :func:`_settled_note` instead.
    """
    state = (alias or {}).get('GradualRolloutState') or {}
    if state.get('Status') == 'IN_PROGRESS' or rollout_wait(
        alias,
        deployment,
    ):
        return False
    return deployment.get('Status') in TERMINAL_STATES


def _unsettled_detail(alias, deployment):
    """Describe what a ``--watch`` was still waiting on when it stopped.

    Written to stderr alongside the backstop report so the reason the watch
    ended is never left to be inferred from the last painted block.
    """
    status = (alias or {}).get('GradualRolloutState') or {}
    deployment_id = deployment.get('DeploymentId') or 'the deployment'
    if status.get('Status') == 'IN_PROGRESS':
        total = len(status.get('Schedule') or [])
        stage = (status.get('CurrentStageIndex') or 0) + 1
        target = rollout_target_id(status)
        whose = (
            f"The rollout of '{target}'"
            if target and target != deployment_id
            else 'The rollout'
        )
        return f'{whose} is still advancing (stage {stage} of {total}).'
    return (
        f"Deployment '{deployment_id}' is still "
        f"{deployment.get('Status') or 'in progress'}."
    )


class _ViewPainter:
    """Append successive ``--watch`` snapshots to stdout.

    Prints only when something other than the clock changed. A watch
    reprinting on every poll would otherwise emit hundreds of blocks differing
    by a few seconds of ``Elapsed``, burying the two or three that actually
    record a stage advance.

    Follow-ups carry ONLY the section that is advancing. Reprinting the
    deployment id, commit and URL under every status update buries the two
    lines that moved in a dozen that did not; the header is printed once, up
    front, and again only if it changes (a deployment reaching ``SUCCEEDED``
    mid-watch), which is the one case where re-reading it is the point.
    Updates are separated by a blank line so consecutive blocks do not read as
    one.
    """

    _CLOCK_PREFIXES = ('  Elapsed:', '  Next advance:', '  As of:')

    def __init__(self, stream=None):
        self._stream = stream
        self._last_stable = None
        self._last_header = None

    def paint(self, header, section=''):
        """Render one snapshot, given its two halves.

        ``header`` is the slow-moving part (deployment detail, env vars) and
        ``section`` the part being watched (the rollout block). ``section``
        alone stands in for a repeat once ``header`` has been shown and has
        not changed.
        """
        stream = self._stream if self._stream is not None else sys.stdout
        view = _join_sections(header, section)
        stable = self._stable(view)
        if stable == self._last_stable:
            return
        header_stable = self._stable(header)
        if self._last_stable is None:
            stream.write(view)
        else:
            stream.write('\n')  # blank line between status updates
            # Fall back to the full view when the header itself moved, or when
            # there is no section to stand in for it (an environment with no
            # rollout, where the deployment build IS the update).
            if header_stable != self._last_header or not section:
                stream.write(view)
            else:
                stream.write(section)
        self._last_stable = stable
        self._last_header = header_stable
        # Unbuffered by hand: a watch that only flushed when its buffer filled
        # would show the user a frozen view.
        stream.flush()

    def _stable(self, view):
        return tuple(
            line
            for line in view.splitlines()
            if not line.startswith(self._CLOCK_PREFIXES)
        )


class DeploymentGetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Show details for one deployment: its ID, status, the status '
        'reason code and reason when there is one, creation '
        'time, commit (for git deployments), the backend branch it ran '
        'against (for an app with a backend), the migrations it applied '
        'and skipped, environment variables (sensitive values masked), '
        'and a deployment URL that reaches this deployment directly, '
        'bypassing any traffic split. By default the command shows the '
        'environment\'s active deployment, or its newest one when no '
        'deployment is routed (before a first '
        'deployment succeeds); pass --id to pick another.\n'
        '\n'
        'For a failed deployment, the output ends with the '
        '``aws amplifygen3 logs get`` command that shows its full build and '
        'migration log.\n'
        '\n'
        'If a gradual rollout is shifting traffic to a new deployment, '
        'the output also shows its progress: strategy, the canary '
        'deployment it moves traffic to and the stable one it moves it '
        'from, current stage, traffic split, status, elapsed time, and '
        'when it next advances. A deployment that succeeded during '
        "another deployment's rollout is marked Queued: it gets no "
        'traffic until that rollout ends, and then starts its own. These '
        'values are a snapshot of when the command ran. Pass --watch to '
        'keep the view updating until the rollout and the deployment '
        'finish; for a queued deployment, until its own rollout ends.'
    )
    ARG_TABLE = [
        {
            'name': 'id',
            'cli_type_name': 'string',
            'default': None,
            'required': False,
            'help_text': (
                'ID of the deployment to show. It must be a deployment of '
                'the --env environment; an ID of another environment fails '
                'with a not-found error. If omitted, shows the '
                'active deployment of the environment set by --env, or its '
                'newest deployment when none is routed. Fails if that '
                'environment has no deployment yet. During a gradual '
                'rollout, the active deployment is the stable one, which '
                'served before the rollout started. It stays the default '
                'until the rollout completes, even after the canary gets '
                "most of the traffic. Pass the canary's ID to show it."
            ),
        },
        {
            'name': 'watch',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Keep the view updating until the rollout and the '
                'deployment finish (for a queued deployment, its own '
                'rollout), instead of printing it once. Exits '
                'non-zero if the deployment fails, the rollout is '
                'cancelled, or either is still running after 2 hours '
                '(for a queued deployment, 2 hours from the start of its '
                'own rollout). '
                'Press Ctrl-C to stop watching early.'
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
    _SHORT_ALIASES = {'app': '-a', 'env': '-e', 'config': '-c'}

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
        arg_table['include-tags'] = build_include_tags_argument('deployment')
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        app_name = resolve_app_name(
            parsed_args.app,
            parsed_args.config,
        )
        environment = parsed_args.env
        # Read by _read, which every pass of a --watch goes through.
        self._include_tags = wants_tags(parsed_args)
        self._tags = None
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # ``is True`` rather than a truthiness test: a test double standing in
        # for parsed_args (a bare MagicMock) yields a truthy attribute for
        # every name, which would silently send a snapshot read into the watch
        # loop. Only argparse's own store_true value opts in.
        if getattr(parsed_args, 'watch', False) is not True:
            return self._snapshot(
                api,
                app_name,
                environment,
                parsed_args,
                parsed_globals,
            )

        return self._watch(
            api,
            app_name,
            environment,
            parsed_args,
            parsed_globals,
        )

    def _read(self, api, app_name, environment, explicit_id):
        """Read the leader alias and the target deployment.

        Returns ``(alias, deployment)``. Shared by the snapshot and watch
        paths so a refresh sees exactly what a fresh invocation would, and so
        the deployment id is re-resolved on every pass: a rollout that
        completes mid-watch moves the environment's active deployment, and a
        watch pinned to the id it resolved first would keep reporting the one
        that is no longer serving.
        """
        # Read the environment (leader) alias, resolved by TYPE
        # (Type == 'ENVIRONMENT') rather than by name so custom
        # environments (alias named ``env-<name>``) resolve correctly.
        # ``None`` (no leader alias yet) becomes an empty dict so the
        # --id / no-deployment handling below applies.
        alias = api.get_environment_alias(app_name, environment) or {}

        # The rollout block needs GradualRolloutState and
        # GradualRolloutConfig, which ``AliasSummary`` -- what ListAliases
        # (and therefore ``get_environment_alias``) returns -- does not
        # carry. They live only on the ``GetAlias`` response, so the summary is
        # used to learn the leader's NAME and a second read fetches the full
        # record.
        #
        # Best-effort: the deployment detail below does not depend on this,
        # so a failed read costs the rollout block rather than the command.
        alias = (
            read_leader_alias(
                api,
                app_name,
                environment,
                alias.get('AliasName'),
            )
            or alias
        )

        # Resolve the target deployment id: explicit --id, else the active
        # deployment from the leader alias routing, else the environment's
        # newest deployment. Nothing routes to any deployment before one first
        # succeeds.
        deployment_id = explicit_id or _active_deployment_id(alias)
        self._routed = bool(deployment_id)
        if not deployment_id:
            deployment_id = _newest_deployment_id(api, app_name, environment)
            # Said again only if a watch moves to a newer deployment.
            if (
                deployment_id
                and getattr(self, '_noted_newest', None) != deployment_id
            ):
                self._noted_newest = deployment_id
                safe_stderr_write(
                    f"No deployment is routed in '{environment}'; showing its "
                    f'newest, {deployment_id}.\n'
                )
        if not deployment_id:
            raise AmplifyResourceNotFoundError(
                'No deployment to show: pass --id <deployment-id> or deploy '
                'to this environment first.'
            )

        deployment = api.get_deployment(app_name, environment, deployment_id)
        # GetDeployment answers for another environment's id too, so an
        # --id must name a deployment of --env. The resolved ids are this
        # environment's own: its alias routes to them, or it listed them.
        if explicit_id:
            check_deployment_environment(
                deployment,
                app_name,
                environment,
                deployment_id,
            )
        if getattr(self, '_include_tags', False):
            self._tags = self._deployment_tags(api, deployment)
        return alias, deployment

    def _deployment_tags(self, api, deployment):
        """The tags on *deployment*, read once per deployment.

        A ``--watch`` re-reads the deployment every few seconds, and its tags
        do not change on their own, so they are read again only when the
        watch moves to another deployment (a rollout that completes moves the
        environment's active one). Inside :meth:`_read`, so a failed read in
        a watch is retried like a failed ``GetDeployment``.
        """
        arn = deployment.get('DeploymentArn')
        cached = getattr(self, '_tags_read', None)
        if cached is None or cached[0] != arn:
            label = f"deployment '{deployment.get('DeploymentId', '')}'"
            self._tags_read = (arn, read_tags(api, arn, label))
        return self._tags_read[1]

    def _snapshot(
        self, api, app_name, environment, parsed_args, parsed_globals
    ):
        """Print one point-in-time view and exit 0."""
        alias, deployment = self._read(
            api,
            app_name,
            environment,
            parsed_args.id,
        )
        tags = getattr(self, '_tags', None)
        if wants_structured_output(parsed_globals):
            self._display_structured(
                _build_payload(deployment, alias, self._routed, tags),
                parsed_globals,
            )
        else:
            sys.stdout.write(
                _render_view(deployment, alias, tags=tags)
                + _render_failure_hint(deployment, app_name, environment)
            )
        return 0

    def _watch(self, api, app_name, environment, parsed_args, parsed_globals):
        """Refresh the view until it settles or the deadline is reached.

        The loop is driven by status, not by the clock: it returns as soon as
        :func:`_is_settled` says the view can no longer change, with the code
        :meth:`_report_settled` derives from the terminal state.
        :data:`_WATCH_BACKSTOP_SECONDS` covers only the case that never
        arrives -- a rollout that stops advancing -- and exits
        ``IN_PROGRESS_RC``.

        The clock is read through the module-level ``time`` so a test can
        replace it wholesale, which is how the other watch surfaces are
        driven without real time passing.
        """
        structured = wants_structured_output(parsed_globals)
        painter = _ViewPainter()
        deadline = time.monotonic() + _WATCH_BACKSTOP_SECONDS
        alias, deployment = self._read(
            api,
            app_name,
            environment,
            parsed_args.id,
        )
        # A queued deployment's watch spans another rollout before its own:
        # the backstop restarts once, when its own rollout starts.
        waited = False
        restarted = False
        if structured:
            safe_stderr_write('Watching the deployment...\n')

        while True:
            tags = getattr(self, '_tags', None)
            if not structured:
                painter.paint(
                    _render_header(deployment, tags),
                    _render_rollout_section(alias, deployment, live=True),
                )

            state = alias.get('GradualRolloutState') or {}
            if rollout_wait(alias, deployment):
                waited = True
            elif (
                waited
                and not restarted
                and rollout_target_id(state)
                == (deployment.get('DeploymentId'))
            ):
                deadline = time.monotonic() + _WATCH_BACKSTOP_SECONDS
                restarted = True

            if _is_settled(alias, deployment):
                if structured:
                    self._display_structured(
                        _build_payload(deployment, alias, self._routed, tags),
                        parsed_globals,
                    )
                return self._report_settled(
                    alias,
                    deployment,
                    app_name,
                    environment,
                    pinned=parsed_args.id is not None,
                )

            if time.monotonic() >= deadline:
                if structured:
                    self._display_structured(
                        _build_payload(deployment, alias, self._routed, tags),
                        parsed_globals,
                    )
                return self._backstop_reached(alias, deployment)

            # Never sleep past the backstop: an unclamped poll interval would
            # carry the watch a few seconds beyond the bound it reported.
            time.sleep(
                min(_POLL_SECONDS, max(0.0, deadline - time.monotonic()))
            )
            try:
                alias, deployment = self._read(
                    api,
                    app_name,
                    environment,
                    parsed_args.id,
                )
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                safe_stderr_write(f'  Transient error (retrying): {e}\n')

    def _report_settled(
        self, alias, deployment, app_name, environment, pinned=True
    ):
        """Write the terminal result line, then return 0 or raise.

        Follows ``domain verify --watch``: a ``\u2713``/``\u2717`` line on
        stderr (the view itself stays on stdout) and an exit code derived from
        which of the two it was. A failure raises :class:`ReportedFailure`
        at ``GENERAL_ERROR_RC`` rather than returning a state code, because
        a failed deployment or a rolled-back rollout is a real failure, not a
        resource still on its way somewhere.
        """
        failure, note = _settled_note(alias, deployment, pinned)
        safe_stderr_write(f'{_CROSS if failure else _CHECK} {note}\n')
        safe_stderr_write(
            _render_failure_hint(deployment, app_name, environment)
        )
        if failure is not None:
            raise failure
        return 0

    def _backstop_reached(self, alias, deployment):
        """Report a ``--watch`` that ended without the view settling.

        Always :data:`~awscli.customizations.amplifygen3.exit_codes.IN_PROGRESS_RC`,
        because with no caller-supplied deadline there is no longer a wait that
        can "fail". Reaching the backstop means the rollout is still going
        after longer than any GA preset takes -- a state, which is what
        the 10-19 block describes, not an error. It is still non-zero, so
        ``deployment get --watch && <next step>`` will not run the next step
        against a rollout that never landed.
        """
        safe_stderr_write(
            f'Stopped watching after '
            f'{format_duration(_WATCH_BACKSTOP_SECONDS)}: '
            f'{_unsettled_detail(alias, deployment)} Re-run to continue.\n'
        )
        return IN_PROGRESS_RC
