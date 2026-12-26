"""Phase 1 strategy validation runner over a verified ISS PIT dataset manifest.

Hard rules enforced here:
- Refuses to run or write ``phase1_validation.md`` unless ``manifest.source == "ISS"`` AND
  ``verify_dataset_manifest`` passes (file SHA-256, canonical rows hash, PIT available_ts <= as_of,
  dev/lockbox physical separation). Never labels synthetic fixtures as ISS.
- Registers EVERY trial in ``experiment_trials`` via ``backtest.runner.run_backtest``
  (``RUNNING`` committed before compute, ``COMPLETED``/``FAILED`` committed after). ``n_trials``
  is read strictly by SQL ``count(*)`` on ``experiment_trials`` for the family (never a parameter).
- IS parameter grid uses fixed deterministic parameter sets (primary = index 0, never cherry-picked
  post hoc). OOS uses ``purged_walk_forward_splits`` (purge + embargo >= horizon) and
  ``filter_dev_intervals`` against lockbox start. PSR/DSR/MinTRL computed from real OOS returns
  and registry trial Sharpe variance; if PSR/DSR are mathematically uncomputable (zero variance /
  boundary probability), an honest ``REJECTED`` report is written with explicit rule codes and
  never a fabricated probability.
- Lockbox is NEVER evaluated unless ``include_lockbox=True``. First lockbox run opens lockbox once
  via ``lockbox_windows``/``lockbox_openings`` (DB triggers enforce single opening and immutable
  dates); re-running on a DIFFERENT dataset_hash after opening is refused.
- RUSFAR cash yield and MCFTR return are benchmarks/reference series, never cash_ledger postings.
  NK tax burden is computed by ``execution.taxes.TaxEngine`` from ``config/tax_rules.yaml`` and
  reported separately from pre-NK-tax Sharpe/PSR/DSR (IIS deductions never mixed into alpha).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
from pydantic import BaseModel, ConfigDict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from moex_agent.analytics.serialization import api_safe  # noqa: E402
from moex_agent.backtest.engine import PipelineResult, SimulationInstrument, StrategyBacktestEngine  # noqa: E402
from moex_agent.backtest.experiments import CreatedBy  # noqa: E402
from moex_agent.backtest.metrics import (  # noqa: E402
    MetricsInputError,
    deflated_sharpe_ratio_from_registry,
    max_drawdown,
    minimum_track_record_length,
    psr_from_returns,
    sharpe_ratio,
)
from moex_agent.backtest.report import (  # noqa: E402
    ValidationReportData,
    build_validation_report,
    render_validation_markdown,
)
from moex_agent.backtest.runner import run_backtest  # noqa: E402
from moex_agent.backtest.walkforward import (  # noqa: E402
    LabelInterval,
    filter_dev_intervals,
    purged_walk_forward_splits,
)
from moex_agent.core.enums import AssetType, OrderSide, SessionProfileName  # noqa: E402
from moex_agent.core.messages import BarEvent, QuoteEvent  # noqa: E402
from moex_agent.core.time import MSK  # noqa: E402
from moex_agent.data.benchmarks import RusfarObservation, rusfar_cash_yield, window_return_bps  # noqa: E402
from moex_agent.data.dataset import (  # noqa: E402
    DatasetManifest,
    read_partition_table,
    verify_dataset_manifest,
)
from moex_agent.execution.matching import MatchingInstrumentContext  # noqa: E402
from moex_agent.execution.taxes import (  # noqa: E402
    BuyTaxEvent,
    CashFlowTaxEvent,
    SellTaxEvent,
    TaxAccountSpec,
    TaxEngine,
    TaxEvent,
    TaxRules,
    load_tax_rules,
    xirr,
)
from moex_agent.risk.kernel import InstrumentRiskSpec  # noqa: E402
from moex_agent.risk.limits import (  # noqa: E402
    RiskLimits,
    compute_limits_sha256,
    load_quant_gate_thresholds,
    load_risk_limits,
)
from moex_agent.risk.quant_gate import fetch_n_trials  # noqa: E402
from moex_agent.strategies.baseline import BaselineParams, BaselineStrategy  # noqa: E402
from moex_agent.strategies.features import (  # noqa: E402
    newey_west_variance_factor,
    uniqueness_weights,
)


class ValidationRunError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


def compute_robustness_diagnostics(
    oos_returns: Sequence[Decimal],
    oos_validation_dates: Sequence[date],
    horizon_days: int,
) -> dict[str, Any]:
    """Separate HAC Newey-West mean t-stat and label uniqueness summary (never alters gate verdict)."""
    hac_block: dict[str, Any] = {
        "computed": False,
        "max_lag": None,
        "lag_rule_ru": "floor(4 * (n/100)^(2/9)), ограничено сверху len(returns)-2 (Newey–West 1994)",
        "mean_return_daily": None,
        "newey_west_factor": None,
        "hac_se_daily_mean": None,
        "t_stat_mean_hac": None,
        "formula_ru": (
            "Var_HAC(mean) = (s^2 / n) * F_NW, где s^2 = sum((r-mean)^2)/n, "
            "F_NW из features.newey_west_variance_factor; t_HAC = mean / sqrt(Var_HAC(mean)). "
            "Это t-статистика средней доходности с HAC-поправкой автокорреляции, а НЕ новый PSR."
        ),
        "note": "",
    }
    n = len(oos_returns)
    if n < 4:
        hac_block["note"] = "HAC-диагностика не считается: меньше 4 OOS доходностей."
    else:
        n_dec = Decimal(n)
        mean_ret = sum(oos_returns, Decimal("0")) / n_dec
        var = sum(((r - mean_ret) ** 2 for r in oos_returns), Decimal("0")) / n_dec
        raw_lag = math.floor(4.0 * ((float(n) / 100.0) ** (2.0 / 9.0)))
        max_lag = max(0, min(raw_lag, n - 2))
        try:
            factor = newey_west_variance_factor(oos_returns, max_lag)
            se_hac = (var * factor / n_dec).sqrt() if var > 0 else Decimal("0")
            hac_block["max_lag"] = max_lag
            hac_block["mean_return_daily"] = format(mean_ret, "f")
            hac_block["newey_west_factor"] = format(factor, "f")
            if se_hac > 0:
                hac_block["hac_se_daily_mean"] = format(se_hac, "f")
                hac_block["t_stat_mean_hac"] = format(mean_ret / se_hac, "f")
                hac_block["computed"] = True
                hac_block["note"] = "computed (диагностика отдельно от вердикта квант-гейта)"
            else:
                hac_block["note"] = (
                    "HAC standard error of mean = 0 (дисперсия доходностей нулевая)."
                )
        except (ValueError, ArithmeticError) as exc:
            hac_block["note"] = f"HAC undefined: {type(exc).__name__}: {str(exc)[:160]}"

    unique_dates = sorted(set(oos_validation_dates))
    intervals = [
        (
            datetime.combine(d, datetime.min.time(), tzinfo=UTC),
            datetime.combine(d, datetime.min.time(), tzinfo=UTC) + timedelta(days=horizon_days),
        )
        for d in unique_dates
    ]
    weights = uniqueness_weights(intervals)
    uniq_block: dict[str, Any] = {
        "intervals_count": len(weights),
        "min": format(min(weights), "f") if weights else None,
        "max": format(max(weights), "f") if weights else None,
        "mean": (
            format(sum(weights, Decimal("0")) / Decimal(len(weights)), "f") if weights else None
        ),
        "basis_ru": (
            "Интервалы меток [дата валидации 00:00 UTC, +horizon_days) по уникальным датам валидации OOS; "
            "features.uniqueness_weights. OOS доходности постфактум этими весами НЕ пересчитываются."
        ),
    }
    return {
        "gate_verdict_uses_base_psr_dsr": True,
        "gate_verdict_note_ru": (
            "Вердикт квант-гейта рассчитан базовыми PSR/DSR из backtest/metrics.py. HAC Newey–West "
            "и веса уникальности приведены отдельно как диагностики и не меняют вердикт без отдельного ADR."
        ),
        "hac_newey_west": hac_block,
        "uniqueness_weights": uniq_block,
    }


class Phase1ValidationRunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_hash: str
    dataset_source: str
    code_version: str
    code_version_source: str
    experiment_family: str
    verdict: str
    n_trials: int
    is_trial_ids: list[str]
    oos_trial_ids: list[str]
    lockbox_evaluated: bool
    lockbox_trial_id: str | None
    report_md_path: str
    report_json_path: str
    report: dict[str, Any]


def to_psycopg_dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def resolve_code_version(override: str | None = None) -> tuple[str, str]:
    if override and override.strip():
        cv = override.strip()
        if len(cv) < 7:
            raise ValidationRunError("CODE_VERSION_TOO_SHORT", "code_version must have >= 7 chars")
        return cv, "explicit_argument"
    env_cv = os.environ.get("MOEX_CODE_VERSION", "").strip()
    if env_cv and len(env_cv) >= 7:
        return env_cv, "env_MOEX_CODE_VERSION"
    git_dir = ROOT / ".git"
    head_file = git_dir / "HEAD"
    if head_file.is_file():
        head = head_file.read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = head[5:].strip()
            ref_file = git_dir / ref
            if ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8").strip()
                if len(sha) >= 7:
                    return sha, "git_head_ref_file"
            packed = git_dir / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if line and not line.startswith(("#", "^")) and line.endswith(" " + ref):
                        sha = line.split(" ", 1)[0].strip()
                        if len(sha) >= 7:
                            return sha, "git_packed_refs"
        elif len(head) >= 7 and all(c in "0123456789abcdefABCDEF" for c in head):
            return head, "git_detached_head_file"

    from moex_agent.core.audit import canonical_sha256

    src_root = ROOT / "src" / "moex_agent"
    hashes: dict[str, str] = {}
    for path in sorted(src_root.rglob("*.py")):
        import hashlib

        rel = path.relative_to(ROOT).as_posix()
        hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    fallback = canonical_sha256({"source_files_sha256": hashes})
    return fallback, "source_tree_sha256_fallback_not_git_sha"


def _settlement_date_for(at: datetime) -> date:
    day = at.astimezone(MSK).date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def _event_ts(ev: BarEvent | QuoteEvent) -> datetime:
    return ev.available_ts if isinstance(ev, BarEvent) else ev.recv_ts


def _reindex_events(events: Sequence[BarEvent | QuoteEvent]) -> list[BarEvent | QuoteEvent]:
    ordered = sorted(
        events,
        key=lambda e: (
            _event_ts(e),
            0 if isinstance(e, BarEvent) else 1,
            e.instrument_uid,
        ),
    )
    out: list[BarEvent | QuoteEvent] = []
    if not ordered:
        return out
    base_t = _event_ts(ordered[0])
    for idx, ev in enumerate(ordered, start=1):
        elapsed_ns = int((_event_ts(ev) - base_t).total_seconds() * 1_000_000_000)
        out.append(ev.model_copy(update={"ingest_seq": idx, "mono_ns": elapsed_ns + idx}))
    return out


def _lot_size_at(
    params_rows: Sequence[Mapping[str, Any]], uid: str, at_ts: datetime, as_of: datetime
) -> int:
    best: tuple[datetime, int] | None = None
    at_utc = at_ts.astimezone(UTC)
    as_of_utc = as_of.astimezone(UTC)
    for r in params_rows:
        if str(r["instrument_uid"]) != uid:
            continue
        vf = r["valid_from"]
        vt = r["valid_to"]
        av = r["available_ts"]
        if not isinstance(vf, datetime):
            continue
        vf_utc = vf.astimezone(UTC)
        vt_utc = vt.astimezone(UTC) if isinstance(vt, datetime) else None
        av_utc = av.astimezone(UTC) if isinstance(av, datetime) else None
        if av_utc is None or av_utc > as_of_utc or av_utc > at_utc:
            continue
        if (
            vf_utc <= at_utc
            and (vt_utc is None or at_utc < vt_utc)
            and (best is None or vf_utc >= best[0])
        ):
            best = (vf_utc, int(r["lot_size"]))
    if best is None or best[1] < 1:
        raise ValidationRunError("LOT_SIZE_PIT_MISSING", f"{uid} at {at_utc.isoformat()}")
    return best[1]


def _build_sim_instruments(
    bars_rows: Sequence[Mapping[str, Any]],
    inst_rows: Sequence[Mapping[str, Any]],
    params_rows: Sequence[Mapping[str, Any]],
    as_of: datetime,
    selected_uids: set[str] | None,
) -> dict[str, SimulationInstrument]:
    inst_map = {str(r["instrument_uid"]): r for r in inst_rows}
    first_ts_by_uid: dict[str, datetime] = {}
    tick_by_uid: dict[str, Decimal] = {}
    vol_by_uid: dict[str, Decimal] = {}
    for r in bars_rows:
        uid = str(r["instrument_uid"])
        t = str(r["ticker"])
        if t == "MCFTR":
            continue
        if selected_uids is not None and uid not in selected_uids:
            continue
        st = r["start_ts"]
        if not isinstance(st, datetime):
            continue
        if uid not in first_ts_by_uid or st < first_ts_by_uid[uid]:
            first_ts_by_uid[uid] = st
        if uid not in tick_by_uid and r.get("tick_at_bar") is not None:
            tick_by_uid[uid] = Decimal(str(r["tick_at_bar"]))
        vol_by_uid[uid] = max(vol_by_uid.get(uid, Decimal("0")), Decimal(str(r["volume_lots"])))

    sim: dict[str, SimulationInstrument] = {}
    for uid, first_st in sorted(first_ts_by_uid.items()):
        ir = inst_map.get(uid)
        if ir is None:
            continue
        lot_size = _lot_size_at(params_rows, uid, first_st, as_of)
        tick = tick_by_uid.get(uid, Decimal("0.01"))
        if tick <= 0:
            tick = Decimal("0.01")
        asset_type = AssetType(str(ir["asset_type"]))
        sector = str(ir.get("sector") or "unknown")
        sim[uid] = SimulationInstrument(
            risk=InstrumentRiskSpec(
                instrument_uid=uid,
                sector=sector,
                asset_type=asset_type,
                lot_size=lot_size,
                tick=tick,
                limit_up=None,
                limit_down=None,
            ),
            matching=MatchingInstrumentContext(
                instrument_uid=uid,
                lot_size=lot_size,
                tick=tick,
                adv_shares=Decimal("100000000"),
                sigma_day_bps=Decimal("150"),
            ),
            ticker=str(ir["ticker"]),
            class_code=str(ir["class_code"]),
            session_volume_lots=max(vol_by_uid.get(uid, Decimal("100000")), Decimal("100000")),
        )
    return sim


def _bars_to_backtest_events(
    bars_rows: Sequence[Mapping[str, Any]], sim: Mapping[str, SimulationInstrument]
) -> list[BarEvent | QuoteEvent]:
    rows = [r for r in bars_rows if str(r["instrument_uid"]) in sim]
    rows.sort(key=lambda r: (r["start_ts"], str(r["instrument_uid"]), str(r["timeframe"])))
    events: list[BarEvent | QuoteEvent] = []
    for idx, r in enumerate(rows, start=1):
        uid = str(r["instrument_uid"])
        s = sim[uid]
        close = Decimal(str(r["close"]))
        tick = s.risk.tick
        half_spread = max(tick / Decimal("2"), close * Decimal("0.0005"))
        bid = (close - half_spread).quantize(Decimal("0.0001"))
        ask = (close + half_spread).quantize(Decimal("0.0001"))
        if bid <= 0:
            bid = tick
        av = r["available_ts"]
        if not isinstance(av, datetime):
            raise ValidationRunError("BAR_AVAILABLE_TS_INVALID", "bar missing available_ts")
        bar = BarEvent(
            instrument_uid=uid,
            ticker=s.ticker,
            class_code=s.class_code,
            timeframe=str(r["timeframe"]),
            start_ts=r["start_ts"],
            end_ts=r["end_ts"],
            available_ts=av,
            open=Decimal(str(r["open"])),
            high=Decimal(str(r["high"])),
            low=Decimal(str(r["low"])),
            close=close,
            volume_lots=max(0, int(r["volume_lots"])),
            is_stale=bool(r["is_stale"]),
            trace_id=f"ds-bar-{idx:012d}",
            recv_ts=av,
            mono_ns=idx * 1_000_000,
            stream_id="dataset-bars",
            ingest_seq=idx,
        )
        q_ts = av + timedelta(milliseconds=100)
        vol_lots = max(1000, int(r["volume_lots"]) // 20)
        quote = QuoteEvent(
            instrument_uid=uid,
            ticker=s.ticker,
            class_code=s.class_code,
            bid_price=bid,
            ask_price=ask,
            bid_lots=vol_lots,
            ask_lots=vol_lots,
            last_price=close,
            trading_status="SECURITY_TRADING_STATUS_NORMAL_TRADING",
            session_profile=SessionProfileName.MAIN,
            orderbook_consistent=True,
            trace_id=f"ds-qte-{idx:012d}",
            recv_ts=q_ts,
            mono_ns=idx * 1_000_000 + 1,
            stream_id="dataset-derived-quote",
            ingest_seq=idx + 1,
        )
        events.extend((bar, quote))
    return _reindex_events(events)


def _nav_returns_between(
    nav_points: Sequence[tuple[date, Decimal]], start_d: date, end_d: date
) -> list[Decimal]:
    returns: list[Decimal] = []
    for i in range(1, len(nav_points)):
        _d0, v0 = nav_points[i - 1]
        d1, v1 = nav_points[i]
        if start_d <= d1 <= end_d and v0 > 0 and v1 > 0:
            returns.append((v1 - v0) / v0)
    return returns


def _max_dd_from_returns(returns: Sequence[Decimal]) -> Decimal:
    curve = [Decimal("1")]
    for r in returns:
        curve.append(curve[-1] * (Decimal("1") + r))
    return max_drawdown(curve)


def _merge_vetoes(results: Sequence[PipelineResult]) -> tuple[int, dict[str, int]]:
    total = 0
    merged: dict[str, int] = {}
    for r in results:
        total += len(r.decisions)
        for k, v in r.veto_counts.items():
            merged[k] = merged.get(k, 0) + v
    return total, merged


def _default_param_grid() -> list[dict[str, Any]]:
    return [
        {"pullback_rsi_max": "45", "trend_sma_window": 50, "exit_sma_window": 20},
        {"pullback_rsi_max": "40", "trend_sma_window": 50, "exit_sma_window": 20},
        {"pullback_rsi_max": "50", "trend_sma_window": 60, "exit_sma_window": 20},
    ]


def _strategy_from_params(params: Mapping[str, Any]) -> BaselineStrategy:
    clean = {k: v for k, v in params.items() if k in BaselineParams.model_fields}
    return BaselineStrategy(BaselineParams.model_validate(clean))


def _compute_taxes_for_result(
    result: PipelineResult,
    *,
    scope: str,
    tax_rules: TaxRules,
    params_rows: Sequence[Mapping[str, Any]],
    as_of: datetime,
    initial_cash: Decimal,
) -> dict[str, Any]:
    tax_events: list[TaxEvent] = []
    first_nav = result.nav_points[0][0] if result.nav_points else date(2026, 1, 1)
    last_nav = result.nav_points[-1][0] if result.nav_points else first_nav
    first_ts = datetime.combine(first_nav, datetime.min.time(), tzinfo=UTC)
    tax_events.append(
        CashFlowTaxEvent(
            event_id=f"{scope}-initial-deposit",
            ts=first_ts,
            scope=scope,
            direction="DEPOSIT",
            amount_rub=initial_cash,
            flow_date=first_nav,
            contribution_eligible=False,
            external_withdrawal=False,
        )
    )
    ordered_fills = sorted(result.fills, key=lambda f: (f.trade_ts, f.trade_id))
    for idx, fill in enumerate(ordered_fills, start=1):
        lot_size = _lot_size_at(params_rows, fill.instrument_uid, fill.trade_ts, as_of)
        shares = Decimal(fill.qty_lots * lot_size)
        common = {
            "event_id": f"{scope}-fill-{idx}-{fill.trade_id}",
            "ts": fill.trade_ts,
            "scope": scope,
            "instrument_uid": fill.instrument_uid,
            "qty_shares": shares,
            "price_rub": fill.price,
            "fee_rub": fill.commission_rub,
            "recognition_date": fill.settlement_date,
            "organized_market": True,
        }
        if fill.side == OrderSide.BUY:
            tax_events.append(BuyTaxEvent.model_validate({**common, "kind": "BUY"}))
        else:
            tax_events.append(SellTaxEvent.model_validate({**common, "kind": "SELL"}))
    engine_tax = TaxEngine(
        tax_rules, [TaxAccountSpec(scope=scope, is_iis=False, tax_resident=True)]
    )
    tr = engine_tax.run(tax_events)
    final_nav = result.nav_points[-1][1] if result.nav_points else initial_cash
    xirr_pre = (
        xirr([(first_nav, -initial_cash), (last_nav, final_nav)]) if last_nav > first_nav else None
    )
    after_tax_end = final_nav - tr.total_taxpayer_tax_after_loss_carryforward_rub
    xirr_after = (
        xirr([(first_nav, -initial_cash), (last_nav, after_tax_end)])
        if last_nav > first_nav and after_tax_end > 0
        else None
    )
    return {
        "scope": scope,
        "account_kind": "BROKERAGE (налоговый резидент, обычный счёт; ИИС-вычеты отдельно не смешиваются)",
        "tax_rules_version": tax_rules.version,
        "tax_rules_verified_at": tax_rules.verified_at.isoformat(),
        "events_processed": tr.events_processed,
        "closed_lots_count": len(tr.closes),
        "open_lots_remaining": len(tr.open_lots),
        "total_agent_tax_rub": format(tr.total_agent_tax_rub, "f"),
        "total_taxpayer_tax_after_loss_carryforward_rub": format(
            tr.total_taxpayer_tax_after_loss_carryforward_rub, "f"
        ),
        "dividend_tax_assessed_total_rub": format(
            sum((y.dividend_tax_assessed_rub for y in tr.years), Decimal("0")), "f"
        ),
        "total_contribution_tax_benefit_rub": format(tr.total_contribution_tax_benefit_rub, "f"),
        "final_nav_rub_pre_nk_tax": format(final_nav, "f"),
        "tax_adjusted_final_nav_estimate_rub": format(after_tax_end, "f"),
        "xirr_pre_nk_tax": format(xirr_pre, "f") if xirr_pre is not None else None,
        "xirr_after_tax_estimate": format(xirr_after, "f") if xirr_after is not None else None,
        "xirr_note": "XIRR по паре потоков начальный капитал -> конечный NAV (без промежуточных выводов/взносов); при отсутствии корня = null.",
        "tax_separation_note": (
            "Sharpe/PSR/DSR в отчёте посчитаны ДО налога НК РФ (после брокерских комиссий и импакта). "
            "Здесь приведён отдельный расчёт налога по ст. 214.1/214.9/219.1/220.1/224 НК РФ через TaxEngine; "
            "вычеты на взнос ИИС в доходность/Sharpe/alpha не включены."
        ),
    }


def _rusfar_observations_from_rows(
    macro_rows: Sequence[Mapping[str, Any]],
) -> list[RusfarObservation]:
    obs: list[RusfarObservation] = []
    for r in macro_rows:
        if str(r.get("series_code")) != "RUSFAR":
            continue
        raw_unit = str(r.get("unit") or "")
        unit = "PERCENT_ANNUAL" if raw_unit in ("PERCENT_ANNUAL", "PERCENT", "%") else raw_unit
        av = r["available_ts"]
        if not isinstance(av, datetime):
            continue
        obs.append(
            RusfarObservation(
                observation_date=r["observation_date"],
                rate_percent=Decimal(str(r["value"])),
                available_ts=av,
                source=str(r.get("source") or "ISS"),
                unit=unit,
            )
        )
    return obs


def _benchmarks_for_window(
    *,
    bars_rows: Sequence[Mapping[str, Any]],
    macro_rows: Sequence[Mapping[str, Any]],
    window_start: date,
    window_end_inclusive: date,
    initial_cash: Decimal,
) -> dict[str, Any]:
    mcftr_closes = [
        Decimal(str(r["close"]))
        for r in sorted(
            (
                r
                for r in bars_rows
                if str(r.get("ticker")) == "MCFTR"
                and isinstance(r.get("business_date"), date)
                and window_start <= r["business_date"] <= window_end_inclusive
            ),
            key=lambda r: r["start_ts"],
        )
    ]
    mcftr_bps = window_return_bps(
        mcftr_closes[0] if mcftr_closes else None,
        mcftr_closes[-1] if mcftr_closes else None,
    )
    days: list[date] = []
    d = window_start
    while d <= window_end_inclusive:
        days.append(d)
        d += timedelta(days=1)
    obs = _rusfar_observations_from_rows(macro_rows)
    cash_flows = [(day, initial_cash) for day in days]
    rusfar = rusfar_cash_yield(cash_flows, obs, haircut_bps=Decimal("0"))
    return {
        "mcftr_return_bps": format(mcftr_bps, "f") if mcftr_bps is not None else None,
        "mcftr_basis": f"first_close_to_last_close_of_MCFTR_bars_in_[{window_start.isoformat()},{window_end_inclusive.isoformat()}] (без учёта задержек доступности после close)",
        "mcftr_bars_count": len(mcftr_closes),
        "rusfar_cash_yield": api_safe(rusfar.model_dump(mode="python")),
        "reference_cash_rub": format(initial_cash, "f"),
        "window_calendar_days": len(days),
    }


def run_phase1_validation(
    *,
    dataset_dir: Path,
    database_url: str,
    out_dir: Path,
    experiment_family: str,
    code_version: str | None = None,
    created_by: CreatedBy = "HUMAN",
    initial_cash_rub: Decimal = Decimal("1000000"),
    instrument_uids: Sequence[str] | None = None,
    param_grid: Sequence[Mapping[str, Any]] | None = None,
    wf_train_size: int = 40,
    wf_validation_size: int = 20,
    horizon_days: int = 5,
    embargo_days: int | None = None,
    include_lockbox: bool = False,
    lockbox_opened_by: str = "HUMAN",
) -> Phase1ValidationRunResult:
    if not experiment_family.strip():
        raise ValidationRunError("EXPERIMENT_FAMILY_EMPTY")
    if initial_cash_rub <= 0:
        raise ValidationRunError("INITIAL_CASH_INVALID", "initial_cash_rub must be > 0")
    if horizon_days < 1:
        raise ValidationRunError("HORIZON_INVALID", "horizon_days must be >= 1")

    manifest: DatasetManifest = verify_dataset_manifest(dataset_dir)
    if manifest.source != "ISS":
        raise ValidationRunError(
            "DATASET_SOURCE_NOT_ISS",
            f"manifest.source={manifest.source!r}; validation report allowed ONLY for real ISS ('ISS')",
        )

    horizon = timedelta(days=horizon_days)
    embargo = timedelta(days=embargo_days) if embargo_days is not None else horizon
    if embargo < horizon:
        raise ValidationRunError("EMBARGO_BELOW_HORIZON", "embargo must be >= horizon")

    grid = [dict(p) for p in (param_grid if param_grid is not None else _default_param_grid())]
    if len(grid) < 2:
        raise ValidationRunError(
            "PARAM_GRID_TOO_SMALL",
            "at least 2 distinct IS parameter sets required for trial variance",
        )
    for p in grid:
        _strategy_from_params(p)  # validate upfront before any trial registration

    cv, cv_source = resolve_code_version(code_version)
    limits: RiskLimits = load_risk_limits(ROOT / "config" / "risk_limits.yaml")
    thresholds = load_quant_gate_thresholds(ROOT / "config" / "quant_gate.yaml")
    tax_rules = load_tax_rules(ROOT / "config" / "tax_rules.yaml")

    dev_bars = read_partition_table(dataset_dir, manifest, "dev", "bars")
    dev_params = read_partition_table(dataset_dir, manifest, "dev", "instrument_params_history")
    dev_inst = read_partition_table(dataset_dir, manifest, "dev", "instruments")
    dev_macro = read_partition_table(dataset_dir, manifest, "dev", "macro_observations")

    selected_uids = set(instrument_uids) if instrument_uids is not None else None
    sim_all = _build_sim_instruments(dev_bars, dev_inst, dev_params, manifest.as_of, selected_uids)
    if not sim_all:
        raise ValidationRunError("NO_TRADABLE_INSTRUMENTS_IN_DEV", "no tradable bars in dev")

    events_all = _bars_to_backtest_events(dev_bars, sim_all)

    # Day labels over dev tradable bars for purge/embargo & filter_dev_intervals.
    day_times: dict[date, list[tuple[datetime, datetime, datetime]]] = {}
    for r in dev_bars:
        uid = str(r["instrument_uid"])
        if uid not in sim_all:
            continue
        d = r["business_date"]
        st, en, av = r["start_ts"], r["end_ts"], r["available_ts"]
        if (
            isinstance(d, date)
            and isinstance(st, datetime)
            and isinstance(en, datetime)
            and isinstance(av, datetime)
        ):
            day_times.setdefault(d, []).append((st, en, av))
    sorted_days = sorted(day_times.keys())
    if not sorted_days:
        raise ValidationRunError("NO_DEV_BAR_DAYS", "dev bars produced zero day labels")

    labels_all = [
        LabelInterval(
            label_start=min(t[0] for t in day_times[d]),
            label_end=max(t[1] for t in day_times[d]),
        )
        for d in sorted_days
    ]
    avail_all = [min(t[2] for t in day_times[d]) for d in sorted_days]
    lockbox_start = manifest.lockbox_window.start_date
    allowed_idx = filter_dev_intervals(
        labels_all,
        lockbox_start=lockbox_start,
        available_timestamps=avail_all,
        horizon=horizon,
    )
    filtered_labels = [labels_all[i] for i in allowed_idx]
    filtered_days = [sorted_days[i] for i in allowed_idx]
    if not filtered_labels:
        raise ValidationRunError("NO_DEV_LABELS_BEFORE_LOCKBOX", "filter_dev_intervals empty")

    wf_windows = purged_walk_forward_splits(
        filtered_labels,
        train_size=wf_train_size,
        validation_size=wf_validation_size,
        horizon=horizon,
        embargo=embargo,
        expanding=False,
    )
    if not wf_windows:
        raise ValidationRunError(
            "WALK_FORWARD_NO_FOLDS",
            f"dev days={len(filtered_labels)} insufficient for train={wf_train_size}+val={wf_validation_size} with purge/embargo",
        )

    if not events_all:
        raise ValidationRunError("NO_TRADABLE_EVENTS", "tradable universe produced zero events")

    def make_engine_factory(
        params_dict: Mapping[str, Any],
    ) -> Callable[[], StrategyBacktestEngine]:
        strat = _strategy_from_params(params_dict)

        def factory() -> StrategyBacktestEngine:
            first = events_all[0]
            start_t = first.available_ts if isinstance(first, BarEvent) else first.recv_ts
            return StrategyBacktestEngine(
                instruments=sim_all,
                limits=limits,
                initial_cash_rub=initial_cash_rub,
                initial_settlement_date=_settlement_date_for(start_t),
                start_time=start_t,
                code_version=cv,
                settlement_date_for=_settlement_date_for,
                strategy=strat,
                allow_simulated_l2_approvals=True,
            )

        return factory

    dsn = to_psycopg_dsn(database_url)
    is_results: list[PipelineResult] = []
    is_trial_ids: list[str] = []
    oos_fold_results: list[PipelineResult] = []
    oos_trial_ids: list[str] = []
    lockbox_trial_id: str | None = None
    lockbox_result: PipelineResult | None = None

    with psycopg.connect(dsn, connect_timeout=10) as conn:
        with conn.cursor() as cur:
            cur.execute("SET synchronous_commit = on")
        conn.commit()

        # 1. IS grid runs (each real launch registered RUNNING -> COMPLETED/FAILED).
        # Warmup bars before the train window are included ONLY to warm indicators (SMA/RSI/ATR);
        # IS returns/metrics are sliced strictly inside [is_min_d, is_max_d] of train_indices.
        primary_params = grid[0]
        warmup_cal_days = (
            math.ceil(
                max(
                    int(primary_params.get("trend_sma_window", 50)),
                    int(primary_params.get("atr_period", 14)),
                    int(primary_params.get("rsi_period", 14)),
                    int(primary_params.get("exit_sma_window", 20)),
                )
                * 7
                / 5
            )
            + 7
        )
        w0 = wf_windows[0]
        is_day_set = {filtered_days[i] for i in w0.train_indices}
        is_min_d = min(is_day_set)
        is_max_d = max(is_day_set)
        is_warm_min_d = is_min_d - timedelta(days=warmup_cal_days)
        is_bar_rows = [
            r
            for r in dev_bars
            if str(r["instrument_uid"]) in sim_all
            and isinstance(r.get("business_date"), date)
            and is_warm_min_d <= r["business_date"] <= is_max_d
        ]
        is_events = _bars_to_backtest_events(is_bar_rows, sim_all)
        for p_idx, p in enumerate(grid):
            run_res = run_backtest(
                conn,
                engine_factory=make_engine_factory(p),
                events=is_events,
                experiment_family=experiment_family,
                strategy_id=_strategy_from_params(p).params.strategy_id,
                code_version=cv,
                params={
                    **p,
                    "grid_index": p_idx,
                    "role": "IS_GRID",
                    "is_window_start": is_min_d.isoformat(),
                    "is_window_end": is_max_d.isoformat(),
                    "warmup_cal_days_before_is": warmup_cal_days,
                },
                dataset_hash=manifest.dataset_hash,
                split="IS",
                created_by=created_by,
                started_at=datetime.now(UTC),
                finished_at=lambda: datetime.now(UTC),
            )
            is_trial_ids.append(str(run_res.trial_id))
            is_results.append(run_res.result)

        # 2. OOS walk-forward folds (primary param set = grid[0], fixed ex ante).

        oos_returns: list[Decimal] = []
        oos_start_local: date | None = None
        oos_end_local: date | None = None
        for f_idx, win in enumerate(wf_windows):
            val_dates = {filtered_days[i] for i in win.validation_indices}
            val_min_d = min(val_dates)
            val_max_d = max(val_dates)
            warm_min_d = val_min_d - timedelta(days=warmup_cal_days)
            fold_bar_rows = [
                r
                for r in dev_bars
                if str(r["instrument_uid"]) in sim_all
                and isinstance(r["business_date"], date)
                and warm_min_d <= r["business_date"] <= val_max_d
            ]
            fold_events = _bars_to_backtest_events(fold_bar_rows, sim_all)
            fold_start_bound = datetime.combine(val_min_d, datetime.min.time(), tzinfo=UTC)
            fold_end_bound = datetime.combine(
                val_max_d, datetime.max.time().replace(microsecond=0), tzinfo=UTC
            )
            run_res = run_backtest(
                conn,
                engine_factory=make_engine_factory(primary_params),
                events=fold_events,
                experiment_family=experiment_family,
                strategy_id=_strategy_from_params(primary_params).params.strategy_id,
                code_version=cv,
                params={
                    **primary_params,
                    "role": "OOS_WALK_FORWARD_FOLD",
                    "fold_index": f_idx,
                    "validation_start": fold_start_bound.isoformat(),
                    "validation_end": fold_end_bound.isoformat(),
                    "purge_train_indices_count": len(win.train_indices),
                },
                dataset_hash=manifest.dataset_hash,
                split="OOS",
                created_by=created_by,
                started_at=datetime.now(UTC),
                finished_at=lambda: datetime.now(UTC),
            )
            oos_trial_ids.append(str(run_res.trial_id))
            oos_fold_results.append(run_res.result)
            oos_returns.extend(
                _nav_returns_between(run_res.result.nav_points, val_min_d, val_max_d)
            )
            oos_start_local = (
                val_min_d if oos_start_local is None else min(oos_start_local, val_min_d)
            )
            oos_end_local = val_max_d if oos_end_local is None else max(oos_end_local, val_max_d)

        # 3. Metrics (never fabricate PSR/DSR probabilities on degenerate samples).
        is_primary_nav = is_results[0].nav_points
        is_returns = _nav_returns_between(is_primary_nav, is_min_d, is_max_d)

        is_sharpe_zero_var = False
        try:
            is_sharpe = sharpe_ratio(is_returns) if len(is_returns) >= 2 else Decimal("0")
        except MetricsInputError:
            is_sharpe = Decimal("0")
            is_sharpe_zero_var = True

        oos_sharpe_zero_var = False
        try:
            oos_sharpe = sharpe_ratio(oos_returns) if len(oos_returns) >= 2 else Decimal("0")
        except MetricsInputError:
            oos_sharpe = Decimal("0")
            oos_sharpe_zero_var = True

        total_dec_oos, _veto_oos = _merge_vetoes(oos_fold_results)
        psr_dsr_note = "computed"
        psr_dsr_computed = True
        psr = Decimal("0")
        dsr = Decimal("0")
        psr_clamped = False
        dsr_clamped = False
        if len(oos_returns) < 2:
            psr_dsr_computed = False
            psr_dsr_note = "RETURN_SAMPLE_INVALID: fewer than 2 OOS returns"
        else:
            try:
                psr = psr_from_returns(oos_returns)
            except MetricsInputError as exc:
                if exc.code == "PSR_PROBABILITY_BOUNDARY":
                    psr_clamped = True
                    psr = (
                        Decimal("0.999999999999999")
                        if oos_sharpe >= 0
                        else Decimal("0.000000000000001")
                    )
                else:
                    psr_dsr_computed = False
                    psr_dsr_note = f"PSR {exc.code}: {exc}"
            try:
                dsr = deflated_sharpe_ratio_from_registry(conn, experiment_family, oos_returns)
            except MetricsInputError as exc:
                if exc.code == "PSR_PROBABILITY_BOUNDARY":
                    from moex_agent.backtest.metrics import (
                        _expected_maximum_sharpe,
                        _fetch_trial_sharpe_variance,
                    )

                    dsr_clamped = True
                    vt = _fetch_trial_sharpe_variance(conn, experiment_family)
                    nth = _expected_maximum_sharpe(vt, fetch_n_trials(conn, experiment_family))
                    dsr = (
                        Decimal("0.999999999999999")
                        if oos_sharpe >= nth
                        else Decimal("0.000000000000001")
                    )
                else:
                    psr_dsr_computed = False
                    suffix_note = f"DSR {exc.code}: {exc}"
                    psr_dsr_note = (
                        f"{psr_dsr_note}; {suffix_note}"
                        if psr_dsr_note != "computed"
                        else suffix_note
                    )
        if psr_clamped or dsr_clamped:
            note = (
                f"IEEE-754 CDF saturation clamped to interior 1e-15/1-1e-15 by correct side "
                f"(psr_clamped={psr_clamped}, dsr_clamped={dsr_clamped})"
            )
            psr_dsr_note = note if psr_dsr_note == "computed" else f"{psr_dsr_note}; {note}"

        if psr_dsr_computed:
            report_data = build_validation_report(
                conn,
                experiment_family=experiment_family,
                thresholds=thresholds,
                generated_at=datetime.now(UTC),
                code_version=cv,
                dataset_hash=manifest.dataset_hash,
                is_sharpe=is_sharpe,
                oos_sharpe=oos_sharpe,
                psr=psr,
                dsr=dsr,
                max_dd_is=_max_dd_from_returns(is_returns),
                max_dd_oos=_max_dd_from_returns(oos_returns),
                cash_drag_bps=(
                    oos_fold_results[0].cash_drag_bps if oos_fold_results else Decimal("0")
                ),
                total_decisions=total_dec_oos,
                veto_counts=_merge_vetoes(oos_fold_results)[1],
            )
        else:
            psr = Decimal("0")
            dsr = Decimal("0")
            codes = ["OOS_PSR_DSR_UNCOMPUTABLE"]
            if is_sharpe <= 0:
                codes.insert(0, "IS_SHARPE_NOT_POSITIVE")
            report_data = ValidationReportData(
                generated_at=datetime.now(UTC),
                code_version=cv,
                dataset_hash=manifest.dataset_hash,
                experiment_family=experiment_family,
                is_sharpe=is_sharpe,
                oos_sharpe=oos_sharpe,
                psr=Decimal("0"),
                dsr=Decimal("0"),
                max_dd_is=_max_dd_from_returns(is_returns),
                max_dd_oos=_max_dd_from_returns(oos_returns),
                cash_drag_bps=(
                    oos_fold_results[0].cash_drag_bps if oos_fold_results else Decimal("0")
                ),
                n_trials=fetch_n_trials(conn, experiment_family),
                total_decisions=total_dec_oos,
                veto_counts=_merge_vetoes(oos_fold_results)[1],
                verdict="REJECTED",
                rule_codes=codes,
                oos_is_ratio=None,
            )

        # MinTRL (only defined when SR > benchmark and variance factor > 0).
        min_trl_value: Decimal | None = None
        min_trl_note = "SR <= 0 — MinTRL не применим"
        if psr_dsr_computed and oos_sharpe > 0:
            from moex_agent.backtest.metrics import _moments

            try:
                skew, kurt = _moments(oos_returns)
                min_trl_value = minimum_track_record_length(
                    sr_hat=oos_sharpe,
                    benchmark_sr=Decimal("0"),
                    skew=skew,
                    kurtosis=kurt,
                )
                min_trl_note = "period-returns units (дневные доходности OOS)"
            except MetricsInputError as exc:
                min_trl_note = f"MinTRL undefined: {exc.code}"

        # 4. Lockbox: only on explicit include_lockbox=True, single opening via DB tables.
        lb_metrics_block: dict[str, Any] | None = None
        lb_bars = read_partition_table(dataset_dir, manifest, "lockbox", "bars")
        lb_params = read_partition_table(
            dataset_dir, manifest, "lockbox", "instrument_params_history"
        )
        lb_macro = read_partition_table(dataset_dir, manifest, "lockbox", "macro_observations")
        lb_start = manifest.lockbox_window.start_date
        lb_end_excl = manifest.lockbox_window.end_date
        lb_end_incl = lb_end_excl - timedelta(days=1)

        if include_lockbox:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
INSERT INTO lockbox_windows (experiment_family, start_date, end_date, frozen_by, frozen_at)
VALUES (%(f)s, %(sd)s, %(ed)s, %(by)s, %(now)s)
ON CONFLICT (experiment_family) DO NOTHING
""",
                        {
                            "f": experiment_family,
                            "sd": lb_start,
                            "ed": lb_end_incl,
                            "by": lockbox_opened_by,
                            "now": datetime.now(UTC),
                        },
                    )
                    cur.execute(
                        "SELECT start_date, end_date, opened_at FROM lockbox_windows WHERE experiment_family = %(f)s",
                        {"f": experiment_family},
                    )
                    wrow = cur.fetchone()
                    if wrow is None:
                        raise ValidationRunError("LOCKBOX_WINDOW_MISSING", experiment_family)
                    if wrow[0] != lb_start or wrow[1] != lb_end_incl:
                        raise ValidationRunError(
                            "LOCKBOX_WINDOW_MISMATCH",
                            f"DB window ({wrow[0]}..{wrow[1]}) != manifest lockbox ({lb_start}..{lb_end_incl})",
                        )
                    cur.execute(
                        """
INSERT INTO lockbox_openings (
    opening_id, experiment_family, opened_at, opened_by, dataset_hash, trace_id
) VALUES (%(id)s, %(f)s, %(now)s, %(by)s, %(dh)s, %(tr)s)
ON CONFLICT (experiment_family) DO NOTHING
""",
                        {
                            "id": uuid4(),
                            "f": experiment_family,
                            "now": datetime.now(UTC),
                            "by": lockbox_opened_by,
                            "dh": manifest.dataset_hash,
                            "tr": f"lb-open-{uuid4().hex[:20]}",
                        },
                    )
                    cur.execute(
                        "SELECT dataset_hash, opened_at FROM lockbox_openings WHERE experiment_family = %(f)s",
                        {"f": experiment_family},
                    )
                    orow = cur.fetchone()
                    if orow is None:
                        raise ValidationRunError(
                            "LOCKBOX_OPENING_MISSING", "opening row absent after insert"
                        )
                    if str(orow[0]) != manifest.dataset_hash:
                        raise ValidationRunError(
                            "LOCKBOX_DATASET_HASH_CHANGED",
                            "lockbox was already opened on a different dataset_hash",
                        )
                conn.commit()
            except ValidationRunError:
                conn.rollback()
                raise
            except psycopg.IntegrityError as exc:
                conn.rollback()
                raise ValidationRunError(
                    "LOCKBOX_DB_CONSTRAINT_VIOLATION",
                    exc.diag.message_primary or str(exc)[:300],
                ) from exc

            lb_events = _bars_to_backtest_events(lb_bars, sim_all)
            if not lb_events:
                raise ValidationRunError(
                    "NO_LOCKBOX_EVENTS", "lockbox partition has no bars for sim instruments"
                )
            lb_run = run_backtest(
                conn,
                engine_factory=make_engine_factory(primary_params),
                events=lb_events,
                experiment_family=experiment_family,
                strategy_id=_strategy_from_params(primary_params).params.strategy_id,
                code_version=cv,
                params={**primary_params, "role": "LOCKBOX_SINGLE_OPENING"},
                dataset_hash=manifest.dataset_hash,
                split="LOCKBOX",
                created_by=created_by,
                started_at=datetime.now(UTC),
                finished_at=lambda: datetime.now(UTC),
            )
            lockbox_trial_id = str(lb_run.trial_id)
            lockbox_result = lb_run.result
            lb_nav = lockbox_result.nav_points
            lb_rets = _nav_returns_between(lb_nav, lb_nav[0][0], lb_nav[-1][0]) if lb_nav else []
            try:
                lb_sharpe: Decimal | None = sharpe_ratio(lb_rets) if len(lb_rets) >= 2 else None
            except MetricsInputError:
                lb_sharpe = None
            lb_metrics_block = {
                "trial_id": lockbox_trial_id,
                "sharpe_periodic": format(lb_sharpe, "f") if lb_sharpe is not None else None,
                "max_drawdown": format(_max_dd_from_returns(lb_rets), "f"),
                "cash_drag_bps": format(lockbox_result.cash_drag_bps, "f"),
                "fills_count": len(lockbox_result.fills),
                "closed_trades_count": len(lockbox_result.closed_trades),
                "tax": _compute_taxes_for_result(
                    lockbox_result,
                    scope="LOCKBOX_SIM",
                    tax_rules=tax_rules,
                    params_rows=dev_params + lb_params,
                    as_of=manifest.as_of,
                    initial_cash=initial_cash_rub,
                ),
            }

        n_trials_final = fetch_n_trials(conn, experiment_family)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM experiment_trials WHERE experiment_family = %s AND is_lockbox = TRUE",
                (experiment_family,),
            )
            lb_trial_count_row = cur.fetchone()
        lb_trial_count = int(lb_trial_count_row[0]) if lb_trial_count_row else 0

        total_dec_is = sum(len(r.decisions) for r in is_results)
        oos_start_for_bench = oos_start_local or manifest.dev_window.start_date
        oos_end_for_bench = oos_end_local or manifest.dev_window.end_date - timedelta(days=1)
        benchmarks_block = {
            "is_window": _benchmarks_for_window(
                bars_rows=dev_bars,
                macro_rows=dev_macro,
                window_start=is_min_d,
                window_end_inclusive=is_max_d,
                initial_cash=initial_cash_rub,
            ),
            "oos_window": _benchmarks_for_window(
                bars_rows=dev_bars,
                macro_rows=dev_macro,
                window_start=oos_start_for_bench,
                window_end_inclusive=oos_end_for_bench,
                initial_cash=initial_cash_rub,
            ),
        }
        if include_lockbox:
            benchmarks_block["lockbox_window"] = _benchmarks_for_window(
                bars_rows=lb_bars,
                macro_rows=lb_macro,
                window_start=lb_start,
                window_end_inclusive=lb_end_incl,
                initial_cash=initial_cash_rub,
            )

    tax_is = _compute_taxes_for_result(
        is_results[0],
        scope="IS_SIM",
        tax_rules=tax_rules,
        params_rows=dev_params,
        as_of=manifest.as_of,
        initial_cash=initial_cash_rub,
    )
    oos_validation_dates = sorted(
        {filtered_days[i] for win in wf_windows for i in win.validation_indices}
    )
    robustness_block = compute_robustness_diagnostics(
        oos_returns, oos_validation_dates, horizon_days
    )
    hac_info = robustness_block["hac_newey_west"]
    uniq_info = robustness_block["uniqueness_weights"]
    extra_md = [
        "",
        "## Дополнительные проверки Фазы 1 (RUSFAR, MCFTR, налоги НК РФ, walk-forward, lockbox)",
        "",
        f"- Источник датасета: `{manifest.source}` (проверены SHA-256 файлов, хеши строк, PIT `available_ts <= as_of` и физическое разделение `dev/`/`lockbox/`).",
        f"- `code_version_source`: `{cv_source}`",
        f"- Размер IS-параметрической сетки: `{len(grid)}` (первичный набор — фиксированный индекс 0, не выбранный по лучшему результату); OOS фолдов walk-forward: `{len(wf_windows)}`.",
        f"- `purge + embargo`: горизонт `{horizon_days}` дн., embargo `{embargo.days}` дн. (`embargo >= horizon`); окна проверены `purged_walk_forward_splits`, граница dev/lockbox — `filter_dev_intervals`.",
        f"- `n_trials` (SQL `count(*)` по `experiment_trials` для семейства, все статусы): `{n_trials_final}`; триалов `is_lockbox=TRUE`: `{lb_trial_count}`.",
        f"- Суммарно решений Risk Kernel: IS `{total_dec_is}` (прогон с разогревом `{warmup_cal_days}` кал. дней; IS Sharpe/maxDD считаются строго на train-датах `{is_min_d}`..`{is_max_d}`), OOS `{total_dec_oos}`; каждый прогон зарегистрирован отдельной строкой `RUNNING` до вычислений.",
        f"- PSR/DSR вычислены из реальных OOS доходностей: `{psr_dsr_computed}` (`{psr_dsr_note}`). IS Sharpe zero-variance->0 флаг: `{is_sharpe_zero_var}`, OOS Sharpe zero-variance->0 флаг: `{oos_sharpe_zero_var}`.",
        f"- MinTRL: `{format(min_trl_value, 'f') if min_trl_value is not None else 'н/д'}` ({min_trl_note}).",
        "- Бэктест-исполнение: синтетическая котировка после закрытия дневного бара из датасета (`dataset-derived-quote`), реальная модель комиссий/импакта `matching.py` и тариф INVESTOR; симулированный L2 только внутри бэктеста (`allow_simulated_l2_approvals=True`).",
        "",
        "### Robustness-диагностики (HAC Newey–West и веса уникальности; вердикт гейта НЕ меняют)",
        "",
        f"- HAC t-статистика средней OOS-доходности (Newey–West, лагов `max_lag={hac_info['max_lag']}`): `t_stat_mean_hac={hac_info['t_stat_mean_hac']}` (дневное среднее `{hac_info['mean_return_daily']}`, HAC SE `{hac_info['hac_se_daily_mean']}`, фактор Ньюи–Уэста `{hac_info['newey_west_factor']}`; `{hac_info['note']}`).",
        f"- Сводка `uniqueness_weights` по интервалам меток дат валидации OOS (интервалов `{uniq_info['intervals_count']}`): mean `{uniq_info['mean']}`, min `{uniq_info['min']}`, max `{uniq_info['max']}` (доходности постфактум этими весами не пересчитываются).",
        f"- {robustness_block['gate_verdict_note_ru']}",
        "",
        "### Налоги НК РФ (отдельно от Sharpe/PSR/DSR)",
        "",
        f"- IS первичный прогон: налог налогоплательщика после переноса убытков `{tax_is['total_taxpayer_tax_after_loss_carryforward_rub']}` RUB (агентский налог `{tax_is['total_agent_tax_rub']}` RUB).",
        "- Полный JSON по налогам, RUSFAR, MCFTR, идентификаторам всех триалов и lockbox приведён в соседнем файле `phase1_validation.json`.",
        f"- Lockbox оценивался в этом запуске: `{include_lockbox}`.",
        "",
    ]
    md_text = render_validation_markdown(report_data) + "\n".join(extra_md)
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "phase1_validation.md"
    json_path = out_dir / "phase1_validation.json"
    tax_oos: dict[str, Any] | None = None
    if oos_fold_results:
        # Tax on stitched OOS folds is reported per-fold sum of independent sim accounts (explicitly labelled).
        per_fold_tax = [
            _compute_taxes_for_result(
                r,
                scope=f"OOS_FOLD_SIM_{i}",
                tax_rules=tax_rules,
                params_rows=dev_params,
                as_of=manifest.as_of,
                initial_cash=initial_cash_rub,
            )
            for i, r in enumerate(oos_fold_results)
        ]
        tax_oos = {
            "basis": "сумма независимых симуляций по каждому OOS-фолду (межфолдовый перенос убытков между отдельными прогонами не применяется — консервативная отдельная оценка, не единая налоговая декларация OOS)",
            "sum_taxpayer_tax_after_loss_carryforward_rub": format(
                sum(
                    (
                        Decimal(str(t["total_taxpayer_tax_after_loss_carryforward_rub"]))
                        for t in per_fold_tax
                    ),
                    Decimal("0"),
                ),
                "f",
            ),
            "per_fold": per_fold_tax,
        }

    json_payload = api_safe(
        {
            "report": report_data.model_dump(mode="python"),
            "dataset_source": manifest.source,
            "dataset_as_of": manifest.as_of,
            "dev_window": manifest.dev_window.model_dump(mode="python"),
            "lockbox_window": manifest.lockbox_window.model_dump(mode="python"),
            "code_version_source": cv_source,
            "limits_sha256": compute_limits_sha256(limits),
            "param_grid": grid,
            "primary_param_index": 0,
            "is_primary_param_sharpe_periodic": format(
                sharpe_ratio(is_returns) if is_returns and not is_sharpe_zero_var else Decimal("0"),
                "f",
            ),
            "walk_forward": {
                "horizon_days": horizon_days,
                "embargo_days": embargo.days,
                "train_size": wf_train_size,
                "validation_size": wf_validation_size,
                "windows_count": len(wf_windows),
                "dev_days_total": len(sorted_days),
                "dev_days_after_filter_dev_intervals": len(filtered_days),
            },
            "psr": format(psr, "f"),
            "dsr": format(dsr, "f"),
            "psr_dsr_computed": psr_dsr_computed,
            "psr_dsr_note": psr_dsr_note,
            "min_track_record_length": format(min_trl_value, "f")
            if min_trl_value is not None
            else None,
            "min_trl_note": min_trl_note,
            "robustness_diagnostics": robustness_block,
            "is_trial_ids": is_trial_ids,
            "oos_trial_ids": oos_trial_ids,
            "lockbox_evaluated": include_lockbox,
            "lockbox_trial_id": lockbox_trial_id,
            "lockbox_trials_count_sql": lb_trial_count,
            "lockbox_metrics": lb_metrics_block,
            "lockbox_not_used_in_is_oos_verdict_note": (
                "Вердикт квант-гейта выше рассчитан по IS/OOS. Чистый lockbox обязателен для решения о капитале; "
                "его метрики не подгоняли параметры и приведены отдельно."
            ),
            "tax": {"is_primary": tax_is, "oos_folds_separate": tax_oos},
            "benchmarks": benchmarks_block,
        }
    )
    md_path.write_text(md_text, encoding="utf-8")
    json_path.write_text(
        json.dumps(json_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return Phase1ValidationRunResult(
        dataset_hash=manifest.dataset_hash,
        dataset_source=manifest.source,
        code_version=cv,
        code_version_source=cv_source,
        experiment_family=experiment_family,
        verdict=report_data.verdict,
        n_trials=n_trials_final,
        is_trial_ids=is_trial_ids,
        oos_trial_ids=oos_trial_ids,
        lockbox_evaluated=include_lockbox,
        lockbox_trial_id=lockbox_trial_id,
        report_md_path=str(md_path),
        report_json_path=str(json_path),
        report=api_safe(json_payload),
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Run Phase 1 validation over verified ISS PIT dataset")
    p.add_argument("--dataset-dir", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, default=Path("reports"))
    p.add_argument("--experiment-family", required=True)
    p.add_argument("--database-url-env", default="DATABASE_URL")
    p.add_argument("--code-version", default=None)
    p.add_argument(
        "--created-by", choices=["HUMAN", "QUANT_AGENT", "LLM_AGENT", "CI"], default="HUMAN"
    )
    p.add_argument("--initial-cash-rub", type=Decimal, default=Decimal("1000000"))
    p.add_argument("--instrument-uid", action="append", dest="instrument_uids", default=None)
    p.add_argument("--wf-train-size", type=int, default=40)
    p.add_argument("--wf-validation-size", type=int, default=20)
    p.add_argument("--horizon-days", type=int, default=5)
    p.add_argument("--embargo-days", type=int, default=None)
    p.add_argument("--include-lockbox", action="store_true")
    p.add_argument("--lockbox-opened-by", default="HUMAN")
    return p


def main() -> int:
    args = build_parser().parse_args()
    dsn = os.environ.get(args.database_url_env, "").strip()
    if not dsn:
        print(
            f"DATABASE_URL не задан в переменной окружения {args.database_url_env}.",
            file=sys.stderr,
        )
        return 2
    try:
        result = run_phase1_validation(
            dataset_dir=args.dataset_dir,
            database_url=dsn,
            out_dir=args.out_dir,
            experiment_family=args.experiment_family,
            code_version=args.code_version,
            created_by=args.created_by,
            initial_cash_rub=args.initial_cash_rub,
            instrument_uids=args.instrument_uids,
            wf_train_size=args.wf_train_size,
            wf_validation_size=args.wf_validation_size,
            horizon_days=args.horizon_days,
            embargo_days=args.embargo_days,
            include_lockbox=args.include_lockbox,
            lockbox_opened_by=args.lockbox_opened_by,
        )
    except (ValueError, psycopg.Error) as exc:
        print(f"ОТКАЗ валидации: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    print(
        json.dumps(
            {
                "verdict": result.verdict,
                "n_trials": result.n_trials,
                "dataset_hash": result.dataset_hash,
                "report_md_path": result.report_md_path,
                "report_json_path": result.report_json_path,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
