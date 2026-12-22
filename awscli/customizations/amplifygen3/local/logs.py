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
"""``aws amplifygen3 local logs`` -- tail the local stack's logs.

The default reads the container's own output (``docker logs``). The
``backend-access`` and ``database`` log types read the NDJSON files the local
gateway writes inside the container. The deployed counterparts are
``logs get --log-type access`` (sampled, with the page's lines) and
``logs get --log-type database``.
"""

import collections
import json
import posixpath
import re
import subprocess

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.display import write_utf8
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local._config import (
    load_config,
    not_initialized_error,
)
from awscli.customizations.amplifygen3.local._runtime import (
    RuntimeHelpMixin,
    require_runtime_answers,
    require_runtime_installed,
    runtime_cli,
)
from awscli.customizations.amplifygen3.local._shared import (
    container_exists,
    container_not_running,
    removed_on_stop,
    stack_container_name,
)

__all__ = ['LocalLogsCommand']

# The log files the gateway writes inside the local container. When one
# fills up, its older lines move to <stem>.<UTC timestamp>[-N].ndjson beside it.
BACKEND_TELEMETRY_FILES = {
    'backend-access': '/var/log/amplify/telemetry/backend-access-log.ndjson',
    'database': '/var/log/amplify/telemetry/database-log.ndjson',
}

# The log types whose records carry a request_id; database records do not.
_REQUEST_ID_LOG_TYPES = ('backend-access',)


def _get_project_name():
    """Read the project name from amplify.local.json, or "" when it names none."""
    config = load_config()
    # load_config returns raw json.load output; guard a non-object top level or
    # non-dict "project" so a malformed config yields the caller's structured
    # not_initialized error rather than a raw AttributeError/TypeError.
    project = config.get("project") if isinstance(config, dict) else None
    if not isinstance(project, dict) or not project.get("name"):
        return ""
    return project["name"]


def _check_request_id(args, out):
    request_id = getattr(args, "request_id", None)
    if not request_id:
        return
    if args.log_type not in _REQUEST_ID_LOG_TYPES:
        out.error(
            "invalid_arguments",
            "--request-id requires --log-type backend-access.",
        )


def _rotated_files(container_name, live_path):
    """The rotated files of ``live_path``, oldest first.

    Raises ``RuntimeError`` with docker's message when the listing fails.
    """
    directory, name = posixpath.split(live_path)
    stem, ext = posixpath.splitext(name)
    pattern = re.compile(
        rf"^{re.escape(stem)}\.(\d{{8}}T\d{{6}}Z)(?:-(\d+))?{re.escape(ext)}$"
    )
    result = subprocess.run(
        [runtime_cli(), "exec", container_name, "ls", "-1", directory],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or "").strip())
    rotated = []
    for entry in result.stdout.splitlines():
        match = pattern.match(entry)
        if match:
            # Sort on (timestamp, N): as text, "...Z-1" would sort before "...Z".
            rotated.append((match.group(1), int(match.group(2) or 0), entry))
    return [
        posixpath.join(directory, entry) for _, _, entry in sorted(rotated)
    ]


def _read_lines(container_name, path, count):
    """The last ``count`` lines of ``path``.

    Returns None when the file is gone: a rotated file can be pruned between
    the listing and the read.
    """
    result = subprocess.run(
        [runtime_cli(), "exec", container_name, "tail", "-n", count, path],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        if "no such file" in (result.stderr or "").lower():
            return None
        raise RuntimeError((result.stderr or "").strip())
    return result.stdout.splitlines()


def _grep_lines(container_name, path, needle):
    """The lines of ``path`` that contain ``needle``, filtered in the container.

    The files can total hundreds of MiB, so only candidate lines are copied
    out. Returns None when the file is gone (pruned after the listing).
    """
    result = subprocess.run(
        [
            runtime_cli(),
            "exec",
            container_name,
            "grep",
            "-F",
            "-e",
            needle,
            path,
        ],
        capture_output=True,
        text=True,
    )
    # grep returns 1 for no match and 2 for an error.
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        if "no such file" in (result.stderr or "").lower():
            return None
        raise RuntimeError((result.stderr or "").strip())
    return result.stdout.splitlines()


def _matches_request_id(line, request_id):
    try:
        record = json.loads(line)
    except ValueError:
        return False
    return isinstance(record, dict) and record.get("request_id") == request_id


def _collect_lines(container_name, path, request_id, tail):
    """The lines to print, from the live file and, if needed, its rotated files.

    With a request id, every file is searched. Otherwise the live file is read
    first, and older files only until there are ``tail`` lines. A rotation
    during the read can skip or repeat a few lines.
    """
    if request_id:
        lines = []
        for candidate in _rotated_files(container_name, path) + [path]:
            lines.extend(
                _grep_lines(container_name, candidate, request_id) or []
            )
        return lines

    wanted = int(tail)
    lines = _read_lines(container_name, path, str(wanted)) or []
    if len(lines) >= wanted:
        return lines
    for rotated in reversed(_rotated_files(container_name, path)):
        older = _read_lines(container_name, rotated, str(wanted - len(lines)))
        lines = (older or []) + lines
        if len(lines) >= wanted:
            break
    return lines


def _follow_request(args, out, container_name, path, request_id):
    """Print one request's lines so far, then stream its new lines."""
    try:
        for rotated in _rotated_files(container_name, path):
            for line in _grep_lines(container_name, rotated, request_id) or []:
                if _matches_request_id(line, request_id):
                    write_utf8(line + "\n", flush=True)
    except RuntimeError as e:
        out.error("logs_failed", str(e))
        return
    # The live file is streamed from its first line, so no line falls between
    # the history above and the stream.
    stream = subprocess.Popen(
        [
            runtime_cli(),
            "exec",
            container_name,
            "tail",
            "-n",
            "+1",
            "-F",
            path,
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        for line in stream.stdout:
            if _matches_request_id(line, request_id):
                write_utf8(line, flush=True)
    except KeyboardInterrupt:
        stream.terminate()
        return
    if stream.wait() != 0:
        out.error(
            "logs_failed",
            "Failed to stream logs. Is the local backend running?",
        )


def _telemetry_logs(args, out, container_name):
    """Print a telemetry file from inside the container via `docker exec`."""
    log_type = args.log_type
    path = BACKEND_TELEMETRY_FILES[log_type]
    probe = subprocess.run(
        [runtime_cli(), "exec", container_name, "test", "-f", path],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if probe.returncode != 0:
        output = ((probe.stdout or "") + (probe.stderr or "")).strip()
        # `test -f` reports a missing file as a silent exit 1; the runtime's own
        # failures (stack stopped, daemon down, exec denied) always print a message.
        if probe.returncode == 1 and not output:
            out.warn(f"No {log_type} logs yet.")
        elif container_not_running(container_name):
            out.warn("The local backend is not running")
        else:
            _runtime_call_failed(out, container_name, output)
        return

    if not str(args.tail).isdigit():
        out.error(
            "invalid_arguments",
            f"--tail must be a non-negative number of lines for --log-type "
            f"{log_type}.",
        )
    request_id = getattr(args, "request_id", None)
    if getattr(args, "follow", False):
        if request_id:
            _follow_request(args, out, container_name, path, request_id)
            return
        # tail -F reopens the live name after a rotation, so a stream reads
        # only the live file.
        cmd = [
            runtime_cli(),
            "exec",
            container_name,
            "tail",
            "-n",
            str(args.tail),
            "-F",
            path,
        ]
        try:
            stream = subprocess.run(cmd)
        except KeyboardInterrupt:
            return
        if stream.returncode != 0:
            out.error(
                "logs_failed",
                "Failed to stream logs. Is the local backend running?",
            )
        return

    try:
        lines = _collect_lines(container_name, path, request_id, args.tail)
    except RuntimeError as e:
        out.error("logs_failed", str(e))
        return
    if not request_id:
        if lines:
            write_utf8("\n".join(lines) + "\n")
        return
    matches = [line for line in lines if _matches_request_id(line, request_id)]
    if not matches:
        out.warn(f"No {args.log_type} lines for request {request_id}.")
        return
    write_utf8("\n".join(matches) + "\n")


def _print_saved_logs(args, out, path):
    """Print the output `local stop` saved when it removed the stack container, as
    `docker logs` prints a stopped container's: the last `--tail` lines, or all of it
    for any other value (Docker reads one that is not a whole number as all), and
    with `--follow` it prints them and returns, as there is nothing more to stream."""
    tail = str(args.tail)
    try:
        with _localfs.open_read(
            _localfs.localfs(), path, binary=False, errors="replace"
        ) as f:
            lines = (
                collections.deque(f, maxlen=int(tail))
                if tail.isdigit()
                else list(f)
            )
    except OSError as e:
        out.error("logs_failed", str(e))
        return
    write_utf8("".join(lines))


def _runtime_call_failed(out, container_name, message):
    """Fail with ``message``, what a failed runtime call says, unless the runtime
    cannot list its containers and does not answer at all: then say that, in the
    words every local command uses."""
    if container_exists(container_name) is None:
        require_runtime_answers(out, for_stack=True, down_kind="logs_failed")
    out.error("logs_failed", message)


def cmd_logs(args, out):
    """Tail the local backend container's output or one of its log files."""
    _check_request_id(args, out)
    project = _get_project_name()
    if not project:
        not_initialized_error(out)
        return

    # Guard docker up front so an absent binary yields a structured error rather
    # than a raw FileNotFoundError from the docker logs calls below (the follow
    # branch's `except KeyboardInterrupt` would not catch it).
    require_runtime_installed(out, for_stack=True)
    container_name = stack_container_name(project)

    if getattr(args, "log_type", "container") in BACKEND_TELEMETRY_FILES:
        _telemetry_logs(args, out, container_name)
        return

    saved = removed_on_stop(container_name)
    if saved is not None:
        _print_saved_logs(args, out, saved)
        return

    cmd = [runtime_cli(), "logs", "--tail", str(args.tail)]
    if getattr(args, "follow", False):
        cmd.append("--follow")
    cmd.append(container_name)

    if getattr(args, "follow", False):
        # Stream directly to the terminal. Ctrl-C is the normal way to stop.
        try:
            stream = subprocess.run(cmd)
        except KeyboardInterrupt:
            return
        if stream.returncode != 0:
            _runtime_call_failed(
                out,
                container_name,
                "Failed to stream logs. Is the local backend running?",
            )
        return

    # One-shot: capture output (stderr merged) so we can classify failures.
    result = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    if result.returncode != 0:
        # `logs` reads a stopped container too, so only a missing one fails here.
        exists = container_exists(container_name)
        if exists is False:
            out.warn("The local backend is not running")
            return
        if exists is None:
            # The runtime cannot list its containers either: it may not answer at all.
            require_runtime_answers(
                out, for_stack=True, down_kind="logs_failed"
            )
        out.error("logs_failed", (result.stdout or "").strip())
        return

    write_utf8(result.stdout)


class LocalLogsCommand(RuntimeHelpMixin, LocalBaseCommand):
    NAME = 'logs'
    DESCRIPTION = (
        'Tail the local backend container\'s logs via "{runtime_cli} logs". Use --follow '
        'to stream new lines (Ctrl-C to stop) and --tail to control how many '
        'lines of history to show. Use --log-type backend-access or database '
        'to read the backend\'s request log or Postgres log instead, the same '
        'records the deployed backend delivers to CloudWatch.'
    )
    ARG_TABLE = [
        {
            'name': 'log-type',
            'choices': ['container', 'backend-access', 'database'],
            'default': 'container',
            'required': False,
            'help_text': (
                'Which log to read: ``container`` (the container\'s own '
                'output), ``backend-access`` (one JSON line per request), or '
                '``database`` (one JSON line per Postgres log line). '
                'Default: container.'
            ),
        },
        {
            'name': 'tail',
            'default': '100',
            'required': False,
            'help_text': (
                'Number of lines to show from the end (default: 100). For '
                '``backend-access`` and ``database``, continues into the '
                'rotated files when the current file has fewer lines; local '
                'history is limited to the few rotated files the backend keeps.'
            ),
        },
        {
            'name': 'follow',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': 'Follow log output (stream new lines).',
        },
        {
            'name': 'request-id',
            'required': False,
            'help_text': (
                'Show only the lines of the request with this ID. Requires '
                '``--log-type backend-access``; searches the current file and '
                'its rotated files. With --follow, then streams the request\'s '
                'new lines.'
            ),
        },
    ]

    REQUIRES_RUNTIME = True

    def _run(self, parsed_args, parsed_globals, out):
        cmd_logs(parsed_args, out)
