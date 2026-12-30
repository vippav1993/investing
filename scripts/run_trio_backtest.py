#!/usr/bin/env python3
"""Registered Champion vs Challenger backtest runner for trio strategies (Quant Lab).

- Writes every genuine trial launch into `experiment_trials` via `backtest.experiments.run_registered_experiment`.
- Reuses an existing COMPLETED row for identical (experiment_family, params_sha256, dataset_hash, split)
  on repeat runs so refetch/view never inflates N_trials (use --force-new for deliberate re-launch).
- Plateau neighbors are real separate trials (counted in N_trials).
- Stores compact `daily_returns` in trial `metrics` so PSR/DSR are computed exactly and never mutate
  completed trials. DSR uses N_trials from experiment_trials and variance of `sharpe_periodic` across family.
- Appends `quant_backtest_summary` to `audit_log` (hash chain) on non-dry-run runs and can optionally
  file a ChangeProposal (`--proposal-ttl-hours 18`) into the human approval Inbox.

Usage (inside investing-app-1 container or with DATABASE_URL env):
  python scripts/run_trio_backtest.py --strategy-id trio_donchian_rvol_5m_v1 --source db
  python scripts/run_trio_backtest.py --strategy-id trio_bb_rsi_reversion_5m_v1 --source iss-1m \
      --iss-months 6 --top-n 10 --params-json '{"rsi_long_max":"32"}' --proposal-ttl-hours 18
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from pydantic import BaseModel, ValidationError
from sqlalchemy import bindparam, create_engine, text
from sqlalchemy.engine import Engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.analytics.ledger_commissions import compute_ledger_commission_bps_per_side
from moex_agent.analytics.quant_stats import sharpe_psr_dsr
from moex_agent.analytics.strategy_trio_report import (
    find_trio_accounts_config,
    load_trio_bindings_from_config,
)
from moex_agent.backtest.experiments import run_registered_experiment
from moex_agent.backtest.metrics import (
    MetricsInputError,
    max_drawdown,
    psr_from_returns,
    sharpe_ratio,
)
from moex_agent.backtest.trio_bar_sim import run_bar_simulation
from moex_agent.core.audit import canonical_sha256
from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.messages import BarEvent
from moex_agent.risk.limits import QuantGateThresholds, load_quant_gate_thresholds
from moex_agent.risk.quant_gate import QuantGateInputError, evaluate_quant_gate_metrics
from moex_agent.strategies.protocol import BarStrategy
from moex_agent.strategies.top100_trio import (
    BollingerRsiParams,
    BollingerRsiReversionStrategy,
    DonchianRvolBreakoutStrategy,
    DonchianRvolParams,
    TrendPullbackParams,
    TrendPullbackStrategy,
    build_trio_strategies,
)

MSK = ZoneInfo("Europe/Moscow")
ZERO = Decimal("0")


def _d(v: Any) -> Decimal:
    if v is None:
        return ZERO
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _as_dt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v.astimezone(UTC) if v.tzinfo is not None else v.replace(tzinfo=UTC)
    s = str(v).replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def to_psycopg_dsn(url: str) -> str:
    u = url.strip()
    if u.startswith("postgresql+psycopg://"):
        return "postgresql://" + u.removeprefix("postgresql+psycopg://")
    return u


def find_config(name: str, subdir: str = "config") -> Path:
    for cand in (Path(subdir) / name, Path("/app") / subdir / name, ROOT / subdir / name):
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Config file {subdir}/{name} not found")


TrioStrategyUnion = (
    TrendPullbackStrategy | DonchianRvolBreakoutStrategy | BollingerRsiReversionStrategy
)


def make_strategy_instance(
    strategy_id: str, overrides: Mapping[str, Any] | None = None
) -> TrioStrategyUnion:
    defaults: dict[str, TrioStrategyUnion] = {
        str(st.params.strategy_id): st for st in build_trio_strategies()
    }
    if strategy_id not in defaults:
        raise ValueError(f"Unknown trio strategy_id {strategy_id}; expected {sorted(defaults)}")
    base_st = defaults[strategy_id]
    base_params = base_st.params
    if not overrides:
        return base_st
    cls = type(base_params)
    merged = {**base_params.model_dump(mode="python"), **dict(overrides)}
    new_params = cls.model_validate(merged)
    if isinstance(base_st, TrendPullbackStrategy):
        return TrendPullbackStrategy(TrendPullbackParams.model_validate(new_params.model_dump()))
    if isinstance(base_st, DonchianRvolBreakoutStrategy):
        return DonchianRvolBreakoutStrategy(
            DonchianRvolParams.model_validate(new_params.model_dump())
        )
    return BollingerRsiReversionStrategy(BollingerRsiParams.model_validate(new_params.model_dump()))


def bars_dataset_sha256(bars_by_uid: Mapping[str, Sequence[BarEvent]]) -> str:
    h = hashlib.sha256()
    for uid in sorted(bars_by_uid):
        for b in sorted(bars_by_uid[uid], key=lambda x: x.start_ts):
            h.update(
                f"{uid}|{b.start_ts.isoformat()}|{b.end_ts.isoformat()}|{b.open}|{b.high}|{b.low}|{b.close}|{b.volume_lots}\n".encode()
            )
    return h.hexdigest()


def _daily_returns_from_nav(daily_nav: Sequence[tuple[date, Decimal]]) -> list[Decimal]:
    if len(daily_nav) < 2:
        return []
    out: list[Decimal] = []
    for prev, cur in pairwise(daily_nav):
        if prev[1] > 0 and cur[1] > 0:
            out.append(cur[1] / prev[1] - Decimal("1"))
    return out


def summarize_sim_result(
    cycles: Sequence[Mapping[str, Any]], daily_nav: Sequence[tuple[date, Decimal]]
) -> dict[str, Any]:
    n = len(cycles)
    wins = sum(1 for c in cycles if _d(c.get("net_pnl_rub")) > 0)
    losses = sum(1 for c in cycles if _d(c.get("net_pnl_rub")) < 0)
    gains = sum((_d(c.get("net_pnl_rub")) for c in cycles if _d(c.get("net_pnl_rub")) > 0), ZERO)
    loss_abs = -sum(
        (_d(c.get("net_pnl_rub")) for c in cycles if _d(c.get("net_pnl_rub")) < 0), ZERO
    )
    pf = gains / loss_abs if loss_abs > 0 else None
    r_vals = [_d(c["r_multiple"]) for c in cycles if c.get("r_multiple") is not None]
    exp_r = sum(r_vals, ZERO) / Decimal(len(r_vals)) if r_vals else None
    net_sum = sum((_d(c.get("net_pnl_rub")) for c in cycles), ZERO)
    exp_rub = net_sum / Decimal(n) if n else None
    comm_sum = sum((_d(c.get("commission_rub")) for c in cycles), ZERO)

    nav_vals = [v for _, v in daily_nav]
    dd_frac = ZERO
    if nav_vals and all(v > 0 for v in nav_vals):
        try:
            dd_frac = max_drawdown(nav_vals)
        except MetricsInputError:
            dd_frac = ZERO
    d_rets = _daily_returns_from_nav(daily_nav)
    try:
        sr = sharpe_ratio(d_rets) if len(d_rets) >= 2 else None
    except MetricsInputError:
        sr = None
    psr_val: float | None = None
    if sr is not None and len(d_rets) >= 2:
        try:
            psr_val = float(psr_from_returns(d_rets))
        except (MetricsInputError, ValueError):
            psr_val = None

    return {
        "closed_cycles": n,
        "wins": wins,
        "losses": losses,
        "win_rate": format(Decimal(wins) / Decimal(n), "f") if n else None,
        "pf_net": format(pf.quantize(Decimal("0.0001")), "f") if pf is not None else None,
        "pf_infinite": losses == 0 and gains > 0,
        "expectancy_r": format(exp_r.quantize(Decimal("0.0001")), "f")
        if exp_r is not None
        else None,
        "expectancy_rub": format(exp_rub.quantize(Decimal("0.01")), "f")
        if exp_rub is not None
        else None,
        "net_pnl_rub": format(net_sum.quantize(Decimal("0.01")), "f"),
        "commission_rub": format(comm_sum.quantize(Decimal("0.01")), "f"),
        "sharpe_periodic": format(sr, "f") if sr is not None else None,
        "sharpe_basis": "daily_mtm_close_returns",
        "psr": psr_val,
        "max_drawdown": format(dd_frac, "f"),
        "max_drawdown_pct": format((dd_frac * Decimal("100")).quantize(Decimal("0.0001")), "f"),
        "daily_returns": [format(x, "f") for x in d_rets],
    }


def _to_bar_events(
    rows: Sequence[Mapping[str, Any]], meta_by_uid: Mapping[str, tuple[str, str, int]]
) -> dict[str, list[BarEvent]]:
    out: dict[str, list[BarEvent]] = {}
    for idx, r in enumerate(rows):
        uid = str(r["instrument_uid"])
        if uid not in meta_by_uid:
            continue
        tkr, cc, _ls = meta_by_uid[uid]
        st = _as_dt(r["start_ts"])
        en = _as_dt(r["end_ts"])
        av = _as_dt(r["available_ts"]) if r.get("available_ts") is not None else en
        if av < en:
            av = en
        out.setdefault(uid, []).append(
            BarEvent(
                instrument_uid=uid,
                ticker=tkr,
                class_code=cc,
                timeframe="5m",
                start_ts=st,
                end_ts=en,
                available_ts=av,
                open=_d(r["open"]),
                high=_d(r["high"]),
                low=_d(r["low"]),
                close=_d(r["close"]),
                volume_lots=max(1, int(r["volume_lots"])),
                is_stale=False,
                recv_ts=en,
                mono_ns=idx + 1,
                stream_id=str(r.get("source") or "db-5m"),
                trace_id=hashlib.sha256(f"bt:{uid}:{st.isoformat()}".encode()).hexdigest(),
            )
        )
    return out


def _liquid_tickers_sql() -> str:
    return (
        "SELECT i.instrument_uid, i.ticker, i.class_code, p.lot_size FROM instruments i"
        " JOIN LATERAL (SELECT lot_size FROM instrument_params_history ph"
        " WHERE ph.instrument_uid = i.instrument_uid ORDER BY ph.valid_from DESC LIMIT 1) p ON TRUE"
        " WHERE i.class_code = 'TQBR' AND i.instrument_uid IN ("
        "   SELECT b.instrument_uid FROM bars b WHERE b.timeframe = '1d'"
        "   GROUP BY b.instrument_uid ORDER BY COALESCE(avg(b.value_rub), 0) DESC LIMIT :lim"
        " ) ORDER BY i.ticker ASC"
    )


def load_db_5m_dataset(
    engine: Engine, *, tickers: list[str] | None, top_n: int, d_from: date | None, d_to: date | None
) -> tuple[dict[str, list[BarEvent]], dict[str, tuple[str, str, int]]]:
    with engine.connect() as conn:
        if tickers:
            meta_rows = conn.execute(
                text(
                    "SELECT i.instrument_uid, i.ticker, i.class_code, p.lot_size FROM instruments i"
                    " JOIN LATERAL (SELECT lot_size FROM instrument_params_history ph"
                    " WHERE ph.instrument_uid = i.instrument_uid ORDER BY ph.valid_from DESC LIMIT 1) p ON TRUE"
                    " WHERE i.ticker IN :tkrs"
                ).bindparams(bindparam("tkrs", expanding=True)),
                {"tkrs": tickers},
            ).fetchall()
        else:
            lim = top_n if top_n > 0 else 15
            meta_rows = conn.execute(text(_liquid_tickers_sql()), {"lim": max(1, lim)}).fetchall()
        meta_by_uid = {str(r[0]): (str(r[1]), str(r[2]), int(r[3])) for r in meta_rows}
        uids = list(meta_by_uid)
        if not uids:
            return {}, {}
        sql = (
            "SELECT instrument_uid, start_ts, end_ts, available_ts, open, high, low, close, volume_lots"
            " FROM bars WHERE timeframe = '5m' AND is_stale = FALSE AND volume_lots > 0"
            " AND instrument_uid IN :uids"
        )
        params: dict[str, Any] = {"uids": uids}
        if d_from is not None:
            sql += " AND start_ts >= :d_from"
            params["d_from"] = datetime.combine(d_from, time(0, 0), tzinfo=UTC)
        if d_to is not None:
            sql += " AND end_ts <= :d_to"
            params["d_to"] = datetime.combine(d_to + timedelta(days=1), time(0, 0), tzinfo=UTC)
        sql += " ORDER BY instrument_uid, start_ts ASC, ingested_at ASC"
        rows = [
            dict(r)
            for r in conn.execute(
                text(sql).bindparams(bindparam("uids", expanding=True)), params
            ).mappings()
        ]
    return _to_bar_events(rows, meta_by_uid), meta_by_uid


def load_iss_1m_5m_dataset(
    engine: Engine,
    *,
    tickers: list[str] | None,
    top_n: int,
    iss_months: int,
    now: datetime,
    cache_dir: Path,
) -> tuple[dict[str, list[BarEvent]], dict[str, tuple[str, str, int]], dict[str, Any]]:
    from moex_agent.data.iss import parse_iss_block
    from moex_agent.data.iss_phase1 import IssHttpClient
    from moex_agent.data.iss_tls import build_strict_iss_ssl_context

    nuc = find_config("russian-trusted-root-ca.crt", subdir="infra/certs")
    ctx = build_strict_iss_ssl_context(nuc)
    now_msk = now.astimezone(MSK)
    date_to = now_msk.date() - timedelta(days=1) if now_msk.time() < time(19, 0) else now_msk.date()
    approx_start = date_to - timedelta(days=int(iss_months * 31) + 15)
    cache_dir.mkdir(parents=True, exist_ok=True)

    with engine.connect() as conn:
        if tickers:
            tk_rows = (
                conn.execute(
                    text(
                        "SELECT i.ticker AS ticker, i.instrument_uid AS instrument_uid FROM instruments i"
                        " WHERE i.ticker IN :tk AND i.class_code = 'TQBR' ORDER BY i.ticker ASC"
                    ).bindparams(bindparam("tk", expanding=True)),
                    {"tk": tickers},
                )
                .mappings()
                .all()
            )
        else:
            tk_rows = (
                conn.execute(
                    text(
                        "SELECT i.ticker AS ticker, i.instrument_uid AS instrument_uid FROM instruments i"
                        " WHERE i.class_code = 'TQBR' AND i.instrument_uid IN ("
                        "   SELECT b.instrument_uid FROM bars b WHERE b.timeframe = '1d'"
                        "   GROUP BY b.instrument_uid ORDER BY COALESCE(avg(b.value_rub), 0) DESC LIMIT :lim"
                        " ) ORDER BY i.ticker ASC"
                    ),
                    {"lim": max(1, min(top_n, 40))},
                )
                .mappings()
                .all()
            )
        selected = [(str(r["ticker"]), str(r["instrument_uid"])) for r in tk_rows][
            : max(1, min(top_n, 40))
        ]

        lot_hist: dict[str, list[tuple[datetime, int]]] = {}
        for _tkr, uid in selected:
            lrows = conn.execute(
                text(
                    "SELECT valid_from, lot_size FROM instrument_params_history WHERE instrument_uid = :u ORDER BY valid_from ASC"
                ),
                {"u": uid},
            ).fetchall()
            lot_hist[uid] = [(_as_dt(lr[0]), int(lr[1])) for lr in lrows]

        srows = conn.execute(
            text(
                "SELECT calendar_date, start_ts, end_ts FROM session_intervals"
                " WHERE session_profile = 'main' AND interval_type = 'MAIN'"
                " AND calendar_date BETWEEN :d0 AND :d1"
            ),
            {"d0": approx_start, "d1": date_to},
        ).fetchall()
        sess_by_date: dict[str, tuple[datetime, datetime]] = {
            str(r[0].isoformat()): (r[1].astimezone(UTC), r[2].astimezone(UTC)) for r in srows
        }

    start_month = date_to.month - iss_months
    start_year = date_to.year
    while start_month <= 0:
        start_month += 12
        start_year -= 1
    date_from = date(start_year, start_month, 1)

    tickers_sig = ",".join(t for t, _ in selected)
    cache_key = hashlib.sha256(
        f"iss5m-v1|{tickers_sig}|{date_from}|{date_to}".encode()
    ).hexdigest()[:24]
    cache_path = cache_dir / f"{cache_key}.json.gz"
    if cache_path.is_file():
        with gzip.open(cache_path, "rt", encoding="utf-8") as fh:
            cached = json.load(fh)
        meta_map: dict[str, Any] = cached["meta_by_uid"]
        meta_by_uid = {str(k): (str(v[0]), str(v[1]), int(v[2])) for k, v in meta_map.items()}
        bars_by_uid = _to_bar_events(cached["rows"], meta_by_uid)
        return (
            bars_by_uid,
            meta_by_uid,
            {
                "cache_hit": True,
                "cache_path": str(cache_path),
                "date_from": date_from.isoformat(),
                "date_to": date_to.isoformat(),
                "tickers": [t for t, _ in selected],
            },
        )

    all_rows: list[dict[str, Any]] = []
    day_dir = cache_dir / "daily_5m_v1"
    day_dir.mkdir(parents=True, exist_ok=True)
    fetched_days = 0
    cached_day_files = 0
    downloaded_day_files = 0
    with IssHttpClient(ssl_context=ctx, timeout_s=30.0) as client:
        cur_d = date_from
        while cur_d <= date_to:
            if cur_d.weekday() >= 5:
                cur_d += timedelta(days=1)
                continue
            key_d = cur_d.isoformat()
            if key_d in sess_by_date:
                m_start, m_end = sess_by_date[key_d]
            else:
                m_start = datetime.combine(cur_d, time(7, 0), tzinfo=UTC)
                m_end = datetime.combine(cur_d, time(15, 40), tzinfo=UTC)
            for tkr, uid in selected:
                day_cache = day_dir / f"{tkr}_{key_d}.json"
                day_rows: list[dict[str, Any]] | None = None
                if day_cache.is_file():
                    try:
                        loaded_day = json.loads(day_cache.read_text(encoding="utf-8"))
                        if isinstance(loaded_day, list):
                            day_rows = loaded_day
                            cached_day_files += 1
                    except (ValueError, OSError):
                        day_rows = None
                if day_rows is None:
                    raw_1m: list[dict[str, Any]] = []
                    start_off = 0
                    for _page in range(10):
                        body, ct = client.get_body(
                            f"/iss/engines/stock/markets/shares/boards/TQBR/securities/{tkr}/candles.json",
                            {
                                "from": key_d,
                                "till": key_d,
                                "interval": "1",
                                "start": str(start_off),
                                "iss.meta": "off",
                            },
                        )
                        rows_page = parse_iss_block(body, ct, "candles")
                        if not rows_page:
                            break
                        raw_1m.extend(rows_page)
                        if len(rows_page) < 500:
                            break
                        start_off += len(rows_page)
                    buckets: dict[datetime, list[dict[str, Any]]] = {}
                    for r1 in raw_1m:
                        b_dt = datetime.fromisoformat(str(r1["begin"])).replace(tzinfo=UTC)
                        if b_dt < m_start or b_dt >= m_end:
                            continue
                        b5 = b_dt.replace(minute=(b_dt.minute // 5) * 5, second=0, microsecond=0)
                        if b5 + timedelta(minutes=5) > m_end:
                            continue
                        buckets.setdefault(b5, []).append(r1)
                    ls_day = 1
                    for lfrom, lsz in lot_hist.get(uid, []):
                        if lfrom <= datetime.combine(cur_d, time(23, 59), tzinfo=UTC):
                            ls_day = lsz
                        else:
                            break
                    day_rows = []
                    for b5 in sorted(buckets):
                        rb = sorted(buckets[b5], key=lambda x: str(x["begin"]))
                        vol_shares = sum(Decimal(str(x["volume"])) for x in rb)
                        vol_lots = int(vol_shares / Decimal(max(1, ls_day)))
                        if vol_lots < 1:
                            continue
                        o = _d(rb[0]["open"])
                        h = max(max(_d(x["high"]) for x in rb), o)
                        lo_v = min(min(_d(x["low"]) for x in rb), o)
                        c = _d(rb[-1]["close"])
                        h = max(h, c)
                        lo_v = min(lo_v, c)
                        day_rows.append(
                            {
                                "instrument_uid": uid,
                                "start_ts": b5.isoformat(),
                                "end_ts": (b5 + timedelta(minutes=5)).isoformat(),
                                "available_ts": (b5 + timedelta(minutes=5)).isoformat(),
                                "open": str(o),
                                "high": str(h),
                                "low": str(lo_v),
                                "close": str(c),
                                "volume_lots": vol_lots,
                                "source": "ISS_1M_AGG_5M",
                            }
                        )
                    tmp_day = day_cache.with_suffix(f".{os.getpid()}.tmp")
                    tmp_day.write_text(
                        json.dumps(day_rows, ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8",
                    )
                    tmp_day.replace(day_cache)
                    downloaded_day_files += 1
                all_rows.extend(day_rows)
            fetched_days += 1
            cur_d += timedelta(days=1)
            if fetched_days % 15 == 0:
                print(
                    f"[iss-1m] processed {fetched_days} weekdays up to {key_d}, bars_5m={len(all_rows)}",
                    flush=True,
                    file=sys.stderr,
                )

    meta_dict: dict[str, list[Any]] = {
        uid: [tkr, "TQBR", lot_hist.get(uid, [(datetime.min.replace(tzinfo=UTC), 1)])[-1][1]]
        for tkr, uid in selected
    }
    tmp_cache = cache_path.with_suffix(f".{os.getpid()}.tmp")
    with gzip.open(tmp_cache, "wt", encoding="utf-8") as fh:
        json.dump(
            {"meta_by_uid": meta_dict, "rows": all_rows},
            fh,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    tmp_cache.replace(cache_path)
    meta_by_uid = {k: (str(v[0]), str(v[1]), int(v[2])) for k, v in meta_dict.items()}
    bars_by_uid = _to_bar_events(all_rows, meta_by_uid)
    return (
        bars_by_uid,
        meta_by_uid,
        {
            "cache_hit": False,
            "cache_path": str(cache_path),
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "tickers": [t for t, _ in selected],
            "day_cache_dir": str(day_dir),
            "cached_day_files": cached_day_files,
            "downloaded_day_files": downloaded_day_files,
        },
    )


def _trial_cache_lookup(
    psy: psycopg.Connection[Any],
    *,
    family: str,
    params_dict: Mapping[str, Any],
    dataset_hash: str,
    split: str,
    require_plateau: bool,
) -> tuple[UUID, dict[str, Any]] | None:
    p_hash = canonical_sha256(dict(params_dict))
    with psy.cursor() as cur:
        cur.execute(
            "SELECT trial_id, metrics FROM experiment_trials"
            " WHERE experiment_family = %(f)s AND params_sha256 = %(ph)s AND dataset_hash = %(dh)s"
            " AND split = %(sp)s AND status = 'COMPLETED' ORDER BY finished_at DESC LIMIT 1",
            {"f": family, "ph": p_hash, "dh": dataset_hash, "sp": split},
        )
        row = cur.fetchone()
    if row is None:
        return None
    m = row[1] if isinstance(row[1], dict) else {}
    if require_plateau and m.get("param_plateau_ok") is None:
        return None
    return UUID(str(row[0])), dict(m)


def _neighbor_value(
    params_cls: type[BaseModel], key: str, cur_val: Any, direction: int
) -> Any | None:
    if isinstance(cur_val, bool) or not isinstance(cur_val, (int, float, str, Decimal)):
        return None
    try:
        cur_dec = Decimal(str(cur_val))
    except Exception:
        return None
    ann = params_cls.model_fields[key].annotation if key in params_cls.model_fields else None
    if ann is int:
        step = max(1, round(abs(float(cur_dec)) * 0.15))
        cand = int(cur_dec) + direction * step
        return cand
    step_dec = max(Decimal("0.1"), (abs(cur_dec) * Decimal("0.15")).quantize(Decimal("0.01")))
    cand_dec = cur_dec + Decimal(direction) * step_dec
    if cand_dec <= 0:
        return None
    return format(cand_dec.quantize(Decimal("0.01")), "f")


def _family_sharpe_variance(
    psy: psycopg.Connection[Any], family: str
) -> tuple[int, Decimal | None]:
    with psy.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM experiment_trials WHERE experiment_family = %(f)s", {"f": family}
        )
        n_row = cur.fetchone()
        n_trials = int(n_row[0]) if n_row is not None else 0
        cur.execute(
            "SELECT (metrics->>'sharpe_periodic')::numeric FROM experiment_trials"
            " WHERE experiment_family = %(f)s AND metrics IS NOT NULL AND (metrics->>'sharpe_periodic') IS NOT NULL",
            {"f": family},
        )
        vals = [_d(r[0]) for r in cur.fetchall() if r[0] is not None]
    if len(vals) < 2:
        return n_trials, None
    m = sum(vals, ZERO) / Decimal(len(vals))
    var = sum(((v - m) ** 2 for v in vals), ZERO) / Decimal(len(vals) - 1)
    return n_trials, var


def _quant_gate_verdict(
    *,
    is_m: Mapping[str, Any],
    oos_m: Mapping[str, Any],
    dsr_oos: float | None,
    psr_oos: float | None,
    thresholds: QuantGateThresholds,
) -> dict[str, Any]:
    sr_is = _d(is_m["sharpe_periodic"]) if is_m.get("sharpe_periodic") is not None else None
    sr_oos = _d(oos_m["sharpe_periodic"]) if oos_m.get("sharpe_periodic") is not None else None
    psr_d = _d(psr_oos) if psr_oos is not None else None
    dsr_d = _d(dsr_oos) if dsr_oos is not None else None
    prob_ok = (
        psr_d is not None
        and dsr_d is not None
        and Decimal("0") < psr_d < Decimal("1")
        and Decimal("0") < dsr_d < Decimal("1")
    )
    if sr_is is None or sr_oos is None or not prob_ok or psr_d is None or dsr_d is None:
        return {
            "verdict": "REJECTED",
            "rule_codes": ["QUANT_GATE_METRICS_UNAVAILABLE"],
            "oos_is_ratio": None,
            "thresholds_note_ru": "PSR/DSR/Sharpe не определены или вышли на границу 0/1 (малая выборка, нулевая дисперсия либо округление вероятности) — пропуск через Quant Gate запрещён (fail-closed).",
        }
    try:
        ev = evaluate_quant_gate_metrics(
            is_sharpe=sr_is,
            oos_sharpe=sr_oos,
            psr=psr_d,
            dsr=dsr_d,
            thresholds=thresholds,
        )
    except QuantGateInputError as exc:
        return {
            "verdict": "REJECTED",
            "rule_codes": [f"QUANT_GATE_INPUT_REJECTED:{exc.code}"],
            "oos_is_ratio": None,
            "thresholds_note_ru": "Ядро Quant Gate отклонило входные параметры — fail-closed без пропуска.",
        }
    return {
        "verdict": ev.verdict,
        "rule_codes": ev.rule_codes,
        "oos_is_ratio": format(ev.oos_is_ratio, "f") if ev.oos_is_ratio is not None else None,
        "thresholds": {
            "oos_sharpe_min": str(thresholds.oos_sharpe_min),
            "oos_is_ratio_min": str(thresholds.oos_is_ratio_min),
            "psr_min": str(thresholds.psr_min),
            "dsr_min": str(thresholds.dsr_min),
        },
    }


def run_experiment_job(
    *,
    engine: Engine,
    psy: psycopg.Connection[Any] | None,
    strategy_id: str,
    params_overrides: Mapping[str, Any],
    events_by_uid: Mapping[str, Sequence[BarEvent]],
    meta_by_uid: Mapping[str, tuple[str, str, int]],
    commission_bps: Decimal,
    slippage_bps: Decimal,
    risk_per_trade_rub: Decimal,
    skip_plateau: bool,
    force_new: bool,
    dry_run: bool,
    family: str | None = None,
    created_by: str = "HUMAN",
    proposal_ttl_hours: int = 0,
    now_fn: Any = None,
) -> dict[str, Any]:
    now_clock = now_fn or (lambda: datetime.now(UTC))
    exp_family = family or f"trio-evolution:{strategy_id}"
    q_thresholds = load_quant_gate_thresholds(find_config("quant_gate.yaml"))

    all_bars_flat = [b for bl in events_by_uid.values() for b in bl]
    if not all_bars_flat:
        raise ValueError("Dataset has no bars to simulate")
    all_close_ts = sorted({b.end_ts for b in all_bars_flat})
    if len(all_close_ts) < 160:
        raise ValueError(
            f"Too few bars ({len(all_close_ts)}) for IS/OOS + warmup (need >= 160 bar closes)"
        )

    split_idx = max(60, min(len(all_close_ts) - 35, int(len(all_close_ts) * 0.7)))
    oos_start_ts = all_close_ts[split_idx]
    is_first_close = all_close_ts[0]
    last_close_ts = all_close_ts[-1]

    base_inst = make_strategy_instance(strategy_id, None)
    horizon_s = int(base_inst.params.horizon_seconds)
    embargo_td = timedelta(seconds=horizon_s)
    is_eval_end = oos_start_ts - embargo_td
    if is_eval_end <= all_close_ts[40]:
        embargo_td = timedelta(minutes=60)
        is_eval_end = oos_start_ts - embargo_td
    if is_eval_end <= all_close_ts[30]:
        raise ValueError("Embargo leaves no IS window on this short dataset")

    dataset_hash = bars_dataset_sha256(events_by_uid)
    history_months = round(
        (last_close_ts - all_bars_flat[0].start_ts).total_seconds() / (30.4375 * 86400), 3
    )
    initial_cash = Decimal("1000000")
    sim_cfg = {
        "risk_per_trade_rub": format(risk_per_trade_rub, "f"),
        "max_position_notional_share": "0.05",
        "max_concurrent_positions": 8,
        "commission_bps_per_side": format(commission_bps, "f"),
        "commission_source_note_ru": (
            "Наблюдённая по проводкам COMMISSION в cash_ledger счетов трио (order_stream_exec_comm) "
            "на оборот их ордеров; фолбэк 4 б.п. только если проводок ещё нет. Не смешивается с fills других тестовых счетов."
        ),
        "slippage_bps_per_side": format(slippage_bps, "f"),
        "initial_cash_rub": "1000000",
    }

    def execute_variant(
        *,
        label: str,
        overrides: Mapping[str, Any],
        split: Literal["IS", "OOS"],
        code_version_tag: str,
        extra_params_meta: Mapping[str, Any] | None = None,
        plateau_result: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        strategy = make_strategy_instance(strategy_id, overrides)
        ev_from = is_first_close if split == "IS" else oos_start_ts
        ev_to = is_eval_end if split == "IS" else last_close_ts
        params_for_hash: dict[str, Any] = {
            "strategy_params": strategy.params.model_dump(mode="json"),
            "sim": sim_cfg,
            "window": {"eval_from": ev_from.isoformat(), "eval_to": ev_to.isoformat()},
            "embargo_seconds": int(embargo_td.total_seconds()),
        }
        if extra_params_meta:
            params_for_hash["meta"] = dict(extra_params_meta)
        require_plateau = split == "OOS" and label == "challenger" and not skip_plateau

        def compute_and_pack() -> dict[str, Any]:
            summ, _ = run_sim_window(
                strategy=strategy,
                events_by_uid=events_by_uid,
                meta_by_uid=meta_by_uid,
                eval_from=ev_from,
                eval_to=ev_to,
                initial_cash=initial_cash,
                risk_per_trade=risk_per_trade_rub,
                commission_bps=commission_bps,
                slippage_bps=slippage_bps,
                max_notional_share=Decimal("0.05"),
                max_concurrent=8,
                code_version=code_version_tag,
            )
            out_m: dict[str, Any] = {
                **summ,
                "dsr": None,
                "history_months": history_months,
                "embargo_seconds": int(embargo_td.total_seconds()),
                "param_plateau_ok": None,
                "dataset_hash": dataset_hash,
                "window_from": ev_from.isoformat(),
                "window_to": ev_to.isoformat(),
                "label": label,
            }
            if plateau_result is not None:
                out_m["param_plateau_ok"] = plateau_result.get("param_plateau_ok")
                out_m["plateau_details"] = {
                    k: v for k, v in plateau_result.items() if k != "neighbors"
                }
            return out_m

        if dry_run:
            return {
                "trial_id": None,
                "reused_existing_trial": False,
                "metrics": compute_and_pack(),
                "params": params_for_hash,
            }

        if psy is None:
            raise RuntimeError("psycopg connection required for non-dry-run backtest")
        if not force_new:
            cached = _trial_cache_lookup(
                psy,
                family=exp_family,
                params_dict=params_for_hash,
                dataset_hash=dataset_hash,
                split=split,
                require_plateau=require_plateau,
            )
            if cached is not None:
                return {
                    "trial_id": str(cached[0]),
                    "reused_existing_trial": True,
                    "metrics": cached[1],
                    "params": params_for_hash,
                }

        def compute_fn() -> dict[str, Any]:
            return compute_and_pack()

        def metrics_from(m: Mapping[str, Any]) -> Mapping[str, Any]:
            return dict(m)

        trial_id, m_ret = run_registered_experiment(
            psy,
            experiment_family=exp_family,
            strategy_id=strategy_id,
            code_version=code_version_tag,
            params=params_for_hash,
            dataset_hash=dataset_hash,
            split=split,
            created_by=cast(Any, created_by),
            started_at=now_clock(),
            compute=compute_fn,
            finished_at=now_clock,
            metrics_from=metrics_from,
        )
        return {
            "trial_id": str(trial_id),
            "reused_existing_trial": False,
            "metrics": dict(m_ret),
            "params": params_for_hash,
        }

    # 1. Plateau neighbors (real trials, registered BEFORE main candidate OOS so main metrics include plateau)
    plateau_block: dict[str, Any] | None = None
    if not skip_plateau and params_overrides:
        cand_param_cls: type[BaseModel] = type(base_inst.params)
        neighbors: list[tuple[str, dict[str, Any]]] = []
        for key, new_v in params_overrides.items():
            if key not in cand_param_cls.model_fields:
                continue
            for direction in (-1, 1):
                nv = _neighbor_value(cand_param_cls, key, new_v, direction)
                if nv is None or str(nv) == str(new_v):
                    continue
                ov = {**params_overrides, key: nv}
                try:
                    make_strategy_instance(strategy_id, ov)
                except (ValidationError, ValueError):
                    continue
                neighbors.append((f"{key}:{nv}", ov))

        ref_oos_m, _ = run_sim_window(
            strategy=make_strategy_instance(strategy_id, params_overrides),
            events_by_uid=events_by_uid,
            meta_by_uid=meta_by_uid,
            eval_from=oos_start_ts,
            eval_to=last_close_ts,
            initial_cash=initial_cash,
            risk_per_trade=risk_per_trade_rub,
            commission_bps=commission_bps,
            slippage_bps=slippage_bps,
            max_notional_share=Decimal("0.05"),
            max_concurrent=8,
            code_version="plateau-ref-v1",
        )
        ref_net = _d(ref_oos_m["net_pnl_rub"])
        valid_n = 0
        good_n = 0
        neighbor_rows: list[dict[str, Any]] = []
        for tag, ov in neighbors[:6]:
            r = execute_variant(
                label="plateau_neighbor",
                overrides=ov,
                split="OOS",
                code_version_tag="plt-" + hashlib.sha256(tag.encode()).hexdigest()[:10],
                extra_params_meta={"plateau_for": tag, "trial_role": "plateau_neighbor"},
            )
            nm = r["metrics"]
            neighbor_rows.append(
                {
                    "neighbor_tag": tag,
                    "trial_id": r["trial_id"],
                    "net_pnl_rub": nm.get("net_pnl_rub"),
                    "expectancy_r": nm.get("expectancy_r"),
                    "reused": r["reused_existing_trial"],
                }
            )
            valid_n += 1
            ok_n = (
                _d(nm.get("net_pnl_rub")) >= ref_net * Decimal("0.8")
                if ref_net > 0
                else _d(nm.get("net_pnl_rub")) >= ref_net
            )
            if ok_n:
                good_n += 1
        pass_share = round(good_n / valid_n, 4) if valid_n else None
        p_ok = bool(
            valid_n >= 2
            and pass_share is not None
            and pass_share >= 0.5
            and int(ref_oos_m["closed_cycles"]) >= 10
        )
        plateau_block = {
            "param_plateau_ok": p_ok,
            "valid_neighbors_tested": valid_n,
            "neighbors_passing": good_n,
            "pass_share": pass_share,
            "neighbors": neighbor_rows,
            "plateau_rule_ru": "Каждый изменённый числовой параметр проверен в соседних точках ±15% (int шаг >=1). Сосед проходит при OOS Net PnL >= 80% кандидата (или >= базового при неположительной базе). Плато = True при >=2 валидных соседях, доле прошедших >=50% и OOS N кандидата >=10. Каждый сосед зарегистрирован в experiment_trials.",
        }

    # 2. Champion (unchanged S0 default params) and Challenger IS/OOS
    champ_is = execute_variant(
        label="champion", overrides={}, split="IS", code_version_tag="s0-champ-is-v1"
    )
    champ_oos = execute_variant(
        label="champion", overrides={}, split="OOS", code_version_tag="s0-champ-oos-v1"
    )
    chal_is = execute_variant(
        label="challenger", overrides=params_overrides, split="IS", code_version_tag="cand-is-v1"
    )
    chal_oos = execute_variant(
        label="challenger",
        overrides=params_overrides,
        split="OOS",
        code_version_tag="cand-oos-v1",
        plateau_result=plateau_block,
    )

    # 3. Exact PSR/DSR from stored daily_returns and live experiment_trials N_trials + variance
    dsr_basis_note: str
    n_trials_family = 0
    for side in (champ_oos, chal_oos, champ_is, chal_is):
        m = side["metrics"]
        d_rets = [_d(x) for x in (m.get("daily_returns") or [])]
        if not dry_run and psy is not None:
            n_trials_family, var_sr = _family_sharpe_variance(psy, exp_family)
        else:
            var_sr = None
        st = sharpe_psr_dsr(d_rets, n_trials=max(1, n_trials_family), trial_sharpe_variance=var_sr)
        m["dsr"] = st["dsr"]
        m["dsr_detail"] = {
            "psr": st["psr"],
            "dsr": st["dsr"],
            "expected_max_sr": st["expected_max_sr"],
            "n_trials_used": st["n_trials"],
            "note": st["note"],
        }
        # PSR from backtest.metrics used above; keep consistent if both computed.
        if m.get("psr") is None and st["psr"] is not None:
            m["psr"] = st["psr"]
    dsr_basis_note = (
        "PSR/DSR считаются на дневных MTM-доходностях окна; DSR использует дисперсию sharpe_periodic всех зарегистрированных испытаний семейства и N_trials = COUNT(*) experiment_trials по семейству (без фильтра по status)."
        if not dry_run
        else "Режим --dry-run: experiment_trials не менялась, N_trials=0 (поправка дисперсии не применялась)."
    )

    qg_challenger = _quant_gate_verdict(
        is_m=chal_is["metrics"],
        oos_m=chal_oos["metrics"],
        dsr_oos=chal_oos["metrics"].get("dsr"),
        psr_oos=chal_oos["metrics"].get("psr"),
        thresholds=q_thresholds,
    )
    qg_champion = _quant_gate_verdict(
        is_m=champ_is["metrics"],
        oos_m=champ_oos["metrics"],
        dsr_oos=champ_oos["metrics"].get("dsr"),
        psr_oos=champ_oos["metrics"].get("psr"),
        thresholds=q_thresholds,
    )

    summary_out: dict[str, Any] = {
        "family": exp_family,
        "strategy_id": strategy_id,
        "dry_run": dry_run,
        "dataset_hash": dataset_hash,
        "dataset": {
            "bars_total": len(all_bars_flat),
            "tickers_count": len(events_by_uid),
            "history_months": history_months,
            "bars_from": all_close_ts[0].isoformat(),
            "bars_to": last_close_ts.isoformat(),
            "is_window": [is_first_close.isoformat(), is_eval_end.isoformat()],
            "oos_window": [oos_start_ts.isoformat(), last_close_ts.isoformat()],
            "embargo_seconds": int(embargo_td.total_seconds()),
        },
        "champion_s0": {
            "is": champ_is["metrics"],
            "oos": champ_oos["metrics"],
            "trial_ids": {"is": champ_is["trial_id"], "oos": champ_oos["trial_id"]},
            "reused": {
                "is": champ_is["reused_existing_trial"],
                "oos": champ_oos["reused_existing_trial"],
            },
            "quant_gate": qg_champion,
        },
        "challenger": {
            "overrides": dict(params_overrides),
            "is": chal_is["metrics"],
            "oos": chal_oos["metrics"],
            "trial_ids": {"is": chal_is["trial_id"], "oos": chal_oos["trial_id"]},
            "reused": {
                "is": chal_is["reused_existing_trial"],
                "oos": chal_oos["reused_existing_trial"],
            },
            "quant_gate": qg_challenger,
        },
        "plateau": plateau_block,
        "n_trials_family": n_trials_family,
        "dsr_note": dsr_basis_note,
        "sim_config": sim_cfg,
    }

    if not dry_run and psy is not None:
        psy.commit()
        compact = {
            **summary_out,
            "champion_s0": {
                **summary_out["champion_s0"],
                "is": {
                    k: v
                    for k, v in summary_out["champion_s0"]["is"].items()
                    if k != "daily_returns"
                },
                "oos": {
                    k: v
                    for k, v in summary_out["champion_s0"]["oos"].items()
                    if k != "daily_returns"
                },
            },
            "challenger": {
                **summary_out["challenger"],
                "is": {
                    k: v for k, v in summary_out["challenger"]["is"].items() if k != "daily_returns"
                },
                "oos": {
                    k: v
                    for k, v in summary_out["challenger"]["oos"].items()
                    if k != "daily_returns"
                },
            },
            "plateau": (
                {k: v for k, v in summary_out["plateau"].items() if k != "neighbors"}
                if summary_out["plateau"]
                else None
            ),
        }
        with engine.begin() as conn:
            append_audit_sqlalchemy(
                conn,
                event_type="quant_backtest_summary",
                actor="quant-backtest-runner",
                trace_id="bt-" + dataset_hash[:24],
                payload=compact,
                occurred_at=now_clock().astimezone(UTC),
            )
        summary_out["audit_summary_recorded"] = True

        if proposal_ttl_hours > 0 and params_overrides:
            from moex_agent.research.change_journal import create_proposal_db

            diff_clean = {str(k): v for k, v in params_overrides.items()}
            prov_ver = (
                "bt-"
                + hashlib.sha256(
                    json.dumps(diff_clean, sort_keys=True, default=str).encode()
                ).hexdigest()[:12]
            )
            prop = create_proposal_db(
                engine,
                kind="param_change",
                target_strategy_id=strategy_id,
                title=f"Параметры {strategy_id}: проверка бэктестом ({len(diff_clean)} парам., DSR OOS={chal_oos['metrics'].get('dsr')})",
                diff=diff_clean,
                rationale=(
                    f"Champion (S0) OOS PF={champ_oos['metrics'].get('pf_net') or ('∞' if champ_oos['metrics'].get('pf_infinite') else '—')}, "
                    f"Challenger OOS PF={chal_oos['metrics'].get('pf_net') or ('∞' if chal_oos['metrics'].get('pf_infinite') else '—')}; "
                    f"Quant Gate Challenger: {qg_challenger['verdict']} ({', '.join(qg_challenger['rule_codes']) or 'пороги пройдены'}). "
                    f"История датасета {history_months} мес., плато: {plateau_block['param_plateau_ok'] if plateau_block else 'не запрошено/база'}."
                ),
                risk_note="Заявка создана из бэктест-раннера: одобрение фиксируется только в журнале и не меняет параметры живой торговли автоматически.",
                ttl_hours=int(proposal_ttl_hours),
                base_version_id="sandbox-trio-v1",
                proposed_version_id=prov_ver,
                context={
                    "champion_challenger": compact,
                    "dataset_hash": dataset_hash,
                    "proposed_version_id_new": prov_ver,
                },
                source="AGENT_API" if created_by != "HUMAN" else "OPERATOR_UI",
                actor="quant-backtest-runner",
                trace_id="prop-" + dataset_hash[:20] + "-" + prov_ver[-6:],
            )
            summary_out["created_proposal_id"] = prop["proposal_id"]
            summary_out["created_proposal_version_id"] = prop["proposed_version_id"]

    return summary_out


def run_sim_window(
    *,
    strategy: BarStrategy,
    events_by_uid: Mapping[str, Sequence[BarEvent]],
    meta_by_uid: Mapping[str, tuple[str, str, int]],
    eval_from: datetime,
    eval_to: datetime,
    initial_cash: Decimal,
    risk_per_trade: Decimal,
    commission_bps: Decimal,
    slippage_bps: Decimal,
    max_notional_share: Decimal,
    max_concurrent: int,
    code_version: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    tf_delta = timedelta(minutes=5)
    res = run_bar_simulation(
        strategy=strategy,
        bars_by_uid=events_by_uid,
        meta_by_uid=meta_by_uid,
        code_version=code_version,
        risk_per_trade_rub=risk_per_trade,
        initial_cash_rub=initial_cash,
        max_position_notional_share=max_notional_share,
        max_concurrent_positions=max_concurrent,
        commission_bps_per_side=commission_bps,
        slippage_bps_per_side=slippage_bps,
        eval_from_ts=eval_from,
        eval_to_ts=eval_to,
        actions_from_start_ts=eval_from - tf_delta,
        close_open_at_end=True,
    )
    d0 = eval_from.astimezone(MSK).date()
    d1 = eval_to.astimezone(MSK).date()
    win_nav = [(d, v) for d, v in res.daily_nav if d0 <= d <= d1]
    summ = summarize_sim_result(res.closed_cycles, win_nav)
    summ["daily_nav_points_window"] = len(win_nav)
    return summ, res.closed_cycles


def _observed_cost_defaults(engine: Engine) -> tuple[Decimal, Decimal]:
    """Observed commission bps/side and risk budget ONLY from trio sandbox accounts.

    Commission comes from `cash_ledger` COMMISSION postings (`order_stream_exec_comm:<order_uuid>`)
    matched to trio order turnover — never from `fills.commission_rub` across unrelated test accounts.
    """
    comm_bps = Decimal("4")
    risk_pt = Decimal("7500")
    cfg_path = find_trio_accounts_config()
    bindings = load_trio_bindings_from_config(cfg_path) if cfg_path is not None else []
    aids = [str(b["account_id"]) for b in bindings if b.get("account_id")]
    trio_sids = [str(s.params.strategy_id) for s in build_trio_strategies()]
    with engine.connect() as conn:
        if aids:
            obs_bps, _meta = compute_ledger_commission_bps_per_side(conn, aids)
            if obs_bps is not None and obs_bps > 0:
                comm_bps = obs_bps
        if trio_sids:
            rb = conn.execute(
                text(
                    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY risk_budget_rub)"
                    " FROM signals WHERE strategy_id IN :sids"
                    " AND direction IN ('LONG','SHORT') AND risk_budget_rub > 0"
                ).bindparams(bindparam("sids", expanding=True)),
                {"sids": trio_sids},
            ).scalar_one_or_none()
            if rb is not None and _d(rb) > 0:
                risk_pt = _d(rb).quantize(Decimal("1"))
    return comm_bps, risk_pt


def is_paper_trading_window_msk(dt_utc: datetime) -> bool:
    """True inside 09:40–19:15 MSK on Mon–Fri (protects live sandbox CPU from heavy backtests)."""
    t = dt_utc.astimezone(MSK)
    if t.weekday() >= 5:
        return False
    minutes = t.hour * 60 + t.minute
    return (9 * 60 + 40) <= minutes <= (19 * 60 + 15)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Registered trio strategy backtest (Champion vs S0 Challenger)"
    )
    ap.add_argument("--strategy-id", required=True)
    ap.add_argument("--source", choices=["db", "iss-1m"], default="db")
    ap.add_argument(
        "--from", dest="d_from", default=None, help="YYYY-MM-DD start MSK date (db source)"
    )
    ap.add_argument("--to", dest="d_to", default=None, help="YYYY-MM-DD end MSK date (db source)")
    ap.add_argument("--iss-months", type=int, default=6)
    ap.add_argument(
        "--tickers", default=None, help="Comma-separated tickers (overrides top-n selection)"
    )
    ap.add_argument("--top-n", type=int, default=12, help="Top liquid TQBR tickers count")
    ap.add_argument(
        "--params-json", default="{}", help="JSON dict of strategy param overrides for Challenger"
    )
    ap.add_argument(
        "--commission-bps",
        type=float,
        default=0.0,
        help="Per-side commission bps (0 = observed from fills, fallback 4)",
    )
    ap.add_argument(
        "--slippage-bps", type=float, default=2.0, help="Per-side slippage bps assumption"
    )
    ap.add_argument(
        "--risk-per-trade-rub",
        type=float,
        default=0.0,
        help="0 = observed median live signal risk budget",
    )
    ap.add_argument("--skip-plateau", action="store_true")
    ap.add_argument(
        "--force-new",
        action="store_true",
        help="Register new trial even if identical COMPLETED trial cached",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="Simulate and print JSON without DB writes"
    )
    ap.add_argument(
        "--proposal-ttl-hours",
        type=int,
        default=0,
        help="If >0 (12..24), also file ChangeProposal into Inbox",
    )
    ap.add_argument("--output-json", default=None)
    ap.add_argument(
        "--allow-during-window",
        action="store_true",
        help="Explicit operator override of 09:40-19:15 MSK window guard for --source iss-1m",
    )
    args = ap.parse_args()

    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise SystemExit("DATABASE_URL env is required")
    if args.proposal_ttl_hours != 0 and not (12 <= args.proposal_ttl_hours <= 24):
        raise SystemExit("--proposal-ttl-hours must be 0 (no proposal) or 12..24")

    if (
        args.source == "iss-1m"
        and not args.dry_run
        and not getattr(args, "allow_during_window", False)
        and is_paper_trading_window_msk(datetime.now(UTC))
    ):
        raise SystemExit(
            "Тяжёлый ISS-бэктест запрещён в окне живой песочницы (09:40–19:15 МСК будней): запускайте до 09:30, после 19:15 МСК или в выходные (не ставьте --allow-during-window без согласия оператора)."
        )

    overrides = json.loads(args.params_json or "{}")
    if not isinstance(overrides, dict):
        raise SystemExit("--params-json must be a JSON object")

    engine = create_engine(url, pool_pre_ping=True, future=True)
    dsn = to_psycopg_dsn(url)
    tickers_list = (
        [t.strip().upper() for t in args.tickers.split(",") if t.strip()] if args.tickers else None
    )

    try:
        if args.source == "db":
            events_by_uid, meta_by_uid = load_db_5m_dataset(
                engine,
                tickers=tickers_list,
                top_n=args.top_n,
                d_from=date.fromisoformat(args.d_from) if args.d_from else None,
                d_to=date.fromisoformat(args.d_to) if args.d_to else None,
            )
            iss_meta: dict[str, Any] = {"source": "postgres bars (5m)"}
        else:
            events_by_uid, meta_by_uid, iss_meta = load_iss_1m_5m_dataset(
                engine,
                tickers=tickers_list,
                top_n=args.top_n,
                iss_months=max(1, min(12, args.iss_months)),
                now=datetime.now(UTC),
                cache_dir=Path(
                    os.environ.get("MOEX_ISS_5M_CACHE_DIR")
                    or str(Path(tempfile.gettempdir()) / "moex_iss_5m_cache")
                ),
            )
            iss_meta["source"] = "MOEX ISS official 1m candles aggregated to main-session 5m"

        obs_comm, obs_risk = _observed_cost_defaults(engine)
        comm_bps = Decimal(str(args.commission_bps)) if args.commission_bps > 0 else obs_comm
        risk_pt = Decimal(str(args.risk_per_trade_rub)) if args.risk_per_trade_rub > 0 else obs_risk

        if args.dry_run:
            out = run_experiment_job(
                engine=engine,
                psy=None,
                strategy_id=args.strategy_id,
                params_overrides=overrides,
                events_by_uid=events_by_uid,
                meta_by_uid=meta_by_uid,
                commission_bps=comm_bps,
                slippage_bps=Decimal(str(args.slippage_bps)),
                risk_per_trade_rub=risk_pt,
                skip_plateau=args.skip_plateau,
                force_new=args.force_new,
                dry_run=True,
            )
        else:
            with psycopg.connect(dsn, connect_timeout=10) as psy:
                out = run_experiment_job(
                    engine=engine,
                    psy=psy,
                    strategy_id=args.strategy_id,
                    params_overrides=overrides,
                    events_by_uid=events_by_uid,
                    meta_by_uid=meta_by_uid,
                    commission_bps=comm_bps,
                    slippage_bps=Decimal(str(args.slippage_bps)),
                    risk_per_trade_rub=risk_pt,
                    skip_plateau=args.skip_plateau,
                    force_new=args.force_new,
                    dry_run=False,
                    proposal_ttl_hours=args.proposal_ttl_hours,
                )
        out["dataset_source_info"] = iss_meta
        text_out = json.dumps(out, ensure_ascii=False, indent=2, default=str)
        if args.output_json:
            Path(args.output_json).write_text(text_out + "\n", encoding="utf-8")
        print(text_out)
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {"ok": False, "error_type": type(exc).__name__, "error": str(exc)[:800]},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
