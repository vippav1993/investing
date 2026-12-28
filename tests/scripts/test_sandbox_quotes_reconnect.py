from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
from scripts.run_sandbox_contour import build_parser, main, reconnecting_quotes_stream


def test_reconnects_after_rpc_error_and_keeps_yielding() -> None:
    async def run() -> None:
        stop = asyncio.Event()
        calls: list[list[str]] = []

        class FakeMD:
            def stream_quotes(self, uids: list[str]) -> AsyncIterator[dict[str, int]]:
                call_no = len(calls) + 1
                calls.append(list(uids))

                async def gen() -> AsyncIterator[dict[str, int]]:
                    if call_no == 1:
                        yield {"tag": 1}
                        raise RuntimeError("DEADLINE_EXCEEDED simulated")
                    yield {"tag": 3}
                    yield {"tag": 4}
                    while not stop.is_set():
                        await asyncio.sleep(0.01)

                return gen()

        gen = reconnecting_quotes_stream(
            cast(Any, FakeMD()),
            ["uid-1"],
            stop_event=stop,
            reconnect_delay_s=0.01,
        )
        try:
            items = [await asyncio.wait_for(anext(gen), timeout=2.0) for _ in range(3)]
            assert items == [{"tag": 1}, {"tag": 3}, {"tag": 4}]
            assert len(calls) == 2
            assert calls[0] == ["uid-1"] and calls[1] == ["uid-1"]
        finally:
            stop.set()
            await gen.aclose()

    asyncio.run(run())


def test_reconnects_after_clean_stream_close() -> None:
    async def run() -> None:
        stop = asyncio.Event()
        calls = 0

        class FakeMD:
            def stream_quotes(self, uids: list[str]) -> AsyncIterator[dict[str, int]]:
                nonlocal calls
                calls += 1
                cur = calls

                async def gen() -> AsyncIterator[dict[str, int]]:
                    yield {"call": cur}
                    if cur == 1:
                        return
                    while not stop.is_set():
                        await asyncio.sleep(0.01)

                return gen()

        gen = reconnecting_quotes_stream(
            cast(Any, FakeMD()),
            ["uid-2"],
            stop_event=stop,
            reconnect_delay_s=0.01,
        )
        try:
            a = await asyncio.wait_for(anext(gen), timeout=2.0)
            b = await asyncio.wait_for(anext(gen), timeout=2.0)
            assert a == {"call": 1} and b == {"call": 2}
            assert calls == 2
        finally:
            stop.set()
            await gen.aclose()

    asyncio.run(run())


def test_stop_event_interrupts_long_backoff_without_new_subscription() -> None:
    async def run() -> None:
        stop = asyncio.Event()
        calls = 0

        class FakeMD:
            def stream_quotes(self, uids: list[str]) -> AsyncIterator[dict[str, int]]:
                nonlocal calls
                calls += 1

                async def gen() -> AsyncIterator[dict[str, int]]:
                    raise RuntimeError("immediate failure")
                    yield {}

                return gen()

        gen = reconnecting_quotes_stream(
            cast(Any, FakeMD()),
            ["uid-3"],
            stop_event=stop,
            reconnect_delay_s=30.0,
        )
        task = asyncio.create_task(anext(gen))
        await asyncio.sleep(0.05)
        t0 = time.monotonic()
        stop.set()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(task, timeout=1.0)
        assert time.monotonic() - t0 < 1.0
        await gen.aclose()
        assert calls == 1

    asyncio.run(run())


def test_cancelled_error_is_not_swallowed() -> None:
    async def run() -> None:
        class FakeMD:
            def stream_quotes(self, uids: list[str]) -> AsyncIterator[dict[str, int]]:
                async def gen() -> AsyncIterator[dict[str, int]]:
                    raise asyncio.CancelledError()
                    yield {}

                return gen()

        gen = reconnecting_quotes_stream(
            cast(Any, FakeMD()),
            ["uid-4"],
            stop_event=asyncio.Event(),
            reconnect_delay_s=0.01,
        )
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(anext(gen), timeout=1.0)
        await gen.aclose()

    asyncio.run(run())


def test_rejects_invalid_reconnect_params() -> None:
    async def run() -> None:
        class FakeMD:
            def stream_quotes(self, uids: list[str]) -> AsyncIterator[dict[str, int]]:
                async def gen() -> AsyncIterator[dict[str, int]]:
                    yield {}

                return gen()

        g1 = reconnecting_quotes_stream(
            cast(Any, FakeMD()),
            ["u"],
            stop_event=asyncio.Event(),
            reconnect_delay_s=0,
        )
        with pytest.raises(ValueError):
            await anext(g1)
        await g1.aclose()

        g2 = reconnecting_quotes_stream(
            cast(Any, FakeMD()),
            [],
            stop_event=asyncio.Event(),
            reconnect_delay_s=0.01,
        )
        with pytest.raises(ValueError):
            await anext(g2)
        await g2.aclose()

    asyncio.run(run())


def test_parser_defaults_and_main_rejects_nonpositive_stream_timeouts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = build_parser().parse_args([])
    assert args.quote_stream_timeout_seconds == 1800.0
    assert args.quote_stream_reconnect_seconds == 3.0

    monkeypatch.setenv("TRADING_ENV", "paper")
    rc = main(["--quote-stream-reconnect-seconds", "0"])
    assert rc == 2
    assert "таймауты стрима должны быть > 0" in capsys.readouterr().err

    rc2 = main(["--quote-stream-timeout-seconds", "-1"])
    assert rc2 == 2
    assert "таймауты стрима должны быть > 0" in capsys.readouterr().err


def test_install_graceful_stop_signal_handlers_registers_sigint_and_sigterm() -> None:
    import signal

    from scripts.run_sandbox_contour import install_graceful_stop_signal_handlers

    class FakeLoop:
        def __init__(self) -> None:
            self.handlers: dict[int, object] = {}

        def add_signal_handler(self, sig: int, callback: object) -> None:
            self.handlers[sig] = callback

    fake_loop = FakeLoop()
    stop_event = asyncio.Event()
    install_graceful_stop_signal_handlers(stop_event, loop=cast(Any, fake_loop))
    assert set(fake_loop.handlers.keys()) == {signal.SIGINT, signal.SIGTERM}
    assert not stop_event.is_set()
    for cb in fake_loop.handlers.values():
        assert callable(cb)
    cast(Any, fake_loop.handlers[signal.SIGINT])()
    assert stop_event.is_set()
