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
"""``aws amplifygen3 access-control disable`` — disable access control on
one or more environments.

Disabling soft-deletes the environment's access-control config, making
its deployments publicly reachable again. The app-level identity
provider is left untouched. The command executes immediately (no
confirmation prompt) and is idempotent: disabling an environment that is
not enabled succeeds silently. An app or an environment that does not
exist is an error, not that: the service answers both the same way (not
found), so the app's environments are read first, before anything is said.

``-e``/``--env`` is repeatable: the same operation
is applied to each environment, per-environment results are reported
individually, and the command exits non-zero if any environment fails.
"""

from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.access_control.utils import (
    DISABLE_NOTES,
    build_env_argument,
    render_access_control_change,
    resolve_app_or_raise,
    run_multi_env,
)
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.ci_wait import (
    build_timeout_argument,
    explicit_timeout_seconds,
    watch_budget,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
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
    wait_for_access_control_disabled,
)


class DisableCommand(AmplifyBaseCommand):
    NAME = 'disable'
    DESCRIPTION = (
        'Turn off access control for one or more environments, so their '
        'deployments are public again and no sign-in is needed. The '
        "app's identity provider stays set up, so you can turn access "
        'control back on later with '
        '``aws amplifygen3 access-control enable``.\n'
        '\n'
        'The command runs right away, without a confirmation prompt. An '
        'environment that already has access control off is not an '
        'error. Turning access control off takes a moment; pass --watch '
        'to wait until each environment is off, or check later with '
        '``aws amplifygen3 access-control list``. Repeat -e for several '
        'environments.'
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
                'Environment to turn access control off for. Repeat the '
                'flag for several environments, for example -e preview '
                '-e production. Shorthand: -e.'
            ),
            required=True,
        )
        arg_table['watch'] = CustomArgument(
            name='watch',
            help_text=(
                "Wait until each environment's access control is turned "
                'off (or the removal fails), instead of returning right '
                'away. In CI or when run by an agent, the wait stops '
                'after 60 seconds unless you pass --timeout; the command '
                'then exits non-zero and reports that the change is still '
                'in progress.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        arg_table['timeout'] = build_timeout_argument(default_label='10m')
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        return self._disable(parsed_args, parsed_globals)

    @staticmethod
    def _existing_environments(api, app_name):
        """The names of the app's environments, or None when they cannot be read.

        A missing app raises ``AmplifyResourceNotFoundError`` here, with the
        service's own ``App with name '...' not found``. Any other failure
        (no permission to list environments, say) says nothing about the
        app, so it is ignored and ``DisableAccessControl`` decides.
        """
        try:
            environments = api.list_environments(app_name)
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError:
            return None
        return {e.get('EnvironmentName') for e in environments}

    def _disable(self, parsed_args, parsed_globals):
        app_name = resolve_app_or_raise(parsed_args.app)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # DisableAccessControl answers "not found" for a missing app, a
        # missing environment and an environment with no access control
        # alike, and the last is a success below. So the app and its
        # environments are read first: a missing app fails the whole command,
        # as ``list`` does, before the summary below claims anything is being
        # disabled.
        existing = self._existing_environments(api, app_name)

        # Removing a gate is the consequential direction, so say what it
        # exposes before doing it. No scope/rule rows: disable takes no
        # such flags, it removes the whole config. Suppressed for
        # machine-readable output.
        if not wants_structured_output(parsed_globals):
            render_access_control_change(
                app_name,
                parsed_args.env,
                action='Disabling',
                notes=DISABLE_NOTES,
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
            if existing is not None and env not in existing:
                # The service's own words for a missing environment, as
                # ``env get`` says them. Only this environment fails.
                raise AmplifyResourceNotFoundError(
                    f"Environment with name '{env}' not found in app "
                    f"'{app_name}'"
                )
            try:
                api.disable_access_control(app_name, env)
            except AmplifyResourceNotFoundError:
                # Idempotent: already disabled / never enabled is a
                # silent success, and there is nothing to wait for. Never
                # touches the app-level IdP. The app and the environment
                # exist by now, so this is "not enabled".
                return
            # DisableAccessControl is asynchronous: a 2xx is an accept, not
            # proof the gate is gone. Under --watch, confirm the terminal
            # state so a failed removal is a per-env failure, not a check
            # mark.
            if parsed_args.watch:
                settled = watch(
                    lambda t: wait_for_access_control_disabled(
                        api,
                        app_name,
                        env,
                        timeout=t,
                    ),
                    label=f"Access control on '{env}'",
                )
                if settled is None:
                    # The CI/agent cap ended the wait. The env was accepted
                    # but not confirmed, so it is in progress -- never a
                    # success.
                    raise WaitTimeout(
                        f"Access control on '{env}' is still disabling. "
                        f"Check with 'aws amplifygen3 access-control get "
                        f"--env {env}'."
                    )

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
        # A per-env failure raises out of run_multi_env. An env whose capped
        # watch gave up is in progress, so the command returns
        # IN_PROGRESS_RC rather than claiming success.
        return run_multi_env(parsed_args.env, op)
