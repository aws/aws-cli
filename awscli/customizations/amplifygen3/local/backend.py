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
"""``aws amplifygen3 local backend`` -- local counterpart of ``backend``.

``add`` gives an app a backend in the first place. ``seed`` and ``user``
mirror the cloud ``aws amplifygen3 backend seed`` and ``backend user`` paths
for the local stack, so each pairs with its ``local backend`` twin like the
other hybrid commands.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.local.backend_add import (
    LocalBackendAddCommand,
)
from awscli.customizations.amplifygen3.local.seed import LocalSeedCommand
from awscli.customizations.amplifygen3.local.user import (
    LocalBackendUserCommand,
)

__all__ = ['LocalBackendCommand']


class LocalBackendCommand(AmplifyGroupCommand):
    NAME = 'backend'
    DESCRIPTION = (
        "Work with the local stack's backend. "
        '``aws amplifygen3 local backend add`` gives the app in this '
        'directory a backend. ``aws amplifygen3 local backend seed`` runs '
        'seed (data) SQL against it. ``aws amplifygen3 local backend user`` '
        'manages its sign-in users. For a cloud environment, use '
        '``aws amplifygen3 backend``.'
    )
    SUBCOMMANDS = [
        {
            'name': 'add',
            'command_class': LocalBackendAddCommand,
            'summary': "Add a backend to this directory's app.",
        },
        {
            'name': 'seed',
            'command_class': LocalSeedCommand,
            'summary': 'Run seed SQL against the local stack.',
        },
        {
            'name': 'user',
            'command_class': LocalBackendUserCommand,
            'summary': 'Manage the sign-in users of the local stack.',
        },
    ]
