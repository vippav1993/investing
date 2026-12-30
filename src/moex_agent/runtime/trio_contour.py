"""Runtime orchestrator for the 3-strategy top-100 MOEX sandbox trio (ADR-0023).

One process, one GrpcAioTransport to T-Invest Sandbox, one Telegram bot client:
- 3 independent StrategyEngineService instances (one per strategy & per dedicated sandbox account),
- 3 OrderStateStream + 3 TradesStream loops and 3 PeriodicReconcileRunner instances,
- 1 paced round-robin closed-candle poller (top-100 universe from MOEX_EQIN_TOP100 snapshot),
- 1 MarketDataStream orderbook quote pump (resilient per-frame parsing in TInvestMarketData),
- 1 OutboxRelay + 1 OutboxConsumer for L2 cards (OPEN and CLOSE) across all 3 strategies,
- 1 Telegram L2 poller (MultiAccountTelegramL2Service) and 1 TelegramRiskAlertLoop,
- 3 ProtectiveStopMonitor loops and 3 UnfilledOrderSweeper loops.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.brokers.tinvest.broker_contour import (
    CandleInstrumentSpec,
    StreamLoopStats,
    ensure_opening_cash_from_broker,
    fetch_closed_candles_once,
    interval_for_timeframe,
    make_broker_wal_guard,
    run_order_state_stream_loop,
    run_trades_stream_loop,
    session_profile_at_msk,
    t_plus_1_settlement_date,
)
from moex_agent.brokers.tinvest.execution import TInvestSandboxExecutionAdapter
from moex_agent.brokers.tinvest.gen import common_pb2, instruments_pb2, orders_pb2
from moex_agent.brokers.tinvest.marketdata import TInvestMarketData
from moex_agent.brokers.tinvest.order_recovery import TInvestOrderRecovery
from moex_agent.brokers.tinvest.read_client import TInvestSandboxBrokerClient
from moex_agent.brokers.tinvest.streams import PostgresOrderStreamIngestor
from moex_agent.brokers.tinvest.transport import (
    GrpcAioTransport,
    money_value_to_decimal,
    quotation_to_decimal,
)
from moex_agent.core.enums import AssetType, AutonomyLevel
from moex_agent.core.messages import BarEvent, QuoteEvent
from moex_agent.core.time import MSK, ClockPort, SystemClock, ensure_utc
from moex_agent.execution.approvals_db import EngineL2ApprovalConsumer
from moex_agent.execution.ems import EmsController
from moex_agent.execution.ledger_store import PostgresLedgerStore
from moex_agent.execution.wal_store import PostgresWalStore
from moex_agent.risk.kernel import InstrumentRiskSpec
from moex_agent.risk.limits import RiskLimits
from moex_agent.runtime.outbox import OutboxConsumer, OutboxRelay
from moex_agent.runtime.reconcile_loop import PeriodicReconcileRunner
from moex_agent.runtime.strategy_service import DECISION_OUTBOX_TOPIC, StrategyEngineService
from moex_agent.runtime.telegram_alerts import (
    TelegramRiskAlertConfig,
    TelegramRiskAlertLoop,
)
from moex_agent.runtime.telegram_l2 import (
    EmsOrderSubmitter,
    TelegramBotApiClient,
    TelegramL2Config,
    TelegramL2Poller,
    make_db_order_bundle_resolver,
)
from moex_agent.runtime.telemetry import publish_health_snapshot
from moex_agent.runtime.trio_config import (
    DEFAULT_BASELINE_CODE_VERSION,
    build_trio_strategy_with_runtime,
    load_trio_runtime_config,
)
from moex_agent.runtime.trio_execution import (
    L2CardRateLimiter,
    MultiAccountEmsOrderSubmitter,
    MultiAccountTelegramL2Service,
    ProtectiveStopMonitor,
    UnfilledOrderSweeper,
    build_trio_l2_card_handler,
)
from moex_agent.strategies.protocol import BarStrategy
from moex_agent.strategies.top100_trio import (
    TRIO_STRATEGY_IDS,
    TRIO_STRATEGY_LABELS_RU,
    BollingerRsiReversionStrategy,
    DonchianRvolBreakoutStrategy,
    TrendPullbackStrategy,
)

logger = logging.getLogger(__name__)

INSTRUMENTS_SERVICE = "tinkoff.public.invest.api.contract.v1.InstrumentsService"
TOP100_INDEX_CODE = "MOEX_EQIN_TOP100"
CODE_VERSION_TRIO = DEFAULT_BASELINE_CODE_VERSION


class TrioAccountBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_id: str = Field(min_length=1, max_length=64)
    account_id: str = Field(min_length=10, max_length=64)
    sandbox_account_name: str = Field(min_length=1, max_length=100)
    label_ru: str = Field(min_length=1, max_length=120)


class TrioAccountsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(default=1, ge=1)
    initial_cash_rub: Decimal = Field(default=Decimal("1000000"), gt=0)
    bindings: list[TrioAccountBinding]

    @model_validator(mode="after")
    def check_three_unique(self) -> Self:
        if len(self.bindings) != 3:
            raise ValueError("trio config must define exactly 3 strategy bindings")
        sids = [b.strategy_id for b in self.bindings]
        accs = [b.account_id for b in self.bindings]
        if len(set(sids)) != 3 or len(set(accs)) != 3:
            raise ValueError("strategy_id and account_id values must be pairwise unique")
        if set(sids) != set(TRIO_STRATEGY_IDS):
            raise ValueError(f"bindings strategy_ids must equal {list(TRIO_STRATEGY_IDS)}")
        return self

    def strategy_to_account(self) -> dict[str, str]:
        return {b.strategy_id: b.account_id for b in self.bindings}


def strategy_factory(strategy_id: str) -> BarStrategy:
    if strategy_id == TRIO_STRATEGY_IDS[0]:
        return TrendPullbackStrategy()
    if strategy_id == TRIO_STRATEGY_IDS[1]:
        return DonchianRvolBreakoutStrategy()
    if strategy_id == TRIO_STRATEGY_IDS[2]:
        return BollingerRsiReversionStrategy()
    raise ValueError(f"unknown trio strategy_id: {strategy_id}")


def _mapped_id(mapping: Mapping[str, str], key: str) -> str:
    return mapping.get(key, key)


def load_top100_tickers_sync(engine: Engine, now_utc: datetime | None = None) -> list[str]:
    now = ensure_utc(now_utc or datetime.now(UTC))
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT ticker FROM index_constituents_history"
                " WHERE index_code = :uc AND available_ts <= :now AND available_ts = ("
                "   SELECT max(available_ts) FROM index_constituents_history"
                "   WHERE index_code = :uc AND available_ts <= :now"
                " ) AND ticker <> 'MCFTR' ORDER BY ticker ASC"
            ),
            {"uc": TOP100_INDEX_CODE, "now": now},
        ).fetchall()
    return [str(r[0]) for r in rows]


class ResolvedUniverse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tickers_requested: int
    uids: list[str]
    tickers_included: list[str]
    excluded: list[dict[str, str]]
    short_allowed_tickers: list[str]
    broker_to_canon: dict[str, str] = Field(default_factory=dict)
    canon_to_broker: dict[str, str] = Field(default_factory=dict)


def build_universe_from_shares(
    share_instruments: Sequence[Any],
    top_tickers: Sequence[str],
    *,
    timeframe: str,
    now: datetime,
    short_ttl_minutes: int = 20,
    canonical_uid_map: Mapping[str, str] | None = None,
) -> tuple[
    ResolvedUniverse,
    dict[str, InstrumentRiskSpec],
    dict[str, int],
    dict[str, tuple[str, str]],
    list[CandleInstrumentSpec],
]:
    if short_ttl_minutes < 1:
        raise ValueError("short_ttl_minutes must be positive")
    interval_val, bar_seconds = interval_for_timeframe(timeframe)
    by_key: dict[tuple[str, str], Any] = {}
    by_ticker: dict[str, list[Any]] = {}
    for s in share_instruments:
        uid = str(getattr(s, "uid", "") or "")
        if not uid:
            continue
        t = str(s.ticker)
        cc = str(s.class_code)
        by_key[(t, cc)] = s
        if str(s.currency).lower() == "rub":
            by_ticker.setdefault(t, []).append(s)

    cmap = canonical_uid_map or {}
    broker_to_canon: dict[str, str] = {}
    canon_to_broker: dict[str, str] = {}
    specs: dict[str, InstrumentRiskSpec] = {}
    lots: dict[str, int] = {}
    meta: dict[str, tuple[str, str]] = {}
    candles: list[CandleInstrumentSpec] = []
    included: list[str] = []
    short_ok_tickers: list[str] = []
    excluded: list[dict[str, str]] = []
    valid_until = now + timedelta(minutes=short_ttl_minutes)

    for t in sorted(set(top_tickers)):
        s = by_key.get((t, "TQBR"))
        if s is None:
            cands = [
                c
                for c in by_ticker.get(t, [])
                if bool(getattr(c, "api_trade_available_flag", False)) and int(c.lot) >= 1
            ]
            if cands:
                cands.sort(key=lambda c: (str(c.class_code) != "TQBR", str(c.class_code)))
                s = cands[0]
        if s is None:
            excluded.append({"ticker": t, "reason": "NOT_FOUND_IN_TINVEST_SHARES"})
            continue
        if not (
            int(s.lot) >= 1 and bool(s.api_trade_available_flag) and bool(s.buy_available_flag)
        ):
            excluded.append({"ticker": t, "reason": "BROKER_TRADING_FLAGS_DISABLED"})
            continue
        b_uid = str(s.uid)
        uid = cmap.get(b_uid, b_uid)
        broker_to_canon[b_uid] = uid
        canon_to_broker[uid] = b_uid
        ls = int(s.lot)
        tick = quotation_to_decimal(s.min_price_increment)
        if tick <= 0:
            excluded.append({"ticker": t, "reason": "INVALID_PRICE_INCREMENT"})
            continue
        short_flag = bool(getattr(s, "short_enabled_flag", False)) and bool(s.sell_available_flag)
        specs[uid] = InstrumentRiskSpec(
            instrument_uid=uid,
            sector=str(s.sector) if s.sector else "unknown",
            asset_type=AssetType.EQUITY,
            lot_size=ls,
            tick=tick,
            limit_up=None,
            limit_down=None,
            requires_qualification=bool(getattr(s, "for_qual_investor_flag", False)),
            short_allowed=short_flag,
            short_list_valid_until=valid_until if short_flag else None,
        )
        lots[uid] = ls
        meta[uid] = (str(s.ticker), str(s.class_code))
        candles.append(
            CandleInstrumentSpec(
                instrument_uid=uid,
                broker_instrument_id=b_uid,
                ticker=str(s.ticker),
                class_code=str(s.class_code),
                lot_size=ls,
                timeframe=timeframe,
                interval=interval_val,
                bar_seconds=bar_seconds,
            )
        )
        included.append(t)
        if short_flag:
            short_ok_tickers.append(t)

    universe = ResolvedUniverse(
        tickers_requested=len(set(top_tickers)),
        uids=list(specs.keys()),
        tickers_included=included,
        excluded=excluded,
        short_allowed_tickers=short_ok_tickers,
        broker_to_canon=broker_to_canon,
        canon_to_broker=canon_to_broker,
    )
    return universe, specs, lots, meta, candles


class PacedCandlePoller:
    """Round-robin paced GetCandles poller emitting only newly closed bars with end_ts > watermark."""

    def __init__(
        self,
        transport: GrpcAioTransport,
        specs: Sequence[CandleInstrumentSpec],
        *,
        on_bar: Callable[[BarEvent], Awaitable[None]],
        clock: ClockPort,
        bootstrap_window_minutes: int = 1440,
        bootstrap_keep_bars: int = 120,
        live_window_minutes: int = 130,
        step_delay_seconds: float = 0.2,
        request_timeout_s: float = 10.0,
    ) -> None:
        if not specs:
            raise ValueError("candle specs must be non-empty")
        if step_delay_seconds < 0 or bootstrap_keep_bars < 1:
            raise ValueError("invalid poller pacing parameters")
        self.transport = transport
        self.specs = list(specs)
        self.on_bar = on_bar
        self.clock = clock
        self.bootstrap_window_minutes = bootstrap_window_minutes
        self.bootstrap_keep_bars = bootstrap_keep_bars
        self.live_window_minutes = live_window_minutes
        self.step_delay_seconds = step_delay_seconds
        self.request_timeout_s = request_timeout_s
        self._last_end: dict[str, datetime] = {}
        self.polls_total = 0
        self.errors_total = 0
        self.emitted_bars_total = 0

    def _persist_bars_sync(self, engine: Engine, bars: Sequence[BarEvent]) -> None:
        if not bars:
            return
        with engine.begin() as conn:
            for b in bars:
                conn.execute(
                    text(
                        "INSERT INTO bars ("
                        " instrument_uid, timeframe, start_ts, end_ts, open, high, low, close,"
                        " volume_lots, is_stale, source, trade_session_date, available_ts"
                        ") VALUES ("
                        " :uid, :tf, :st, :et, :o, :h, :l, :c, :vol, :stale, :src, :tsd, :av"
                        ") ON CONFLICT DO NOTHING"
                    ),
                    {
                        "uid": b.instrument_uid,
                        "tf": b.timeframe,
                        "st": b.start_ts,
                        "et": b.end_ts,
                        "o": b.open,
                        "h": b.high,
                        "l": b.low,
                        "c": b.close,
                        "vol": b.volume_lots,
                        "stale": b.is_stale,
                        "src": b.stream_id,
                        "tsd": b.start_ts.astimezone(MSK).date(),
                        "av": b.available_ts,
                    },
                )

    async def bootstrap(self, engine: Engine) -> dict[str, list[BarEvent]]:
        out: dict[str, list[BarEvent]] = {}
        for spec in self.specs:
            now = ensure_utc(self.clock.now())
            bars: list[BarEvent] = []
            try:
                bars = await fetch_closed_candles_once(
                    self.transport,
                    spec,
                    from_ts=now - timedelta(minutes=self.bootstrap_window_minutes),
                    to_ts=now,
                    clock=self.clock,
                    timeout_s=self.request_timeout_s,
                )
            except Exception as exc:
                self.errors_total += 1
                logger.warning(
                    "bootstrap GetCandles failed for %s (%s)", spec.ticker, type(exc).__name__
                )
            if bars:
                self._last_end[spec.instrument_uid] = max(b.end_ts for b in bars)
            keep = [b for b in bars[-self.bootstrap_keep_bars :] if not b.is_stale]
            await asyncio.to_thread(
                self._persist_bars_sync, engine, bars[-self.bootstrap_keep_bars :]
            )
            out[spec.instrument_uid] = keep
            await asyncio.sleep(0.03)
        return out

    async def run(self, stop_event: asyncio.Event) -> None:
        idx = 0
        while not stop_event.is_set():
            spec = self.specs[idx % len(self.specs)]
            idx += 1
            self.polls_total += 1
            now = ensure_utc(self.clock.now())
            rate_limited = False
            try:
                bars = await fetch_closed_candles_once(
                    self.transport,
                    spec,
                    from_ts=now - timedelta(minutes=self.live_window_minutes),
                    to_ts=now,
                    clock=self.clock,
                    timeout_s=self.request_timeout_s,
                )
                for b in bars:
                    if stop_event.is_set():
                        break
                    prev_end = self._last_end.get(spec.instrument_uid)
                    if prev_end is None or b.end_ts > prev_end:
                        self._last_end[spec.instrument_uid] = b.end_ts
                        self.emitted_bars_total += 1
                        await self.on_bar(b)
            except Exception as exc:
                self.errors_total += 1
                rate_limited = "RESOURCE_EXHAUSTED" in type(
                    exc
                ).__name__ or "RESOURCE_EXHAUSTED" in str(exc)
                if self.errors_total <= 5 or self.errors_total % 50 == 0:
                    logger.warning(
                        "live GetCandles failed for %s (%s); continuing round-robin",
                        spec.ticker,
                        type(exc).__name__,
                    )
            delay = 3.0 if rate_limited else self.step_delay_seconds
            if delay > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)


class _StrategySlot:
    def __init__(
        self,
        *,
        binding: TrioAccountBinding,
        svc: StrategyEngineService,
        strategy: BarStrategy,
        ems: EmsController,
        exec_adapter: TInvestSandboxExecutionAdapter,
        ingestor: PostgresOrderStreamIngestor,
        rec_runner: PeriodicReconcileRunner,
        stop_monitor: ProtectiveStopMonitor,
        sweeper: UnfilledOrderSweeper,
        os_stats: StreamLoopStats,
        ts_stats: StreamLoopStats,
    ) -> None:
        self.binding = binding
        self.svc = svc
        self.strategy = strategy
        self.ems = ems
        self.exec_adapter = exec_adapter
        self.ingestor = ingestor
        self.rec_runner = rec_runner
        self.stop_monitor = stop_monitor
        self.sweeper = sweeper
        self.os_stats = os_stats
        self.ts_stats = ts_stats
        self.next_seq = 0


class TrioOrchestrator:
    def __init__(
        self,
        *,
        engine: Engine,
        transport: GrpcAioTransport,
        accounts_config: TrioAccountsConfig,
        limits: RiskLimits,
        clock: ClockPort | None = None,
        timeframe: str = "5m",
        commission_rate: Decimal = Decimal("0.0005"),
        reconcile_interval_seconds: float = 45.0,
        tg_token: str | None = None,
        tg_allowed_users: frozenset[int] = frozenset(),
        tg_allowed_chats: frozenset[int] = frozenset(),
        tg_recipients: Sequence[tuple[int, int]] = (),
        enable_telegram_alerts: bool = True,
        bootstrap_window_minutes: int = 1440,
        step_delay_seconds: float = 0.2,
        order_ttl_seconds: float = 45.0,
        cancel_open_orders_on_start: bool = True,
        health_snapshot_interval_seconds: float = 8.0,
        runtime_params_config_path: Path | None = None,
    ) -> None:
        if health_snapshot_interval_seconds <= 0:
            raise ValueError("health_snapshot_interval_seconds must be > 0")
        self.health_snapshot_interval_seconds = health_snapshot_interval_seconds
        self._commission_sync_posted_total = 0
        self._commission_sem = asyncio.Semaphore(3)
        self.engine = engine
        self.transport = transport
        self.accounts_config = accounts_config
        self.limits = limits
        self.clock = clock if clock is not None else SystemClock()
        self.timeframe = timeframe
        self.commission_rate = commission_rate
        self.reconcile_interval_seconds = reconcile_interval_seconds
        self.tg_token = tg_token
        self.tg_allowed_users = tg_allowed_users
        self.tg_allowed_chats = tg_allowed_chats
        self.tg_recipients = list(tg_recipients)
        self.enable_telegram_alerts = enable_telegram_alerts
        self.bootstrap_window_minutes = bootstrap_window_minutes
        self.step_delay_seconds = step_delay_seconds
        self.order_ttl_seconds = order_ttl_seconds
        self.cancel_open_orders_on_start = cancel_open_orders_on_start
        self.runtime_params_config_path = runtime_params_config_path

        self.latest_quotes: dict[str, QuoteEvent] = {}
        self.slots: list[_StrategySlot] = []
        self.universe: ResolvedUniverse | None = None
        self.preparation: dict[str, Any] = {}
        self._instrument_meta_map: dict[str, tuple[str, str]] = {}
        self._canon_to_broker_map: dict[str, str] = {}
        self._candle_poller: PacedCandlePoller | None = None
        self._l2_stats: Any = None
        self._l2_accepting_submissions: bool = False
        self._l2_extra: dict[str, int] = {}
        self._outbox_relay: OutboxRelay | None = None
        self._outbox_consumer: OutboxConsumer | None = None
        self._tg_poller: TelegramL2Poller | None = None
        self._risk_alert_loop: TelegramRiskAlertLoop | None = None
        self._bot_client: TelegramBotApiClient | None = None

    async def prepare(self) -> None:
        from moex_agent.brokers.tinvest.gen import users_pb2

        now0 = ensure_utc(self.clock.now())
        accs = await self.transport.unary(
            service="tinkoff.public.invest.api.contract.v1.SandboxService",
            method="GetSandboxAccounts",
            request=users_pb2.GetAccountsRequest(),
            response_type=users_pb2.GetAccountsResponse,
            timeout_s=15.0,
        )
        sb_ids = {str(a.id) for a in accs.accounts}
        for b in self.accounts_config.bindings:
            if b.account_id not in sb_ids:
                raise RuntimeError(
                    f"sandbox account {b.account_id} ({b.sandbox_account_name}) not found under sandbox token"
                )

        share_resp = await self.transport.unary(
            service=INSTRUMENTS_SERVICE,
            method="Shares",
            request=instruments_pb2.InstrumentsRequest(
                instrument_status=common_pb2.INSTRUMENT_STATUS_BASE
            ),
            response_type=instruments_pb2.SharesResponse,
            timeout_s=20.0,
        )
        top_tickers = await asyncio.to_thread(load_top100_tickers_sync, self.engine)
        if not top_tickers:
            raise RuntimeError(
                "MOEX_EQIN_TOP100 snapshot is empty — run daily ISS top-eqin sync first"
            )

        def _existing_instruments() -> list[tuple[str, str, str]]:
            with self.engine.connect() as conn:
                rows = conn.execute(
                    text("SELECT instrument_uid, ticker, class_code FROM instruments")
                ).fetchall()
            return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]

        inst_rows = await asyncio.to_thread(_existing_instruments)
        canon_by_tc = {(t, cc): u for u, t, cc in inst_rows}
        top_set = set(top_tickers)
        canonical_uid_map: dict[str, str] = {}
        for sh in share_resp.instruments:
            if not sh.uid or str(sh.ticker) not in top_set:
                continue
            db_u = canon_by_tc.get((str(sh.ticker), str(sh.class_code)))
            if db_u is not None:
                canonical_uid_map[str(sh.uid)] = db_u

        universe, risk_specs, lot_sizes, instrument_meta, candle_specs = build_universe_from_shares(
            share_resp.instruments,
            top_tickers,
            timeframe=self.timeframe,
            now=now0,
            canonical_uid_map=canonical_uid_map,
        )
        self.universe = universe
        self._instrument_meta_map = dict(instrument_meta)
        self._canon_to_broker_map = dict(universe.canon_to_broker)

        with self.engine.begin() as conn:
            for uid in risk_specs:
                tkr, cc = instrument_meta[uid]
                sec = risk_specs[uid].sector
                conn.execute(
                    text(
                        "INSERT INTO instruments (instrument_uid, ticker, class_code, asset_type, sector)"
                        " VALUES (:u, :t, :cc, 'EQUITY', :sec)"
                        " ON CONFLICT DO NOTHING"
                    ),
                    {"u": uid, "t": tkr, "cc": cc, "sec": sec},
                )
                exists_p = int(
                    conn.execute(
                        text(
                            "SELECT count(*) FROM instrument_params_history WHERE instrument_uid = :u"
                        ),
                        {"u": uid},
                    ).scalar_one()
                )
                if exists_p == 0:
                    conn.execute(
                        text(
                            "INSERT INTO instrument_params_history ("
                            " instrument_uid, valid_from, valid_to, lot_size, min_price_increment,"
                            " currency, short_allowed, source, available_ts"
                            ") VALUES (:u, :vf, NULL, :ls, :tick, 'RUB', :sh, 'tinvest-sandbox-trio', :av)"
                        ),
                        {
                            "u": uid,
                            "vf": now0,
                            "ls": lot_sizes[uid],
                            "tick": risk_specs[uid].tick,
                            "sh": bool(risk_specs[uid].short_allowed),
                            "av": now0,
                        },
                    )
            for uid in risk_specs:
                row = conn.execute(
                    text("SELECT ticker, class_code FROM instruments WHERE instrument_uid = :u"),
                    {"u": uid},
                ).first()
                if row is None or (str(row[0]), str(row[1])) != instrument_meta[uid]:
                    raise RuntimeError(
                        f"instruments identity check failed for canonical uid {uid}: expected {instrument_meta[uid]}, got {row}"
                    )

        limits = self.limits
        wal = PostgresWalStore(self.engine, limits=limits, clock=self.clock)
        ledger_store = PostgresLedgerStore(self.engine)
        broker = TInvestSandboxBrokerClient(
            self.transport,
            lot_sizes=lot_sizes,
            positions_timeout_s=10.0,
            orders_timeout_s=10.0,
            canonical_id_for=universe.broker_to_canon,
        )

        bot_client: TelegramBotApiClient | None = None
        tg_service: MultiAccountTelegramL2Service | None = None
        if self.tg_token is not None:
            tg_cfg = TelegramL2Config(
                allowed_user_ids=self.tg_allowed_users,
                allowed_chat_ids=self.tg_allowed_chats,
                bot_token=SecretStr(self.tg_token),
            )
            bot_client = TelegramBotApiClient(tg_cfg)
        self._bot_client = bot_client

        prepared_slots: list[_StrategySlot] = []
        opening_syncs: dict[str, Any] = {}
        pre_recs: dict[str, Any] = {}
        recoveries: dict[str, Any] = {}

        runtime_cfg = load_trio_runtime_config(self.runtime_params_config_path)
        runtime_strategies_info: dict[str, Any] = {}
        for b in self.accounts_config.bindings:
            strat, rt_info = build_trio_strategy_with_runtime(b.strategy_id, runtime_cfg)
            runtime_strategies_info[b.strategy_id] = rt_info
            exec_adapter = TInvestSandboxExecutionAdapter(
                self.transport,
                wal_guard=make_broker_wal_guard(
                    self.engine,
                    lot_sizes=lot_sizes,
                    commission_rate=self.commission_rate,
                    clock=self.clock,
                ),
                tick_for=lambda u: risk_specs[u].tick if u in risk_specs else Decimal("0.01"),
                session_resolver=session_profile_at_msk,
                clock=self.clock,
                post_timeout_s=15.0,
                cancel_timeout_s=15.0,
                broker_id_for=partial(_mapped_id, universe.canon_to_broker),
            )
            ingestor = PostgresOrderStreamIngestor(
                self.engine,
                wal_store=wal,
                ledger_store=ledger_store,
                settlement_date_for=t_plus_1_settlement_date,
                clock=self.clock,
                canonical_id_for=universe.broker_to_canon,
            )
            ems = EmsController(
                executor=exec_adapter,
                wal_store=wal,
                approval_consumer=EngineL2ApprovalConsumer(self.engine),
                clock=self.clock,
                l2_identity=None,
            )

            recovery = TInvestOrderRecovery(
                self.engine,
                self.transport,
                ingestor,
                wal,
                clock=self.clock,
                timeout_s=10.0,
                not_found_grace_seconds=30.0,
                grace_poll_interval_seconds=5.0,
                max_grace_polls=14,
                executor=exec_adapter,
                ems=ems,
                canonical_id_for=universe.broker_to_canon,
            )
            rec_report = await recovery.recover_non_terminal(
                b.account_id,
                cancel_open_orders=self.cancel_open_orders_on_start,
            )
            rec_json = rec_report.model_dump(mode="json")
            rec_json["ready_for_new_orders"] = rec_report.ready_for_new_orders
            recoveries[b.strategy_id] = rec_json
            if not rec_report.ready_for_new_orders:
                raise RuntimeError(
                    f"Order recovery for {b.strategy_id} left unresolved orders — refusing to start"
                )

            cash_rows = await asyncio.to_thread(self._cash_ledger_count, b.account_id)
            if cash_rows == 0:
                opening_syncs[b.strategy_id] = await ensure_opening_cash_from_broker(
                    self.engine, broker, account_id=b.account_id, clock=self.clock
                )
            else:
                opening_syncs[b.strategy_id] = {
                    "synced": False,
                    "reason": "local cash_ledger already populated (restart safe)",
                }

            try:
                pre_sync_n = await self._commission_sync_for_account(
                    ingestor, b.account_id, self._get_commission_sem()
                )
                self._commission_sync_posted_total += pre_sync_n
            except Exception as exc:
                logger.warning(
                    "pre-reconcile commission sync failed for %s (%s)",
                    b.strategy_id,
                    type(exc).__name__,
                )

            rec_runner = PeriodicReconcileRunner(
                self.engine,
                broker=broker,
                account_id=b.account_id,
                limits=limits,
                clock=self.clock,
                interval_seconds=self.reconcile_interval_seconds,
            )
            pre_rec = await rec_runner.reconcile_once()
            pre_recs[b.strategy_id] = {
                "is_clean": pre_rec.is_clean,
                "findings": len(pre_rec.findings),
            }
            if not pre_rec.is_clean:
                raise RuntimeError(
                    f"Pre-start reconcile is NOT clean for {b.strategy_id} ({len(pre_rec.findings)} findings)"
                )

            svc = StrategyEngineService(
                self.engine,
                account_id=b.account_id,
                instruments=risk_specs,
                limits=limits,
                start_time=now0,
                initial_nav_rub=self.accounts_config.initial_cash_rub,
                code_version=str(runtime_strategies_info[b.strategy_id]["code_version"]),
                service_id=f"trio-svc-{b.strategy_id}"[:64],
                autonomy=AutonomyLevel.L2,
                timeframe=self.timeframe,
                strategy=strat,
                clock=self.clock,
            )

            def _quote_for(
                uid: str, _q: dict[str, QuoteEvent] = self.latest_quotes
            ) -> QuoteEvent | None:
                return _q.get(uid)

            chat_ids = (
                list(self.tg_allowed_chats)
                if self.tg_allowed_chats
                else [c for (_u, c) in self.tg_recipients]
            )
            stop_monitor = ProtectiveStopMonitor(
                self.engine,
                account_id=b.account_id,
                strategy_id=b.strategy_id,
                limits=limits,
                instruments=risk_specs,
                ems=ems,
                clock=self.clock,
                quotes_provider=_quote_for,
                bot_client=bot_client,
                chat_ids=chat_ids,
                timeframe=self.timeframe,
                poll_interval_seconds=2.0,
                ticker_for=instrument_meta,
            )
            sweeper = UnfilledOrderSweeper(
                self.engine,
                account_id=b.account_id,
                ems=ems,
                context_restorer=exec_adapter,
                clock=self.clock,
                ttl_seconds=self.order_ttl_seconds,
                poll_interval_seconds=5.0,
            )
            prepared_slots.append(
                _StrategySlot(
                    binding=b,
                    svc=svc,
                    strategy=strat,
                    ems=ems,
                    exec_adapter=exec_adapter,
                    ingestor=ingestor,
                    rec_runner=rec_runner,
                    stop_monitor=stop_monitor,
                    sweeper=sweeper,
                    os_stats=StreamLoopStats(),
                    ts_stats=StreamLoopStats(),
                )
            )

        with self.engine.begin() as conn:
            from moex_agent.core.audit_store import append_audit_sqlalchemy

            append_audit_sqlalchemy(
                conn,
                event_type="trio_universe_prepared",
                actor="trio-orchestrator",
                trace_id=f"trio-uni-{now0.strftime('%Y%m%d%H%M%S')}",
                payload={
                    **universe.model_dump(mode="json"),
                    "snapshot_at": now0.isoformat(),
                    "timeframe": self.timeframe,
                    "runtime_strategies": runtime_strategies_info,
                },
                occurred_at=now0,
            )

        candle_poller = PacedCandlePoller(
            self.transport,
            candle_specs,
            on_bar=self._fanout_bar,
            clock=self.clock,
            bootstrap_window_minutes=self.bootstrap_window_minutes,
            step_delay_seconds=self.step_delay_seconds,
        )
        seed_map = await candle_poller.bootstrap(self.engine)
        for rt in prepared_slots:
            rt.svc.seed_bars(seed_map)
            await rt.svc.start()
            rt.svc.seed_bars(seed_map)
            rt.next_seq = rt.svc.last_ingest_seq
        self.slots = prepared_slots
        self._candle_poller = candle_poller

        self.preparation = {
            "universe": universe.model_dump(mode="json"),
            "runtime_strategies": runtime_strategies_info,
            "opening_cash_sync": opening_syncs,
            "pre_start_reconcile": pre_recs,
            "order_recovery_ready": {
                k: bool(v.get("ready_for_new_orders")) for k, v in recoveries.items()
            },
            "seed_bars_per_uid_min_max": [
                min((len(v) for v in seed_map.values()), default=0),
                max((len(v) for v in seed_map.values()), default=0),
            ],
        }

        self._tg_service = tg_service

        if bot_client is not None and self.tg_token is not None:
            tg_cfg = TelegramL2Config(
                allowed_user_ids=self.tg_allowed_users,
                allowed_chat_ids=self.tg_allowed_chats,
                bot_token=SecretStr(self.tg_token),
            )
            strategy_to_acc = self.accounts_config.strategy_to_account()
            submitters_by_acc = {
                rt.binding.account_id: EmsOrderSubmitter(
                    rt.ems,
                    make_db_order_bundle_resolver(self.engine, account_id=rt.binding.account_id),
                )
                for rt in self.slots
            }
            multi_submitter = MultiAccountEmsOrderSubmitter(
                submitters_by_acc, can_submit=lambda: self._l2_accepting_submissions
            )
            tg_service = MultiAccountTelegramL2Service(
                self.engine,
                tg_cfg,
                multi_submitter,
                strategy_to_account=strategy_to_acc,
            )
            self._tg_service = tg_service
            recipients = (
                self.tg_recipients
                or [
                    (u, c)
                    for u in self.tg_allowed_users
                    for c in self.tg_allowed_chats
                    if u > 0 and c != 0
                ][:1]
            )
            if recipients:
                handler, self._l2_stats, self._l2_extra = build_trio_l2_card_handler(
                    self.engine,
                    tg_service,
                    bot_client,
                    strategy_to_account=strategy_to_acc,
                    recipients=recipients,
                    rate_limiter=L2CardRateLimiter(
                        max_per_strategy=1, max_global=3, window_seconds=60.0
                    ),
                    ttl_seconds=180,
                    accepting=lambda: self._l2_accepting_submissions,
                )
                self._outbox_relay = OutboxRelay(
                    self.engine, topics=[DECISION_OUTBOX_TOPIC], max_queue_size=512
                )
                self._outbox_consumer = OutboxConsumer(self._outbox_relay.queue, handler)
            self._tg_poller = TelegramL2Poller(bot_client, tg_service, account_id=None)

            if self.enable_telegram_alerts and self.tg_allowed_chats:
                self._risk_alert_loop = TelegramRiskAlertLoop(
                    self.engine,
                    config=TelegramRiskAlertConfig(
                        chat_ids=self.tg_allowed_chats,
                        max_attempts=8,
                        poll_interval_seconds=3.0,
                    ),
                    bot_client=bot_client,
                    clock=self.clock,
                )
        else:
            self._l2_stats = None
            self._l2_extra = {}

    def _cash_ledger_count(self, account_id: str) -> int:
        with self.engine.connect() as conn:
            return int(
                conn.execute(
                    text("SELECT count(*) FROM cash_ledger WHERE account_id = :a"),
                    {"a": account_id},
                ).scalar_one()
            )

    async def _fanout_bar(self, bar: BarEvent) -> None:
        for rt in self.slots:
            if bar.instrument_uid not in rt.svc.instruments:
                continue
            rt.next_seq += 1
            ev = bar.model_copy(update={"ingest_seq": rt.next_seq})
            try:
                await rt.svc.ingest(ev)
            except Exception as exc:
                logger.warning(
                    "fanout bar ingest failed for %s (%s)",
                    rt.binding.strategy_id,
                    type(exc).__name__,
                )

    async def _quote_pump_loop(self, stop_event: asyncio.Event, uids: Sequence[str]) -> None:
        md = TInvestMarketData(
            self.transport,
            stream_transport=self.transport,
            clock=self.clock,
            session_resolver=session_profile_at_msk,
            timeout_s=5.0,
            stream_timeout_s=1800.0,
            instrument_meta=self._instrument_meta_map,
            broker_uid_for=self._canon_to_broker_map,
        )

        while not stop_event.is_set():
            try:
                async for q in md.stream_quotes(list(uids)):
                    if stop_event.is_set():
                        break
                    self.latest_quotes[q.instrument_uid] = q
                    for rt in self.slots:
                        rt.svc.update_quote_cache(q)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "MarketDataStream interrupted (%s); reconnecting in 3s", type(exc).__name__
                )
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=3.0)

    async def _short_refresh_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=600.0)
            if stop_event.is_set():
                break
            try:
                share_resp = await self.transport.unary(
                    service=INSTRUMENTS_SERVICE,
                    method="Shares",
                    request=instruments_pb2.InstrumentsRequest(
                        instrument_status=common_pb2.INSTRUMENT_STATUS_BASE
                    ),
                    response_type=instruments_pb2.SharesResponse,
                    timeout_s=20.0,
                )
                now = ensure_utc(self.clock.now())
                by_uid = {str(s.uid): s for s in share_resp.instruments if s.uid}
                valid_until = now + timedelta(minutes=20)
                for rt in self.slots:
                    for uid, spec in list(rt.svc.instruments.items()):
                        s = by_uid.get(self._canon_to_broker_map.get(uid, uid))
                        if s is None:
                            continue
                        sh_flag = bool(getattr(s, "short_enabled_flag", False)) and bool(
                            s.sell_available_flag
                        )
                        updated = spec.model_copy(
                            update={
                                "short_allowed": sh_flag,
                                "short_list_valid_until": valid_until if sh_flag else None,
                            }
                        )
                        rt.svc.instruments[uid] = updated
                        rt.stop_monitor.instruments[uid] = updated
            except Exception as exc:
                logger.warning("short flags refresh failed (%s)", type(exc).__name__)

    async def _health_loop(self, stop_event: asyncio.Event) -> None:
        rr_idx = 0
        while not stop_event.is_set():
            now = ensure_utc(self.clock.now())
            if self.slots:
                rt = self.slots[rr_idx % len(self.slots)]
                rr_idx += 1
                try:
                    snap = await asyncio.to_thread(rt.svc.build_health_snapshot)
                    await publish_health_snapshot(self.engine, snap, occurred_at=now)
                except Exception as exc:
                    logger.debug("health snapshot publish skipped: %s", type(exc).__name__)
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    stop_event.wait(), timeout=self.health_snapshot_interval_seconds
                )

    def _recent_filled_orders_sync(self, account_id: str) -> list[tuple[Any, str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT o.order_uuid, o.current_exchange_order_id,"
                    " COALESCE(MAX(f.trade_ts), o.updated_at) AS eff_ts"
                    " FROM orders o LEFT JOIN fills f ON f.order_uuid = o.order_uuid"
                    " WHERE o.account_id = :acc AND o.filled_qty_lots > 0"
                    " AND o.current_exchange_order_id IS NOT NULL"
                    " AND o.updated_at >= now() - interval '7 days'"
                    " AND ("
                    "   o.status NOT IN ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED')"
                    "   OR o.updated_at >= now() - interval '20 minutes'"
                    "   OR NOT EXISTS (SELECT 1 FROM cash_ledger cl WHERE cl.entry_type = 'COMMISSION'"
                    "                  AND cl.note = ('order_stream_exec_comm:' || o.order_uuid::text))"
                    " )"
                    " GROUP BY o.order_uuid, o.current_exchange_order_id, o.updated_at"
                    " ORDER BY (EXISTS (SELECT 1 FROM cash_ledger cl WHERE cl.entry_type = 'COMMISSION'"
                    "                  AND cl.note = ('order_stream_exec_comm:' || o.order_uuid::text))) ASC,"
                    " COALESCE(MAX(f.trade_ts), o.updated_at) DESC"
                    " LIMIT 12"
                ),
                {"acc": account_id},
            ).fetchall()
        out: list[tuple[Any, str, Any]] = []
        for r in rows:
            eff_ts = ensure_utc(r[2]) if r[2] is not None else ensure_utc(self.clock.now())
            out.append((r[0], str(r[1]), eff_ts))
        return out

    def _get_commission_sem(self) -> asyncio.Semaphore:
        sem = getattr(self, "_commission_sem", None)
        if sem is None:
            sem = asyncio.Semaphore(3)
            self._commission_sem = sem
        return sem

    async def _commission_sync_for_account(
        self,
        ingestor: Any,
        account_id: str,
        sem: asyncio.Semaphore,
    ) -> int:
        rows = await asyncio.to_thread(self._recent_filled_orders_sync, account_id)

        async def _sync_one(order_uuid: Any, exchange_order_id: str, eff_ts: Any) -> int:
            try:
                async with sem:
                    st = await self.transport.unary(
                        service="tinkoff.public.invest.api.contract.v1.SandboxService",
                        method="GetSandboxOrderState",
                        request=orders_pb2.GetOrderStateRequest(
                            account_id=account_id,
                            order_id=exchange_order_id,
                            order_id_type=orders_pb2.ORDER_ID_TYPE_EXCHANGE,
                        ),
                        response_type=orders_pb2.OrderState,
                        timeout_s=5.0,
                    )
                if not st.HasField("executed_commission"):
                    return 0
                comm = money_value_to_decimal(st.executed_commission)
                if comm <= 0:
                    return 0
                delta = await ingestor.post_commission_delta_for_order(
                    order_account=account_id,
                    order_uuid=order_uuid,
                    reported_total=comm,
                    effective_ts=eff_ts,
                )
                # Count posted corrections whether positive debit delta or negative correction delta
                return 1 if delta != 0 else 0
            except Exception as exc:
                logger.debug("commission sync GetSandboxOrderState failed (%s)", type(exc).__name__)
                return 0

        results = await asyncio.gather(*[_sync_one(ou, ex, ts) for ou, ex, ts in rows])
        return sum(results)

    async def _commission_sync_once(self) -> int:
        if not self.slots:
            return 0
        results = await asyncio.gather(
            *[
                self._commission_sync_for_account(
                    rt.ingestor, rt.binding.account_id, self._get_commission_sem()
                )
                for rt in self.slots
            ]
        )
        posted_count = sum(results)
        self._commission_sync_posted_total += posted_count
        return posted_count

    async def _commission_sync_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self._commission_sync_once()
            except Exception as exc:
                logger.warning("commission sync pass skipped (%s)", type(exc).__name__)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=20.0)

    async def _supervised(
        self,
        factory: Callable[[], Awaitable[None]],
        name: str,
        stop_event: asyncio.Event,
        errors_log: list[dict[str, Any]],
    ) -> None:
        while not stop_event.is_set():
            try:
                await factory()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors_log.append(
                    {
                        "task": name,
                        "error_type": type(exc).__name__,
                        "ts": ensure_utc(self.clock.now()).isoformat(),
                    }
                )
                logger.error(
                    "trio worker %s failed (%s); restarting in 2s", name, type(exc).__name__
                )
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=2.0)

    async def run(
        self,
        stop_event: asyncio.Event,
        *,
        run_seconds: float | None = None,
    ) -> dict[str, Any]:
        try:
            await self.prepare()
        except BaseException:
            self._l2_accepting_submissions = False
            if self._bot_client is not None:
                await self._bot_client.aclose()
            raise
        self._l2_accepting_submissions = True
        internal_stop = asyncio.Event()
        worker_errors: list[dict[str, Any]] = []
        tasks: list[asyncio.Task[None]] = []
        uids = list(self.universe.uids) if self.universe is not None else []

        def spawn(factory: Callable[[], Awaitable[None]], name: str) -> None:
            tasks.append(
                asyncio.create_task(
                    self._supervised(factory, name, internal_stop, worker_errors), name=name
                )
            )

        candle_poller = self._candle_poller
        if candle_poller is None:
            raise RuntimeError("candle_poller not initialized after prepare")
        try:
            for rt in self.slots:
                spawn(partial(rt.svc.run, internal_stop), f"engine-{rt.binding.strategy_id}")
                spawn(
                    partial(
                        run_order_state_stream_loop,
                        self.transport,
                        rt.ingestor,
                        account_id=rt.binding.account_id,
                        stop_event=internal_stop,
                        stats=rt.os_stats,
                        reconnect_delay_s=3.0,
                        stream_timeout_s=1800.0,
                    ),
                    f"order-stream-{rt.binding.strategy_id}",
                )
                spawn(
                    partial(
                        run_trades_stream_loop,
                        self.transport,
                        rt.ingestor,
                        account_id=rt.binding.account_id,
                        stop_event=internal_stop,
                        stats=rt.ts_stats,
                        reconnect_delay_s=3.0,
                        stream_timeout_s=1800.0,
                    ),
                    f"trades-stream-{rt.binding.strategy_id}",
                )
                spawn(
                    partial(rt.rec_runner.run, internal_stop), f"reconcile-{rt.binding.strategy_id}"
                )
                spawn(
                    partial(rt.stop_monitor.run, internal_stop),
                    f"stop-monitor-{rt.binding.strategy_id}",
                )
                spawn(partial(rt.sweeper.run, internal_stop), f"sweeper-{rt.binding.strategy_id}")

            spawn(partial(candle_poller.run, internal_stop), "candle-poller")
            spawn(partial(self._quote_pump_loop, internal_stop, uids), "quote-pump")
            spawn(partial(self._short_refresh_loop, internal_stop), "short-refresh")
            spawn(partial(self._health_loop, internal_stop), "health-loop")
            spawn(partial(self._commission_sync_loop, internal_stop), "commission-sync")

            if self._tg_poller is not None:
                spawn(
                    partial(self._tg_poller.run_forever, internal_stop, poll_timeout_s=20),
                    "telegram-l2-poller",
                )
            if self._outbox_relay is not None:
                spawn(partial(self._outbox_relay.run, internal_stop), "outbox-relay")
            if self._outbox_consumer is not None:
                spawn(partial(self._outbox_consumer.run, internal_stop), "outbox-consumer")
            if self._risk_alert_loop is not None:
                spawn(partial(self._risk_alert_loop.run, internal_stop), "telegram-risk-alerts")

            stopped_by = "stop_event"
            if run_seconds is not None and run_seconds > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=run_seconds)
                if not stop_event.is_set():
                    stopped_by = "duration_limit"
            else:
                await stop_event.wait()
            self._l2_accepting_submissions = False
            internal_stop.set()

            if tasks:
                _done, pending = await asyncio.wait(tasks, timeout=15.0)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._l2_accepting_submissions = False
            internal_stop.set()
            if self._bot_client is not None:
                await self._bot_client.aclose()

        summary: dict[str, Any] = {
            "broker_mode": "TINVEST_SANDBOX",
            "strategy_count": len(self.slots),
            "timeframe": self.timeframe,
            "stopped_by": stopped_by,
            "worker_errors_count": len(worker_errors),
            "worker_errors_sample": worker_errors[-10:],
            "preparation": self.preparation,
            "strategies": [],
            "telegram_l2": (
                {
                    "cards": (self._l2_stats.__dict__ if self._l2_stats is not None else {}),
                    "extra": self._l2_extra if self._l2_stats is not None else {},
                }
            ),
        }
        for rt in self.slots:
            summary["strategies"].append(
                {
                    "strategy_id": rt.binding.strategy_id,
                    "label_ru": TRIO_STRATEGY_LABELS_RU.get(
                        rt.binding.strategy_id, rt.binding.strategy_id
                    ),
                    "account_id": rt.binding.account_id,
                    "processed_bars": rt.svc.processed_bars,
                    "signals_emitted": rt.svc.signals_emitted,
                    "decisions_approved": rt.svc.decisions_approved,
                    "decisions_rejected": rt.svc.decisions_rejected,
                    "reconcile_runs": rt.rec_runner.stats.runs_completed,
                    "reconcile_clean_runs": rt.rec_runner.stats.clean_runs,
                    "reconcile_incident_runs": rt.rec_runner.stats.incident_runs,
                    "reconcile_inflight_deferred_runs": rt.rec_runner.stats.inflight_deferred_runs,
                    "auto_stops": rt.stop_monitor.stats.model_dump(mode="json"),
                    "sweeper_cancelled": rt.sweeper.cancelled_count,
                    "sweeper_errors": rt.sweeper.error_count,
                    "order_stream": dict(rt.os_stats.__dict__),
                    "trades_stream": dict(rt.ts_stats.__dict__),
                }
            )
        summary["candle_poller"] = {
            "polls_total": candle_poller.polls_total,
            "errors_total": candle_poller.errors_total,
            "emitted_bars_total": candle_poller.emitted_bars_total,
        }
        summary["quotes_cached_count"] = len(self.latest_quotes)
        return summary
