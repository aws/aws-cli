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
"""``aws amplifygen3 integration get`` — show a single integration's detail."""

import sys

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.integration.type_plugins import REGISTRY
from awscli.customizations.amplifygen3.integration.utils import (
    _build_name_arg_table,
    _resolve_local_app_name,
    print_integration_detail,
)
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.resource_tags import (
    TAGS_MEMBER,
    build_include_tags_argument,
    read_tags,
    tag_block,
    wants_tags,
)


class IntegrationGetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Show one integration: its type, when it was created, the '
        'resource it points to, the environment variables it passes '
        'to your app (with the deployed name when a prefix renames '
        'one), and the environments of each app it is connected to.'
    )
    ARG_TABLE = [
        {
            'name': 'name',
            'help_text': ('Name of the integration to show. Shorthand: -n.'),
            'required': True,
        },
    ]

    def _build_arg_table(self):
        # Swap the default ``name`` binding for _ShortAliasArgument
        # so argparse recognizes both ``--name`` and ``-n``.
        arg_table = _build_name_arg_table(
            help_text=self.ARG_TABLE[0]['help_text'],
        )
        arg_table['include-tags'] = build_include_tags_argument(
            'integration',
            note=(
                'These are the tags on the integration, not on the resource '
                'it points to, such as an S3 bucket.'
            ),
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        config = api.get_integration_configuration(parsed_args.name)
        if config is None:
            raise AmplifyResourceNotFoundError(
                f"Integration '{parsed_args.name}' not found."
            )

        connections = api.list_integration_connections(
            integration_arn=config['IntegrationArn'],
        )
        tags = None
        if wants_tags(parsed_args):
            tags = read_tags(
                api,
                config.get('IntegrationArn'),
                f"integration '{parsed_args.name}'",
            )

        if wants_structured_output(parsed_globals):
            config.pop("ResponseMetadata", None)
            out = dict(config)
            if tags is not None:
                out[TAGS_MEMBER] = tags
            out['Connections'] = connections
            self._display_structured(out, parsed_globals)
        else:
            plugin = REGISTRY.get(config['IntegrationTypeId'])
            print_integration_detail(
                config,
                connections,
                local_app=_resolve_local_app_name(),
                plugin=plugin,
            )
            if tags is not None:
                sys.stdout.write('\n' + tag_block(tags, 'Tags:'))
        return 0
