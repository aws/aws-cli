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
"""``aws amplifygen3 domain`` -- custom-domain management subcommand group.

Wires the six leaf commands (``add``, ``edit``, ``get``, ``list``,
``remove``, ``verify``) under a single group, mirroring
:class:`~awscli.customizations.amplifygen3.env.command.EnvCommand`.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.domain.add import DomainAddCommand
from awscli.customizations.amplifygen3.domain.edit import DomainEditCommand
from awscli.customizations.amplifygen3.domain.get import DomainGetCommand
from awscli.customizations.amplifygen3.domain.list import DomainListCommand
from awscli.customizations.amplifygen3.domain.remove import DomainRemoveCommand
from awscli.customizations.amplifygen3.domain.verify import DomainVerifyCommand


__all__ = [
    'DomainCommand',
    'DomainAddCommand',
    'DomainEditCommand',
    'DomainGetCommand',
    'DomainListCommand',
    'DomainRemoveCommand',
    'DomainVerifyCommand',
]


class DomainCommand(AmplifyGroupCommand):
    NAME = 'domain'
    DESCRIPTION = (
        'Manage the custom domains of an Amplify app. A custom domain, '
        'such as www.example.com, either serves one of the app\'s '
        'environments or redirects to another domain of the app.\n'
        '\n'
        'Add a domain with ``aws amplifygen3 domain add`` and set up the '
        'DNS records it prints, unless Route 53 creates them for you. '
        'Then check that the domain is active with '
        '``aws amplifygen3 domain verify``.'
    )
    SUBCOMMANDS = [
        {'name': 'add', 'command_class': DomainAddCommand},
        {'name': 'edit', 'command_class': DomainEditCommand},
        {'name': 'get', 'command_class': DomainGetCommand},
        {'name': 'list', 'command_class': DomainListCommand},
        {'name': 'remove', 'command_class': DomainRemoveCommand},
        {'name': 'verify', 'command_class': DomainVerifyCommand},
    ]
