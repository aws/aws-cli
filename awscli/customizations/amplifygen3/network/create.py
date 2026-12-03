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
"""``aws amplifygen3 network create`` -- create an egress network connector.

Creates an account- and region-scoped egress connector via the
``CreateNetworkConnector`` API operation. Provisioning is asynchronous:
the connector starts in ``CREATING`` and the caller may pass ``--watch``
to poll until it reaches ``ACTIVE`` / ``CREATE_FAILED``.

``_execute`` orchestrates prompting/headless resolution of missing
required options, shape validation, the best-effort operator-role
pre-checks (account match, then existence and trust policy), the
``CreateNetworkConnector`` call, and -- under ``--watch`` -- the
terminal poll. Service-error surfacing is handled by the
``AmplifyApiClient`` (which maps every modeled service error to an
``AmplifyError``) together with the ``AmplifyBaseCommand`` envelope
(which writes the reason to stderr and returns the error's own exit
code).

The four value-bearing options (``--name``, ``--subnet``,
``--security-group``, ``--operator-role-arn``) are logically required
but not marked ``required`` at the argparse layer: leaving that
enforcement to argparse would abort before ``_execute`` could prompt.
Instead, a missing value is resolved in ``_execute`` -- prompted for
when interactive or failed fast with a specific stderr message when
headless.

Options:

  * ``-n`` / ``--name``    -- connector name (required, unique per
    account+region, **immutable**).
  * ``--subnet``           -- subnet id (required, repeatable; each
    occurrence appends to the ``SubnetIds`` list). The subnets identify
    the connector's VPC; there is no ``--vpc`` flag and ``VpcId`` is not
    sent, matching how other AWS services take VPC configuration.
  * ``--security-group``   -- security group id (required, repeatable;
    each occurrence appends to the ``SecurityGroupIds`` list).
  * ``--operator-role-arn`` -- IAM role Amplify assumes to provision
    ENIs in the customer subnets (required).
  * ``--watch``            -- boolean flag; poll to a terminal status
    instead of returning immediately after ``CREATING``.
  * ``--tag``              -- ``KEY=VALUE`` (optional, repeatable; the
    pairs are sent as ``Tags``).
"""

import sys
import time
from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3._progress import format_elapsed
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.ci_wait import (
    bounded_watch,
    build_timeout_argument,
    explicit_timeout_seconds,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    IN_PROGRESS_MARK,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.network.utils import (
    CONNECTOR_SERVICE_PRINCIPAL,
    precheck_operator_role_for_caller,
    prompt_for_required_option,
    render_connector_detail,
    render_connector_json,
    strip_transport_metadata,
    validate_create_inputs,
    wait_for_network_connector_create,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.resource_tags import (
    build_tag_argument,
    parse_tag_args,
)
from awscli.customizations.amplifygen3.exit_codes import IN_PROGRESS_RC
from awscli.customizations.amplifygen3.waiter import DEFAULT_TIMEOUT_SECONDS


__all__ = [
    'NetworkCreateCommand',
]


class NetworkCreateCommand(AmplifyBaseCommand):
    NAME = 'create'
    DESCRIPTION = (
        'Create a network connector for one of your VPCs. You give the '
        'subnets and security groups to use, all in the same VPC, and an '
        'IAM role that Amplify assumes to set up network interfaces in '
        'those subnets. Any of these you leave out are prompted for; in '
        'CI (CI=true) the command fails instead.\n'
        '\n'
        'Creation takes a while: the connector starts in CREATING. Pass '
        '--watch to wait until it is ACTIVE or CREATE_FAILED. The '
        'connector name and VPC are immutable -- delete the connector and '
        'recreate it to change either. Attach the connector to an '
        'environment with ``aws amplifygen3 network connect``; it applies '
        'on the next deploy of that environment, and deployments already '
        'running are unaffected.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()

        # -n / --name: connector name (required, immutable). Not marked
        # required at the argparse layer so a missing value can be
        # prompted for / headless-rejected in _execute.
        arg_table['name'] = _ShortAliasArgument(
            name='name',
            short_name='-n',
            required=False,
            help_text=(
                'Name of the new connector, unique in your account and '
                'Region. 1 to 64 letters, digits, hyphens, and '
                'underscores, starting and ending with a letter or '
                'digit. Cannot be changed later. Shorthand: -n.'
            ),
        )

        # --subnet: repeatable subnet id, aggregated into SubnetIds.
        #
        # ``action='append'`` makes argparse produce a ``list``. A
        # ``CustomArgument`` without ``nargs`` builds a scalar-string
        # ``argument_model``, and ``BasicCommand.__call__`` would then
        # validate the list against that scalar shape and fail with a
        # botocore ``ParamValidationError`` before ``_run_main`` ever
        # runs. Clearing ``argument_model`` skips that step (the same
        # thing the framework does for ``nargs`` args), so the list
        # passes through to ``parsed_args`` untouched and is validated by
        # ``validate_create_inputs`` instead. Same for --security-group
        # below.
        subnet_arg = CustomArgument(
            name='subnet',
            action='append',
            required=False,
            help_text=(
                'ID of a subnet in the VPC to send traffic through, for '
                'example subnet-0abc1234. Repeat the flag for more '
                'subnets (up to 16), all in the same VPC.'
            ),
        )
        subnet_arg.argument_model = None
        arg_table['subnet'] = subnet_arg

        # --security-group: repeatable sg id, aggregated into
        # SecurityGroupIds. ``argument_model`` cleared for the same reason
        # as --subnet above.
        security_group_arg = CustomArgument(
            name='security-group',
            action='append',
            required=False,
            help_text=(
                'ID of a security group in the same VPC as the subnets, '
                'for example sg-0abc1234. Repeat the flag for more groups '
                '(up to 5).'
            ),
        )
        security_group_arg.argument_model = None
        arg_table['security-group'] = security_group_arg

        # --operator-role-arn: IAM role Amplify assumes to provision ENIs.
        arg_table['operator-role-arn'] = CustomArgument(
            name='operator-role-arn',
            required=False,
            help_text=(
                'ARN of an IAM role in your account that Amplify assumes '
                'to create network interfaces in the subnets, for '
                'example arn:aws:iam::123456789012:role/MyOperatorRole. '
                'The role\'s trust policy must let '
                + CONNECTOR_SERVICE_PRINCIPAL
                + ' call sts:AssumeRole.'
            ),
        )

        # --watch: poll to a terminal status instead of returning after
        # CREATING.
        arg_table['watch'] = CustomArgument(
            name='watch',
            action='store_true',
            default=False,
            required=False,
            help_text=(
                'Wait until the connector is ACTIVE or CREATE_FAILED, '
                'instead of returning while it is still CREATING. In CI '
                'or when run by an agent, the wait stops after 60 '
                'seconds unless you pass --timeout; the command then '
                'reports that the connector is still being created.'
            ),
        )
        arg_table['timeout'] = build_timeout_argument(default_label='10m')
        arg_table['tag'] = build_tag_argument('network connector')

        # These four are needed for every create but are not marked
        # required at the argparse layer, so _execute can prompt for a
        # missing one. Flag them for the docs so the help shows
        # [required] like other commands' required options.
        for required_name in (
            'name',
            'subnet',
            'security-group',
            'operator-role-arn',
        ):
            arg_table[required_name]._DOCUMENT_AS_REQUIRED = True

        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        """Create an egress connector and optionally watch it settle.

        Flow:

          1. Validate AWS credentials up front so a missing / expired
             credential fails with ``AuthError`` before any other work.
          2. Client-side shape-validate every input; a malformed value
             raises ``ValidationError`` with a specific message and no
             request is sent.
          3. Operator-role pre-checks: the ARN's account against the
             caller's own, then the role's existence and trust policy.
             Best-effort only -- the service enforces both regardless.
          4. Call ``CreateNetworkConnector``. The connector begins in
             ``CREATING``.
          5. Without ``--watch``: print the connector name, ARN, and status
             ``creating``; exit RC 0 without polling.
          6. With ``--watch``: poll ``GetNetworkConnector`` to a terminal
             status -- render the resolved configuration on ``ACTIVE``
             (RC 0), or let the poller raise ``AmplifyError`` on
             ``CREATE_FAILED``. A Ctrl+C during polling propagates so the
             base command envelope returns the standard interrupt RC
             without cancelling provisioning.

        Service-error surfacing is delegated to the API client (which maps
        every modeled service error to an ``AmplifyError``) and the base
        command envelope (which prints the reason to stderr and returns
        the error's own exit code); this method therefore does not wrap
        the create call in a dedicated ``try``/``except``.
        """
        # (1) Credentials / region.
        validate_aws_credentials(self._session, parsed_globals)

        # --tag is never prompted for, so check it before any prompt: a
        # bad tag must not fail after the user has answered one.
        tags = parse_tag_args(getattr(parsed_args, 'tag', None))

        # (2) Resolve any missing required option: prompt when
        # interactive or fail fast with a specific stderr message when
        # headless / CI. Done before shape validation so a prompted
        # value is validated exactly like a flag-supplied one.
        resolved = self._resolve_required_options(parsed_args)

        # (3) Client-side shape validation. Returns the normalized values
        # ready to hand to the API client.
        validated = validate_create_inputs(
            resolved['name'],
            resolved['subnet'],
            resolved['security_group'],
            resolved['operator_role_arn'],
        )

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # (4) Operator-role pre-checks: account match, then existence
        # and trust policy.
        precheck_operator_role_for_caller(
            self._session,
            validated['role_arn'],
            parsed_globals,
        )

        # (5) CreateNetworkConnector. The connector starts in CREATING;
        # the API client maps modeled service errors to AmplifyError.
        response = api.create_network_connector(
            name=validated['name'],
            subnet_ids=validated['subnet_ids'],
            security_group_ids=validated['security_group_ids'],
            role_arn=validated['role_arn'],
            tags=tags,
        )

        # (6) No --watch: report CREATING and return without polling.
        if not parsed_args.watch:
            self._print_creating(validated['name'], response, parsed_globals)
            return 0

        # (7) --watch: poll to a terminal status. Returns the final
        # GetNetworkConnector response on ACTIVE; raises AmplifyError on
        # CREATE_FAILED (surfacing StatusReason only if present) or on an
        # explicit --timeout. KeyboardInterrupt propagates. In CI or an
        # agent session the wait is capped, and a capped wait falls back
        # to the CREATING report rather than rendering nothing.
        # Timed for the line that replaces the spinner, as deploy's steps are.
        started = time.monotonic()
        final = bounded_watch(
            lambda t: wait_for_network_connector_create(
                api,
                validated['name'],
                timeout=t,
            ),
            explicit=explicit_timeout_seconds(parsed_args),
            default=DEFAULT_TIMEOUT_SECONDS,
            label=f"Connector '{validated['name']}'",
        )
        if final is None:
            # Capped: still CREATING, so report it the way a --watch-less
            # create does and return the in-progress state rather than 0,
            # which would tell a `create --watch && ...` chain the
            # connector was ready.
            self._print_creating(validated['name'], response, parsed_globals)
            return IN_PROGRESS_RC
        self._render_active(
            final,
            parsed_globals,
            validated['name'],
            time.monotonic() - started,
        )
        return 0

    def _resolve_required_options(self, parsed_args):
        """Fill in any missing required option.

        Each of the four value-bearing options is required for a create.
        When one is absent, :func:`prompt_for_required_option` either
        prompts for it (interactive session) or raises ``ValidationError``
        with a specific message when headless (``CI`` set) -- never
        prompting in that case. A flag-supplied value is passed through
        untouched, so this is a no-op when every option was provided.

        Returns a dict keyed by the ``parsed_args`` attribute names
        (``name``, ``subnet``, ``security_group``,
        ``operator_role_arn``); the two repeatable options resolve to
        lists, the rest to strings. Raw values are handed to
        ``validate_create_inputs`` next, so no normalization happens here.
        """
        name = parsed_args.name or prompt_for_required_option(
            '--name',
            'the connector name',
            example='my-connector',
        )
        subnet = parsed_args.subnet or prompt_for_required_option(
            '--subnet',
            'the subnet id(s)',
            is_list=True,
            example='subnet-0abc1234',
        )
        security_group = (
            parsed_args.security_group
            or prompt_for_required_option(
                '--security-group',
                'the security group id(s)',
                is_list=True,
                example='sg-0abc1234',
            )
        )
        operator_role_arn = (
            parsed_args.operator_role_arn
            or prompt_for_required_option(
                '--operator-role-arn',
                'the operator role ARN',
                example='arn:aws:iam::123456789012:role/MyOperatorRole',
            )
        )
        return {
            'name': name,
            'subnet': subnet,
            'security_group': security_group,
            'operator_role_arn': operator_role_arn,
        }

    def _print_creating(self, name, response, parsed_globals):
        """Report a freshly accepted (``CREATING``) connector.

        Text form prints the connector name and status ``creating``.
        ``--output json`` passes the ``CreateNetworkConnector`` response
        through (transport metadata stripped), ensuring the connector name
        is present even though the create response carries only the status.

        No ARN line is printed: ``CreateNetworkConnector`` returns only
        ``Status``. ``network get`` (and ``create --watch``) still
        show the ARN, read from ``GetNetworkConnector``.
        """
        if wants_structured_output(parsed_globals):
            payload = strip_transport_metadata(response)
            payload.setdefault('NetworkConnectorName', name)
            self._display_structured(payload, parsed_globals)
            return
        status = (response.get('Status') or 'CREATING').lower()
        sys.stdout.write(
            f"{IN_PROGRESS_MARK} Creating network connector '{name}'\n"
        )
        sys.stdout.write(f'  Status: {status}\n')

    def _render_active(self, response, parsed_globals, name, elapsed):
        """Render the resolved configuration of an ``ACTIVE`` connector.

        The human view opens with a line saying the connector was created
        and how long the wait took (as ``deploy``'s ``Files uploaded in
        0.4s``), and the connector follows as a section of its own, a blank
        line below.

        Reuses the shared ``network get`` renderers so ``create --watch``
        and ``get`` present an identical view: a human-readable detail
        block, or the full response as JSON under ``--output json``.
        """
        if wants_structured_output(parsed_globals):
            render_connector_json(response, parsed_globals, self._session)
        else:
            # The name the command was given: the response's may be absent.
            sys.stdout.write(
                f"{CHECK_MARK} Network connector '{name}' created in "
                f'{format_elapsed(elapsed)}\n\n'
            )
            render_connector_detail(response)
