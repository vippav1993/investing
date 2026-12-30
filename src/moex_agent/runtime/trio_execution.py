"""Execution glue for the 3-strategy top-100 sandbox trio (ADR-0023).

- Multi-account Telegram L2 service + EMS submitter over ONE Telegram getUpdates poller.
- L2 card dispatcher for OPEN (LONG/SHORT) and CLOSE (FLAT/opposite) signals with side-accurate
  labels and anti-spam rate limiting (max 1 card/strategy/min, max 3 cards/min globally).
- ProtectiveStopMonitor: automatic risk-reducing stop-loss CLOSE orders via RiskKernel -> EMS -> WAL
  (never OPEN, never LLM_AGENT, never impersonating a human L2 click, sandbox only).
- UnfilledOrderSweeper: cancels stale resting DAY limit orders via EMS after TTL.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

from moex_agent.core.audit_store import append_audit_sqlalchemy
from moex_agent.core.determinism import deterministic_uuid
from moex_agent.core.enums import (
    AssetType,
    AutonomyLevel,
    OrderSide,
    OrderStatus,
    OrderTypeKind,
    PositionEffect,
    PriceKind,
    TimeInForceKind,
)
from moex_agent.core.messages import OrderIntent, QuoteEvent, RiskDecision
from moex_agent.core.signal import Direction, Signal, SignalSource
from moex_agent.core.time import ClockPort, ensure_utc
from moex_agent.execution.ems import EmsController
from moex_agent.risk.kernel import (
    InstrumentRiskSpec,
    PortfolioRiskState,
    PreTradeContext,
    RiskKernel,
    build_order_intent_submission,
    side_and_effect,
)
from moex_agent.risk.kill_switch import compute_max_closing_lots
from moex_agent.risk.limits import RiskLimits
from moex_agent.runtime.outbox import OutboxMessage
from moex_agent.runtime.paper_daemon import L2DispatchStats
from moex_agent.runtime.strategy_service import (
    DECISION_OUTBOX_TOPIC,
    _ks_snapshot_from_row,
)
from moex_agent.runtime.telegram_l2 import (
    CallbackSendFn,
    EmsOrderSubmitter,
    L2CallbackOutcome,
    L2OrderCard,
    L2SubmissionRequest,
    L2SubmissionResult,
    OrderSubmitter,
    TelegramBotApiClient,
    TelegramL2Config,
    TelegramL2Error,
    TelegramL2Service,
    decode_l2_callback,
)

logger = logging.getLogger(__name__)

AUTO_STOP_ACTOR = "system:protective-stop-monitor"
AUTO_STOP_AUDIT_EVENT = "auto_protective_stop_executed"
AUTO_STOP_CODE_VERSION = "autostop-trio-v1"


class _ContextRestorer(Protocol):
    def restore_order_context(
        self,
        *,
        order_uuid: UUID,
        intent: OrderIntent,
        exchange_order_id: str | None = None,
    ) -> None: ...


class L2CardRateLimiter:
    """Sliding-window limiter on monotonic time: per-strategy and global caps."""

    def __init__(
        self,
        *,
        max_per_strategy: int = 1,
        max_global: int = 3,
        window_seconds: float = 60.0,
    ) -> None:
        if max_per_strategy < 1 or max_global < 1 or window_seconds <= 0:
            raise ValueError("rate limiter parameters must be positive")
        self.max_per_strategy = max_per_strategy
        self.max_global = max_global
        self.window_seconds = float(window_seconds)
        self._per_strategy: dict[str, list[float]] = {}
        self._global: list[float] = []

    def allow(self, strategy_id: str, now_mono: float | None = None) -> bool:
        t = time.monotonic() if now_mono is None else float(now_mono)
        cutoff = t - self.window_seconds
        self._global = [x for x in self._global if x > cutoff]
        hist = [x for x in self._per_strategy.get(strategy_id, []) if x > cutoff]
        self._per_strategy[strategy_id] = hist
        if len(self._global) >= self.max_global or len(hist) >= self.max_per_strategy:
            return False
        hist.append(t)
        self._global.append(t)
        return True

    def release(self, strategy_id: str) -> None:
        """Refund the most recent allow() token (used only when card was NOT delivered and nonce revoked)."""
        hist = self._per_strategy.get(strategy_id)
        if not hist:
            return
        last_t = hist.pop()
        for i in range(len(self._global) - 1, -1, -1):
            if self._global[i] == last_t:
                self._global.pop(i)
                break


def build_trio_l2_card_handler(
    engine: Engine,
    telegram_service: TelegramL2Service,
    bot_client: TelegramBotApiClient,
    *,
    strategy_to_account: Mapping[str, str],
    recipients: Sequence[tuple[int, int]],
    rate_limiter: L2CardRateLimiter | None = None,
    ttl_seconds: int = 180,
    accepting: Callable[[], bool] | None = None,
) -> tuple[Callable[[OutboxMessage], Coroutine[Any, Any, None]], L2DispatchStats, dict[str, int]]:
    if not recipients:
        raise ValueError("at least one L2 recipient is required")
    if not (1 <= ttl_seconds <= 180):
        raise ValueError("ttl_seconds must be within 1..180")
    acc_by_strategy = dict(strategy_to_account)
    stats = L2DispatchStats()
    extra: dict[str, int] = {
        "skipped_rate_limited": 0,
        "skipped_position_changed": 0,
        "skipped_unknown_strategy": 0,
    }

    def _position_lots_sync(account_id: str, uid: str) -> int:
        with engine.connect() as conn:
            val: Any = conn.execute(
                text(
                    "SELECT COALESCE(SUM(qty_lots_delta), 0)::bigint FROM position_ledger"
                    " WHERE account_id = :acc AND instrument_uid = :uid"
                ),
                {"acc": account_id, "uid": uid},
            ).scalar_one()
        return int(val)

    async def _already_issued(signal_id: Any, order_hash: str, user_id: int, chat_id: int) -> bool:
        def _q() -> bool:
            with engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT 1 FROM autonomy_approvals"
                        " WHERE signal_id = :sid AND order_hash = :oh"
                        " AND user_id = :uid AND chat_id = :cid LIMIT 1"
                    ),
                    {"sid": signal_id, "oh": order_hash, "uid": user_id, "cid": chat_id},
                ).first()
            return row is not None

        return await asyncio.to_thread(_q)

    async def handler(msg: OutboxMessage) -> None:
        if msg.topic != DECISION_OUTBOX_TOPIC:
            return
        if accepting is not None and not accepting():
            return
        try:
            signal = Signal.model_validate(msg.payload["signal"])
            decision = RiskDecision.model_validate(msg.payload["decision"])
        except (KeyError, ValidationError) as exc:
            stats.invalid_payload += 1
            logger.warning("trio l2 outbox payload invalid: %s", type(exc).__name__)
            return

        account_id = acc_by_strategy.get(signal.strategy_id)
        if account_id is None:
            extra["skipped_unknown_strategy"] += 1
            return
        if (
            not decision.approved
            or decision.autonomy != AutonomyLevel.L2
            or decision.limit_price is None
            or decision.qty_lots < 1
        ):
            stats.skipped_not_executable += 1
            return
        if ensure_utc(signal.valid_until) <= datetime.now(UTC):
            stats.skipped_expired += 1
            return

        position_lots = await asyncio.to_thread(
            _position_lots_sync, account_id, signal.instrument_uid
        )
        side, effect = side_and_effect(signal, position_lots)
        if effect != decision.position_effect or (
            effect == PositionEffect.CLOSE and position_lots == 0
        ):
            extra["skipped_position_changed"] += 1
            return

        card = L2OrderCard(
            signal_id=signal.signal_id,
            account_id=account_id,
            instrument_uid=signal.instrument_uid,
            ticker=signal.ticker,
            direction=signal.direction,
            qty_lots=decision.qty_lots,
            limit_price=decision.limit_price,
            position_effect=effect,
            order_side=side,
            strategy_id=signal.strategy_id,
            class_code=signal.class_code,
            rationale_ru=signal.invalidation_note,
            stop_price=signal.invalidation_price,
            ref_price=signal.ref_price,
            horizon_seconds=signal.horizon_seconds,
        )
        for user_id, chat_id in recipients:
            cfg = telegram_service.config
            if user_id not in cfg.allowed_user_ids or chat_id not in cfg.allowed_chat_ids:
                stats.skipped_whitelist += 1
                continue
            if await _already_issued(signal.signal_id, card.approval_hash(), user_id, chat_id):
                stats.skipped_duplicate += 1
                continue
            if rate_limiter is not None and not rate_limiter.allow(signal.strategy_id):
                extra["skipped_rate_limited"] += 1
                continue
            try:
                await telegram_service.issue_and_send(
                    card=card,
                    user_id=user_id,
                    chat_id=chat_id,
                    send_card_fn=bot_client.send_card,
                    ttl_seconds=ttl_seconds,
                )
                stats.cards_sent += 1
            except TelegramL2Error as exc:
                if rate_limiter is not None:
                    rate_limiter.release(signal.strategy_id)
                    extra["rate_limit_released_on_failed_delivery"] = (
                        extra.get("rate_limit_released_on_failed_delivery", 0) + 1
                    )
                stats.cards_send_failed += 1
                logger.warning(
                    "trio l2 card delivery failed (%s); nonce revoked if created", exc.code
                )

    return handler, stats, extra


class MultiAccountEmsOrderSubmitter:
    """Routes L2 submissions strictly to one of the configured per-account EmsOrderSubmitters."""

    def __init__(
        self,
        submitters_by_account: Mapping[str, EmsOrderSubmitter],
        *,
        can_submit: Callable[[], bool] | None = None,
    ) -> None:
        if not submitters_by_account:
            raise ValueError("at least one account submitter is required")
        self._submitters = dict(submitters_by_account)
        self._can_submit = can_submit

    async def __call__(self, request: L2SubmissionRequest) -> L2SubmissionResult:
        if self._can_submit is not None and not self._can_submit():
            return L2SubmissionResult(
                accepted_for_submission=False,
                outcome_code="CONTOUR_STOPPING",
                detail_ru=(
                    "Контур останавливается: заявка НЕ отправлена брокеру и новый ордер не создан. "
                    "Позиция остаётся в исходном состоянии — после перезапуска контура нажмите кнопку "
                    "на новой L2-карточке."
                ),
            )
        sub = self._submitters.get(request.account_id)
        if sub is None:
            return L2SubmissionResult(
                accepted_for_submission=False,
                outcome_code="ACCOUNT_NOT_IN_TRIO",
                detail_ru="Счёт заявки не входит в список разрешённых sandbox-счетов трёх стратегий.",
            )
        return await sub(request)


class MultiAccountTelegramL2Service(TelegramL2Service):
    """TelegramL2Service resolving target account from nonce -> signal -> strategy_id -> account_id."""

    def __init__(
        self,
        engine: Engine,
        config: TelegramL2Config,
        order_submitter: OrderSubmitter,
        *,
        strategy_to_account: Mapping[str, str],
    ) -> None:
        super().__init__(engine, config, order_submitter, default_account_id=None)
        accs = list(strategy_to_account.values())
        if not strategy_to_account or len(set(accs)) != len(accs):
            raise ValueError("strategy_to_account must be non-empty with unique account_ids")
        self._strategy_to_account = dict(strategy_to_account)

    def _account_for_nonce_sync(self, nonce: UUID) -> str | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT s.strategy_id FROM autonomy_approvals a"
                    " JOIN signals s ON s.signal_id = a.signal_id WHERE a.nonce = :n"
                ),
                {"n": nonce},
            ).first()
        if row is None:
            return None
        return self._strategy_to_account.get(str(row[0]))

    async def process_callback(
        self,
        update: Mapping[str, Any],
        *,
        account_id: str | None = None,
        expected_order_hash: str | None = None,
        send_fn: CallbackSendFn | None = None,
    ) -> L2CallbackOutcome:
        resolved = account_id
        if resolved is None and isinstance(update, Mapping):
            cq = update.get("callback_query")
            raw = cq.get("data") if isinstance(cq, Mapping) else None
            if isinstance(raw, str):
                try:
                    nonce = decode_l2_callback(raw)
                except TelegramL2Error:
                    nonce = None
                if nonce is not None:
                    resolved = await asyncio.to_thread(self._account_for_nonce_sync, nonce)
        return await super().process_callback(
            update,
            account_id=resolved,
            expected_order_hash=expected_order_hash,
            send_fn=send_fn,
        )


class StopMonitorStats(BaseModel):
    model_config = ConfigDict(extra="forbid")

    positions_seen: int = 0
    stops_triggered: int = 0
    risk_rejected: int = 0
    orders_submitted: int = 0
    submit_errors: int = 0
    missing_stop_alerts: int = 0


class ProtectiveStopMonitor:
    """Watches open positions on ONE sandbox strategy account and auto-closes breached stops via EMS."""

    def __init__(
        self,
        engine: Engine,
        *,
        account_id: str,
        strategy_id: str,
        limits: RiskLimits,
        instruments: Mapping[str, InstrumentRiskSpec],
        ems: EmsController,
        clock: ClockPort,
        quotes_provider: Callable[[str], QuoteEvent | None],
        bot_client: TelegramBotApiClient | None,
        chat_ids: Sequence[int],
        kernel: RiskKernel | None = None,
        timeframe: str = "5m",
        poll_interval_seconds: float = 2.0,
        submit_cooldown_seconds: float = 8.0,
        ticker_for: Mapping[str, tuple[str, str]] | None = None,
    ) -> None:
        if not account_id or not strategy_id:
            raise ValueError("account_id and strategy_id required")
        if poll_interval_seconds <= 0 or submit_cooldown_seconds < 0:
            raise ValueError("invalid monitor intervals")
        self.engine = engine
        self.account_id = account_id
        self.strategy_id = strategy_id
        self.limits = limits
        self.instruments = dict(instruments)
        self.ems = ems
        self.clock = clock
        self.quotes_provider = quotes_provider
        self.bot_client = bot_client
        self.chat_ids = list(chat_ids)
        self.kernel = kernel if kernel is not None else RiskKernel(limits)
        self.timeframe = timeframe
        self.poll_interval_seconds = poll_interval_seconds
        self.submit_cooldown_seconds = submit_cooldown_seconds
        self._meta = dict(ticker_for) if ticker_for is not None else {}
        self.stats = StopMonitorStats()
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_submit_mono: dict[str, int] = {}
        self._last_fail_alert_mono: dict[str, int] = {}
        self._alerted_missing_stop: set[str] = set()
        self._attempt_counter = 0

    def _lock_for(self, uid: str) -> asyncio.Lock:
        lock = self._locks.get(uid)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[uid] = lock
        return lock

    def _meta_for(self, uid: str) -> tuple[str, str]:
        if uid in self._meta:
            return self._meta[uid]
        with self.engine.connect() as conn:
            row = conn.execute(
                text("SELECT ticker, class_code FROM instruments WHERE instrument_uid = :u"),
                {"u": uid},
            ).first()
        if row is None:
            return ("UNKNOWN", "TQBR")
        pair = (str(row[0]), str(row[1]))
        self._meta[uid] = pair
        return pair

    def _load_positions_and_stops_sync(self) -> list[dict[str, Any]]:
        base_sql = (
            "SELECT instrument_uid, trade_ts, qty_lots_delta FROM position_ledger"
            " WHERE account_id = :acc AND entry_type = 'TRADE'"
        )
        with self.engine.connect() as conn:
            pos_rows = conn.execute(
                text(
                    "SELECT instrument_uid, COALESCE(SUM(qty_lots_delta), 0)::bigint AS qty"
                    " FROM position_ledger WHERE account_id = :acc GROUP BY instrument_uid"
                    " HAVING COALESCE(SUM(qty_lots_delta), 0) <> 0"
                ),
                {"acc": self.account_id},
            ).fetchall()
            if not pos_rows:
                return []
            uids = [str(r[0]) for r in pos_rows]
            tr_stmt = text(
                base_sql + " AND instrument_uid IN :uids ORDER BY trade_ts ASC"
            ).bindparams(bindparam("uids", expanding=True))
            tr_rows = conn.execute(tr_stmt, {"acc": self.account_id, "uids": uids}).fetchall()

            episode_starts: dict[str, datetime | None] = {}
            for uid in uids:
                net = 0
                opened: datetime | None = None
                for row_t in tr_rows:
                    if str(row_t[0]) != uid:
                        continue
                    ts_raw = row_t[1]
                    if not isinstance(ts_raw, datetime):
                        continue
                    prev = net
                    net += int(str(row_t[2]))
                    ts_utc = ensure_utc(ts_raw.astimezone(UTC))
                    if net == 0:
                        opened = None
                    elif prev == 0 or (prev > 0) != (net > 0):
                        opened = ts_utc
                episode_starts[uid] = opened if net != 0 else None

            out: list[dict[str, Any]] = []
            for r in pos_rows:
                uid = str(r[0])
                qty = int(r[1])
                ep = episode_starts.get(uid)
                stop_row = None
                if ep is not None:
                    stop_row = conn.execute(
                        text(
                            "SELECT s.invalidation_price, s.direction, s.signal_id"
                            " FROM order_intents oi JOIN signals s ON s.signal_id = oi.signal_id"
                            " JOIN orders o ON o.intent_id = o.intent_id"
                            " WHERE oi.account_id = :acc AND oi.instrument_uid = :uid"
                            " AND oi.position_effect = 'OPEN' AND o.filled_qty_lots > 0"
                            " AND oi.created_at >= :from_ts AND s.invalidation_price IS NOT NULL"
                            " ORDER BY oi.created_at ASC LIMIT 1"
                        ),
                        {
                            "acc": self.account_id,
                            "uid": uid,
                            "from_ts": ep - timedelta(minutes=2),
                        },
                    ).first()
                last_bar = conn.execute(
                    text(
                        "SELECT close FROM bars WHERE instrument_uid = :uid AND timeframe = :tf"
                        " ORDER BY end_ts DESC LIMIT 1"
                    ),
                    {"uid": uid, "tf": self.timeframe},
                ).scalar_one_or_none()
                tkr, cc = self._meta_for(uid)
                out.append(
                    {
                        "uid": uid,
                        "ticker": tkr,
                        "class_code": cc,
                        "qty_lots": qty,
                        "opened_at": ep,
                        "stop_price": (
                            Decimal(str(stop_row[0]))
                            if stop_row is not None and stop_row[0] is not None
                            else None
                        ),
                        "last_bar_close": (
                            Decimal(str(last_bar)) if last_bar is not None else None
                        ),
                    }
                )
            return out

    async def _send_telegram_safe(self, text_ru: str) -> None:
        if self.bot_client is None or not self.chat_ids:
            return
        for cid in self.chat_ids[:2]:
            try:
                await self.bot_client.send_message(cid, text_ru)
            except Exception as exc:
                logger.warning("auto-stop telegram message failed: %s", type(exc).__name__)

    def _write_stop_audit_sync(self, payload: dict[str, Any], occurred_at: datetime) -> None:
        with self.engine.begin() as conn:
            append_audit_sqlalchemy(
                conn,
                event_type=AUTO_STOP_AUDIT_EVENT,
                actor=AUTO_STOP_ACTOR,
                trace_id=f"autostop-{payload['intent_id'].replace('-', '')[:24]}",
                payload=payload,
                occurred_at=occurred_at,
            )

    def _position_and_pending_sync(self, uid: str) -> tuple[int, int]:
        with self.engine.connect() as conn:
            pos = int(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(qty_lots_delta), 0)::bigint FROM position_ledger"
                        " WHERE account_id = :acc AND instrument_uid = :uid"
                    ),
                    {"acc": self.account_id, "uid": uid},
                ).scalar_one()
            )
            pending = int(
                conn.execute(
                    text(
                        "SELECT COALESCE(SUM(qty_lots - filled_qty_lots), 0)::bigint FROM orders"
                        " WHERE account_id = :acc AND instrument_uid = :uid"
                        " AND position_effect = 'CLOSE'"
                        " AND status IN ('SENT','ACKED','PARTIALLY_FILLED','REPLACING')"
                    ),
                    {"acc": self.account_id, "uid": uid},
                ).scalar_one()
            )
        return pos, pending

    def _portfolio_for_kernel_blocking(self) -> PortfolioRiskState:
        with self.engine.connect() as conn:
            pos_rows = conn.execute(
                text(
                    "SELECT instrument_uid, COALESCE(SUM(qty_lots_delta), 0)::bigint FROM position_ledger"
                    " WHERE account_id = :acc GROUP BY instrument_uid"
                    " HAVING COALESCE(SUM(qty_lots_delta), 0) <> 0"
                ),
                {"acc": self.account_id},
            ).fetchall()
            pos = {str(r[0]): int(r[1]) for r in pos_rows}
            cash = Decimal(
                str(
                    conn.execute(
                        text(
                            "SELECT COALESCE(SUM(amount_rub), 0) FROM cash_ledger WHERE account_id = :acc"
                        ),
                        {"acc": self.account_id},
                    ).scalar_one()
                )
            )
            reserved = Decimal(
                str(
                    conn.execute(
                        text(
                            "SELECT COALESCE(SUM(cr.amount_rub), 0) FROM cash_reservations cr"
                            " JOIN orders o ON o.order_uuid = cr.order_uuid"
                            " WHERE cr.account_id = :acc AND cr.status = 'ACTIVE'"
                            " AND o.status NOT IN ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED')"
                        ),
                        {"acc": self.account_id},
                    ).scalar_one()
                )
            )
            open_inc = int(
                conn.execute(
                    text(
                        "SELECT count(*)::bigint FROM reconcile_incidents"
                        " WHERE account_id = :acc AND status <> 'RESOLVED'"
                    ),
                    {"acc": self.account_id},
                ).scalar_one()
            )
            ks_row = (
                conn.execute(text("SELECT * FROM kill_switch_state WHERE id = 1")).mappings().one()
            )
        ks = _ks_snapshot_from_row(dict(ks_row))
        nav = max(Decimal("100000"), cash)
        return PortfolioRiskState(
            nav_rub=nav,
            unit_nav=Decimal("1"),
            high_watermark_unit_nav=Decimal("1"),
            day_start_unit_nav=Decimal("1"),
            settled_cash_rub=max(Decimal("0"), cash),
            active_reservation_rub=max(Decimal("0"), reserved),
            gross_exposure_rub=Decimal("0"),
            positions_lots=pos,
            pending_close_lots={},
            last_signal_at={},
            kill_switch=ks,
            reconcile_clean=(open_inc == 0),
        )

    async def evaluate_ticker_once(self, item: dict[str, Any]) -> bool:
        """Evaluate one position snapshot; returns True iff an auto-stop order was submitted."""
        uid = str(item["uid"])
        async with self._lock_for(uid):
            now = ensure_utc(self.clock.now())
            mono_now = self.clock.monotonic_ns()
            last_sub = self._last_submit_mono.get(uid, 0)
            if last_sub and (mono_now - last_sub) / 1_000_000_000.0 < self.submit_cooldown_seconds:
                return False

            pos_now, pending_close = await asyncio.to_thread(self._position_and_pending_sync, uid)
            if pos_now == 0:
                return False

            stop_price = item["stop_price"]
            if stop_price is None or stop_price <= 0:
                if uid not in self._alerted_missing_stop:
                    self._alerted_missing_stop.add(uid)
                    self.stats.missing_stop_alerts += 1
                    await self._send_telegram_safe(
                        f"ВНИМАНИЕ: открытая позиция на счёте стратегии {self.strategy_id} "
                        f"({item['ticker']}, {pos_now} лот) не имеет найденного в БД уровня стопа — "
                        "проверьте позицию в терминале песочницы."
                    )
                return False

            quote = self.quotes_provider(uid)
            ref_market: Decimal | None = None
            trigger_hit = False
            if pos_now > 0:
                bid = quote.bid_price if quote is not None else None
                check_price = bid if bid is not None else item["last_bar_close"]
                if check_price is not None and check_price <= stop_price:
                    trigger_hit = True
                ref_market = (
                    bid
                    or (quote.ask_price if quote is not None else None)
                    or item["last_bar_close"]
                )
            else:
                ask = quote.ask_price if quote is not None else None
                check_price = ask if ask is not None else item["last_bar_close"]
                if check_price is not None and check_price >= stop_price:
                    trigger_hit = True
                ref_market = (
                    ask
                    or (quote.bid_price if quote is not None else None)
                    or item["last_bar_close"]
                )

            if not trigger_hit or ref_market is None or ref_market <= 0:
                return False
            spec = self.instruments.get(uid)
            if spec is None:
                return False

            self._attempt_counter += 1
            ep_str = item["opened_at"].isoformat() if item["opened_at"] else "ep"
            sig_uid = deterministic_uuid(
                "strategy",
                f"autostop:{self.strategy_id}:{uid}:{ep_str}:{self._attempt_counter}:"
                f"{now.isoformat()}:{uid[-8:]}",
            )
            tkr, cc = self._meta_for(uid)
            stop_signal = Signal(
                signal_id=sig_uid,
                strategy_id=self.strategy_id,
                code_version=AUTO_STOP_CODE_VERSION,
                source=SignalSource.QUANT_RULE,
                instrument_uid=uid,
                ticker=tkr,
                class_code=cc,
                direction=Direction.FLAT,
                horizon_seconds=600,
                generated_at=now,
                data_asof=now,
                valid_until=now + timedelta(seconds=90),
                ref_price=ref_market,
                invalidation_price=stop_price,
                invalidation_note=(
                    f"Автоматический защитный стоп стратегии: пробой уровня {stop_price} ₽."
                ),
                risk_budget_rub=max(Decimal("100"), Decimal(abs(pos_now)) * ref_market),
                evidence_refs=["auto-protective-stop"],
            )

            side, effect = side_and_effect(stop_signal, pos_now)
            if effect != PositionEffect.CLOSE or (
                (pos_now > 0 and side != OrderSide.SELL) or (pos_now < 0 and side != OrderSide.BUY)
            ):
                raise RuntimeError("auto-stop signal produced non-CLOSE/wrong-side effect")

            if compute_max_closing_lots(pos_now, pending_close) < 1:
                return False

            pf = await asyncio.to_thread(self._portfolio_for_kernel_blocking)
            ctx = PreTradeContext(
                portfolio=pf,
                instrument=spec,
                quote=quote,
                now=now,
                monotonic_ns=self.clock.monotonic_ns(),
                session_volume_lots_available=Decimal("1000000"),
                autonomy=AutonomyLevel.L2,
            )
            base_decision = self.kernel.check_pre_trade(stop_signal, ctx)
            if not base_decision.approved:
                self.stats.risk_rejected += 1
                self._last_submit_mono[uid] = mono_now
                return False

            # System-executed CLOSE-only risk decision (no human nonce). Never OPEN, never LLM.
            exec_decision = base_decision.model_copy(update={"autonomy": AutonomyLevel.L3})
            submission = build_order_intent_submission(
                stop_signal,
                exec_decision,
                account_id=self.account_id,
                asset_type=AssetType.EQUITY,
                position_lots=pos_now,
                intent_ttl_seconds=60,
            )
            intent = submission.intent
            if (
                intent.position_effect != PositionEffect.CLOSE
                or intent.qty_lots > compute_max_closing_lots(pos_now, pending_close)
                or (pos_now > 0 and intent.side != OrderSide.SELL)
                or (pos_now < 0 and intent.side != OrderSide.BUY)
            ):
                raise RuntimeError("auto-stop intent safety invariant violated")

            self._last_submit_mono[uid] = mono_now
            self.stats.stops_triggered += 1
            try:
                res = await self.ems.submit(
                    signal=stop_signal,
                    decision=exec_decision,
                    intent=intent,
                    lineage=submission.lineage,
                )
            except Exception as exc:
                self.stats.submit_errors += 1
                await self._maybe_alert_failure(uid, pos_now, type(exc).__name__)
                return False

            self.stats.orders_submitted += 1
            status_str = res.final_status.value if res.final_status is not None else res.outcome
            payload = {
                "account_id": self.account_id,
                "strategy_id": self.strategy_id,
                "instrument_uid": uid,
                "ticker": tkr,
                "position_lots_before": pos_now,
                "qty_lots": intent.qty_lots,
                "side": intent.side.value,
                "stop_price": str(stop_price),
                "trigger_ref_price": str(ref_market),
                "limit_price": str(intent.limit_price),
                "signal_id": str(stop_signal.signal_id),
                "decision_id": str(exec_decision.decision_id),
                "intent_id": str(intent.intent_id),
                "ems_outcome": res.outcome,
                "final_status": status_str,
            }
            await asyncio.to_thread(self._write_stop_audit_sync, payload, now)
            op_ru = (
                "ПРОДАЖА (закрытие длинной позиции)"
                if intent.side == OrderSide.SELL
                else "ПОКУПКА (покрытие короткой позиции)"
            )
            await self._send_telegram_safe(
                "АВТОСТОП сработал — закрытие позиции в песочнице.\n"
                f"Стратегия: {self.strategy_id}\n"
                f"Тикер: {tkr} ({cc})\n"
                f"Операция: {op_ru}, объём {intent.qty_lots} лот(ов)\n"
                f"Уровень стопа: {stop_price} ₽, цена срабатывания ≈ {ref_market} ₽, "
                f"лимит {intent.limit_price} ₽\n"
                f"Заявка отправлена через EMS/WAL: {status_str} (intent {str(intent.intent_id)[:8]}…)"
            )
            return True

    async def _maybe_alert_failure(self, uid: str, qty: int, err_name: str) -> None:
        mono_now = self.clock.monotonic_ns()
        last = self._last_fail_alert_mono.get(uid, 0)
        if last and (mono_now - last) / 1_000_000_000.0 < 60.0:
            return
        self._last_fail_alert_mono[uid] = mono_now
        await self._send_telegram_safe(
            f"АВТОСТОП: ошибка отправки закрывающей заявки ({err_name}) для позиции {qty} лот на счёте "
            f"{self.strategy_id}. Повторяю с backoff; проверьте позицию {uid[:8]}…"
        )

    async def run_once(self) -> int:
        items = await asyncio.to_thread(self._load_positions_and_stops_sync)
        self.stats.positions_seen += len(items)
        sent = 0
        for item in items:
            try:
                if await self.evaluate_ticker_once(item):
                    sent += 1
            except Exception as exc:
                logger.warning("auto-stop evaluation error (%s): %s", type(exc).__name__, exc)
        return sent

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self.run_once()
            except Exception as exc:
                logger.warning("auto-stop monitor loop error: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.poll_interval_seconds)
            except TimeoutError:
                continue


class UnfilledOrderSweeper:
    """Cancels working limit orders on one sandbox account after ttl_seconds so stale orders do not fill late."""

    def __init__(
        self,
        engine: Engine,
        *,
        account_id: str,
        ems: EmsController,
        context_restorer: _ContextRestorer,
        clock: ClockPort,
        ttl_seconds: float = 45.0,
        poll_interval_seconds: float = 5.0,
    ) -> None:
        if ttl_seconds < 5 or poll_interval_seconds <= 0:
            raise ValueError("invalid sweeper intervals")
        self.engine = engine
        self.account_id = account_id
        self.ems = ems
        self.context_restorer = context_restorer
        self.clock = clock
        self.ttl_seconds = float(ttl_seconds)
        self.poll_interval_seconds = poll_interval_seconds
        self.cancelled_count = 0
        self.error_count = 0

    def _stale_orders_sync(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        "SELECT o.order_uuid, o.status AS o_status, o.account_id AS o_account_id,"
                        " o.instrument_uid, o.side, o.position_effect, o.qty_lots, o.filled_qty_lots,"
                        " o.limit_price, o.current_exchange_order_id, o.created_at AS o_created_at,"
                        " oi.intent_id, oi.idempotency_key, oi.signal_id, oi.trace_id,"
                        " oi.order_type, oi.time_in_force, oi.price_kind, oi.confirm_margin_trade,"
                        " oi.margin_trading_verified, oi.created_at AS intent_created_at,"
                        " oi.expires_at AS intent_expires_at,"
                        " s.ticker, s.class_code, ins.asset_type"
                        " FROM orders o JOIN order_intents oi ON oi.intent_id = o.intent_id"
                        " JOIN signals s ON s.signal_id = oi.signal_id"
                        " JOIN instruments ins ON ins.instrument_uid = o.instrument_uid"
                        " WHERE o.account_id = :acc"
                        " AND o.status IN ('ACKED','PARTIALLY_FILLED','REPLACING')"
                        " AND o.current_exchange_order_id IS NOT NULL"
                        " AND o.created_at < clock_timestamp() - make_interval(secs => :ttl)"
                        " ORDER BY o.created_at ASC LIMIT 20"
                    ),
                    {"acc": self.account_id, "ttl": self.ttl_seconds},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    @staticmethod
    def _intent_from_row(row: Mapping[str, Any]) -> OrderIntent:
        return OrderIntent(
            intent_id=row["intent_id"],
            idempotency_key=row["idempotency_key"],
            signal_id=row["signal_id"],
            trace_id=str(row["trace_id"]),
            account_id=str(row["o_account_id"]),
            instrument_uid=str(row["instrument_uid"]),
            ticker=str(row["ticker"]),
            class_code=str(row["class_code"]),
            asset_type=AssetType(str(row["asset_type"])),
            side=OrderSide(str(row["side"])),
            position_effect=PositionEffect(str(row["position_effect"])),
            qty_lots=int(row["qty_lots"]),
            limit_price=Decimal(str(row["limit_price"])),
            order_type=OrderTypeKind(str(row["order_type"])),
            time_in_force=TimeInForceKind(str(row["time_in_force"])),
            price_kind=PriceKind(str(row["price_kind"])),
            confirm_margin_trade=bool(row["confirm_margin_trade"]),
            margin_trading_verified=bool(row["margin_trading_verified"]),
            created_at=ensure_utc(row["intent_created_at"]),
            expires_at=ensure_utc(row["intent_expires_at"]),
        )

    async def run_once(self) -> int:
        rows = await asyncio.to_thread(self._stale_orders_sync)
        n = 0
        for row in rows:
            ou = UUID(str(row["order_uuid"]))
            ex_id = str(row["current_exchange_order_id"])
            try:
                intent = self._intent_from_row(row)
                self.context_restorer.restore_order_context(
                    order_uuid=ou, intent=intent, exchange_order_id=ex_id
                )
                st = OrderStatus(str(row["o_status"]))
                if st not in (
                    OrderStatus.ACKED,
                    OrderStatus.PARTIALLY_FILLED,
                    OrderStatus.REPLACING,
                ):
                    continue
                await self.ems.cancel(
                    account_id=self.account_id,
                    order_uuid=ou,
                    exchange_order_id=ex_id,
                    current_status=st,
                )
                self.cancelled_count += 1
                n += 1
            except Exception as exc:
                self.error_count += 1
                logger.warning("sweeper cancel failed (%s) for order %s", type(exc).__name__, ou)
        return n

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self.run_once()
            except Exception as exc:
                logger.warning("sweeper loop error: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.poll_interval_seconds)
            except TimeoutError:
                continue
