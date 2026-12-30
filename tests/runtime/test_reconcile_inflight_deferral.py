from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from moex_agent.core.ports import BrokerCashView
from moex_agent.core.time import ensure_utc
from moex_agent.risk.limits import default_risk_limits
from moex_agent.risk.reconcile import ReconcileResult, ReconcileService
from moex_agent.runtime.reconcile_loop import (
    PeriodicReconcileRunner,
    decide_cash_inflight_deferral,
    summarize_unposted_commissions,
)

NOW = datetime(2026, 12, 30, 14, 6, 58, tzinfo=UTC)


def test_decide_cash_inflight_deferral_pure_rules() -> None:
    base = {
        "unposted_fills_count": 1,
        "oldest_unposted_trade_ts": NOW - timedelta(seconds=33),
        "consecutive_count": 0,
        "max_consecutive": 4,
        "window_seconds": 120.0,
        "now": NOW,
    }
    assert decide_cash_inflight_deferral(pure_cash_only=True, **base)[0] is True
    assert decide_cash_inflight_deferral(pure_cash_only=False, **base)[0] is False
    assert (
        decide_cash_inflight_deferral(pure_cash_only=True, **(base | {"unposted_fills_count": 0}))[
            0
        ]
        is False
    )
    assert (
        decide_cash_inflight_deferral(
            pure_cash_only=True,
            **(base | {"oldest_unposted_trade_ts": NOW - timedelta(seconds=121)}),
        )[0]
        is False
    )
    assert (
        decide_cash_inflight_deferral(pure_cash_only=True, **(base | {"consecutive_count": 4}))[0]
        is False
    )
    assert (
        decide_cash_inflight_deferral(pure_cash_only=True, **(base | {"consecutive_count": 3}))[0]
        is True
    )


def test_summarize_unposted_commissions_filters_posted_and_old() -> None:
    rows = [
        ("o1", 2, Decimal("0"), NOW - timedelta(seconds=30)),
        ("o2", 1, Decimal("5.00"), NOW - timedelta(seconds=20)),
        ("o3", 1, Decimal("0"), NOW - timedelta(seconds=200)),
        ("o4", 1, Decimal("0"), NOW - timedelta(seconds=10)),
    ]
    s = summarize_unposted_commissions(rows, now=NOW, window_seconds=120.0)
    assert s["unposted_order_uuids"] == ["o1", "o4"]
    assert s["unposted_fills_count"] == 3
    assert ensure_utc(s["oldest_unposted_trade_ts"]) == NOW - timedelta(seconds=30)


class _FakeBroker:
    def __init__(self, cash: Decimal) -> None:
        self.cash = cash

    async def fetch_positions(self, account_id: str) -> list:
        return []

    async def fetch_cash(self, account_id: str) -> BrokerCashView:
        return BrokerCashView(
            account_id=account_id,
            total_cash_rub=self.cash,
            free_cash_rub=self.cash,
            reserved_for_orders_rub=Decimal("0"),
            liquid_portfolio_rub=self.cash,
        )

    async def fetch_open_orders(self, account_id: str) -> list:
        return []


def _make_runner(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cash_broker: Decimal,
    cash_ledger: Decimal,
    unposted_count: int,
    oldest_age_s: float = 30.0,
) -> tuple[PeriodicReconcileRunner, list[Any], list[Any]]:
    limits = default_risk_limits()
    runner = PeriodicReconcileRunner.__new__(PeriodicReconcileRunner)
    runner.engine = None
    runner.broker = _FakeBroker(cash_broker)
    runner.account_id = "acc-test-cash"
    runner.limits = limits
    runner.clock = _FixedClock(NOW)
    runner.interval_seconds = 45.0
    runner._core = ReconcileService(limits)
    from moex_agent.runtime.reconcile_loop import ReconcileLoopStats

    runner.stats = ReconcileLoopStats(
        runs_completed=0, clean_runs=0, incident_runs=0, broker_unavailable_skips=0
    )
    runner.max_cash_inflight_deferrals = 4
    runner.cash_inflight_window_seconds = 120.0
    runner._cash_defer_count = 0

    persisted: list[ReconcileResult] = []
    deferred_logs: list[dict[str, Any]] = []

    def fake_load_internal() -> dict[str, Any]:
        uc_rows = (
            [("o1", unposted_count, Decimal("0"), NOW - timedelta(seconds=oldest_age_s))]
            if unposted_count > 0
            else []
        )
        from moex_agent.runtime.reconcile_loop import summarize_unposted_commissions as sum_uc

        return {
            "positions": {},
            "cash_total": cash_ledger,
            "cash_free": cash_ledger,
            "orders": [],
            "unposted_comm": sum_uc(uc_rows, now=NOW, window_seconds=120.0),
        }

    runner._load_internal_state = fake_load_internal  # type: ignore[method-assign]
    runner._persist_result = lambda result: persisted.append(result)  # type: ignore[method-assign]
    runner._record_cash_inflight_deferral = (  # type: ignore[method-assign]
        lambda info, now: deferred_logs.append(info)
    )
    return runner, persisted, deferred_logs


class _FixedClock:
    def __init__(self, dt: datetime) -> None:
        self._dt = dt

    def now(self) -> datetime:
        return self._dt


def test_runner_defers_pure_cash_inflight_without_persisting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, persisted, logs = _make_runner(
        monkeypatch,
        cash_broker=Decimal("851739.43441"),
        cash_ledger=Decimal("851764.12"),
        unposted_count=1,
    )
    res = asyncio.run(runner.reconcile_once())
    assert res.is_clean is True and res.halt_new_required is False
    assert persisted == []
    assert len(logs) == 1
    assert runner.stats.inflight_deferred_runs == 1
    assert runner.stats.clean_runs == 0
    assert runner.stats.incident_runs == 0


def test_runner_escalates_after_consecutive_budget_or_window_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, persisted, logs = _make_runner(
        monkeypatch, cash_broker=Decimal("100"), cash_ledger=Decimal("130"), unposted_count=1
    )
    # 4 consecutive deferrals
    for _ in range(4):
        r = asyncio.run(runner.reconcile_once())
        assert r.is_clean is True
    assert persisted == [] and len(logs) == 4
    # 5th consecutive -> budget exhausted -> real persist (CRITICAL -> HALT_NEW downstream)
    asyncio.run(runner.reconcile_once())
    assert len(persisted) == 1 and not persisted[0].is_clean
    assert persisted[0].findings[0].severity == "CRITICAL"

    # Window exceeded (age > 120s) -> immediate escalation even on first run
    runner2, persisted2, logs2 = _make_runner(
        monkeypatch,
        cash_broker=Decimal("100"),
        cash_ledger=Decimal("130"),
        unposted_count=1,
        oldest_age_s=150.0,
    )
    asyncio.run(runner2.reconcile_once())
    assert len(logs2) == 0 and len(persisted2) == 1


def test_runner_never_defers_positions_orders_or_missing_unposted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pure position/order findings come from _core.compare; test via real compare on positions mismatch
    limits = default_risk_limits()
    runner = PeriodicReconcileRunner.__new__(PeriodicReconcileRunner)
    runner.engine = None
    runner.broker = _FakeBroker(Decimal("1000"))
    runner.account_id = "acc-pos"
    runner.limits = limits
    runner.clock = _FixedClock(NOW)
    runner.interval_seconds = 45.0
    runner._core = ReconcileService(limits)
    from moex_agent.runtime.reconcile_loop import ReconcileLoopStats

    runner.stats = ReconcileLoopStats(
        runs_completed=0, clean_runs=0, incident_runs=0, broker_unavailable_skips=0
    )
    runner.max_cash_inflight_deferrals = 4
    runner.cash_inflight_window_seconds = 120.0
    runner._cash_defer_count = 0

    class _PosBroker(_FakeBroker):
        async def fetch_positions(self, account_id: str) -> list:
            class _P:
                instrument_uid = "u-pos"
                qty_lots = 10

            return [_P()]

    runner.broker = _PosBroker(Decimal("1000"))
    runner._load_internal_state = lambda: {  # type: ignore[method-assign]
        "positions": {},
        "cash_total": Decimal("1000"),
        "cash_free": Decimal("1000"),
        "orders": [],
        "unposted_comm": {
            "unposted_order_uuids": ["o1"],
            "unposted_fills_count": 5,
            "oldest_unposted_trade_ts": NOW,
        },
    }
    persisted: list[ReconcileResult] = []
    runner._persist_result = lambda r: persisted.append(r)  # type: ignore[method-assign]
    asyncio.run(runner.reconcile_once())
    assert len(persisted) == 1 and persisted[0].findings[0].kind in (
        "POSITION_MISMATCH",
        "EXTERNAL_TRADE",
    )
    assert persisted[0].halt_new_required

    # Cash mismatch WITHOUT unposted commissions -> also not deferred
    runner3, persisted3, _ = _make_runner(
        monkeypatch, cash_broker=Decimal("100"), cash_ledger=Decimal("500"), unposted_count=0
    )
    asyncio.run(runner3.reconcile_once())
    assert len(persisted3) == 1
