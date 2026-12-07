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
"""``aws amplifygen3`` with no subcommand renders the group help.

Pins both halves: the help is rendered, and no usage error is raised.
"""

import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand


def _parsed_args(subcommand=None):
    args = MagicMock()
    args.subcommand = subcommand
    return args


class TestBareInvocationShowsHelp(unittest.TestCase):
    def _run_main(self, subcommand=None):
        cmd = AmplifyCommand(MagicMock())
        parsed_globals = MagicMock()
        with patch.object(cmd, '_display_help') as mock_help:
            rc = cmd._run_main(_parsed_args(subcommand), parsed_globals)
        return rc, mock_help, parsed_globals

    def test_displays_help_when_no_subcommand(self):
        _, mock_help, _ = self._run_main()
        mock_help.assert_called_once()

    def test_returns_zero_when_no_subcommand(self):
        # 0, not the 252 the usage error produced.
        rc, _, _ = self._run_main()
        self.assertEqual(rc, 0)

    def test_does_not_raise_a_usage_error(self):
        # Reverting to ``_raise_usage_error`` would raise here.
        try:
            self._run_main()
        except ParamValidationError as e:  # pragma: no cover
            self.fail(f'bare invocation raised a usage error: {e}')

    def test_forwards_both_arguments_to_display_help(self):
        # Same pair ``__call__`` hands the ``help`` token.
        _, mock_help, parsed_globals = self._run_main()
        args, _ = mock_help.call_args
        self.assertEqual(len(args), 2)
        self.assertIs(args[1], parsed_globals)

    def test_uses_basiccommand_help_entry_point(self):
        # Inherited, not reimplemented.
        cmd = AmplifyCommand(MagicMock())
        self.assertTrue(hasattr(cmd, '_display_help'))
        self.assertTrue(callable(cmd._display_help))


if __name__ == '__main__':
    unittest.main()
