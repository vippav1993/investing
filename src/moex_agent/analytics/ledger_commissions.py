"""Read-only observed commission helpers from `cash_ledger` COMMISSION postings.

Live T-Invest sandbox order-stream commission postings carry `ref_fill_id = NULL` and
`note = 'order_stream_exec_comm:<order_uuid>'`, while `fills.commission_rub` on those fills is 0.
Other historical/replay accounts (`ACC-PAPER-*`) DO populate `fills.commission_rub` (at other tariffs).
Mixing `fills.commission_rub` across all accounts therefore blends unrelated tariffs with zeros.

These helpers never write to DB (analytics import-linter contract respected) and never call brokers.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection

COMMISSION_NOTE_PREFIX = "order_stream_exec_comm:"


def order_uuid_from_note(note: Any) -> str | None:
    s = str(note or "")
    if not s.startswith(COMMISSION_NOTE_PREFIX):
        return None
    ou = s[len(COMMISSION_NOTE_PREFIX) :].strip()
    return ou or None


def load_ledger_order_commissions(
    conn: Connection,
    *,
    account_ids: Sequence[str] | None = None,
    order_uuids: Sequence[str] | None = None,
) -> dict[str, Decimal]:
    if account_ids is not None and not account_ids:
        return {}
    if order_uuids is not None and not order_uuids:
        return {}

    wanted_ou = {str(x) for x in order_uuids} if order_uuids is not None else None
    sql = "SELECT note, amount_rub FROM cash_ledger WHERE entry_type = 'COMMISSION' AND note LIKE :pref"
    params: dict[str, Any] = {"pref": f"{COMMISSION_NOTE_PREFIX}%"}
    stmt = text(sql + " AND account_id IN :aids" if account_ids is not None else sql)
    if account_ids is not None:
        stmt = stmt.bindparams(bindparam("aids", expanding=True))
        params["aids"] = [str(a) for a in account_ids]

    out: dict[str, Decimal] = {}
    for row in conn.execute(stmt, params).fetchall():
        ou = order_uuid_from_note(row[0])
        if ou is None or (wanted_ou is not None and ou not in wanted_ou):
            continue
        amt = row[1] if isinstance(row[1], Decimal) else Decimal(str(row[1]))
        out[ou] = out.get(ou, Decimal("0")) - amt
    return out


def allocate_order_commission_to_fills(
    fills: Sequence[Mapping[str, Any]],
    order_comm_by_uuid: Mapping[str, Decimal],
    *,
    lot_size_by_uid: Mapping[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Distribute each order's ledger commission across its fills pro-rata by notional.

    Scale-invariant to lot_size within an order (all fills of one order share instrument_uid),
    and exact to the micro-ruble (residual assigned to the last fill). Inputs are not mutated.
    """
    groups: dict[str, list[int]] = {}
    result: list[dict[str, Any]] = [dict(f) for f in fills]
    for i, f in enumerate(fills):
        ou = str(f.get("order_uuid"))
        if ou in order_comm_by_uuid:
            groups.setdefault(ou, []).append(i)

    step = Decimal("0.000001")
    for ou, idxs in groups.items():
        target = order_comm_by_uuid[ou].quantize(step, rounding=ROUND_HALF_UP)
        notionals: list[Decimal] = []
        for i in idxs:
            f = result[i]
            ls = 1
            if lot_size_by_uid is not None:
                ls = int(lot_size_by_uid.get(str(f.get("instrument_uid")), 1))
            elif f.get("lot_size") is not None:
                ls = int(f["lot_size"])
            pr = Decimal(str(f["price"])) * Decimal(int(f["qty_lots"])) * Decimal(max(1, ls))
            notionals.append(pr if pr > 0 else Decimal("0"))
        tot_n = sum(notionals, Decimal("0"))
        if tot_n <= 0:
            continue
        acc = Decimal("0")
        for k, i in enumerate(idxs):
            if k == len(idxs) - 1:
                share = (target - acc).quantize(step, rounding=ROUND_HALF_UP)
            else:
                share = (target * notionals[k] / tot_n).quantize(step, rounding=ROUND_HALF_UP)
                acc += share
            result[i]["commission_rub"] = share
    return result


def compute_ledger_commission_bps_per_side(
    conn: Connection, account_ids: Sequence[str]
) -> tuple[Decimal | None, dict[str, Any]]:
    """Observed principal-weighted commission bps/side from COMMISSION ledger on given accounts."""
    meta: dict[str, Any] = {
        "source": "cash_ledger.entry_type=COMMISSION (order_stream_exec_comm) on specified accounts",
        "orders_matched": 0,
        "total_commission_rub": "0",
        "total_turnover_rub": "0",
    }
    if not account_ids:
        return None, meta
    oc = load_ledger_order_commissions(conn, account_ids=account_ids)
    oc_pos = {k: v for k, v in oc.items() if v > 0}
    if not oc_pos:
        return None, meta

    ouuids = sorted(oc_pos.keys())
    turn_stmt = text(
        "SELECT f.order_uuid, COALESCE(SUM(f.price * f.qty_lots * COALESCE(p.lot_size, 1)), 0) AS turn_rub"
        " FROM fills f JOIN LATERAL ("
        "   SELECT lot_size FROM instrument_params_history ph"
        "   WHERE ph.instrument_uid = f.instrument_uid AND ph.valid_from <= f.trade_ts"
        "   AND (ph.valid_to IS NULL OR f.trade_ts < ph.valid_to) ORDER BY ph.valid_from DESC LIMIT 1"
        " ) p ON TRUE WHERE f.order_uuid IN :ou GROUP BY f.order_uuid"
    ).bindparams(bindparam("ou", expanding=True))
    turn_map: dict[str, Decimal] = {
        str(r[0]): (r[1] if isinstance(r[1], Decimal) else Decimal(str(r[1])))
        for r in conn.execute(turn_stmt, {"ou": ouuids}).fetchall()
    }
    sum_c = Decimal("0")
    sum_t = Decimal("0")
    n_ord = 0
    for ou, c in oc_pos.items():
        t = turn_map.get(ou, Decimal("0"))
        if t > 0:
            sum_c += c
            sum_t += t
            n_ord += 1
    meta.update(
        {
            "orders_matched": n_ord,
            "total_commission_rub": format(sum_c, "f"),
            "total_turnover_rub": format(sum_t, "f"),
        }
    )
    if sum_t <= 0 or sum_c <= 0:
        return None, meta
    bps = (sum_c / sum_t * Decimal("10000")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return bps, meta
