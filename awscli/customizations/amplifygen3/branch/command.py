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
"""``aws amplifygen3 branch`` -- branch subcommand group.

Wires the three leaf commands (``delete``, ``get``, ``list``) under one
group, mirroring :class:`~awscli.customizations.amplifygen3.env.command.EnvCommand`.
There is no ``create``: Amplify creates and names branches, and the
service exposes only read, list and delete.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.branch.delete import (
    BranchDeleteCommand,
)
from awscli.customizations.amplifygen3.branch.get import BranchGetCommand
from awscli.customizations.amplifygen3.branch.list import BranchListCommand


__all__ = [
    'BranchCommand',
    'BranchDeleteCommand',
    'BranchGetCommand',
    'BranchListCommand',
]


class BranchCommand(AmplifyGroupCommand):
    NAME = 'branch'
    DESCRIPTION = (
        "Inspect and delete the branches of an app environment's "
        'backend. A branch holds its own copy of the backend data.\n'
        '\n'
        'Amplify names and creates branches, so there is no '
        '``create``. A deployment runs against the branch Amplify picks '
        'for it, and Amplify creates that branch the first time a '
        'deployment needs it: ``production`` in the production '
        'environment, and in any other environment ``source-upload`` '
        'for a source upload (every ``deploy`` from this CLI) and, for a '
        'git push, the sanitized git branch name of the push. '
        '``deploy --branch-arn`` deploys against a branch that already '
        'exists instead. Use ``list`` to see them, ``get`` for one '
        "branch's detail and backend URL, and ``delete`` to remove a "
        'branch and its data.'
    )
    SUBCOMMANDS = [
        {
            'name': 'delete',
            'command_class': BranchDeleteCommand,
            'summary': 'Delete a branch and its data.',
        },
        {
            'name': 'get',
            'command_class': BranchGetCommand,
            'summary': 'Show one branch.',
        },
        {
            'name': 'list',
            'command_class': BranchListCommand,
            'summary': "List an environment's branches.",
        },
    ]
