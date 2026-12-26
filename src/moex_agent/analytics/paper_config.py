"""Versioned YAML config for paper acceptance TCA threshold and unitized NAV metrics (extra=forbid)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class PaperAcceptanceConfigError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class PaperAcceptanceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(ge=1)
    verified_at: date
    notes: str = Field(min_length=1)

    tca_threshold_configured: bool = True
    tca_max_mean_abs_deviation_bps: Decimal = Field(gt=0)
    tca_min_fills_for_evaluation: int = Field(ge=1)
    tca_threshold_law_ref: str = Field(min_length=1)

    model_tariff_name: Literal["INVESTOR", "TRADER", "PREMIUM", "CUSTOM"]
    model_tariff_commission_rate: Decimal = Field(ge=0, le=1)
    model_tariff_min_commission_rub: Decimal = Field(ge=0)
    model_tariff_exchange_fee_rate: Decimal = Field(ge=0, le=1)
    model_tariff_verified_at: date
    model_tariff_source_url: str = Field(pattern=r"^https://")

    model_impact_y: Decimal = Field(gt=0)
    model_liquidity_haircut: Decimal = Field(gt=0, le=1)
    model_adv_window_bars: int = Field(ge=2)
    model_sigma_window_bars: int = Field(ge=2)

    min_nav_series_span_days_for_maxdd: int = Field(ge=1)
    sharpe_min_daily_returns: int = Field(ge=2)
    risk_free_rate_annual: Decimal = Field(ge=0, lt=1)
    max_series_points_returned: int = Field(ge=2, le=1000)

    @model_validator(mode="after")
    def check_tca_threshold_rule(self) -> Self:
        if not self.tca_threshold_configured:
            raise ValueError("use absence of paper_acceptance.yaml to disable TCA threshold")
        if self.model_tariff_name != "INVESTOR" and self.model_tariff_source_url == "":
            raise ValueError("non-default tariff requires verified source_url")
        return self


def default_paper_acceptance_path() -> Path:
    return Path(__file__).resolve().parents[3] / "config" / "paper_acceptance.yaml"


def load_paper_acceptance(path: Path) -> PaperAcceptanceConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise PaperAcceptanceConfigError("PAPER_ACCEPTANCE_YAML_INVALID", "root must be a mapping")
    return PaperAcceptanceConfig.model_validate(raw)
