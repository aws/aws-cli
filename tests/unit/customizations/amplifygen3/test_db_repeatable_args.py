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
"""Repeatable ``db`` options (``--schema``, ``--exclude``, ``--table``) reach
the flows as lists.

argparse collects ``action: append`` into a list; a scalar-string
``argument_model`` would make BasicCommand reject it ("Invalid type for
parameter input ... valid types: str") before the command ran.
"""

import unittest
from unittest.mock import MagicMock

import awscli.customizations.amplifygen3.amplify_command  # noqa: F401 (import order)
from awscli.customizations.amplifygen3.backend.db.dump import (
    BackendDbDumpCommand,
)
from awscli.customizations.amplifygen3.backend.db.lint import (
    BackendDbLintCommand,
)
from awscli.customizations.amplifygen3.backend_core import db_commands_core
from awscli.customizations.amplifygen3.local.db.dump import LocalDbDumpCommand
from awscli.customizations.amplifygen3.local.db.lint import LocalDbLintCommand

REPEATABLE = {
    LocalDbDumpCommand: ('schema', 'exclude', 'table'),
    BackendDbDumpCommand: ('schema', 'exclude', 'table'),
    LocalDbLintCommand: ('schema',),
    BackendDbLintCommand: ('schema',),
}


class TestRepeatableDbArgs(unittest.TestCase):
    def test_repeatable_args_skip_scalar_schema_validation(self):
        for command_cls, names in REPEATABLE.items():
            arg_table = command_cls(MagicMock()).arg_table
            for name in names:
                with self.subTest(command=command_cls.__name__, arg=name):
                    self.assertIsNone(arg_table[name].argument_model)

    def test_scalar_args_keep_their_model(self):
        arg_table = LocalDbDumpCommand(MagicMock()).arg_table
        self.assertIsNotNone(arg_table['output-file'].argument_model)

    def test_helper_only_touches_append_args(self):
        append_arg = MagicMock(_action='append', argument_model=object())
        scalar_model = object()
        scalar_arg = MagicMock(_action=None, argument_model=scalar_model)
        db_commands_core.allow_repeatable_args(
            {'a': append_arg, 's': scalar_arg}
        )
        self.assertIsNone(append_arg.argument_model)
        self.assertIs(scalar_arg.argument_model, scalar_model)


if __name__ == '__main__':
    unittest.main()
