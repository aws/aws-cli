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
from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.app.create import CreateCommand
from awscli.customizations.amplifygen3.app.delete import DeleteCommand
from awscli.customizations.amplifygen3.app.edit import EditCommand
from awscli.customizations.amplifygen3.app.get import GetCommand
from awscli.customizations.amplifygen3.app.list import ListCommand


class AppCommand(AmplifyGroupCommand):
    NAME = 'app'
    DESCRIPTION = 'Commands for managing Amplify apps.'
    SUBCOMMANDS = [
        {'name': 'create', 'command_class': CreateCommand},
        {'name': 'edit', 'command_class': EditCommand},
        {'name': 'delete', 'command_class': DeleteCommand},
        {'name': 'get', 'command_class': GetCommand},
        {'name': 'list', 'command_class': ListCommand},
    ]
