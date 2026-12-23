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
"""``aws amplifygen3 network list`` -- list the egress network connectors.

Lists every connector in the caller's account and region via the
``ListNetworkConnectors`` API operation. The API client auto-paginates on
``NextToken`` to completion, so this command renders the aggregated
summaries in one pass -- one NAME / STATUS row per connector.

``--output json`` emits the aggregated ``NetworkConnectors`` summaries
instead of the table, and an account with no connectors gets a short
empty-state message with RC 0.

The attached-environment count is opt-in behind ``--show-attachments``.
``ListNetworkConnectors`` summaries carry no attachment data, so the
count can only come from one ``GetEnvironmentsForNetworkConnector`` call
per connector -- an N+1 pattern whose cost grows with the size of the
account. Making the plain listing pay that cost would penalize the
common case (a quick "what connectors do I have?"), so the base listing
keeps its single API call and its exact NAME / STATUS output, and
the extra column plus its extra calls happen only when the user
explicitly asks.

Options:

  * ``--show-attachments`` -- add the count of environments each connector
    is attached to (one extra call per connector).
"""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.output import (
    wants_structured_output,
    write_table,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)


__all__ = [
    'NetworkListCommand',
]


# Table headers, in display order.
#
# There is no VPC column. ``NetworkConnectorSummary`` never carried
# ``VpcId``, so the column always rendered empty, and the field is being
# removed from the model altogether (the subnets identify the VPC).
_HEADERS = ('NAME', 'STATUS')

# (header index -> summary key) for each rendered column.
_ROW_KEYS = ('NetworkConnectorName', 'Status')

# Opt-in attached-environment count column. Appended after the base
# columns so the plain listing is byte-for-byte unchanged when the count
# is not requested. Single-word header to keep the whitespace-separated
# table trivially splittable.
_ATTACHMENT_HEADER = 'ENVIRONMENTS'

# Key the count is stashed under on each summary copy. Not a wire field
# -- ``NetworkConnectorSummary`` has no attachment data -- so the name is
# descriptive rather than borrowed from the model, and it doubles as the
# ``--output json`` key.
_ATTACHMENT_COUNT_KEY = 'AttachedEnvironmentCount'

# Printed instead of the table when the account/region has no
# connectors. RC stays 0 -- an empty account is not an error.
_EMPTY_STATE_MESSAGE = (
    'No network connectors found in this account and region.\n'
    "Create one with 'aws amplifygen3 network create'.\n"
)

# Key wrapping the aggregated summaries under ``--output json``,
# matching the service's ``ListNetworkConnectors`` response field so scripted
# callers see the familiar shape.
_JSON_KEY = 'NetworkConnectors'


def _print_connector_table(connectors, stream=None, show_attachments=False):
    """Emit the NAME / STATUS table for ``connectors``.

    Column widths pad to the widest value in the batch, with a minimum
    width of the header label so a single-row batch never collapses
    narrower than the header itself. Missing fields render as an empty
    cell rather than raising, matching the defensive ``.get(...)`` style
    of the sibling ``list`` commands.

    ``show_attachments`` appends the opt-in attached-environment count
    column, read from the :data:`_ATTACHMENT_COUNT_KEY` each summary was
    annotated with. It is checked explicitly against ``None`` so a
    legitimate count of ``0`` renders as ``0`` rather than an empty cell.
    Left ``False`` (the default) the output is byte-for-byte the base
    listing.

    Writes to ``stream`` (default ``sys.stdout``); returns ``None``.
    """
    stream = stream if stream is not None else sys.stdout

    headers = (
        _HEADERS + (_ATTACHMENT_HEADER,) if show_attachments else _HEADERS
    )

    rows = []
    for item in connectors:
        row = [str(item.get(key, '') or '') for key in _ROW_KEYS]
        if show_attachments:
            count = item.get(_ATTACHMENT_COUNT_KEY)
            row.append('' if count is None else str(count))
        rows.append(tuple(row))

    # Start widths at the header label length so a narrow batch still
    # lines up under the header row.
    write_table(stream, headers, rows)


class NetworkListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        'List the network connectors in your AWS account and Region, '
        'with each connector\'s name and status. Pass '
        '--show-attachments to also show how many environments use each '
        'connector. For one connector\'s full details, run '
        '``aws amplifygen3 network get``.'
    )

    # Connectors are account- and region-scoped, so there is nothing to
    # scope the listing by. The only knob is the opt-in
    # attachment-count column.
    ARG_TABLE = [
        {
            'name': 'show-attachments',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Add a column with the number of environments each '
                'connector is attached to. Off by default because it '
                'makes one extra request per connector, which is slower '
                'when you have many connectors.'
            ),
        },
    ]

    def _execute(self, parsed_args, parsed_globals):
        """List the connectors and render them.

        Flow:

          1. Validate AWS credentials up front so a missing / expired
             credential fails with ``AuthError`` before any other work,
             consistent with the sibling connector commands.
          2. Call ``ListNetworkConnectors`` through the API client, which
             follows ``NextToken`` to completion and returns the
             flattened list of summaries.
          3. Only with ``--show-attachments``: annotate each summary with
             its attached-environment count via one reverse-lookup call
             per connector. Without the flag no reverse lookup happens at
             all, so the plain listing stays at a single API call.
          4. Render: the aggregated summaries as JSON under ``--output
             json``, the empty-state message when there are no
             connectors, otherwise the NAME / STATUS table (plus
             the count column when requested). RC 0 in every case.

        Modeled service errors (throttling, auth, internal failure) are mapped
        by the API client to ``AmplifyError`` and propagate to the base
        command envelope, which writes the reason to stderr and returns
        its own RC. ``list`` has no not-found path -- an account with no
        connectors is an empty list, not an error. A reverse-lookup
        failure propagates the same way: the user explicitly asked for
        the counts, so a silently incomplete column would be worse than
        an error (same rationale as ``network get``).
        """
        # (1) Credentials / region.
        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # (2) ListNetworkConnectors -- the client auto-paginates on
        # NextToken, so this is the complete listing.
        connectors = api.list_network_connectors()

        # (3) Opt-in attachment counts (N+1 -- only on request).
        show_attachments = bool(
            getattr(parsed_args, 'show_attachments', False)
        )
        if show_attachments:
            connectors = self._with_attachment_counts(api, connectors)

        # (4) Render.
        self._render(
            connectors,
            parsed_globals,
            show_attachments=show_attachments,
        )
        return 0

    def _with_attachment_counts(self, api, connectors):
        """Return copies of ``connectors`` annotated with their counts.

        One ``GetEnvironmentsForNetworkConnector`` call per connector --
        the N+1 pattern that makes the column opt-in. Copies are returned
        so the caller's summaries (and therefore the JSON view when the
        flag is absent) are never mutated. A summary without a name is a
        malformed payload and is skipped rather than queried, leaving its
        cell blank.
        """
        annotated = []
        for summary in connectors:
            item = dict(summary or {})
            name = item.get('NetworkConnectorName')
            if name:
                attachments = api.get_environments_for_network_connector(name)
                item[_ATTACHMENT_COUNT_KEY] = len(attachments or [])
            annotated.append(item)
        return annotated

    def _render(self, connectors, parsed_globals, show_attachments=False):
        """Render the aggregated summaries.

        ``--output json`` always emits the summaries -- including the
        empty list -- so scripted callers get a stable shape and never
        have to parse the human-readable empty-state text. With
        ``--show-attachments`` each summary carries its
        ``AttachedEnvironmentCount``; without it the payload is exactly
        the ``ListNetworkConnectors`` summaries.
        """
        if wants_structured_output(parsed_globals):
            self._display_structured({_JSON_KEY: connectors}, parsed_globals)
            return

        if not connectors:
            sys.stdout.write(_EMPTY_STATE_MESSAGE)
            return

        _print_connector_table(
            connectors,
            show_attachments=show_attachments,
        )
