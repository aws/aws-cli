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
"""The frontend dev server `local run` starts, and how `local stop` ends it.

`run` starts the dev server as the leader of its own session, so it and
everything it spawns (a Nuxt dev server's workers, for one) share one
process group that can be signalled as a whole. It records the server's PID,
a fingerprint of when that process started, and its port in the `local`
section of amplify.local.json, and takes the record out again when the
server exits. `stop` reads the record and ends the group.

A record can outlive its process, and a PID can be given to a different one.
`stop` therefore signals a group only after checking that the recorded PID
still leads its own group and started when the record says it did. A process
group is signalled whole, so a wrong guess would end an unrelated program.

A dev server in its own session does not receive the terminal's Ctrl-C or
hang-up, so `run` forwards them (:func:`forwards_termination`,
:func:`end_group`).

Windows has no process groups to signal, and a PID cannot be checked there
without a library the CLI does not ship, so it records and reports the dev
server but leaves ending it to the user.
"""

import contextlib
import json
import os
import signal
import subprocess
import threading
import time
from collections import namedtuple

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.local._config import CONFIG_FILENAME
from awscli.customizations.amplifygen3.local._shared import (
    ensure_local_config_gitignored,
    read_json_object,
    write_json_object,
)

#: The `local` key of amplify.local.json that records the running dev server.
DEV_SERVER_KEY = "frontend_server"

#: What a stopped dev server was told, in order, and how long each is given
#: (seconds) before the next: what `stop` sends, and what `run` sends on Ctrl-C.
STOP_PLAN = (
    ((signal.SIGTERM, 5.0), (signal.SIGKILL, 3.0))
    if os.name == "posix"
    else ()
)
INTERRUPT_PLAN = (
    ((signal.SIGINT, 5.0), (signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0))
    if os.name == "posix"
    else ()
)

DevServerRecord = namedtuple("DevServerRecord", "pid started port")

#: `state` is one of the STATE_* names below; `pid` and `port` are the recorded ones.
DevServerStop = namedtuple("DevServerStop", "state pid port")

#: Nothing recorded: no dev server `run` started is known.
STATE_NONE = "none"
#: The recorded dev server was running and its process group has been ended.
STATE_STOPPED = "stopped"
#: A record, but its process is gone: it had already ended.
STATE_ALREADY_GONE = "already_gone"
#: The recorded PID is now another process, so it was left alone.
STATE_NOT_OURS = "not_ours"
#: The group is still there after SIGKILL (or this user may not signal it).
STATE_NOT_STOPPED = "not_stopped"
#: Windows: recorded but not verifiable or endable from here.
STATE_UNSUPPORTED = "unsupported"


def _posix():
    """Whether process groups exist here: everywhere but Windows."""
    return os.name == "posix"


def spawn_options():
    """The `subprocess.Popen` options that make the dev server its own process group.

    A new session (not just a new group) because the dev server then has no
    controlling terminal, so reading the terminal's input or setting its modes,
    as dev servers with keyboard shortcuts do, never stops it as a background job.
    """
    return {"start_new_session": True} if _posix() else {}


def _is_port(value):
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= 65535
    )


def _is_pid(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _config_path(project_dir):
    from pathlib import Path

    return Path(project_dir) / CONFIG_FILENAME


def _linux_start_ticks(pid):
    """When `pid` started as Linux counts it, in clock ticks since boot, or None.

    Read from /proc, so it needs no `ps`, which a minimal container may not have.
    The command's name is in parentheses and may hold spaces and parentheses
    itself, so the fields are counted from the last closing one: `starttime`,
    the 22nd field of the line, is the 20th after it.
    """
    try:
        with open(
            f"/proc/{pid}/stat", encoding="utf-8", errors="replace"
        ) as f:
            stat = f.read()
        return "ticks:" + stat.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def process_started(pid):
    """When process `pid` started, as a string to compare, or None when that cannot be read.

    The PID alone cannot say whether a process is the one `run` started: after
    a restart or enough forks the number is reused. This and the PID together
    can. From /proc where there is one, else from `ps`, pinned to the C locale
    so the same process reads the same way twice.
    """
    ticks = _linux_start_ticks(pid)
    if ticks is not None:
        return ticks
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            env=dict(os.environ, LC_ALL="C"),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def read_record(project_dir):
    """The dev server amplify.local.json in `project_dir` records, or None."""
    local = read_json_object(_config_path(project_dir)).get("local")
    entry = local.get(DEV_SERVER_KEY) if isinstance(local, dict) else None
    if not isinstance(entry, dict) or not _is_pid(entry.get("pid")):
        return None
    started = entry.get("started")
    port = entry.get("port")
    return DevServerRecord(
        entry["pid"],
        started if isinstance(started, str) and started else None,
        port if _is_port(port) else None,
    )


def _update(project_dir, update):
    """Apply `update(local)` to the `local` section and write the file back.

    Returns False when the file could not be read as a JSON object or written:
    this is a record kept for `stop`'s sake, so it never fails the command.
    """
    path = _config_path(project_dir)
    try:
        fs = _localfs.localfs()
        if fs.exists(path):
            doc = json.loads(_localfs.read_text(fs, path))
            if not isinstance(doc, dict):
                # Not ours to rewrite: the file is left as it is, as `run` leaves
                # it when it records the dev server's port.
                return False
        else:
            doc = {}
        local = doc.get("local") if isinstance(doc.get("local"), dict) else {}
        if not update(local):
            return True
        doc["local"] = local
        write_json_object(path, doc)
        ensure_local_config_gitignored(path.parent)
    except (OSError, ValueError):
        return False
    return True


def record(project_dir, pid, port):
    """Record the dev server `run` started. Returns whether it was written."""
    if not _is_pid(pid):
        return False
    entry = {
        "pid": pid,
        "started": process_started(pid),
        "port": port if _is_port(port) else None,
    }

    def update(local):
        local[DEV_SERVER_KEY] = entry
        return True

    return _update(project_dir, update)


def forget(project_dir, pid):
    """Drop the record of the dev server with this `pid`, if that is the one recorded."""

    def update(local):
        entry = local.get(DEV_SERVER_KEY)
        if isinstance(entry, dict) and entry.get("pid") == pid:
            del local[DEV_SERVER_KEY]
            return True
        return False

    return _update(project_dir, update)


def is_recorded(project_dir, pid):
    """Whether the dev server with this `pid` is still the one recorded."""
    found = read_record(project_dir)
    return found is not None and found.pid == pid


def group_alive(pgid):
    """Whether any process is left in process group `pgid`."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_until_gone(
    pgid, seconds, sleep=time.sleep, clock=time.monotonic, reap=None
):
    deadline = clock() + seconds
    while True:
        # A process that has exited stays in its group as a zombie until its
        # parent collects it, and a group with one is still "alive". The caller
        # that is that parent says how to collect it.
        if reap is not None:
            reap()
        if not group_alive(pgid):
            return True
        if clock() >= deadline:
            return False
        sleep(0.05)


def end_group(pgid, plan, sleep=time.sleep, clock=time.monotonic, reap=None):
    """Send process group `pgid` each signal of `plan` until it is gone.

    `plan` is `((signal, seconds), ...)`: the signal, then how long to let the
    group exit before the next. A second Ctrl-C while waiting skips to the
    last signal, which is how a person says "now". `reap` collects the group
    leader when the caller is its parent. Returns whether the group is gone.
    """
    for index, (sig, seconds) in enumerate(plan):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        try:
            if _wait_until_gone(pgid, seconds, sleep, clock, reap):
                return True
        except KeyboardInterrupt:
            if index < len(plan) - 1:
                return end_group(pgid, plan[-1:], sleep, clock, reap)
            raise
    return not group_alive(pgid)


def _whose(rec):
    """Whether the recorded process is still the one `run` started: 'gone', 'ours' or 'not_ours'."""
    if rec.pid == os.getpid():
        return "not_ours"
    try:
        pgid = os.getpgid(rec.pid)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "not_ours"  # a process of another user is not one `run` started
    if pgid != rec.pid:
        return "not_ours"  # `run` made it the leader of its own group
    if pgid == os.getpgrp():
        # `run` started the dev server in a new session, so a group this process
        # belongs to (a shell's job, say) is never it, and signalling it would end us.
        return "not_ours"
    if rec.started is not None:
        now = process_started(rec.pid)
        if now is not None and now != rec.started:
            return "not_ours"
    return "ours"


def stop(project_dir, plan=None, sleep=time.sleep, clock=time.monotonic):
    """End the dev server `run` recorded in `project_dir`. Returns a :class:`DevServerStop`.

    The record is removed whenever it names nothing that is still running, and
    before the group is signalled when it does, so a `run` that sees its dev
    server end knows that `stop` ended it.
    """
    rec = read_record(project_dir)
    if rec is None:
        return DevServerStop(STATE_NONE, None, None)
    if not _posix():
        return DevServerStop(STATE_UNSUPPORTED, rec.pid, rec.port)
    verdict = _whose(rec)
    if verdict != "ours":
        forget(project_dir, rec.pid)
        state = STATE_ALREADY_GONE if verdict == "gone" else STATE_NOT_OURS
        return DevServerStop(state, rec.pid, rec.port)
    forget(project_dir, rec.pid)
    gone = end_group(
        rec.pid, STOP_PLAN if plan is None else plan, sleep, clock
    )
    return DevServerStop(
        STATE_STOPPED if gone else STATE_NOT_STOPPED, rec.pid, rec.port
    )


def end_started(proc):
    """End the process group of `proc`, a dev server `run` just started, on Ctrl-C.

    Does nothing off POSIX or for a process that has no PID to signal. Reaps
    the leader afterwards so it does not linger as a zombie.
    """
    pid = getattr(proc, "pid", None)
    if not _posix() or not _is_pid(pid):
        return
    end_group(pid, INTERRUPT_PLAN, reap=proc.poll)
    try:
        proc.wait(timeout=2)
    except (subprocess.SubprocessError, OSError):
        pass


@contextlib.contextmanager
def forwards_termination(ignore_repeats=False):
    """Make SIGTERM and SIGHUP end the CLI the way Ctrl-C does, by raising KeyboardInterrupt.

    The dev server is in its own session, so a hang-up (the terminal closing)
    and a SIGTERM reach `run` and not it. Raising KeyboardInterrupt in `run`
    sends them down the path Ctrl-C already takes, which ends the dev server's
    group. `local db connect` uses it the same way for the psql it runs in the
    stack (`_db.psql_interactive`). Only the main thread may install signal
    handlers; elsewhere nothing changes.

    With ``ignore_repeats``, the first of these signals makes both ignored
    until the block exits, so cleanup inside the block runs to its end: a
    closing terminal sends a shell's jobs two hang-ups, a fraction of a
    millisecond apart.
    """
    if (
        not _posix()
        or threading.current_thread() is not threading.main_thread()
    ):
        yield
        return

    def interrupt(signum, frame):
        if ignore_repeats:
            for sig in previous:
                signal.signal(sig, signal.SIG_IGN)
        raise KeyboardInterrupt

    previous = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            previous[sig] = signal.signal(sig, interrupt)
        except (ValueError, OSError):
            continue
    try:
        yield
    finally:
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


def describe(result):
    """One line saying what `stop` did to the dev server, or None when there was none."""
    where = []
    if result.pid is not None:
        where.append(f"pid {result.pid}")
    if result.port:
        where.append(f"port {result.port}")
    detail = f" ({', '.join(where)})" if where else ""
    return {
        STATE_STOPPED: f"Stopped the frontend dev server{detail}.",
        STATE_ALREADY_GONE: f"The frontend dev server{detail} had already exited.",
        STATE_NOT_OURS: (
            f"The recorded frontend dev server{detail} is now another process, so it was left running."
        ),
        STATE_NOT_STOPPED: f"The frontend dev server{detail} did not stop.",
        STATE_UNSUPPORTED: (
            f"A frontend dev server was recorded{detail}. Stop it with "
            f"'taskkill /PID {result.pid} /T /F' if it is still running."
        ),
    }.get(result.state)


def as_data(result):
    """`stop`'s result as the JSON `frontend` member: the state, the PID and the port."""
    return {"state": result.state, "pid": result.pid, "port": result.port}
