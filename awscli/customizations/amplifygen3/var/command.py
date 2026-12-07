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
"""``aws amplifygen3 var`` -- environment variable management subcommand group.

Wires the six leaf commands (``download``, ``get``, ``list``, ``set``,
``unset``, ``upload``) under a single :class:`BasicCommand` group.
The structure mirrors :class:`~awscli.customizations.amplifygen3.amplify_command.\
AmplifyCommand` and
:class:`~awscli.customizations.amplifygen3.deploy.command.DeploymentCommand`:
``SUBCOMMANDS`` lists each leaf. ``_run_main`` is inherited from
:class:`~awscli.customizations.amplifygen3.base.AmplifyGroupCommand`, which
shows this group's help when no subcommand is given.

The leaf classes live in sibling modules so each leaf's implementation,
arg table, and tests stay independent.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.var.download import VarDownloadCommand
from awscli.customizations.amplifygen3.var.get import VarGetCommand
from awscli.customizations.amplifygen3.var.list import VarListCommand
from awscli.customizations.amplifygen3.var.set import VarSetCommand
from awscli.customizations.amplifygen3.var.unset import VarUnsetCommand
from awscli.customizations.amplifygen3.var.upload import VarUploadCommand


__all__ = [
    'VarCommand',
    'VarDownloadCommand',
    'VarGetCommand',
    'VarListCommand',
    'VarSetCommand',
    'VarUnsetCommand',
    'VarUploadCommand',
]


class VarCommand(AmplifyGroupCommand):
    NAME = 'var'
    DESCRIPTION = (
        'Manage the environment variables of an Amplify app '
        'environment, including secrets. Secret values are never '
        'displayed; they show as ``******``. Use '
        '``aws amplifygen3 var upload`` and '
        '``aws amplifygen3 var download`` to copy variables between an '
        'environment and a local .env file.\n'
        '\n'
        'Variables that come from integrations are managed with '
        '``aws amplifygen3 integration`` and cannot be changed here.'
    )
    SUBCOMMANDS = [
        {'name': 'download', 'command_class': VarDownloadCommand},
        {'name': 'get', 'command_class': VarGetCommand},
        {'name': 'list', 'command_class': VarListCommand},
        {'name': 'set', 'command_class': VarSetCommand},
        {'name': 'unset', 'command_class': VarUnsetCommand},
        {'name': 'upload', 'command_class': VarUploadCommand},
    ]
