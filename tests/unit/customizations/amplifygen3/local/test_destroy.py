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
import contextlib
import io
import json
import subprocess
import unittest
from unittest.mock import patch

from awscli.customizations.amplifygen3.local import _runtime
from awscli.customizations.amplifygen3.local import destroy as destroy_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from tests.unit.customizations.amplifygen3.local import runtime_stderr
from tests.unit.customizations.amplifygen3.local.fake_finch import FakeFinch


_CONFIG = {'project': {'name': 'demo'}}


class Args:
    def __init__(self, yes=True):
        self.yes = yes


def _docker(
    volume_rm_stderr, volume_rm_code=1, volumes=(), stuck=(), ls_code=0
):
    """A runtime holding ``volumes``. ``volume rm`` removes one of them, except
    one in ``stuck`` (still in use); any other fails with ``volume_rm_stderr``.
    ``volume ls`` lists what is left (exit ``ls_code``)."""
    volumes = set(volumes)

    def run(cmd, **kwargs):
        if cmd[1:3] == ['volume', 'rm']:
            name = cmd[3]
            if name in volumes and name not in stuck:
                volumes.discard(name)
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=name, stderr=''
                )
            return subprocess.CompletedProcess(
                cmd, volume_rm_code, stdout='', stderr=volume_rm_stderr
            )
        if cmd[1:3] == ['volume', 'ls']:
            wanted = cmd[cmd.index('--filter') + 1].removeprefix('name=')
            listed = '\n'.join(sorted(v for v in volumes if wanted in v))
            return subprocess.CompletedProcess(
                cmd, ls_code, stdout=listed, stderr=''
            )
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

    run.volumes = volumes
    return run


class TestLocalDestroy(unittest.TestCase):
    def setUp(self):
        self.out = Output(json_mode=True)

    def _destroy(self, run):
        with (
            patch.object(destroy_mod, 'load_config', return_value=_CONFIG),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(destroy_mod, 'remove_mailpit'),
            patch.object(destroy_mod.subprocess, 'run', side_effect=run),
            patch.object(self.out, 'success') as success,
        ):
            destroy_mod.cmd_destroy(Args(), self.out)
        return success

    def test_a_missing_volume_is_gone_whatever_the_runtime_prints(self):
        # Each runtime words the missing volume differently (Finch: 'not found').
        for runtime in runtime_stderr.STDERR:
            with self.subTest(runtime=runtime):
                stderr = runtime_stderr.stderr(
                    runtime, 'volume_rm', 'amplify_demo_data'
                )
                run = _docker(stderr)
                try:
                    success = self._destroy(run)
                except LocalCommandExit:
                    self.fail(
                        f"destroy failed on {runtime}'s missing-volume wording: {stderr!r}"
                    )
                success.assert_called_once()
                self.assertEqual(run.volumes, set())

    def test_other_volume_error_fails(self):
        with self.assertRaises(LocalCommandExit) as ctx:
            self._destroy(
                _docker(
                    'Error: volume is in use',
                    volumes={'amplify_demo_data'},
                    stuck={'amplify_demo_data'},
                )
            )
        self.assertEqual(ctx.exception.code, 255)

    def test_a_data_volume_left_is_not_also_claimed_removed(self):
        # The data volume stays (in use): the receipt says it is left, not removed.
        stdout = io.StringIO()
        with (
            self.assertRaises(LocalCommandExit),
            contextlib.redirect_stderr(stdout),
        ):
            self._destroy(
                _docker(
                    'Error: volume is in use',
                    volumes={'amplify_demo_data'},
                    stuck={'amplify_demo_data'},
                )
            )
        data = json.loads(stdout.getvalue().strip().splitlines()[-1])["data"]
        self.assertNotIn(destroy_mod.DATA_VOLUME, data["removed"])
        self.assertTrue(
            data["not_removed"].startswith(destroy_mod.DATA_VOLUME)
        )

    def test_a_failed_removal_the_runtime_cannot_confirm_fails(self):
        # When the listing fails too, nothing says the volume is gone.
        with self.assertRaises(LocalCommandExit):
            self._destroy(
                _docker('Error: No such volume: amplify_demo_data', ls_code=1)
            )

    def test_removes_a_leftover_config_check_container(self):
        # `local run` boots a changed config in amplify-config-check_<project> before
        # it replaces the stack; a run killed mid-check leaves that container behind.
        calls = []

        def run(cmd, **kwargs):
            calls.append(list(cmd))
            return _docker('Error: No such volume: x')(cmd, **kwargs)

        self._destroy(run).assert_called_once()
        self.assertIn(
            ['docker', 'rm', '-f', '-v', 'amplify-config-check_demo'], calls
        )
        self.assertIn(
            ['docker', 'network', 'rm', 'amplify-config-check_demo'], calls
        )


class TestDestroyOnFinch(unittest.TestCase):
    """destroy on a runtime that keeps a stack's networking as Finch does (fake_finch)."""

    def _destroy(self, finch):
        out = Output(json_mode=True)
        with (
            patch.object(destroy_mod, 'load_config', return_value=_CONFIG),
            patch.object(_runtime, 'load_config', return_value={}),
            patch.dict(_runtime.os.environ, {}, clear=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(destroy_mod.subprocess, 'run', side_effect=finch),
            patch.object(out, 'success') as success,
        ):
            destroy_mod.cmd_destroy(Args(), out)
        return success

    def test_a_stack_whose_network_is_gone_is_removed_with_its_port_reservations(
        self,
    ):
        # Without the network, Finch's `rm -f` exits 0, keeps the container and its ports.
        finch = FakeFinch()
        finch.add_container(
            'amplify_demo', 'amplify_demo_net', (3000, 5432, 54323)
        )
        finch.add_container(
            'amplify_demo_mailpit', 'amplify_demo_net', (1025, 8025)
        )
        self._destroy(finch).assert_called_once()
        self.assertEqual(finch.containers, {})
        self.assertEqual(finch.leaked, set())
        self.assertEqual(finch.networks, set())

    def test_a_container_the_runtime_leaves_fails_the_destroy(self):
        finch = FakeFinch()
        finch.networks.add('amplify_demo_net')
        finch.add_container(
            'amplify_demo', 'amplify_demo_net', (3000,), task=False
        )
        finch.stuck.add('amplify_demo')
        with self.assertRaises(LocalCommandExit):
            self._destroy(finch)
        # Nothing it shares is removed from under it.
        self.assertIn('amplify_demo_net', finch.networks)
        self.assertFalse(any(c[1:3] == ['volume', 'rm'] for c in finch.calls))


class TestDestroyNamesWhatItRemoves(unittest.TestCase):
    """The help and the confirmation list everything destroy removes."""

    def _destroy(self):
        out = Output(json_mode=True)
        calls = []

        def run(cmd, **kwargs):
            calls.append(list(cmd))
            return _docker('Error: No such volume: x')(cmd, **kwargs)

        with (
            patch.object(destroy_mod, 'load_config', return_value=_CONFIG),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch('subprocess.run', side_effect=run),
            patch.object(out, 'confirm_destructive') as confirm,
            patch.object(out, 'success'),
        ):
            destroy_mod.cmd_destroy(Args(yes=False), out)
        removed = [
            c[-1]
            for c in calls
            if c[1:3] in (['rm', '-f'], ['network', 'rm'], ['volume', 'rm'])
            or c[1:4] == ['rm', '-f', '-v']
        ]
        return confirm.call_args.kwargs['changes'], removed

    def test_confirmation_describes_each_object_removed_without_internal_names(
        self,
    ):
        changes, removed = self._destroy()
        self.assertEqual(
            sorted(set(removed)),
            sorted(
                f'amplify{name}'
                for name in (
                    '-config-check_demo',
                    '_demo',
                    '_demo_data',
                    '_demo_mailpit',
                    '_demo_net',
                )
            ),
        )
        text = ' '.join(changes)
        for part in (
            'local backend container',
            'data volume',
            'Mailpit container',
            'network',
            'configuration-check container',
        ):
            self.assertIn(part, text)

    def test_each_change_starts_with_a_capital_letter(self):
        changes, _ = self._destroy()
        self.assertTrue(changes)
        for change in changes:
            self.assertTrue(change[0].isupper(), change)

    def test_help_names_mailpit_its_network_and_the_data_volume(self):
        description = destroy_mod.LocalDestroyCommand.DESCRIPTION
        for part in ('Mailpit', 'network', 'data volume'):
            self.assertIn(part, description)


def _runtime_with(
    containers=(), volumes=(), stuck_containers=(), stuck_volumes=()
):
    """A runtime holding ``containers`` and ``volumes``.

    ``rm -f`` removes a container and ``volume rm`` a volume, except one in
    ``stuck_containers``/``stuck_volumes`` (which stays, and for a volume fails
    as a volume still in use does); ``volume rm`` of a volume that is not there
    fails as Docker's does. ``ps -a`` and ``volume ls`` list what is left.
    """
    containers, volumes = set(containers), set(volumes)

    def _listing(args, names):
        wanted = args[args.index('--filter') + 1].removeprefix('name=')
        return '\n'.join(sorted(n for n in names if wanted in n))

    def run(cmd, **kwargs):
        args = list(cmd[1:])
        if args[:2] == ['ps', '-a']:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_listing(args, containers), stderr=''
            )
        if args[:2] == ['volume', 'ls']:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_listing(args, volumes), stderr=''
            )
        if args[:2] == ['rm', '-f']:
            name = args[-1]
            if name in stuck_containers:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout='',
                    stderr=f'Error response from daemon: cannot remove {name}',
                )
            containers.discard(name)
            return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
        if args[:2] == ['volume', 'rm']:
            name = args[2]
            if name in stuck_volumes:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout='',
                    stderr=f'Error response from daemon: remove {name}: volume is in use',
                )
            if name in volumes:
                volumes.discard(name)
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=name, stderr=''
                )
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout='',
                stderr=f'Error response from daemon: get {name}: no such volume',
            )
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

    run.containers = containers
    run.volumes = volumes
    return run


class TestDestroyReportsWhatItRemoved(unittest.TestCase):
    """destroy ends with a success line naming what it removed, and a destroy
    that stops partway says what it did and did not remove.
    """

    def _destroy(self, run, *, json_mode):
        out = Output(json_mode=json_mode)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(destroy_mod, 'load_config', return_value=_CONFIG),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(
                destroy_mod, 'ports_outlive_containers', return_value=False
            ),
            patch.object(destroy_mod.subprocess, 'run', side_effect=run),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                destroy_mod.cmd_destroy(Args(), out)
                code = 0
            except LocalCommandExit as e:
                code = e.code
        return code, stdout.getvalue(), stderr.getvalue()

    def _a_running_stack(self, **kwargs):
        return _runtime_with(
            containers={'amplify_demo', 'amplify_demo_mailpit'},
            volumes={'amplify_demo_data'},
            **kwargs,
        )

    def test_a_finished_destroy_ends_with_a_success_line_naming_what_it_removed(
        self,
    ):
        code, stdout, _ = self._destroy(
            self._a_running_stack(), json_mode=False
        )
        self.assertEqual(code, 0)
        lines = stdout.splitlines()
        self.assertEqual(lines[0], '✓ Local backend destroyed.')
        self.assertEqual(
            lines[1],
            '    Removed: the local backend container, the Mailpit container and its '
            'network, the data volume (the database)',
        )

    def test_the_json_result_shows_success_and_names_what_it_removed(self):
        code, stdout, _ = self._destroy(
            self._a_running_stack(), json_mode=True
        )
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertIs(payload['ok'], True)
        self.assertEqual(
            payload['data']['removed'],
            'the local backend container, the Mailpit container and its network, '
            'the data volume (the database)',
        )

    def test_a_volume_it_cannot_remove_says_what_it_did_and_did_not_remove(
        self,
    ):
        run = self._a_running_stack(stuck_volumes={'amplify_demo_data'})
        code, stdout, stderr = self._destroy(run, json_mode=True)
        self.assertEqual(code, 255)
        payload = json.loads(stderr)
        self.assertIs(payload['ok'], False)
        self.assertEqual(
            payload['data']['removed'],
            'the local backend container, the Mailpit container and its network',
        )
        self.assertEqual(
            payload['data']['not_removed'],
            'the data volume (the database)',
        )
        self.assertEqual(stdout, '')

    def test_a_container_it_cannot_remove_reports_nothing_removed(self):
        run = self._a_running_stack(stuck_containers={'amplify_demo'})
        code, stdout, stderr = self._destroy(run, json_mode=True)
        self.assertEqual(code, 255)
        payload = json.loads(stderr)
        self.assertEqual(payload['data']['removed'], 'nothing')
        self.assertEqual(
            payload['data']['not_removed'],
            ', '.join(destroy_mod.REMOVAL_ORDER),
        )
        self.assertEqual(stdout, '')
        # It stopped at the container, so the data it guards is still there.
        self.assertEqual(run.volumes, {'amplify_demo_data'})

    def test_a_failed_destroy_prints_no_success_line(self):
        run = self._a_running_stack(stuck_volumes={'amplify_demo_data'})
        code, stdout, stderr = self._destroy(run, json_mode=False)
        self.assertEqual(code, 255)
        self.assertNotIn('✓', stdout + stderr)
        self.assertNotIn('destroyed', stdout + stderr)

    def test_a_stack_that_is_already_gone_claims_no_destroy(self):
        code, stdout, _ = self._destroy(_runtime_with(), json_mode=False)
        self.assertEqual(code, 0)
        self.assertEqual(
            stdout.splitlines()[:2],
            [
                '✓ Nothing to destroy: no local backend exists on this app.',
                '    Removed: nothing',
            ],
        )


if __name__ == '__main__':
    unittest.main()
