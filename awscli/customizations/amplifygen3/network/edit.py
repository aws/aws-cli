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
"""``aws amplifygen3 network edit`` -- change a connector's subnets, SGs
or operator role.

Replaces an existing egress connector's subnets, security groups and/or
operator role in place via the ``UpdateNetworkConnector`` API operation.
The update is asynchronous: the connector enters ``UPDATING`` and the
caller may pass ``--watch`` to poll until it reaches ``ACTIVE`` /
``UPDATE_FAILED`` (on ``UPDATE_FAILED`` the connector keeps serving its
prior configuration).

``edit`` uses whole-set-replace semantics: a list flag the user supplies
replaces the connector's entire list for that field, and a flag the user
omits leaves that field unchanged. At least one of ``--subnet`` /
``--security-group`` / ``--operator-role-arn`` must be supplied; a
role-only edit is valid.

The operator role must live in the caller's own account -- the service
rejects a cross-account role with a validation error, the same guard it
applies on create. A new role is also pre-checked client-side, exactly
as ``create`` does (:func:`precheck_operator_role_for_caller`): it must
be in the caller's account, exist, and trust the connector service, or
the edit is refused before ``UpdateNetworkConnector``. Like a subnet or
security-group change, a new role takes effect on the next deploy of
each affected environment.

Deliberately absent options:

  * **No ``--vpc``** -- the VPC is immutable; changing it requires
    ``delete`` + ``create``.

Options:

  * ``-n`` / ``--name``   -- name of the connector to edit (required).
  * ``--subnet``          -- subnet id (repeatable; the supplied
    occurrences form the complete replacement ``SubnetIds`` set).
  * ``--security-group``  -- security group id (repeatable; the supplied
    occurrences form the complete replacement ``SecurityGroupIds`` set).
  * ``--operator-role-arn`` -- IAM role Amplify assumes to manage the
    connector's network interfaces; same flag name ``create`` uses.
  * ``--watch``           -- boolean flag; poll to a terminal status
    instead of returning immediately after ``UPDATING``.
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
    SelectionCancelled,
    ValidationError,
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
    is_headless,
    precheck_operator_role_for_caller,
    prompt_for_required_option,
    render_connector_detail,
    render_connector_json,
    split_list_reply,
    strip_transport_metadata,
    validate_connector_name,
    validate_edit_inputs,
    wait_for_network_connector_edit,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.exit_codes import IN_PROGRESS_RC
from awscli.customizations.amplifygen3.prompts import select
from awscli.customizations.amplifygen3.waiter import DEFAULT_TIMEOUT_SECONDS


__all__ = [
    'NetworkEditCommand',
]


class NetworkEditCommand(AmplifyBaseCommand):
    NAME = 'edit'
    DESCRIPTION = (
        'Change the subnets, security groups or operator role of a '
        'network connector. --subnet and --security-group each replace '
        'the whole current list for that field; a flag you leave out '
        'keeps its current value. With none of them, the command lets '
        'you pick what to change interactively; in CI (CI=true) it '
        'fails instead.\n'
        '\n'
        'The update takes a while: the connector enters UPDATING. Pass '
        '--watch to wait until it is ACTIVE or UPDATE_FAILED; if the '
        'update fails, the connector keeps its previous settings. The '
        'connector name and VPC are immutable -- delete the connector and '
        'recreate it to change either. The change applies on the next '
        'deploy of each affected environment; deployments already running '
        'are unaffected.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()

        # -n / --name: name of the connector to edit (required). Mirrors
        # the create command's name argument (short alias -n) but here it
        # identifies an existing connector rather than defining a new one.
        arg_table['name'] = _ShortAliasArgument(
            name='name',
            short_name='-n',
            required=False,
            help_text=(
                'Name of the connector to edit. If omitted, the command '
                'prompts for it; in CI you must pass it. Shorthand: -n.'
            ),
        )
        # Not required at the argparse layer so _execute can prompt;
        # flagged for the docs so the help shows [required].
        arg_table['name']._DOCUMENT_AS_REQUIRED = True

        # --subnet: repeatable subnet id. The supplied occurrences form
        # the complete replacement SubnetIds set (whole-set replace);
        # omitting the flag leaves the connector's subnets unchanged.
        #
        # ``action='append'`` makes argparse produce a ``list``. A
        # ``CustomArgument`` without ``nargs`` builds a scalar-string
        # ``argument_model``, and ``BasicCommand.__call__`` would then
        # validate the list against that scalar shape and fail with a
        # botocore ``ParamValidationError`` before ``_run_main`` ever
        # runs. Clearing ``argument_model`` skips that step (the same
        # thing the framework does for ``nargs`` args), so the list
        # passes through to ``parsed_args`` untouched -- and an omitted
        # flag stays ``None``, preserving the omit-unchanged semantics.
        # Same for --security-group below.
        subnet_arg = CustomArgument(
            name='subnet',
            action='append',
            required=False,
            help_text=(
                'ID of a subnet in the connector\'s VPC, for example '
                'subnet-0abc1234. Repeat the flag for more subnets (up '
                'to 16). The subnets you pass replace all of the '
                'connector\'s current subnets.'
            ),
        )
        subnet_arg.argument_model = None
        arg_table['subnet'] = subnet_arg

        # --security-group: repeatable sg id. The supplied occurrences
        # form the complete replacement SecurityGroupIds set (whole-set
        # replace); omitting the flag leaves the connector's security
        # groups unchanged. ``argument_model`` cleared for the same
        # reason as --subnet above.
        security_group_arg = CustomArgument(
            name='security-group',
            action='append',
            required=False,
            help_text=(
                'ID of a security group in the connector\'s VPC, for '
                'example sg-0abc1234. Repeat the flag for more groups (up '
                'to 5). The groups you pass replace all of the '
                'connector\'s current security groups.'
            ),
        )
        security_group_arg.argument_model = None
        arg_table['security-group'] = security_group_arg

        # --operator-role-arn: the role Amplify assumes to manage the
        # connector's network interfaces. A single value, not repeatable,
        # so ``argument_model`` is left in place (unlike the two list
        # flags above). Omitting it leaves the connector's current role
        # alone, so there is no "clear the role" form -- the field is
        # required on the connector.
        arg_table['operator-role-arn'] = CustomArgument(
            name='operator-role-arn',
            required=False,
            help_text=(
                'ARN of an IAM role in your account that Amplify assumes '
                'to manage the connector\'s network interfaces, for '
                'example arn:aws:iam::123456789012:role/MyOperatorRole. '
                'Replaces the connector\'s current role. The role\'s '
                'trust policy must let '
                + CONNECTOR_SERVICE_PRINCIPAL
                + ' call sts:AssumeRole.'
            ),
        )

        # --watch: poll to a terminal status instead of returning after
        # UPDATING.
        arg_table['watch'] = CustomArgument(
            name='watch',
            action='store_true',
            default=False,
            required=False,
            help_text=(
                'Wait until the connector is ACTIVE or UPDATE_FAILED, '
                'instead of returning while it is still UPDATING. In CI '
                'or when run by an agent, the wait stops after 60 '
                'seconds unless you pass --timeout; the command then '
                'reports that the update is still in progress.'
            ),
        )
        arg_table['timeout'] = build_timeout_argument(default_label='10m')

        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        """Change a connector's subnets / SGs and optionally watch it settle.

        Flow:

          1. Validate AWS credentials up front so a missing / expired
             credential fails with ``AuthError`` before any other work.
          2. Resolve ``--name`` -- prompt when interactive or fail fast
             with a specific stderr message when headless -- then
             shape-validate it.
          3. Require at least one of ``--subnet`` /
             ``--security-group`` / ``--operator-role-arn``. With none
             supplied: headless (``CI`` set) raises ``ValidationError``
             as before; otherwise hands off to
             :meth:`_run_interactive`, which fetches the connector, lets
             the user pick which field(s) to change via the shared
             cursor-select menu, prompts for each chosen field's
             replacement value, and rejoins this method at
             :meth:`_update_and_report`.
          4. Client-side shape-validate only the supplied fields via
             :func:`validate_edit_inputs`, which returns a dict
             containing only the keys that were supplied. Passing the
             raw ``parsed_args`` values preserves the omit semantics:
             argparse yields ``None`` for an absent flag, which the
             validator leaves out of its result (whole-set-replace for
             the lists / omit = unchanged for all three).
          5. :meth:`_update_and_report` -- shared by this (flag-driven)
             path and :meth:`_run_interactive` -- calls
             ``UpdateNetworkConnector`` sending only the validated
             supplied fields so an omitted one is never sent (and a
             list is never sent as an empty list). The connector enters
             ``UPDATING``.
          6. Without ``--watch``: print the connector name and status
             ``updating``; exit RC 0 without polling.
          7. With ``--watch``: poll ``GetNetworkConnector`` to a terminal
             status -- render the resolved configuration on ``ACTIVE``
             (RC 0), or let the poller raise ``AmplifyError`` on
             ``UPDATE_FAILED`` (the connector keeps serving its prior
             configuration). A Ctrl+C during polling propagates so the
             base command envelope returns the standard interrupt RC
             without cancelling the in-flight update.

        Service-error surfacing (``ResourceNotFoundException``,
        ``ResourceConflictException`` "not in an updatable state") is
        delegated to the API client (which maps every modeled service error to
        an ``AmplifyError``) and the base command envelope (which prints
        the reason to stderr and returns the error's own exit code);
        this method therefore does not wrap the update call in a
        dedicated ``try``/``except``.
        """
        # (1) Credentials / region.
        validate_aws_credentials(self._session, parsed_globals)

        # (2) Resolve + validate the connector name. Prompt when
        # interactive or fail fast headless; then shape-validate.
        name = parsed_args.name or prompt_for_required_option(
            '--name',
            'the connector name',
            example='my-connector',
        )
        name = validate_connector_name(name)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # (3) Require at least one updatable field, mirroring the service's
        # own "at least one field" validation. A role-only edit counts:
        # the role is applied end to end, so the client must not keep
        # demanding a list alongside it. With no flag supplied and a real
        # terminal to prompt on, open the interactive field picker
        # instead of failing outright -- matching the pattern
        # ``amplifygen3 env edit`` / ``amplifygen3 logs-config edit`` /
        # ``amplifygen3 app edit`` use for their own no-flag invocations.
        # A headless caller (CI set) has no prompt to fall back to, so
        # it keeps the client-side rejection before any round-trip.
        if (
            not parsed_args.subnet
            and not parsed_args.security_group
            and not parsed_args.operator_role_arn
        ):
            if is_headless():
                raise ValidationError(
                    'At least one of --subnet, --security-group or '
                    '--operator-role-arn must be provided.'
                )
            return self._run_interactive(
                name, api, parsed_args, parsed_globals
            )

        # (4) Shape-validate only the supplied fields. Passing the raw
        # parsed_args values (``None`` for an omitted flag) preserves
        # the omit-unchanged semantics: validate_edit_inputs returns
        # only the supplied keys, so an omitted field never reaches the
        # API.
        validated = validate_edit_inputs(
            subnet_ids=parsed_args.subnet,
            security_group_ids=parsed_args.security_group,
            role_arn=parsed_args.operator_role_arn,
        )

        return self._update_and_report(
            name,
            validated,
            api,
            parsed_args,
            parsed_globals,
        )

    def _run_interactive(self, name, api, parsed_args, parsed_globals):
        """Interactive flow when none of ``--subnet`` /
        ``--security-group`` / ``--operator-role-arn`` is supplied (and
        the session is not headless).

        Fetches the connector's current configuration so the field picker
        shows each field's current value, lets the user pick which
        field(s) to change via the shared cursor-select menu (the same one
        ``amplifygen3 env edit`` / ``amplifygen3 logs-config edit`` /
        ``amplifygen3 app edit`` use), then prompts for each chosen field's
        replacement value before rejoining the flag-driven path's validate
        -> ``UpdateNetworkConnector`` -> report/watch steps -- so the two
        paths cannot diverge past this point.
        """
        connector = api.get_network_connector(name)
        row_to_field = self._generate_select_rows(connector)
        try:
            # ``pick_cursor_if_empty`` defaults to False: selecting
            # nothing is a legitimate outcome here (the user opened the
            # picker just to look), so an empty selection on enter must
            # be accepted, not forced into picking the hovered row.
            # Cancelling (q/esc/ctrl+c) is the other way to back out and
            # raises SelectionCancelled; caught below so both paths land on
            # the same "No changes." result instead of the cancel
            # propagating as an uncaught error.
            chosen_rows = select(
                'Select fields to edit:',
                list(row_to_field),
                multi=True,
            )
        except SelectionCancelled:
            chosen_rows = set()
        chosen_fields = [
            field for row, field in row_to_field.items() if row in chosen_rows
        ]
        if not chosen_fields:
            sys.stdout.write('No changes.\n')
            return 0

        supplied = {
            field: self._prompt_new_value(field) for field in chosen_fields
        }
        validated = validate_edit_inputs(
            subnet_ids=supplied.get('subnet'),
            security_group_ids=supplied.get('security-group'),
            role_arn=supplied.get('operator-role-arn'),
        )
        return self._update_and_report(
            name,
            validated,
            api,
            parsed_args,
            parsed_globals,
        )

    def _generate_select_rows(self, connector):
        """Build the picker rows and map each back to its field name.

        Returns an ``OrderedDict`` of ``row string -> field name``
        (``'subnet'`` / ``'security-group'`` / ``'operator-role-arn'``),
        mirroring the ``_generate_select_rows`` helper other edit commands
        use: each row shows the flag name and its current, comma-joined
        value (or ``-`` when the connector has none -- defensively,
        since all three are required on the response). The role arrives as
        a single string rather than a list, so it is wrapped before the
        join to keep one rendering path for every row.
        """
        connector = connector or {}
        rows = OrderedDict()
        for field, label, key in (
            ('subnet', '--subnet', 'SubnetIds'),
            ('security-group', '--security-group', 'SecurityGroupIds'),
            (
                'operator-role-arn',
                '--operator-role-arn',
                'NetworkConnectorRoleArn',
            ),
        ):
            current = connector.get(key) or []
            if isinstance(current, str):
                current = [current]
            display = ', '.join(current) if current else '-'
            rows[f'{label}: {display}'] = field
        return rows

    def _prompt_new_value(self, field):
        """Prompt for one chosen field's replacement value.

        Dispatches on the field's shape -- the two id fields are
        whole-set-replace lists, the operator role is a single ARN -- so
        :meth:`_run_interactive` stays free of per-field branching.
        """
        if field == 'operator-role-arn':
            return self._prompt_new_role()
        return self._prompt_new_list(field)

    def _prompt_new_role(self):
        """Prompt for a replacement operator-role ARN.

        One value rather than a list, so the reply is taken whole instead
        of being split on commas and whitespace the way the id lists are.
        An empty reply is passed through to the shape validator, which
        rejects it by name -- the field cannot be cleared, only replaced.
        """
        sys.stdout.write('New value for --operator-role-arn: ')
        sys.stdout.flush()
        return input().strip()

    def _prompt_new_list(self, field):
        """Prompt for a field's replacement list (whole-set-replace).

        Free text only -- there is no fixed choice list for a set of
        subnet / security group ids, unlike the enum fields other edit
        commands offer through the same cursor-select menu. Accepts
        comma- and/or whitespace-separated ids, split via the same rule
        ``prompt_for_required_option``'s list mode uses
        (:func:`split_list_reply`), so typing ``"subnet-a, subnet-b"`` or
        ``"subnet-a subnet-b"`` both work.
        """
        label = '--subnet' if field == 'subnet' else '--security-group'
        sys.stdout.write(
            f'New value for {label} (comma- or space-separated): '
        )
        sys.stdout.flush()
        return split_list_reply(input())

    def _update_and_report(
        self,
        name,
        validated,
        api,
        parsed_args,
        parsed_globals,
    ):
        """Send ``UpdateNetworkConnector`` and report/watch the result.

        Shared by the flag-driven and interactive paths so the wire
        call, the ``UPDATING`` report, and the ``--watch`` polling cannot
        drift between the two: whichever path resolved ``validated``,
        the rest of the command behaves identically.
        """
        # A new operator role gets the same pre-check ``create`` runs
        # (account match, then existence and trust policy), with the same
        # refusals. The service accepts a role it cannot use and
        # the connector only fails later, so refuse here instead. Done in
        # this shared step so the interactive picker is covered too.
        if validated.get('role_arn'):
            precheck_operator_role_for_caller(
                self._session,
                validated['role_arn'],
                parsed_globals,
            )

        # UpdateNetworkConnector. Send only the validated supplied lists
        # so an omitted field is left unchanged (not sent as an empty
        # list). The connector enters UPDATING; the API client maps
        # modeled service errors to AmplifyError.
        response = api.update_network_connector(
            name=name,
            subnet_ids=validated.get('subnet_ids'),
            security_group_ids=validated.get('security_group_ids'),
            role_arn=validated.get('role_arn'),
        )

        # No --watch: report UPDATING and return without polling.
        if not parsed_args.watch:
            self._print_updating(name, response, parsed_globals)
            return 0

        # --watch: poll to a terminal status. Returns the final
        # GetNetworkConnector response on ACTIVE; raises AmplifyError on
        # UPDATE_FAILED (surfacing StatusReason only if present) or on an
        # explicit --timeout. KeyboardInterrupt propagates. In CI or an
        # agent session the wait is capped, and a capped wait falls back
        # to the UPDATING report.
        # Timed for the line that replaces the spinner, as deploy's steps are.
        started = time.monotonic()
        final = bounded_watch(
            lambda t: wait_for_network_connector_edit(api, name, timeout=t),
            explicit=explicit_timeout_seconds(parsed_args),
            default=DEFAULT_TIMEOUT_SECONDS,
            label=f"Connector '{name}'",
        )
        if final is None:
            # Capped: still UPDATING, so report it the way a --watch-less
            # edit does and return the in-progress state rather than 0,
            # which would tell a `edit --watch && ...` chain the
            # connector was ready.
            self._print_updating(name, response, parsed_globals)
            return IN_PROGRESS_RC
        self._render_active(
            final,
            parsed_globals,
            name,
            time.monotonic() - started,
        )
        return 0

    def _print_updating(self, name, response, parsed_globals):
        """Report a freshly accepted (``UPDATING``) connector.

        Text form prints the connector name and status ``updating``.
        ``--output json`` passes the ``UpdateNetworkConnector`` response
        through (transport metadata stripped), ensuring the connector name
        is present even if the update response carries only the status.
        """
        if wants_structured_output(parsed_globals):
            payload = strip_transport_metadata(response)
            payload.setdefault('NetworkConnectorName', name)
            self._display_structured(payload, parsed_globals)
            return
        status = (response.get('Status') or 'UPDATING').lower()
        sys.stdout.write(
            f"{IN_PROGRESS_MARK} Updating network connector '{name}'\n"
        )
        sys.stdout.write(f'  Status: {status}\n')

    def _render_active(self, response, parsed_globals, name, elapsed):
        """Render the resolved configuration of an ``ACTIVE`` connector.

        The human view opens with a line saying the connector was updated
        and how long the wait took (as ``deploy``'s ``Files uploaded in
        0.4s``), and the connector follows as a section of its own, a blank
        line below.

        Reuses the shared ``network get`` renderers so ``edit --watch``
        and ``get`` present an identical view: a human-readable detail
        block, or the full response as JSON under ``--output json``.
        """
        if wants_structured_output(parsed_globals):
            render_connector_json(response, parsed_globals, self._session)
        else:
            # The name the command was given: the response's may be absent.
            sys.stdout.write(
                f"{CHECK_MARK} Network connector '{name}' updated in "
                f'{format_elapsed(elapsed)}\n\n'
            )
            render_connector_detail(response)
