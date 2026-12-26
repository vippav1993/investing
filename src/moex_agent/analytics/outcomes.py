from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.analytics.serialization import api_dict, to_utc
from moex_agent.analytics.trades import RegistryDataError
from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.messages import BarEvent, SignalOutcome
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.strategies.features import (
    TotalReturnAdjustment,
    total_return_price_factors,
)

_TIMEFRAME_RE = re.compile(r"^\d+[smhd]$")
_OUTCOME_DECIMAL_COST_BPS = Decimal("60")


class OutcomeFill(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fill_id: UUID
    order_uuid: UUID
    side: Literal["BUY", "SELL"]
    qty_lots: int = Field(gt=0)
    lot_size: int = Field(gt=0)
    price: Decimal = Field(gt=0)
    commission_rub: Decimal = Field(ge=0)
    trade_ts: datetime
    ingest_seq: int = Field(gt=0)

    @field_validator("trade_ts")
    @classmethod
    def _utc_ts(cls, value: datetime) -> datetime:
        return to_utc(value)


class OutcomeRunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: datetime
    timeframe: str
    computed_count: int = Field(ge=0)
    already_existed_count: int = Field(ge=0)
    insufficient_bars_count: int = Field(ge=0)
    executed_computed_count: int = Field(ge=0)
    non_executed_computed_count: int = Field(ge=0)
    computed_signal_ids: list[UUID] = Field(default_factory=list)

    @field_validator("as_of")
    @classmethod
    def _utc_ts(cls, value: datetime) -> datetime:
        return to_utc(value)


def _probe_bar(ts: datetime, price: Decimal, signal: Signal, timeframe: str) -> BarEvent:
    return BarEvent(
        trace_id="outcome-probe-bar",
        event_ts=ts,
        recv_ts=ts,
        mono_ns=0,
        stream_id="outcome-probe",
        instrument_uid=signal.instrument_uid,
        ticker=signal.ticker,
        class_code=signal.class_code,
        timeframe=timeframe,
        start_ts=ts,
        end_ts=ts + timedelta(minutes=1),
        available_ts=ts + timedelta(minutes=1),
        open=price,
        high=price,
        low=price,
        close=price,
        volume_lots=1,
        is_stale=False,
    )


def _factor_at(
    ts: datetime,
    price: Decimal,
    signal: Signal,
    timeframe: str,
    adjustments: Sequence[TotalReturnAdjustment],
    h_end: datetime,
) -> Decimal:
    return total_return_price_factors(
        [_probe_bar(ts, price, signal, timeframe)], list(adjustments), h_end
    )[0]


def _vwap(principal: Decimal, shares: int) -> Decimal | None:
    return principal / Decimal(shares) if shares > 0 else None


def compute_signal_outcome(
    *,
    signal: Signal,
    fills: Sequence[OutcomeFill],
    bars: Sequence[BarEvent],
    adjustments: Sequence[TotalReturnAdjustment],
    as_of: datetime,
    timeframe: str,
    roundtrip_cost_bps: Decimal = _OUTCOME_DECIMAL_COST_BPS,
    trace_id: str | None = None,
    benchmark_prices: tuple[Decimal, Decimal] | None = None,
) -> SignalOutcome | None:
    """Deterministic horizon outcome of a signal.

    Readiness: computed only when as_of >= horizon_end and at least one PIT bar exists with
    end_ts <= horizon_end and available_ts <= horizon_end (no look-ahead even at horizon end).

    Scope:
    - Non-executed (no fills of this signal): realized_pnl_rub = 0, costs_rub = 0,
      entry_vwap = exit_vwap = None; hypothetical_return_bps is net-of-roundtrip_cost_bps
      counterfactual return from signal ref_price to horizon PIT close on TOTAL_RETURN basis
      (None for FLAT direction); hypothetical_return_bps is never set for executed signals.
    - Executed: costs_rub = sum(fill commissions); when net shares == 0 realized_pnl_rub is
      exact cash result (sell principal - buy principal - commissions); when residual shares
      remain at horizon end, residual is marked to the PIT close available at horizon_end
      (horizon result of the signal, not portfolio open-position unrealized PnL).
    - MFE/MAE use signed direction-adjusted TR prices relative to TR-adjusted entry_vwap
      (or signal ref_price when non-executed) over bars ending in (generated_at, horizon_end].
    """
    if not _TIMEFRAME_RE.match(timeframe):
        raise ValueError("timeframe must match ^\\d+[smhd]$")
    if roundtrip_cost_bps < 0:
        raise ValueError("roundtrip_cost_bps must be >= 0")
    as_of_utc = to_utc(as_of)
    gen_at = to_utc(signal.generated_at)
    h_end = to_utc(gen_at + timedelta(seconds=signal.horizon_seconds))
    if as_of_utc < h_end:
        return None

    pit_bars = [
        b
        for b in bars
        if b.timeframe == timeframe
        and b.end_ts > gen_at
        and b.end_ts <= h_end
        and b.available_ts <= h_end
        and b.available_ts <= as_of_utc
    ]
    if not pit_bars:
        return None
    ordered_start = sorted(pit_bars, key=lambda b: b.start_ts)
    try:
        factors = total_return_price_factors(ordered_start, list(adjustments), h_end)
    except ValueError as exc:
        raise RegistryDataError("BAR_SERIES_INVALID", "outcome bars start_ts order") from exc

    exit_bar = max(pit_bars, key=lambda b: (b.end_ts, b.start_ts))
    idx_exit = next(
        i
        for i, b in enumerate(ordered_start)
        if b is exit_bar or (b.start_ts == exit_bar.start_ts and b.end_ts == exit_bar.end_ts)
    )
    f_end = factors[idx_exit]
    exit_tr_close = exit_bar.close * f_end

    tr_highs = [b.high * f for b, f in zip(ordered_start, factors, strict=True)]
    tr_lows = [b.low * f for b, f in zip(ordered_start, factors, strict=True)]

    ordered_fills = sorted(fills, key=lambda f: (f.trade_ts, f.ingest_seq))
    buy_fills = [f for f in ordered_fills if f.side == "BUY"]
    sell_fills = [f for f in ordered_fills if f.side == "SELL"]

    buy_shares = sum(f.qty_lots * f.lot_size for f in buy_fills)
    sell_shares = sum(f.qty_lots * f.lot_size for f in sell_fills)
    buy_principal = sum(
        (Decimal(f.qty_lots * f.lot_size) * f.price for f in buy_fills), Decimal("0")
    )
    sell_principal = sum(
        (Decimal(f.qty_lots * f.lot_size) * f.price for f in sell_fills), Decimal("0")
    )
    commissions = sum((f.commission_rub for f in ordered_fills), Decimal("0"))

    benchmark_bps: Decimal | None = None
    if benchmark_prices is not None:
        b0, b1 = benchmark_prices
        if b0 <= 0:
            raise ValueError("benchmark start price must be > 0")
        benchmark_bps = (b1 - b0) / b0 * Decimal("10000")

    mfe_bps: Decimal | None = None
    mae_bps: Decimal | None = None

    if not ordered_fills:
        entry_vwap = None
        exit_vwap = None
        realized_pnl = Decimal("0")
        costs_rub = Decimal("0")
        if signal.direction == Direction.FLAT:
            hypothetical_bps: Decimal | None = None
        else:
            f_entry = _factor_at(gen_at, signal.ref_price, signal, timeframe, adjustments, h_end)
            ref_tr = signal.ref_price * (f_entry / f_end)
            if signal.direction == Direction.LONG:
                gross_bps = (exit_tr_close - ref_tr) / ref_tr * Decimal("10000")
                ref_exc = ref_tr
            else:
                gross_bps = (ref_tr - exit_tr_close) / ref_tr * Decimal("10000")
                ref_exc = ref_tr
            hypothetical_bps = gross_bps - roundtrip_cost_bps
            if signal.direction == Direction.LONG:
                mfe_bps = (max(tr_highs) - ref_exc) / ref_exc * Decimal("10000")
                mae_bps = (min(tr_lows) - ref_exc) / ref_exc * Decimal("10000")
            elif signal.direction == Direction.SHORT:
                mfe_bps = (ref_exc - min(tr_lows)) / ref_exc * Decimal("10000")
                mae_bps = (ref_exc - max(tr_highs)) / ref_exc * Decimal("10000")
        was_executed = False
    else:
        was_executed = True
        hypothetical_bps = None
        buy_vwap = _vwap(buy_principal, buy_shares)
        sell_vwap = _vwap(sell_principal, sell_shares)
        entry_vwap = buy_vwap if buy_vwap is not None else sell_vwap
        net_shares = buy_shares - sell_shares
        exit_vwap = sell_vwap if net_shares == 0 and sell_vwap is not None else exit_bar.close
        costs_rub = commissions
        realized_pnl = (
            sell_principal - buy_principal - commissions + Decimal(net_shares) * exit_bar.close
        )

        if signal.direction != Direction.FLAT and entry_vwap is not None:
            entry_ts = ordered_fills[0].trade_ts
            f_entry = _factor_at(entry_ts, entry_vwap, signal, timeframe, adjustments, h_end)
            entry_ref_tr = entry_vwap * (f_entry / f_end)
            if signal.direction == Direction.LONG:
                mfe_bps = (max(tr_highs) - entry_ref_tr) / entry_ref_tr * Decimal("10000")
                mae_bps = (min(tr_lows) - entry_ref_tr) / entry_ref_tr * Decimal("10000")
            elif signal.direction == Direction.SHORT:
                mfe_bps = (entry_ref_tr - min(tr_lows)) / entry_ref_tr * Decimal("10000")
                mae_bps = (entry_ref_tr - max(tr_highs)) / entry_ref_tr * Decimal("10000")

    if trace_id is not None and len(trace_id) >= 8:
        effective_trace = trace_id[:64]
    else:
        effective_trace = deterministic_uuid("ledger", f"outcome-trace:{signal.signal_id}").hex
    return SignalOutcome(
        outcome_id=deterministic_uuid("ledger", f"signal-outcome:{signal.signal_id}"),
        trace_id=effective_trace,
        signal_id=signal.signal_id,
        instrument_uid=signal.instrument_uid,
        ticker=signal.ticker,
        direction=signal.direction,
        source=signal.source,
        was_executed=was_executed,
        horizon_end_ts=h_end,
        entry_vwap=entry_vwap,
        exit_vwap=exit_vwap,
        realized_pnl_rub=realized_pnl,
        costs_rub=costs_rub,
        hypothetical_return_bps=hypothetical_bps,
        benchmark_mcftr_return_bps=benchmark_bps,
        mfe_bps=mfe_bps,
        mae_bps=mae_bps,
        computed_at=as_of_utc,
    )


_SIGNAL_COLUMNS = (
    "signal_id, strategy_id, code_version, source, instrument_uid, ticker, class_code,"
    " direction, horizon_seconds, generated_at, data_asof, valid_until, ref_price,"
    " max_entry_price, min_entry_price, risk_budget_rub, invalidation_price,"
    " invalidation_note, confidence, evidence_refs, schema_version, trace_id"
)


def _row_to_bar(r: Any) -> BarEvent:
    try:
        start_ts = to_utc(r["start_ts"])
        end_ts = to_utc(r["end_ts"])
        avail_ts = to_utc(r["available_ts"])
        return BarEvent(
            trace_id="outcome-bars-read",
            event_ts=start_ts,
            recv_ts=avail_ts,
            mono_ns=0,
            stream_id="postgres-bars",
            instrument_uid=str(r["instrument_uid"]),
            ticker=str(r["ticker"]),
            class_code=str(r["class_code"]),
            timeframe=str(r["timeframe"]),
            start_ts=start_ts,
            end_ts=end_ts,
            available_ts=avail_ts,
            open=Decimal(str(r["open"])),
            high=Decimal(str(r["high"])),
            low=Decimal(str(r["low"])),
            close=Decimal(str(r["close"])),
            volume_lots=int(r["volume_lots"]),
            is_stale=bool(r["is_stale"]),
        )
    except ValidationError as exc:
        raise RegistryDataError("BAR_ROW_INVALID", "outcome bar failed BarEvent bounds") from exc


class PostgresOutcomeStore:
    """Appends immutable SignalOutcome rows after horizon end (never updates existing rows)."""

    def __init__(
        self,
        engine: Engine,
        *,
        mcftr_instrument_uid: str | None = None,
        mcftr_ticker: str = "MCFTR",
    ) -> None:
        if not mcftr_ticker.strip():
            raise ValueError("mcftr_ticker must be non-empty")
        self.engine = engine
        self.mcftr_instrument_uid = mcftr_instrument_uid
        self.mcftr_ticker = mcftr_ticker

    async def compute_due_outcomes(
        self,
        *,
        as_of: datetime | None = None,
        timeframe: str = "1d",
        limit: int = 200,
        roundtrip_cost_bps: Decimal = _OUTCOME_DECIMAL_COST_BPS,
    ) -> OutcomeRunResult:
        if limit < 1 or limit > 5000:
            raise ValueError("limit must be in [1, 5000]")
        if not _TIMEFRAME_RE.match(timeframe):
            raise ValueError("timeframe must match ^\\d+[smhd]$")
        if roundtrip_cost_bps < 0:
            raise ValueError("roundtrip_cost_bps must be >= 0")
        effective_as_of = to_utc(as_of) if as_of is not None else None
        return await asyncio.to_thread(
            self._compute_due_sync, effective_as_of, timeframe, limit, roundtrip_cost_bps
        )

    def _compute_due_sync(
        self,
        as_of: datetime | None,
        timeframe: str,
        limit: int,
        roundtrip_cost_bps: Decimal,
    ) -> OutcomeRunResult:
        with self.engine.connect() as conn:
            effective_as_of = (
                as_of
                if as_of is not None
                else to_utc(conn.execute(text("SELECT clock_timestamp()")).scalar_one())
            )
            signal_ids = [
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT s.signal_id FROM signals s"
                        " LEFT JOIN signal_outcomes so ON so.signal_id = s.signal_id"
                        " WHERE so.signal_id IS NULL"
                        " AND (s.generated_at + s.horizon_seconds * interval '1 second') <= :as_of"
                        " ORDER BY s.generated_at ASC, s.signal_id ASC LIMIT :lim"
                    ),
                    {"as_of": effective_as_of, "lim": limit},
                ).fetchall()
            ]

        mcftr_uid = self.mcftr_instrument_uid
        if mcftr_uid is None and signal_ids:
            with self.engine.connect() as conn:
                found = conn.execute(
                    text(
                        "SELECT instrument_uid FROM instruments WHERE ticker = :t"
                        " ORDER BY class_code ASC LIMIT 1"
                    ),
                    {"t": self.mcftr_ticker},
                ).first()
            mcftr_uid = str(found[0]) if found is not None else None

        computed = 0
        existed = 0
        insufficient = 0
        executed_n = 0
        non_exec_n = 0
        ids: list[UUID] = []

        for sid in signal_ids:
            status, outcome = self._compute_one(
                sid, effective_as_of, timeframe, roundtrip_cost_bps, mcftr_uid
            )
            if status == "computed" and outcome is not None:
                computed += 1
                ids.append(outcome.signal_id)
                if outcome.was_executed:
                    executed_n += 1
                else:
                    non_exec_n += 1
            elif status == "already_existed":
                existed += 1
            else:
                insufficient += 1

        return OutcomeRunResult(
            as_of=effective_as_of,
            timeframe=timeframe,
            computed_count=computed,
            already_existed_count=existed,
            insufficient_bars_count=insufficient,
            executed_computed_count=executed_n,
            non_executed_computed_count=non_exec_n,
            computed_signal_ids=ids,
        )

    def _compute_one(
        self,
        signal_id: UUID,
        as_of: datetime,
        timeframe: str,
        roundtrip_cost_bps: Decimal,
        mcftr_uid: str | None = None,
    ) -> tuple[str, SignalOutcome | None]:
        with self.engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            srow = (
                conn.execute(
                    text(
                        f"SELECT {_SIGNAL_COLUMNS} FROM signals s"  # noqa: S608 - fixed column constant
                        " WHERE s.signal_id = :sid AND NOT EXISTS ("
                        "   SELECT 1 FROM signal_outcomes so WHERE so.signal_id = s.signal_id"
                        " )"
                    ),
                    {"sid": signal_id},
                )
                .mappings()
                .first()
            )
            if srow is None:
                return "already_existed", None

            sdict = dict(srow)
            signal = Signal(
                signal_id=sdict["signal_id"],
                strategy_id=sdict["strategy_id"],
                code_version=sdict["code_version"],
                source=SignalSource(sdict["source"]),
                instrument_uid=sdict["instrument_uid"],
                ticker=sdict["ticker"],
                class_code=sdict["class_code"],
                direction=Direction(sdict["direction"]),
                horizon_seconds=int(sdict["horizon_seconds"]),
                generated_at=to_utc(sdict["generated_at"]),
                data_asof=to_utc(sdict["data_asof"]),
                valid_until=to_utc(sdict["valid_until"]),
                ref_price=Decimal(str(sdict["ref_price"])),
                max_entry_price=Decimal(str(sdict["max_entry_price"]))
                if sdict["max_entry_price"] is not None
                else None,
                min_entry_price=Decimal(str(sdict["min_entry_price"]))
                if sdict["min_entry_price"] is not None
                else None,
                risk_budget_rub=Decimal(str(sdict["risk_budget_rub"])),
                invalidation_price=Decimal(str(sdict["invalidation_price"]))
                if sdict["invalidation_price"] is not None
                else None,
                invalidation_note=sdict["invalidation_note"],
                confidence=sdict["confidence"],
                evidence_refs=list(sdict["evidence_refs"])
                if sdict["evidence_refs"] is not None
                else [],
                schema_version=int(sdict["schema_version"]),
            )
            h_end = to_utc(signal.generated_at + timedelta(seconds=signal.horizon_seconds))
            gen_at = to_utc(signal.generated_at)

            fill_rows = (
                conn.execute(
                    text(
                        "SELECT f.fill_id, f.order_uuid, f.side, f.qty_lots, f.price, f.commission_rub,"
                        " f.trade_ts, f.ingest_seq, p.lot_size"
                        " FROM fills f"
                        " JOIN orders o ON o.order_uuid = f.order_uuid"
                        " JOIN order_intents oi ON oi.intent_id = o.intent_id"
                        " LEFT JOIN LATERAL ("
                        "   SELECT ph.lot_size FROM instrument_params_history ph"
                        "   WHERE ph.instrument_uid = f.instrument_uid"
                        "     AND ph.valid_from <= f.trade_ts"
                        "     AND (ph.valid_to IS NULL OR f.trade_ts < ph.valid_to)"
                        "     AND ph.available_ts <= f.trade_ts"
                        "   ORDER BY ph.valid_from DESC, ph.available_ts DESC LIMIT 1"
                        " ) p ON TRUE"
                        " WHERE oi.signal_id = :sid"
                        " ORDER BY f.trade_ts ASC, f.ingest_seq ASC"
                    ),
                    {"sid": signal_id},
                )
                .mappings()
                .all()
            )
            fills: list[OutcomeFill] = []
            for fr in fill_rows:
                if fr["lot_size"] is None:
                    raise RegistryDataError("LOT_SIZE_HISTORY_MISSING", signal.instrument_uid)
                fills.append(
                    OutcomeFill(
                        fill_id=fr["fill_id"],
                        order_uuid=fr["order_uuid"],
                        side=str(fr["side"]),
                        qty_lots=int(fr["qty_lots"]),
                        lot_size=int(fr["lot_size"]),
                        price=Decimal(str(fr["price"])),
                        commission_rub=Decimal(str(fr["commission_rub"])),
                        trade_ts=fr["trade_ts"],
                        ingest_seq=int(fr["ingest_seq"]),
                    )
                )

            bar_rows = (
                conn.execute(
                    text(
                        "SELECT DISTINCT ON (b.start_ts) b.instrument_uid, b.timeframe,"
                        " b.start_ts, b.end_ts, b.available_ts, b.open, b.high, b.low, b.close,"
                        " b.volume_lots, b.is_stale, i.ticker, i.class_code"
                        " FROM bars b JOIN instruments i ON i.instrument_uid = b.instrument_uid"
                        " WHERE b.instrument_uid = :uid AND b.timeframe = :tf"
                        " AND b.end_ts > :gen_at AND b.end_ts <= :h_end"
                        " AND b.available_ts <= :h_end AND b.available_ts <= :as_of"
                        " ORDER BY b.start_ts DESC, b.source ASC"
                    ),
                    {
                        "uid": signal.instrument_uid,
                        "tf": timeframe,
                        "gen_at": gen_at,
                        "h_end": h_end,
                        "as_of": as_of,
                    },
                )
                .mappings()
                .all()
            )
            bars = sorted((_row_to_bar(r) for r in bar_rows), key=lambda b: b.start_ts)

            adj_rows = (
                conn.execute(
                    text(
                        "SELECT ex_date, adjustment_factor, available_ts FROM price_adjustments"
                        " WHERE instrument_uid = :uid AND available_ts <= :h_end"
                        " ORDER BY ex_date ASC, action_type ASC, source ASC"
                    ),
                    {"uid": signal.instrument_uid, "h_end": h_end},
                )
                .mappings()
                .all()
            )
            adjustments = [
                TotalReturnAdjustment(
                    ex_date=ar["ex_date"],
                    factor=Decimal(str(ar["adjustment_factor"])),
                    available_ts=to_utc(ar["available_ts"]),
                )
                for ar in adj_rows
            ]

            benchmark_prices: tuple[Decimal, Decimal] | None = None
            if mcftr_uid is not None:
                b0_row = conn.execute(
                    text(
                        "SELECT close FROM bars WHERE instrument_uid = :u"
                        " AND end_ts <= :b0 AND available_ts <= :b0 AND close > 0"
                        " ORDER BY end_ts DESC, available_ts DESC LIMIT 1"
                    ),
                    {"u": mcftr_uid, "b0": gen_at},
                ).scalar_one_or_none()
                b1_row = conn.execute(
                    text(
                        "SELECT close FROM bars WHERE instrument_uid = :u"
                        " AND end_ts > :b0 AND end_ts <= :he AND available_ts <= :he"
                        " AND available_ts <= :as_of AND close > 0"
                        " ORDER BY end_ts DESC, available_ts DESC LIMIT 1"
                    ),
                    {"u": mcftr_uid, "b0": gen_at, "he": h_end, "as_of": as_of},
                ).scalar_one_or_none()
                if b0_row is not None and b1_row is not None:
                    benchmark_prices = (Decimal(str(b0_row)), Decimal(str(b1_row)))

            outcome = compute_signal_outcome(
                signal=signal,
                fills=fills,
                bars=bars,
                adjustments=adjustments,
                as_of=as_of,
                timeframe=timeframe,
                roundtrip_cost_bps=roundtrip_cost_bps,
                trace_id=str(sdict["trace_id"]),
                benchmark_prices=benchmark_prices,
            )
            if outcome is None:
                return "insufficient_bars", None

            inserted = conn.execute(
                text(
                    "INSERT INTO signal_outcomes ("
                    "outcome_id, signal_id, was_executed, horizon_end_ts, entry_vwap, exit_vwap,"
                    " realized_pnl_rub, costs_rub, hypothetical_return_bps, benchmark_mcftr_return_bps,"
                    " mfe_bps, mae_bps, computed_at, trace_id"
                    ") VALUES ("
                    ":outcome_id, :signal_id, :was_executed, :horizon_end_ts, :entry_vwap, :exit_vwap,"
                    " :realized_pnl_rub, :costs_rub, :hypothetical_return_bps, :benchmark_mcftr_return_bps,"
                    " :mfe_bps, :mae_bps, :computed_at, :trace_id"
                    ") ON CONFLICT (signal_id) DO NOTHING"
                ),
                {
                    "outcome_id": outcome.outcome_id,
                    "signal_id": outcome.signal_id,
                    "was_executed": outcome.was_executed,
                    "horizon_end_ts": outcome.horizon_end_ts,
                    "entry_vwap": outcome.entry_vwap,
                    "exit_vwap": outcome.exit_vwap,
                    "realized_pnl_rub": outcome.realized_pnl_rub,
                    "costs_rub": outcome.costs_rub,
                    "hypothetical_return_bps": outcome.hypothetical_return_bps,
                    "benchmark_mcftr_return_bps": outcome.benchmark_mcftr_return_bps,
                    "mfe_bps": outcome.mfe_bps,
                    "mae_bps": outcome.mae_bps,
                    "computed_at": outcome.computed_at,
                    "trace_id": outcome.trace_id,
                },
            )
            if inserted.rowcount == 0:
                return "already_existed", None

            append_audit_sqlalchemy(
                conn,
                event_type="signal_outcome_computed",
                actor="outcome-engine",
                trace_id=outcome.trace_id,
                payload=api_dict(
                    {
                        "outcome_id": outcome.outcome_id,
                        "signal_id": outcome.signal_id,
                        "was_executed": outcome.was_executed,
                        "realized_pnl_rub": outcome.realized_pnl_rub,
                        "costs_rub": outcome.costs_rub,
                        "timeframe": timeframe,
                    }
                ),
                occurred_at=as_of,
            )
            return "computed", outcome
