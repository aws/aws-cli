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
"""Guard against command args that the global parser swallows.

The top-level ``aws`` parser runs first with argparse prefix matching, so any
command arg whose ``--name`` equals or is a prefix of a global option (``--out``
-> ``--output``, ``--end`` -> ``--endpoint-url``) never reaches the command.
"""

import importlib
import inspect
import json
import os
import pkgutil
import unittest

import awscli
import awscli.customizations.amplifygen3 as amplifygen3
from awscli.customizations.commands import BasicCommand

# Known collisions awaiting a rename; do not add to this list.
_KNOWN = {('awscli.customizations.amplifygen3.logs.get', 'end')}


def _global_options():
    path = os.path.join(os.path.dirname(awscli.__file__), 'data', 'cli.json')
    with open(path) as f:
        return list(json.load(f)['options'])


def _command_classes():
    for info in pkgutil.walk_packages(
        amplifygen3.__path__, amplifygen3.__name__ + '.'
    ):
        module = importlib.import_module(info.name)
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if (
                issubclass(obj, BasicCommand)
                and obj.__module__ == module.__name__
            ):
                yield obj


class TestNoGlobalArgCollisions(unittest.TestCase):
    def test_no_arg_is_prefix_of_a_global_option(self):
        globals_ = _global_options()
        collisions = []
        for cls in _command_classes():
            for arg in getattr(cls, 'ARG_TABLE', None) or []:
                name = arg['name']
                if arg.get('positional_arg'):
                    continue
                if (cls.__module__, name) in _KNOWN:
                    continue
                hits = [g for g in globals_ if g.startswith(name)]
                if hits:
                    collisions.append(
                        f'{cls.__module__}.{cls.__name__}: --{name} -> '
                        + ', '.join(f'--{g}' for g in hits)
                    )
        self.assertEqual(collisions, [], '\n'.join(collisions))
