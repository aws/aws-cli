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
"""``aws amplifygen3 env`` -- environment management subcommand group.

Wires the five leaf commands (``create``, ``delete``, ``edit``, ``get``,
``list``) under a single group, mirroring
:class:`~awscli.customizations.amplifygen3.deploy.command.DeploymentCommand`
and :class:`~awscli.customizations.amplifygen3.var.command.VarCommand`.
Each leaf lives in its own sibling module to keep its implementation,
arg table, and tests independent.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.env.create import EnvCreateCommand
from awscli.customizations.amplifygen3.env.delete import EnvDeleteCommand
from awscli.customizations.amplifygen3.env.edit import EnvEditCommand
from awscli.customizations.amplifygen3.env.get import EnvGetCommand
from awscli.customizations.amplifygen3.env.list import EnvListCommand


__all__ = [
    'EnvCommand',
    'EnvCreateCommand',
    'EnvDeleteCommand',
    'EnvEditCommand',
    'EnvGetCommand',
    'EnvListCommand',
]


class EnvCommand(AmplifyGroupCommand):
    NAME = 'env'
    DESCRIPTION = 'Manage the named environments attached to an Amplify app.'
    SUBCOMMANDS = [
        {'name': 'create', 'command_class': EnvCreateCommand},
        {'name': 'delete', 'command_class': EnvDeleteCommand},
        {'name': 'edit', 'command_class': EnvEditCommand},
        {'name': 'get', 'command_class': EnvGetCommand},
        {'name': 'list', 'command_class': EnvListCommand},
    ]
