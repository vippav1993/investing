# ADR-0023 — Три стратегии на топ-100 MOEX, двусторонняя торговля (LONG/SHORT), L2-кнопки открытия и закрытия, автоматические защитные стопы в песочнице

- Статус: Принято (2026-12-29), действует только для T-Invest Sandbox (`TRADING_ENV` ≠ `live`).
- Предшественники: ADR-0004 (OMS/WAL/anti-retry), ADR-0005 (L1/L2/L3 и kill-switch), ADR-0009 (baseline), ADR-0016 (единый брокерский контур), ADR-0018 (стримы и `make_broker_wal_guard`), ADR-0019 (recovery и risk Telegram alerts).

## 1. Прямая команда оператора (человека)

В чате 2026-12-29 оператор (пользователь `vippav1993` / Telegram `user_id=chat_id=745071787` из whitelist `.env`) дал явные указания:

1. Торговая вселенная — **все топ-100 ликвидных бумаг MOEX**, которые анализирует инструмент (официальный снимок `MOEX_EQIN_TOP100` в `index_constituents_history` по ADV20 `session=3`). Бумаги, отсутствующие в справочнике брокера или недоступные для API-торговли, явно перечисляются в отчётах как исключённые, а не подменяются.
2. **Торговля в обе стороны** (LONG и SHORT): открытие позиции по сигналу стратегии через подтверждение человека в Telegram (кнопка L2); закрытие по встречному/выходному сигналу стратегии — также через кнопку L2, **а защитные стопы (`invalidation_price` сигнала входа) закрывают позицию автоматически без ожидания кнопки**.
3. Остаются **3 стратегии**, и для каждой ведётся **отдельная аналитика**.

Эта команда оператора является письменной человеческой авторизацией `HumanAdrApproval(adr_id="ADR-0023", approved_by="operator:Prolex", ...)` для ослаблений `risk_limits.yaml` ниже.

## 2. Три стратегии (таймфрейм 5m, обе стороны, без подглядывания)

В кодовой базе ранее была только одна стратегия `baseline_pullback_trend_v1` (`strategies/baseline.py`), причём она только LONG и её параметры рассчитаны на дневные бары (ранее контейнер ошибочно запускал её на `--timeframe 5m` без адаптации окон и горизонта). Файл `baseline.py` сохранён для существующих тестов и исторических отчётов.

Введены три новые непересекающиеся по экономическому смыслу стратегии в `strategies/top100_trio.py`, специально параметризованные под **5m** закрытые бары:

| № | `strategy_id` | Суть | LONG вход | SHORT вход | Выход по сигналу (карточка L2 на закрытие) | Защитный стоп (`invalidation_price`) |
|---|---|---|---|---|---|---|
| 1 | `trio_trend_pullback_5m_v1` | Отскок по направлению тренда | Цена выше растущей SMA(50) (`SMA50_t > SMA50_{t-5}`), откат ниже закрытия 3 баров назад, RSI(14) в `[22, 45]`, закрытие последнего бара ≥ открытия | Цена ниже падающей SMA(50), отскок выше закрытия 3 баров назад, RSI(14) в `[55, 78]`, закрытие последнего бара ≤ открытия | LONG: закрытие ниже SMA(20) или удержано ≥ 24 баров; SHORT: симметрично выше SMA(20) | `close ∓ 2.0 × ATR(14)` |
| 2 | `trio_donchian_rvol_5m_v1` | Пробой канала Дончиана с объёмом | Закрытие выше максимума high предыдущих 20 баров (без текущего бара) и RVOL ≥ 1.3 к среднему объёму предыдущих 20 баров | Закрытие ниже минимума low предыдущих 20 баров и RVOL ≥ 1.3 | LONG: закрытие ниже min low предыдущих 10 баров или ≥ 36 баров; SHORT: выше max high предыдущих 10 баров | `close ∓ 2.2 × ATR(14)` |
| 3 | `trio_bb_rsi_reversion_5m_v1` | Возврат к среднему в боковике | ADX(14) < 22 (рынок без сильного тренда), закрытие ниже нижней полосы Боллинджера(20, 2σ), RSI(14) ≤ 30 | ADX(14) < 22, закрытие выше верхней полосы Боллинджера(20, 2σ), RSI(14) ≥ 70 | LONG: закрытие ≥ средней SMA(20), либо ADX > 30, либо ≥ 16 баров; SHORT: закрытие ≤ SMA(20) или те же условия | `close ∓ 2.0 × ATR(14)` |

Общие правила `Signal`:
- Только `source = QUANT_RULE`, `timeframe = 5m`, `signal_ttl_seconds = 300` (5 минут), `horizon_seconds = 14400` (4 ч), `entry_cap_bps = 60` (`max_entry_price` для LONG, `min_entry_price` для SHORT).
- `trigger_key` включает только `end_ts` закрытого бара и тег сигнала (без `ingest_seq`) — `signal_id` детерминирован на бар, поэтому рестарт процесса не плодит дубли сигналов на одном и том же баре.
- `PositionContext.qty_lots` теперь допускает отрицательные значения (открытый шорт `< 0`, `opened_at` обязателен при ненулевой позиции, при нуле `opened_at` запрещён). `StrategyEngineService` больше не обрезает шорт через `max(0, ...)` и не считает отрицательную позицию ошибкой сверки (`reconcile_clean` определяется только отсутствием нерешённых инцидентов сверки).

## 3. Изоляция трёх стратегий — три отдельных sandbox-счёта брокера

Чтобы позиции, лонги/шорты одного тикера разными стратегиями и PnL не смешивались на одном брокерском счёте (взаимозачёт позиций в брокере сделал бы раздельную аналитику недостоверной), каждая стратегия торгует на **собственном выделенном T-Invest Sandbox счёте** с одинаковым стартовым виртуальным пополнением **1 000 000 RUB** (`OpenSandboxAccount` + `SandboxPayIn`, идемпотентное создание по имени):

- `moex-s1-trend-pullback` ↔ `trio_trend_pullback_5m_v1`
- `moex-s2-donchian-rvol` ↔ `trio_donchian_rvol_5m_v1`
- `moex-s3-bb-rsi-reversion` ↔ `trio_bb_rsi_reversion_5m_v1`

Старый счёт `50cf639d-5e4a-4fa5-8558-50a57f4f82b5` (`moex-paper-window-4w`) и `76ad9f6c-...` не закрываются и не используются новым контуром (их исторические данные сохранены). Маппинг `(strategy_id → account_id)` хранится в `config/sandbox_three_accounts.json` (публичные sandbox UUID счетов — не секреты) и переопределяется явно скриптом настройки счетов.

В одном процессе оркестратора (`scripts/run_sandbox_trio.py` / `runtime/trio_contour.py`) работают **три независимых `StrategyEngineService`** (по своему счёту, своей стратегии, своему `service_id`, своему курсору `ingest_seq` в `audit_log` и своим циклам `PeriodicReconcileRunner` и `OrderStateStream`/`TradesStream` для своего `account_id`). Recovery `TInvestOrderRecovery` выполняется для каждого из трёх счетов до старта, при неразрешённых ордерах — fail-closed.

## 4. Маршрутизация одного Telegram-бота на три счёта (один `getUpdates` поллер)

У Telegram одна очередь `getUpdates` на токен бота — три поллера вызвали бы `409 Conflict`. Поэтому:

- Один `TelegramL2Poller(account_id=None)` обслуживает все три счёта через `MultiAccountTelegramL2Service` (подкласс `TelegramL2Service`): по `nonce` из callback находится `strategy_id` в `autonomy_approvals ⋈ signals`, далее строго по фиксированному маппингу `strategy_id → account_id` определяется счёт (не через `order_intents`, которых ещё нет до первого ордера).
- `MultiAccountEmsOrderSubmitter` принимает заявки только для `account_id` из белого списка трёх sandbox-счетов и передаёт их в `EmsController` и `make_db_order_bundle_resolver` конкретного счёта; `l2_identity` нажавшего передаётся per-callback штатно через `EmsOrderSubmitter`.
- Одна `OutboxRelay` + один `OutboxConsumer` по теме `DECISION_OUTBOX_TOPIC` обрабатывают сигналы всех трёх движков; обработчик маршрутизирует карточку по `signal.strategy_id` на счёт стратегии.
- Карточки L2 отправляются **и для открытия (`LONG`/`SHORT`, `PositionEffect.OPEN`), и для закрытия (`FLAT`, `PositionEffect.CLOSE`)**. Существующий `build_l2_outbox_card_handler` в `paper_daemon.py` не меняет дефолтного поведения (там `FLAT` по-прежнему пропускается для старых тестов/режимов); специальный обработчик трёх стратегий учитывает `position_lots` из `position_ledger` и передаёт явный `order_side` в `L2OrderCard`.
- В `L2OrderCard` добавлены опциональные поля `order_side` и `strategy_id`. Текст карточки показывает реальную сторону заявки и лимит-правило: BUY — «не выше», SELL — «не ниже» (исправляет прежнюю неточность подписей при `position_effect=CLOSE` и `direction=SHORT`, где ордер на самом деле SELL), название стратегии и не содержит сырого слова `FLAT`. Повторная карточка на уже открытый несгоревший `nonce` той же пары `(signal_id, order_hash, user_id, chat_id)` не выдаётся.
- Анти-спам для человека при 3×99 инструментах: **не более 1 карточки на стратегию и не более 3 карточек суммарно в 60 секунд** (и только в главную сессию `10:00–18:40` МСК). Не попавшие в лимит карточки сигналы сохраняются в `signals`/`risk_decisions` и учитываются в аналитике со статусом отложенных/не выданных, но кнопкой не спамят оператора. TTL кнопки L2 и ограничение БД `expires_at - created_at <= 60 seconds` на момент принятия ADR не ослаблялись; **обновлено отдельным явным решением оператора 29.12.2026 — TTL 180 с** (см. дополнение в конце этого документа).

## 5. Риск-лимиты `config/risk_limits.yaml` (`version: 2`, `HumanAdrApproval ADR-0023`)

Проверены через `assert_config_change_permitted(old, new, human_approval=ADR-0023)` (без `human_approval` выбрасывает `LimitsWeakeningForbiddenError`):

- `short_enabled: false → true` — включён шорт (`_is_tightening` для `False → True` возвращает `False` = ослабление, требует человека).
- `session_profiles.main.max_quote_age_ms: 1000 → 5000` — возраст котировки для главной сессии повышен с 1 до 5 секунд. Для стратегий на закрытых барах 5m с round-robin опросом свечей ~25–30 с и потоковых котировок стакана 1 с на части менее активных бумаг топ-100 неоправданно отсекало сигналы `QUOTE_STALE` до риск-проверки.

Намеренно **не меняются** (жёсткие барьеры и защитные потолки сохранены):
- `gross_leverage_max = 1.0` (hard floor Pydantic `<= 1` — без плеча на суммарную валовую экспозицию одного стратегийного счёта), `max_ticker = 0.10`, `max_order_notional = 0.05`, `max_sector = 0.25`, `min_free_cash = 0.20`, `risk_per_trade_max = 0.0075`.
- `max_dd_kill = 0.10`, `max_dd_warn = 0.07`, `max_daily_loss = 0.02`, kill-switch 4 режимов, запрет `OPEN` при `kill_switch != NORMAL` на уровне DB-триггера `enforce_order_intent_risk`.
- `llm.llm_short_allowed: Literal[False] = False` — LLM-агентам шорт по-прежнему запрещён кодом; шорт разрешён только `QUANT_RULE` стратегиям и только бумагам с подтверждённым у брокера `short_enabled_flag=True` и `sell_available_flag=True` (`InstrumentRiskSpec.short_allowed`, `short_list_valid_until = now + 20 мин` с периодическим обновлением из `Shares`, иначе `SHORT_LIST_UNAVAILABLE` — fail-closed).

## 6. Защитные стопы без нажатия кнопки — почему и как это оформлено технически

Защитный стоп, требующий нажать кнопку за 60 секунд, не защищает позицию, когда оператор отошёл. Поэтому при пробое `invalidation_price` позиции (для LONG: `bid_price <= stop` либо закрытие бара `<= stop`; для SHORT: `ask_price >= stop` либо закрытие бара `>= stop`) позиция закрывается **автоматически и немедленно** с сопровождающим сообщением в Telegram.

Техническое исполнение автостопа — строго в рамках `RiskKernel` → `EmsController` → `PostgresWalStore` (WAL до RPC, `synchronous_commit`) → `TInvestSandboxExecutionAdapter` → потоки ордеров/сделок → леджер и reconcile:

1. Перед отправкой перечитываются из БД реальная позиция `position_ledger` (`SUM(qty_lots_delta)`) и `pending_close_lots` открытых в БД `CLOSE` заявок (`compute_max_closing_lots`); количество закрытия никогда не превосходит остаток открытой позиции и не может перевернуть позицию. `position_effect` обязан быть `CLOSE` (дополнительная явная проверка в коде исполнителя автостопов).
2. Стоп-сигнал имеет `source = QUANT_RULE`, `direction = FLAT` (закрытие по `side_and_effect`: LONG закрывается `SELL`, SHORT — `BUY`), свежий `valid_until`. Решение `RiskKernel.check_pre_trade` вычисляется в обычном контексте `L2` (те же правила свежести котировки, спреда, рыночного статуса и режима сессии).
3. **Использование `autonomy='L3'` на `RiskDecision` автостопа — только для риск-уменьшающего `CLOSE` в песочнице:** `EmsController.submit` требует одноразовый человеческий `nonce` только при `decision.autonomy == 'L2'`, а DB-триггер запрещает `'L1'`. `L1` для ордеров запрещён и Pydantic, и БД, а фабриковать человеческий клик (`autonomy_approvals` с `user_id` человека, который не нажимал кнопку) **категорически запрещено**. Поэтому для системного риск-закрытия `RiskDecision` помечается `autonomy='L3'` как «исполнение без человеческого nonce», но с жёсткими рамками ADR-0023, сужающими упоминание полного автопилота `L3` из ADR-0005:
   - `autonomy='L3'` разрешён только для `position_effect='CLOSE'` (риск-уменьшающий выход) — **никогда для `OPEN`** (наш исполнитель падает с `ValueError` при попытке `L3`+`OPEN`, а DB-триггер дополнительно запрещает `OPEN` при ненормальном kill-switch);
   - только для `source='QUANT_RULE'` (LLM `L3` запрещён как кодом, так и ADR-0005);
   - только в `TRADING_ENV` песочницы и на эндпоинте `sandbox-invest-public-api.tbank.ru` (`LIVE`/`prod` заблокированы барьером запуска `check_startup_barriers` и отказом скрипта при `TRADING_ENV == live`);
   - `kill_switch` берётся из `portfolio.kill_switch` реальной БД (в `CLOSE` режимы `HALT_NEW`/`REDUCE_ONLY`/`CANCEL_ONLY` разрешают закрытие согласно `allows_new_order_in_mode` — автостоп не должен блокироваться режимом `HALT_NEW`! При этом в L2-поллере ручных кнопок проверка `kill_switch == NORMAL` для нажатий человека сохранена неизменной; если оператор хочет закрыть позицию при `HALT_NEW`, автостоп сработает, а ручное закрытие также можно сделать в терминале брокера).
4. Запись в `audit_log` (`append_audit_sqlalchemy`, хеш-цепочка аудита сохраняется): `event_type='auto_protective_stop_executed'` с `actor='system:protective-stop-monitor'` (явно системный актор, не человек), параметрами стопа, цены срабатывания, лимитной цены, объёма, стороны, `signal_id`, `decision_id`, `intent_id`. Дедупликация срабатывания на один эпизод позиции и защита `POSITION_ALREADY_CLOSING`/`pending_close_lots` исключают дублирующие закрытия; конкурирующие вызовы защищены per-`(account_id, instrument_uid)` `asyncio.Lock`.

## 7. Гигиена неисполненных лимитных заявок и котировочного потока

- `TInvestMarketData` (`brokers/tinvest/marketdata.py`):
  - исправлена главная причина ночного/внутридневного crash-loop `ValidationError`: в кадрах `MarketDataStream` `OrderBook` брокер часто не заполняет `ticker`/`class_code` (приходят пустыми при `Field(min_length=1)`), а на тонком/закрытом рынке стакан может быть пустым или crossed (`bid > ask`). Теперь `ticker`/`class_code` берутся из подтверждённого справочника инструментов по `instrument_uid`, если брокер прислал пустые, а некорректный/пустой/crossed кадр одного инструмента логируется и пропускается (`continue`), не роняя поток всех 99 бумаг.
  - `trading_status` по-прежнему берётся только из реальных кадров `trading_status` потока (никакой подмены на `NORMAL_TRADING`), поэтому до получения статуса инструмента `RiskKernel` честно отклоняет сделку (`TRADING_STATUS_NOT_NORMAL`), а `orderbook_consistent` берётся из брокерского `is_consistent` потока.
- Лимитные заявки с `time_in_force=DAY`, не исполнившиеся за `order_ttl_seconds` (по умолчанию **45 с** для входов/закрытий по кнопке и **30 с** для автостопов), снимаются через `EmsController.cancel` (резерв BUY освобождается штатной обработкой отмены), чтобы старые заявки не исполнились позже по устаревшей цене. Для автостопа после отмены неисполненного остатка выполняется повторная попытка с новой котировкой и throttled backoff `ExitBlockedRetryController` (`EXIT_BLOCKED_BY_MARKET`, эскалация оператору в Telegram при превышении бюджета времени/попыток).
- Бары для прогрева при старте загружаются через unary `GetCandles` (`is_complete=True`, окно 1440 минут, до 120 последних 5m баров на бумагу, `history_window_minutes=1440`) и сохраняются в `bars` до старта обработки — стратегии имеют ≥ 60 закрытых баров с первого нового закрытого 5m бара сессии и не генерируют торговых сигналов по старым bootstrap-барам. Частота опроса `GetCandles` ограничена планировщиком с шагом ~0,22 с между запросами (~240–270 запросов/мин ≤ 420/мин риск-бюджета `max_marketdata_unary_per_minute`), с backoff на `RESOURCE_EXHAUSTED`.

## 8. Раздельная аналитика трёх стратегий и границы

- Отдельная аналитика по каждой стратегии (`analytics/strategy_trio_report.py`, только read-only SQL к PostgreSQL — import-linter контракт `analytics` изолирован от `risk`/`execution`/`brokers`/`api` сохранён):
  - Портфельная и торговая по своему sandbox-счёту: кэш, переоценка открытых позиций по последним барам БД (источник цены указан явно), эквити и доходность к 1 000 000 ₽, дневной PnL, реализованный PnL закрытых FIFO-эпизодов (отдельно LONG и SHORT), комиссии, оборот, количество сделок/эпизодов, win-rate, открытые позиции (тикер, сторона, лоты, стоп-уровень), максимальная просадка.
  - Сигнальная: число сигналов LONG/SHORT/выход, одобренных и отклонённых риском (топ кодов причин), число выданных L2-карточек / нажатых / истёкших без нажатия, число сработавших автостопов.
  - Выходные формы: JSON + Markdown файл отчёта за день в `/opt/reports/daily/strategy_trio_<date>.{json,md}`, блок сравнения трёх стратегий в общем Telegram-дайджесте в 19:25 МСК (одно сводное сообщение по трём стратегиям вместо лавины одинаковых сообщений), read-only эндпоинт `/analytics/strategy-trio` и карточка на дашборде.
- Расписание paper-окна: контейнер `moex-paper-window` запускается таймером в **09:45 МСК** и мягко останавливается в **19:10 МСК** только в торговые дни основной сессии MOEX (`exchange_day_guard.py`). Пока рынок закрыт или сессия не `main` (`10:00–18:40`), стратегии и риск-ядро не пропускают открытия (`SESSION_NOT_ENABLED`), автостопы также работают через риск-ядро (при закрытом рынке стоп ждёт открытия ликвидности/сессии и повторяет попытки с backoff, отправляя алерт оператору, а не штурмом API).
- Позиции и ордера существуют **только в виртуальной песочнице T-Invest**. Реальные деньги, боевой endpoint `invest-public-api.tbank.ru` и `live_trading_enabled` этим решением не включаются и остаются запрещёнными.


---

## Дополнение от 29.12.2026 (вечер) — решения оператора в чате и исправления по фактам первого торгового дня

### 1. Решения человека (явное письменное одобрение оператора в чате 29.12.2026)

- **TTL одобрения L2 и ограничение CHECK в БД повышены с 60 с до 180 с** (`ttl_seconds` по умолчанию `180`, валидаторы `1..180` в `TelegramL2Service` и `build_trio_l2_card_handler`, `validate_approval_grant(max_ttl_seconds=180)`). Это ослабление лимита выполнено **по прямой письменной команде человека** в чате («TTL 180 с»), что соответствует правилу `Loosening requires human ADR approval`.
- Введена миграция Alembic **`0002_l2_ttl_180`** (`down_revision = "0001_phase0_schema"`): удаляет старый CHECK `expires_at - created_at <= interval '60 seconds'` на `autonomy_approvals` и добавляет именованный `ck_autonomy_approvals_ttl` на `interval '180 seconds'`; `downgrade()` восстанавливает исходный `autonomy_approvals_check` на 60 с. Константы `EXPECTED_ALEMBIC_REVISION` / `EXPECTED_REVISION` во всех скриптах и `api/main.py` синхронно переведены на `0002_l2_ttl_180`.
- SQL атомарного поглощения разрешений (`CONSUME_APPROVAL_SQL`, `CONSUME_APPROVAL_SA_SQL`, `CONSUME_APPROVAL_SERVER_TIME_SQL`) обновлён на `interval '180 seconds'`. Одноразовость nonce, whitelist `user_id`+`chat_id`, `order_hash` и серверное время БД сохранены без изменений.
- Анти-спам карточек (не более 1 на стратегию и 3 суммарно за 60 с) и авто-стопы `CLOSE` без кнопки **не изменялись**. TTL рабочего ордера/интента в EMS (45–60 с) отдельный и не является TTL карточки согласования.
- Также оператор одобрил: расширение SSD загрузочного диска ВМ до 20 ГБ (проверено: `/` ~19 ГБ, свободно ~11 ГБ, перезагрузка ВМ через `yc compute instance stop/start`), закрытие двух тестовых L2-позиций SNGSP в песочнице, сброс kill-switch через `reset_kill_switch` с `actor` оператора после чистой сверки, запуск вечернего разбора Kimi после починки и живую проверку E2E в основную сессию.

### 2. Причины сбоев 29.12 и точные исправления

1. **Потеря комиссии и ложный `CASH_MISMATCH` → `HALT_NEW` в 10:06:24.**
   - Причина: потоковый `OrderStateStreamResponse.order_state` не содержит `executed_commission`; дочитка `GetSandboxOrderState` работала, но EMS уже перевёл ордер в `FILLED` по RPC `PostOrder` раньше записи `fills`, а `PostgresLedgerStore.record_fill` вызывал `transition(current_status, target_status)` без проверки `is_terminal(current_status)`. Гонка давала `InvalidOrderTransitionError` на шаге 1 (`record_fill`), **до** шага 2 (`_post_commission_delta`), и обрывала кадр с перезапуском стрима. Комиссия (24.909 ₽ и 24.90 ₽) не попадала в `cash_ledger`, сверка давала `CASH_MISMATCH` → `TECH_RECONCILE_MISMATCH`.
   - Исправление: `record_fill` не пытается откатывать терминальный статус (`is_terminal(current_status)` — статус сохраняется, сделка учитывается); `streams._ingest_normalized` ловит доменные ошибки `record_fill` локально на каждый филл и **всегда доходит до дельты комиссии**; `_run_stream_loop` ловит доменные ошибки кадра без разрыва соединения (`rpc_errors` оставлен для сетевых/RPC сбоев).
   - Добавлен фоновый догонитель комиссий в `TrioOrchestrator` (`_commission_sync_loop`, раз в 60 с): для исполненных ордеров за последние 7 дней читает `GetSandboxOrderState.executed_commission` и вызывает публичный идемпотентный `post_commission_delta_for_order` с `effective_ts` последнего филла. Комиссия не угадывается.
2. **Авто-стопы не закрывали позиции (`RECONCILE_NOT_READY` на `CLOSE`, 169 отказов за день).**
   - `RiskKernel`: `RECONCILE_NOT_READY` применяется только к `OPEN`. Для риск-сокращающих `CLOSE` сняты блокировки `SESSION_NOT_ENABLED` (при наличии профиля в `limits.session_profiles`), `SPREAD_ABOVE_MAX` и `PRICE_DEVIATION_ABOVE_MAX` (лимит цены считается от текущего BBO с ограничением проскальзывания `max_slippage_bps`); порог свежести котировки для `CLOSE` не ниже 5000 мс. Сохранены проверки `NO_POSITION_TO_CLOSE`, `POSITION_ALREADY_CLOSING` (`compute_max_closing_lots`), `QUOTE_MISSING`, `QUOTE_INSTRUMENT_MISMATCH`, `DEALER_VENUE_DISABLED`, `TRADING_STATUS_NOT_NORMAL`, `ORDERBOOK_INCONSISTENT`, `QUOTE_BBO_INCOMPLETE`, `QUOTE_STALE`, `L1_SIGNALS_ONLY`, `KILL_SWITCH_BLOCKS_ORDER` (для LIMIT `CLOSE` в режимах HALT_NEW/CANCEL_ONLY/REDUCE_ONLY закрытие разрешено). Правила `OPEN` не ослаблены.
3. **Необратимость инцидентов сверки.** Ранее ничто не переводило `reconcile_incidents` в `RESOLVED`, поэтому один инцидент навсегда давал `reconcile_clean=False` (и блокировал кнопки L2 через `RECONCILE_UNRESOLVED`).
   - `ReconcileService.persist` в той же транзакции переводит в `RESOLVED` (с `resolved_at`, `resolved_by`, `resolution_note` по CHECK) все нерешённые инциденты этого `account_id`, отсутствующие среди текущих `result.findings`, и пишет аудит `reconcile_incidents_auto_resolved`. Актуальные findings остаются `OPEN` с детерминированными `incident_id` (`ON CONFLICT DO NOTHING` — без дублей).
4. **Падение отчёта стратегии на шорте (`OVERSELL_OR_SHORT_UNSUPPORTED`).**
   - `build_logical_trades` поддерживает двусторонние FIFO-циклы: `BUY` с нуля открывает `LONG`, `SELL` с нуля открывает `SHORT`. Добавлено поле `direction` (`LONG`/`SHORT`); для открытого цикла `open_lots`/`open_shares` знаковые (`<0` для шорта — совпадает с `position_ledger` и `fills_net`), `mark_value_rub` — знаковая стоимость позиции (`<0` для шорта — обязательство выкупа), поэтому `NAV = cash_total + positions_market_value` точен. Реализованный P&L шорта = `entry_principal − cover_principal − fees`. Flip позиции сверх открытой в одном филле по-прежнему fail-closed с `OVERSELL_OR_SHORT_UNSUPPORTED`. Все прежние LONG-инварианты тестов сохранены.
   - Order-level комиссии (`cash_ledger` `COMMISSION` с `ref_fill_id IS NULL` и `note='order_stream_exec_comm:<order_uuid>'`) распределяются по филлам ордера пропорционально принципалу с точным остатком на последнем филле (`allocate_order_commissions_to_fills` — сумма долей точно равна комиссии ордера), append-only строки `fills` не изменяются. В `get_trade_detail` эти строки включены в выборку `cash_ledger` цикла, а `expected_cash` учитывает направление цикла — тождество `cash_net == expected_cash` выполняется и для LONG, и для SHORT.
   - `daily_report_and_scenarios.sh` ставит `RC_ALL=1` при сбое индивидуального отчёта любого счёта (сводный отчёт `step 2b` при этом всё равно формируется и отправляется).
5. **Диск, WAL-шторм и телеметрия.**
   - `_health_loop` в трио переведён на round-robin: **1 снапшот одного слота каждые `health_snapshot_interval_seconds` (по умолчанию 8.0 с)** вместо 3 снапшотов каждые 3 с — поток снапшотов и WAL снижается в ~6–8 раз, последний снапшот свежее `30 с` (`telemetry_stale_after_seconds`), снапшот каждого слота не старше ~24 с. Атомарные per-bar чекпоинты сохранены (транзакция exactly-once обработки бара). С диском 20 ГБ и 48-часовым окном WAL запас места достаточен.
6. **Молчаливая отправка итога живой проверки.**
   - `verify_trio_live_sandbox.py` больше не прячет отправку Telegram в `suppress`: `_send_summary_telegram` берёт токен/чаты из `os.environ` или `.env`, ловит ошибки по каждому чату с маскированием токена, и результат (`attempted`, `sent_count`, `errors`/`reason`) пишется в `res["telegram_notify"]` **до** `print` JSON в лог (и ошибка дублируется в stderr). Текст срока карточки обновлён на 180 с.

### 3. Проверки исправлений

- Юнит без БД (`MOEX_REQUIRE_DB=0`, `-m "not integration"`): **940 passed**; `ruff format --check` и `ruff check` чистые; `mypy --strict` (`src scripts` и миграция `0002`) чистый; `import-linter` **7/7**.
- БД-тесты на живом PostgreSQL 16 на VPS в изолированных временных БД с ограниченной ролью `NOSUPERUSER` (в одноразовом контейнере с кодом ветки, БД и роли удалены фикстурами): **30 passed** — полный цикл `alembic upgrade head → downgrade base → upgrade head → downgrade base` с миграцией `0002`, CHECK 180 с и поглощение на 120-й секунде и возрастом 90 с, авто-resolve инцидентов под app-ролью, LONG/SHORT циклы с order-level комиссиями с `reconciles=True` и точным NAV, авто-стоп LONG/SHORT через `ProtectiveStopMonitor` и `/readyz` на `0002_l2_ttl_180`.

### 4. Дополнение по результатам живого закрытия позиций 29.12 вечером (коммиты `a0748f8` и следующий)

- При живом закрытии двух позиций SNGSP через `ProtectiveStopMonitor` (в режиме `HALT_NEW` и при нечистой сверке — позиции закрылись штатно, `orders_submitted=1` у каждой) выявлены два нюанса потока/схемы:
  1. На закрывающем BUY-ордере стрим/операции повторно доставили `trade_id` (`66f3a7f4…`) с другим количеством: первая порция записала `12` лотов в append-only `fills` (`UNIQUE(account_id, trade_id)`), последующие кадры штатно отклонялись `DUPLICATE_TRADE_ID_CONFLICT`. Строки `fills` не изменялись (триггер append-only сохранён). Недостающее закрытие остатка (`+108` лотов) и принципал по верифицированной цене брокера из операций (`41.93 ₽`, объём `1200` шт.) оформлены штатными append-only проводками: `position_ledger.entry_type='INCIDENT_RESOLUTION'` (с обязательным `incident_id` исходного инцидента) и парная `cash_ledger.entry_type='TRADE_PRINCIPAL'` с `ref_fill_id=NULL` и общим `trace_id` в одной транзакции с записью в `audit_log`.
  2. Поддержка `INCIDENT_RESOLUTION` добавлена в `PostgresAnalyticsService._load_account_cycles` и `get_trade_detail` (синтетический `FillRecord` из парных проводок по `trace_id`, цена из `abs(amount_rub)/(lots*lot_size)`; распределение order-level комиссий выполняется один раз на объединённом списке; инварианты: реальные `fills` = `TRADE` проводки `position_ledger`, сумма `open_lots` открытых циклов = полное сальдо `position_ledger` включая корректировки) и в `build_unitized_nav_series` (прочие типы `entry_type` вне `TRADE`/`INCIDENT_RESOLUTION` по-прежнему fail-closed).
  3. Исправлен жизненный цикл `cash_reservations`: раньше `wal_store` закрывал резервы только при `CANCELED/REJECTED/EXPIRED`, полагаясь на полноту `fills` при `FILLED`. Теперь переход в `FILLED` (`_record_event` и `_record_broker_rpc_outcome`, а также `record_fill` при `new_status == FILLED`) закрывает остаток резерва как `CONSUMED`, а сумма активных резервов в сверке (`reconcile_loop`), портфельных снимках риска (`strategy_service`, `trio_execution`) и аналитике учитывает только `ACTIVE` резервы **нетерминальных** ордеров.
