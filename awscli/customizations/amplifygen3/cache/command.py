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
"""``aws amplifygen3 cache`` -- ISR cache management subcommand group.

Wires the two leaf commands (``purge``, ``revalidate``) under a single
:class:`BasicCommand` group, mirroring
:class:`~awscli.customizations.amplifygen3.env.command.EnvCommand` and
:class:`~awscli.customizations.amplifygen3.domain.command.DomainCommand`.

``SUBCOMMANDS`` lists each leaf. ``_run_main`` is inherited from
:class:`~awscli.customizations.amplifygen3.base.AmplifyGroupCommand`, which
shows this group's help when no subcommand is given.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.cache.purge import PurgeCommand
from awscli.customizations.amplifygen3.cache.revalidate import (
    RevalidateCommand,
)


__all__ = [
    'CacheCommand',
    'PurgeCommand',
    'RevalidateCommand',
]


class CacheCommand(AmplifyGroupCommand):
    NAME = 'cache'
    DESCRIPTION = (
        "Clear or refresh a deployment's server-side data cache, the "
        'cache behind incremental static regeneration (ISR). Both '
        'commands pick entries by the cache tags your app assigns to '
        'them, for example with Next.js cacheTag.\n'
        '\n'
        '``aws amplifygen3 cache purge`` drops the entries, so the next '
        'request rebuilds them and waits for the result. '
        '``aws amplifygen3 cache revalidate`` marks them stale, so '
        'visitors keep getting the stored content while a fresh copy is '
        'built in the background.'
    )
    SUBCOMMANDS = [
        {'name': 'purge', 'command_class': PurgeCommand},
        {'name': 'revalidate', 'command_class': RevalidateCommand},
    ]
