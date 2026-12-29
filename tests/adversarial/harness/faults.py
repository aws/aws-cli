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
"""Network faults on the stub's response bodies, plus refusing ports.

Faults are keyed by *byte offset*, never by elapsed time (critique #23):
``truncate(keep)``, ``drop(after)``, ``byte_flip(offset)``,
``stall(after, seconds)``.  The only time-based ones, ``delay`` and
``throttle``, exist for read-timeout cases and must be paired with an
explicit ``--cli-read-timeout`` far from the delay.

A :class:`Fault` targets every response or only the N-th (``on=0`` is the
first response of the run).  Pass it to ``runner.run(..., fault=...)``.
"""

from __future__ import annotations

import asyncio
import socket
import ssl
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field

from localstub import (
    ByteFlip,
    Delay,
    DropConnection,
    FaultyTransmission,
    ImmediateTransmission,
    ThrottledTransmission,
    TruncateBody,
)
from localstub.ca import TLSProxyCA
from localstub.server import TransmissionStrategy


class _StallAt(TransmissionStrategy):
    def __init__(self, after_bytes: int, seconds: float) -> None:
        self.after_bytes = after_bytes
        self.seconds = seconds

    async def write_body(self, writer, body: bytes) -> None:
        head, tail = body[: self.after_bytes], body[self.after_bytes :]
        if head:
            writer.write(head)
            await writer.drain()
        await asyncio.sleep(self.seconds)
        if tail:
            writer.write(tail)
            await writer.drain()


class _Targeted(TransmissionStrategy):
    """Applies ``strategy`` to the responses whose index is in ``on``."""

    def __init__(
        self, strategy: TransmissionStrategy, on: Sequence[int] | None
    ) -> None:
        self.strategy = strategy
        self.on = None if on is None else set(on)
        self.count = 0
        self.applied = 0
        self._plain = ImmediateTransmission()

    async def write_body(self, writer, body: bytes) -> None:
        index = self.count
        self.count += 1
        if self.on is None or index in self.on:
            self.applied += 1
            await self.strategy.write_body(writer, body)
        else:
            await self._plain.write_body(writer, body)


@dataclass
class Fault:
    """A body-transmission fault; ``on`` limits it to response indexes."""

    name: str
    strategy: TransmissionStrategy = field(repr=False)
    on: tuple[int, ...] | None = None
    _installed: _Targeted | None = field(default=None, repr=False)

    def install(self, server) -> None:
        self._installed = _Targeted(self.strategy, self.on)
        server.set_transmission_strategy(self._installed)

    @property
    def applied(self) -> int:
        """How many responses the fault altered in the last run."""
        return 0 if self._installed is None else self._installed.applied

    def describe(self) -> str:
        target = 'all' if self.on is None else ','.join(map(str, self.on))
        return f'{self.name}[on={target}]'


def _on(on: int | Sequence[int] | None) -> tuple[int, ...] | None:
    if on is None:
        return None
    if isinstance(on, int):
        return (on,)
    return tuple(on)


def truncate(keep_bytes: int, *, on: int | Sequence[int] | None = None):
    """Send only the first ``keep_bytes`` (Content-Length unchanged)."""
    return Fault(
        f'truncate({keep_bytes})',
        FaultyTransmission([TruncateBody(keep_bytes)]),
        _on(on),
    )


def drop(after_bytes: int, *, on: int | Sequence[int] | None = None):
    """Close the connection after ``after_bytes`` of the body."""
    return Fault(
        f'drop({after_bytes})',
        FaultyTransmission([DropConnection(after_bytes)]),
        _on(on),
    )


def byte_flip(
    offset: int, mask: int = 0xFF, *, on: int | Sequence[int] | None = None
):
    """XOR one body byte at ``offset``."""
    return Fault(
        f'byte_flip({offset},{mask:#x})',
        FaultyTransmission([ByteFlip(offset, mask)]),
        _on(on),
    )


def stall(
    after_bytes: int, seconds: float, *, on: int | Sequence[int] | None = None
):
    """Send ``after_bytes``, pause ``seconds``, then send the rest."""
    return Fault(
        f'stall({after_bytes},{seconds})',
        _StallAt(after_bytes, seconds),
        _on(on),
    )


def delay(seconds: float, *, on: int | Sequence[int] | None = None):
    """Pause before the body (time-based: read-timeout cases only)."""
    return Fault(
        f'delay({seconds})', FaultyTransmission([Delay(seconds)]), _on(on)
    )


def throttle(
    chunk_size: int, seconds: float, *, on: int | Sequence[int] | None = None
):
    """Send the body ``chunk_size`` bytes at a time (time-based)."""
    return Fault(
        f'throttle({chunk_size},{seconds})',
        ThrottledTransmission(chunk_size, seconds),
        _on(on),
    )


@contextmanager
def refusing_port() -> Iterator[int]:
    """A loopback port that refuses connections until the block exits.

    Linux refuses a connection to a socket that is bound but not
    listening, macOS drops it; the port is the local end of a held
    connection, so nothing listens on it and the kernel hands it to no
    other socket while the block runs.
    """
    with socket.create_server(('127.0.0.1', 0)) as listener:
        with socket.create_connection(listener.getsockname()) as held:
            peer, _ = listener.accept()
            with peer:
                yield held.getsockname()[1]


class ClientHelloRecorder(TLSProxyCA):
    """The proxy's CA, recording the SNI of every ClientHello it sees.

    Pass as ``runner.run(..., proxy_ca=ClientHelloRecorder())`` to prove a
    client started TLS even when no request completed.
    """

    def __init__(self) -> None:
        super().__init__()
        self.server_names: list[str | None] = []

    def issue_context(self, host: str) -> ssl.SSLContext:
        context = super().issue_context(host)
        context.sni_callback = self.record_hello
        return context

    def record_hello(self, connection, server_name, context) -> None:
        self.server_names.append(server_name)
