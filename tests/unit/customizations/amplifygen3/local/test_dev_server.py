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
"""The frontend dev server `local run` records and `local stop` ends.

The group tests run real processes: a leader in its own session that spawns two
workers, as a Nuxt dev server does. What is asserted is what an operator sees,
that every one of them is gone and that nothing else was touched.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import mock_open, patch

from awscli.customizations.amplifygen3.local import _dev_server as dev

posix_only = unittest.skipUnless(
    os.name == "posix", "process groups are POSIX"
)

# A dev server: a leader that spawns two workers and prints every PID it has.
# Each one ends on SIGINT, as a dev server does on Ctrl-C. Python ignores
# SIGINT if it starts with SIGINT ignored, as a CI job or a shell's background
# job can be, so each one sets the handler itself.
_TREE = textwrap.dedent(
    """
    import json, os, signal, subprocess, sys, time
    signal.signal(signal.SIGINT, signal.default_int_handler)
    if os.environ.get("IGNORE_TERM"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    worker = (
        "import signal, time; "
        "signal.signal(signal.SIGINT, signal.default_int_handler); "
        "time.sleep(120)"
    )
    kids = [subprocess.Popen([sys.executable, "-c", worker]) for _ in range(2)]
    print(json.dumps({"leader": os.getpid(), "workers": [k.pid for k in kids]}), flush=True)
    time.sleep(120)
    """
)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class _DevServer:
    """A real dev-server-shaped process tree, the way `run` starts one."""

    def __init__(self, ignore_term=False, reaped=True):
        env = dict(os.environ, IGNORE_TERM="1") if ignore_term else None
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _TREE],
            stdout=subprocess.PIPE,
            text=True,
            env=env,
            **dev.spawn_options(),
        )
        pids = json.loads(self.proc.stdout.readline())
        self.leader = pids["leader"]
        self.workers = pids["workers"]
        # `run` is the leader's parent and reaps it as soon as it exits; so does this,
        # unless `reaped=False`: a test of what `run` does when it is the only parent.
        self._reaper = None
        if reaped:
            self._reaper = threading.Thread(target=self.proc.wait, daemon=True)
            self._reaper.start()

    @property
    def everyone(self):
        return [self.leader] + self.workers

    def anyone_alive(self):
        return any(_alive(pid) for pid in self.everyone)

    def kill(self):
        try:
            os.killpg(self.leader, signal.SIGKILL)
        except OSError:
            pass
        if self._reaper is not None:
            self._reaper.join(timeout=5)
        else:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def _wait_gone(server, seconds=5.0):
    deadline = time.monotonic() + seconds
    while server.anyone_alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    return not server.anyone_alive()


class _Project(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.config = self.dir / "amplify.local.json"

    def _server(self, **kwargs):
        server = _DevServer(**kwargs)
        self.addCleanup(server.kill)
        return server

    def _local(self):
        return json.loads(self.config.read_text()).get("local", {})


@posix_only
class TestStopEndsTheWholeGroup(_Project):
    def test_ends_the_leader_and_everything_it_spawned(self):
        server = self._server()
        self.assertTrue(dev.record(self.dir, server.leader, 5173))
        result = dev.stop(self.dir)
        self.assertEqual(
            result, dev.DevServerStop(dev.STATE_STOPPED, server.leader, 5173)
        )
        self.assertTrue(
            _wait_gone(server), "a process of the dev server survived"
        )

    def test_the_dev_server_is_the_leader_of_a_group_of_its_own(self):
        server = self._server()
        self.assertEqual(os.getpgid(server.leader), server.leader)
        self.assertNotEqual(os.getpgid(server.leader), os.getpgrp())
        for worker in server.workers:
            self.assertEqual(os.getpgid(worker), server.leader)

    def test_a_group_that_ignores_sigterm_is_ended_with_sigkill(self):
        server = self._server(ignore_term=True)
        dev.record(self.dir, server.leader, 5173)
        started = time.monotonic()
        result = dev.stop(
            self.dir, plan=((signal.SIGTERM, 0.5), (signal.SIGKILL, 5.0))
        )
        self.assertEqual(result.state, dev.STATE_STOPPED)
        self.assertGreaterEqual(time.monotonic() - started, 0.5)
        self.assertTrue(_wait_gone(server))

    def test_the_record_is_gone_before_the_group_is_signalled(self):
        # `run` reads "no record" as "`stop` ended this dev server".
        server = self._server()
        dev.record(self.dir, server.leader, 5173)
        seen = []
        real = dev.end_group

        def watching(pgid, plan, *args, **kwargs):
            seen.append(dev.read_record(self.dir))
            return real(pgid, plan, *args, **kwargs)

        with patch.object(dev, "end_group", side_effect=watching):
            dev.stop(self.dir)
        self.assertEqual(seen, [None])

    def test_a_group_that_will_not_go_is_reported_not_stopped(self):
        server = self._server()
        dev.record(self.dir, server.leader, 5173)
        with patch.object(dev, "end_group", return_value=False):
            result = dev.stop(self.dir)
        self.assertEqual(result.state, dev.STATE_NOT_STOPPED)

    def test_a_group_this_user_may_not_signal_is_not_stopped(self):
        server = self._server()
        dev.record(self.dir, server.leader, 5173)
        with patch.object(dev.os, "killpg", side_effect=PermissionError):
            result = dev.stop(self.dir)
        self.assertEqual(result.state, dev.STATE_NOT_STOPPED)


@posix_only
class TestStopOnlyEndsWhatRunStarted(_Project):
    """A group is signalled whole, so a record that names anything else is left alone."""

    def test_nothing_recorded(self):
        self.assertEqual(
            dev.stop(self.dir), dev.DevServerStop(dev.STATE_NONE, None, None)
        )

    def test_a_process_that_has_exited_had_already_gone(self):
        done = subprocess.Popen(
            [sys.executable, "-c", "pass"], **dev.spawn_options()
        )
        done.wait()
        dev.record(self.dir, done.pid, 5173)
        result = dev.stop(self.dir)
        self.assertEqual(
            result, dev.DevServerStop(dev.STATE_ALREADY_GONE, done.pid, 5173)
        )
        self.assertIsNone(
            dev.read_record(self.dir), "a stale record must not linger"
        )

    def test_a_live_process_that_leads_no_group_of_its_own_is_left_alone(self):
        server = self._server()
        worker = server.workers[0]
        dev.record(self.dir, worker, 5173)
        result = dev.stop(self.dir)
        self.assertEqual(result.state, dev.STATE_NOT_OURS)
        self.assertTrue(server.anyone_alive() and _alive(worker))
        self.assertIsNone(dev.read_record(self.dir))

    def test_a_process_that_started_at_another_time_is_left_alone(self):
        # The PID was handed to another process after the dev server it named ended.
        server = self._server()
        with patch.object(dev, "process_started", return_value="ticks:100"):
            dev.record(self.dir, server.leader, 5173)
        with patch.object(dev, "process_started", return_value="ticks:200"):
            result = dev.stop(self.dir)
        self.assertEqual(result.state, dev.STATE_NOT_OURS)
        self.assertTrue(_alive(server.leader))

    def test_the_same_start_time_is_the_same_process(self):
        server = self._server()
        with patch.object(dev, "process_started", return_value="ticks:100"):
            dev.record(self.dir, server.leader, 5173)
            result = dev.stop(self.dir)
        self.assertEqual(result.state, dev.STATE_STOPPED)

    def test_a_start_time_that_cannot_be_read_falls_back_to_the_group_check(
        self,
    ):
        server = self._server()
        with patch.object(dev, "process_started", return_value=None):
            dev.record(self.dir, server.leader, 5173)
            result = dev.stop(self.dir)
        self.assertEqual(result.state, dev.STATE_STOPPED)

    def test_a_process_of_another_user_is_not_ours(self):
        server = self._server()
        dev.record(self.dir, server.leader, 5173)
        with patch.object(dev.os, "getpgid", side_effect=PermissionError):
            result = dev.stop(self.dir)
        self.assertEqual(result.state, dev.STATE_NOT_OURS)
        self.assertTrue(_alive(server.leader))

    def test_this_process_is_never_signalled(self):
        dev.record(self.dir, os.getpid(), 5173)
        self.assertEqual(dev.stop(self.dir).state, dev.STATE_NOT_OURS)

    def test_a_config_that_is_not_json_is_left_as_it_is(self):
        self.config.write_text("{ not json")
        self.assertEqual(dev.stop(self.dir).state, dev.STATE_NONE)
        self.assertEqual(self.config.read_text(), "{ not json")

    def test_a_record_of_the_wrong_shape_names_nothing(self):
        for entry in (
            None,
            [],
            {},
            {"pid": "12"},
            {"pid": 0},
            {"pid": -5},
            {"pid": True},
        ):
            self.config.write_text(
                json.dumps({"local": {dev.DEV_SERVER_KEY: entry}})
            )
            self.assertEqual(dev.stop(self.dir).state, dev.STATE_NONE, entry)


class TestRecord(_Project):
    def test_a_record_reads_back_with_its_port(self):
        with patch.object(dev, "process_started", return_value="ticks:7"):
            self.assertTrue(dev.record(self.dir, 4242, 5173))
        self.assertEqual(
            dev.read_record(self.dir),
            dev.DevServerRecord(4242, "ticks:7", 5173),
        )

    def test_the_other_local_settings_are_kept(self):
        self.config.write_text(
            json.dumps(
                {
                    "project": {"name": "demo"},
                    "local": {"frontend_port": 5173, "port": 3000},
                }
            )
        )
        dev.record(self.dir, 4242, 5173)
        doc = json.loads(self.config.read_text())
        self.assertEqual(doc["project"], {"name": "demo"})
        self.assertEqual(doc["local"]["port"], 3000)
        self.assertEqual(doc["local"]["frontend_port"], 5173)

    def test_a_file_that_is_not_a_json_object_is_not_overwritten(self):
        for raw in ("{ not json", "[1, 2]", ""):
            self.config.write_text(raw)
            self.assertFalse(dev.record(self.dir, 4242, 5173), raw)
            self.assertEqual(self.config.read_text(), raw)

    def test_a_new_file_is_kept_out_of_git(self):
        self.assertTrue(dev.record(self.dir, 4242, 5173))
        self.assertIn(
            "amplify.local.json", (self.dir / ".gitignore").read_text()
        )

    def test_no_port_is_recorded_as_none(self):
        for port in (None, -1, 70000, True, "80"):
            dev.record(self.dir, 4242, port)
            self.assertIsNone(dev.read_record(self.dir).port, port)

    def test_a_pid_that_is_not_one_is_not_recorded(self):
        for pid in (None, 0, -1, True, "12", 1.5):
            self.assertFalse(dev.record(self.dir, pid, 5173), pid)
        self.assertFalse(self.config.exists())

    def test_only_the_recorded_pid_is_forgotten(self):
        dev.record(self.dir, 4242, 5173)
        dev.forget(self.dir, 9999)
        self.assertIsNotNone(dev.read_record(self.dir))
        self.assertTrue(dev.is_recorded(self.dir, 4242))
        dev.forget(self.dir, 4242)
        self.assertIsNone(dev.read_record(self.dir))
        self.assertFalse(dev.is_recorded(self.dir, 4242))

    def test_forgetting_keeps_the_rest_of_the_file(self):
        self.config.write_text(json.dumps({"local": {"frontend_port": 5173}}))
        dev.record(self.dir, 4242, 5173)
        dev.forget(self.dir, 4242)
        self.assertEqual(self._local(), {"frontend_port": 5173})


class TestProcessStarted(unittest.TestCase):
    # Field 22 is `starttime`; the name holds spaces and parentheses, as a Node
    # dev server's can.
    STAT = (
        "4242 (node (dev) server) S 1 4242 4242 0 -1 4194560 100 0 0 0 1 1 0 0 20 0 5 0 "
        "987654 1000000 500 18446744073709551615"
    )

    def test_linux_reads_starttime_from_proc_whatever_the_name_holds(self):
        with patch("builtins.open", mock_open(read_data=self.STAT)):
            self.assertEqual(dev._linux_start_ticks(4242), "ticks:987654")

    def test_a_process_with_no_proc_entry_has_no_ticks(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            self.assertIsNone(dev._linux_start_ticks(4242))
        with patch("builtins.open", mock_open(read_data="garbage")):
            self.assertIsNone(dev._linux_start_ticks(4242))

    def test_proc_wins_when_there_is_one(self):
        with (
            patch.object(dev, "_linux_start_ticks", return_value="ticks:5"),
            patch.object(dev.subprocess, "run") as run,
        ):
            self.assertEqual(dev.process_started(4242), "ticks:5")
        run.assert_not_called()

    def test_ps_is_the_fallback_and_is_pinned_to_the_c_locale(self):
        done = subprocess.CompletedProcess(
            [], 0, stdout="Thu Nov 19 09:46:14 2026\n", stderr=""
        )
        with (
            patch.object(dev, "_linux_start_ticks", return_value=None),
            patch.object(dev.subprocess, "run", return_value=done) as run,
        ):
            self.assertEqual(
                dev.process_started(4242), "Thu Nov 19 09:46:14 2026"
            )
        argv = run.call_args.args[0]
        self.assertEqual(argv, ["ps", "-o", "lstart=", "-p", "4242"])
        self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_no_ps_and_no_proc_means_unknown(self):
        with (
            patch.object(dev, "_linux_start_ticks", return_value=None),
            patch.object(dev.subprocess, "run", side_effect=FileNotFoundError),
        ):
            self.assertIsNone(dev.process_started(4242))
        empty = subprocess.CompletedProcess([], 1, stdout="", stderr="")
        with (
            patch.object(dev, "_linux_start_ticks", return_value=None),
            patch.object(dev.subprocess, "run", return_value=empty),
        ):
            self.assertIsNone(dev.process_started(4242))


@posix_only
class TestEndStarted(_Project):
    """What `run` does with the dev server it started when it is interrupted."""

    def test_ctrl_c_ends_the_leader_and_the_workers(self):
        server = self._server()
        dev.end_started(server.proc)
        self.assertTrue(_wait_gone(server))

    def test_ctrl_c_does_not_wait_out_a_grace_period_for_a_zombie(self):
        # With `run` the leader's only parent, an exited leader stays in its group as
        # a zombie, so the group looks alive until `run` collects it. Waiting for it
        # to leave without collecting it would sit out each signal's whole grace period.
        server = self._server(reaped=False)
        started = time.monotonic()
        dev.end_started(server.proc)
        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue(_wait_gone(server))

    def test_a_process_with_no_pid_is_ignored(self):
        for proc in (None, object()):
            dev.end_started(proc)

    def test_a_second_interrupt_goes_straight_to_sigkill(self):
        calls = []
        with (
            patch.object(
                dev.os,
                "killpg",
                side_effect=lambda pgid, sig: calls.append(sig),
            ),
            patch.object(dev, "group_alive", return_value=True),
            patch.object(
                dev, "_wait_until_gone", side_effect=[KeyboardInterrupt, False]
            ),
        ):
            dev.end_group(4242, dev.INTERRUPT_PLAN)
        self.assertEqual(calls, [signal.SIGINT, signal.SIGKILL])

    def test_a_group_that_is_already_gone_is_not_an_error(self):
        with patch.object(dev.os, "killpg", side_effect=ProcessLookupError):
            self.assertTrue(dev.end_group(4242, dev.STOP_PLAN))


@posix_only
class TestForwardsTermination(unittest.TestCase):
    def test_sigterm_and_sighup_become_keyboard_interrupt_and_are_undone(self):
        if threading.current_thread() is not threading.main_thread():
            self.skipTest(
                "signal handlers can only be installed from the main thread"
            )
        before = {
            s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)
        }
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.assertRaises(KeyboardInterrupt):
                with dev.forwards_termination():
                    os.kill(os.getpid(), sig)
                    time.sleep(1)
            self.assertEqual({s: signal.getsignal(s) for s in before}, before)

    def test_from_another_thread_nothing_changes(self):
        before = signal.getsignal(signal.SIGTERM)
        seen = []

        def work():
            with dev.forwards_termination():
                seen.append(signal.getsignal(signal.SIGTERM))

        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
        self.assertEqual(seen, [before])


class TestWhatIsSaid(unittest.TestCase):
    def test_each_state_says_what_became_of_the_dev_server(self):
        said = {
            dev.STATE_STOPPED: "Stopped the frontend dev server (pid 4242, port 5173).",
            dev.STATE_ALREADY_GONE: "The frontend dev server (pid 4242, port 5173) had already exited.",
        }
        for state, text in said.items():
            self.assertEqual(
                dev.describe(dev.DevServerStop(state, 4242, 5173)), text
            )
        for state in (
            dev.STATE_NOT_OURS,
            dev.STATE_NOT_STOPPED,
            dev.STATE_UNSUPPORTED,
        ):
            text = dev.describe(dev.DevServerStop(state, 4242, 5173))
            self.assertIn("pid 4242", text)
            self.assertIn("port 5173", text)

    def test_nothing_recorded_says_nothing(self):
        self.assertIsNone(
            dev.describe(dev.DevServerStop(dev.STATE_NONE, None, None))
        )

    def test_a_dev_server_with_no_port_is_described_by_its_pid(self):
        text = dev.describe(dev.DevServerStop(dev.STATE_STOPPED, 4242, None))
        self.assertEqual(text, "Stopped the frontend dev server (pid 4242).")

    def test_windows_is_told_how_to_stop_it_by_hand(self):
        text = dev.describe(
            dev.DevServerStop(dev.STATE_UNSUPPORTED, 4242, 5173)
        )
        self.assertIn("taskkill /PID 4242 /T /F", text)

    def test_the_data_carries_state_pid_and_port(self):
        self.assertEqual(
            dev.as_data(dev.DevServerStop(dev.STATE_STOPPED, 4242, 5173)),
            {"state": "stopped", "pid": 4242, "port": 5173},
        )
        self.assertEqual(
            dev.as_data(dev.DevServerStop(dev.STATE_NONE, None, None)),
            {"state": "none", "pid": None, "port": None},
        )


class TestWindows(_Project):
    def test_windows_records_and_reports_but_signals_nothing(self):
        dev.record(self.dir, 4242, 5173)
        with (
            patch.object(dev, "_posix", return_value=False),
            # Windows has no os.killpg, so the mock creates it there.
            patch.object(dev.os, "killpg", create=True) as killpg,
        ):
            result = dev.stop(self.dir)
        self.assertEqual(
            result, dev.DevServerStop(dev.STATE_UNSUPPORTED, 4242, 5173)
        )
        killpg.assert_not_called()

    def test_windows_gets_no_session_options(self):
        with patch.object(dev, "_posix", return_value=False):
            self.assertEqual(dev.spawn_options(), {})
            dev.end_started(object())  # nothing to signal off POSIX


if __name__ == "__main__":
    unittest.main()
