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
from awscli.customizations.amplifygen3.amplify_command import (
    AmplifyCommand,
    register_amplify_command,
)
from awscli.handlers_registry import PLUGIN_REGISTRY


class _RecordingEmitter:
    def __init__(self):
        self.registered = []

    def register(self, event_name, handler, **kwargs):
        self.registered.append((event_name, handler))


class _ModeledCommand:
    name = 'amplifygen3'


def _build_main_table(command_table):
    emitter = _RecordingEmitter()
    register_amplify_command(emitter)
    [(event_name, handler)] = emitter.registered
    assert event_name == 'building-command-table.main'
    handler(command_table=command_table, session=None)
    return command_table


def test_listed_with_the_other_top_level_commands():
    # The installer build bundles the modules listed here, so a top-level
    # command without an entry is missing from the frozen aws executable.
    assert (
        'awscli.customizations.amplifygen3.amplify_command',
        'register_amplify_command',
    ) in PLUGIN_REGISTRY['building-command-table.main']


def test_moves_the_modeled_api_and_adds_the_command():
    modeled = _ModeledCommand()

    table = _build_main_table({'amplifygen3': modeled})

    assert sorted(table) == ['amplifygen3', 'amplifygen3-api']
    assert table['amplifygen3-api'] is modeled
    assert modeled.name == 'amplifygen3-api'
    assert isinstance(table['amplifygen3'], AmplifyCommand)


def test_adds_the_command_without_the_modeled_api():
    table = _build_main_table({})

    assert list(table) == ['amplifygen3']
    assert isinstance(table['amplifygen3'], AmplifyCommand)
