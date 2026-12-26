from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from psycopg import Connection
from pydantic import BaseModel, ConfigDict, Field

from moex_agent.risk.limits import QuantGateThresholds
from moex_agent.risk.quant_gate import evaluate_quant_gate_metrics, fetch_n_trials


class ValidationReportData(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    generated_at: datetime
    code_version: str
    dataset_hash: str
    experiment_family: str
    is_sharpe: Decimal
    oos_sharpe: Decimal
    psr: Decimal
    dsr: Decimal
    max_dd_is: Decimal = Field(ge=0)
    max_dd_oos: Decimal = Field(ge=0)
    cash_drag_bps: Decimal = Field(ge=0)
    n_trials: int = Field(ge=1)
    total_decisions: int = Field(ge=0)
    veto_counts: dict[str, int]
    verdict: str
    rule_codes: list[str]
    oos_is_ratio: Decimal | None
    live_paper_status: str = "CODE_READY_WAITING_LIVE_TIME"


def build_validation_report(
    conn: Connection[Any],
    *,
    experiment_family: str,
    thresholds: QuantGateThresholds,
    generated_at: datetime,
    code_version: str,
    dataset_hash: str,
    is_sharpe: Decimal,
    oos_sharpe: Decimal,
    psr: Decimal,
    dsr: Decimal,
    max_dd_is: Decimal,
    max_dd_oos: Decimal,
    cash_drag_bps: Decimal,
    total_decisions: int,
    veto_counts: dict[str, int],
) -> ValidationReportData:
    evaluation = evaluate_quant_gate_metrics(
        is_sharpe=is_sharpe,
        oos_sharpe=oos_sharpe,
        psr=psr,
        dsr=dsr,
        thresholds=thresholds,
    )
    return ValidationReportData(
        generated_at=generated_at,
        code_version=code_version,
        dataset_hash=dataset_hash,
        experiment_family=experiment_family,
        is_sharpe=is_sharpe,
        oos_sharpe=oos_sharpe,
        psr=psr,
        dsr=dsr,
        max_dd_is=max_dd_is,
        max_dd_oos=max_dd_oos,
        cash_drag_bps=cash_drag_bps,
        n_trials=fetch_n_trials(conn, experiment_family),
        total_decisions=total_decisions,
        veto_counts=veto_counts,
        verdict=evaluation.verdict,
        rule_codes=evaluation.rule_codes,
        oos_is_ratio=evaluation.oos_is_ratio,
    )


def render_validation_markdown(data: ValidationReportData) -> str:
    ratio = (
        "null (деление не выполнялось)" if data.oos_is_ratio is None else f"{data.oos_is_ratio:.6f}"
    )
    lines = [
        "# Phase 1 validation report",
        "",
        f"- generated_at (UTC): `{data.generated_at.isoformat()}`",
        f"- code_version: `{data.code_version}`",
        f"- experiment_family: `{data.experiment_family}`",
        f"- dataset_hash: `{data.dataset_hash}`",
        f"- n_trials (`experiment_trials` count(*)): `{data.n_trials}`",
        f"- verdict квант-гейта: **{data.verdict}**",
        f"- правила вердикта: `{', '.join(data.rule_codes) or 'нет'}`",
        f"- статус живого paper: `{data.live_paper_status}`",
        "",
        "Это отчёт о результате конкретного прогона, а не обещание доходности. Инженерный DoD и квант-гейт капитала различаются: `REJECTED` честно фиксируется и не подгоняется задним числом.",
        "",
        "## Метрики после издержек",
        "",
        "| Метрика | Значение |",
        "|---|---:|",
        f"| IS Sharpe (неаннуализированный, после издержек) | {data.is_sharpe:.8f} |",
        f"| OOS Sharpe (неаннуализированный, после издержек) | {data.oos_sharpe:.8f} |",
        f"| OOS / IS | {ratio} |",
        f"| PSR | {data.psr:.8f} |",
        f"| DSR | {data.dsr:.8f} |",
        f"| maxDD IS | {data.max_dd_is:.8%} |",
        f"| maxDD OOS | {data.max_dd_oos:.8%} |",
        f"| Cash drag из лотности | {data.cash_drag_bps:.4f} б.п. |",
        "",
        "## Доли veto по rule_codes",
        "",
        f"Всего решений Risk Kernel: `{data.total_decisions}`.",
        "",
        "| rule_code | Количество | Доля от всех решений |",
        "|---|---:|---:|",
    ]
    if data.veto_counts:
        for code, count in sorted(data.veto_counts.items()):
            share = (
                Decimal(count) / Decimal(data.total_decisions)
                if data.total_decisions
                else Decimal("0")
            )
            lines.append(f"| `{code}` | {count} | {share:.4%} |")
    else:
        lines.append("| `нет veto` | 0 | 0.0000% |")
    lines.extend(
        [
            "",
            "## Ограничения интерпретации",
            "",
            "- Даже `ADMITTED` здесь не даёт права на реальные деньги: требуются чистый lockbox, инженерный DoD, живой paper, отсутствие нерешённых reconcile-инцидентов и явное решение человека.",
            "- Пополнения и выводы в доходность стратегии не включены (unitized NAV); налоговые льготы ИИС-3 отделены от Sharpe/PSR/DSR.",
            "- Контрфактические результаты неисполненных сигналов не смешиваются с реализованным PnL.",
            "",
        ]
    )
    return "\n".join(lines)


def write_validation_report(path: Path, data: ValidationReportData) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_validation_markdown(data), encoding="utf-8")
