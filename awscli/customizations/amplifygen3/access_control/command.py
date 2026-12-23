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
"""AmplifyGen3 access-control subcommands.

Subcommand group under ``aws amplifygen3 access-control`` (aliased as
``ac``) wrapping the five access-control operations: enable, disable,
edit, get, and list. The app-level identity provider is configured
here via ``edit`` with no ``--env``; per-environment gating is managed
with ``enable``/``disable``/``edit --env``. Enabling access control on an
environment requires an app-level identity provider to be configured
first.

The per-command implementations live in sibling modules:

* :mod:`awscli.customizations.amplifygen3.access_control.enable`
* :mod:`awscli.customizations.amplifygen3.access_control.disable`
* :mod:`awscli.customizations.amplifygen3.access_control.edit`
* :mod:`awscli.customizations.amplifygen3.access_control.get`
* :mod:`awscli.customizations.amplifygen3.access_control.list`

Shared helpers live in
:mod:`awscli.customizations.amplifygen3.access_control.utils`.
"""

from awscli.customizations.amplifygen3.access_control.disable import (
    DisableCommand,
)
from awscli.customizations.amplifygen3.access_control.edit import EditCommand
from awscli.customizations.amplifygen3.access_control.enable import (
    EnableCommand,
)
from awscli.customizations.amplifygen3.access_control.get import GetCommand
from awscli.customizations.amplifygen3.access_control.list import ListCommand
from awscli.customizations.amplifygen3.base import AmplifyGroupCommand

__all__ = [
    'AccessControlCommand',
    'DisableCommand',
    'EditCommand',
    'EnableCommand',
    'GetCommand',
    'ListCommand',
]


class AccessControlCommand(AmplifyGroupCommand):
    NAME = 'access-control'
    DESCRIPTION = (
        'Control who can open the deployments of an Amplify app. When an '
        'environment has access control on, visitors must sign in '
        'through the app\'s identity provider, either IAM Identity '
        'Center or an OIDC provider, before they can see the site.\n'
        '\n'
        'First set up the identity provider with '
        '``aws amplifygen3 access-control edit --type <team|oidc>``. Then '
        'turn access control on or off for each environment with '
        '``aws amplifygen3 access-control enable`` and '
        '``aws amplifygen3 access-control disable``, and change who is '
        'allowed in with ``aws amplifygen3 access-control edit --scope`` '
        'or ``--rule``. enable and edit act on the preview environment '
        'unless you pass -e; disable needs -e.\n'
        '\n'
        'Also available as ``aws amplifygen3 ac``.'
    )
    SUBCOMMANDS = [
        {'name': 'enable', 'command_class': EnableCommand},
        {'name': 'disable', 'command_class': DisableCommand},
        {'name': 'edit', 'command_class': EditCommand},
        {'name': 'get', 'command_class': GetCommand},
        {'name': 'list', 'command_class': ListCommand},
    ]
