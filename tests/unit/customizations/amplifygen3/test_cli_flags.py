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
"""``amplifygen3 --help`` through the CLI driver.

The standalone ``amplifygen3`` launcher runs ``aws amplifygen3 <args>``, so
these call ``CLIDriver.main(['amplifygen3', ...])`` the way it does.
"""

import os
import tempfile

from awscli.alias import AliasLoader
from awscli.testutils import BaseAWSHelpOutputTest, capture_output, unittest


def _commands(command, path=()):
    """``(path, command)`` for ``command`` and every command under it,
    aliases included."""
    yield path, command
    for name, subcommand in command.subcommand_table.items():
        yield from _commands(subcommand, path + (name,))


class TestVersionAndHelpFlags(BaseAWSHelpOutputTest):
    # Few methods: each setUp builds a CLI driver, and the suite keeps the
    # number of drivers low (see TestAmplifyDomainHelpDiscovery).

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        # Don't read the user's alias file: a local alias could shadow the
        # command and affect these tests.
        self.driver.alias_loader = AliasLoader(os.path.join(self.tmp, 'alias'))

    def _main(self, *args):
        """The exit status and captured output of ``aws <args>``."""
        self.renderer.rendered_contents = ''
        with capture_output() as output:
            rc = self.driver.main(list(args))
        # A help page returns None, which ``sys.exit`` turns into 0.
        return 0 if rc is None else rc, output

    def _help_page(self, *path):
        rc, output = self._main('amplifygen3', *path, 'help')
        self.assertEqual((rc, output.stderr.getvalue()), (0, ''))
        self.assertTrue(self.renderer.rendered_contents)
        return self.renderer.rendered_contents

    def assert_shows_help_page(self, args, page):
        rc, output = self._main('amplifygen3', *args)
        self.assertEqual((rc, output.stderr.getvalue()), (0, ''))
        self.assertEqual(self.renderer.rendered_contents, page)

    def test_every_command_answers_help_flag_with_its_help_page(self):
        root = self.driver._get_command_table()['amplifygen3']
        for path, _ in _commands(root):
            with self.subTest(command=' '.join(('amplifygen3',) + path)):
                self.assert_shows_help_page(
                    (*path, '--help'), self._help_page(*path)
                )

    def test_help_flag_beside_other_arguments(self):
        cases = [
            (('--help',), ()),
            (('local', '--help'), ('local',)),
            (('local', 'run', '--port', '3000', '--help'), ('local', 'run')),
            (('local', '--help', 'run'), ('local', 'run')),
            # ``key`` is required: help comes before argument checks.
            (('var', 'get', '--help'), ('var', 'get')),
            (('logs', '--help'), ('logs',)),
            # logs hands its own flags to its default subcommand, get.
            (('logs', '-e', 'prod', '--help'), ('logs', 'get')),
        ]
        for args, path in cases:
            with self.subTest(args=' '.join(args)):
                self.assert_shows_help_page(args, self._help_page(*path))
        # A misspelled command keeps the CLI's suggestion.
        rc, output = self._main('amplifygen3', 'lcoal', '--help')
        self.assertEqual(rc, 252)
        self.assertIn("invalid choice 'lcoal'", output.stderr.getvalue())
        self.assertIn('Maybe you meant', output.stderr.getvalue())
        self.assertEqual(self.renderer.rendered_contents, '')


if __name__ == '__main__':
    unittest.main()
