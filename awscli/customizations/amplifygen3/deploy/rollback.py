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
"""``aws amplifygen3 deployment rollback`` — revert the environment domain.

Repoints the environment's ENVIRONMENT-type (leader) alias off the
currently active deployment and onto the newest SUCCEEDED deployment
created before it, via ``UpdateAliasRouting`` — an instant,
rebuild-free rollback of the environment domain. Only older deployments
qualify: a newer one that is not being served (a cancelled canary, or a
build already rolled back from) is skipped, because switching to it
would roll forward.

``--id`` is an optional guard: when supplied, the rollback only proceeds
if the currently active deployment matches it (so you can assert "roll
back only if the bad build is still live"). A guard naming a deployment
that exists but is not live is a no-op that exits 0; one naming no
deployment of the environment fails with ``AmplifyResourceNotFoundError``
(RC 249), as ``deployment promote`` does. To roll forward/back to a
*specific* deployment, use ``aws amplifygen3 deployment promote --id <id>``.

With ``--output``, both outcomes lead with ``EnvironmentName`` and
``RolledBack``: a rollback adds ``FromDeploymentId``, ``ToDeploymentId``,
``ToDeploymentCreatedAt`` and the ``UpdateAliasRouting`` response
(``GradualRolloutState``) plus ``Url``; a no-op adds ``Reason`` and, when
one is live, ``ActiveDeploymentId``.

Note this affects the environment domain only; a deployment's own
deployment-scoped URL is not changed (the service exposes no
per-deployment serving-state toggle).
"""

import sys
from datetime import timezone

from awscli.customizations.amplifygen3.api import (
    AmplifyApiClient,
    check_deployment_environment,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.deploy._timestamps import (
    _coerce_to_datetime,
    format_timestamp,
)
from awscli.customizations.amplifygen3.deploy.control import (
    active_rollout,
    rollout_in_progress_error,
    update_routing_outside_a_rollout,
)
from awscli.customizations.amplifygen3.deploy.deployer import (
    note_traffic_propagation,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    UnexpectedResponseError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)

_SUCCEEDED = 'SUCCEEDED'


def _current_leader_deployment_id(alias):
    """Return the deployment id the ENVIRONMENT alias currently routes to.

    ``None`` when the alias has no routing entry (no active deployment on
    the domain).
    """
    routing = alias.get('RoutingConfig') or []
    if not routing:
        return None
    return routing[0].get('DeploymentId')


def _created_at(deployment):
    """The deployment's CreatedAt as a tz-aware datetime, or ``None``.

    A naive value is read as UTC, the wire's contract, so it compares
    with aware ones.
    """
    created = _coerce_to_datetime(deployment.get('CreatedAt'))
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return created


class DeploymentRollbackCommand(AmplifyBaseCommand):
    NAME = 'rollback'
    DESCRIPTION = (
        'Switch an environment back to its previous successful '
        'deployment. The environment URL moves from the active '
        'deployment to the newest successful deployment created before '
        'it. Newer deployments are skipped, such as a cancelled canary, '
        'so a rollback never moves forward. Nothing is rebuilt, and the '
        'change reaches all visitors in about 5 to 10 seconds. Each '
        "deployment's own URL is not affected.\n"
        '\n'
        'Pass --id to roll back only if that deployment is still the '
        'active one, which is useful in scripts. If the environment has '
        'no active deployment, or --id names a deployment that is not '
        'the active one, the command makes no change and exits 0. If '
        '--id names no deployment of the environment, the command fails '
        'with a not-found error. If no successful deployment is older '
        'than the active one, it fails. '
        'To switch to a specific deployment instead, use '
        '``aws amplifygen3 deployment promote``.\n'
        '\n'
        'While a gradual rollout is in progress the command fails (exit '
        '251): run ``aws amplifygen3 deployment abort`` instead, which stops '
        'the rollout and sends all traffic back to the previous deployment.'
    )
    ARG_TABLE = [
        {
            'name': 'env',
            'cli_type_name': 'string',
            'default': 'preview',
            'required': False,
            'help_text': (
                'Environment to roll back. Defaults to preview. Shorthand: -e.'
            ),
        },
        {
            'name': 'id',
            'cli_type_name': 'string',
            'default': None,
            'required': False,
            'help_text': (
                'Roll back only if this deployment is the environment\'s '
                'active deployment; otherwise the command makes no '
                'change. The ID must name a deployment of the environment, '
                'or the command fails with a not-found error. Find IDs with '
                '``aws amplifygen3 deployment list``.'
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
        app_name = resolve_app_name(
            parsed_args.app,
            parsed_args.config,
        )
        environment = parsed_args.env
        guard_id = parsed_args.id
        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # A guard naming a deployment that is not live is a deliberate no-op,
        # but one naming no deployment at all is an input error (a typo, or
        # an id from another environment), so it must not look the same.
        if guard_id is not None:
            self._ensure_deployment_exists(
                api,
                app_name,
                environment,
                guard_id,
            )

        # Resolve the leader alias by TYPE (Type == 'ENVIRONMENT') rather
        # than by name, so custom environments (alias named ``env-<name>``)
        # resolve correctly.
        try:
            alias = api.get_environment_alias(app_name, environment)
        except AmplifyResourceNotFoundError:
            return self._render_noop(
                environment,
                parsed_globals,
                'the environment has no active deployment',
            )
        if alias is None:
            # Environment exists but has no leader alias yet (no deploy
            # has been promoted).
            return self._render_noop(
                environment,
                parsed_globals,
                'the environment has no active deployment',
            )

        current_leader = _current_leader_deployment_id(alias)
        if current_leader is None:
            return self._render_noop(
                environment,
                parsed_globals,
                'the environment has no active deployment',
            )

        # Optional guard: only roll back if the currently active
        # deployment is the one the caller named.
        if guard_id is not None and guard_id != current_leader:
            return self._render_noop(
                environment,
                parsed_globals,
                f"the active deployment is '{current_leader}', not "
                f"'{guard_id}'",
                active_deployment_id=current_leader,
            )

        # During a rollout the service refuses the switch, and `deployment
        # abort` is the rollback: say so before looking for an older build.
        state = active_rollout(
            api, app_name, environment, alias.get('AliasName')
        )
        if state is not None:
            raise rollout_in_progress_error(
                environment, 'roll back', state=state
            )
        fallback = self._resolve_fallback_deployment(
            api,
            app_name,
            environment,
            current_leader,
        )
        fallback_id = fallback['DeploymentId']

        # The leader alias resolved above always carries its own name;
        # use it for the routing write so we never rebuild the name from
        # the (convention-dependent) environment string.
        resolved_alias_name = alias.get('AliasName')
        if not resolved_alias_name:
            return self._render_noop(
                environment,
                parsed_globals,
                'the environment has no active deployment',
                active_deployment_id=current_leader,
            )
        response = update_routing_outside_a_rollout(
            api,
            app_name,
            environment,
            resolved_alias_name,
            fallback_id,
            'roll back',
            checked=True,
        )
        return self._render_rolled_back(
            environment,
            current_leader,
            fallback_id,
            response,
            parsed_globals,
            alias_url=alias.get('Url'),
            fallback_created_at=fallback.get('CreatedAt'),
        )

    def _resolve_fallback_deployment(
        self,
        api,
        app_name,
        environment,
        current_leader,
    ):
        """Return the newest SUCCEEDED deployment created before the leader.

        Newer succeeded deployments are not candidates. The service keeps
        no alias history, so after a cancelled canary or a rollback the
        newest other succeeded build is newer than the leader, and
        switching to it would roll forward. A deployment without a usable
        CreatedAt cannot be shown to be older, so it is skipped too.

        Raises :class:`AmplifyResourceNotFoundError` when no succeeded
        deployment is older than the leader, and :class:`AmplifyError` when
        the leader's own CreatedAt is missing or unparseable, so nothing
        can be compared with it.
        """
        deployments = api.list_deployments(
            app_name,
            environment=environment,
        )
        others = [
            d
            for d in deployments
            if d.get('Status') == _SUCCEEDED
            and d.get('DeploymentId') != current_leader
        ]
        if not others:
            raise AmplifyResourceNotFoundError(
                f"Cannot roll back environment '{environment}': "
                f"'{current_leader}' is the only succeeded deployment, so "
                f"there is nothing to roll back to. Deploy or promote "
                f"another deployment first."
            )
        leader = next(
            (
                d
                for d in deployments
                if d.get('DeploymentId') == current_leader
            ),
            None,
        )
        if leader is None:
            leader = api.get_deployment(app_name, environment, current_leader)
        leader_created = _created_at(leader)
        if leader_created is None:
            # Not "nothing is older": without the leader's own time no
            # deployment can be compared at all.
            raise UnexpectedResponseError(
                f"Cannot roll back environment '{environment}'; nothing "
                f"was changed. The service did not return a usable "
                f"creation time for '{current_leader}', the active "
                f"deployment, so rollback cannot tell which deployments "
                f"are older.",
                hint=(
                    "Check it with 'aws amplifygen3 deployment get --id "
                    f"{current_leader} --env {environment}'. To choose the "
                    "deployment to switch to yourself, run 'aws amplifygen3 "
                    f"deployment promote --id <id> --env {environment}'."
                ),
            )
        older = []
        for d in others:
            created = _created_at(d)
            if created is not None and created < leader_created:
                older.append(d)
        if not older:
            raise AmplifyResourceNotFoundError(
                f"Cannot roll back environment '{environment}': no "
                f"succeeded deployment is older than '{current_leader}', "
                f"the active deployment.",
                hint=(
                    "To switch to a newer deployment, run 'aws amplifygen3 "
                    f"deployment promote --id <id> --env {environment}'. "
                    "Find IDs with 'aws amplifygen3 deployment list "
                    f"--env {environment}'."
                ),
            )
        return max(older, key=_created_at)

    def _ensure_deployment_exists(
        self,
        api,
        app_name,
        environment,
        deployment_id,
    ):
        """Raise ``AmplifyResourceNotFoundError`` (RC 249) when
        ``deployment_id`` names no deployment of ``environment``: the app
        has no such id, or it belongs to another environment.

        Any other failure (a malformed id the service rejects, throttling)
        propagates with the service's own error and exit code.
        """
        try:
            deployment = api.get_deployment(
                app_name,
                environment,
                deployment_id,
            )
        except AmplifyResourceNotFoundError:
            raise AmplifyResourceNotFoundError(
                f"Deployment '{deployment_id}' was not found in environment "
                f"'{environment}' of app '{app_name}'.",
                hint=(
                    "Find IDs with 'aws amplifygen3 deployment list "
                    f"--env {environment}'."
                ),
            ) from None
        # The service answers for another environment's id too, so check
        # the environment it names.
        check_deployment_environment(
            deployment,
            app_name,
            environment,
            deployment_id,
        )

    def _render_noop(
        self,
        environment,
        parsed_globals,
        reason,
        active_deployment_id=None,
    ):
        if wants_structured_output(parsed_globals):
            payload = {
                'EnvironmentName': environment,
                'RolledBack': False,
                'Reason': reason,
            }
            if active_deployment_id:
                payload['ActiveDeploymentId'] = active_deployment_id
            self._display_structured(payload, parsed_globals)
        else:
            sys.stdout.write(
                f"No rollback performed for environment '{environment}': "
                f"{reason}.\n"
            )
        return 0

    def _render_rolled_back(
        self,
        environment,
        previous_id,
        fallback_id,
        response,
        parsed_globals,
        alias_url=None,
        fallback_created_at=None,
    ):
        # UpdateAliasRouting now returns only GradualRolloutState, so the
        # URL is passed in from the leader alias the caller already
        # resolved. An alias URL is stable across a routing change. Both
        # output modes report it: dropping it from the JSON payload would
        # silently break scripts that pick ``Url`` out of the response.
        if wants_structured_output(parsed_globals):
            response.pop('ResponseMetadata', None)
            if alias_url:
                response.setdefault('Url', alias_url)
            # The same keys as the no-op payload lead, so a script can branch
            # on RolledBack, and the deployments it moved between follow.
            payload = {
                'EnvironmentName': environment,
                'RolledBack': True,
                'FromDeploymentId': previous_id,
                'ToDeploymentId': fallback_id,
                'ToDeploymentCreatedAt': fallback_created_at,
            }
            for key, value in response.items():
                payload.setdefault(key, value)
            self._display_structured(payload, parsed_globals)
        else:
            sys.stdout.write(
                f"{CHECK_MARK} Rolled back environment '{environment}' "
                f"from deployment '{previous_id}' to deployment "
                f"'{fallback_id}' (created "
                f"{format_timestamp(fallback_created_at)}), the newest "
                f"succeeded deployment older than '{previous_id}'. It is "
                f"now the active deployment.\n"
            )
            if alias_url:
                sys.stdout.write(f'  Visit:  {alias_url}\n')
        note_traffic_propagation()
        return 0
