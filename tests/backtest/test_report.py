from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from moex_agent.backtest.report import (
    build_validation_report,
    render_validation_markdown,
    write_validation_report,
)
from moex_agent.risk.limits import QuantGateThresholds

T0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


class Cursor:
    def __enter__(self) -> Cursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, object]) -> None:
        assert "count(*)" in sql and params == {"family": "baseline-family"}

    def fetchone(self) -> tuple[int]:
        return (17,)


class Conn:
    def cursor(self) -> Cursor:
        return Cursor()


def test_rejected_report_has_no_fake_division_and_writes_markdown(tmp_path) -> None:
    report = build_validation_report(
        Conn(),  # type: ignore[arg-type]
        experiment_family="baseline-family",
        thresholds=QuantGateThresholds(version=1),
        generated_at=T0,
        code_version="0123456789abcdef",
        dataset_hash="a" * 64,
        is_sharpe=Decimal("-0.2"),
        oos_sharpe=Decimal("2.0"),
        psr=Decimal("0.5"),
        dsr=Decimal("0.5"),
        max_dd_is=Decimal("0.11"),
        max_dd_oos=Decimal("0.08"),
        cash_drag_bps=Decimal("12.5"),
        total_decisions=200,
        veto_counts={"SPREAD_ABOVE_MAX": 50, "QUOTE_STALE": 10},
    )
    assert report.verdict == "REJECTED" and report.oos_is_ratio is None and report.n_trials == 17
    text = render_validation_markdown(report)
    assert "REJECTED" in text and "25.0000%" in text and "CODE_READY_WAITING_LIVE_TIME" in text
    target = tmp_path / "reports" / "phase1_validation.md"
    write_validation_report(target, report)
    assert target.read_text(encoding="utf-8") == text
