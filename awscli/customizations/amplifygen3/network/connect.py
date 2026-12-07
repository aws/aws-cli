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
"""``aws amplifygen3 network connect`` -- attach a connector to an environment.

Unlike the other ``network`` leaves, ``connect`` is environment scoped:
it does not touch connector state, it updates the environment via
``UpdateEnvironment``. The connector itself is account- and
region-scoped and is left unchanged.

The CLI defaults to a single attachment per environment even though the
API carries two independent fields: with no ``--stage``, ``connect``
sets both ``BuildNetworkConnectorArn`` and ``ComputeNetworkConnectorArn``
to the same connector, so the app has VPC egress during the build phase
(e.g. a DB migration) and at request time. ``--stage`` narrows that
default to the named stage(s): only a requested stage's field is
written, and an unrequested stage's field is omitted from the request
body -- never sent as ``''``, which on ``OptionalNetworkConnectorArn``
means remove and would silently detach a stage the caller never named.
Writing a stage's field replaces whatever that stage carried before, so
replacement is per stage, not per environment.

Users pass a connector name (``--name``), but the shipped botocore
service model expects a connector ARN on the environment fields; the
name -> ARN resolution happens at the command layer via
``GetNetworkConnector``, which doubles as the "connector missing /
unusable" pre-check and as the source of the routing summary printed on
success.

The attachment is stored server-side on the environment: no
``amplify.jsonc`` write, and the change applies on the next deploy --
in-flight rollouts keep the configuration they were created with.

Options:

  * ``-n`` / ``--name``    -- connector to attach (required); applies to
    every requested stage.
  * ``-e`` / ``--env``     -- environment to attach it to (required).
  * ``--stage``            -- deployment stage to attach, ``build`` or
    ``runtime`` (optional, repeatable; defaults to both stages).
  * ``-a`` / ``--app``     -- app name override.
  * ``-c`` / ``--config``  -- path to ``amplify.jsonc`` for app
    resolution.

``--app`` / ``--config`` mirror the other env-scoped amplifygen3 commands
(``amplifygen3 integration connect``, the ``amplifygen3 env`` leaves): the
app is resolved ``amplify.jsonc`` -> ``package.json`` -> cwd
basename, with ``--app`` overriding the resolved name and ``--config``
pointing the resolution at a non-default config path.

Neither ``--name`` nor ``--env`` is marked ``required`` at the argparse
layer: that enforcement would abort before ``_execute`` could prompt for
the missing value. Instead a missing value is resolved in ``_execute`` --
prompted for when interactive or failed fast with a specific stderr
message when headless -- matching every other ``network`` leaf.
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
    UnexpectedResponseError,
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
    render_connector_detail,
    stage_wire_params,
    strip_transport_metadata,
    validate_connector_name,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)


__all__ = [
    'NetworkConnectCommand',
]


# ``--output json`` key each stage's connector ARN is reported under. Keyed
# by :class:`Stage` member rather than by token so the mapping cannot drift
# from the enum, and camelCase to match the payload's other keys. Only the
# requested stages' keys are emitted: a key for a stage the command never
# wrote would report a value it does not know to still be current.
_STAGE_ARN_JSON_KEYS = {
    Stage.BUILD: 'buildNetworkConnectorArn',
    Stage.RUNTIME: 'computeNetworkConnectorArn',
}


class NetworkConnectCommand(AmplifyBaseCommand):
    NAME = 'connect'
    DESCRIPTION = (
        'Attach a network connector to an app environment, so the app '
        'can reach private resources in the connector\'s VPC. An '
        'environment has at most one connector per deployment stage: '
        'build (while your app is built) and runtime (while it serves '
        'requests). Omit --stage to attach both the build and the runtime '
        'stage, which is the default; attaching replaces the connector '
        'already attached to each requested stage and leaves the stages '
        'it did not request unchanged.\n'
        '\n'
        'The attachment is saved on the environment, not in '
        'amplify.jsonc, and takes effect on the next deploy; deployments '
        'already running are unaffected. To go back to the public '
        'internet, run ``aws amplifygen3 network disconnect``.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()

        # -n / --name: connector to attach (required). Not marked
        # required at the argparse layer so a missing value can be
        # prompted for / headless-rejected in _execute, matching the
        # other network leaves.
        arg_table['name'] = _ShortAliasArgument(
            name='name',
            short_name='-n',
            required=False,
            help_text=(
                'Name of the connector to attach. It must already exist '
                '(see ``aws amplifygen3 network create``). If omitted, the '
                'command prompts for it; in CI you must pass it. '
                'Shorthand: -n.'
            ),
        )

        # -e / --env: target environment (required). Same prompt /
        # headless treatment as --name.
        arg_table['env'] = _ShortAliasArgument(
            name='env',
            short_name='-e',
            required=False,
            help_text=(
                'Environment to attach the connector to, such as preview '
                'or production. The connector replaces any connector '
                'already attached to each requested stage, starting with '
                'the next deploy. If omitted, the command prompts for it; '
                'in CI you must pass it. Shorthand: -e.'
            ),
        )
        # --name and --env are not required at the argparse layer so
        # _execute can prompt; flagged for the docs so the help shows
        # [required].
        arg_table['name']._DOCUMENT_AS_REQUIRED = True
        arg_table['env']._DOCUMENT_AS_REQUIRED = True

        # --stage: repeatable deployment stage selector. Same repeatable
        # shape as create/edit's --subnet / --security-group: each
        # occurrence appends to a list, which _execute resolves through
        # the shared parse_stages helper. Deliberately no argparse
        # choices=: validation stays client-side so an invalid token
        # reports ALL rejected values in supply order and trims
        # surrounding whitespace.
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
                'Stage to attach the connector to: build (while your app '
                'is built, for example to run a database migration) or '
                'runtime (while it serves requests). Repeatable: pass '
                '--stage once per stage. Omit --stage to attach both '
                'stages. The order the stages are supplied in does not '
                'matter. The connector named by --name is attached to '
                'every requested stage; a stage that is not requested '
                'keeps whatever it is attached to now.'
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
        """Attach the connector to the environment.

        Flow:

          1. Validate AWS credentials up front so a missing / expired
             credential fails with ``AuthError`` before any other work.
          2. Resolve the requested stage set from the repeatable
             ``--stage`` flag (absent means both stages). This runs
             first, before the prompts and before any API call, so a
             rejected token costs zero round-trips and nothing is
             attached.
          3. Resolve ``--name`` and ``--env`` -- prompt when interactive
             or fail fast with a specific stderr message when headless --
             then shape-validate the connector name, matching the other
             ``network`` leaves.
          4. Resolve the app through the shared env-scoped helper
             (``amplify.jsonc`` -> ``package.json`` -> cwd basename, with
             ``--app`` / ``--config`` overrides) so ``network connect``
             defaults exactly like the ``amplifygen3 env`` / ``amplifygen3
             logs`` leaves.
          5. Call ``GetNetworkConnector`` to resolve the connector name to
             its ``NetworkConnectorArn``: the shipped service model
             identifies the environment's connector by ARN. This one
             call triples as the name -> ARN resolution, the "connector
             missing / unusable" pre-check, and the source of the routing
             summary printed on success. Exactly one such call, ordered
             before the write, with no post-update fetch.
          6. Call ``UpdateEnvironment`` once, passing that ARN as the
             connector param of each requested stage -- ``build`` maps to
             the ``BuildNetworkConnectorArn`` wire field and ``runtime``
             to ``ComputeNetworkConnectorArn``. An unrequested stage's
             param is left at the client's ``UNSET`` default so its wire
             field is omitted from the request body entirely; sending
             ``''`` there would mean remove and would silently detach a
             stage the caller never named. Writing a requested stage's
             field replaces whatever that stage carried before.
          7. Print the resolved routing summary plus the next-deploy note
             and return RC 0.

        No ``amplify.jsonc`` write: the attachment is environment state
        held server-side.

        Error surfacing: the API client maps every modeled service error to
        an ``AmplifyError`` (404 to the ``AmplifyResourceNotFoundError``
        subclass) and the ``AmplifyBaseCommand`` envelope prints the
        reason to stderr and returns its own RC. Each of the two calls is
        wrapped only to add which resource failed, because the raw service
        reason is ambiguous on its own: a ``ResourceNotFoundException``
        from the ``GetNetworkConnector`` call means the connector is
        missing, while one from ``UpdateEnvironment`` -- reached only
        after the connector resolved -- means the app or environment
        is missing. Non-404 failures of either call (``BadRequestException``
        for an unusable connector, quota / auth / throttling) keep the service
        reason and gain the same locating context. Both paths re-raise,
        so nothing is attached and ``amplify.jsonc`` is still untouched.
        """
        # (1) Credentials / region.
        validate_aws_credentials(self._session, parsed_globals)

        # (2) Requested stages first: absent --stage means both stages,
        # and a rejected token raises here -- before the prompts and
        # before any API call -- so nothing is attached.
        stages = parse_stages(parsed_args.stage)

        # (3) Resolve the required options, prompting or failing fast,
        # then shape-validate the connector name.
        name = parsed_args.name or prompt_for_required_option(
            '--name',
            'the connector name',
            example='my-connector',
        )
        name = validate_connector_name(name)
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

        # (5) Resolve name -> ARN; doubles as the connector pre-check and
        # the routing-summary source. Called exactly once, before the
        # write, and reused by _render_attached so there is no
        # post-update fetch. A failure here is always about the
        # connector: nothing has been attached yet.
        try:
            connector = api.get_network_connector(name) or {}
        except AmplifyResourceNotFoundError as e:
            raise e.with_message(
                f'{e} Nothing was attached to environment '
                f"'{env_name}'. Run 'aws amplifygen3 network list' to see the "
                f'connectors in this account and region, or '
                f"'aws amplifygen3 network create' to add one."
            )
        except AmplifyError as e:
            raise e.with_message(
                f"Network connector '{name}' cannot be attached to "
                f"environment '{env_name}'; nothing was changed. "
                f'Reason: {e}'
            )

        # No ARN in the resolved response: there is nothing valid to send,
        # so fail without calling UpdateEnvironment. An empty value would
        # be read as "remove" by the request builder.
        connector_arn = connector.get('NetworkConnectorArn')
        if not connector_arn:
            raise UnexpectedResponseError(
                f"Network connector '{name}' cannot be attached to "
                f"environment '{env_name}'; nothing was changed. The "
                f'service did not return a connector ARN for it.',
                hint=(
                    "Run 'aws amplifygen3 network get --name "
                    f"{name}' to check the connector, then retry."
                ),
            )

        # (6) UpdateEnvironment with the resolved ARN on each requested
        # stage's connector field. stage_wire_params yields only the
        # requested stages, so an unrequested stage's param stays at the
        # client's UNSET default and its wire field is omitted from the
        # request body -- never '', which means remove. The connector
        # already resolved, so a 404 here is the app or environment;
        # other service rejections (e.g. BadRequestException for a connector
        # the service will not accept) keep their reason.
        try:
            api.update_environment(
                app_name,
                env_name,
                **stage_wire_params(stages, connector_arn),
            )
        except AmplifyResourceNotFoundError as e:
            raise e.with_message(
                f"Environment '{env_name}' was not found in app "
                f"'{app_name}'; nothing was attached. Check the "
                f'environment name and the resolved app '
                f'(--app / --config). Reason: {e}'
            )
        except AmplifyError as e:
            raise e.with_message(
                f"Could not attach network connector '{name}' to "
                f"environment '{env_name}' in app '{app_name}'; run "
                f"'aws amplifygen3 network get --name {name}' to check the "
                f'connector status. Reason: {e}'
            )

        # (7) Routing summary + next-deploy note, reusing the connector
        # resolved in step 5 rather than re-fetching it. The resolved
        # stage set travels with it so the report can name the stages
        # that were actually written.
        self._render_attached(
            connector,
            name=name,
            env_name=env_name,
            app_name=app_name,
            connector_arn=connector_arn,
            stages=stages,
            parsed_globals=parsed_globals,
        )
        return 0

    def _render_attached(
        self,
        connector,
        *,
        name,
        env_name,
        app_name,
        connector_arn,
        stages,
        parsed_globals,
        stream=None,
    ):
        """Report the attachment and the connector's routing summary.

        Text form prints a success line, then the stages that were
        attached, then the connector's resolved configuration (subnets,
        security groups) via the shared ``network get`` renderer
        so ``connect`` and ``get`` present an identical view, then the
        next-deploy note.

        ``stages`` is the resolved requested stage set the write covered.
        It is re-ordered here rather than trusted, so every stage the
        command wrote is named on a single line in the fixed
        ``build``-before-``runtime`` order whatever order the flags were
        supplied in; the default (no ``--stage``) invocation names both.

        ``--output json`` emits the attachment -- app, environment,
        the requested ``stages`` tokens, and the ARN written to each
        requested stage's connector field -- alongside the connector
        payload with botocore transport metadata stripped, consistent with
        the other ``network`` leaves. A stage that was not requested
        contributes no ``...Arn`` key, because the command neither wrote
        nor read that stage and emitting one would report a value it
        cannot vouch for. It carries the next-deploy semantics as an
        ``appliesOn`` field so scripted callers get that too.
        """
        stream = stream if stream is not None else sys.stdout
        attached_stages = order_stages(stages)

        if wants_structured_output(parsed_globals):
            payload = {
                'app': app_name,
                'env': env_name,
                'stages': [str(stage) for stage in attached_stages],
            }
            payload.update(
                (_STAGE_ARN_JSON_KEYS[stage], connector_arn)
                for stage in attached_stages
            )
            payload['appliesOn'] = 'next-deploy'
            payload['connector'] = strip_transport_metadata(connector)
            self._display_structured(payload, parsed_globals, stream=stream)
            return

        stream.write(
            f"{CHECK_MARK} Attached network connector '{name}' to "
            f"environment '{env_name}' in app '{app_name}'\n"
        )
        stage_list = ', '.join(str(stage) for stage in attached_stages)
        # The connector is a section of its own, a blank line below the
        # result it was attached by.
        stream.write(f'  Stages: {stage_list}\n\n')
        render_connector_detail(connector, stream=stream)
        stream.write(
            "\n"
            f"  Note: applies on the next deploy of '{env_name}'; "
            f'deployments already running are unaffected.\n'
        )
