"""Local TCP fault-injection proxy for gRPC chaos tests (loopback only, asyncio streams).

Sits between a client `grpc.aio` channel and a local upstream `grpc.aio` server on 127.0.0.1 and
applies network-level faults on real TCP byte streams:
- ``delay_downstream_ms``: delays server->client forwarding (upstream processes and stores order,
  while client times out -> SUBMISSION_UNKNOWN, real timeout-after-accept scenario);
- ``blackhole_responses``: reads and discards server->client bytes so client never receives response
  (upstream keeps executing -> timeout after accepted order);
- ``close_after_upstream_bytes`` / ``disconnect_after_ms``: forcibly closes sockets mid-session
  (connection reset after PostOrder before response);
- ``reject_new_connections``: refuses new client connections (network partition before connect).

Rules are mutable attributes on the shared ``TcpFaultRule`` instance so a running proxy can be
healed / reconfigured between phases of a reconnect test without restarting sockets.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from types import TracebackType


@dataclass
class TcpFaultRule:
    delay_downstream_ms: float = 0.0
    blackhole_responses: bool = False
    disconnect_after_ms: float | None = None
    reject_new_connections: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


class TcpFaultProxy:
    def __init__(
        self,
        upstream_host: str,
        upstream_port: int,
        *,
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
    ) -> None:
        if listen_host != "127.0.0.1" or upstream_host != "127.0.0.1":
            raise ValueError("fault proxy binds only loopback 127.0.0.1")
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.rule = TcpFaultRule()
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.connections_accepted = 0

    @property
    def endpoint(self) -> str:
        return f"{self.listen_host}:{self.listen_port}"

    async def start(self) -> TcpFaultProxy:
        self._server = await asyncio.start_server(
            self._handle_client, self.listen_host, self.listen_port
        )
        sock = self._server.sockets[0]
        self.listen_port = int(sock.getsockname()[1])
        return self

    async def __aenter__(self) -> TcpFaultProxy:
        return await self.start()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            srv.close()
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            with suppress(BaseException):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.0)
        self._tasks.clear()
        if srv is not None:
            with suppress(TimeoutError):
                await asyncio.wait_for(srv.wait_closed(), timeout=2.0)

    async def _handle_client(
        self, c_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        u_writer: asyncio.StreamWriter | None = None
        t_kill: asyncio.Task[None] | None = None
        try:
            self.connections_accepted += 1
            if self.rule.reject_new_connections:
                c_writer.close()
                await c_writer.wait_closed()
                return
            u_reader, u_writer = await asyncio.open_connection(
                self.upstream_host, self.upstream_port
            )
            disconnect_ms = self.rule.disconnect_after_ms
            if disconnect_ms is not None and disconnect_ms >= 0:
                t_kill = asyncio.create_task(self._delayed_close(c_writer, u_writer, disconnect_ms))
                self._tasks.add(t_kill)
            up_task = asyncio.create_task(self._pipe(c_reader, u_writer))
            down_task = asyncio.create_task(self._downstream_pipe(u_reader, c_writer))
            done, pending = await asyncio.wait(
                {up_task, down_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for p in pending:
                p.cancel()
            for p in pending:
                with suppress(BaseException):
                    await p
            for d in done:
                if not d.cancelled():
                    with suppress(BaseException):
                        d.exception()
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            return
        finally:
            if t_kill is not None:
                t_kill.cancel()
            for w in (c_writer, u_writer):
                if w is not None:
                    w.close()
                    with suppress(Exception):
                        await w.wait_closed()
            if task is not None:
                self._tasks.discard(task)

    async def _delayed_close(
        self, w1: asyncio.StreamWriter, w2: asyncio.StreamWriter, ms: float
    ) -> None:
        await asyncio.sleep(ms / 1000.0)
        for w in (w1, w2):
            with suppress(Exception):
                w.close()

    async def _downstream_pipe(
        self, u_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter
    ) -> None:
        while True:
            data = await u_reader.read(65536)
            if not data:
                break
            if self.rule.blackhole_responses:
                continue  # discard server bytes -> client sees silence until timeout/disconnect
            delay = self.rule.delay_downstream_ms
            if delay > 0:
                await asyncio.sleep(delay / 1000.0)
            c_writer.write(data)
            await c_writer.drain()
        with suppress(Exception):
            c_writer.write_eof()

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
        with suppress(Exception):
            writer.write_eof()
