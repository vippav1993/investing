"""Human-readable Russian labels for RiskKernel / L2 / order reason codes."""

from __future__ import annotations

RISK_CODE_LABELS_RU: dict[str, str] = {
    "L1_SIGNALS_ONLY": "Режим L1: только сигналы без выставления ордеров",
    "LLM_L3_FORBIDDEN": "LLM-сигналам запрещён автономный уровень L3",
    "NO_POSITION_TO_CLOSE": "Нет открытой позиции для закрытия",
    "POSITION_ALREADY_OPEN": "Позиция в этом направлении уже открыта",
    "SIGNAL_FROM_FUTURE": "Время сигнала в будущем относительно часов контура",
    "SIGNAL_EXPIRED": "Срок действия сигнала истёк (TTL сигнала)",
    "DATA_FROM_FUTURE": "Метка времени данных котировки в будущем",
    "RECONCILE_NOT_READY": "Сверка позиций/денег с брокером не подтверждена (сработал предохранитель входа)",
    "NTP_OFFSET_EXCEEDED": "Расхождение часов сервера выше допустимого предела",
    "INSTRUMENT_QUALIFICATION_REQUIRED": "Инструмент требует квалификации инвестора",
    "KILL_SWITCH_BLOCKS_ORDER": "Kill-switch блокирует ордер в текущем режиме",
    "SIGNAL_COOLDOWN": "Пауза между сигналами по стратегии/тикеру (cooldown 300 с)",
    "POSITION_ALREADY_CLOSING": "По позиции уже выставлена заявка на закрытие",
    "VOLUME_PARTICIPATION_LIMIT": "Превышен допустимый процент участия в объёме торгов",
    "LIMIT_PRICE_INVALID": "Не удалось построить корректную лимитную цену заявки",
    "QUOTE_MISSING": "Нет котировки инструмента для проверки цены",
    "QUOTE_INSTRUMENT_MISMATCH": "Котировка не соответствует инструменту сигнала",
    "DEALER_VENUE_DISABLED": "Торговля через дилерский венью (вне биржи) запрещена",
    "SESSION_NOT_ENABLED": "Сессия профиля не включена для новых входов (торговля только основной сессией)",
    "TRADING_STATUS_NOT_NORMAL": "Бумага не в штатном режиме торгов (аукцион/остановка/дискретный аукцион)",
    "ORDERBOOK_INCONSISTENT": "Стакан котировок неконсистентен (аномалия BBO)",
    "QUOTE_BBO_INCOMPLETE": "В котировке отсутствуют корректные цены bid/ask",
    "QUOTE_STALE": "Котировка устарела (возраст выше лимита профиля сессии)",
    "SPREAD_ABOVE_MAX": "Спред стакана выше максимально допустимого (б.п.)",
    "PRICE_DEVIATION_ABOVE_MAX": "Цена рынка ушла от цены сигнала дальше допустимого отклонения",
    "STOP_DISTANCE_MISSING": "У сигнала отсутствует цена защитного стопа",
    "STOP_ON_WRONG_SIDE": "Стоп стоит на неправильной стороне от цены входа",
    "RISK_BUDGET_INSUFFICIENT_FOR_LOT": "Риск-бюджета на сделку не хватает даже на 1 лот при данном стопе",
    "LOT_EXCEEDS_TICKER_CAP": "Стоимость 1 лота превышает лимит на тикер",
    "ORDER_NOTIONAL_CAP_BELOW_LOT": "Лимит стоимости одной заявки меньше стоимости 1 лота",
    "TICKER_CAP_REACHED": "Достигнут лимит экспозиции на один тикер",
    "SECTOR_CAP_REACHED": "Достигнут лимит экспозиции на сектор",
    "GROSS_LEVERAGE_CAP_REACHED": "Достигнут лимит валовой экспозиции (плечо)",
    "MIN_FREE_CASH_LIMIT": "Недостаточно свободных денежных средств выше минимального резерва",
    "NET_EXPOSURE_LIMIT": "Превышен лимит абсолютной чистой экспозиции портфеля",
    "PORTFOLIO_BETA_LIMIT": "Превышен лимит беты портфеля к индексу",
    "LLM_SHORT_FORBIDDEN": "Короткие позиции (шорт) по LLM-сигналам запрещены",
    "SHORT_DISABLED": "Шорт отключён в текущих риск-лимитах",
    "SHORT_LIST_UNAVAILABLE": "Бумаги нет в актуальном списке ликвидных бумаг для шорта (или список устарел)",
    "RISK_SIZING_NO_LOTS": "Расчёт объёма дал 0 лотов после применения всех лимитов",
}

L2_CODE_LABELS_RU: dict[str, str] = {
    "APPROVAL_EXPIRED": "Код подтверждения уже истёк к моменту нажатия",
    "APPROVAL_ALREADY_USED": "Код подтверждения уже использован",
    "TG_USER_NOT_WHITELISTED": "Пользователь Telegram не в белом списке",
    "TG_CHAT_NOT_WHITELISTED": "Чат Telegram не в белом списке",
    "TG_USER_MISMATCH": "Нажал другой пользователь (не адресат карточки)",
    "TG_CHAT_MISMATCH": "Нажатие из другого чата",
    "L2_NONCE_UNKNOWN": "Код не найден в базе",
    "KILL_SWITCH_NOT_NORMAL": "Kill-switch не в режиме NORMAL — код аннулирован риском",
    "RECONCILE_UNRESOLVED": "Есть нерешённые расхождения сверки с брокером — код аннулирован",
    "L2_CONSUMED_NOT_SUBMITTED": "Одноразовый код поглощён, но ордер не отправлен",
    "L2_NONCE_NOT_CONSUMED_BY_SUBMITTER": "Исполнитель не подтвердил атомарное потребление кода",
    "L2_ORDER_EXPIRED_OR_MOVED": "Ордер отменён: цена ушла или срок заявки истёк",
}

ORDER_REASON_LABELS_RU: dict[str, str] = {
    "CANCELLED_BY_USER": "Отменён пользователем",
    "CANCELLED_BY_CLIENT": "Отменён клиентским контуром (снятие неисполненной заявки по TTL)",
    "ORDER_TTL_EXPIRED": "Истёк TTL лимитной заявки — снята без сделки",
    "PRICE_MOVED": "Цена ушла за пределы лимитной цены",
    "REJECTED_BY_EXCHANGE": "Биржа отклонила заявку",
    "REJECTED_BY_BROKER": "Брокер отклонил заявку (маржа/доступность/лимит)",
    "INSUFFICIENT_MARGIN": "Недостаточно обеспечения (маржи) у брокера",
    "TIME_IN_FORCE_IOC_REMAINDER": "Остаток IOC не исполнен и снят сразу",
    "MARKET_CLOSED": "Биржа не принимает заявки (закрытие/перерыв сессии)",
    "SUBMISSION_UNKNOWN": "Статус отправки не подтверждён — заблокировано до сверки",
}


def risk_label_ru(code: str) -> str:
    base = RISK_CODE_LABELS_RU.get(code)
    return f"{base} [{code}]" if base else str(code)


def l2_label_ru(code: str) -> str:
    base = L2_CODE_LABELS_RU.get(code)
    return f"{base} [{code}]" if base else str(code)


def order_reason_label_ru(code: str | None, order_status: str | None) -> str:
    if code:
        base = (
            ORDER_REASON_LABELS_RU.get(code)
            or L2_CODE_LABELS_RU.get(code)
            or RISK_CODE_LABELS_RU.get(code)
        )
        return f"{base} [{code}]" if base else f"Код причины: {code}"
    st = str(order_status or "")
    m = {
        "FILLED": "Исполнен полностью",
        "PARTIALLY_FILLED": "Исполнен частично",
        "CANCELED": "Ордер отменён (причина кода в событиях не указана)",
        "REJECTED": "Ордер отклонён (код причины не передан)",
        "EXPIRED": "Ордер истёк без полного исполнения",
        "SENT": "Отправлен на биржу, ожидает исполнения",
        "ACKED": "Принят биржей, стоит в стакане",
        "SUBMISSION_UNKNOWN": "Статус подачи неизвестен — удержан до сверки",
    }
    return m.get(st, st or "Статус не указан")
