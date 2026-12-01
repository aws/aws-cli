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
import json
import os
import tempfile
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.config import AmplifyConfigWriter
from awscli.customizations.amplifygen3.local import backend_add as add_mod
from awscli.customizations.amplifygen3.local import init as init_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)


class Args:
    """The parsed args of ``local backend add``: --config and --skip-install.

    Deliberately carries nothing else, so the test proves ``cmd_init`` reads
    the flags it needs with ``getattr`` defaults rather than relying on the
    richer namespace ``local init`` hands it.
    """

    def __init__(self, config='amplify.jsonc', skip_install=True):
        self.config = config
        self.skip_install = skip_install


class _TmpCwd(unittest.TestCase):
    def setUp(self):
        self.out = Output(json_mode=True)
        # addCleanup is LIFO: register dir removal first so the cwd restore
        # runs before it and the process never sits in a deleted directory.
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        self.tmpdir = tmp.name

    def _init(self, **kwargs):
        """Run a real ``local init`` so the app exists, as a user would."""
        args = MagicMock()
        args.app = kwargs.get('app', 'demo')
        args.type = kwargs.get('type')
        args.config = kwargs.get('config', 'amplify.jsonc')
        args.force = False
        args.skip_install = True
        init_mod.cmd_init(args, Output(json_mode=True))

    def _active(self, config='amplify.jsonc'):
        """The ACTIVE blocks of the config: the reader strips the commented
        ones, so a ``backend`` key here means the block is really enabled."""
        return AmplifyConfigWriter(os.path.join(self.tmpdir, config)).read()


class TestABackendIsAddedToAnAppThatExists(_TmpCwd):
    def test_the_commented_out_backend_block_becomes_active(self):
        self._init()
        self.assertNotIn('backend', self._active())
        with patch('sys.stdout', new_callable=StringIO):
            add_mod.cmd_backend_add(Args(), self.out)
        self.assertIn('backend', self._active())

    def test_the_local_backend_is_scaffolded(self):
        self._init()
        with patch('sys.stdout', new_callable=StringIO):
            add_mod.cmd_backend_add(Args(), self.out)
        for name in ('migrations', '.secrets', 'amplify.local.json'):
            self.assertTrue(
                os.path.exists(os.path.join(self.tmpdir, name)),
                f'{name} was not scaffolded',
            )

    def test_it_runs_init_as_fullstack_and_renames_the_success_line(self):
        self._init()
        # Patched on the add module: it imported the function by value, so
        # patching it on the init module would leave the real one in place.
        with patch.object(add_mod, 'cmd_init') as cmd_init:
            add_mod.cmd_backend_add(Args(), self.out)
        args, kwargs = cmd_init.call_args
        self.assertEqual(args[0].type, init_mod.TYPE_FULLSTACK)
        # "Initialized fullstack app" would misdescribe adding a backend.
        self.assertNotIn('Initialized', kwargs['headline'])
        self.assertIn('backend', kwargs['headline'])

    def test_running_it_twice_keeps_the_backend_and_succeeds(self):
        self._init()
        with patch('sys.stdout', new_callable=StringIO):
            add_mod.cmd_backend_add(Args(), self.out)
            first = self._active()
            add_mod.cmd_backend_add(Args(), self.out)
        self.assertIn('backend', self._active())
        self.assertEqual(self._active(), first)

    def test_an_app_that_was_already_fullstack_keeps_its_backend_edits(self):
        # The block is content, not just a flag: adding a backend to an app
        # that has one must not reset what the user put in it.
        self._init(type=init_mod.TYPE_FULLSTACK)
        path = os.path.join(self.tmpdir, 'amplify.jsonc')
        data = AmplifyConfigWriter(path).read()
        data['backend'] = {'auth': {'emailAndPassword': {'enabled': True}}}
        AmplifyConfigWriter(path).write(data)
        with patch('sys.stdout', new_callable=StringIO):
            add_mod.cmd_backend_add(Args(), self.out)
        self.assertEqual(
            self._active()['backend'],
            {'auth': {'emailAndPassword': {'enabled': True}}},
        )

    def test_a_nested_config_is_honored(self):
        os.mkdir(os.path.join(self.tmpdir, 'nested'))
        self._init(config='nested/amplify.jsonc')
        with patch('sys.stdout', new_callable=StringIO):
            add_mod.cmd_backend_add(
                Args(config='nested/amplify.jsonc'), self.out
            )
        self.assertIn('backend', self._active('nested/amplify.jsonc'))
        # The scaffold lands beside the config it belongs to, not in cwd.
        self.assertTrue(
            os.path.exists(os.path.join(self.tmpdir, 'nested', 'migrations'))
        )
        self.assertFalse(
            os.path.exists(os.path.join(self.tmpdir, 'migrations'))
        )


class TestItRefusesWhenThereIsNoAppYet(_TmpCwd):
    """A backend is added TO an app. ``init`` would happily create
    amplify.jsonc from nothing, which would turn "add a backend" into
    "initialize an app", so an absent config is refused instead."""

    def _refused(self, args=None):
        stderr = StringIO()
        with (
            patch('sys.stderr', stderr),
            self.assertRaises(LocalCommandExit) as ctx,
        ):
            add_mod.cmd_backend_add(args or Args(), self.out)
        return ctx.exception.code, json.loads(stderr.getvalue())

    def test_it_fails_and_says_to_run_local_init_first(self):
        code, payload = self._refused()
        self.assertEqual(code, 253)
        self.assertIs(payload['ok'], False)
        self.assertEqual(payload['error']['kind'], 'not_initialized')
        self.assertIn('amplify.jsonc', payload['error']['message'])
        self.assertIn(
            "Run 'aws amplifygen3 local init --type fullstack' first",
            payload['error']['resolution'],
        )

    def test_it_creates_nothing(self):
        # The whole point of the guard: no config, no scaffold, no app.
        self._refused()
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_init_is_never_reached(self):
        with (
            patch.object(add_mod, 'cmd_init') as cmd_init,
            patch('sys.stderr', new_callable=StringIO),
            self.assertRaises(LocalCommandExit),
        ):
            add_mod.cmd_backend_add(Args(), self.out)
        cmd_init.assert_not_called()

    def test_the_named_config_is_the_one_reported_missing(self):
        _, payload = self._refused(Args(config='nested/amplify.jsonc'))
        self.assertIn('nested/amplify.jsonc', payload['error']['message'])


class TestInitsOwnSuccessLineIsUnchanged(_TmpCwd):
    """The headline is opt-in: ``local init`` still reports what it did."""

    def test_init_without_a_headline_says_it_initialized_the_app(self):
        args = MagicMock()
        args.app = 'demo'
        args.type = None
        args.config = 'amplify.jsonc'
        args.force = False
        args.skip_install = True
        stdout = StringIO()
        with patch('sys.stdout', stdout):
            init_mod.cmd_init(args, Output(json_mode=False))
        self.assertIn('Initialized frontend-only app: demo', stdout.getvalue())


class TestItIsRegisteredUnderLocalBackend(unittest.TestCase):
    def test_the_group_offers_add_alongside_seed_and_user(self):
        from awscli.customizations.amplifygen3.local.backend import (
            LocalBackendCommand,
        )

        table = LocalBackendCommand(MagicMock())._build_subcommand_table()
        self.assertIn('add', table)
        self.assertIsInstance(table['add'], add_mod.LocalBackendAddCommand)

    def test_the_group_help_names_it(self):
        from awscli.customizations.amplifygen3.local.backend import (
            LocalBackendCommand,
        )

        self.assertIn(
            '``aws amplifygen3 local backend add``',
            LocalBackendCommand.DESCRIPTION,
        )


if __name__ == '__main__':
    unittest.main()
