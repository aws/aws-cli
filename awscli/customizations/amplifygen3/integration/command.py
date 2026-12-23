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
"""AmplifyGen3 integration configuration subcommands.

Subcommand group under ``aws amplifygen3 integration`` (aliased as
``integ``) wrapping the integration service operations exposed on
AmplifyApiClient: list, get, delete, edit, connect, disconnect.
``connect`` is the single entry point for putting an integration in
place: pass the type as a subcommand to register an existing resource
with ``--id`` / ``--arn``, and omit the type to wire an integration
that already exists.

The per-command implementations live in sibling modules:

* :mod:`awscli.customizations.amplifygen3.integration.list`
* :mod:`awscli.customizations.amplifygen3.integration.get`
* :mod:`awscli.customizations.amplifygen3.integration.delete`
* :mod:`awscli.customizations.amplifygen3.integration.edit`
* :mod:`awscli.customizations.amplifygen3.integration.connect`
* :mod:`awscli.customizations.amplifygen3.integration.disconnect`

Shared helpers live in
:mod:`awscli.customizations.amplifygen3.integration.utils`.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.integration.connect import (
    IntegrationConnectCommand,
)
from awscli.customizations.amplifygen3.integration.delete import (
    IntegrationDeleteCommand,
)
from awscli.customizations.amplifygen3.integration.disconnect import (
    IntegrationDisconnectCommand,
)
from awscli.customizations.amplifygen3.integration.edit import (
    IntegrationEditCommand,
)
from awscli.customizations.amplifygen3.integration.get import (
    IntegrationGetCommand,
)
from awscli.customizations.amplifygen3.integration.list import (
    IntegrationListCommand,
)


__all__ = [
    'IntegrationConnectCommand',
    'IntegrationDeleteCommand',
    'IntegrationDisconnectCommand',
    'IntegrationEditCommand',
    'IntegrationGetCommand',
    'IntegrationListCommand',
    'AmplifyIntegrationCommand',
]


class AmplifyIntegrationCommand(AmplifyGroupCommand):
    NAME = 'integration'
    DESCRIPTION = (
        'Manage integrations. An integration gives your app the details '
        'it needs to use a resource, such as an S3 bucket, an Aurora '
        'DSQL cluster, or Amazon Bedrock models, by passing them to the '
        'app as environment variables when it is deployed. For s3, '
        'dsql, and bedrock integrations, the app\'s IAM role is also '
        'allowed to use the resource. Integrations belong to your AWS '
        'account and Region, so one integration can be connected to '
        'environments in several apps.\n'
        '\n'
        'Start with ``aws amplifygen3 integration connect``: pass a '
        'type, such as s3, to register a resource that already exists '
        'and connect it to an environment. Run ``aws amplifygen3 '
        'integration connect TYPE help`` to see the flags for a type. '
        'Run ``aws amplifygen3 integration get --name NAME`` to see the '
        'environment variables an integration passes to your app.\n'
        '\n'
        'Also available as ``aws amplifygen3 integ``.'
    )
    SUBCOMMANDS = [
        {'name': 'list', 'command_class': IntegrationListCommand},
        {'name': 'get', 'command_class': IntegrationGetCommand},
        {'name': 'edit', 'command_class': IntegrationEditCommand},
        {'name': 'delete', 'command_class': IntegrationDeleteCommand},
        {'name': 'connect', 'command_class': IntegrationConnectCommand},
        {'name': 'disconnect', 'command_class': IntegrationDisconnectCommand},
    ]
