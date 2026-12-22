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
"""Run the CLI as a subprocess against a fresh stub, observe everything.

Each :func:`run` starts its own localstub server + TLS intercept proxy
(about 4 ms), runs the CLI command (``AWS_TEST_COMMAND`` or the ``aws``
script of the running venv) in a new session / process group with the
sandbox environment, stdin ``/dev/null`` unless bytes or a pty are given,
and kills the whole group at the hard timeout.  Requests are decoded with
wire.py; replies are scripted (``replies=``) or generated from the output
shape.  After ``request_cap`` requests the stub answers status 599
(``REQUEST_CAP_STATUS``) so a looping CLI cannot run away.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import pty
import shlex
import signal
import sys
import time
import traceback
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from localstub import (
    AsyncHTTPTestServer,
    AsyncTLSInterceptProxy,
    HTTPResponse,
    RecordedHTTPRequest,
)
from localstub.handlers import handle_expect_header

from tests.adversarial.harness import responsegen
from tests.adversarial.harness.catalog import load_catalog
from tests.adversarial.harness.sandbox import FileEntry, Sandbox
from tests.adversarial.harness.wire import WireProtocol, WireUnsupported

DEFAULT_TIMEOUT = 30.0
DEFAULT_REQUEST_CAP = 50
REQUEST_CAP_STATUS = 599
REQUEST_CAP_BODY = b'adversarial-request-cap-exceeded'
OUTPUT_LIMIT = 64 * 1024 * 1024
TIMEOUT_RC = -int(signal.SIGKILL)


@dataclass(frozen=True)
class Reply:
    """A service reply in parsed (botocore) form.

    A ``parsed`` dict with ``Error.Code`` is an error (status 400 unless
    ``status``); otherwise the operation's success.  ``headers`` override
    the serialized ones.
    """

    parsed: Mapping[str, Any] = field(default_factory=dict)
    status: int | None = None
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AutoReply:
    """Generate the reply from the decoded operation's output shape."""

    mode: str = 'minimal'  # minimal | maximal | boundary
    pagination_token: str | None = None


#: The reply types a responder accepts.
ReplyLike = Reply | AutoReply | Mapping | HTTPResponse


@dataclass(frozen=True)
class Call:
    """One request the CLI sent, decoded to its operation (or not)."""

    index: int
    service: str | None
    operation: str | None
    params: dict[str, Any] | None
    request: RecordedHTTPRequest
    decode_error: str | None = None

    @property
    def host(self) -> str:
        return self.request.headers.get('host', '')


@dataclass
class RunResult:
    argv: tuple[str, ...]
    command: tuple[str, ...]
    stdout_bytes: bytes
    stderr_bytes: bytes
    rc: int
    requests: tuple[Call, ...]
    raw_requests: tuple[RecordedHTTPRequest, ...]
    elapsed: float
    files_written: dict[str, FileEntry | None]
    blocked_connects: tuple[dict, ...]
    outside_writes: tuple[dict, ...]
    execs: tuple[dict, ...]
    timed_out: bool
    request_cap_hit: bool
    guard_active: bool
    awscli_file: str | None
    harness_errors: tuple[str, ...]
    env_overrides: dict[str, str | None]
    env: dict[str, str] = field(repr=False)
    sandbox: Sandbox = field(repr=False)
    case_id: str | None = None
    seed: int | str | None = None
    fault: str | None = None
    timeout: float = DEFAULT_TIMEOUT
    stdin_kind: str = 'devnull'

    @property
    def stdout(self) -> str:
        return self.stdout_bytes.decode('utf-8', 'replace')

    @property
    def stderr(self) -> str:
        return self.stderr_bytes.decode('utf-8', 'replace')

    @property
    def operations(self) -> list[str]:
        return [c.operation or '?' for c in self.requests]

    def written_paths(self) -> list[Path]:
        """Absolute paths of files created or changed by the run."""
        return [
            self.sandbox.fs / rel
            for rel, entry in self.files_written.items()
            if entry is not None and entry.kind == 'file'
        ]

    def repro(self) -> str:
        lines = [
            f'argv: {shlex.join(self.command + self.argv)}',
            f'env overrides: {self.env_overrides!r}',
            f'seed: {self.seed!r}  case: {self.case_id!r}',
            f'fault: {self.fault}  stdin: {self.stdin_kind}  '
            f'timeout: {self.timeout}s',
            f'sandbox: {self.sandbox.root}',
        ]
        return '\n'.join(lines)

    def describe(self, limit: int = 2000) -> str:
        requests = [
            f'  [{c.index}] {c.request.method} {c.host} '
            f'{c.service}.{c.operation}'
            + (f' (decode error: {c.decode_error})' if c.decode_error else '')
            for c in self.requests[:20]
        ]
        if len(self.requests) > 20:
            requests.append(f'  ... {len(self.requests) - 20} more')
        return '\n'.join(
            [
                self.repro(),
                f'rc: {self.rc}  elapsed: {self.elapsed:.2f}s  '
                f'timed_out: {self.timed_out}  '
                f'cap_hit: {self.request_cap_hit}  '
                f'guard_active: {self.guard_active}',
                f'stdout ({len(self.stdout_bytes)} bytes): '
                f'{self.stdout[:limit]!r}',
                f'stderr ({len(self.stderr_bytes)} bytes): '
                f'{self.stderr[:limit]!r}',
                f'requests ({len(self.requests)}):',
                *requests,
                f'files written: {sorted(self.files_written)[:20]}',
                f'execs: {[e.get("argv") for e in self.execs][:10]}',
                f'blocked connects: {list(self.blocked_connects)[:10]}',
                f'harness errors: {list(self.harness_errors)[:5]}',
            ]
        )


def aws_command() -> list[str]:
    """The CLI under test: ``AWS_TEST_COMMAND`` (shell-split) or the
    ``aws`` script next to the running interpreter (the editable venv)."""
    override = os.environ.get('AWS_TEST_COMMAND')
    if override:
        return shlex.split(override)
    candidate = Path(sys.prefix) / 'bin' / 'aws'
    if candidate.exists():
        return [str(candidate)]
    raise RuntimeError(
        'no CLI to test: set AWS_TEST_COMMAND or install awscli into the '
        'running virtualenv'
    )


@functools.cache
def default_protocol() -> WireProtocol:
    # The catalog (and its index) loads on the first request decoded.
    return WireProtocol(lambda: load_catalog().service_index)


class _LazyHint(str):
    """A top-level command name resolved to its service on first use."""

    def resolve(self) -> str:
        return load_catalog().command_to_service.get(str(self), str(self))


class Responder:
    """Answers each request; records decoded calls and harness errors."""

    def __init__(
        self,
        protocol: WireProtocol,
        service_hint: str | None,
        replies: Any,
        request_cap: int,
        seed: int | str,
    ) -> None:
        self.protocol = protocol
        self.service_hint = service_hint
        self.request_cap = request_cap
        self.seed = seed
        self.calls: list[Call] = []
        self.errors: list[str] = []
        self.cap_hit = False
        self.callback: Callable[[Call], Any] | None = None
        self.repeated: Any = None
        self.queued: deque | None = None
        if replies is None:
            self.repeated = AutoReply()
        elif callable(replies) and not isinstance(replies, HTTPResponse):
            self.callback = replies
        elif isinstance(replies, Reply | AutoReply | HTTPResponse | Mapping):
            self.repeated = replies
        else:
            self.queued = deque(replies)

    def respond(self, context: Any) -> HTTPResponse:
        request = context.request
        index = len(self.calls)
        if index >= self.request_cap:
            self.cap_hit = True
            self.calls.append(
                Call(index, None, None, None, request, 'request cap')
            )
            return HTTPResponse.raw(
                REQUEST_CAP_BODY,
                status=REQUEST_CAP_STATUS,
                headers={'Content-Type': 'text/plain'},
            )
        if isinstance(self.service_hint, _LazyHint):
            self.service_hint = self.service_hint.resolve()
        try:
            decoded = self.protocol.reconstruct(request, self.service_hint)
        except Exception as error:  # noqa: BLE001 - reported as harness gap
            call = Call(index, None, None, None, request, repr(error))
            self.calls.append(call)
            reply = self._scripted(call)
            if isinstance(reply, HTTPResponse):
                return reply
            self.errors.append(
                f'could not decode {request.method} '
                f'{request.headers.get("host", "")}{request.effective_path}:'
                f' {error!r}'
            )
            return HTTPResponse.raw(
                b'adversarial harness could not decode the request',
                status=500,
                headers={'Content-Type': 'text/plain'},
            )
        call = Call(
            index,
            decoded.service,
            decoded.operation_model.name,
            decoded.params,
            request,
        )
        self.calls.append(call)
        try:
            reply = self._scripted(call)
            return self._encode(decoded, reply, request)
        except WireUnsupported as error:
            self.errors.append(f'harness gap: {error}')
        except Exception as error:  # noqa: BLE001 - reported
            self.errors.append(
                f'reply for {call.service}.{call.operation} failed: '
                f'{error!r}\n{traceback.format_exc()}'
            )
        return HTTPResponse.raw(
            b'adversarial harness failed to build the reply',
            status=500,
            headers={'Content-Type': 'text/plain'},
        )

    def _scripted(self, call: Call) -> Any:
        if self.callback is not None:
            reply = self.callback(call)
            return AutoReply() if reply is None else reply
        if self.queued is not None:
            if not self.queued:
                raise AssertionError(
                    f'no scripted reply left for request {call.index} '
                    f'({call.service}.{call.operation})'
                )
            return self.queued.popleft()
        return self.repeated

    def _encode(self, decoded, reply, request) -> HTTPResponse:
        if isinstance(reply, HTTPResponse):
            return reply
        operation = decoded.operation_model
        if isinstance(reply, AutoReply):
            parsed = responsegen.output_for(
                self.protocol,
                decoded.service,
                operation.name,
                mode=reply.mode,
                seed=self.seed,
                pagination_token=reply.pagination_token,
            )
            reply = Reply(parsed)
        elif isinstance(reply, Mapping):
            reply = Reply(reply)
        return self.protocol.serialize_parsed_response(
            operation,
            reply.parsed,
            status_code=reply.status,
            headers=reply.headers,
            request=request,
        )


async def _read_stream(stream, buffer: bytearray) -> None:
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        if len(buffer) < OUTPUT_LIMIT:
            buffer.extend(chunk[: OUTPUT_LIMIT - len(buffer)])


def _kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


async def _execute(
    command: list[str],
    env: dict[str, str],
    cwd: Path,
    stdin: bytes | None,
    tty: bool,
    timeout: float,
) -> tuple[bytes, bytes, int, bool, float]:
    master = slave = None
    if tty:
        master, slave = pty.openpty()
        stdin_arg: Any = slave
    elif stdin is None:
        stdin_arg = asyncio.subprocess.DEVNULL
    else:
        stdin_arg = asyncio.subprocess.PIPE
    started = time.monotonic()
    process = await asyncio.create_subprocess_exec(
        *command,
        env=env,
        cwd=str(cwd),
        stdin=stdin_arg,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    if slave is not None:
        os.close(slave)
    out, err = bytearray(), bytearray()
    readers = [
        asyncio.ensure_future(_read_stream(process.stdout, out)),
        asyncio.ensure_future(_read_stream(process.stderr, err)),
    ]
    if master is not None and stdin:
        os.write(master, stdin)
    elif process.stdin is not None:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            if stdin:
                process.stdin.write(stdin)
                await process.stdin.drain()
        process.stdin.close()
    timed_out = False
    try:
        await asyncio.wait_for(process.wait(), timeout)
    except TimeoutError:
        timed_out = True
        _kill_group(process.pid)
        await process.wait()
    elapsed = time.monotonic() - started
    # Kill any grandchild still holding the pipes open.
    _kill_group(process.pid)
    try:
        await asyncio.wait_for(asyncio.gather(*readers), 5)
    except TimeoutError:
        for reader in readers:
            reader.cancel()
    if master is not None:
        os.close(master)
    rc = TIMEOUT_RC if timed_out else process.returncode
    return bytes(out), bytes(err), rc, timed_out, elapsed


async def arun(
    argv: Sequence[str],
    *,
    sandbox: Sandbox,
    replies: Any = None,
    env: Mapping[str, str | None] | None = None,
    stdin: bytes | None = None,
    tty: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    fault: Any = None,
    request_cap: int = DEFAULT_REQUEST_CAP,
    service_hint: str | None = None,
    command: Sequence[str] | None = None,
    case_id: str | None = None,
    seed: int | str = 0,
    proxy: bool = True,
    proxy_ca: Any = None,
    cwd: Path | None = None,
    protocol: WireProtocol | None = None,
) -> RunResult:
    """Async form of :func:`run` (for suites that are coroutines)."""
    argv = tuple(str(a) for a in argv)
    command = tuple(command or aws_command())
    protocol = protocol or default_protocol()
    hint = service_hint
    if hint is None and argv and not argv[0].startswith('-'):
        # The top-level command; renamed commands (s3api, ddb, ...) are
        # mapped through the catalog when the first request is decoded.
        hint = _LazyHint(argv[0])
    # Resolve the lazy catalog/index now, before the child starts: a cold
    # load takes seconds, and inside the first request it would eat a
    # short --cli-read-timeout (the first case per worker then fails or
    # passes depending on test order).
    protocol.service_index
    if isinstance(hint, _LazyHint):
        hint = hint.resolve()
    responder = Responder(protocol, hint, replies, request_cap, seed)
    guard_log, stub_log = sandbox.next_run_logs()
    overrides = dict(env or {})
    async with AsyncHTTPTestServer(
        on_headers_received=handle_expect_header
    ) as server:
        server.handler = responder.respond
        if fault is not None:
            fault.install(server)
        proxy_kwargs = {'server': server}
        if proxy_ca is not None:
            proxy_kwargs['ca'] = proxy_ca
        async with AsyncTLSInterceptProxy(**proxy_kwargs) as tls_proxy:
            child_env = sandbox.env(
                proxy_url=tls_proxy.endpoint_url if proxy else None,
                ca_bundle=str(tls_proxy.ca.ca_pem_path()) if proxy else None,
                guard_log=guard_log,
                stub_log=stub_log,
                command_dir=os.path.dirname(command[0]) or None,
                overrides=overrides,
            )
            before = sandbox.snapshot()
            stdout, stderr, rc, timed_out, elapsed = await _execute(
                [*command, *argv],
                child_env,
                cwd or sandbox.work,
                stdin,
                tty,
                timeout,
            )
            raw_requests = tuple(server.requests)
    after = sandbox.snapshot()
    log = sandbox.read_guard_log(guard_log, stub_log)
    return RunResult(
        argv=argv,
        command=command,
        stdout_bytes=stdout,
        stderr_bytes=stderr,
        rc=rc,
        requests=tuple(responder.calls),
        raw_requests=raw_requests,
        elapsed=elapsed,
        files_written=sandbox.changes(before, after),
        blocked_connects=log.blocked_connects,
        outside_writes=log.outside_writes,
        execs=log.execs,
        timed_out=timed_out,
        request_cap_hit=responder.cap_hit,
        guard_active=log.guard_active,
        awscli_file=log.awscli_file,
        harness_errors=tuple(responder.errors),
        env_overrides=overrides,
        env=child_env,
        sandbox=sandbox,
        case_id=case_id,
        seed=seed,
        fault=fault.describe() if fault is not None else None,
        timeout=timeout,
        stdin_kind='pty' if tty else ('devnull' if stdin is None else 'bytes'),
    )


def run(argv: Sequence[str], *, sandbox: Sandbox, **kwargs: Any) -> RunResult:
    """Run ``aws <argv>`` once in ``sandbox`` (see :func:`arun` for the
    keyword arguments) and return everything observed."""
    return asyncio.run(arun(argv, sandbox=sandbox, **kwargs))
