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
"""``aws amplifygen3 network get`` -- show one egress network connector.

Reads a single account- and region-scoped egress connector via the
``GetNetworkConnector`` API operation and renders its configuration:
name, status, subnets, security groups, and operator role. The
status reason is rendered only when the response actually carries one --
no read path populates ``StatusReason`` today, so the renderer must not
assume it exists. ``--output json`` passes the full response through
with botocore transport metadata stripped.

It then calls ``GetEnvironmentsForNetworkConnector`` to render the
"Attached to" section -- the environments this connector is attached to,
each with its app and which deployment stage(s) the attachment
covers. The service reports those as ``ConnectionTypes``, and the renderer
states them in the vocabulary ``connect`` / ``disconnect`` accept --
``build``, ``runtime``, or both -- so a token shown here can be passed
straight back to ``--stage`` and no raw wire spelling reaches output. An
environment is reported when either its build or its compute connector
references this connector -- the service unions the two and merges the
result into ``ConnectionTypes``. When nothing is attached the command
says so explicitly rather than omitting the section, and the attachments
ride along in ``--output json``.

Options:

  * ``-n`` / ``--name`` -- name of the connector to show (required).
"""

import sys
from collections import OrderedDict

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.network.utils import (
    prompt_for_required_option,
    render_connector_detail,
    render_connector_json,
    validate_connector_name,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.resource_tags import (
    TAGS_MEMBER,
    build_include_tags_argument,
    read_tags,
    tag_block,
    wants_tags,
)


__all__ = [
    'NetworkGetCommand',
]


class NetworkGetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Show one network connector: its name, status (with the reason, '
        'when there is one), subnets, security groups, and operator '
        'role, followed by the environments it is attached to. Each '
        'environment is listed with its app and the stage the connector '
        'serves: build, runtime, or both.\n'
        '\n'
        'The connector name and VPC are immutable -- delete the connector '
        'and recreate it to change either; use ``aws amplifygen3 network '
        'edit`` to change subnets or security groups.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()

        # -n / --name: name of the connector to show (required). Not
        # marked required at the argparse layer so a missing value can be
        # prompted for / headless-rejected in _execute, matching the
        # create / edit / delete commands.
        arg_table['name'] = _ShortAliasArgument(
            name='name',
            short_name='-n',
            required=False,
            help_text=(
                'Name of the connector to show. If omitted, the command '
                'prompts for it; in CI you must pass it. Shorthand: -n.'
            ),
        )
        # Not required at the argparse layer so _execute can prompt;
        # flagged for the docs so the help shows [required].
        arg_table['name']._DOCUMENT_AS_REQUIRED = True

        arg_table['include-tags'] = build_include_tags_argument(
            'network connector'
        )

        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        """Read one connector and render it.

        Flow:

          1. Validate AWS credentials up front so a missing / expired
             credential fails with ``AuthError`` before any other work.
          2. Resolve ``--name`` -- prompt when interactive or fail fast
             with a specific stderr message when headless -- then
             shape-validate it, matching the create / edit / delete
             commands.
          3. Call ``GetNetworkConnector``.
          4. Call ``GetEnvironmentsForNetworkConnector`` for the
             connector's attachments. The API client auto-paginates and
             returns the aggregated ``ConnectorReferences``, which may
             legitimately be empty.
          5. Render via the shared helpers so ``get`` and
             ``create``/``edit --watch`` present an identical view: the
             human-readable detail block (name, status, subnets,
             security groups, operator role -- plus ``StatusReason``
             only when the response carries one) followed by the
             "Attached to" section, or the full response as JSON with
             transport metadata stripped and the attachments included
             under ``--output json``. RC 0.

        ``ResourceNotFoundException`` is mapped by the API client to
        ``AmplifyResourceNotFoundError`` -- an ``AmplifyError`` subclass
        whose message already names the missing connector. It is
        deliberately NOT caught here: it propagates to the base command
        envelope, which writes the reason to stderr and returns the
        mapped RC. Unlike ``delete``, ``get`` has no idempotent no-op
        semantics, so a missing connector is a genuine failure. The same
        propagation covers every other modeled service error, including one
        raised by the reverse lookup: the attachment list is the point
        of this command, so a failed lookup surfaces as an error rather
        than a silently incomplete view.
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

        # (3) GetNetworkConnector. A ResourceNotFoundException surfaces
        # via the API client's AmplifyResourceNotFoundError -> base
        # command envelope; it is not caught here.
        response = api.get_network_connector(name)

        # (4) Reverse lookup: which environments use this connector. The
        # API client auto-paginates and returns the aggregated
        # ConnectorReferences list, which may be empty (nothing
        # attached). ``or []`` so a falsy result still renders the
        # section (as the explicit "not attached" line) rather than
        # omitting it, which is what ``None`` means to the shared
        # renderers.
        attachments = api.get_environments_for_network_connector(name) or []

        # (5) --include-tags only: the connector's tags.
        tags = None
        if wants_tags(parsed_args):
            tags = read_tags(
                api,
                response.get('NetworkConnectorArn'),
                f"network connector '{name}'",
            )

        # (6) Render.
        self._render(response, attachments, parsed_globals, tags=tags)
        return 0

    def _render(self, response, attachments, parsed_globals, tags=None):
        """Render the connector via the shared helpers.

        ``--output json`` emits the full ``GetNetworkConnector`` response
        with botocore transport metadata stripped plus the attachments
        under ``AttachedEnvironments``; otherwise the human-readable
        detail block is printed in a fixed field order, with
        ``StatusReason`` included only when present, followed by the
        "Attached to" section -- an explicit "not attached" line when
        the list is empty.
        """
        if wants_structured_output(parsed_globals):
            if tags is not None:
                response = {**response, TAGS_MEMBER: tags}
            render_connector_json(
                response,
                parsed_globals,
                self._session,
                attachments=attachments,
            )
        else:
            render_connector_detail(response, attachments=attachments)
            # Here rather than in the shared renderer, which create and
            # edit --watch use too, and which have no --include-tags.
            if tags is not None:
                sys.stdout.write('\n' + tag_block(tags, 'Tags:'))
