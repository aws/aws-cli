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
"""``aws amplifygen3 backend`` -- cloud backend subcommand group.

Wires the key command (``publishable-key``), the database leaf
(``seed``) and ``gen-types`` under a single group, mirroring
:class:`~awscli.customizations.amplifygen3.cache.command.CacheCommand`.
The key command addresses the branch by an amplifygen3 ``BranchArn``
(:mod:`~awscli.customizations.amplifygen3.backend.utils`). There is no
create counterpart: the service removed
``CreatePublishableKey``. ``seed``
acts directly on the backend database through the branch's Postgres relay,
signed in with an AWS Sign-In token; its local-stack counterpart
lives under ``aws amplifygen3 local``. ``user`` calls the backend's auth
admin API itself, SigV4-signed, since the service has no user
operations (:mod:`~awscli.customizations.amplifygen3.backend._auth_admin`).
"""

from awscli.customizations.amplifygen3.backend.gen_types import (
    BackendGenTypesCommand,
)
from awscli.customizations.amplifygen3.backend.info import BackendInfoCommand
from awscli.customizations.amplifygen3.backend.lifecycle import (
    BackendResumeCommand,
)
from awscli.customizations.amplifygen3.backend.publishable_key import (
    PublishableKeyCommand,
)
from awscli.customizations.amplifygen3.backend.restore import (
    BackendRestoreCommand,
    BackendRestoreWindowCommand,
)
from awscli.customizations.amplifygen3.backend.seed import BackendSeedCommand
from awscli.customizations.amplifygen3.backend.user import BackendUserCommand
from awscli.customizations.amplifygen3.base import AmplifyGroupCommand

__all__ = [
    'BackendCommand',
    'BackendInfoCommand',
    'BackendRestoreCommand',
    'BackendRestoreWindowCommand',
    'BackendResumeCommand',
    'BackendSeedCommand',
    'BackendUserCommand',
    'PublishableKeyCommand',
]


class BackendCommand(AmplifyGroupCommand):
    NAME = 'backend'
    DESCRIPTION = (
        "Manage the app's cloud backend. Use ``info`` to print an "
        "environment's backend URL and publishable key, "
        '``publishable-key`` to list, '
        'read or revoke the client-safe anonymous-role keys of an '
        "environment's backend branch, "
        "``user`` to create, list, get, edit or delete its sign-in users, "
        "``seed`` to run seed (data) SQL against the backend database, and "
        '``gen-types`` to emit TypeScript types from its schema.\n'
        '\n'
        'For recovery, ``resume`` brings a paused backend back, and '
        '``restore-window`` and ``restore`` recover the production '
        "branch's data to a point in time, into a new branch. To work "
        'with the database directly use ``aws amplifygen3 db``; to list '
        'migrations use ``aws amplifygen3 migration``.'
    )
    SUBCOMMANDS = [
        {
            'name': 'info',
            'command_class': BackendInfoCommand,
            'summary': "Print an environment's backend URL and publishable key.",
        },
        {
            'name': 'publishable-key',
            'command_class': PublishableKeyCommand,
            'summary': (
                'List, get or revoke publishable (anonymous-role) keys.'
            ),
        },
        {
            'name': 'user',
            'command_class': BackendUserCommand,
            'summary': (
                'Create, list, get, edit or delete the sign-in users of a branch.'
            ),
        },
        {
            'name': 'seed',
            'command_class': BackendSeedCommand,
            'summary': 'Run seed SQL against a cloud backend database.',
        },
        {
            'name': 'gen-types',
            'command_class': BackendGenTypesCommand,
            'summary': 'Emit TypeScript types from the backend schema.',
        },
        {
            'name': 'resume',
            'command_class': BackendResumeCommand,
            'summary': "Resume the app's paused backend.",
        },
        {
            'name': 'restore-window',
            'command_class': BackendRestoreWindowCommand,
            'summary': 'Show the production branch\'s restorable range.',
        },
        {
            'name': 'restore',
            'command_class': BackendRestoreCommand,
            'summary': 'Restore production to a point in time, into a new '
            'branch.',
        },
    ]
