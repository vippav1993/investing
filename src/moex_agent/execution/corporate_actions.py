"""Corporate actions dividend entitlement and PostgreSQL append-only cash postings.

Rules:
- Entitlement uses actual settlement positions in ``position_ledger`` with
  ``settlement_date <= record_date`` (never a hardcoded ``record_date - 1 day``) multiplied by
  PIT ``lot_size`` valid on ``record_date`` (never default 1).
- Only ``status='ACTIVE'`` actions with known ``record_date``, ``payment_date <= as_of.date()`` and
  ``available_ts <= as_of`` (PIT) generate positive cash postings. ``ESTIMATED`` dividends never post.
- Net cash credited uses ``amount_net_per_share`` when given; otherwise ``amount_per_share`` and
  verified ``tax_rate`` compute net on the whole position rounded to kopecks once (not per share).
  Missing both -> fail-closed ``DIVIDEND_NET_OR_TAX_RATE_MISSING`` (never credit gross as net).
  No extra TAX posting is created on net dividends (no double tax).
- Reversal of an already posted dividend on cancellation appends an offsetting negative ``DIVIDEND``
  row referencing ``ref_cash_entry_id`` and an audit event; nothing is UPDATEd or DELETEd, so it works
  under the least-privilege ``moex_app`` role. Idempotent via deterministic ``entry_id``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.execution.ledger_store import deterministic_cash_entry_id
from moex_agent.oms.wal import WAL_SYNCHRONOUS_COMMIT_SQL

CENT = Decimal("0.01")
ZERO = Decimal("0")


class CorporateActionError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class DividendActionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instrument_uid: str = Field(min_length=1)
    action_type: str = Field(default="DIVIDEND", min_length=1)
    dividend_type: str | None = None
    status: str = Field(default="ACTIVE")
    record_date: date | None = None
    last_buy_date: date | None = None
    ex_date: date | None = None
    payment_date: date | None = None
    amount_per_share: Decimal | None = Field(default=None, gt=0)
    amount_net_per_share: Decimal | None = Field(default=None, gt=0)
    tax_rate: Decimal | None = Field(default=None, ge=0, le=1)
    source: str = Field(min_length=1)
    available_ts: datetime

    def model_post_init(self, __context: object) -> None:
        if self.available_ts.tzinfo is None or self.available_ts.utcoffset() is None:
            raise ValueError("available_ts must be timezone-aware")


class DividendPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    disposition: str
    reason_code: str | None = None
    lots_eligible: int = Field(ge=0)
    lot_size: int | None = Field(default=None, gt=0)
    shares_eligible: int = Field(ge=0)
    net_amount_rub: Decimal = ZERO
    gross_amount_rub: Decimal | None = None
    implied_withheld_tax_rub: Decimal | None = None
    entry_id: UUID | None = None
    settlement_date: date | None = None
    effective_ts: datetime | None = None


def settled_lots_for_record_date(postings: list[tuple[date, int]], record_date: date) -> int:
    """Sum position_ledger deltas whose settlement_date <= record_date (no record_date - 1 hack)."""
    return sum(delta for sd, delta in postings if sd <= record_date)


def lot_sizes_on_date(valid_from_sizes: list[tuple[datetime, int]], on_date: date) -> list[int]:
    day_start = datetime.combine(on_date, time(0, 0), tzinfo=UTC)
    return [size for vf, size in valid_from_sizes if vf <= day_start]


def plan_dividend(
    *,
    action_id: int,
    account_id: str,
    action: DividendActionInput,
    settled_lots_at_record: int,
    lot_size_candidates: list[int],
    existing_posting_amount_rub: Decimal | None,
    as_of: datetime,
) -> DividendPlan:
    """Pure deterministic decision whether to post net dividend, skip, or reverse."""
    action_id_for_key = f"dividend-net:{account_id}:{action_id}"

    if action.available_ts > as_of:
        return DividendPlan(
            disposition="SKIP",
            reason_code="NOT_AVAILABLE_YET_PIT",
            lots_eligible=0,
            shares_eligible=0,
        )

    is_cancelled_view = action.status == "CANCELLED" or (
        existing_posting_amount_rub is not None and action.status != "ACTIVE"
    )
    if is_cancelled_view:
        if existing_posting_amount_rub is not None and existing_posting_amount_rub != 0:
            reversal_id = deterministic_cash_entry_id(f"{action_id_for_key}:reversal")
            reversal_date = action.payment_date or as_of.date()
            return DividendPlan(
                disposition="REVERSE",
                reason_code="CORPORATE_ACTION_CANCELLED",
                lots_eligible=max(0, settled_lots_at_record),
                shares_eligible=0,
                net_amount_rub=-existing_posting_amount_rub,
                entry_id=reversal_id,
                settlement_date=reversal_date,
                effective_ts=as_of,
            )
        return DividendPlan(
            disposition="SKIP",
            reason_code="CANCELLED_NO_PRIOR_POSTING",
            lots_eligible=max(0, settled_lots_at_record),
            shares_eligible=0,
        )

    if action.status == "ESTIMATED":
        return DividendPlan(
            disposition="SKIP",
            reason_code="ESTIMATED_NOT_PAID",
            lots_eligible=max(0, settled_lots_at_record),
            shares_eligible=0,
        )

    if action.status != "ACTIVE":
        return DividendPlan(
            disposition="SKIP",
            reason_code="STATUS_NOT_ACTIVE",
            lots_eligible=max(0, settled_lots_at_record),
            shares_eligible=0,
        )

    if action.record_date is None:
        raise CorporateActionError("DIVIDEND_RECORD_DATE_MISSING", str(action_id))
    if action.payment_date is None:
        raise CorporateActionError("DIVIDEND_PAYMENT_DATE_MISSING", str(action_id))
    if action.last_buy_date is not None and action.record_date <= action.last_buy_date:
        raise CorporateActionError(
            "DIVIDEND_DATES_INCONSISTENT",
            f"record_date {action.record_date} must be after last_buy_date {action.last_buy_date}",
        )
    if action.payment_date > as_of.date() or as_of.date() < action.record_date:
        return DividendPlan(
            disposition="SKIP",
            reason_code="PAYMENT_DATE_IN_FUTURE",
            lots_eligible=max(0, settled_lots_at_record),
            shares_eligible=0,
        )

    if not lot_size_candidates:
        raise CorporateActionError(
            "LOT_SIZE_HISTORY_MISSING",
            f"no PIT lot_size for {action.instrument_uid} on {action.record_date}",
        )
    lot_size = lot_size_candidates[-1]
    if lot_size < 1:
        raise CorporateActionError("LOT_SIZE_INVALID", str(lot_size))
    if settled_lots_at_record < 0:
        raise CorporateActionError("DIVIDEND_NEGATIVE_POSITION", str(settled_lots_at_record))

    shares = settled_lots_at_record * lot_size
    if shares == 0:
        return DividendPlan(
            disposition="SKIP",
            reason_code="NO_POSITION_ON_RECORD_DATE",
            lots_eligible=settled_lots_at_record,
            lot_size=lot_size,
            shares_eligible=0,
        )

    gross_total: Decimal | None = None
    if action.amount_net_per_share is not None:
        net_total = (Decimal(shares) * action.amount_net_per_share).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        gross_total = (
            (Decimal(shares) * action.amount_per_share).quantize(CENT, rounding=ROUND_HALF_UP)
            if action.amount_per_share is not None
            else None
        )
    elif action.amount_per_share is not None and action.tax_rate is not None:
        gross_total = (Decimal(shares) * action.amount_per_share).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        net_total = (gross_total * (Decimal("1") - action.tax_rate)).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
    else:
        raise CorporateActionError(
            "DIVIDEND_NET_OR_TAX_RATE_MISSING",
            "need amount_net_per_share or both amount_per_share and verified tax_rate",
        )

    implied_tax = (gross_total - net_total) if gross_total is not None else None
    if net_total <= 0:
        return DividendPlan(
            disposition="SKIP",
            reason_code="NET_AMOUNT_ZERO",
            lots_eligible=settled_lots_at_record,
            lot_size=lot_size,
            shares_eligible=shares,
        )

    payment_ts = datetime.combine(action.payment_date, time(0, 0), tzinfo=UTC)
    effective_ts = min(as_of, max(payment_ts, action.available_ts))

    if existing_posting_amount_rub is not None:
        if existing_posting_amount_rub == net_total:
            return DividendPlan(
                disposition="ALREADY_POSTED",
                reason_code="IDEMPOTENT_SAME_AMOUNT",
                lots_eligible=settled_lots_at_record,
                lot_size=lot_size,
                shares_eligible=shares,
                net_amount_rub=net_total,
                gross_amount_rub=gross_total,
                implied_withheld_tax_rub=implied_tax,
                entry_id=deterministic_cash_entry_id(action_id_for_key),
                settlement_date=action.payment_date,
                effective_ts=effective_ts,
            )
        raise CorporateActionError(
            "DIVIDEND_ALREADY_POSTED_DIFFERENT_AMOUNT",
            f"existing {existing_posting_amount_rub} vs new {net_total}",
        )

    return DividendPlan(
        disposition="POST",
        lots_eligible=settled_lots_at_record,
        lot_size=lot_size,
        shares_eligible=shares,
        net_amount_rub=net_total,
        gross_amount_rub=gross_total,
        implied_withheld_tax_rub=implied_tax,
        entry_id=deterministic_cash_entry_id(action_id_for_key),
        settlement_date=action.payment_date,
        effective_ts=effective_ts,
    )


class DividendApplyResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    corporate_action_id: int
    disposition: str
    entry_id: UUID | None = None
    amount_rub: Decimal = ZERO
    duplicate: bool = False
    reason_code: str | None = None


class PostgresCorporateActionStore:
    """Writes corporate actions reference rows and append-only DIVIDEND cash entries (app role safe)."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def insert_action(
        self, action: DividendActionInput, *, announced_at: datetime | None = None
    ) -> int:
        with self.engine.begin() as conn:
            row = conn.execute(
                text(
                    "SELECT id FROM corporate_actions WHERE instrument_uid = :uid"
                    " AND action_type = :at AND source = :src"
                    " AND record_date IS NOT DISTINCT FROM :rd"
                    " AND ex_date IS NOT DISTINCT FROM :exd"
                    " AND payment_date IS NOT DISTINCT FROM :pd LIMIT 1"
                ),
                {
                    "uid": action.instrument_uid,
                    "at": action.action_type,
                    "src": action.source,
                    "rd": action.record_date,
                    "exd": action.ex_date if action.ex_date is not None else action.record_date,
                    "pd": action.payment_date,
                },
            ).first()
            if row is not None:
                return int(row[0])
            inserted = conn.execute(
                text(
                    "INSERT INTO corporate_actions ("
                    " instrument_uid, action_type, dividend_type, status, announced_at,"
                    " record_date, last_buy_date, ex_date, payment_date, amount_per_share,"
                    " amount_net_per_share, currency, tax_rate, source, available_ts"
                    ") VALUES ("
                    " :uid, :at, :dt, :st, :ann, :rd, :lbd, :exd, :pd, :aps, :anps,"
                    " 'RUB', :tr, :src, :av) RETURNING id"
                ),
                {
                    "uid": action.instrument_uid,
                    "at": action.action_type,
                    "dt": action.dividend_type,
                    "st": action.status,
                    "ann": announced_at,
                    "rd": action.record_date,
                    "lbd": action.last_buy_date,
                    "exd": action.ex_date if action.ex_date is not None else action.record_date,
                    "pd": action.payment_date,
                    "aps": action.amount_per_share,
                    "anps": action.amount_net_per_share,
                    "tr": action.tax_rate,
                    "src": action.source,
                    "av": action.available_ts,
                },
            )
            return int(inserted.scalar_one())

    def apply_dividend(
        self,
        *,
        corporate_action_id: int,
        account_id: str,
        as_of: datetime,
        force_reversal_note: str | None = None,
    ) -> DividendApplyResult:
        with self.engine.begin() as conn:
            conn.execute(text(WAL_SYNCHRONOUS_COMMIT_SQL))
            row = conn.execute(
                text(
                    "SELECT instrument_uid, action_type, status, record_date, last_buy_date,"
                    " payment_date, amount_per_share, amount_net_per_share, tax_rate, available_ts"
                    " FROM corporate_actions WHERE id = :id"
                ),
                {"id": corporate_action_id},
            ).first()
            if row is None:
                raise CorporateActionError("CORPORATE_ACTION_NOT_FOUND", str(corporate_action_id))
            avail = row[9]
            if avail is None or not isinstance(avail, datetime) or avail.tzinfo is None:
                raise CorporateActionError(
                    "CORPORATE_ACTION_AVAILABLE_TS_INVALID", str(corporate_action_id)
                )

            status = "CANCELLED" if force_reversal_note is not None else str(row[2])
            action = DividendActionInput(
                instrument_uid=str(row[0]),
                action_type=str(row[1]),
                status=status,
                record_date=row[3],
                last_buy_date=row[4],
                payment_date=row[5],
                amount_per_share=Decimal(str(row[6])) if row[6] is not None else None,
                amount_net_per_share=Decimal(str(row[7])) if row[7] is not None else None,
                tax_rate=Decimal(str(row[8])) if row[8] is not None else None,
                source="db",
                available_ts=avail.astimezone(UTC),
            )

            record_date = action.record_date or as_of.date()
            settled_lots_count = int(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(qty_lots_delta), 0)::bigint FROM position_ledger"
                        " WHERE account_id = :acc AND instrument_uid = :uid AND settlement_date <= :rd"
                    ),
                    {"acc": account_id, "uid": action.instrument_uid, "rd": record_date},
                ).scalar_one()
            )

            net_entry_id = deterministic_cash_entry_id(
                f"dividend-net:{account_id}:{corporate_action_id}"
            )
            existing = conn.execute(
                text("SELECT amount_rub FROM cash_ledger WHERE entry_id = :eid"),
                {"eid": net_entry_id},
            ).first()
            existing_amt = Decimal(str(existing[0])) if existing is not None else None

            lot_sizes: list[int] = []
            if action.record_date is not None and not (
                action.status != "ACTIVE" and existing_amt is not None
            ):
                lot_rows = conn.execute(
                    text(
                        "SELECT valid_from, lot_size FROM instrument_params_history"
                        " WHERE instrument_uid = :uid AND available_ts <= :as_of"
                        " ORDER BY valid_from ASC"
                    ),
                    {"uid": action.instrument_uid, "as_of": as_of},
                ).fetchall()
                pairs = [(r[0].astimezone(UTC), int(r[1])) for r in lot_rows if r[0] is not None]
                lot_sizes = lot_sizes_on_date(pairs, action.record_date)

            plan = plan_dividend(
                action_id=corporate_action_id,
                account_id=account_id,
                action=action,
                settled_lots_at_record=settled_lots_count,
                lot_size_candidates=lot_sizes,
                existing_posting_amount_rub=existing_amt,
                as_of=as_of,
            )

            entry_id = plan.entry_id
            settle_date = plan.settlement_date
            eff_ts = plan.effective_ts
            if plan.disposition in ("POST", "REVERSE") and entry_id is None:
                raise CorporateActionError("DIVIDEND_PLAN_INCOMPLETE", plan.disposition)

            if plan.disposition == "POST":
                if entry_id is None or settle_date is None or eff_ts is None:
                    raise CorporateActionError("DIVIDEND_PLAN_INCOMPLETE", "POST")
                appended = self._insert_dividend_cash(
                    conn,
                    entry_id=entry_id,
                    account_id=account_id,
                    amount_rub=plan.net_amount_rub,
                    settlement_date=settle_date,
                    effective_ts=eff_ts,
                    corporate_action_id=corporate_action_id,
                    ref_cash_entry_id=None,
                    note="net_dividend_no_second_tax",
                )
                if appended:
                    append_audit_sqlalchemy(
                        conn,
                        event_type="dividend_posted",
                        actor="corporate-actions",
                        trace_id=f"dividend-{corporate_action_id}",
                        payload={
                            "corporate_action_id": corporate_action_id,
                            "account_id": account_id,
                            "entry_id": str(entry_id),
                            "net_amount_rub": format(plan.net_amount_rub, "f"),
                            "shares_eligible": plan.shares_eligible,
                            "lot_size": plan.lot_size,
                            "record_date": (
                                action.record_date.isoformat() if action.record_date else None
                            ),
                        },
                        occurred_at=eff_ts,
                    )
                return DividendApplyResult(
                    corporate_action_id=corporate_action_id,
                    disposition="POST" if appended else "ALREADY_POSTED",
                    entry_id=entry_id,
                    amount_rub=plan.net_amount_rub,
                    duplicate=not appended,
                    reason_code=None if appended else "CONCURRENT_INSERT_IGNORED",
                )

            if plan.disposition == "REVERSE":
                if entry_id is None or settle_date is None or eff_ts is None:
                    raise CorporateActionError("DIVIDEND_PLAN_INCOMPLETE", "REVERSE")
                appended = self._insert_dividend_cash(
                    conn,
                    entry_id=entry_id,
                    account_id=account_id,
                    amount_rub=plan.net_amount_rub,
                    settlement_date=settle_date,
                    effective_ts=eff_ts,
                    corporate_action_id=corporate_action_id,
                    ref_cash_entry_id=net_entry_id,
                    note=f"dividend_reversal:{force_reversal_note or plan.reason_code}",
                )
                if appended:
                    append_audit_sqlalchemy(
                        conn,
                        event_type="dividend_reversed",
                        actor="corporate-actions",
                        trace_id=f"dividend-{corporate_action_id}",
                        payload={
                            "corporate_action_id": corporate_action_id,
                            "account_id": account_id,
                            "reversal_entry_id": str(entry_id),
                            "reversed_original_entry_id": str(net_entry_id),
                            "amount_rub": format(plan.net_amount_rub, "f"),
                            "reason": force_reversal_note or plan.reason_code,
                        },
                        occurred_at=eff_ts,
                    )
                return DividendApplyResult(
                    corporate_action_id=corporate_action_id,
                    disposition="REVERSE" if appended else "ALREADY_REVERSED",
                    entry_id=plan.entry_id,
                    amount_rub=plan.net_amount_rub,
                    duplicate=not appended,
                    reason_code=None if appended else "CONCURRENT_REVERSAL_IGNORED",
                )

            return DividendApplyResult(
                corporate_action_id=corporate_action_id,
                disposition=plan.disposition,
                entry_id=plan.entry_id,
                amount_rub=plan.net_amount_rub,
                duplicate=plan.disposition == "ALREADY_POSTED",
                reason_code=plan.reason_code,
            )

    @staticmethod
    def _insert_dividend_cash(
        conn: Connection,
        *,
        entry_id: UUID | None,
        account_id: str,
        amount_rub: Decimal,
        settlement_date: date | None,
        effective_ts: datetime | None,
        corporate_action_id: int,
        ref_cash_entry_id: UUID | None,
        note: str,
    ) -> bool:
        if entry_id is None or settlement_date is None or effective_ts is None:
            raise CorporateActionError("DIVIDEND_PLAN_INCOMPLETE", note)
        result = conn.execute(
            text(
                "INSERT INTO cash_ledger ("
                " entry_id, account_id, entry_type, amount_rub, currency, settlement_date,"
                " effective_ts, ref_fill_id, ref_cash_entry_id, corporate_action_id, note, trace_id"
                ") VALUES ("
                " :eid, :acc, 'DIVIDEND', :amt, 'RUB', :sd, :ets, NULL, :ref_eid, :caid, :note, :tid"
                ") ON CONFLICT (entry_id) DO NOTHING"
            ),
            {
                "eid": entry_id,
                "acc": account_id,
                "amt": amount_rub,
                "sd": settlement_date,
                "ets": effective_ts,
                "ref_eid": ref_cash_entry_id,
                "caid": corporate_action_id,
                "note": note,
                "tid": f"dividend-{corporate_action_id}"[:32],
            },
        )
        return result.rowcount == 1
