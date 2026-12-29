from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from moex_agent.core.signal import Direction
from moex_agent.risk.approvals import (
    ApprovalGrant,
    ApprovalValidationError,
    compute_order_approval_hash,
    validate_approval_grant,
)
from moex_agent.risk.limits import load_quant_gate_thresholds
from moex_agent.risk.quant_gate import (
    QuantGateInputError,
    evaluate_quant_gate_metrics,
    fetch_n_trials,
)

T0 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
QG_YAML = Path(__file__).resolve().parents[2] / "config" / "quant_gate.yaml"


def _hash(**kw: object) -> str:
    base: dict[str, object] = {
        "instrument_uid": "uid-1",
        "direction": Direction.LONG,
        "qty_lots": 10,
        "limit_price": Decimal("300.00"),
        "account_id": "ACC1",
        "signal_id": uuid4(),
    }
    base.update(kw)
    return compute_order_approval_hash(**base)  # type: ignore[arg-type]


def test_order_approval_hash_sensitivity() -> None:
    fixed_sid = uuid4()
    h1 = _hash(signal_id=fixed_sid)
    assert h1 == _hash(signal_id=fixed_sid)
    assert _hash(signal_id=fixed_sid, limit_price=Decimal("300")) == h1  # numeric canonicalization
    assert len(h1) == 64
    for kw in (
        {"instrument_uid": "uid-2"},
        {"direction": Direction.FLAT},
        {"qty_lots": 11},
        {"limit_price": Decimal("300.01")},
        {"account_id": "ACC2"},
        {"signal_id": uuid4()},
    ):
        merged = {"signal_id": fixed_sid, **kw}
        assert _hash(**merged) != h1  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        _hash(limit_price=Decimal("0"))
    with pytest.raises(ValueError):
        _hash(qty_lots=0)
    with pytest.raises(ValueError):
        _hash(account_id="")
    with pytest.raises(ValueError):
        _hash(instrument_uid="")


def _grant(**kw: object) -> ApprovalGrant:
    h = _hash()
    d: dict[str, object] = {
        "nonce": uuid4(),
        "user_id": 1001,
        "chat_id": -2002,
        "order_hash": h,
        "signal_id": uuid4(),
        "created_at": T0,
        "expires_at": T0 + timedelta(seconds=60),
        "used_at": None,
    }
    d.update(kw)
    return ApprovalGrant.model_validate(d)


def _check(grant: ApprovalGrant, **kw: object) -> None:
    args: dict[str, object] = {
        "expected_user_id": 1001,
        "expected_chat_id": -2002,
        "expected_order_hash": grant.order_hash,
        "now": T0 + timedelta(seconds=10),
    }
    args.update(kw)
    validate_approval_grant(grant, **args)  # type: ignore[arg-type]


def _expect_code(grant: ApprovalGrant, code: str, **kw: object) -> None:
    with pytest.raises(ApprovalValidationError) as ei:
        _check(grant, **kw)
    assert ei.value.code == code


def test_approval_grant_validations() -> None:
    g = _grant()
    _check(g)
    _check(g, now=g.expires_at - timedelta(seconds=1))
    _expect_code(g, "TG_USER_NOT_WHITELISTED", expected_user_id=9999)
    _expect_code(g, "TG_CHAT_NOT_WHITELISTED", expected_chat_id=-1)
    _expect_code(
        g.model_copy(update={"used_at": T0 + timedelta(seconds=5)}), "APPROVAL_ALREADY_USED"
    )
    _expect_code(
        g.model_copy(update={"expires_at": T0 + timedelta(seconds=181)}),
        "APPROVAL_TTL_INVALID",
    )
    _check(
        g.model_copy(update={"expires_at": T0 + timedelta(seconds=180)}),
        now=T0 + timedelta(seconds=179),
    )
    _expect_code(g.model_copy(update={"expires_at": T0}), "APPROVAL_TTL_INVALID")
    _expect_code(g, "APPROVAL_EXPIRED", now=g.expires_at)
    _expect_code(g, "APPROVAL_HASH_MISMATCH", expected_order_hash="f" * 64)


def test_quant_gate_thresholds_and_no_division_on_nonpositive_is() -> None:
    th = load_quant_gate_thresholds(QG_YAML)
    for bad_is in (Decimal("0"), Decimal("-1.5")):
        res = evaluate_quant_gate_metrics(
            is_sharpe=bad_is,
            oos_sharpe=Decimal("2.5"),
            psr=Decimal("0.99"),
            dsr=Decimal("0.99"),
            thresholds=th,
        )
        assert res.verdict == "REJECTED"
        assert res.rule_codes == ["IS_SHARPE_NOT_POSITIVE"]
        assert res.oos_is_ratio is None

    ok = evaluate_quant_gate_metrics(
        is_sharpe=Decimal("1.0"),
        oos_sharpe=Decimal("1.0"),
        psr=Decimal("0.95"),
        dsr=Decimal("0.95"),
        thresholds=th,
    )
    assert ok.verdict == "ADMITTED" and ok.rule_codes == [] and ok.oos_is_ratio == Decimal("1")

    cases = [
        (Decimal("1"), Decimal("0.99"), Decimal("0.95"), Decimal("0.95"), "OOS_SHARPE_BELOW_MIN"),
        (Decimal("3"), Decimal("1.2"), Decimal("0.95"), Decimal("0.95"), "OOS_IS_RATIO_BELOW_MIN"),
        (Decimal("1"), Decimal("1.5"), Decimal("0.94"), Decimal("0.95"), "PSR_BELOW_MIN"),
        (Decimal("1"), Decimal("1.5"), Decimal("0.95"), Decimal("0.94"), "DSR_BELOW_MIN"),
    ]
    for is_s, oos_s, psr_v, dsr_v, code in cases:
        r = evaluate_quant_gate_metrics(
            is_sharpe=is_s, oos_sharpe=oos_s, psr=psr_v, dsr=dsr_v, thresholds=th
        )
        assert r.verdict == "REJECTED" and code in r.rule_codes

    all_bad = evaluate_quant_gate_metrics(
        is_sharpe=Decimal("10"),
        oos_sharpe=Decimal("1.0"),
        psr=Decimal("0.5"),
        dsr=Decimal("0.4"),
        thresholds=th,
    )
    assert set(all_bad.rule_codes) == {
        "OOS_IS_RATIO_BELOW_MIN",
        "PSR_BELOW_MIN",
        "DSR_BELOW_MIN",
    }

    for bad_prob in (Decimal("0"), Decimal("1"), Decimal("-0.1"), Decimal("1.1")):
        with pytest.raises(QuantGateInputError) as ei:
            evaluate_quant_gate_metrics(
                is_sharpe=Decimal("1"),
                oos_sharpe=Decimal("2"),
                psr=bad_prob,
                dsr=Decimal("0.96"),
                thresholds=th,
            )
        assert ei.value.code == "PSR_DSR_NOT_PROBABILITY"
        with pytest.raises(QuantGateInputError):
            evaluate_quant_gate_metrics(
                is_sharpe=Decimal("1"),
                oos_sharpe=Decimal("2"),
                psr=Decimal("0.96"),
                dsr=bad_prob,
                thresholds=th,
            )


def test_fetch_n_trials_signature_has_no_manual_param() -> None:
    params = list(inspect.signature(fetch_n_trials).parameters)
    assert params == ["conn", "experiment_family"]
    assert "n_trials" not in params
