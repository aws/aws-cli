# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from awscli.customizations.assistant.ask import AskCommand
from awscli.customizations.assistant.chat import ChatCommand
from awscli.customizations.assistant.client import SERVICE_NAME


def register_assistant_commands(event_handlers):
    event_handlers.register(
        'building-command-table.main', _add_assistant_commands
    )


def _add_assistant_commands(command_table, session, **kwargs):
    command_table.pop(SERVICE_NAME, None)
    AskCommand.add_command(command_table, session, **kwargs)
    ChatCommand.add_command(command_table, session, **kwargs)
