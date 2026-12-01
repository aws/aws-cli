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
"""``aws amplifygen3 network disconnect`` -- detach a connector from an env.

Like ``connect``, this leaf is environment scoped: it never touches
connector state, it updates the environment through ``UpdateEnvironment``.
The connector resource itself survives the detach and stays available
for other environments.

There is deliberately no ``--name`` flag. Each stage of an environment
carries at most one connector, so ``--env`` plus the requested stages
identify what to remove: each requested stage is cleared by sending
``""`` to its own connector field. No name -> ARN resolution is needed
for removal.

``--stage`` is what selects the stages. Omitting it requests both
stages, which clears ``BuildNetworkConnectorArn`` and
``ComputeNetworkConnectorArn`` together and keeps every pre-``--stage``
invocation byte-identical to what it sent before. Naming one stage
narrows the write to that stage's field and leaves the other stage's
field omitted from the request body -- never sent as ``""``, which on
``OptionalNetworkConnectorArn`` means remove and would silently detach a
stage the caller never named.

Options:

  * ``-e`` / ``--env``     -- environment to detach (required).
  * ``--stage``            -- deployment stage to detach, ``build`` or
    ``runtime`` (optional, repeatable; defaults to both stages).
  * ``-a`` / ``--app``     -- app name override.
  * ``-c`` / ``--config``  -- path to ``amplify.jsonc`` for app
    resolution.

``--app`` / ``--config`` mirror the other env-scoped amplifygen3 commands
(``amplifygen3 network connect``, ``amplifygen3 integration connect``,
the ``amplifygen3 env`` leaves): the app is resolved
``amplify.jsonc`` -> ``package.json`` -> cwd basename, with ``--app``
overriding the resolved name and ``--config`` pointing the resolution at
a non-default config path.

``--env`` is not marked ``required`` at the argparse layer: that
enforcement would abort before ``_execute`` could prompt for the missing
value. A missing value is resolved in ``_execute`` instead -- prompted
for when interactive or failed fast with a specific stderr message when
headless -- matching every other ``network`` leaf.

The attachment is environment state held server-side: no
``amplify.jsonc`` write, and the revert to public internet egress
happens on the next deploy, for the requested stages only -- in-flight
rollouts keep the configuration they were created with.
"""

import sys
from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.env.utils import _resolve_app_or_exit
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.network.utils import (
    Stage,
    order_stages,
    parse_stages,
    prompt_for_required_option,
    stage_wire_params,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)


__all__ = [
    'NetworkDisconnectCommand',
]


# The ``GetEnvironment`` response field each stage's attachment lives in,
# as named by the shipped botocore service model. Keyed by :class:`Stage`
# member rather than by token so the mapping cannot drift from the enum
# (same pattern as ``connect``'s JSON key map). These are the read field
# names -- the enum's ``wire_param`` carries the ``update_environment``
# keyword for the write side.
_STAGE_ARN_FIELDS = {
    Stage.BUILD: 'BuildNetworkConnectorArn',
    Stage.RUNTIME: 'ComputeNetworkConnectorArn',
}

# ``--output json`` key each stage's cleared connector field is reported
# under -- the same camelCase keys ``connect`` emits, so a scripted caller
# reads one vocabulary across both commands. Keyed by :class:`Stage` member
# so the mapping cannot drift from the enum. Only the requested stages'
# keys are emitted: a key for an unrequested stage would report ``""`` for
# a field the command deliberately left alone.
_STAGE_ARN_JSON_KEYS = {
    Stage.BUILD: 'buildNetworkConnectorArn',
    Stage.RUNTIME: 'computeNetworkConnectorArn',
}

# ``OptionalNetworkConnectorArn`` semantics: omitting a field leaves the
# assignment unchanged, while an empty string removes it. Detach is
# therefore "send '' to each requested stage's field" -- sending nothing
# there would be a no-op update. The same distinction is what protects an
# unrequested stage: its param is left at the client's ``UNSET`` default
# so the field is omitted and that stage's attachment, including the
# absence of one, survives unchanged.
_REMOVE_CONNECTOR = ''


def _attached_stages(environment, stages):
    """Return the requested stages that currently carry an attachment.

    Each requested stage is judged on its own connector field: there is
    no "either field" collapse here, because under per-stage semantics
    one stage can be attached while the other is clear. A field that is
    absent, ``None``, ``''``, or whitespace-only counts as clear; a stage
    is attached only when its field holds at least one non-whitespace
    character.

    The result is ordered ``build`` before ``runtime`` so callers can
    report it directly.

    Both connector fields live under the environment's ``NetworkConfig``,
    not under ``Web`` and not at the top level. Reading the wrong
    level here does not raise -- every stage would simply look clear -- so
    the detach would report "nothing to do" while an attachment was still
    in place.
    """
    environment = environment or {}
    network_config = environment.get('NetworkConfig') or {}
    if not isinstance(network_config, dict):
        network_config = {}
    return tuple(
        stage
        for stage in order_stages(stages)
        if (network_config.get(_STAGE_ARN_FIELDS[stage]) or '').strip()
    )


def _stage_list(stages):
    """Return ``stages`` as a comma-separated token list for text output.

    Rendered from the :class:`Stage` members themselves so output only
    ever carries the ``--stage`` vocabulary -- never a wire field name --
    and only after :func:`order_stages`, so the order is always ``build``
    before ``runtime``.
    """
    return ', '.join(str(stage) for stage in stages)


class NetworkDisconnectCommand(AmplifyBaseCommand):
    NAME = 'disconnect'
    DESCRIPTION = (
        'Detach the network connector from an app environment, so the '
        'app goes back to sending traffic over the public internet. No '
        'connector name is needed: an environment has at most one '
        'connector per deployment stage (build or runtime), so --env '
        'plus the requested stages identify what to remove. Omit --stage '
        'to clear both the build and the runtime stage, which is the '
        'default; a stage that is not requested keeps whatever it is '
        'attached to now.\n'
        '\n'
        'The connector itself is not deleted and stays available to other '
        'environments; to remove it, run ``aws amplifygen3 network '
        'delete``. The change is saved on the environment, not in '
        'amplify.jsonc, and takes effect on the next deploy; deployments '
        'already running are unaffected. Detaching a stage that has no '
        'connector does nothing.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()

        # -e / --env: target environment (required). Not marked required
        # at the argparse layer so a missing value can be prompted for /
        # headless-rejected in _execute, matching the other network
        # leaves. No --name counterpart: each environment has at most
        # one connector, so --env alone identifies the attachment.
        arg_table['env'] = _ShortAliasArgument(
            name='env',
            short_name='-e',
            required=False,
            help_text=(
                'Environment to detach the connector from, such as '
                'preview or production. No connector name is needed: '
                'whatever connector is attached to each requested stage '
                'is removed, starting with the next deploy. If omitted, '
                'the command prompts for it; in CI you must pass it. '
                'Shorthand: -e.'
            ),
        )
        # Not required at the argparse layer so _execute can prompt;
        # flagged for the docs so the help shows [required].
        arg_table['env']._DOCUMENT_AS_REQUIRED = True

        # --stage: repeatable deployment stage selector. Same repeatable
        # shape as connect's --stage (and create/edit's --subnet /
        # --security-group): each occurrence appends to a list, which
        # _execute resolves through the shared parse_stages helper.
        # Deliberately no argparse choices=: validation stays client-side
        # so an invalid token reports ALL rejected values in supply order
        # and trims surrounding whitespace.
        #
        # ``action='append'`` makes argparse produce a ``list``. A
        # ``CustomArgument`` without ``nargs`` builds a scalar-string
        # ``argument_model``, and ``BasicCommand.__call__`` would then
        # validate the list against that scalar shape and fail with a
        # botocore ``ParamValidationError`` before ``_run_main`` ever
        # runs. Clearing ``argument_model`` skips that step (the same
        # thing the framework does for ``nargs`` args), so the list
        # reaches ``parse_stages`` untouched -- and an omitted flag stays
        # ``None``, which still means both stages.
        stage_arg = CustomArgument(
            name='stage',
            action='append',
            required=False,
            help_text=(
                'Stage to detach the connector from: build or runtime. '
                'Repeatable: pass --stage once per stage. Omit --stage to '
                'clear both stages. The order the stages are supplied in '
                'does not matter. No connector name is needed: --env plus '
                'the requested stages identify what to remove. A stage '
                'that is not requested keeps whatever it is attached to '
                'now.'
            ),
        )
        stage_arg.argument_model = None
        arg_table['stage'] = stage_arg

        # -a / --app and -c / --config: app resolution overrides,
        # consistent with the other env-scoped amplifygen3 commands.
        arg_table['app'] = _ShortAliasArgument(
            name='app',
            short_name='-a',
            required=False,
            help_text=(
                'App name. If omitted, the name is read from the config '
                'file (amplify.jsonc by default, see --config), then '
                'package.json in the current directory, then the current '
                'directory name. Shorthand: -a.'
            ),
        )
        arg_table['config'] = _ShortAliasArgument(
            name='config',
            short_name='-c',
            required=False,
            help_text=(
                'Path to the configuration file to read the app name from '
                'when --app is not passed. Defaults to amplify.jsonc in the '
                'current directory. Shorthand: -c.'
            ),
        )

        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        """Detach the connector from the environment.

        Flow:

          1. Validate AWS credentials up front so a missing / expired
             credential fails with ``AuthError`` before any other work.
          2. Resolve the requested stage set from the repeatable
             ``--stage`` flag (absent means both stages). This runs
             first, before the prompts and before any API call, so a
             rejected token costs zero round-trips and nothing is
             detached.
          3. Resolve ``--env`` -- prompt when interactive or fail fast
             with a specific stderr message when headless -- matching
             the other ``network`` leaves. There is no connector name to
             resolve or shape-validate: whatever the requested stages
             are attached to is what gets removed.
          4. Resolve the app through the shared env-scoped helper
             (``amplify.jsonc`` -> ``package.json`` -> cwd basename, with
             ``--app`` / ``--config`` overrides) so ``disconnect``
             defaults exactly like ``connect``.
          5. ``GetEnvironment`` pre-check, mandatory on every invocation
             and always before the write. Each requested stage is judged
             on its own connector field (see :func:`_attached_stages`);
             when every requested stage is already clear the environment
             already has public egress for what was asked, so print a
             no-op message and return RC 0 without an update. Reading
             before writing is what makes the idempotent path honest --
             it lets the command say "nothing to do" instead of claiming
             a detach it did not perform. A pre-check failure never
             reaches ``UpdateEnvironment``, so no state changes.
          6. Otherwise a single ``UpdateEnvironment`` sending ``''`` for
             every requested stage's connector param -- including a
             requested stage the pre-check found already clear, since
             re-asserting ``''`` on an already-clear field changes
             nothing and keeps the write to one call. ``''`` (not
             "omit") is the service's remove semantics; an unrequested
             stage's param is left at the client's ``UNSET`` default so
             its field is omitted from the request body entirely. A
             write failure here exits with the error's own RC, leaving
             every stage exactly as the pre-check found it, because the
             write is the only state-changing call.
          7. Print the detach confirmation -- naming the stages cleared
             and the requested stages that were already clear -- plus
             the next-deploy revert note and return RC 0. Only the
             stages the pre-check found attached count as cleared, so
             the report never claims a detach the invocation did not
             perform.

        No ``amplify.jsonc`` write: the attachment is environment state
        held server-side. The connector resource itself is untouched and
        stays available for other environments.

        Error surfacing: the API client maps every modeled service error to
        an ``AmplifyError`` (404 to the ``AmplifyResourceNotFoundError``
        subclass) and the ``AmplifyBaseCommand`` envelope prints the
        reason to stderr and returns its own RC. Both calls are wrapped
        only to add which resource failed, because the raw service reason is
        ambiguous on its own: a 404 from either ``GetEnvironment`` or
        ``UpdateEnvironment`` means the app or environment does not
        exist, so the message names both and points at the ``--app`` /
        ``--config`` resolution overrides. There is no
        connector-not-found case here -- ``disconnect`` never resolves a
        connector name -- so a 404 can only be about the environment.
        Non-404 failures (auth, quota, throttling, internal) keep the service
        reason and gain the same locating context. Every path re-raises,
        so nothing is detached and ``amplify.jsonc`` is still untouched.
        The read failing means the pre-check never runs, and since the
        update is only reached after a successful read, no partial state
        is possible either way.
        """
        # (1) Credentials / region.
        validate_aws_credentials(self._session, parsed_globals)

        # (2) Requested stages first: absent --stage means both stages,
        # and a rejected token raises here -- before the prompt and
        # before any API call -- so nothing is detached.
        stages = parse_stages(parsed_args.stage)

        # (3) Resolve --env, prompting or failing fast.
        env_name = parsed_args.env or prompt_for_required_option(
            '--env',
            'the environment name',
            example='production',
        )
        env_name = env_name.strip()
        if not env_name:
            raise ValidationError(
                '--env must be a non-empty environment name.'
            )

        # (4) App: amplify.jsonc -> package.json -> cwd basename, with
        # --app / --config overrides (shared env-scoped helper).
        app_name = _resolve_app_or_exit(parsed_args)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # (5) Pre-check, run on every invocation before the write and
        # never skipped; a failure here means UpdateEnvironment is not
        # reached and no state changes. A failure is always about the
        # environment or app: no connector name is resolved by this
        # command.
        try:
            environment = api.get_environment(app_name, env_name) or {}
        except AmplifyResourceNotFoundError as e:
            raise self._environment_not_found(e, env_name, app_name)
        except AmplifyError as e:
            raise e.with_message(
                f"Could not read environment '{env_name}' in app "
                f"'{app_name}' to check its network connector; nothing "
                f'was detached. Reason: {e}'
            )

        # Each requested stage is judged on its own field, so a stage the
        # caller did not name never influences the decision and one
        # attached stage is enough to make the write worthwhile.
        attached_stages = _attached_stages(environment, stages)
        if not attached_stages:
            self._render_detached(
                env_name=env_name,
                app_name=app_name,
                stages=stages,
                detached_stages=(),
                parsed_globals=parsed_globals,
            )
            return 0

        # (6) Clear each requested stage's connector field in one write.
        # stage_wire_params yields only the requested stages, so an
        # unrequested stage's param stays at the client's UNSET default
        # and its wire field is omitted from the request body -- never
        # '', which means remove and would detach a stage the caller
        # never named. A requested stage the pre-check found clear is
        # still sent '': re-asserting the removal is a no-change for
        # that field and keeps this to a single call. A 404 here means
        # the environment disappeared between the read and the write;
        # other service rejections keep their reason, and either way every
        # stage is left exactly as the pre-check found it.
        try:
            api.update_environment(
                app_name,
                env_name,
                **stage_wire_params(stages, _REMOVE_CONNECTOR),
            )
        except AmplifyResourceNotFoundError as e:
            raise self._environment_not_found(e, env_name, app_name)
        except AmplifyError as e:
            raise e.with_message(
                f'Could not detach the network connector from environment '
                f"'{env_name}' in app '{app_name}'; the environment "
                f'still has its connector attached. Reason: {e}'
            )

        # (7) Confirmation + next-deploy revert note. Only the
        # pre-check-attached stages are reported as cleared; any other
        # requested stage is reported as already clear.
        self._render_detached(
            env_name=env_name,
            app_name=app_name,
            stages=stages,
            detached_stages=attached_stages,
            parsed_globals=parsed_globals,
        )
        return 0

    def _environment_not_found(self, error, env_name, app_name):
        """Build the env/app-missing error for a service 404.

        Shared by the ``GetEnvironment`` pre-check and the
        ``UpdateEnvironment`` write because a 404 from either means the
        same thing: the resolved app or the named environment does
        not exist. ``disconnect`` resolves no connector name, so there is
        no other resource a 404 could refer to.

        The raw service reason ("Not found") does not say which of the two is
        missing, and the app is usually inferred rather than typed
        (``amplify.jsonc`` -> ``package.json`` -> cwd basename), so the
        message names both the environment and the resolved app and
        points at the overrides that change the latter -- otherwise a user
        in the wrong directory sees a 404 for an environment that does
        exist. It also states that nothing was detached, so a failed
        invocation is not mistaken for a completed one.
        """
        return error.with_message(
            f"Environment '{env_name}' was not found in app "
            f"'{app_name}'; nothing was detached. Check the environment "
            f'name and the resolved app (--app / --config). '
            f'Reason: {error}'
        )

    def _render_detached(
        self,
        *,
        env_name,
        app_name,
        stages,
        detached_stages,
        parsed_globals,
        stream=None,
    ):
        """Report the detach, or the idempotent no-op.

        ``stages`` is the resolved requested stage set; ``detached_stages``
        is the subset the ``GetEnvironment`` pre-check found attached and
        the write therefore cleared. Both are re-ordered here rather than
        trusted, so every stage token renders ``build`` before ``runtime``
        in text and JSON alike. An empty ``detached_stages`` means every
        requested stage was already clear -- the no-op path.

        Text form names the stages cleared and, separately, the requested
        stages that were already clear, so a mixed invocation reports
        exactly what it changed instead of implying it cleared everything
        it was asked about. The detach form adds the note that the
        cleared stages revert to public internet egress on the next
        deploy while running deployments keep their current
        configuration. The no-op form says "nothing to do" rather than
        claiming a detach.

        ``--output json`` emits ``stages`` (requested) and
        ``detachedStages`` (actually cleared), the connector field of each
        requested stage as ``""`` -- an unrequested stage contributes no
        key, because the command deliberately left that field alone --
        and the boolean ``detached`` on every RC 0 path, ``true`` exactly
        when ``detachedStages`` is non-empty, so existing scripted callers
        keep a stable field. The real detach additionally carries
        ``appliesOn``, and the no-op carries ``reason: "NotAttached"``.
        """
        stream = stream if stream is not None else sys.stdout
        requested = order_stages(stages)
        cleared = order_stages(detached_stages)
        already_clear = tuple(
            stage for stage in requested if stage not in cleared
        )

        if wants_structured_output(parsed_globals):
            payload = {
                'app': app_name,
                'env': env_name,
                'stages': [str(stage) for stage in requested],
                'detachedStages': [str(stage) for stage in cleared],
            }
            payload.update(
                (_STAGE_ARN_JSON_KEYS[stage], _REMOVE_CONNECTOR)
                for stage in requested
            )
            payload['detached'] = bool(cleared)
            if cleared:
                payload['appliesOn'] = 'next-deploy'
            else:
                payload['reason'] = 'NotAttached'
            self._display_structured(payload, parsed_globals, stream=stream)
            return

        if not cleared:
            stream.write(
                f"{CHECK_MARK} Environment '{env_name}' in app '{app_name}' "
                f'has no network connector attached on the requested '
                f'stages; nothing to do.\n'
            )
            stream.write(
                f'  Stages already clear: {_stage_list(already_clear)}\n'
            )
            return

        stream.write(
            f'{CHECK_MARK} Detached the network connector from environment '
            f"'{env_name}' in app '{app_name}'\n"
        )
        stream.write(f'  Stages cleared: {_stage_list(cleared)}\n')
        if already_clear:
            stream.write(
                f'  Stages already clear: {_stage_list(already_clear)}\n'
            )
        stream.write(
            "\n"
            f"  Note: applies on the next deploy of '{env_name}', which "
            f'reverts the cleared stages to public internet egress; a '
            f'stage that was not requested keeps its current attachment, '
            f'and deployments already running are unaffected. The '
            f"connector itself was not deleted -- use 'aws amplifygen3 network "
            f"delete' to remove it.\n"
        )
