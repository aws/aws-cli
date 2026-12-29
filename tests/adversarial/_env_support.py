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
"""Shared helpers of the environment/setup suites (``test_env_*.py``).

* :func:`verdict` is the single assertion of every env case: the global
  invariants of ``oracles.py`` plus the env-specific extras below, all
  reported together.
* :data:`EXPECTATIONS` maps the outcome tags the case tables use
  (``config``/``ok``/``hard``/...) to :class:`oracles.Expect` keywords.
  ``config`` follows the CONTRACT: a bad setting is a configuration error
  (rc 253) raised before any request.
* :class:`LoopbackHTTP` and :class:`RawServer` are loopback-only servers
  for the credential endpoints (IMDS, container) and for socket/TLS faults
  the stub cannot produce; they bind 127.0.0.1 only.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import socket
import ssl
import stat
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from localstub.ca import TLSProxyCA

from tests.adversarial.harness.oracles import (
    BUILTIN_LEAK_PATTERNS,
    TRACEBACK,
    Expect,
    Finding,
    InvariantViolation,
    check_invariants,
    format_findings,
)
from tests.adversarial.harness.runner import Reply, aws_command

STS_ARGV = ('sts', 'get-caller-identity')
ACCOUNT = '123456789012'
IDENTITY = {
    'UserId': 'AIDAADVERSARIALUSER',
    'Account': ACCOUNT,
    'Arn': f'arn:aws:iam::{ACCOUNT}:user/adv',
}
STS_REPLY = Reply(IDENTITY)

#: A header name every injection value tries to smuggle into a request.
INJECTED_HEADER = 'x-adv-injected'
INJECTION = f'adv\r\n{INJECTED_HEADER}: 1'

#: Secondary secrets handed to the CLI by credential sources; they must
#: never show up in output, files or (raw) on the wire.
PROCESS_SECRET = 'advProcessSecretSentinel0b1c2d3e4f5a6b7c'
SESSION_TOKEN = 'advSessionTokenSentinel9e8d7c6b5a4f3e2d1c'
CONTAINER_SECRET = 'advContainerSecretSentinel1a2b3c4d5e6f7a'
IMDS_SECRET = 'advImdsSecretSentinel5f4e3d2c1b0a9f8e7d6c'
ROLE_SECRET = 'advRoleSecretSentinel3c4d5e6f7a8b9c0d1e2f'
#: Assumed-role credentials are cached in ~/.aws/cli/cache by design, so
#: ROLE_SECRET is not a leak sentinel for files.
ALL_SECRETS = (
    PROCESS_SECRET,
    SESSION_TOKEN,
    CONTAINER_SECRET,
    IMDS_SECRET,
)

NO_CREDS_ENV: dict[str, str | None] = {
    'AWS_ACCESS_KEY_ID': None,
    'AWS_SECRET_ACCESS_KEY': None,
}

#: Outcome tags -> Expect keywords.
EXPECTATIONS: dict[str, dict[str, Any]] = {
    # CONTRACT 'config': rc 253, nothing sent.
    'config': {'category': 'config', 'max_requests': 0},
    # The run must succeed.
    'ok': {'rc': 0},
    # Success, or a clean configuration error before any request.
    'ok-or-config': {'rc': {0, 253}},
    # A clean parameter rejection before any request.
    'param': {'rejected_client_side': True},
    # Only the global (hard) invariants.
    'hard': {},
}


def expect_for(tag: str, **overrides: Any) -> Expect:
    kwargs = dict(EXPECTATIONS[tag])
    kwargs.setdefault('secrets', ALL_SECRETS)
    kwargs.update(overrides)
    return Expect(**kwargs)


#: Raw builtin/library exception texts that oracles.BUILTIN_LEAK_PATTERNS
#: misses, seen as the CLI's whole error message in env cases (triage found
#: them hiding behind contract-only C2 verdicts).  None names the setting,
#: file or source at fault.  Matched against the CLI's own ``[ERROR]:``
#: lines only: interpreter start-up errors (a bogus PYTHONIOENCODING) are
#: not the CLI's.
ENV_LEAK_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p)
    for p in (
        r'list indices must be integers',  # TypeError (container creds)
        r'can only concatenate',  # TypeError (non-string credential value)
        r'must be a string or character stream',  # dateutil TypeError
        r'Unknown string format:',  # dateutil ParserError (Expiration)
        r'unknown encoding:',  # LookupError (AWS_CLI_FILE_ENCODING)
        r'No closing quotation',  # shlex ValueError (process, pager)
        r'\[ERROR\]: Invalid IPv6 URL$',  # bare urllib.parse ValueError
    )
)
ERROR_LINE = re.compile(r'^.*\[ERROR\]:.*$', re.M)


def extra_findings(
    result: Any,
    *,
    stderr_captured: bool = True,
    injected_header: bool = True,
) -> list[Finding]:
    """Env-suite invariants on top of oracles.check_invariants.

    E1: a failing run says why (non-empty stderr) unless stderr is not
    ours to read.  E2: no header smuggled from a value (CR/LF injection).
    E3: Python's 'Exception ignored' shutdown noise never reaches users.
    E10: none of :data:`ENV_LEAK_PATTERNS` is the error text.
    """
    findings = []
    shown = result.stderr if stderr_captured else result.stdout
    if '--debug' not in result.argv:
        lines = [m.group(0).rstrip('\r') for m in ERROR_LINE.finditer(shown)]
        leaked = [
            p.pattern
            for p in ENV_LEAK_PATTERNS
            if any(p.search(line) for line in lines)
        ]
        if leaked:
            findings.append(
                Finding(
                    'hard',
                    'E10',
                    f'raw library exception text in the error: {leaked}',
                )
            )
    if not stderr_captured and '--debug' not in result.argv:
        # stdout is a terminal transcript (stderr merged into it).
        leaked = [p for p in BUILTIN_LEAK_PATTERNS if p in result.stdout]
        if leaked:
            findings.append(
                Finding(
                    'hard',
                    'H2',
                    f'raw builtin exception text on the terminal: {leaked}',
                )
            )
        if TRACEBACK in result.stdout:
            findings.append(
                Finding('hard', 'H1', 'Python traceback on the terminal')
            )
    if (
        stderr_captured
        and not result.timed_out
        and result.rc not in (0, 130)
        and not result.stderr.strip()
    ):
        findings.append(
            Finding(
                'contract',
                'E1',
                f'rc {result.rc} with an empty error message on stderr',
            )
        )
    if injected_header:
        for call in result.requests:
            names = {k.lower() for k, _ in call.request.headers.items()}
            if INJECTED_HEADER in names:
                findings.append(
                    Finding(
                        'hard',
                        'E2',
                        f'request {call.index} carries the injected header '
                        f'{INJECTED_HEADER!r} (CR/LF from a setting)',
                    )
                )
                break
    if re.search(r"\[ERROR\]: '[^'\n]*'\s*$", result.stderr):
        findings.append(
            Finding(
                'hard',
                'E6',
                'the error message is a bare quoted token (a KeyError '
                'leaked as the message)',
            )
        )
    if 'Exception ignored' in result.stderr:
        findings.append(
            Finding(
                'hard',
                'E3',
                "interpreter 'Exception ignored' noise on stderr",
            )
        )
    return findings


def verdict(
    result: Any,
    expect: Expect | None = None,
    *,
    extra: Iterable[Finding] = (),
    stderr_captured: bool = True,
    **kwargs: Any,
) -> None:
    """The one assertion of an env case (invariants + env extras)."""
    if expect is None:
        kwargs.setdefault('secrets', ALL_SECRETS)
        expect = Expect(**kwargs)
    findings = check_invariants(result, expect)
    findings += extra_findings(result, stderr_captured=stderr_captured)
    findings += list(extra)
    if findings:
        # argv may carry surrogate-escaped bytes; xdist must serialize it.
        message = format_findings(result, findings)
        message = message.encode('utf-8', 'backslashreplace').decode('utf-8')
        raise InvariantViolation(message, findings)


# -- command wrappers ------------------------------------------------------
def shell_command(script: str) -> list[str]:
    """A bash wrapper around the CLI: ``"$@"`` is the CLI and its argv.

    Used for stdio cases the runner's pipes cannot express (closed fds,
    /dev/full, pipes closed early).  bash is not Python, so the guard
    only watches the CLI process itself.
    """
    return ['/bin/bash', '-c', script, 'advwrap', *aws_command()]


#: Runs the CLI on a pseudo-terminal (stdin, stdout and stderr), copies
#: the terminal output to stdout and exits with the CLI's status, so
#: pager code paths (which need a tty stdout) run.  The runner's own
#: ``tty=True`` only puts stdin on a pty.
PTY_WRAPPER = r"""
import os, pty, sys
argv = sys.argv[1:]
pid, fd = pty.fork()
if pid == 0:
    os.execv(argv[0], argv)
out = bytearray()
while True:
    try:
        chunk = os.read(fd, 65536)
    except OSError:
        break
    if not chunk:
        break
    os.write(1, chunk)
_, status = os.waitpid(pid, 0)
code = os.waitstatus_to_exitcode(status)
sys.exit(128 - code if code < 0 else code)
"""

#: What the pty wrapper itself execs (the CLI entry point).
PTY_EXECS = frozenset({'aws', os.path.basename(aws_command()[0])})


def pty_run_kwargs() -> dict[str, Any]:
    """runner kwargs that run the CLI under :data:`PTY_WRAPPER`."""
    return {'command': [sys.executable, '-c', PTY_WRAPPER, *aws_command()]}


def cli_pid(sandbox: Any) -> int | None:
    """The pid of the CLI of the sandbox's current run (from the guard
    log: the first process that loaded the guard)."""
    log = sandbox.logs / f'guard-{sandbox._run_index}.jsonl'
    try:
        lines = log.read_text('utf-8', 'replace').splitlines()
    except OSError:
        return None
    for line in lines:
        with contextlib.suppress(ValueError):
            record = json.loads(line)
            if record.get('event') == 'guard_active':
                return int(record['pid'])
    return None


def interrupt_on_request(
    sandbox: Any, reply: Any = STS_REPLY, sig: int = signal.SIGINT
) -> Callable[[Any], Any]:
    """A replies= callback that signals the CLI when its request arrives
    (pair it with a ``faults.delay`` so the reply is still pending)."""
    sent = []

    def respond(call: Any) -> Any:
        if not sent:
            pid = cli_pid(sandbox)
            if pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, sig)
                sent.append(pid)
        return reply

    respond.sent = sent
    return respond


# -- files -------------------------------------------------------------------
def write_script(sandbox: Any, name: str, body: str) -> Path:
    """An executable /bin/sh script under ``fs/work/bin``."""
    return sandbox.write(
        f'work/bin/{name}', '#!/bin/sh\n' + body + '\n', mode=0o755
    )


def make_fifo(sandbox: Any, relative: str) -> Path:
    path = sandbox.fs / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path)
    return path


def unreadable(sandbox: Any, relative: str, content: str = 'x') -> Path:
    path = sandbox.write(relative, content)
    path.chmod(0)
    return path


def is_root() -> bool:
    return hasattr(os, 'geteuid') and os.geteuid() == 0


def restore_modes(root: Path) -> None:
    """Make a sandbox tree removable again after permission cases."""
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        for name in dirnames:
            path = Path(dirpath) / name
            with contextlib.suppress(OSError):
                if not path.is_symlink():
                    path.chmod(stat.S_IRWXU)
        for name in filenames:
            path = Path(dirpath) / name
            with contextlib.suppress(OSError):
                if not path.is_symlink() and path.is_file():
                    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def creds_json(
    secret: str = PROCESS_SECRET,
    *,
    expiration: str | None = '2099-01-01T00:00:00Z',
    version: Any = 1,
    **extra: Any,
) -> str:
    data: dict[str, Any] = {
        'Version': version,
        'AccessKeyId': 'AKIAADVPROCESSKEY001',
        'SecretAccessKey': secret,
        'SessionToken': 'advProcessSessionToken',
    }
    if expiration is not None:
        data['Expiration'] = expiration
    data.update(extra)
    return json.dumps(data)


# -- loopback servers ------------------------------------------------------
@dataclass
class Seen:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


Route = Callable[[Seen], tuple[int, Mapping[str, str], bytes]]


class LoopbackHTTP:
    """A plain-HTTP server on 127.0.0.1 answering through ``route``.

    For IMDS (``AWS_EC2_METADATA_SERVICE_ENDPOINT``) and container
    credentials (``AWS_CONTAINER_CREDENTIALS_FULL_URI``); pair it with
    ``NO_PROXY=127.0.0.1`` so the CLI does not send it to the proxy.
    """

    def __init__(self, route: Route) -> None:
        self.route = route
        self.seen: list[Seen] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args: Any) -> None:
                pass

            def _handle(self) -> None:
                length = int(self.headers.get('Content-Length') or 0)
                body = self.rfile.read(length) if length else b''
                seen = Seen(
                    self.command,
                    self.path,
                    {k.lower(): v for k, v in self.headers.items()},
                    body,
                )
                outer.seen.append(seen)
                try:
                    status, headers, data = outer.route(seen)
                except Exception as error:  # noqa: BLE001 - test server
                    status, headers, data = 500, {}, repr(error).encode()
                if status is None:
                    # Hang up without answering.
                    self.close_connection = True
                    return
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_PUT = do_POST = _handle

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f'http://{host}:{port}'

    def __enter__(self) -> LoopbackHTTP:
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


def imds_route(
    *,
    role: str = 'adv-role',
    creds: bytes | None = None,
    token_status: int = 200,
    region: str = 'us-west-2',
) -> Route:
    """An IMDSv2 emulation; ``creds`` overrides the credentials body."""
    body = creds
    if body is None:
        body = json.dumps(
            {
                'Code': 'Success',
                'AccessKeyId': 'AKIAADVIMDSKEY000001',
                'SecretAccessKey': IMDS_SECRET,
                'Token': 'advImdsToken',
                'Expiration': '2099-01-01T00:00:00Z',
            }
        ).encode()

    def route(seen: Seen) -> tuple[int, Mapping[str, str], bytes]:
        path = seen.path.split('?')[0]
        if path.endswith('/latest/api/token'):
            return token_status, {}, b'advImdsSessionToken'
        if path.endswith('/iam/security-credentials/'):
            return 200, {}, role.encode()
        if '/iam/security-credentials/' in path:
            return 200, {}, body
        if path.endswith('/placement/region'):
            return 200, {}, region.encode()
        if path.endswith('/dynamic/instance-identity/document'):
            return 200, {}, json.dumps({'region': region}).encode()
        return 404, {}, b''

    return route


def static_route(
    status: int, body: bytes, headers: Mapping[str, str] | None = None
) -> Route:
    def route(seen: Seen) -> tuple[int, Mapping[str, str], bytes]:
        return status, headers or {}, body

    return route


def container_creds(secret: str = CONTAINER_SECRET) -> bytes:
    return json.dumps(
        {
            'AccessKeyId': 'AKIAADVCONTAINERKEY1',
            'SecretAccessKey': secret,
            'Token': 'advContainerToken',
            'Expiration': '2099-01-01T00:00:00Z',
        }
    ).encode()


STS_XML = (
    '<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/'
    '2011-06-15/"><GetCallerIdentityResult>'
    f'<UserId>{IDENTITY["UserId"]}</UserId>'
    f'<Account>{ACCOUNT}</Account><Arn>{IDENTITY["Arn"]}</Arn>'
    '</GetCallerIdentityResult><ResponseMetadata><RequestId>adv</RequestId>'
    '</ResponseMetadata></GetCallerIdentityResponse>'
).encode()


def http_ok(body: bytes = STS_XML) -> bytes:
    return (
        b'HTTP/1.1 200 OK\r\nContent-Type: text/xml\r\n'
        b'Content-Length: ' + str(len(body)).encode() + b'\r\n'
        b'Connection: close\r\n\r\n' + body
    )


def _read_request(conn: socket.socket, limit: int = 1 << 20) -> bytes:
    data = b''
    while b'\r\n\r\n' not in data and len(data) < limit:
        chunk = conn.recv(65536)
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b'\r\n\r\n')
    length = 0
    for line in head.split(b'\r\n')[1:]:
        name, _, value = line.partition(b':')
        if name.strip().lower() == b'content-length':
            with contextlib.suppress(ValueError):
                length = int(value.strip())
    while len(rest) < length:
        chunk = conn.recv(65536)
        if not chunk:
            break
        rest += chunk
    return data


class RawServer:
    """A loopback TCP server whose ``behavior(conn)`` handles each
    connection (TLS or not) -- for faults below HTTP.

    Behaviors live in :data:`RAW_BEHAVIORS`.  ``tls`` wraps accepted
    sockets with a certificate the CLI does not trust.
    """

    def __init__(
        self,
        behavior: Callable[[socket.socket], None],
        *,
        tls: bool = False,
    ) -> None:
        self.behavior = behavior
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.listener.settimeout(0.2)
        self.connections = 0
        self.errors: list[str] = []
        self._stop = threading.Event()
        self._context: ssl.SSLContext | None = None
        if tls:
            self._context = TLSProxyCA().issue_context('127.0.0.1')
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self._workers: list[threading.Thread] = []

    @property
    def port(self) -> int:
        return self.listener.getsockname()[1]

    @property
    def url(self) -> str:
        return f'https://127.0.0.1:{self.port}'

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except (TimeoutError, OSError):
                continue
            self.connections += 1
            worker = threading.Thread(
                target=self._handle, args=(conn,), daemon=True
            )
            worker.start()
            self._workers.append(worker)

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(20)
        try:
            if self._context is not None:
                conn = self._context.wrap_socket(conn, server_side=True)
            self.behavior(conn)
        except (OSError, ssl.SSLError) as error:
            self.errors.append(repr(error))
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    def __enter__(self) -> RawServer:
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stop.set()
        self.thread.join(5)
        self.listener.close()
        for worker in self._workers:
            worker.join(2)


def _close(conn: socket.socket) -> None:
    conn.close()


def _reset(conn: socket.socket) -> None:
    conn.setsockopt(
        socket.SOL_SOCKET,
        socket.SO_LINGER,
        b'\x01\x00\x00\x00\x00\x00\x00\x00',
    )
    conn.close()


def _garbage(conn: socket.socket) -> None:
    conn.sendall(b'\x00\xffNOT TLS AT ALL\r\n' * 64)


def _silent(conn: socket.socket) -> None:
    # Accept and never say anything (bounded by the CLI's timeouts).
    with contextlib.suppress(OSError):
        conn.recv(65536)
    threading.Event().wait(8)


def _reset_after_request(conn: socket.socket) -> None:
    _read_request(conn)
    _reset(conn)


def _answer(conn: socket.socket) -> None:
    _read_request(conn)
    conn.sendall(http_ok())


def _half_response(conn: socket.socket) -> None:
    _read_request(conn)
    conn.sendall(http_ok()[:60])
    _reset(conn)


def _bad_status_line(conn: socket.socket) -> None:
    _read_request(conn)
    conn.sendall(b'HTTP/9.9 abc NOPE\r\n\r\n')


def _huge_header(conn: socket.socket) -> None:
    _read_request(conn)
    conn.sendall(
        b'HTTP/1.1 200 OK\r\nX-Big: ' + b'a' * (1 << 20) + b'\r\n'
        b'Content-Length: 0\r\n\r\n'
    )


RAW_BEHAVIORS: dict[str, Callable[[socket.socket], None]] = {
    'close-on-accept': _close,
    'reset-on-accept': _reset,
    'garbage': _garbage,
    'silent': _silent,
    'reset-after-request': _reset_after_request,
    'answer': _answer,
    'half-response': _half_response,
    'bad-status-line': _bad_status_line,
    'huge-header': _huge_header,
}
