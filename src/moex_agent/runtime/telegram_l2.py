"""Telegram L2 human approval flow (whitelist user+chat, TTL 60 s, single-use nonce in PostgreSQL).

The bot NEVER bypasses EMS risk/WAL gates: a valid callback hands the nonce to an injected
``order_submitter`` (production: ``EmsOrderSubmitter`` wrapping ``EmsController.submit``), and
``EmsController`` performs the atomic server-time ``used_at`` consume via ``approval_consumer``
right before the broker RPC. Telegram validates whitelist of the actual presser
(``callback_query.from.id``) AND chat, re-checks the order hash against DB ``signals`` +
approved ``risk_decisions``, and enforces kill-switch / unresolved-reconcile gates.
Bot token is stored in ``SecretStr`` and never written to logs, audits or exception messages.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Self
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.enums import AssetType, OrderSide, PositionEffect
from moex_agent.core.messages import OrderIntent, RiskDecision
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.core.time import MSK, ensure_utc
from moex_agent.execution.ems import EmsController
from moex_agent.risk.approvals import compute_order_approval_hash
from moex_agent.risk.kernel import OrderIntentLineage, build_order_intent_submission

logger = logging.getLogger(__name__)

DEFAULT_RISK_WARNING_RU = (
    "ВНИМАНИЕ: биржевая торговля связана с риском частичной или полной потери вложенных средств. "
    "Одобрение L2 действует строго на одну заявку с указанными параметрами и сгорает по истечении TTL карточки. "
    "Перед нажатием сверьте инструмент, направление, количество лотов, цену и счёт. "
    "Отменить уже выставленную заявку одним нажатием этого кода нельзя."
)

CALLBACK_PREFIX = "l2:"
TELEGRAM_CALLBACK_TEXT_LIMIT = 200
TELEGRAM_MESSAGE_TEXT_LIMIT = 4096


class TelegramL2Error(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class TelegramL2Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed_user_ids: frozenset[int] = Field(min_length=1)
    allowed_chat_ids: frozenset[int] = Field(min_length=1)
    bot_token: SecretStr | None = None
    api_base_url: str = Field(default="https://api.telegram.org", pattern=r"^https://")
    risk_warning_ru: str = Field(default=DEFAULT_RISK_WARNING_RU, min_length=20)

    @model_validator(mode="after")
    def check_positive_users(self) -> Self:
        if any(uid <= 0 for uid in self.allowed_user_ids):
            raise ValueError("allowed_user_ids must contain positive Telegram user IDs")
        return self


class L2OrderCard(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    signal_id: UUID
    account_id: str = Field(min_length=1, max_length=128)
    instrument_uid: str = Field(min_length=1, max_length=128)
    ticker: str = Field(min_length=1, max_length=32)
    direction: Direction
    qty_lots: int = Field(ge=1)
    limit_price: Decimal = Field(gt=0)
    position_effect: PositionEffect = PositionEffect.OPEN
    order_side: OrderSide | None = None
    strategy_id: str | None = Field(default=None, max_length=64)
    class_code: str | None = Field(default=None, max_length=16)
    rationale_ru: str | None = Field(default=None, max_length=1500)
    stop_price: Decimal | None = Field(default=None, gt=0)
    ref_price: Decimal | None = Field(default=None, gt=0)
    horizon_seconds: int | None = Field(default=None, gt=0)

    def approval_hash(self) -> str:
        return compute_order_approval_hash(
            instrument_uid=self.instrument_uid,
            direction=self.direction,
            qty_lots=self.qty_lots,
            limit_price=self.limit_price,
            account_id=self.account_id,
            signal_id=self.signal_id,
        )


class IssuedL2Approval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    nonce: UUID
    user_id: int
    chat_id: int
    signal_id: UUID
    order_hash: str
    created_at: datetime
    expires_at: datetime
    card: L2OrderCard

    @property
    def callback_data(self) -> str:
        return encode_l2_callback(self.nonce)


class TelegramCallbackAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    callback_query_id: str
    text: str = Field(min_length=1, max_length=TELEGRAM_CALLBACK_TEXT_LIMIT)
    show_alert: bool = True
    chat_id: int | None = None
    message_id: int | None = None
    edit_text: str | None = None


CallbackSendFn = Callable[[TelegramCallbackAnswer], Awaitable[None]]
CardSendFn = Callable[[int, str, Mapping[str, Any]], Awaitable[None]]


class L2SubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    nonce: UUID
    user_id: int
    chat_id: int
    order_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    signal_id: UUID
    account_id: str = Field(min_length=1)


class L2SubmissionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    accepted_for_submission: bool
    outcome_code: str = Field(min_length=1)
    final_order_status: str | None = None
    intent_id: UUID | None = None
    detail_ru: str = ""


OrderSubmitter = Callable[[L2SubmissionRequest], Awaitable[L2SubmissionResult]]


class EmsOrderBundle(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    signal: Signal
    intent: OrderIntent
    decision: RiskDecision
    lineage: OrderIntentLineage | None = None

    @property
    def order_hash(self) -> str:
        return compute_order_approval_hash(
            instrument_uid=self.intent.instrument_uid,
            direction=self.signal.direction,
            qty_lots=self.intent.qty_lots,
            limit_price=self.intent.limit_price,
            account_id=self.intent.account_id,
            signal_id=self.signal.signal_id,
        )


OrderBundleResolver = Callable[[UUID, str], EmsOrderBundle | None]


class EmsOrderSubmitter:
    """Bridges validated Telegram callbacks into real ``EmsController.submit`` calls."""

    def __init__(self, ems: EmsController, resolver: OrderBundleResolver) -> None:
        self._ems = ems
        self._resolver = resolver

    async def __call__(self, request: L2SubmissionRequest) -> L2SubmissionResult:
        bundle = await asyncio.to_thread(self._resolver, request.signal_id, request.order_hash)
        if bundle is None:
            return L2SubmissionResult(
                accepted_for_submission=False,
                outcome_code="ORDER_BUNDLE_UNKNOWN",
                detail_ru="Параметры заявки для сигнала не найдены в памяти исполнителя.",
            )
        expected_hash = bundle.order_hash
        if (
            not hmac.compare_digest(expected_hash, request.order_hash)
            or bundle.signal.signal_id != request.signal_id
            or bundle.intent.account_id != request.account_id
        ):
            return L2SubmissionResult(
                accepted_for_submission=False,
                outcome_code="ORDER_BUNDLE_MISMATCH",
                detail_ru="Параметры заявки не совпадают с одобренным хешем.",
            )
        ems = EmsController(
            executor=self._ems.executor,
            wal_store=self._ems.wal_store,
            approval_consumer=self._ems.approval_consumer,
            clock=self._ems.clock,
            l2_identity=(request.user_id, request.chat_id),
        )
        res = await ems.submit(
            signal=bundle.signal,
            decision=bundle.decision,
            intent=bundle.intent,
            approval_nonce=request.nonce,
            lineage=bundle.lineage,
        )
        intent_id = bundle.intent.intent_id
        if res.outcome == "EXECUTED_PATH":
            return L2SubmissionResult(
                accepted_for_submission=True,
                outcome_code=res.outcome,
                final_order_status=res.final_status.value if res.final_status is not None else None,
                intent_id=intent_id,
            )
        return L2SubmissionResult(
            accepted_for_submission=False,
            outcome_code=res.outcome,
            intent_id=intent_id,
            detail_ru=(
                "Одноразовый код уже использован или истёк."
                if res.outcome == "L2_REJECTED"
                else "Заявка отклонена риск-контуром."
            ),
        )


def read_env_or_dotenv(name: str, *, dotenv_path: Path | None = None) -> str:
    """Read env var (or an explicitly given .env file) without ever logging its value."""
    val = os.environ.get(name, "").strip()
    if val:
        return val
    if dotenv_path is None or not dotenv_path.is_file():
        return ""
    try:
        lines = dotenv_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == name:
            cleaned = value.strip()
            if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
                cleaned = cleaned[1:-1]
            return cleaned
    return ""


def extract_telegram_chat_identities(
    updates: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Aggregate (user_id, chat_id) pairs from non-bot messages; message text is never included."""
    acc: dict[tuple[int, int], dict[str, Any]] = {}
    for upd in updates:
        if not isinstance(upd, Mapping):
            continue
        msg = upd.get("message")
        if not isinstance(msg, Mapping):
            continue
        chat = msg.get("chat")
        sender = msg.get("from")
        if not isinstance(chat, Mapping) or not isinstance(sender, Mapping):
            continue
        uid = sender.get("id")
        cid = chat.get("id")
        if isinstance(uid, bool) or isinstance(cid, bool):
            continue
        if not isinstance(uid, int) or not isinstance(cid, int) or uid <= 0:
            continue
        if sender.get("is_bot") is True:
            continue
        key = (uid, cid)
        entry = acc.get(key)
        if entry is None:
            username = sender.get("username")
            first_name = sender.get("first_name")
            chat_type = chat.get("type")
            entry = {
                "user_id": uid,
                "chat_id": cid,
                "chat_type": str(chat_type)[:32] if isinstance(chat_type, str) else "unknown",
                "username": str(username)[:64] if isinstance(username, str) else None,
                "first_name": str(first_name)[:128] if isinstance(first_name, str) else None,
                "messages_count": 0,
                "saw_start_command": False,
            }
            acc[key] = entry
        entry["messages_count"] = int(entry["messages_count"]) + 1
        text_body = msg.get("text")
        if isinstance(text_body, str) and text_body.strip().startswith("/start"):
            entry["saw_start_command"] = True
    return [acc[k] for k in sorted(acc.keys())]


def build_discovery_payload(identities: list[dict[str, Any]]) -> dict[str, Any]:
    if not identities:
        return {
            "found": [],
            "env_suggestion": None,
            "hint_ru": (
                "Сообщений от вас боту пока не видно. Откройте своего бота в Telegram, нажмите Start "
                "или отправьте любое сообщение и повторите команду через 2–3 секунды. "
                "Если у бота активен webhook, getUpdates не получает сообщения."
            ),
            "security_note_ru": (
                "Никому не сообщайте токен бота. Команда не выводит текст сообщений и не подтверждает "
                "updates на сервере Telegram (offset не передаётся)."
            ),
        }
    user_ids = sorted({int(item["user_id"]) for item in identities})
    chat_ids = sorted({int(item["chat_id"]) for item in identities})
    return {
        "found": identities,
        "env_suggestion": {
            "TELEGRAM_L2_ALLOWED_USER_IDS": ",".join(str(x) for x in user_ids),
            "TELEGRAM_L2_ALLOWED_CHAT_IDS": ",".join(str(x) for x in chat_ids),
        },
        "hint_ru": (
            "Сверьте username/first_name в found: оставьте в whitelist ТОЛЬКО свой user_id и нужный "
            "chat_id. Значения из env_suggestion можно вписать в .env после проверки."
        ),
        "security_note_ru": (
            "Токен бота не печатается. Чужие сообщения боту тоже попадают в getUpdates — не включайте "
            "незнакомые user_id/chat_id в белый список."
        ),
    }


def _resolve_order_bundle_from_db(
    engine: Engine,
    *,
    signal_id: UUID,
    order_hash: str,
    account_id: str,
) -> EmsOrderBundle | None:
    with engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    "SELECT s.signal_id, s.strategy_id, s.code_version, s.source, s.instrument_uid,"
                    " s.ticker, s.class_code, s.direction, s.horizon_seconds, s.generated_at,"
                    " s.data_asof, s.valid_until, s.ref_price, s.max_entry_price, s.min_entry_price,"
                    " s.risk_budget_rub, s.invalidation_price, s.invalidation_note, s.confidence,"
                    " s.evidence_refs, s.schema_version, i.asset_type,"
                    " rd.decision_id, rd.approved, rd.rule_codes, rd.qty_lots, rd.limit_price,"
                    " rd.position_effect, rd.limits_sha256, rd.state_hash, rd.kill_switch,"
                    " rd.autonomy, rd.decided_at, rd.trace_id,"
                    " COALESCE(("
                    "   SELECT SUM(pl.qty_lots_delta)::bigint FROM position_ledger pl"
                    "   WHERE pl.account_id = :acc AND pl.instrument_uid = s.instrument_uid"
                    " ), 0)::bigint AS position_lots,"
                    " clock_timestamp() AS db_now"
                    " FROM signals s"
                    " JOIN instruments i ON i.instrument_uid = s.instrument_uid"
                    " JOIN LATERAL ("
                    "   SELECT * FROM risk_decisions r"
                    "   WHERE r.signal_id = s.signal_id AND r.approved = TRUE"
                    "   ORDER BY r.decided_at DESC, r.ingested_at DESC LIMIT 1"
                    " ) rd ON TRUE"
                    " WHERE s.signal_id = :sid"
                ),
                {"sid": signal_id, "acc": account_id},
            )
            .mappings()
            .first()
        )
    if row is None:
        return None

    def _opt_dec(key: str) -> Decimal | None:
        v = row[key]
        return Decimal(str(v)) if v is not None else None

    evidence_raw = row["evidence_refs"]
    evidence_items: Sequence[Any] = (
        evidence_raw if isinstance(evidence_raw, list) else json.loads(str(evidence_raw))
    )
    rc_raw = row["rule_codes"]
    rc_items: Sequence[Any] = rc_raw if isinstance(rc_raw, list) else json.loads(str(rc_raw))

    signal = Signal(
        signal_id=UUID(str(row["signal_id"])),
        strategy_id=str(row["strategy_id"]),
        code_version=str(row["code_version"]),
        source=SignalSource(str(row["source"])),
        instrument_uid=str(row["instrument_uid"]),
        ticker=str(row["ticker"]),
        class_code=str(row["class_code"]),
        direction=Direction(str(row["direction"])),
        horizon_seconds=int(row["horizon_seconds"]),
        generated_at=ensure_utc(row["generated_at"]),
        data_asof=ensure_utc(row["data_asof"]),
        valid_until=ensure_utc(row["valid_until"]),
        ref_price=Decimal(str(row["ref_price"])),
        max_entry_price=_opt_dec("max_entry_price"),
        min_entry_price=_opt_dec("min_entry_price"),
        risk_budget_rub=Decimal(str(row["risk_budget_rub"])),
        invalidation_price=_opt_dec("invalidation_price"),
        invalidation_note=(
            str(row["invalidation_note"]) if row["invalidation_note"] is not None else None
        ),
        confidence=float(row["confidence"]) if row["confidence"] is not None else None,
        evidence_refs=[str(x) for x in evidence_items],
        schema_version=int(row["schema_version"]),
    )
    decision = RiskDecision(
        decision_id=UUID(str(row["decision_id"])),
        trace_id=str(row["trace_id"]),
        signal_id=signal.signal_id,
        approved=bool(row["approved"]),
        rule_codes=[str(x) for x in rc_items],
        qty_lots=int(row["qty_lots"]),
        limit_price=_opt_dec("limit_price"),
        position_effect=PositionEffect(str(row["position_effect"])),
        limits_sha256=str(row["limits_sha256"]),
        state_hash=str(row["state_hash"]),
        kill_switch=str(row["kill_switch"]),
        autonomy=str(row["autonomy"]),
        decided_at=ensure_utc(row["decided_at"]),
    )
    db_now = ensure_utc(row["db_now"])
    submission = build_order_intent_submission(
        signal,
        decision,
        account_id=account_id,
        asset_type=AssetType(str(row["asset_type"])),
        position_lots=int(row["position_lots"]),
    )
    intent = submission.intent
    if ensure_utc(intent.expires_at) <= db_now or ensure_utc(signal.valid_until) <= db_now:
        return None
    bundle = EmsOrderBundle(
        signal=signal,
        intent=intent,
        decision=decision,
        lineage=submission.lineage,
    )
    if not hmac.compare_digest(bundle.order_hash, order_hash):
        return None
    return bundle


def make_db_order_bundle_resolver(engine: Engine, *, account_id: str) -> OrderBundleResolver:
    """Restore EmsOrderBundle strictly from PostgreSQL (no in-memory order cache required)."""
    if not account_id.strip():
        raise ValueError("account_id must be non-empty for DB order bundle resolver")

    def resolve(signal_id: UUID, order_hash: str) -> EmsOrderBundle | None:
        try:
            return _resolve_order_bundle_from_db(
                engine,
                signal_id=signal_id,
                order_hash=order_hash,
                account_id=account_id,
            )
        except Exception as exc:
            logger.warning("db order bundle resolution refused: %s", type(exc).__name__)
            return None

    return resolve


def build_telegram_l2_service_for_ems(
    engine: Engine,
    config: TelegramL2Config,
    ems: EmsController,
    *,
    account_id: str,
) -> TelegramL2Service:
    """Wire TelegramL2Service to the caller's single EmsController and DB bundle resolver."""
    submitter = EmsOrderSubmitter(ems, make_db_order_bundle_resolver(engine, account_id=account_id))
    return TelegramL2Service(
        engine,
        config,
        submitter,
        default_account_id=account_id,
    )


def encode_l2_callback(nonce: UUID) -> str:
    data = f"{CALLBACK_PREFIX}{nonce.hex}"
    if len(data.encode("utf-8")) > 64:
        raise TelegramL2Error("L2_CALLBACK_DATA_TOO_LONG", "callback_data exceeds 64 bytes")
    return data


def decode_l2_callback(data: str) -> UUID:
    if not isinstance(data, str) or not data.startswith(CALLBACK_PREFIX):
        raise TelegramL2Error("L2_CALLBACK_DATA_INVALID", "unexpected callback_data prefix")
    hex_part = data[len(CALLBACK_PREFIX) :]
    if len(hex_part) != 32:
        raise TelegramL2Error("L2_CALLBACK_DATA_INVALID", "nonce hex must be 32 chars")
    try:
        return UUID(hex=hex_part)
    except ValueError as exc:
        raise TelegramL2Error("L2_CALLBACK_DATA_INVALID", "nonce hex invalid") from exc


_STRATEGY_LABELS_RU_L2: dict[str, str] = {
    "trio_trend_pullback_5m_v1": "1. Отскок в тренде (5m)",
    "trio_donchian_rvol_5m_v1": "2. Пробой Дончиана с объёмом (5m)",
    "trio_bb_rsi_reversion_5m_v1": "3. Возврат к среднему Боллинджер+RSI (5m)",
}


def _l2_operation_labels(card: L2OrderCard) -> tuple[str, str]:
    if card.order_side is not None:
        if card.order_side == OrderSide.BUY and card.position_effect == PositionEffect.CLOSE:
            return "ПОКУПКА", "ПОКУПКА — закрытие короткой позиции (покрытие шорта)"
        if card.order_side == OrderSide.BUY:
            return "ПОКУПКА", "ПОКУПКА — открытие длинной позиции (лонг)"
        if card.position_effect == PositionEffect.CLOSE:
            return "ПРОДАЖА", "ПРОДАЖА — закрытие длинной позиции"
        return "ПРОДАЖА", "ПРОДАЖА — открытие короткой позиции (шорт)"
    if card.position_effect == PositionEffect.CLOSE:
        if card.direction == Direction.SHORT:
            return "ПОКУПКА", "ПОКУПКА — закрытие короткой позиции (шорта)"
        return "ПРОДАЖА", "ПРОДАЖА — закрытие / сокращение открытой позиции"
    if card.direction == Direction.LONG:
        return "ПОКУПКА", "ПОКУПКА — открытие или увеличение длинной позиции"
    if card.direction == Direction.SHORT:
        return "ПРОДАЖА", "ПРОДАЖА — открытие короткой позиции (шорт, если разрешён риском)"
    return "ПРОДАЖА", "ПРОДАЖА — выход из позиции по сигналу стратегии"


def _horizon_text_ru(seconds: int) -> str:
    if seconds % 86400 == 0:
        return f"{seconds // 86400} торг. дн. ({seconds} сек)"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} ч ({seconds} сек)"
    if seconds % 60 == 0:
        return f"{seconds // 60} мин ({seconds} сек)"
    return f"{seconds} сек"


def build_l2_card_text(
    card: L2OrderCard,
    *,
    nonce: UUID,
    ttl_seconds: int,
    risk_warning_ru: str = DEFAULT_RISK_WARNING_RU,
) -> str:
    short_op, detail_op = _l2_operation_labels(card)
    limit_rule = "не выше" if short_op == "ПОКУПКА" else "не ниже"
    ticker_line = f"Тикер: {card.ticker}" + (
        f" (режим {card.class_code})" if card.class_code else ""
    )
    rationale = (card.rationale_ru or "").strip()
    if rationale.startswith("OPERATOR_L2_DRILL_"):
        rationale = (
            "Операторский тестовый прогон контура L2 (drill): техническая проверка доставки "
            "карточки и одноразового подтверждения человеком, а не торговая рекомендация стратегии."
        )
    if not rationale:
        rationale = (
            "Текстовое основание в сигнале не заполнено. Заявка сформирована правилом стратегии "
            "по указанной цене и прошла проверку риск-ядра; подтверждать только после самостоятельной проверки."
        )
    rationale = rationale[:650]

    lines = [
        f"ЗАЯВКА L2 — {short_op} (одноразовое подтверждение)",
        f"Операция: {detail_op}",
        ticker_line,
    ]
    if card.strategy_id is not None:
        strat_label = _STRATEGY_LABELS_RU_L2.get(card.strategy_id, "Количественная стратегия")
        lines.append(f"Стратегия: {strat_label}")
    lines.extend(
        [
            f"Объём: {card.qty_lots} лот(ов)",
            f"Лимит цены: {limit_rule} {format(card.limit_price, 'f')} ₽",
        ]
    )
    if card.ref_price is not None:
        lines.append(f"Цена опоры сигнала: {format(card.ref_price, 'f')} ₽")
    if card.stop_price is not None:
        lines.append(f"Уровень риск-выхода (инвалидация): {format(card.stop_price, 'f')} ₽")
    if card.horizon_seconds is not None:
        lines.append(f"Горизонт сценария: {_horizon_text_ru(card.horizon_seconds)}")
    lines.extend(
        [
            f"Счёт: {card.account_id}",
            "",
            "ОСНОВАНИЕ СДЕЛКИ:",
            rationale,
            "",
            f"Срок действия кода: {ttl_seconds} сек (по серверным часам БД). После истечения срока заявка НЕ отправляется.",
            risk_warning_ru,
            "",
            f"Диагностика: nonce {str(nonce)[:13]}… · хеш {card.approval_hash()[:16]}… · UID {card.instrument_uid}",
        ]
    )
    return "\n".join(lines)[:TELEGRAM_MESSAGE_TEXT_LIMIT]


CallbackStatus = Literal[
    "APPROVED_AND_SUBMITTED", "REJECTED", "CONSUMED_BUT_RISK_BLOCKED", "IGNORED"
]


class L2CallbackOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: CallbackStatus
    code: str
    message_ru: str
    nonce: UUID | None = None
    signal_id: UUID | None = None
    callback_query_id: str | None = None
    chat_id: int | None = None
    message_id: int | None = None
    final_order_status: str | None = None
    notified: bool = False


class _PreparedDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ok_to_submit: bool
    outcome: L2CallbackOutcome
    request: L2SubmissionRequest | None = None
    order_hash: str | None = None
    from_user_id: int | None = None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, int):
        return None
    return int(value)


def _as_str(value: Any, *, max_len: int = 256) -> str | None:
    if not isinstance(value, str) or not value or len(value) > max_len:
        return None
    return value


class TelegramL2Service:
    def __init__(
        self,
        engine: Engine,
        config: TelegramL2Config,
        order_submitter: OrderSubmitter,
        *,
        default_account_id: str | None = None,
    ) -> None:
        self._engine = engine
        self._config = config
        self._order_submitter = order_submitter
        self._default_account_id = default_account_id
        self._locks: dict[UUID, asyncio.Lock] = {}

    @property
    def config(self) -> TelegramL2Config:
        return self._config

    def _lock_for(self, nonce: UUID) -> asyncio.Lock:
        lock = self._locks.get(nonce)
        if lock is None:
            if len(self._locks) > 4096:
                for k in [k for k, v in self._locks.items() if not v.locked()][:1024]:
                    self._locks.pop(k, None)
            lock = asyncio.Lock()
            self._locks[nonce] = lock
        return lock

    async def issue_approval(
        self,
        *,
        card: L2OrderCard,
        user_id: int,
        chat_id: int,
        ttl_seconds: int = 180,
    ) -> IssuedL2Approval:
        return await asyncio.to_thread(self._issue_sync, card, user_id, chat_id, ttl_seconds)

    def _issue_sync(
        self, card: L2OrderCard, user_id: int, chat_id: int, ttl_seconds: int
    ) -> IssuedL2Approval:
        if user_id not in self._config.allowed_user_ids:
            raise TelegramL2Error("TG_USER_NOT_WHITELISTED", "user_id not in whitelist")
        if chat_id not in self._config.allowed_chat_ids:
            raise TelegramL2Error("TG_CHAT_NOT_WHITELISTED", "chat_id not in whitelist")
        if not (1 <= ttl_seconds <= 180):
            raise TelegramL2Error("APPROVAL_TTL_INVALID", "ttl_seconds must be within 1..180")
        order_hash = card.approval_hash()
        nonce = uuid4()
        with self._engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            sig = conn.execute(
                text("SELECT instrument_uid, direction FROM signals WHERE signal_id = :sid"),
                {"sid": card.signal_id},
            ).first()
            if sig is None:
                raise TelegramL2Error("L2_SIGNAL_NOT_FOUND", str(card.signal_id))
            if str(sig[0]) != card.instrument_uid or str(sig[1]) != card.direction.value:
                raise TelegramL2Error(
                    "L2_SIGNAL_MISMATCH", "card instrument/direction differs from stored signal"
                )
            row = conn.execute(
                text(
                    "INSERT INTO autonomy_approvals ("
                    " nonce, user_id, chat_id, order_hash, signal_id, created_at, expires_at"
                    ") VALUES ("
                    " :nonce, :uid, :cid, :oh, :sid,"
                    " statement_timestamp(),"
                    " statement_timestamp() + make_interval(secs => :ttl)"
                    ") RETURNING created_at, expires_at"
                ),
                {
                    "nonce": nonce,
                    "uid": user_id,
                    "cid": chat_id,
                    "oh": order_hash,
                    "sid": card.signal_id,
                    "ttl": ttl_seconds,
                },
            ).one()
            created_at, expires_at = row[0], row[1]
            if not isinstance(created_at, datetime) or not isinstance(expires_at, datetime):
                raise TelegramL2Error(
                    "L2_DB_TIMESTAMP_INVALID", "created_at/expires_at not datetime"
                )
            append_audit_sqlalchemy(
                conn,
                event_type="l2_approval_issued",
                actor="telegram-l2-service",
                trace_id=f"l2iss-{nonce.hex[:24]}",
                payload={
                    "nonce": str(nonce),
                    "user_id": user_id,
                    "chat_id": chat_id,
                    "signal_id": str(card.signal_id),
                    "order_hash": order_hash,
                    "ttl_seconds": ttl_seconds,
                },
                occurred_at=datetime.now(UTC),
            )
        return IssuedL2Approval(
            nonce=nonce,
            user_id=user_id,
            chat_id=chat_id,
            signal_id=card.signal_id,
            order_hash=order_hash,
            created_at=created_at.astimezone(UTC),
            expires_at=expires_at.astimezone(UTC),
            card=card,
        )

    async def issue_and_send(
        self,
        *,
        card: L2OrderCard,
        user_id: int,
        chat_id: int,
        send_card_fn: CardSendFn,
        ttl_seconds: int = 180,
        max_attempts: int = 3,
        retry_backoff_s: float = 0.5,
    ) -> IssuedL2Approval:
        issued = await self.issue_approval(
            card=card, user_id=user_id, chat_id=chat_id, ttl_seconds=ttl_seconds
        )
        text_body = build_l2_card_text(
            card,
            nonce=issued.nonce,
            ttl_seconds=ttl_seconds,
            risk_warning_ru=self._config.risk_warning_ru,
        )
        reply_markup = {
            "inline_keyboard": [
                [{"text": f"Подтвердить ({ttl_seconds} с)", "callback_data": issued.callback_data}]
            ]
        }
        attempts = max(1, min(5, int(max_attempts)))
        delivered = False
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                await send_card_fn(chat_id, text_body, reply_markup)
                delivered = True
                break
            except Exception as exc:
                last_exc = exc
                # Network/transport timeouts are retryable (same nonce -> idempotent on click).
                # Explicit API rejections (4xx) and generic caller errors are not retried by Telegram L2
                # unless generic exception (fail-safe: generic exceptions get bounded retries too).
                retryable = (
                    not isinstance(exc, TelegramL2Error) or exc.code == "TELEGRAM_API_HTTP_ERROR"
                )
                if not retryable or attempt >= attempts:
                    break
                if retry_backoff_s > 0:
                    await asyncio.sleep(retry_backoff_s)
        if not delivered:
            err_type = type(last_exc).__name__ if last_exc is not None else "Exception"
            await asyncio.to_thread(self._revoke_undelivered_sync, issued.nonce, err_type)
            raise TelegramL2Error("TELEGRAM_CARD_SEND_FAILED", err_type) from None
        return issued

    def _revoke_undelivered_sync(self, nonce: UUID, err_kind: str) -> None:
        with self._engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            conn.execute(
                text(
                    "UPDATE autonomy_approvals SET used_at = clock_timestamp()"
                    " WHERE nonce = :n AND used_at IS NULL"
                ),
                {"n": nonce},
            )
            append_audit_sqlalchemy(
                conn,
                event_type="l2_approval_revoked_send_failed",
                actor="telegram-l2-service",
                trace_id=f"l2rev-{nonce.hex[:24]}",
                payload={"nonce": str(nonce), "error_type": err_kind},
                occurred_at=datetime.now(UTC),
            )

    async def process_callback(
        self,
        update: Mapping[str, Any],
        *,
        account_id: str | None = None,
        expected_order_hash: str | None = None,
        send_fn: CallbackSendFn | None = None,
    ) -> L2CallbackOutcome:
        if not isinstance(update, Mapping) or not isinstance(update.get("callback_query"), Mapping):
            return L2CallbackOutcome(
                status="IGNORED",
                code="IGNORED_UPDATE_TYPE",
                message_ru="Тип update не является callback_query.",
            )
        cq = update["callback_query"]
        cq_id = _as_str(cq.get("id"), max_len=128) if isinstance(cq, Mapping) else None
        from_id = (
            _as_int(cq.get("from", {}).get("id")) if isinstance(cq.get("from"), Mapping) else None
        )
        msg = cq.get("message") if isinstance(cq, Mapping) else None
        chat_id = (
            _as_int(msg.get("chat", {}).get("id"))
            if isinstance(msg, Mapping) and isinstance(msg.get("chat"), Mapping)
            else None
        )
        message_id = _as_int(msg.get("message_id")) if isinstance(msg, Mapping) else None
        raw_data = _as_str(cq.get("data"), max_len=64) if isinstance(cq, Mapping) else None

        if cq_id is None or from_id is None or chat_id is None or raw_data is None:
            outcome = L2CallbackOutcome(
                status="REJECTED",
                code="L2_UPDATE_MALFORMED",
                message_ru="Некорректная структура callback_query.",
                callback_query_id=cq_id,
                chat_id=chat_id,
                message_id=message_id,
            )
            await asyncio.to_thread(
                self._audit_reject_sync, outcome, from_id, "L2_UPDATE_MALFORMED"
            )
            return await self._deliver(outcome, send_fn)

        try:
            nonce = decode_l2_callback(raw_data)
        except TelegramL2Error as exc:
            outcome = L2CallbackOutcome(
                status="REJECTED",
                code=exc.code,
                message_ru="Некорректный код кнопки одобрения.",
                callback_query_id=cq_id,
                chat_id=chat_id,
                message_id=message_id,
            )
            await asyncio.to_thread(self._audit_reject_sync, outcome, from_id, exc.code)
            return await self._deliver(outcome, send_fn)

        async with self._lock_for(nonce):
            prepared = await asyncio.to_thread(
                self._prepare_sync,
                nonce,
                from_id,
                chat_id,
                cq_id,
                message_id,
                account_id,
                expected_order_hash,
            )
            if not prepared.ok_to_submit or prepared.request is None:
                return await self._deliver(prepared.outcome, send_fn)

            submit_result = await self._order_submitter(prepared.request)
            outcome = await asyncio.to_thread(self._finalize_sync, prepared, submit_result)
            return await self._deliver(outcome, send_fn)

    def _prepare_sync(
        self,
        nonce: UUID,
        from_id: int,
        chat_id: int,
        cq_id: str,
        message_id: int | None,
        account_id: str | None,
        expected_order_hash: str | None,
    ) -> _PreparedDecision:
        with self._engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            db_now_val: Any = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
            db_now = db_now_val if isinstance(db_now_val, datetime) else None
            if db_now is None:
                raise TelegramL2Error("L2_DB_TIMESTAMP_INVALID", "clock_timestamp invalid")

            def reject(code: str, msg_ru: str, signal_id: UUID | None = None) -> _PreparedDecision:
                out = L2CallbackOutcome(
                    status="REJECTED",
                    code=code,
                    message_ru=msg_ru,
                    nonce=nonce,
                    signal_id=signal_id,
                    callback_query_id=cq_id,
                    chat_id=chat_id,
                    message_id=message_id,
                )
                self._write_audit(
                    conn,
                    event_type="l2_callback_rejected",
                    nonce=nonce,
                    code=code,
                    from_id=from_id,
                    chat_id=chat_id,
                    signal_id=signal_id,
                    occurred_at=db_now,
                )
                return _PreparedDecision(ok_to_submit=False, outcome=out)

            if from_id not in self._config.allowed_user_ids:
                return reject(
                    "TG_USER_NOT_WHITELISTED", "Доступ запрещён: user_id не в белом списке."
                )
            if chat_id not in self._config.allowed_chat_ids:
                return reject("TG_CHAT_NOT_WHITELISTED", "Доступ запрещён: чат не в белом списке.")

            row = conn.execute(
                text(
                    "SELECT user_id, chat_id, order_hash, signal_id, created_at, expires_at,"
                    " used_at FROM autonomy_approvals WHERE nonce = :nonce"
                ),
                {"nonce": nonce},
            ).first()
            if row is None:
                return reject("L2_NONCE_UNKNOWN", "Заявка с таким кодом не найдена.")

            rec_user = int(row[0])
            rec_chat = int(row[1])
            order_hash = str(row[2])
            signal_id = UUID(str(row[3]))
            created_at: datetime = row[4]
            expires_at: datetime = row[5]
            used_at: datetime | None = row[6]

            if rec_user != from_id:
                return reject(
                    "TG_USER_MISMATCH",
                    "Подтвердить заявку может только пользователь, которому она выдана.",
                    signal_id,
                )
            if rec_chat != chat_id:
                return reject("TG_CHAT_MISMATCH", "Код выдан для другого чата.", signal_id)

            acct = account_id if account_id is not None else self._default_account_id
            if acct is None:
                acct_row = conn.execute(
                    text(
                        "SELECT account_id FROM order_intents WHERE signal_id = :sid"
                        " ORDER BY intent_id LIMIT 1"
                    ),
                    {"sid": signal_id},
                ).first()
                if acct_row is not None:
                    acct = str(acct_row[0])
            if not acct:
                return reject("L2_ACCOUNT_UNKNOWN", "Не удалось определить счёт заявки.", signal_id)

            recomputed_row = conn.execute(
                text(
                    "SELECT s.instrument_uid, s.direction, rd.qty_lots, rd.limit_price"
                    " FROM signals s"
                    " JOIN LATERAL ("
                    "   SELECT qty_lots, limit_price FROM risk_decisions"
                    "   WHERE signal_id = s.signal_id AND approved = TRUE"
                    "   ORDER BY decided_at DESC, ingested_at DESC LIMIT 1"
                    " ) rd ON TRUE"
                    " WHERE s.signal_id = :sid"
                ),
                {"sid": signal_id},
            ).first()
            if recomputed_row is None:
                return reject(
                    "L2_NO_APPROVED_DECISION",
                    "Для сигнала нет одобренного риск-решения.",
                    signal_id,
                )
            recomputed = compute_order_approval_hash(
                instrument_uid=str(recomputed_row[0]),
                direction=Direction(str(recomputed_row[1])),
                qty_lots=int(recomputed_row[2]),
                limit_price=Decimal(str(recomputed_row[3])),
                account_id=acct,
                signal_id=signal_id,
            )
            if not hmac.compare_digest(recomputed, order_hash):
                return reject(
                    "APPROVAL_HASH_MISMATCH",
                    "Хеш заявки не совпадает с параметрами одобренного решения.",
                    signal_id,
                )
            if expected_order_hash is not None and not hmac.compare_digest(
                expected_order_hash, order_hash
            ):
                return reject(
                    "APPROVAL_HASH_MISMATCH",
                    "Хеш заявки не совпадает с ожидаемым хешем ордера.",
                    signal_id,
                )

            if used_at is not None:
                return reject(
                    "APPROVAL_ALREADY_USED",
                    "Этот одноразовый код уже использован. Повторная отправка запрещена.",
                    signal_id,
                )
            if db_now >= expires_at:
                return reject(
                    "APPROVAL_EXPIRED",
                    "Время действия кода истекло. Запросите новую карточку.",
                    signal_id,
                )
            if db_now < created_at:
                return reject(
                    "APPROVAL_NOT_YET_VALID",
                    "Время создания кода в будущем — проверьте синхронизацию часов.",
                    signal_id,
                )

            ks_row = conn.execute(text("SELECT mode FROM kill_switch_state WHERE id = 1")).first()
            ks_mode = str(ks_row[0]) if ks_row is not None else "MISSING"
            unresolved = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*)::bigint FROM reconcile_incidents"
                        " WHERE account_id = :acc AND status <> 'RESOLVED'"
                    ),
                    {"acc": acct},
                ).scalar_one()
            )
            risk_block_code: str | None = None
            if ks_mode != "NORMAL":
                risk_block_code = "KILL_SWITCH_NOT_NORMAL"
            elif unresolved > 0:
                risk_block_code = "RECONCILE_UNRESOLVED"

            if risk_block_code is not None:
                burn = conn.execute(
                    text(
                        "UPDATE autonomy_approvals SET used_at = clock_timestamp()"
                        " WHERE nonce = :nonce AND used_at IS NULL RETURNING nonce"
                    ),
                    {"nonce": nonce},
                ).first()
                out = L2CallbackOutcome(
                    status="CONSUMED_BUT_RISK_BLOCKED",
                    code=risk_block_code,
                    message_ru=(
                        "Отправка заблокирована риск-контуром (kill-switch или нерешённая сверка). "
                        "Одноразовый код аннулирован."
                        if burn is not None
                        else "Код уже аннулирован конкурентным запросом."
                    ),
                    nonce=nonce,
                    signal_id=signal_id,
                    callback_query_id=cq_id,
                    chat_id=chat_id,
                    message_id=message_id,
                )
                self._write_audit(
                    conn,
                    event_type="l2_consumed_but_risk_blocked",
                    nonce=nonce,
                    code=risk_block_code,
                    from_id=from_id,
                    chat_id=chat_id,
                    signal_id=signal_id,
                    occurred_at=db_now,
                )
                return _PreparedDecision(ok_to_submit=False, outcome=out, order_hash=order_hash)

            req = L2SubmissionRequest(
                nonce=nonce,
                user_id=from_id,
                chat_id=chat_id,
                order_hash=order_hash,
                signal_id=signal_id,
                account_id=acct,
            )
            ok_out = L2CallbackOutcome(
                status="APPROVED_AND_SUBMITTED",
                code="READY_FOR_EMS",
                message_ru="Проверки пройдены, передача в EMS.",
                nonce=nonce,
                signal_id=signal_id,
                callback_query_id=cq_id,
                chat_id=chat_id,
                message_id=message_id,
            )
            return _PreparedDecision(
                ok_to_submit=True,
                outcome=ok_out,
                request=req,
                order_hash=order_hash,
                from_user_id=from_id,
            )

    def _finalize_sync(
        self, prepared: _PreparedDecision, res: L2SubmissionResult
    ) -> L2CallbackOutcome:
        base = prepared.outcome
        nonce = base.nonce
        if nonce is None:
            raise TelegramL2Error("L2_INTERNAL_NONCE_MISSING", "prepared outcome has no nonce")
        with self._engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            row = conn.execute(
                text("SELECT used_at FROM autonomy_approvals WHERE nonce = :n"),
                {"n": nonce},
            ).first()
            consumed = row is not None and row[0] is not None

            if res.accepted_for_submission and consumed:
                if res.intent_id is not None:
                    conn.execute(
                        text(
                            "UPDATE autonomy_approvals SET consumed_by_intent_id = :iid"
                            " WHERE nonce = :n AND used_at IS NOT NULL"
                        ),
                        {"iid": res.intent_id, "n": nonce},
                    )
                self._write_audit(
                    conn,
                    event_type="l2_order_submitted",
                    nonce=nonce,
                    code=res.outcome_code,
                    from_id=prepared.from_user_id,
                    chat_id=base.chat_id,
                    signal_id=base.signal_id,
                    occurred_at=datetime.now(UTC),
                    extra={
                        "order_hash": prepared.order_hash,
                        "final_order_status": res.final_order_status,
                        "intent_id": str(res.intent_id) if res.intent_id else None,
                    },
                )
                status_text = res.final_order_status or "передан в OMS"
                return base.model_copy(
                    update={
                        "status": "APPROVED_AND_SUBMITTED",
                        "code": res.outcome_code,
                        "message_ru": (
                            f"Подтверждено. Заявка принята в контур исполнения (статус: {status_text})."
                        ),
                        "final_order_status": res.final_order_status,
                    }
                )

            if res.accepted_for_submission and not consumed:
                conn.execute(
                    text(
                        "UPDATE autonomy_approvals SET used_at = clock_timestamp()"
                        " WHERE nonce = :n AND used_at IS NULL"
                    ),
                    {"n": nonce},
                )
                self._write_audit(
                    conn,
                    event_type="l2_nonce_not_consumed_by_submitter",
                    nonce=nonce,
                    code="L2_NONCE_NOT_CONSUMED_BY_SUBMITTER",
                    from_id=prepared.from_user_id,
                    chat_id=base.chat_id,
                    signal_id=base.signal_id,
                    occurred_at=datetime.now(UTC),
                )
                return base.model_copy(
                    update={
                        "status": "REJECTED",
                        "code": "L2_NONCE_NOT_CONSUMED_BY_SUBMITTER",
                        "message_ru": (
                            "Исполнитель не подтвердил атомарное потребление кода. Код аннулирован."
                        ),
                    }
                )

            self._write_audit(
                conn,
                event_type=(
                    "l2_consumed_not_submitted" if consumed else "l2_order_rejected_after_callback"
                ),
                nonce=nonce,
                code=res.outcome_code,
                from_id=base.chat_id,
                chat_id=base.chat_id,
                signal_id=base.signal_id,
                occurred_at=datetime.now(UTC),
                extra={
                    "final_order_status": res.final_order_status,
                    "intent_id": str(res.intent_id) if res.intent_id else None,
                },
            )
            msg = res.detail_ru or (
                "Одноразовый код использован, но заявка не отправлена (риск/проверка)."
                if consumed
                else "Одобрение не принято: код уже использован или истёк."
            )
            return base.model_copy(
                update={
                    "status": "REJECTED",
                    "code": res.outcome_code,
                    "message_ru": msg,
                    "final_order_status": res.final_order_status,
                }
            )

    def _audit_reject_sync(
        self, outcome: L2CallbackOutcome, from_id: int | None, code: str
    ) -> None:
        with self._engine.begin() as conn:
            conn.execute(text("SET LOCAL synchronous_commit = on"))
            append_audit_sqlalchemy(
                conn,
                event_type="l2_callback_rejected",
                actor=f"tg-user:{from_id}" if from_id is not None else "tg-unknown",
                trace_id=(
                    f"l2rej-{outcome.nonce.hex[:16]}-{code[:20]}"
                    if outcome.nonce is not None
                    else f"l2rej-bad-{code[:20]}"
                ),
                payload={
                    "nonce": str(outcome.nonce) if outcome.nonce is not None else None,
                    "code": code,
                    "from_id": from_id,
                    "chat_id": outcome.chat_id,
                },
                occurred_at=datetime.now(UTC),
            )

    @staticmethod
    def _write_audit(
        conn: Any,
        *,
        event_type: str,
        nonce: UUID,
        code: str,
        from_id: int | None,
        chat_id: int | None,
        signal_id: UUID | None,
        occurred_at: datetime,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "nonce": str(nonce),
            "code": code,
            "user_id": from_id,
            "chat_id": chat_id,
            "signal_id": str(signal_id) if signal_id is not None else None,
        }
        if extra:
            payload.update(extra)
        append_audit_sqlalchemy(
            conn,
            event_type=event_type,
            actor="telegram-l2-service",
            trace_id=f"l2cb-{nonce.hex[:20]}-{code[:16]}",
            payload=payload,
            occurred_at=occurred_at,
        )

    async def _deliver(
        self, outcome: L2CallbackOutcome, send_fn: CallbackSendFn | None
    ) -> L2CallbackOutcome:
        if send_fn is None or outcome.callback_query_id is None:
            return outcome
        edit_text: str | None = None
        if outcome.chat_id is not None and outcome.message_id is not None:
            stamp = outcome.message_ru
            edit_text = (
                f"Статус одобрения L2 ({datetime.now(MSK).strftime('%H:%M:%S')} МСК):\n{stamp}\n"
                "Кнопка отключена (одноразовый код)."
            )
        answer = TelegramCallbackAnswer(
            callback_query_id=outcome.callback_query_id,
            text=outcome.message_ru[:TELEGRAM_CALLBACK_TEXT_LIMIT],
            show_alert=outcome.status != "APPROVED_AND_SUBMITTED",
            chat_id=outcome.chat_id,
            message_id=outcome.message_id,
            edit_text=edit_text,
        )
        try:
            await send_fn(answer)
        except Exception as exc:
            logger.warning("telegram callback answer delivery failed: %s", type(exc).__name__)
            return outcome.model_copy(update={"notified": False})
        return outcome.model_copy(update={"notified": True})


class TelegramBotApiClient:
    """Thin Telegram Bot API client over HTTPS with mandatory TLS verification and token masking."""

    def __init__(
        self,
        config: TelegramL2Config | None = None,
        *,
        bot_token: SecretStr | None = None,
        client: httpx.AsyncClient | None = None,
        sync_client: httpx.Client | None = None,
        api_base_url: str | None = None,
    ) -> None:
        token = (
            bot_token.get_secret_value()
            if bot_token is not None
            else (
                config.bot_token.get_secret_value()
                if config is not None and config.bot_token is not None
                else ""
            )
        )
        if not token.strip():
            raise TelegramL2Error(
                "TELEGRAM_BOT_TOKEN_REQUIRED",
                "Polling/HTTP sending requires a non-empty bot token; refusing to start without it.",
            )
        base_url = (
            api_base_url
            if api_base_url is not None
            else (config.api_base_url if config is not None else "https://api.telegram.org")
        )
        if not base_url.startswith("https://"):
            raise TelegramL2Error(
                "TELEGRAM_API_TLS_REQUIRED", "api_base_url must use https:// scheme"
            )
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._client = client if client is not None else httpx.AsyncClient(timeout=30.0)
        self._owns_client = client is None
        self._sync_client = sync_client
        self._owns_sync_client = False

    def __repr__(self) -> str:
        return f"{type(self).__name__}(base_url={self._base_url!r}, token=SecretStr('**********'))"

    def _mask(self, text_value: str) -> str:
        return text_value.replace(self._token, "***")

    def close_sync(self) -> None:
        if self._sync_client is not None and self._owns_sync_client:
            self._sync_client.close()
        self._sync_client = None
        self._owns_sync_client = False

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
        self.close_sync()

    def _handle_response(self, resp: httpx.Response) -> Any:
        try:
            body = resp.json()
        except ValueError:
            raise TelegramL2Error(
                "TELEGRAM_API_BAD_JSON", f"HTTP {resp.status_code} non-JSON response"
            ) from None
        if resp.status_code >= 400 or not isinstance(body, dict) or body.get("ok") is not True:
            desc = (
                str(body.get("description", f"HTTP {resp.status_code}"))
                if isinstance(body, dict)
                else "invalid response"
            )
            raise TelegramL2Error("TELEGRAM_API_REJECTED", self._mask(desc)[:300])
        return body.get("result")

    async def _call(
        self,
        method: str,
        payload: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> Any:
        url = f"{self._base_url}/bot{self._token}/{method}"
        try:
            if timeout_s is None:
                resp = await self._client.post(url, json=dict(payload))
            else:
                resp = await self._client.post(url, json=dict(payload), timeout=timeout_s)
        except httpx.HTTPError as exc:
            raise TelegramL2Error("TELEGRAM_API_HTTP_ERROR", self._mask(str(exc))[:300]) from None
        return self._handle_response(resp)

    def send_message_sync(self, chat_id: int, text_value: str) -> None:
        """Synchronous sendMessage for watchdog alert_fn (called from worker thread after commit)."""
        if self._sync_client is None:
            self._sync_client = httpx.Client(timeout=15.0)
            self._owns_sync_client = True
        url = f"{self._base_url}/bot{self._token}/sendMessage"
        try:
            resp = self._sync_client.post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": text_value[:TELEGRAM_MESSAGE_TEXT_LIMIT],
                },
            )
        except httpx.HTTPError as exc:
            raise TelegramL2Error("TELEGRAM_API_HTTP_ERROR", self._mask(str(exc))[:300]) from None
        self._handle_response(resp)

    async def send_message(self, chat_id: int, text_value: str) -> None:
        """Plain-text sendMessage without inline keyboard (safe for read-only risk alerts)."""
        if not isinstance(chat_id, int) or isinstance(chat_id, bool):
            raise TelegramL2Error("TELEGRAM_CHAT_ID_INVALID", "chat_id must be an int")
        cleaned = text_value.strip()
        if not cleaned:
            raise TelegramL2Error("TELEGRAM_TEXT_EMPTY", "text must be non-empty")
        await self._call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": cleaned[:TELEGRAM_MESSAGE_TEXT_LIMIT],
                "disable_web_page_preview": True,
            },
        )

    async def get_me(self) -> dict[str, Any]:
        """Bot API getMe — returns public bot identity (never includes token)."""
        result = await self._call("getMe", {})
        if not isinstance(result, dict):
            raise TelegramL2Error("TELEGRAM_GETME_INVALID", "getMe result must be an object")
        return {k: v for k, v in result.items() if k in ("id", "is_bot", "username", "first_name")}

    async def answer_callback(self, answer: TelegramCallbackAnswer) -> None:
        await self._call(
            "answerCallbackQuery",
            {
                "callback_query_id": answer.callback_query_id,
                "text": answer.text[:TELEGRAM_CALLBACK_TEXT_LIMIT],
                "show_alert": answer.show_alert,
            },
        )
        if (
            answer.edit_text is not None
            and answer.chat_id is not None
            and answer.message_id is not None
        ):
            await self._call(
                "editMessageText",
                {
                    "chat_id": answer.chat_id,
                    "message_id": answer.message_id,
                    "text": answer.edit_text[:TELEGRAM_MESSAGE_TEXT_LIMIT],
                    "reply_markup": {"inline_keyboard": []},
                },
            )

    async def send_card(
        self,
        chat_id: int,
        text_value: str,
        reply_markup: Mapping[str, Any],
        *,
        timeout_s: float = 8.0,
    ) -> None:
        await self._call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text_value[:TELEGRAM_MESSAGE_TEXT_LIMIT],
                "reply_markup": dict(reply_markup),
            },
            timeout_s=timeout_s,
        )

    async def get_updates(
        self, *, offset: int | None = None, timeout_s: int = 25
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout_s,
            "allowed_updates": ["callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        result = await self._call("getUpdates", payload)
        if not isinstance(result, list):
            raise TelegramL2Error("TELEGRAM_UPDATES_INVALID", "getUpdates result must be a list")
        return [item for item in result if isinstance(item, dict)]

    async def get_updates_for_discovery(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch message updates WITHOUT offset confirmation (never consumes updates server-side).

        Explicit allowed_updates is required because Telegram persists the previous
        allowed_updates filter server-side when the field is omitted.
        """
        payload: dict[str, Any] = {
            "limit": max(1, min(int(limit), 100)),
            "timeout": 0,
            "allowed_updates": ["message", "callback_query"],
        }
        result = await self._call("getUpdates", payload)
        if not isinstance(result, list):
            raise TelegramL2Error("TELEGRAM_UPDATES_INVALID", "getUpdates result must be a list")
        return [item for item in result if isinstance(item, dict)]


def start_telegram_l2_poller_task(
    service: TelegramL2Service,
    client: TelegramBotApiClient,
    *,
    account_id: str,
    stop_event: asyncio.Event,
    poll_timeout_s: int = 25,
) -> asyncio.Task[None]:
    """Start the Telegram L2 poller inside the caller's process (same EmsController, no 2nd writer)."""
    poller = TelegramL2Poller(client, service, account_id=account_id)
    return asyncio.create_task(
        poller.run_forever(stop_event, poll_timeout_s=poll_timeout_s),
        name="telegram-l2-poller",
    )


class TelegramL2Poller:
    """Long-polling loop over ``getUpdates`` restricted to ``callback_query`` updates."""

    def __init__(
        self,
        client: TelegramBotApiClient,
        service: TelegramL2Service,
        *,
        account_id: str | None = None,
    ) -> None:
        self._client = client
        self._service = service
        self._account_id = account_id

    async def run_once(self, offset: int | None = None, *, poll_timeout_s: int = 25) -> int | None:
        updates = await self._client.get_updates(offset=offset, timeout_s=poll_timeout_s)
        next_offset = offset
        for upd in updates:
            upd_id = upd.get("update_id")
            if isinstance(upd_id, int) and not isinstance(upd_id, bool):
                next_offset = upd_id + 1
            await self._service.process_callback(
                upd, account_id=self._account_id, send_fn=self._client.answer_callback
            )
        return next_offset

    async def run_forever(self, stop_event: asyncio.Event, *, poll_timeout_s: int = 25) -> None:
        offset: int | None = None
        while not stop_event.is_set():
            try:
                offset = await self.run_once(offset, poll_timeout_s=poll_timeout_s)
                await asyncio.sleep(0)
            except TelegramL2Error as exc:
                logger.warning("telegram polling error (%s); backing off", exc.code)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=3.0)
                except TimeoutError:
                    continue
            except Exception as exc:
                logger.warning(
                    "telegram poller unexpected error (%s); backing off", type(exc).__name__
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=3.0)
                except TimeoutError:
                    continue
