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
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from awscli.customizations.amplifygen3.local import (
    _dev_server,
    _runtime,
    _shared,
)
from awscli.customizations.amplifygen3.local import logs as logs_mod
from awscli.customizations.amplifygen3.local import status as status_mod
from awscli.customizations.amplifygen3.local import stop as stop_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from tests.unit.customizations.amplifygen3.local import runtime_stderr
from tests.unit.customizations.amplifygen3.local.fake_finch import FakeFinch
from tests.unit.customizations.amplifygen3.local.test_dev_server import (
    _DevServer,
    _wait_gone,
)


def _runtime_with(containers, stop_stderr, stuck=(), ps_code=0):
    """A runtime holding ``containers``: ``stop`` of any other, or of one in
    ``stuck``, fails with ``stop_stderr``. ``ps -a --filter name=X`` lists every
    container whose name contains X, as the real filter does (exit ``ps_code``)."""

    def run(cmd, **kwargs):
        if cmd[1] == 'stop' and (cmd[2] not in containers or cmd[2] in stuck):
            return subprocess.CompletedProcess(
                cmd, 1, stdout='', stderr=stop_stderr
            )
        if cmd[1:3] == ['ps', '-a']:
            wanted = cmd[cmd.index('--filter') + 1].removeprefix('name=')
            listed = '\n'.join(c for c in containers if wanted in c)
            return subprocess.CompletedProcess(
                cmd, ps_code, stdout=listed, stderr=''
            )
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

    return run


class TestContainerExists(unittest.TestCase):
    def _exists(self, stdout='', code=0, raises=None):
        def run(cmd, **kwargs):
            if raises:
                raise raises
            return subprocess.CompletedProcess(
                cmd, code, stdout=stdout, stderr=''
            )

        with (
            patch.object(_runtime, 'load_config', return_value={}),
            patch.dict(_runtime.os.environ, {}, clear=True),
            patch.object(_shared.subprocess, 'run', side_effect=run),
        ):
            return _shared.container_exists('amplify_demo')

    def test_a_whole_line_counts_and_a_neighbour_does_not(self):
        self.assertIs(
            self._exists('amplify_demo_mailpit\namplify_demo2\n'), False
        )
        self.assertIs(
            self._exists('amplify_demo_mailpit\namplify_demo\n'), True
        )

    def test_none_when_the_runtime_cannot_list(self):
        self.assertIsNone(self._exists(code=1))
        self.assertIsNone(
            self._exists(raises=subprocess.TimeoutExpired('docker', 15))
        )
        self.assertIsNone(self._exists(raises=FileNotFoundError('docker')))


class TestLocalStop(unittest.TestCase):
    def _stop(self, run):
        out = Output(json_mode=True)
        with (
            patch.object(
                stop_mod,
                'load_config',
                return_value={'project': {'name': 'demo'}},
            ),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(stop_mod, 'stop_mailpit'),
            patch.object(stop_mod.subprocess, 'run', side_effect=run),
            patch.object(out, 'warn') as warn,
            patch.object(out, 'success') as success,
        ):
            stop_mod.cmd_stop(object(), out)
        return warn, success

    def test_a_missing_stack_is_not_running_whatever_the_runtime_prints(self):
        # Finch says 'no such container' in lower case, Docker 'No such container'.
        for runtime in runtime_stderr.STDERR:
            with self.subTest(runtime=runtime):
                stderr = runtime_stderr.stderr(runtime, 'stop', 'amplify_demo')
                try:
                    warn, success = self._stop(_runtime_with([], stderr))
                except LocalCommandExit:
                    self.fail(
                        f"stop failed on {runtime}'s missing-container wording: {stderr!r}"
                    )
                warn.assert_called_once_with(
                    'The local backend is not running'
                )
                success.assert_not_called()

    def test_only_the_stack_container_itself_counts(self):
        # The name filter also lists its Mailpit sidecar and a project named demo2.
        stderr = runtime_stderr.stderr('docker', 'stop', 'amplify_demo')
        warn, _ = self._stop(
            _runtime_with(['amplify_demo_mailpit', 'amplify_demo2'], stderr)
        )
        warn.assert_called_once_with('The local backend is not running')

    def test_a_failed_stop_the_runtime_cannot_explain_fails(self):
        # The daemon is down: `stop` and the listing both fail.
        stderr = 'Cannot connect to the Docker daemon at unix:///var/run/docker.sock.'
        with self.assertRaises(LocalCommandExit):
            self._stop(_runtime_with([], stderr, ps_code=1))

    def test_a_stack_that_will_not_stop_fails(self):
        run = _runtime_with(
            ['amplify_demo'],
            'unable to cleanup network for container: amplify_demo',
            stuck={'amplify_demo'},
        )
        with self.assertRaises(LocalCommandExit):
            self._stop(run)

    def test_a_failed_stop_says_what_to_do_even_without_stderr(self):
        run = _runtime_with(['amplify_demo'], '', stuck={'amplify_demo'})
        out = Output(json_mode=True)
        with (
            patch.object(
                stop_mod,
                'load_config',
                return_value={'project': {'name': 'demo'}},
            ),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(stop_mod, 'stop_mailpit'),
            patch.object(stop_mod.subprocess, 'run', side_effect=run),
            patch.object(
                out, 'error', side_effect=LocalCommandExit(1)
            ) as error,
            self.assertRaises(LocalCommandExit),
        ):
            stop_mod.cmd_stop(object(), out)
        kind, message = error.call_args.args
        self.assertEqual(kind, 'stop_failed')
        self.assertIn('amplify_demo', message)
        self.assertIn('restart', error.call_args.kwargs['resolution'])

    def test_removes_a_leftover_config_check_container(self):
        # `local run` boots a changed config in amplify-config-check_<project> before
        # it replaces the stack; a run killed mid-check leaves that container behind.
        calls = []

        def run(cmd, **kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

        out = Output(json_mode=True)
        with (
            patch.object(
                stop_mod,
                'load_config',
                return_value={'project': {'name': 'demo'}},
            ),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(stop_mod, 'stop_mailpit'),
            patch.object(stop_mod.subprocess, 'run', side_effect=run),
            patch.object(out, 'success') as success,
        ):
            stop_mod.cmd_stop(object(), out)
        success.assert_called_once()
        self.assertIn(['docker', 'stop', 'amplify_demo'], calls)
        self.assertIn(
            ['docker', 'rm', '-f', '-v', 'amplify-config-check_demo'], calls
        )
        self.assertIn(
            ['docker', 'network', 'rm', 'amplify-config-check_demo'], calls
        )


class TestStopOnFinch(unittest.TestCase):
    """stop on a runtime that keeps a stack's networking as Finch does (fake_finch)."""

    def _stop(self, finch):
        out = Output(json_mode=True)
        with (
            patch.object(
                stop_mod,
                'load_config',
                return_value={'project': {'name': 'demo'}},
            ),
            patch.object(_runtime, 'load_config', return_value={}),
            patch.dict(_runtime.os.environ, {}, clear=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(stop_mod.subprocess, 'run', side_effect=finch),
            patch.object(out, 'success') as success,
        ):
            stop_mod.cmd_stop(object(), out)
        return success

    def test_a_crashed_stack_whose_network_is_gone_stops_and_frees_its_ports(
        self,
    ):
        # The network is gone while the stack container still references it; Finch
        # then refuses the stop ('unable to cleanup network') and keeps the ports reserved.
        finch = FakeFinch()
        finch.add_container(
            'amplify_demo', 'amplify_demo_net', (3000, 5432, 54323)
        )
        self._stop(finch).assert_called_once()
        # Restored so the container could stop, then removed with it.
        self.assertNotIn('amplify_demo_net', finch.networks)
        self.assertEqual(finch.leaked, set())
        self.assertTrue(all(finch.port_free(p) for p in (3000, 5432, 54323)))

    def test_a_stack_without_containers_gets_no_network(self):
        finch = FakeFinch()
        self._stop(finch).assert_not_called()
        self.assertEqual(finch.networks, set())


class TestStopOnFinchInItsVM(unittest.TestCase):
    """On Finch in its VM (macOS), a stopped container keeps its host ports until it
    is removed, so `stop` removes it and keeps its output: the ports are free when
    `stop` returns, and `logs` and `status` still show the stopped stack, as on Docker."""

    CONFIG = {
        "project": {"name": "demo"},
        "local": {"port": 3000, "db_port": 5432, "gui_port": 54323},
    }
    PORTS = (3000, 5432, 54323)
    # The stack's container; its Mailpit, network and data volume are named after it.
    STACK = "amplify_demo"

    def setUp(self):
        self.finch = FakeFinch(stop_keeps_forward=True)
        self.finch.networks.add(f"{self.STACK}_net")
        self.finch.add_container(
            self.STACK,
            f"{self.STACK}_net",
            self.PORTS,
            state="running",
            output="boot\nready\nshutdown\n",
        )
        self.finch.add_container(
            f"{self.STACK}_mailpit",
            f"{self.STACK}_net",
            (1025, 8025),
            state="running",
        )
        self.finch.volumes.add(f"{self.STACK}_data")

    def _patches(self, late=True):
        finch = self.finch
        return [
            patch.object(_runtime, "load_config", return_value={}),
            patch.dict(_runtime.os.environ, {}, clear=True),
            patch.object(
                _runtime.shutil, "which", return_value="/usr/bin/docker"
            ),
            patch.object(stop_mod, "port_free", side_effect=finch.port_free),
            patch.object(
                _shared.time, "monotonic", side_effect=finch.monotonic
            ),
            patch.object(_shared.time, "sleep", side_effect=finch.sleep),
            patch.object(_shared.subprocess, "run", side_effect=finch),
        ]

    def _call(self, fn, *args, late=True):
        patches = self._patches(late) + [
            patch.object(mod, "load_config", return_value=self.CONFIG)
            for mod in (stop_mod, logs_mod, status_mod)
        ]
        for p in patches:
            p.start()
        try:
            return fn(*args)
        finally:
            for p in reversed(patches):
                p.stop()

    def _stop(self, late=True):
        out = Output(json_mode=True)
        with (
            patch.object(out, "warn") as warn,
            patch.object(out, "success") as success,
        ):
            self._call(stop_mod.cmd_stop, object(), out, late=late)
        return warn, success

    def _logs(self, tail="100", follow=False):
        args = type(
            "Args",
            (),
            {
                "log_type": "container",
                "tail": tail,
                "follow": follow,
                "request_id": None,
            },
        )()
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self._call(logs_mod.cmd_logs, args, Output(json_mode=True))
        return stdout.getvalue()

    def _status(self):
        out = Output(json_mode=True)
        with (
            patch.object(
                status_mod,
                "mail_status",
                return_value={"status": "not running"},
            ),
            patch.object(out, "success") as success,
        ):
            self._call(status_mod.cmd_status, None, out)
        return success.call_args.kwargs["data"]["local"]

    def test_stop_frees_the_stacks_ports_when_it_returns(self):
        warn, success = self._stop()
        success.assert_called_once()
        warn.assert_not_called()
        self.assertTrue(
            all(self.finch.port_free(p) for p in self.PORTS + (1025, 8025))
        )
        self.assertEqual(self.finch.containers, {})
        # The network goes with them; the next `run` creates it again.
        self.assertNotIn(f"{self.STACK}_net", self.finch.networks)
        self.assertEqual(self.finch.leaked, set())

    def test_the_stopped_stack_is_stopped_before_it_is_removed(self):
        # Postgres gets its clean shutdown; its last lines are in the saved output.
        self._stop()
        calls = self.finch.calls
        self.assertLess(
            calls.index(["docker", "stop", self.STACK]),
            calls.index(["docker", "logs", self.STACK]),
        )
        self.assertLess(
            calls.index(["docker", "logs", self.STACK]),
            calls.index(["docker", "rm", "-f", self.STACK]),
        )

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_the_saved_output_is_readable_by_its_user_only(self):
        self._stop()
        saved = self._call(_shared.stopped_logs_path, self.STACK)
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)

    def test_logs_and_status_show_the_stopped_stack(self):
        self._stop()
        self.assertEqual(self._logs(), "boot\nready\nshutdown\n")
        self.assertEqual(self._logs(tail="1"), "shutdown\n")
        self.assertEqual(self._logs(tail="all"), "boot\nready\nshutdown\n")
        self.assertEqual(self._logs(tail="0"), "")
        # As `docker logs -f` on a stopped container: print, then return.
        self.assertEqual(self._logs(follow=True), "boot\nready\nshutdown\n")
        self.assertEqual(self._status(), "exited")

    def test_a_tail_that_is_not_a_whole_number_shows_all_as_docker_does(self):
        self._stop()
        for tail in ("ten", "-1"):
            with self.subTest(tail=tail):
                self.assertEqual(
                    self._logs(tail=tail), "boot\nready\nshutdown\n"
                )

    def test_a_stack_whose_volume_is_gone_is_not_stopped_but_gone(self):
        # Removed by hand, or with the Finch VM, after the stop saved its output.
        self._stop()
        self.finch.volumes.clear()
        self.assertEqual(self._status(), "not running")
        self.assertFalse(
            self._call(_shared.stopped_logs_path, self.STACK).exists()
        )
        warn, success = self._stop()
        warn.assert_called_once_with("The local backend is not running")
        success.assert_not_called()

    def test_a_second_stop_removes_a_mailpit_the_first_left(self):
        self._stop()
        self.finch.add_container(
            f"{self.STACK}_mailpit", f"{self.STACK}_net", (1025, 8025)
        )
        self.finch.containers[f"{self.STACK}_mailpit"]["forwarded"] = True
        warn, success = self._stop()
        success.assert_called_once()
        self.assertNotIn(f"{self.STACK}_mailpit", self.finch.containers)
        self.assertTrue(self.finch.port_free(8025))

    def test_a_second_stop_reports_the_stack_stopped(self):
        self._stop()
        warn, success = self._stop()
        warn.assert_not_called()
        success.assert_called_once()

    def test_a_stack_that_crashed_is_removed_too(self):
        # An exited container keeps its ports as well.
        self.finch.crash(self.STACK)
        self._stop()
        self.assertTrue(all(self.finch.port_free(p) for p in self.PORTS))
        self.assertEqual(self._status(), "exited")

    def test_the_container_stays_when_its_output_cannot_be_saved(self):
        self.finch.logs_error = "Error: failed to read the log file\n"
        warn, success = self._stop()
        success.assert_called_once()
        (message,) = warn.call_args.args
        self.assertIn("ports reserved", message)
        self.assertIn("failed to read the log file", message)
        self.assertIn(self.STACK, self.finch.containers)
        self.assertFalse(
            self._call(_shared.stopped_logs_path, self.STACK).exists()
        )

    def test_a_container_the_runtime_leaves_is_reported(self):
        self.finch.stuck.add(self.STACK)
        warn, success = self._stop()
        success.assert_called_once()
        self.assertIn("left it in place", warn.call_args.args[0])
        # While it is there, `logs` reads the container, not the saved copy.
        self.finch.containers[self.STACK]["output"] = "the container's own\n"
        self.assertEqual(self._logs(), "the container's own\n")

    def test_docker_and_linux_finch_remove_the_stopped_stack_and_its_network(self):
        # A stopped stack holds no network, so stopped projects do not use up the
        # runtime's address pools (Docker's defaults hold about 30 networks).
        self.finch.stop_keeps_forward = False
        warn, success = self._stop(late=False)
        success.assert_called_once()
        self.assertNotIn(self.STACK, self.finch.containers)
        self.assertNotIn(f"{self.STACK}_mailpit", self.finch.containers)
        self.assertNotIn(f"{self.STACK}_net", self.finch.networks)
        self.assertIn(f"{self.STACK}_data", self.finch.volumes)
        self.assertTrue(
            self._call(_shared.stopped_logs_path, self.STACK).exists()
        )


class TestNetworkRemoval(unittest.TestCase):
    """A network goes only once no container of its own is left on it: Finch removes a
    referenced network and then cannot remove the container (fake_finch)."""

    def _with(self, finch):
        return [
            patch.object(_runtime, 'load_config', return_value={}),
            patch.dict(_runtime.os.environ, {}, clear=True),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(_shared.subprocess, 'run', side_effect=finch),
        ]

    def _call(self, finch, fn, *args):
        patches = self._with(finch)
        for p in patches:
            p.start()
        try:
            fn(*args)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_remove_mailpit_keeps_the_network_while_the_stack_container_is_there(
        self,
    ):
        finch = FakeFinch()
        finch.networks.add('amplify_demo_net')
        finch.add_container('amplify_demo', 'amplify_demo_net', (3000,))
        self._call(finch, _shared.remove_mailpit, 'demo')
        self.assertIn('amplify_demo_net', finch.networks)
        del finch.containers['amplify_demo']
        self._call(finch, _shared.remove_mailpit, 'demo')
        self.assertNotIn('amplify_demo_net', finch.networks)

    def test_remove_config_check_keeps_its_network_when_its_container_stays(
        self,
    ):
        finch = FakeFinch()
        name = 'amplify-config-check_demo'
        finch.networks.add(name)
        finch.add_container(name, name, (3001,), state='running')
        finch.stuck.add(name)
        self._call(finch, _shared.remove_config_check, 'demo')
        self.assertIn(name, finch.networks)
        self.assertEqual(finch.leaked, set())

    def test_restore_stack_network_only_for_a_stack_that_is_there(self):
        finch = FakeFinch()
        self._call(finch, _shared.restore_stack_network, 'demo')
        self.assertEqual(finch.networks, set())
        finch.add_container(
            'amplify_demo_mailpit', 'amplify_demo_net', (8025,)
        )
        self._call(finch, _shared.restore_stack_network, 'demo')
        self.assertEqual(finch.networks, {'amplify_demo_net'})


class TestStopFrontend(unittest.TestCase):
    """`stop` ends the frontend dev server `run` recorded, and says what it ended."""

    PID, PORT = 4242, 5173

    def _result(self, state):
        return _dev_server.DevServerStop(state, self.PID, self.PORT)

    def _stop(
        self, frontend=None, containers=('amplify_demo',), json_mode=True
    ):
        """Run `stop` with `_dev_server.stop` answering `frontend`.

        Returns (stdout, stderr, order): what was printed, and the order in which
        the dev server and the runtime were asked.
        """
        order = []
        frontend = frontend or _dev_server.DevServerStop(
            _dev_server.STATE_NONE, None, None
        )

        def dev_server_stop(project_dir):
            order.append('dev server')
            return frontend

        real = _runtime_with(list(containers), 'No such container')

        def runtime(cmd, **kwargs):
            order.append('runtime')
            return real(cmd, **kwargs)

        out = Output(json_mode=json_mode)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(
                stop_mod,
                'load_config',
                return_value={
                    'project': {'name': 'demo'},
                    'local': {'port': 3000},
                },
            ),
            patch.object(
                _runtime.shutil, 'which', return_value='/usr/bin/docker'
            ),
            patch.object(stop_mod, 'stop_mailpit'),
            patch.object(
                stop_mod._dev_server, 'stop', side_effect=dev_server_stop
            ),
            patch.object(stop_mod.subprocess, 'run', side_effect=runtime),
            redirect_stdout(stdout),
            patch('sys.stderr', stderr),
        ):
            stop_mod.cmd_stop(object(), out)
        return stdout.getvalue(), stderr.getvalue(), order

    def _document(self, stdout):
        """The command's result in JSON mode: its one `ok` line that has `data`."""
        lines = [
            json.loads(line)
            for line in stdout.splitlines()
            if line.startswith('{')
        ]
        return next(
            line for line in lines if line.get('data') and 'info' not in line
        )

    def test_the_dev_server_is_ended_before_the_runtime_is_asked_anything(
        self,
    ):
        _, _, order = self._stop(self._result(_dev_server.STATE_STOPPED))
        self.assertEqual(order[0], 'dev server')
        self.assertIn('runtime', order)

    def test_the_result_names_the_dev_server_by_pid_and_port(self):
        stdout, _, _ = self._stop(self._result(_dev_server.STATE_STOPPED))
        data = self._document(stdout)['data']
        self.assertEqual(
            data['frontend'],
            {'state': 'stopped', 'pid': self.PID, 'port': self.PORT},
        )

    def test_it_is_said_as_its_own_event_as_well(self):
        stdout, _, _ = self._stop(self._result(_dev_server.STATE_STOPPED))
        events = [
            json.loads(line)
            for line in stdout.splitlines()
            if line.startswith('{')
        ]
        said = [
            e
            for e in events
            if 'Stopped the frontend dev server' in e.get('info', '')
        ]
        self.assertEqual(len(said), 1)
        self.assertEqual(said[0]['data']['frontend']['pid'], self.PID)

    def test_the_result_names_the_backend_it_stopped_too(self):
        stdout, _, _ = self._stop(self._result(_dev_server.STATE_STOPPED))
        backend = self._document(stdout)['data']['backend']
        self.assertEqual(
            backend, {'container': 'amplify_demo', 'ports': [3000]}
        )

    def test_with_no_dev_server_the_result_says_so_and_nothing_else_does(self):
        stdout, stderr, _ = self._stop()
        self.assertEqual(
            self._document(stdout)['data']['frontend'],
            {'state': 'none', 'pid': None, 'port': None},
        )
        self.assertNotIn(
            'dev server', stdout.replace('"frontend"', '') + stderr
        )

    def test_a_terminal_reads_one_line_about_the_dev_server_and_no_data_block(
        self,
    ):
        stdout, _, _ = self._stop(
            self._result(_dev_server.STATE_STOPPED), json_mode=False
        )
        self.assertIn(
            'Stopped the frontend dev server (pid 4242, port 5173).', stdout
        )
        self.assertIn('Local backend stopped. Data persists.', stdout)
        self.assertNotIn('"state"', stdout)
        self.assertNotIn('frontend:', stdout)

    def test_the_dev_server_is_ended_even_when_the_backend_was_not_running(
        self,
    ):
        stdout, _, order = self._stop(
            self._result(_dev_server.STATE_STOPPED), containers=()
        )
        self.assertIn('Stopped the frontend dev server', stdout)
        self.assertIn('The local backend is not running', stdout)
        self.assertEqual(order[0], 'dev server')

    def test_a_dev_server_that_had_already_exited_is_said_not_silent(self):
        stdout, _, _ = self._stop(self._result(_dev_server.STATE_ALREADY_GONE))
        self.assertIn('had already exited', stdout)

    def test_what_needs_the_users_attention_is_a_warning(self):
        for state in (
            _dev_server.STATE_NOT_OURS,
            _dev_server.STATE_NOT_STOPPED,
            _dev_server.STATE_UNSUPPORTED,
        ):
            with self.subTest(state=state):
                stdout, _, _ = self._stop(self._result(state))
                warnings = [
                    json.loads(l)
                    for l in stdout.splitlines()
                    if '"warning"' in l
                ]
                self.assertTrue(
                    any('pid 4242' in w['warning'] for w in warnings), stdout
                )


@unittest.skipUnless(os.name == 'posix', 'process groups are POSIX')
class TestStopEndsARealDevServer(unittest.TestCase):
    """`stop` through `cmd_stop`, with a real dev server tree and nothing mocked about it."""

    def test_the_leader_and_its_workers_are_gone_and_the_stack_is_stopped(
        self,
    ):
        server = _DevServer()
        self.addCleanup(server.kill)
        previous = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            self.addCleanup(os.chdir, previous)
            _dev_server.record(Path(tmp), server.leader, 5173)
            calls = []

            def run(cmd, **kwargs):
                calls.append(list(cmd))
                return subprocess.CompletedProcess(
                    cmd, 0, stdout='', stderr=''
                )

            out = Output(json_mode=True)
            stdout = io.StringIO()
            with (
                patch.object(
                    stop_mod,
                    'load_config',
                    return_value={'project': {'name': 'demo'}},
                ),
                patch.object(
                    _runtime.shutil, 'which', return_value='/usr/bin/docker'
                ),
                patch.object(stop_mod, 'stop_mailpit'),
                patch.object(stop_mod.subprocess, 'run', side_effect=run),
                redirect_stdout(stdout),
            ):
                stop_mod.cmd_stop(object(), out)
            self.assertTrue(
                _wait_gone(server),
                'a process of the dev server survived `local stop`',
            )
            self.assertIn(['docker', 'stop', 'amplify_demo'], calls)
            self.assertIn(f'"pid": {server.leader}', stdout.getvalue())
            self.assertIsNone(_dev_server.read_record(Path(tmp)))
            os.chdir(previous)


if __name__ == '__main__':
    unittest.main()
