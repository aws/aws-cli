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
"""``aws amplifygen3 deployment`` mid-rollout control support.

This module owns the ``abort`` command plus the shared rollout-status
helpers used by ``deployment get``.

``abort`` keys off the target environment (``-e/--env``) rather than a canary
deployment id: the service keys a gradual rollout by the environment
(leader) alias (``AppName``/``EnvironmentName``/``AliasName``), whose name
is the lowercased environment name. It takes no ``--id``. ``abort`` maps to the
alias-keyed ``CancelGradualRollout`` operation (an empty-body
``POST .../rollout/cancel``). The service stops only a rollout that is
``IN_PROGRESS``. It refuses one that has finished, was stopped, or has
reached 100% with a ``ValidationException``, and the command then exits with
``SERVICE_VALIDATION_RC``. A missing app, environment or alias is a
``ResourceNotFoundException``.

The rollout-rendering helpers (``_render_rollout`` / ``_rollout_json`` plus
the ``reverse_preset`` / ``format_duration`` building blocks) live here as the
single source of truth; the combined ``deployment get`` command in
``deploy/get.py`` imports them to append its rollout block whenever the
environment leader alias carries a ``GradualRolloutState``.

Pause/resume are deferred to P1 (Post-GA) and are not implemented here. GA has
no ``PAUSED`` state, so the rollout block never renders a paused status and
never applies the product doc's paused ``Next advance`` suppression rule.
"""

import sys
from datetime import datetime, timezone

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.deploy._migration_step import (
    timespan_seconds,
)
from awscli.customizations.amplifygen3.deploy._timestamps import (
    _coerce_to_datetime,
    format_timestamp,
    zone_label,
)
from awscli.customizations.amplifygen3.deploy.deployer import (
    deployment_watch_hint,
    note_traffic_propagation,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import SERVICE_VALIDATION_RC
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)

# Reverse preset map (service ``RolloutPreset`` enum member -> friendly preset
# name, e.g. ``CANARY_10_PERCENT_15_MINUTES`` -> ``canary-10pct-15m``). This is
# the single source of truth for the reverse mapping used by ``deployment
# get``'s rollout block. It is reused from ``env/utils`` (which owns the
# forward friendly->enum map) when importable; a local copy is kept as a
# fallback so ``deploy`` never hard-fails on an import ordering change and
# stays decoupled from the ``env`` command group.
try:  # pragma: no cover - exercised indirectly
    from awscli.customizations.amplifygen3.env.utils import (
        SERVICE_TO_ROLLOUT_PRESET,
    )
except Exception:  # pragma: no cover - defensive fallback
    SERVICE_TO_ROLLOUT_PRESET = {
        'ALL_AT_ONCE': 'instant',
        'CANARY_10_PERCENT_5_MINUTES': 'canary-10pct-5m',
        'CANARY_10_PERCENT_15_MINUTES': 'canary-10pct-15m',
        'CANARY_10_PERCENT_30_MINUTES': 'canary-10pct-30m',
        'LINEAR_10_PERCENT_EVERY_1_MINUTE': 'linear-10pct-1m',
        'LINEAR_10_PERCENT_EVERY_3_MINUTES': 'linear-10pct-3m',
        'LINEAR_10_PERCENT_EVERY_10_MINUTES': 'linear-10pct-10m',
    }


class _DeploymentControlCommand(AmplifyBaseCommand):
    """Shared base: resolve app + creds, then dispatch to ``_control``.

    Subclasses implement
    ``_control(self, api, app_name, parsed_args, parsed_globals)`` and
    return an integer exit code. This base validates credentials,
    resolves the app name and constructs the ``AmplifyApiClient``.

    Errors are deliberately not handled here. ``AmplifyBaseCommand``
    renders any ``AmplifyError`` through the shared envelope, which honours
    ``--cli-error-format``, prints the hint and retry guidance, and uses
    the error's own exit code -- so a rollout that does not exist reports
    ``AmplifyResourceNotFoundError``'s code rather than one chosen here.
    """

    # No ``--id``: the rollout is identified by the environment (leader)
    # alias, resolved from ``-e/--env`` (default ``preview``).
    ARG_TABLE = [
        {
            'name': 'env',
            'cli_type_name': 'string',
            'default': 'preview',
            'required': False,
            'help_text': (
                'Environment whose rollout to stop. Defaults to preview. '
                'Shorthand: -e.'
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
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        validate_aws_credentials(self._session, parsed_globals)
        app_name = resolve_app_name(
            parsed_args.app,
            parsed_args.config,
        )
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        return self._control(api, app_name, parsed_args, parsed_globals)

    def _control(self, api, app_name, parsed_args, parsed_globals):
        """Run the control operation. Return an integer exit code."""
        raise NotImplementedError('_control')


class DeploymentAbortCommand(_DeploymentControlCommand):
    NAME = 'abort'
    DESCRIPTION = (
        'Stop a gradual rollout that is in progress in an environment '
        'and send all traffic back to the previous deployment. The new '
        'deployment is kept in history, not deleted. The rollout is '
        'picked by --env, not by a deployment ID.\n'
        '\n'
        'Only a rollout that is in progress can be stopped. If the '
        "environment's rollout has already finished, was already "
        'stopped, or already sends all traffic to the new deployment, '
        'the command changes nothing and fails with exit '
        f'{SERVICE_VALIDATION_RC}. To go back to the previous deployment '
        'after a rollout has completed, run ``aws amplifygen3 rollback``.'
    )

    def _control(self, api, app_name, parsed_args, parsed_globals):
        # The environment (leader) alias name is the lowercased env name;
        # the service keys the rollout by this alias.
        alias_name = parsed_args.env.lower()
        api.stop_gradual_rollout(app_name, parsed_args.env, alias_name)
        if wants_structured_output(parsed_globals):
            # CancelGradualRollout returns an empty body. The service
            # refuses any rollout that is not in progress, so a success
            # means it is now CANCELLED, which is the state ``deployment
            # get`` reports under the same key.
            self._display_structured(
                {
                    'AppName': app_name,
                    'EnvironmentName': parsed_args.env,
                    'GradualRolloutState': 'CANCELLED',
                },
                parsed_globals,
            )
        else:
            sys.stdout.write(
                f"{CHECK_MARK} Stopped rollout for environment "
                f"'{parsed_args.env}'; traffic reverted to the previous "
                f"stable deployment.\n"
            )
        note_traffic_propagation()
        return 0


def reverse_preset(service_type):
    """Reverse-map a ``RolloutPreset`` enum member to its friendly name.

    ``CANARY_10_PERCENT_15_MINUTES`` -> ``canary-10pct-15m``. This is the
    single source of truth for the reverse mapping. An unknown / missing enum
    falls through to the raw value (or ``None``) so the caller can decide
    whether to render the line.
    """
    if not service_type:
        return None
    return SERVICE_TO_ROLLOUT_PRESET.get(service_type, service_type)


def _rollout_strategy(alias):
    """Return the friendly rollout preset for the environment leader alias.

    The preset lives on the environment's ``GradualRolloutConfig`` (on the
    alias), not on the per-rollout ``GradualRolloutState``. Returns ``None``
    when the alias carries no preset so the caller omits the Strategy line.
    """
    config = (alias or {}).get('GradualRolloutConfig') or {}
    preset_type = (config.get('PresetConfig') or {}).get('Preset')
    return reverse_preset(preset_type)


def format_duration(seconds):
    """Render a whole-second duration compactly, e.g. ``4m32s`` / ``1h4m32s``.

    Uses the absolute magnitude so callers can format both elapsed
    (``now - StartedAt``) and remaining (``EffectiveAt - now``) intervals; the
    caller supplies any directional prefix (e.g. ``in ``). Sub-minute
    durations render as ``0m5s`` for a stable, aligned column.
    """
    total = int(round(abs(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f'{hours}h{minutes}m{secs}s'
    return f'{minutes}m{secs}s'


def _now_utc():
    """Return the current tz-aware UTC time (indirection for testability)."""
    return datetime.now(timezone.utc)


def format_clock(dt):
    """Render ``dt`` as ``YYYY-MM-DD HH:MM:SS TZ`` in the host's local zone.

    Distinct from
    :func:`~awscli.customizations.amplifygen3.deploy._timestamps.format_timestamp`,
    which drops seconds: this renders the instant a time-relative value was
    computed, and a snapshot marker whose precision is coarser than the
    value it dates would be useless for judging how stale ``Elapsed`` and
    ``Next advance`` have become.
    """
    local = dt.astimezone()
    return f'{local:%Y-%m-%d %H:%M:%S} {zone_label(local)}'.rstrip()


def _as_utc(dt):
    """Normalise a possibly-naive datetime to tz-aware UTC.

    Wire timestamps are UTC by contract; a naive value (from a protocol layer
    that dropped the tzinfo) is treated as UTC so it can be subtracted against
    :func:`_now_utc` without a ``TypeError``.
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _stage_weight(schedule, index):
    """Return the integer canary weight for the current stage, or ``None``."""
    if 0 <= index < len(schedule):
        weight = schedule[index].get('Weight')
        if isinstance(weight, (int, float)) and not isinstance(weight, bool):
            return int(weight)
    return None


def routed_deployment_id(routing):
    """Return the id of the highest-weight entry of a routing list, or ``None``.

    The alias ``RoutingConfig`` and a rollout's ``SourceRoutingConfig`` /
    ``TargetRoutingConfig`` share this shape.
    """
    best_id = None
    best_weight = None
    for entry in routing or []:
        deployment_id = entry.get('DeploymentId')
        if not deployment_id:
            continue
        weight = entry.get('Weight') or 0
        if best_weight is None or weight > best_weight:
            best_weight = weight
            best_id = deployment_id
    return best_id


def rollout_target_id(state):
    """Return the deployment a rollout moves traffic to (the canary).

    Only the rollout state names it: the alias ``RoutingConfig`` reads stable
    100 / canary 0 until the rollout completes.
    """
    return routed_deployment_id((state or {}).get('TargetRoutingConfig'))


def rollout_source_id(state):
    """Return the deployment a rollout moves traffic from (the stable)."""
    return routed_deployment_id((state or {}).get('SourceRoutingConfig'))


def _utc(value):
    parsed = _coerce_to_datetime(value)
    return _as_utc(parsed) if parsed is not None else None


#: How long after a rollout ends a deployment that finished during it still
#: waits for its own to start (about 1.5 s live on 2026-11-06). Past this,
#: no rollout of its own is coming, and a watch stops waiting for one.
ROLLOUT_HANDOVER_SECONDS = 60

#: :func:`rollout_wait`: another deployment's rollout is in progress.
QUEUED = 'QUEUED'
#: :func:`rollout_wait`: that rollout has just ended; this one's starts next.
HANDOVER = 'HANDOVER'


def rollout_wait(alias, deployment, now=None):
    """Return why ``deployment`` gets no traffic yet: ``QUEUED``,
    ``HANDOVER``, or ``None`` when it waits for no rollout.

    One rollout runs per environment at a time, and a deployment that succeeds
    during another's rollout starts its own when that one ends. Nothing says
    "queued", so it is read from the times: a succeeded deployment that the
    rollout neither moves to nor from, that the alias does not serve, and that
    finished while the rollout ran.
    """
    alias = alias or {}
    state = alias.get('GradualRolloutState') or {}
    rollout = state.get('Status')
    if rollout not in ('IN_PROGRESS', 'COMPLETED', 'CANCELLED'):
        return None
    if deployment.get('Status') != 'SUCCEEDED':
        return None
    deployment_id = deployment.get('DeploymentId')
    target = rollout_target_id(state)
    if target is None or deployment_id in (
        target,
        rollout_source_id(state),
    ):
        return None
    # Promoted since: a promote routes all traffic in one step.
    if routed_deployment_id(alias.get('RoutingConfig')) == deployment_id:
        return None
    started = _utc(state.get('StartedAt'))
    finished = _utc(deployment.get('EndedAt') or deployment.get('CreatedAt'))
    if started is None or finished is None or finished < started:
        return None
    if rollout == 'IN_PROGRESS':
        return QUEUED
    ended = _utc(state.get('EndedAt'))
    if ended is None or finished > ended:
        return None
    now = _as_utc(now) if now is not None else _now_utc()
    if (now - ended).total_seconds() > ROLLOUT_HANDOVER_SECONDS:
        return None
    return HANDOVER


def queued_note(state):
    """Say why a queued deployment gets no traffic (no final period)."""
    return (
        f'{rollout_target_id(state)} is still rolling out; this deployment '
        'gets no traffic until it ends'
    )


def read_leader_alias(api, app_name, environment, alias_name):
    """Return the full leader alias record (``GetAlias``), or ``None``.

    Only ``GetAlias`` carries the rollout fields; ``ListAliases`` summaries
    omit them. Best-effort: no name or a failed read is ``None``.
    """
    if not alias_name:
        return None
    try:
        return api.get_alias(app_name, environment, alias_name)
    except AmplifyError:
        return None


class RolloutInProgressError(ValidationError):
    """A routing change refused because a gradual rollout is in progress.

    The service refuses ``UpdateAliasRouting`` on an alias whose rollout is
    ``IN_PROGRESS`` and names its own ``CancelGradualRollout`` operation in
    the message, which is not something a CLI user can run. This names the
    command that is. It exits ``SERVICE_VALIDATION_RC`` (251) whether the
    CLI saw the rollout before the write or the service refused the write,
    so the exit code does not depend on which got there first.
    """

    exit_code = SERVICE_VALIDATION_RC
    code = 'ROLLOUT_IN_PROGRESS'


def active_rollout(api, app_name, environment, alias_name):
    """The leader alias's ``GradualRolloutState`` while it is ``IN_PROGRESS``, else ``None``.

    Read from ``GetAlias`` (:func:`read_leader_alias`), which carries
    ``GradualRolloutState``; a ``ListAliases`` summary does not. A read that
    fails answers ``None``, leaving the decision to the service.
    """
    alias = read_leader_alias(api, app_name, environment, alias_name) or {}
    state = alias.get('GradualRolloutState') or {}
    return state if state.get('Status') == 'IN_PROGRESS' else None


def _at_full_weight(state):
    """Whether the rollout's current stage sends all traffic to the new deployment.

    The service refuses ``abort`` from then on, though the rollout is still
    ``IN_PROGRESS`` until the stage ends.
    """
    schedule = (state or {}).get('Schedule') or []
    weight = _stage_weight(
        schedule, (state or {}).get('CurrentStageIndex') or 0
    )
    return weight is not None and weight >= 100


def rollout_in_progress_error(environment, action, state=None, refused=None):
    """The error for ``action`` (``'roll back'``, ``'promote'``) during a rollout.

    ``state`` is the rollout's ``GradualRolloutState``, when read. ``refused``
    is the service's own ``ValidationError`` when it refused the write: its
    request id and wire code are kept, and only the words change.
    """
    abort = f"aws amplifygen3 deployment abort --env {environment}"
    status = f"aws amplifygen3 deployment get --env {environment}"
    message = (
        f"A gradual rollout is in progress in environment '{environment}', "
        f'so its deployment cannot be changed until the rollout ends.'
    )
    if _at_full_weight(state):
        hint = (
            f'The rollout already sends all traffic to the new deployment, so '
            f"it can no longer be stopped. Wait for it to finish ('{status}' "
            f'shows it), then {action}.'
        )
    elif action == 'roll back':
        hint = (
            f"To roll back now, run '{abort}': it stops the rollout and sends "
            f'all traffic back to the previous deployment. Or wait for the '
            f'rollout to finish, then roll back.'
        )
    else:
        hint = (
            f"To {action} now, first stop the rollout with '{abort}', which "
            f'sends all traffic back to the previous deployment. Or wait for '
            f'the rollout to finish.'
        )
    if refused is not None:
        return RolloutInProgressError(
            message,
            hint=hint,
            request_id=refused.request_id,
            wire_code=refused.wire_code,
            status=refused.status,
        )
    return RolloutInProgressError(message, hint=hint)


def update_routing_outside_a_rollout(
    api,
    app_name,
    environment,
    alias_name,
    deployment_id,
    action,
    checked=False,
):
    """``UpdateAliasRouting``, refused with the CLI's words during a rollout.

    Checked first from the alias's ``GradualRolloutState``, so the usual
    case needs no matching of the service's message. A rollout that starts
    between that read and the write is caught when the service refuses it:
    the alias is read again, and only a refusal while a rollout is in
    progress is reworded. Any other validation error passes through.
    ``checked`` says the caller has just made the first check itself.
    """
    if not checked:
        state = active_rollout(api, app_name, environment, alias_name)
        if state is not None:
            raise rollout_in_progress_error(environment, action, state=state)
    try:
        return api.update_alias_routing(
            app_name,
            environment,
            alias_name,
            deployment_id,
        )
    except ValidationError as refused:
        state = active_rollout(api, app_name, environment, alias_name)
        if state is not None:
            raise rollout_in_progress_error(
                environment,
                action,
                state=state,
                refused=refused,
            ) from refused
        raise


def rollout_watch_hint(app_name, environment, deployment, alias):
    """Return the "Next" pointer for a deployment a rollout holds back, or ``''``.

    It does not serve all traffic yet when its own rollout moves traffic to
    it in stages, or when it waits for another deployment's rollout.
    """
    state = (alias or {}).get('GradualRolloutState') or {}
    deployment_id = deployment.get('DeploymentId')
    wait = rollout_wait(alias, deployment)
    if wait == QUEUED:
        comment = queued_note(state)
    elif wait == HANDOVER or (
        state.get('Status') == 'IN_PROGRESS'
        and rollout_target_id(state) == deployment_id
    ):
        strategy = _rollout_strategy(alias)
        comment = 'traffic moves to it in stages'
        if strategy:
            # The hint puts its comment in parentheses already.
            comment += f', {strategy}'
    else:
        return ''
    return deployment_watch_hint(
        app_name,
        environment,
        deployment_id,
        comment=comment,
    )


def _render_rollout(status, alias, now=None, snapshot_hint=True):
    """Render the rollout block for the combined ``deployment get`` command.

    Layout::

      Rollout
        Strategy:        canary-10pct-15m
        Canary:          xgsai13yne
        Stable:          uc6z6xi84b
        Stage:           2 of 5
        Traffic split:   canary: 10%  |  stable: 90%
        Status:          advancing
        Elapsed:         4m32s
        Next advance:    in 10m28s
        As of:           2025-09-18 07:36:42 PDT (pass --watch to follow)

    Field derivation, all from the verified service model:

    * ``Strategy`` — reverse-mapped from the alias
      ``GradualRolloutConfig.PresetConfig.Preset`` (omitted when absent).
    * ``Canary`` / ``Stable`` — the deployments the rollout moves traffic to
      and from (``TargetRoutingConfig`` / ``SourceRoutingConfig``; each
      omitted when absent), so the block says whose rollout it is.
    * ``Stage`` — ``CurrentStageIndex + 1`` of ``len(Schedule)``.
    * ``Traffic split`` — ``canary: X%  |  stable: Y%`` where
      ``X = Schedule[CurrentStageIndex].Weight`` and ``Y = 100 - X``. Once the
      rollout has ended, ``CurrentStageIndex`` stays at the stage it ended on,
      so the split is read from the alias ``RoutingConfig`` instead: all
      traffic on whichever of the two it routes to, also after a later
      promote or rollback. The line is omitted when it routes to neither.
    * ``Status`` — ``advancing`` while ``Status == IN_PROGRESS``;
      otherwise the terminal status (``COMPLETED`` / ``CANCELLED``). GA has no
      ``PAUSED`` state, so a paused status is never rendered.
    * ``Elapsed`` — ``now - StartedAt`` (omitted when ``StartedAt`` is absent
      or unparseable). For an ended rollout, the ``StartedAt``-to-``EndedAt``
      span (:func:`timespan_seconds`), which no longer changes.
    * ``Ended`` — ``EndedAt``, for an ended rollout only.
    * ``Next advance`` — ``Schedule[CurrentStageIndex + 1].EffectiveAt - now``,
      shown ONLY while the rollout is in progress and a next stage exists.
      Rendered as ``in <duration>`` when the next advance is in the future,
      or ``overdue by <duration>`` when ``EffectiveAt`` is already in the past
      (the service is overdue to advance the stage) — never a misleading
      ``in <duration>`` for a past timestamp.
      The product doc's paused-specific suppression rule is a P1 deviation and
      is not applied here.
    * ``As of`` — the instant ``Elapsed`` / ``Next advance`` were computed,
      rendered ONLY when at least one of them was against the clock (never
      for an ended rollout, whose values are fixed). Both are derived
      client-side from absolute wire timestamps against the local clock, so
      they are frozen the moment they are printed: a block read two minutes
      ago still claims ``in 10m28s`` when the real answer is ``in 8m28s``.
      There is no server-side "time remaining" field to read instead (the
      service returns ``StartedAt`` and per-stage ``EffectiveAt`` only), so the
      honest fix is to date the values rather than imply they are live.
      ``As of`` is omitted entirely when neither time-relative line rendered,
      since there would be nothing for it to date.

    The label carries the staleness on its own: "as of" is already the idiom
    for "true at this instant, and not claimed to be true later", so the value
    needs no word like "snapshot" restating it. ``snapshot_hint`` adds only the
    actionable half, ``(pass --watch to follow)`` — "follow" rather than
    "refresh" because ``--watch`` is continuous, not a single re-read. Callers
    that are ALREADY following — the ``--watch`` loop in ``deploy/get.py``,
    which repaints this block on a timer — pass ``False``: the timestamp is
    still worth showing (it is what proves the view is advancing), but telling
    a watcher to pass ``--watch`` is noise.

    ``now`` defaults to the current UTC time; it is injectable for tests.
    """
    now = _as_utc(now) if now is not None else _now_utc()
    schedule = status.get('Schedule') or []
    total = len(schedule)
    index = status.get('CurrentStageIndex') or 0
    # The compound snapshot is ``GradualRolloutState`` and the scalar enum
    # it carries is ``Status`` (``GradualRolloutStatus``).
    state = status.get('Status', 'UNKNOWN')
    # The service keeps the last rollout's record, frozen at the stage it
    # ended on, until the next rollout starts.
    ended = state in ('COMPLETED', 'CANCELLED')

    lines = ['Rollout']

    strategy = _rollout_strategy(alias)
    if strategy:
        lines.append(f'  Strategy:        {strategy}')
    canary_id = rollout_target_id(status)
    if canary_id:
        lines.append(f'  Canary:          {canary_id}')
    stable_id = rollout_source_id(status)
    if stable_id:
        lines.append(f'  Stable:          {stable_id}')

    if total:
        lines.append(f'  Stage:           {index + 1} of {total}')
        if ended:
            # A promote or rollback routes all traffic in one step and
            # leaves the record as it was, so the split is the deployment
            # served.
            serving = routed_deployment_id((alias or {}).get('RoutingConfig'))
            if serving and serving == canary_id:
                split = (100, 0)
            elif serving and serving == stable_id:
                split = (0, 100)
            else:
                split = None
        else:
            canary = _stage_weight(schedule, index)
            split = None if canary is None else (canary, 100 - canary)
        if split is not None:
            canary, stable = split
            lines.append(
                f'  Traffic split:   canary: {canary}%  |  stable: {stable}%'
            )

    status_text = 'advancing' if state == 'IN_PROGRESS' else state
    lines.append(f'  Status:          {status_text}')

    # Tracks whether any clock-derived line was emitted, which is what the
    # trailing "As of" marker dates. Without one there is nothing to date,
    # and an unconditional marker would also make the block non-deterministic
    # for the fixtures that deliberately supply unparseable timestamps.
    clock_derived = False

    started = _coerce_to_datetime(status.get('StartedAt'))
    if ended:
        # An ended rollout took a fixed time; measuring to now would keep
        # it growing for as long as the record is kept.
        elapsed = timespan_seconds(status)
        if elapsed is not None:
            lines.append(f'  Elapsed:         {format_duration(elapsed)}')
        if _utc(status.get('EndedAt')) is not None:
            ended_at = format_timestamp(status.get('EndedAt'))
            lines.append(f'  Ended:           {ended_at}')
    elif started is not None:
        elapsed = (now - _as_utc(started)).total_seconds()
        lines.append(f'  Elapsed:         {format_duration(elapsed)}')
        clock_derived = True

    next_index = index + 1
    if not ended and 0 <= next_index < total:
        effective = _coerce_to_datetime(
            schedule[next_index].get('EffectiveAt')
        )
        if effective is not None:
            remaining = (_as_utc(effective) - now).total_seconds()
            if remaining > 0:
                lines.append(
                    f'  Next advance:    in {format_duration(remaining)}'
                )
            else:
                # EffectiveAt is in the past — the service is overdue to
                # advance this stage. format_duration() uses the absolute
                # magnitude, so render an explicit "overdue by" prefix rather
                # than a misleading "in <duration>".
                lines.append(
                    f'  Next advance:    overdue by '
                    f'{format_duration(remaining)}'
                )
            clock_derived = True

    if clock_derived:
        marker = format_clock(now)
        if snapshot_hint:
            marker += ' (pass --watch to follow)'
        lines.append(f'  As of:           {marker}')

    return '\n'.join(lines) + '\n'


def _rollout_json(status):
    """Build the structured rollout payload for ``--output json``.

    Emits the ``GradualRolloutState``, the ``CurrentStageIndex``, and the
    ``Schedule`` weights — the same fields
    surfaced in the text rollout block, consistent with the other
    amplifygen3 ``get`` commands.

    ``StartedAt`` / ``EndedAt`` are carried through verbatim rather than
    reduced to the durations the text block shows. The text ``Elapsed`` and
    ``Next advance`` are computed against the CLI's clock and go stale the
    instant they are printed; the absolute wire timestamps do not, so a
    machine reader can derive the same durations against its own clock at the
    moment it needs them. That makes the JSON view strictly more useful than
    a rendered duration would be, and it is why only the text block carries an
    ``As of`` marker.
    """
    return {
        'GradualRolloutState': status.get('Status'),
        'CurrentStageIndex': status.get('CurrentStageIndex'),
        'Schedule': status.get('Schedule') or [],
        'SourceRoutingConfig': status.get('SourceRoutingConfig') or [],
        'TargetRoutingConfig': status.get('TargetRoutingConfig') or [],
        'StartedAt': status.get('StartedAt'),
        'EndedAt': status.get('EndedAt'),
    }


# NOTE: The ``deployment get`` command is a single combined command that lives
# in ``deploy/get.py``. It ALWAYS renders a deployment-detail block (from
# ``GetDeployment``) and additionally appends a rollout block — rendered by the
# ``_render_rollout`` / ``_rollout_json`` helpers above (the single source of
# truth) — whenever the environment leader alias carries a
# ``GradualRolloutState``. There is intentionally no ``DeploymentGetCommand``
# class in this module.
