"""API-layer support glue for quant analytics (imports strategies freely — API layer is allowed).

Provides real strategy FLAT-exit evaluators for counterfactual simulations (L2 Selection Bias
and risk-reject hypothetical outcomes). Keeps analytics modules free of strategy execution imports.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from moex_agent.analytics.l2_quant import ExitEvalFactory
from moex_agent.core.messages import BarEvent
from moex_agent.core.signal import Direction
from moex_agent.strategies.baseline import PositionContext
from moex_agent.strategies.protocol import BarStrategy
from moex_agent.strategies.top100_trio import build_trio_strategies


def _d(v: Any, default: Decimal = Decimal("0")) -> Decimal:
    if v is None:
        return default
    return v if isinstance(v, Decimal) else Decimal(str(v))


def load_initial_cash_rub() -> Decimal:
    for cand in (
        Path("config/sandbox_three_accounts.json"),
        Path("/app/config/sandbox_three_accounts.json"),
        Path(__file__).resolve().parents[3] / "config" / "sandbox_three_accounts.json",
    ):
        if cand.is_file():
            raw = json.loads(cand.read_text(encoding="utf-8"))
            return _d(raw.get("initial_cash_rub"), Decimal("1000000"))
    return Decimal("1000000")


def trio_max_hold_by_strategy() -> dict[str, int]:
    out: dict[str, int] = {}
    for st in build_trio_strategies():
        out[str(st.params.strategy_id)] = int(strat_max_hold(st))
    return out


def strat_max_hold(st: Any) -> int:
    p = getattr(st, "params", None)
    mh = getattr(p, "max_hold_bars", 24)
    return int(mh) if mh else 24


def bar_dicts_to_events(
    uid: str,
    rows: Sequence[Mapping[str, Any]],
    default_ticker: str = "STOCK",
    default_cc: str = "TQBR",
) -> list[BarEvent]:
    merged: dict[datetime, BarEvent] = {}
    for idx, r in enumerate(rows):
        st = r.get("start_ts")
        en = r.get("end_ts")
        if not isinstance(st, datetime) or not isinstance(en, datetime):
            continue
        st_utc = st.astimezone(UTC)
        en_utc = en.astimezone(UTC)
        av = r.get("available_ts")
        av_utc = av.astimezone(UTC) if isinstance(av, datetime) else en_utc
        if av_utc < en_utc:
            av_utc = en_utc
        op, hi, low_v, cl = (
            _d(r.get("open")),
            _d(r.get("high")),
            _d(r.get("low")),
            _d(r.get("close")),
        )
        if min(op, hi, low_v, cl) <= 0 or hi < max(op, low_v, cl) or low_v > min(op, hi, cl):
            continue
        vol = int(r.get("volume_lots") or 1)
        vol = vol if vol > 0 else 1
        ticker = str(r.get("ticker") or default_ticker or "STOCK")
        cc = str(r.get("class_code") or default_cc or "TQBR")
        merged[st_utc] = BarEvent(
            instrument_uid=uid,
            ticker=ticker,
            class_code=cc,
            timeframe="5m",
            start_ts=st_utc,
            end_ts=en_utc,
            available_ts=av_utc,
            open=op,
            high=max(hi, op, cl),
            low=min(low_v, op, cl),
            close=cl,
            volume_lots=vol,
            is_stale=False,
            recv_ts=en_utc,
            mono_ns=max(1, idx + 1),
            stream_id="quant-cf-bars",
            trace_id=hashlib.sha256(f"cf:{uid}:{st_utc.isoformat()}".encode()).hexdigest(),
        )
    return [merged[k] for k in sorted(merged)]


def make_exit_eval_factory() -> ExitEvalFactory:
    strategies_by_id: dict[str, BarStrategy] = {
        str(st.params.strategy_id): st for st in build_trio_strategies()
    }
    events_cache: dict[str, tuple[list[BarEvent], list[datetime]]] = {}

    def factory(
        sid: str,
        fut_bars: Sequence[Mapping[str, Any]],
        signal_like: Mapping[str, Any],
    ) -> Any:
        strat = strategies_by_id.get(sid)
        if strat is None:
            return None
        uid = str(signal_like.get("instrument_uid") or "")
        if not uid:
            return None
        if uid not in events_cache:
            evs = bar_dicts_to_events(
                uid,
                fut_bars,
                default_ticker=str(signal_like.get("ticker") or "STOCK"),
            )
            events_cache[uid] = (evs, [b.end_ts for b in evs])
        evs, ends = events_cache[uid]
        if not evs:
            return None

        direction = str(signal_like.get("direction") or "")
        is_long = direction == "LONG"
        stop = _d(
            signal_like.get("initial_stop_price")
            if signal_like.get("initial_stop_price") is not None
            else signal_like.get("invalidation_price"),
            Decimal("0"),
        )
        risk_b = _d(signal_like.get("risk_budget_rub"), Decimal("3000"))
        if risk_b <= 0:
            risk_b = Decimal("3000")

        after_ts = signal_like.get("expires_at") or signal_like.get("decided_at")
        entry_opened_at: datetime | None = None
        if isinstance(after_ts, datetime):
            for b in evs:
                if b.start_ts >= after_ts.astimezone(UTC):
                    entry_opened_at = b.start_ts
                    break

        from bisect import bisect_right

        def eval_exit(bar_end_ts: Any, bars_held: int) -> bool:
            if not isinstance(bar_end_ts, datetime):
                return False
            en_utc = bar_end_ts.astimezone(UTC)
            end_idx = bisect_right(ends, en_utc)
            hist = [b for b in evs[max(0, end_idx - 300) : end_idx] if b.available_ts <= en_utc]
            if len(hist) < 60:
                return False
            opened = entry_opened_at if entry_opened_at is not None else hist[-1].start_ts
            pctx = PositionContext(
                qty_lots=1 if is_long else -1,
                opened_at=opened,
                stop_price=stop if stop > 0 else None,
                bars_held=max(1, int(bars_held)),
            )
            try:
                out = strat.evaluate(
                    instrument_uid=uid,
                    ticker=str(signal_like.get("ticker") or hist[-1].ticker),
                    class_code=hist[-1].class_code,
                    bars=hist,
                    adjustments=(),
                    position=pctx,
                    now=en_utc,
                    risk_budget_rub=risk_b,
                    code_version="shadow-exit-eval-v1",
                    evidence_refs=["counterfactual-exit"],
                )
            except (ValueError, KeyError, IndexError):
                return False
            if out is None:
                return False
            if out.direction == Direction.FLAT:
                return True
            if is_long and out.direction == Direction.SHORT:
                return True
            return (not is_long) and out.direction == Direction.LONG

        return eval_exit

    return factory
