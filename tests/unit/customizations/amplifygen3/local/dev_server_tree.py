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
import signal
import subprocess
import sys
import textwrap
import threading
import time

from awscli.customizations.amplifygen3.local import _dev_server as dev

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


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class DevServer:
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
        return any(alive(pid) for pid in self.everyone)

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


def wait_gone(server, seconds=5.0):
    deadline = time.monotonic() + seconds
    while server.anyone_alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    return not server.anyone_alive()
