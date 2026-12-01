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
"""``aws amplifygen3 network`` -- egress network connector subcommand
group.

Wires the seven leaf commands (``create``, ``edit``, ``connect``,
``disconnect``, ``delete``, ``get``, ``list``) under a single
:class:`BasicCommand` group.

The structure mirrors
:class:`~awscli.customizations.amplifygen3.env.command.EnvCommand`:
``SUBCOMMANDS`` lists each leaf. ``_run_main`` is inherited from
:class:`~awscli.customizations.amplifygen3.base.AmplifyGroupCommand`, which
shows this group's help when no subcommand is given.

Unlike ``env``, the leaf classes are imported lazily via the
``SUBCOMMANDS`` property rather than at module import time.  The
framework resolves each entry's ``command_class`` only when the group is
invoked or its help is built (see
:meth:`~awscli.customizations.commands.BasicCommand._build_subcommand_table`
and ``create_help_command_table``), so deferring the imports keeps this
module importable while the leaf modules are added incrementally, and
requires no change once they all exist.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand


__all__ = [
    'NetworkCommand',
]


class NetworkCommand(AmplifyGroupCommand):
    NAME = 'network'
    DESCRIPTION = (
        'Manage network connectors. A network connector sends an Amplify '
        'app\'s outbound traffic through your own VPC, so the app can '
        'reach private resources such as a database. Connectors belong to '
        'your AWS account and Region; attach one to an app environment '
        'with ``aws amplifygen3 network connect``.\n'
        '\n'
        'The connector name and VPC are immutable -- delete the connector '
        'and recreate it to change either; ``aws amplifygen3 network '
        'edit`` changes only its subnets and security groups. Changes '
        'apply on the next deploy of each affected environment; '
        'deployments already running are unaffected.'
    )

    @property
    def SUBCOMMANDS(self):
        from awscli.customizations.amplifygen3.network.connect import (
            NetworkConnectCommand,
        )
        from awscli.customizations.amplifygen3.network.create import (
            NetworkCreateCommand,
        )
        from awscli.customizations.amplifygen3.network.delete import (
            NetworkDeleteCommand,
        )
        from awscli.customizations.amplifygen3.network.disconnect import (
            NetworkDisconnectCommand,
        )
        from awscli.customizations.amplifygen3.network.edit import (
            NetworkEditCommand,
        )
        from awscli.customizations.amplifygen3.network.get import (
            NetworkGetCommand,
        )
        from awscli.customizations.amplifygen3.network.list import (
            NetworkListCommand,
        )

        return [
            {'name': 'create', 'command_class': NetworkCreateCommand},
            {'name': 'edit', 'command_class': NetworkEditCommand},
            {'name': 'connect', 'command_class': NetworkConnectCommand},
            {'name': 'disconnect', 'command_class': NetworkDisconnectCommand},
            {'name': 'delete', 'command_class': NetworkDeleteCommand},
            {'name': 'get', 'command_class': NetworkGetCommand},
            {'name': 'list', 'command_class': NetworkListCommand},
        ]
