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
"""``aws amplifygen3 access-control enable`` — enable access control on one
or more environments.

The app must already have an app-level identity provider
configured (set it first with ``aws amplifygen3 access-control edit
--type <oidc|team> ...``). Provisioning is asynchronous; the command
returns
immediately with ``enabling``. Pass ``--watch`` to block until each
targeted environment settles into a terminal state.

``-e``/``--env`` is repeatable: the same flag
values are applied to each environment, per-environment results are
reported individually, and the command exits non-zero if any environment
fails.
"""

from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.access_control.utils import (
    ENABLE_ASYNC_NOTE,
    build_env_argument,
    confirm_access_control,
    describe_identity_provider,
    map_rule,
    map_scope,
    parse_rule_conditions,
    render_access_control_change,
    resolve_app_or_raise,
    target_envs,
    run_multi_env,
    validate_rule_and_conditions,
)
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.ci_wait import (
    build_timeout_argument,
    explicit_timeout_seconds,
    watch_budget,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import (
    collect_multi_env,
    multi_env_results_payload,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.app.utils import (
    APP_ARG_HELP_TEXT,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.waiter import (
    DEFAULT_TIMEOUT_SECONDS,
    WaitTimeout,
    wait_for_access_control,
)

# Statuses under which the service refuses EnableAccessControl
# (EnableAccessControlActivity: ENABLING/UPDATING -> in flight;
# ENABLED/UPDATE_FAILED -> already enabled, the previous rule still
# serves). ENABLE_FAILED and DISABLED fall through to re-enable there, so
# they do here too; any status we don't recognise is left for the service
# to judge rather than refused client-side.
_LIVE_ACCESS_CONTROL_STATUSES = frozenset(
    {'ENABLING', 'ENABLED', 'UPDATING', 'UPDATE_FAILED'}
)


class EnableCommand(AmplifyBaseCommand):
    NAME = 'enable'
    DESCRIPTION = (
        'Turn on access control for one or more environments, so '
        'visitors must sign in before they can open a deployment. The '
        'app needs an identity provider first; set one up with '
        '``aws amplifygen3 access-control edit``. By default every '
        'deployment requires sign-in and anyone who signs in is '
        'allowed; change this with --scope and --rule.\n'
        '\n'
        'Turning access control on takes a moment. The command waits '
        'briefly to confirm it; pass --watch to keep waiting until each '
        'environment is ready. Repeat -e for several environments.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()
        arg_table['app'] = _ShortAliasArgument(
            name='app',
            short_name='-a',
            help_text=APP_ARG_HELP_TEXT,
            required=False,
        )
        arg_table['env'] = build_env_argument(
            help_text=(
                'Environment to turn access control on for. Defaults to '
                'preview. Repeat the flag for several environments, for '
                'example -e preview -e production. Shorthand: -e.'
            ),
            required=False,
        )
        arg_table['scope'] = CustomArgument(
            name='scope',
            help_text=(
                "Which deployments require sign-in: 'all' (the default) "
                "for every deployment, or 'non-active' for every "
                'deployment except the active deployment, the one the '
                'environment URL serves, which stays public.'
            ),
            choices=['all', 'non-active'],
            default='all',
            required=False,
        )
        arg_table['rule'] = CustomArgument(
            name='rule',
            help_text=(
                "Who is allowed in after signing in: "
                "'any-authenticated-user' (the default) for anyone who "
                "signs in, or 'user-claims' for only users whose token "
                'claims match --rule-conditions.'
            ),
            choices=['any-authenticated-user', 'user-claims'],
            default='any-authenticated-user',
            required=False,
        )
        arg_table['rule-conditions'] = CustomArgument(
            name='rule-conditions',
            help_text=(
                'Conditions for --rule user-claims, as a JSON array of '
                'objects with key, operator, and value, for example '
                '``[{"key": "email", "operator": "ends-with", '
                '"value": "@example.com"}]``. The operator is equals, '
                'contains, begins-with, or ends-with. Up to 25 '
                'conditions. Required with --rule user-claims.'
            ),
            required=False,
        )
        arg_table['client-token'] = CustomArgument(
            name='client-token',
            help_text=(
                'A unique string that makes retries safe: running the '
                'command again with the same token does not repeat the '
                'change.'
            ),
            required=False,
        )
        arg_table['watch'] = CustomArgument(
            name='watch',
            help_text=(
                "Wait until each environment's access control is active "
                'or fails, instead of only checking briefly. In CI or '
                'when run by an agent, the wait stops after 60 seconds '
                'unless you pass --timeout; the command then exits '
                'non-zero and reports that the change is still in '
                'progress.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        arg_table['timeout'] = build_timeout_argument(default_label='10m')
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        return self._enable(parsed_args, parsed_globals)

    def _enable(self, parsed_args, parsed_globals):
        app_name = resolve_app_or_raise(parsed_args.app)
        # An omitted -e is preview; every use below reads parsed_args.env.
        parsed_args.env = target_envs(parsed_args)
        conditions = None
        if parsed_args.rule_conditions is not None:
            conditions = parse_rule_conditions(parsed_args.rule_conditions)

        # --scope / --rule always carry their CLI defaults ('all' /
        # 'any-authenticated-user'), so both are translated to the wire
        # enum on every invocation.
        scope_wire = map_scope(parsed_args.scope)
        rule_wire = map_rule(parsed_args.rule)

        # user-claims requires conditions; any other rule forbids them.
        # Enable has no prior state, so this is checked unconditionally
        # before any wire call.
        validate_rule_and_conditions(rule_wire, conditions)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # An app-level identity provider must exist before access
        # control can be enabled on any environment. This fails the whole
        # command attributably rather than per-env.
        try:
            idp = api.get_identity_provider_config(app_name)
        except AmplifyResourceNotFoundError as e:
            raise e.with_message(
                f"No identity provider is configured for app "
                f"'{app_name}'. Run 'aws amplifygen3 access-control edit "
                f"--type <oidc|team> ...' before enabling access control."
            )

        # Explain the change before applying it; the per-env check marks
        # below only confirm that something happened, not what. The
        # provider line reuses the pre-flight response, so it costs no
        # extra call. Suppressed for machine-readable output.
        if not wants_structured_output(parsed_globals):
            provider = describe_identity_provider(idp)
            render_access_control_change(
                app_name,
                parsed_args.env,
                action='Enabling',
                scope=parsed_args.scope,
                rule=parsed_args.rule,
                conditions=conditions,
                notes=tuple(n for n in (provider, ENABLE_ASYNC_NOTE) if n),
            )

        # One deadline for the whole command. --env repeats, so resolving a
        # fresh cap per environment would multiply it.
        watch = (
            watch_budget(
                explicit=explicit_timeout_seconds(parsed_args),
                default=DEFAULT_TIMEOUT_SECONDS,
            )
            if parsed_args.watch
            else None
        )

        def op(env):
            # Reject an already-enabled environment, directing the user to
            # `edit --env`. The service returns a record (200, not
            # 404) for DISABLED and failed environments too, so decide on
            # Status, not on the mere presence of a record. See
            # _LIVE_ACCESS_CONTROL_STATUSES.
            try:
                current = api.get_access_control(app_name, env)
            except AmplifyResourceNotFoundError:
                current = None  # never enabled — proceed.
            status = ((current or {}).get('Status') or '').upper()
            if status in _LIVE_ACCESS_CONTROL_STATUSES:
                raise AmplifyResourceConflictError(
                    f"Access control is already enabled on environment "
                    f"'{env}'. Use 'aws amplifygen3 access-control edit --env "
                    f"{env}' to modify its scope, rule, or conditions."
                )
            api.enable_access_control(
                app_name,
                env,
                scope=scope_wire,
                rule=rule_wire,
                rule_conditions=conditions,
                client_token=parsed_args.client_token,
            )
            # Enable is asynchronous: a 2xx is an accept, not proof
            # provisioning succeeded. Confirm the terminal state so a failed
            # rollout is a per-env failure, not a check mark.
            if parsed_args.watch:
                settled = watch(
                    lambda t: wait_for_access_control(
                        api,
                        app_name,
                        env,
                        timeout=t,
                    ),
                    label=f"Access control on '{env}'",
                )
                if settled is None:
                    # The CI/agent cap ended the wait. The env was accepted
                    # but not confirmed, so it is in progress, as when the
                    # bounded confirm below gives up -- never a success.
                    raise WaitTimeout(
                        f"Access control on '{env}' is still enabling. "
                        f"Check with 'aws amplifygen3 access-control get "
                        f"--env {env}'."
                    )
            else:
                confirm_access_control(api, app_name, env)

        if wants_structured_output(parsed_globals):
            # One document listing each environment's outcome in place of
            # the per-env result lines, with the same exit code.
            outcome = collect_multi_env(parsed_args.env, op)
            self._display_structured(
                {
                    'AppName': app_name,
                    'Environments': multi_env_results_payload(outcome.results),
                },
                parsed_globals,
            )
            return outcome.finish()
        # A per-env failure raises out of run_multi_env. An env whose confirm
        # or capped watch gave up is in progress, so the command returns
        # IN_PROGRESS_RC rather than claiming success.
        return run_multi_env(parsed_args.env, op)
