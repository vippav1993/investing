"""Pure TCA computation: observed execution costs vs PIT square-root impact + tariff model.

Import-linter isolation: ``analytics`` never imports ``execution`` — the exact documented formulas
(tariff commission = max(min_commission, notional * rate) + notional * exchange_fee, and square-root
impact = impact_y * sigma_day_bps * sqrt(qty_shares / adv_shares)) are implemented here with parameters
from ``PaperAcceptanceConfig``.

Fail-closed: if ANY fill in the evaluated window cannot be modeled (missing lot_size, missing PIT arrival
price, fewer prior PIT bars than sigma window, zero ADV, or missing ``signal_ref_price`` is not needed
because arrival proxy is used), ``tca_complete=False``, aggregate cost bps values are ``None``, and
``tca_within_threshold=None`` — partial averages are never returned as complete TCA.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from moex_agent.analytics.paper_config import PaperAcceptanceConfig

CENT = Decimal("0.01")
BPS_SCALE = Decimal("10000")
ZERO = Decimal("0")


class TcaPriorBar(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    end_ts: datetime
    available_ts: datetime
    close: Decimal = Field(gt=0)
    volume_shares: Decimal = Field(ge=0)


class TcaFillInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fill_id: UUID
    side: str
    price: Decimal = Field(gt=0)
    qty_lots: int = Field(gt=0)
    lot_size: int | None = Field(default=None, gt=0)
    commission_rub: Decimal = Field(ge=0)
    trade_ts: datetime
    arrival_price: Decimal | None = Field(default=None, gt=0)
    prior_bars: list[TcaPriorBar] = Field(default_factory=list)


class TcaFillDetail(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fill_id: UUID
    complete: bool
    reason_code: str | None = None
    arrival_price: Decimal | None = None
    observed_slippage_bps: Decimal | None = None
    observed_commission_bps: Decimal | None = None
    observed_total_cost_bps: Decimal | None = None
    modeled_commission_bps: Decimal | None = None
    modeled_impact_bps: Decimal | None = None
    modeled_total_cost_bps: Decimal | None = None
    deviation_bps: Decimal | None = None
    abs_deviation_bps: Decimal | None = None


class TcaSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fills_total_in_window: int = Field(ge=0)
    fills_evaluated: int = Field(ge=0)
    tca_complete: bool
    tca_threshold_configured: bool
    tca_max_mean_abs_deviation_bps: Decimal | None
    mean_observed_cost_bps: Decimal | None
    mean_modeled_cost_bps: Decimal | None
    mean_signed_deviation_bps: Decimal | None
    mean_abs_deviation_bps: Decimal | None
    tca_within_threshold: bool | None
    basis: str = "OBSERVED_VS_PIT_IMPACT_TARIFF_MODEL_MEAN_ABS_DEVIATION_BPS"
    note: str
    items: list[TcaFillDetail] = Field(default_factory=list)


def _sample_std_bps(returns: Sequence[Decimal]) -> Decimal | None:
    n = len(returns)
    if n < 2:
        return None
    mean = sum(returns, ZERO) / Decimal(n)
    var = sum(((r - mean) ** 2 for r in returns), ZERO) / Decimal(n - 1)
    if var < 0:
        return ZERO
    return var.sqrt() * BPS_SCALE


def compute_tca(
    fills: Sequence[TcaFillInput],
    *,
    config: PaperAcceptanceConfig | None,
    max_items_returned: int = 100,
) -> TcaSummary:
    if config is None:
        return TcaSummary(
            fills_total_in_window=len(fills),
            fills_evaluated=0,
            tca_complete=False,
            tca_threshold_configured=False,
            tca_max_mean_abs_deviation_bps=None,
            mean_observed_cost_bps=None,
            mean_modeled_cost_bps=None,
            mean_signed_deviation_bps=None,
            mean_abs_deviation_bps=None,
            tca_within_threshold=None,
            note="Порог TCA не сконфигурирован (нет config/paper_acceptance.yaml); критерий TCA не выполнен.",
        )

    threshold = config.tca_max_mean_abs_deviation_bps
    if not fills:
        return TcaSummary(
            fills_total_in_window=0,
            fills_evaluated=0,
            tca_complete=False,
            tca_threshold_configured=True,
            tca_max_mean_abs_deviation_bps=threshold,
            mean_observed_cost_bps=None,
            mean_modeled_cost_bps=None,
            mean_signed_deviation_bps=None,
            mean_abs_deviation_bps=None,
            tca_within_threshold=None,
            note="В окне оценки нет fills для расчёта TCA — критерий TCA не подтверждён (не считается 0%).",
        )

    details: list[TcaFillDetail] = []
    with localcontext() as ctx:
        ctx.prec = 40
        for f in fills:
            if f.lot_size is None:
                details.append(
                    TcaFillDetail(fill_id=f.fill_id, complete=False, reason_code="LOT_SIZE_MISSING")
                )
                continue
            if f.arrival_price is None or f.arrival_price <= 0:
                details.append(
                    TcaFillDetail(
                        fill_id=f.fill_id, complete=False, reason_code="ARRIVAL_PRICE_MISSING"
                    )
                )
                continue
            prior = [
                b for b in f.prior_bars if b.end_ts <= f.trade_ts and b.available_ts <= f.trade_ts
            ]
            prior.sort(key=lambda b: b.end_ts)
            need = max(config.model_adv_window_bars, config.model_sigma_window_bars)
            if len(prior) < need:
                details.append(
                    TcaFillDetail(
                        fill_id=f.fill_id,
                        complete=False,
                        reason_code="INSUFFICIENT_PIT_BARS_FOR_MODEL",
                        arrival_price=f.arrival_price,
                    )
                )
                continue

            adv_window = prior[-config.model_adv_window_bars :]
            sigma_window = prior[-config.model_sigma_window_bars :]
            adv_shares = sum((b.volume_shares for b in adv_window), ZERO) / Decimal(len(adv_window))
            if adv_shares <= 0:
                details.append(
                    TcaFillDetail(
                        fill_id=f.fill_id,
                        complete=False,
                        reason_code="ADV_ZERO_OR_UNKNOWN",
                        arrival_price=f.arrival_price,
                    )
                )
                continue

            closes = [b.close for b in sigma_window]
            returns = [
                (closes[i] / closes[i - 1]) - Decimal("1")
                for i in range(1, len(closes))
                if closes[i - 1] > 0
            ]
            sigma_day_bps = _sample_std_bps(returns)
            if sigma_day_bps is None:
                details.append(
                    TcaFillDetail(
                        fill_id=f.fill_id,
                        complete=False,
                        reason_code="SIGMA_SAMPLE_INSUFFICIENT",
                        arrival_price=f.arrival_price,
                    )
                )
                continue

            qty_shares = f.qty_lots * f.lot_size
            notional = Decimal(qty_shares) * f.price
            if notional <= 0 or f.side not in ("BUY", "SELL"):
                details.append(
                    TcaFillDetail(
                        fill_id=f.fill_id,
                        complete=False,
                        reason_code="SIDE_OR_NOTIONAL_INVALID",
                        arrival_price=f.arrival_price,
                    )
                )
                continue

            sign = Decimal("1") if f.side == "BUY" else Decimal("-1")
            obs_slip_bps = sign * (f.price - f.arrival_price) / f.arrival_price * BPS_SCALE
            obs_comm_bps = f.commission_rub / notional * BPS_SCALE
            obs_total_bps = obs_slip_bps + obs_comm_bps

            model_broker_comm = max(
                config.model_tariff_min_commission_rub,
                notional * config.model_tariff_commission_rate,
            )
            model_comm_total = model_broker_comm + notional * config.model_tariff_exchange_fee_rate
            mod_comm_bps = model_comm_total / notional * BPS_SCALE
            participation = Decimal(qty_shares) / adv_shares
            mod_impact_bps = config.model_impact_y * sigma_day_bps * participation.sqrt()
            mod_total_bps = mod_comm_bps + mod_impact_bps

            dev = obs_total_bps - mod_total_bps
            details.append(
                TcaFillDetail(
                    fill_id=f.fill_id,
                    complete=True,
                    arrival_price=f.arrival_price,
                    observed_slippage_bps=obs_slip_bps.quantize(CENT),
                    observed_commission_bps=obs_comm_bps.quantize(CENT),
                    observed_total_cost_bps=obs_total_bps.quantize(CENT),
                    modeled_commission_bps=mod_comm_bps.quantize(CENT),
                    modeled_impact_bps=mod_impact_bps.quantize(CENT),
                    modeled_total_cost_bps=mod_total_bps.quantize(CENT),
                    deviation_bps=dev.quantize(CENT),
                    abs_deviation_bps=abs(dev).quantize(CENT),
                )
            )

        complete_items = [d for d in details if d.complete]
        # Only average unrounded recomputed precision? Recompute aggregates from rounded items' exact values
        # so displayed item values average consistently to displayed summary (deterministic & explainable).
        tca_complete = (
            len(complete_items) == len(details)
            and len(details) >= config.tca_min_fills_for_evaluation
        )
        if tca_complete:
            n = Decimal(len(complete_items))
            m_obs = (
                sum(
                    (
                        d.observed_total_cost_bps
                        for d in complete_items
                        if d.observed_total_cost_bps is not None
                    ),
                    ZERO,
                )
                / n
            )
            m_mod = (
                sum(
                    (
                        d.modeled_total_cost_bps
                        for d in complete_items
                        if d.modeled_total_cost_bps is not None
                    ),
                    ZERO,
                )
                / n
            )
            m_dev = (
                sum((d.deviation_bps for d in complete_items if d.deviation_bps is not None), ZERO)
                / n
            )
            m_abs = (
                sum(
                    (
                        d.abs_deviation_bps
                        for d in complete_items
                        if d.abs_deviation_bps is not None
                    ),
                    ZERO,
                )
                / n
            )
            within = m_abs <= threshold
            note = (
                f"Порог TCA {threshold} б.п. из config/paper_acceptance.yaml задан заранее; среднее абсолютное "
                f"отклонение по всем {len(details)} fills = {m_abs.quantize(CENT)} б.п."
            )
            return TcaSummary(
                fills_total_in_window=len(details),
                fills_evaluated=len(complete_items),
                tca_complete=True,
                tca_threshold_configured=True,
                tca_max_mean_abs_deviation_bps=threshold,
                mean_observed_cost_bps=m_obs.quantize(CENT, rounding=ROUND_HALF_UP),
                mean_modeled_cost_bps=m_mod.quantize(CENT, rounding=ROUND_HALF_UP),
                mean_signed_deviation_bps=m_dev.quantize(CENT, rounding=ROUND_HALF_UP),
                mean_abs_deviation_bps=m_abs.quantize(CENT, rounding=ROUND_HALF_UP),
                tca_within_threshold=within,
                note=note,
                items=details[-max_items_returned:] if max_items_returned > 0 else [],
            )

        incomplete_reasons = sorted(
            {d.reason_code for d in details if not d.complete and d.reason_code is not None}
        )
        return TcaSummary(
            fills_total_in_window=len(details),
            fills_evaluated=len(complete_items),
            tca_complete=False,
            tca_threshold_configured=True,
            tca_max_mean_abs_deviation_bps=threshold,
            mean_observed_cost_bps=None,
            mean_modeled_cost_bps=None,
            mean_signed_deviation_bps=None,
            mean_abs_deviation_bps=None,
            tca_within_threshold=None,
            note=(
                "TCA по модели пока неполон (не все fills окна имеют PIT историю/лотность/марку прибытия); "
                "частичные средние скрыты, критерий TCA не считается выполненным. Причины: "
                + ", ".join(incomplete_reasons[:5])
            ),
            items=details[-max_items_returned:] if max_items_returned > 0 else [],
        )
