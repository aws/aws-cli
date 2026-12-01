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
import sys
from collections import OrderedDict

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.output import (
    UPDATED_HEADER,
    updated_time,
    wants_structured_output,
    write_table,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)


# Printed instead of the table when the account and region have no apps,
# as ``network list`` does. RC stays 0: an empty account is not an error.
_EMPTY_STATE_MESSAGE = (
    'No apps found in this account and region.\n'
    "Create one with 'aws amplifygen3 create'.\n"
)


def _print_app_table(apps):
    if not apps:
        sys.stdout.write(_EMPTY_STATE_MESSAGE)
        return
    headers = ('NAME', UPDATED_HEADER)
    rows = []
    for item in apps:
        name = item.get('AppName', '')
        # ``UpdatedAt`` is optional on the wire (``AppSummary`` requires
        # only AppName / AppArn / CreatedAt); ``updated_time`` falls back
        # to the creation time, when a never-modified app last changed.
        updated = format_timestamp(updated_time(item))
        rows.append((name, updated))

    write_table(sys.stdout, headers, rows)


class ListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        'List the Amplify apps in your account, with the time each one '
        'was last updated. To see the details of one, run '
        '``aws amplifygen3 app get --app NAME``.'
    )

    def _build_arg_table(self):
        return OrderedDict()

    def _execute(self, parsed_args, parsed_globals):
        return self._list(parsed_args, parsed_globals)

    def _list(self, parsed_args, parsed_globals):
        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        apps = api.list_apps()

        if wants_structured_output(parsed_globals):
            self._display_structured({'apps': apps}, parsed_globals)
            return 0

        _print_app_table(apps)
        return 0
