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
"""``aws amplifygen3 integration list`` — list integration configurations."""

import sys

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.arn_utils import parse_environment_arn
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.output import (
    UPDATED_HEADER,
    updated_time,
    wants_structured_output,
    write_table,
)


#: Key the connected app names are stashed under on each summary copy.
#: Not a wire field, so the name is descriptive and doubles as the
#: structured-output key.
_APPS_KEY = 'Apps'

#: Rendered in the APPS cell when an integration has no connections,
#: distinguishing "known to have none" from a missing field.
_NO_APPS = '-'

#: Printed instead of the table when the account and region have no
#: integrations, as ``network list`` does. RC stays 0.
_EMPTY_STATE_MESSAGE = (
    'No integrations found in this account and region.\n'
    "Connect one with 'aws amplifygen3 integration connect TYPE'.\n"
)


def connected_apps_by_integration(connections):
    """Map integration name -> sorted distinct app names.

    Built from ``ListIntegrationConnections``. An integration connected
    to several environments of one app contributes that app once ("which
    apps use this?", not "how many environments?"). A connection whose
    ``EnvironmentArn`` doesn't parse contributes the raw ARN rather than
    being silently dropped.
    """
    apps = {}
    for connection in connections or []:
        name = connection.get('IntegrationName')
        if not name:
            continue
        arn = connection.get('EnvironmentArn')
        parsed_app, _ = parse_environment_arn(arn)
        app = parsed_app if parsed_app is not None else arn
        if not app:
            continue
        apps.setdefault(name, set()).add(app)
    return {name: sorted(found) for name, found in apps.items()}


def _print_integration_table(integrations):
    """Emit the NAME / TYPE / UPDATED AT / APPS table to stdout.

    UPDATED AT is when the integration last changed (UpdatedAt, or CreatedAt
    when the service sends none), in the format every other list uses.
    APPS lists the apps each integration connects to, read from
    :data:`_APPS_KEY`. Column widths pad to the widest value, with a
    minimum of the header label.
    """
    if not integrations:
        sys.stdout.write(_EMPTY_STATE_MESSAGE)
        return
    headers = ('NAME', 'TYPE', UPDATED_HEADER, 'APPS')
    rows = []
    for item in integrations:
        name = item.get('IntegrationName', '')
        itype = item.get('IntegrationTypeId', '')
        updated = format_timestamp(updated_time(item))
        apps = item.get(_APPS_KEY) or []
        rows.append((name, itype, updated, ', '.join(apps) or _NO_APPS))

    write_table(sys.stdout, headers, rows)


class IntegrationListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        'List the integrations in your AWS account and Region. Shows '
        'each integration\'s name, type, when it was last updated, and '
        'the apps it is connected to ("-" if none). The type is shown '
        'as its full ID, for example aws:s3:bucket for an s3 '
        'integration. To see which environments of each app use an '
        'integration, run ``aws amplifygen3 integration get --name '
        'NAME``.'
    )
    ARG_TABLE = []

    def _execute(self, parsed_args, parsed_globals):
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        integrations = api.list_integration_configurations()
        integrations = self._with_connected_apps(api, integrations)

        if wants_structured_output(parsed_globals):
            self._display_structured(
                {'integrations': integrations}, parsed_globals
            )
        else:
            _print_integration_table(integrations)
        return 0

    def _with_connected_apps(self, api, integrations):
        """Return copies of ``integrations`` annotated with their apps.

        One ``ListIntegrationConnections`` call for the whole listing
        (account-scoped), not one per integration, so cost stays
        constant as the account grows -- unlike ``network list``'s
        attachment count, which needs one call per connector.

        Returns copies so the caller's summaries are never mutated.
        A failure here propagates rather than rendering an ambiguous
        column -- silently claiming "no apps" would be worse than an
        error.
        """
        apps_by_name = connected_apps_by_integration(
            api.list_integration_connections()
        )
        annotated = []
        for summary in integrations:
            item = dict(summary or {})
            item[_APPS_KEY] = apps_by_name.get(item.get('IntegrationName'), [])
            annotated.append(item)
        return annotated
