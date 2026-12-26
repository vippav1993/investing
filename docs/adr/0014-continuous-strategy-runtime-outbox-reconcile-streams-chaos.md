# ADR-0014 — Непрерывный Strategy Engine с bounded queue и outbox, сверка, персистентная телеметрия, стримы T-Invest и сетевые chaos-тесты

- Статус: Принято (Фаза 1, 2026-12-25). Создаёт долгоживущие рантайм-примитивы Фазы 1 в пакете `moex_agent/runtime/` и
  маппинг стримов ордеров/сделок T-Invest в существующий WAL/леджер. Схема БД остаётся `0001_phase0_schema`,
  `config/risk_limits.yaml` и FSM OMS не меняются. Живой T-Invest sandbox и реальные деньги **не подменяются**
  локальными сетевыми тестами: наши сетевые chaos-испытания идут через настоящий gRPC/TCP на `127.0.0.1` с реальным
  `TInvestSandboxExecutionAdapter`, но против локального управляемого сервера и TCP fault-proxy. Пакет `runtime`
  никогда не импортирует `agents` (LLM-агенты остаются `Literal[False]`).

## 1. Непрерывный Strategy Engine (`runtime/strategy_service.py`)

`StrategyEngineService` превращает поток баров в детерминированные решения Risk Kernel с атомарной записью результата
в PostgreSQL — вместо только ручного запуска `PostgresPaperSession` (которая сохраняется для сессионного paper replay).

- **Граница сигналов и ордеров**: сервис пишет в `bars`, `instruments`, `signals`, `risk_decisions`, `outbox_events` и
  checkpoint курсора в `audit_log`. Сам по себе движок решений **не создаёт `order_intents` и не вызывает брокера**:
  передача решения в исполнение идёт через транзакционный `outbox_events` с `topic = "risk.decision"` и
  `dedup_key = f"risk-decision:{decision.decision_id}"`. Режим `L1` даёт `approved = False` с правилом `L1_SIGNALS_ONLY`
  — сигналы-only поведение гарантировано как схемой `risk_decisions`, так и триггером `order_intents` БД. Проверки
  `DECISION_SIGNAL_MISMATCH` и `LIMITS_HASH_MISMATCH` отсекают рассинхрон решения и сохранённых лимитов до коммита.
- **Одна транзакция `synchronous_commit=on`**: запись бара, сигнала (с защитой `SIGNAL_IMMUTABLE_CONFLICT`), решения
  (`DECISION_IMMUTABLE_CONFLICT`), строки outbox (`ON CONFLICT (dedup_key) DO NOTHING` — идемпотентность переотправки),
  версии `risk_limits_versions` (`LIMITS_VERSION_CONFLICT` при несовпадении sha) и checkpoint курсора в `audit_log`
  происходит в **одной** транзакции SQLAlchemy (`engine.begin()`). Тест с инжекцией сбоя (`before_commit_hook`,
  моделирующий ошибку диска/аудита перед коммитом) подтверждает полный откат: в БД нет ни `signals`, ни `risk_decisions`,
  ни `outbox_events`, ни продвинутого курсора.
- **Bounded `asyncio.Queue` и backpressure**: `maxsize` очереди строго `> 0` (`STRATEGY_QUEUE_MUST_BE_BOUNDED` иначе),
  инструменты не пустые (`STRATEGY_INSTRUMENTS_EMPTY`), `code_version` длиной от 7 символов (`CODE_VERSION_INVALID`).
  Публикация в очередь использует `asyncio.wait_for(queue.put(...), timeout=queue_put_timeout_seconds)` — при полной
  очереди выбрасывается `StrategyServiceError("STRATEGY_QUEUE_BACKPRESSURE_TIMEOUT")` вместо бесконтрольного роста
  памяти или молчаливого сброса событий. Бар без `ingest_seq` отклоняется `INGEST_SEQ_MISSING`.
- **Восстановление курсора и порядка истории при рестарте**: курсор последнего обработанного `ingest_seq` читается из
  `audit_log`, история баров подгружается из `bars` и **сортируется по `start_ts`** (а не по порядку записи или
  `ingest_seq`): поздно доставленный бар с большим `ingest_seq`, но старым `start_ts`, не встаёт в конец окна индикаторов
  и не ломает SMA/RSI/ATR. Встроенный `build_health_snapshot()` формирует снапшот телеметрии для публикации.

## 2. Транзакционный outbox (`runtime/outbox.py`)

- SQL вставки `insert_outbox_event_sql` использует `ON CONFLICT (dedup_key) DO NOTHING` и проверяет заголовки: ключи
  заголовков с секретами (`token`, `authorization`, `password` и т.п., регистронезависимо) запрещены — секреты никогда
  не попадают в outbox payload/headers и не уходят во внешние потребители.
- **`OutboxRelay`**: читает недоставленные строки `outbox_events` (`published_at IS NULL`) в порядке очереди и кладёт
  их в **bounded** очередь доставки (конструктор требует `maxsize > 0`, иначе `OUTBOX_QUEUE_MUST_BE_BOUNDED`). При
  переполнении очереди relay применяет `wait_for` backpressure с таймаутом — строки БД при этом не теряются и не
  помечаются отправленными. Поле `published_at` проставляется **только после фактической доставки** в sink (`mark
  published` отдельной короткой транзакцией), а не при чтении из таблицы. Методы `pump_once()` (один пакет — удобно для
  тестов и встраивания в цикл) и `run()` (длительный цикл с graceful stop).
- **`OutboxConsumer`**: реализует семантику **at-least-once с идемпотентным потребителем** — LRU-кэш дедупликации по
  `outbox_id` отсекает повторную доставку того же сообщения внутри потребителя; при исключении обработчика повторяет до
  `max_handler_attempts`, после исчерпания попыток бросает явный `OutboxConsumerError` (сообщение не теряется молча и
  не «выбрасывается» как необработанное).

## 3. Периодическая сверка (`runtime/reconcile_loop.py`)

`PeriodicReconcileRunner` оборачивает существующий `risk.reconcile.ReconcileService` (без дублирования алгоритмов
сравнения позиций/кассы/ордеров и без нового кода правил риска — `runtime` вне контракта доменов может импортировать
`risk` и `execution`):

- Вызывает `compare` и `persist`. Важная деталь реализации: `ReconcileService.persist` работает с **psycopg**
  соединением и сам вызывает `conn.commit()`/`conn.rollback()`, поэтому раннер передаёт ему `raw.driver_connection`
  из SQLAlchemy `raw_connection()` — иначе ошибка типов/драйвера привела бы к неперсистентной сверке.
- При недоступности API брокера раннер **не трогает** `kill_switch_state.last_reconcile_clean_at` (не создаёт ложное
  подтверждение свежей сверки), пишет аудит о пропуске и выбрасывает `PeriodicReconcileError(
  "BROKER_UNAVAILABLE_RECONCILE_SKIPPED")` — вызывающий контур видит, что сверка не подтверждена, и здоровье не становится
  зелёным без `last_reconcile_clean_at`. При `CRITICAL` расхождении `ReconcileService` штатно вставляет `reconcile_incidents`
  и переводит `kill_switch` в `HALT_NEW` (`TECH_RECONCILE_MISMATCH`) с сохранением леджера без перезаписи.
- `ReconcileLoopStats` — модель со `ConfigDict(extra="forbid")` без `frozen=True` (счётчики цикла мутабельны по ходу работы).

## 4. Персистентная телеметрия здоровья и честный `/context` (`runtime/telemetry.py` + `analytics`)

Снимает ограничение ADR-0011, при котором поля телеметрии в `/context` всегда были `null`, а зелёный статус был невозможен.

- **`RuntimeHealthSnapshot`** (`extra="forbid"`, `frozen=True`): `orderbook_consistent: bool`,
  `monotonic_quote_age_ms: Decimal >= 0` (возраст котировки строго по **монотонным** часам — устойчив к NTP-скачку),
  `recovery_coordinator_state` ∈ `BOOT`/`RECONCILING`/`READY`/`SAFE_WAIT`/`HALT_NEW`, `risk_halt_ms_total`,
  `order_path_latency_ms_p50`/`p95`/`p99` (`None` по умолчанию), `duplicate_orders_total`, `unauthorized_orders_total`,
  `sample_count`, `source_service`. `latency_percentiles_ms` считает перцентили интерполяцией на отсортированных samples
  (для пустого списка возвращает три `None`, не `0`).
- **Хранение**: `publish_health_snapshot(engine, snapshot, occurred_at=...)` пишет append-only строку в `audit_log` с
  `event_type = 'runtime_health_snapshot'` и `HEALTH_SNAPSHOT_EVENT_TYPE` через `append_audit_sqlalchemy` — телеметрия
  встроена в существующую криптографическую хеш-цепочку `audit_log` и проверяется `verify_audit_chain`. Новые таблицы
  не нужны, схема `0001_phase0_schema` неизменна.
- **Чтение в `analytics/service.py`**: `_context_health_block` вызывается **внутри** существующего снапшота
  `REPEATABLE READ READ ONLY` в `_get_context_sync` и читает `audit_log` прямым SQL (`WHERE event_type =
  'runtime_health_snapshot' ORDER BY ... DESC LIMIT 1`), не импортируя `runtime` (7-й контракт `analytics` KEPT):
  - **Нет строк телеметрии в БД**: возвращается ровно прежний JSON-контракт (прежние статусы и `null` живых полей) —
    все прежние тесты аналитики и UI проходят без изменения ожиданий.
  - **Свежий снапшот** (возраст по `occurred_at` относительно `as_of` снапшота `<= telemetry_stale_after_seconds`,
    по умолчанию 30 с): отдаёт живые `orderbook_consistent`, `monotonic_quote_age_ms`, `recovery_coordinator_state`
    и счётчики/латентность. `status = "OK"` и `healthy_confirmed = True` выставляются **только при одновременном
    выполнении всех условий**: `kill_switch.mode == 'NORMAL'`; `unresolved_count == 0` по `reconcile_incidents`
    (`status <> 'RESOLVED'`); `reconcile_confirmed_clean == True` (наличие подтверждённой чистой сверки
    `last_reconcile_clean_at` и отсутствие открытых инцидентов — простого нуля инцидентов без сверки недостаточно);
    наличие рыночного бара в БД; `orderbook_consistent == True`; `recovery_coordinator_state == 'READY'`; и
    `monotonic_quote_age_ms <= telemetry_max_quote_age_ms` (по умолчанию 1000 мс).
  - **Устаревший снапшот**: `status = "DATA_PRESENT_TELEMETRY_STALE"`, `healthy_confirmed = False`, а живые поля
    (`orderbook_consistent`, `monotonic_quote_age_ms` и т.п.) обнуляются в `None` — старые данные никогда не показываются
    как текущее состояние стакана. Свежий, но нездоровый снапшот при нормальном риске даёт `TELEMETRY_PRESENT_NOT_HEALTHY`
    (не `OK`), при `kill_switch != NORMAL` — `RISK_HALT`, при нерешённых расхождениях — `RECONCILE_INCIDENTS`.
- **UI (`dashboard.js`)**: бейдж `#health-badge` получает класс `badge-ok` и текст `«Здоровье: OK (свежая телеметрия)»`
  только при `health.status === "OK" && health.healthy_confirmed === true`; устаревшая телеметрия показывает жёлтый
  бейдж «Здоровье: телеметрия устарела», `#telemetry-note` обновляется серверным `health.note` и списком недоступных полей.

## 5. Маппинг стримов T-Invest (`brokers/tinvest/streams.py`, `PostgresOrderStreamIngestor`)

Реализованы `ingest_order_state(OrderStateStreamResponse, reported_cumulative_commission_rub=None)`,
`ingest_trades(TradesStreamResponse)`, `flush_pending_trades()`, чистые правила `StreamSeqGate` и
`decide_order_id_history_kind`, модель результатов `StreamIngestResult` и `StreamMapperError(code, detail)`.

### 5.1 Единицы proto, лотность и комиссии (сверено с реальными `.proto`/`.pyi`)

- **`OrderTrade.quantity` — это штуки, не лоты**: количество лотов = `quantity // lot_size`, где `lot_size` — строго
  PIT из `instrument_params_history` на `trade_ts` (`available_ts <= trade_ts`), либо поле `OrderState.lot_size` (`> 0`),
  если истории в БД нет. Дефолт `1` **не применяется**. При `quantity_shares <= 0` или `quantity_shares % lot_size != 0`
  выбрасывается `StreamMapperError("TRADE_QTY_NOT_WHOLE_LOTS")` — округление штук до лотов запрещено.
- **Проверка всего кадра до записей**: все сделки кадра валидируются на пустой `trade_id`, наличие лотности и кратность
  лоту **до** вставки `order_id_history` или вызова `ledger_store.record_fill`. Кадр с одним бракованным fill не оставляет
  ни частичных fills, ни записей истории ID (проверено тестом: 15 штук при лоте 10 отклоняются как полный no-op).
- **Комиссии потока — не выдумываются**: во вложенном `OrderStateStreamResponse.OrderState` **отсутствует** поле
  `executed_commission` (проверено в `orders_pb2.pyi` — поле есть только у верхних `GetOrderState`/`PostOrderResponse`),
  а у `OrderTrade` нет per-trade комиссии. Поэтому `fills.commission_rub` из потока ставится `0` (известное ограничение
  источника), а кумулятивная комиссия ордера учитывается **только** из явно переданного параметра
  `reported_cumulative_commission_rub` (например из результата `GetOrderState`/`PostOrderResponse` или отчёта брокера):
  считается уже проведённая по ордеру сумма `SUM(cash_ledger.amount_rub)` по `entry_type='COMMISSION'` и метке
  `note = f"order_stream_exec_comm:{order_uuid}"`, и постится только положительная дельта `reported_total - already`
  с детерминированным `entry_id` (`ON CONFLICT (entry_id) DO NOTHING`), `ref_fill_id = NULL`, аудитом
  `stream_commission_delta_posted` и `synchronous_commit=on` в одной транзакции. Повторная подача того же кумулятивного
  значения даёт дельту `0` и не создаёт проводок. В тесте две дельты `15.00` и `7.50` дают сумму в `cash_ledger` ровно
  `-22.50` без задвоения.

### 5.2 Три ID и история идентификаторов (`order_id_history`)

- `order_id_history` хранит `id_kind` ∈ `EXCHANGE` / `PROVISIONAL_INTERNAL` и `id_value` с
  `ON CONFLICT (order_uuid, id_kind, id_value) DO NOTHING`. Правило `decide_order_id_history_kind` отличает внутренний
  предварительный идентификатор от биржевого `order_id` и распознаёт переиздание биржевого ID (reissue: новый
  `EXCHANGE` ID при уже известном другом `current_exchange_order_id` → `is_new_exchange_reissue = True`).
- `PROVISIONAL_INTERNAL` ID **никогда не перезаписывает** `orders.current_exchange_order_id`. Новый `EXCHANGE` ID при
  reissue обновляет указатель `orders.current_exchange_order_id`, а старый биржевой ID сохраняется в истории (тест
  проверяет наличие истории записей и запрет перезаписи provisional). Уникальный частичный индекс
  `uq_orders_account_exchange_id` на `(account_id, current_exchange_order_id)` соблюдается.
- Привязка кадра к внутреннему ордеру идёт по известному `order_request_id` (`idempotency_key` внутреннего интента) или
  уже записанной связи `order_id` в истории, с обязательной проверкой идентичности: несовпадение `account_id`,
  `instrument_uid` или стороны с внутренним ордером даёт `StreamMapperError` (`ORDER_ACCOUNT_MISMATCH`,
  `ORDER_INSTRUMENT_MISMATCH`, `ORDER_SIDE_MISMATCH`), валюта приводится к `upper()` и обязана быть `RUB`.

### 5.3 Дедуп fills в `PostgresLedgerStore` — исправленный дефект раннего `OverfillError`

При интеграционном тесте выявлен реальный дефект идемпотентности `ledger_store.py`: `apply_fill_lots(qty_lots,
filled_qty_lots, fill.qty_lots)` вызывался **до** `INSERT ... ON CONFLICT DO NOTHING` и проверки дубликата. Когда
`filled_qty_lots` уже равен полному `qty_lots` ордера, повторная доставка того же fill падала в `apply_fill_lots` с
`OverfillError` (`Cumulative fills 4 exceed requested 2 lots`) ещё до того, как БД могла вернуть `rowcount = 0` и
вызвать `_existing_fill_result`.

Исправление в `src/moex_agent/execution/ledger_store.py`: под уже взятой блокировкой `SELECT ... FROM orders ... FOR UPDATE`
сразу после проверки `FILL_ORDER_MISMATCH` выполняется `SELECT 1 FROM fills WHERE account_id = :account_id AND trade_id =
:trade_id`. Если строка существует — немедленный возврат `self._existing_fill_result(conn, fill, fill_id)`, где
по-прежнему проверяется полное равенство payload существующего fill и при подмене того же `trade_id` другим объёмом/ценой
выбрасывается `DUPLICATE_TRADE_ID_CONFLICT`. Старый бэкстоп `ON CONFLICT DO NOTHING` и обработка `rowcount == 0` сохранены.
В результате дубли стрима возвращают `FillStoreResult(duplicate=True)` без исключений, без повторных проводок в
`position_ledger`/`cash_ledger` и без лишних событий аудита `fill_recorded` (проверено тестами: `fills_n == 2`,
`pos_net == 2` на два уникальных fill по 1 лоту и ноль приращений позиции от повторов кадров).

### 5.4 Внешние сделки, буфер fill-before-ACK и статусы

- **Внешний неизвестный ордер**: если `TradesStream` пришёл с `order_id`, по которому нет привязки к внутреннему ордеру
  и нет открытого внутреннего ордера-кандидата на том же счёте/инструменте/стороне (`_has_open_candidate_order`
  исключает терминальные `FILLED`, `CANCELED`, `REJECTED`, `EXPIRED`), поток **не создаёт** внутренний `orders` и **не
  пишет** в `fills`. Он записывает ровно одну запись аудита `external_order_stream_observed` на внешний ордер
  (повторный кадр не плодит аудит) и возвращает `StreamIngestResult(known_internal_order=False)`. Обнаружение таких
  внешних ручных сделок в учётном контуре выполняется сверкой `ReconcileService` по операциям брокера (вид сверки
  `EXTERNAL_TRADE` — `CRITICAL` → `HALT_NEW` без перезаписи `position_ledger`/`cash_ledger` — проверено на живой БД).
- **Fill до ACK и поздний ACK**: `TradesStream` без `order_request_id` по ордеру, чей `order_id` ещё не привязан, при
  наличии живого внутреннего кандидата буферизуется в памяти инжестора (`reason_code =
  "TRADES_BUFFERED_AWAITING_ORDER_ID_BINDING"`). После `ingest_order_state` (который несёт и `order_id`, и
  `order_request_id`, связывая их в БД) вызывается автоматический сброс буфера через `flush_pending_trades()` — fill
  проводится через `PostgresLedgerStore` и ордер переходит в `PARTIALLY_FILLED` **до** прихода RPC-ответа ACK.
- **`record_broker_rpc_outcome` в WAL**: в `PostgresWalStore` добавлен публичный метод
  `record_broker_rpc_outcome(event: OrderEvent) -> OrderStatus` (и `EmsController.submit`/`cancel` вызывают его через
  `getattr`, оставляя прежнюю ветку `record_event` для unit-моков). Он под `FOR UPDATE OF o` перечитывает текущий статус
  из БД: терминальный статус БД никогда не перезаписывается; совпадающий статус — no-op; переход `ACKED` (результат
  запоздалого ответа `PostOrder`), когда поток/леджер уже довели ордер до `PARTIALLY_FILLED`, пропускается без отката
  и без ошибки (пропуск позднего ACK по стриму, статус остаётся `PARTIALLY_FILLED`); иначе строится **валидный** FSM
  переход от текущего статуса БД с новым детерминированным `event_id` и обновлением `orders`/резервов/outbox/аудита.
- **Anti-catch-up**: статусы проверяются через `is_terminal(current)` и `can_transition(current, target)` — старые
  переходы (например `NEW`/`ACKED` после `PARTIALLY_FILLED`) пропускаются со счётчиком `stale_status_skipped`, дубли
  не порождают дублирующих событий. `StreamSeqGate` принимает `source_seq` только строго больше последнего внутри
  одного соединения (`accept` отклоняет `9` и повтор `10` после `10`) и сбрасывает состояние при переподключении
  (`on_disconnect`/`on_connect` — после reconnect начальный `source_seq` снова допустим, а от дублей сообщений защищает
  дедуп `trade_id` в леджере). Переход `SUBMISSION_UNKNOWN → SENT` остаётся строго запрещённым в FSM (`can_transition`
  равен `False`), а `SUBMISSION_UNKNOWN → ACKED` разрешён и используется для подтверждения восстановленного ордера.

## 6. Массовые отмены в `CANCEL_ONLY` и выход при `EXIT_BLOCKED_BY_MARKET`

- **`execution/mass_cancel.py`** (`TokenBucket`, `MassCancelCoordinator`, `OrderToCancel`, `MassCancelReport`):
  - `TokenBucket(rate_per_minute, burst)` работает на **монотонных** наносекундах (`try_acquire(now_mono_ns, amount)`,
    `deficit_seconds`) — скачок wall clock не позволяет выстрелить лишнюю пачку отмен и не превышает квоту API брокера.
  - `MassCancelCoordinator` (требует `executor` или инжектируемый `cancel_fn` — иначе `CANCEL_TRANSPORT_MISSING`,
    `max_rounds >= 1`) выполняет раунды `run_cancel_only`: рассылает отмены по активным ордерам с учётом token-bucket
    (при исчерпании токенов выдерживает `deficit_seconds` на монотонных часах — без шторма API), затем проверяет
    фактический статус отмены через `_confirm_status`, не считая отправку запроса подтверждением отмены.
  - Итоговый `reason_code` в `MassCancelReport` честно отражает исход: `ALL_ACTIVE_CANCELLED_CONFIRMED` (только когда
    активных ордеров действительно не осталось), `SUBMISSION_UNKNOWN_UNRESOLVED` (есть неразрешённый `SUBMISSION_UNKNOWN`
    — эскалация в `REDUCE_ONLY` при таком статусе не даёт права считать отмены завершёнными) и `ACTIVE_ORDERS_REMAIN`
    (исчерпан бюджет раундов — активные заявки ещё живы). Переход `CANCEL_ONLY → REDUCE_ONLY` в риск-политике допускается
    только после фактического снятия активных заявок (существующий `escalate_cancel_only_to_reduce_only` из ADR-0005).
- **`execution/exit_blocked.py`** (`evaluate_exit_market`, `ExitBlockedRetryController`):
  - `ExitMarketState` (`trading_status_name`, `bid_price`/`ask_price`, `limit_up`/`limit_down`, `limit_order_available`)
    оценивается для `side` закрывающей заявки: при `EXIT_BLOCKED_BY_MARKET` возвращаются `blocked=True`,
    `reason_code="EXIT_BLOCKED_BY_MARKET"`, конкретный `sub_reason` и флаг `retryable` для:
    прижатия цены к планке без встречного стакана (`limit_up`/`limit_down`), аукционных статусов (`_AUCTION_STATUSES`),
    торговой паузы/закрытия сессии (`_HALT_STATUSES`), дилерских статусов (`_DEALER_STATUSES`, где лимитный ордер биржи
    не работает в обычном режиме), отсутствия встречной котировки и `limit_order_available == False`. На нормальном
    стакане (`SECURITY_TRADING_STATUS_NORMAL_TRADING` с встречными ценами вне планки) возвращается `blocked=False`.
  - `ExitBlockedRetryController` работает **только** на монотонных часах `ClockPort.monotonic_ns()` (NTP-скачок не
    сбрасывает и не ускоряет расписание): ограничивает минимальный интервал между попытками (`min_interval_ms`, дефолт
    500 мс), считает capped exponential backoff (`initial_backoff_ms * 2^attempt` ограничен `max_backoff_ms = 30 000` мс)
    и отслеживает бюджет ожидания: при `waited_seconds >= max_wait_seconds` (120 с) или `attempts >=
    max_attempts_before_escalation` (20) выставляет `escalate_to_operator=True` и `escalation_action =
    "HALT_NEW_AND_OPERATOR_ALERT"` — вместо бесконечного штурма брокерского API на залипшем инструменте. При успешном
    исполнении выхода `reset(key)` очищает состояние ключа.

## 7. Сетевые chaos-испытания на настоящем TCP/gRPC и живом PostgreSQL

### 7.1 TCP fault-proxy (`runtime/tcp_fault_proxy.py`)

`TcpFaultProxy` — реальный асинхронный TCP-прокси, слушающий **только** `127.0.0.1` (попытка биндить другой интерфейс
отклоняется `ValueError` в конструкторе) и пересылающий байты между клиентским `grpc.aio` каналом и локальным upstream
`grpc.aio` сервером. Мутабельный `TcpFaultRule` позволяет менять правила на живом прокси без перезапуска сокетов:

- `delay_downstream_ms` — задержка ответов сервера клиенту (брокер принял заявку, клиент ждёт и получает таймаут);
- `blackhole_responses` — чтение и выбрасывание байтов ответов (клиент видит полную тишину до таймаута);
- `disconnect_after_ms` — закрытие TCP-соединений через заданное время после принятия соединения;
- `reject_new_connections` — немедленное отклонение новых TCP-соединений (сетевой раздел до handshake).

Исправлен дедлок закрытия прокси: `close()` сначала останавливает приём новых соединений (`srv.close()`), затем отменяет
задачи обработчиков соединений и ожидает их с таймаутом 2 с, и только затем ждёт `srv.wait_closed()` (ранее ожидание
`wait_closed()` до отмены открытых соединений зависало). На Windows также учтено, что закрытие `StreamWriter` выполняется
безопасно с подавлением уже ожидаемых ошибок сокета.

### 7.2 Две инфраструктурные ловушки, пойманные реальными тестами

1. **Глобальный пул subchannel в gRPC C-core**: два независимых `grpc.aio.insecure_channel(proxy.endpoint)` с одинаковым
   `target` и аргументами разделяют **одно физическое TCP-соединение** через процесс-wide subchannel pool. Поэтому канал
   `channel_dc`, созданный для сценария обрыва, отправил RPC по ранее открытому через прокси соединению, на котором правило
   `disconnect_after_ms` ещё не действовало — клиент получил `ACKED` вместо разрыва. Трассировка `PROXY ACCEPT` это
   доказала (весь тест проходил по одному принятому сокету). Решение: канал создаётся с опцией
   `("grpc.use_local_subchannel_pool", 1)` (собственный пул subchannel у канала — гарантированно своё TCP-соединение), а
   правило `disconnect_after_ms` вооружается прямо в `wal_guard` — строго после коммита WAL и перехода в `SENT`, за
   миллисекунды до сетевого RPC, исключая гонку с длительностью предварительных DB-запросов.
2. **Несуществующее поле `PostOrderResponse.currency`**: тестовый сервер передавал `currency="rub"` в конструктор
   `PostOrderResponse`, у которого этого поля нет — сервер падал с `ValueError`, а клиент получал `StatusCode.UNKNOWN`
   (`reason_code = BROKER_POST_REJECTED:UNKNOWN` вместо ожидаемого ACK). Исправлено конструирование ответа строго по
   полям `orders.proto`.

### 7.3 Состав и результаты испытаний на живой PostgreSQL

Тесты `tests/brokers/test_tinvest_streams_and_chaos.py` (3 интеграционных теста, все зелёные) используют **настоящий**
`grpc.aio.server` на `127.0.0.1` с сервисерами `SandboxService`, `OrdersService` (`GetOrderState`) и
`OrdersStreamService` на сгенерированных из запиненных `.proto` стабах, настоящий `GrpcAioTransport` через TCP-прокси,
настоящий `TInvestSandboxExecutionAdapter` (боевой клиентский класс пакета `brokers`, не мок), настоящий `EmsController`,
`PostgresWalStore`, `PostgresLedgerStore`, `EngineL2ApprovalConsumer` и настоящие вставки nonce в `autonomy_approvals`
— всё под **ограниченной ролью `NOSUPERUSER`** приложения на отдельной тестовой БД. После сценариев вызывается
`verify_audit_chain` по всей `audit_log` — хеш-цепочка цела:

1. **Чистый базовый путь и повтор L2**: WAL и `SENT` в БД до RPC (`wal_guard` видит статус `SENT` в БД), заголовок
   `authorization: Bearer` передан, ордер получает `ACKED`, `post_calls == 1`. Повтор того же nonce в EMS отклоняется
   `L2_REJECTED` (`post_calls` не вырос — до сети не дошло).
2. **Таймаут после принятия заявки**: сервер записал ордер и задержал ответ (`post_response_delay_s = 0.8` с при
   таймауте клиента `0.12` с) → ордер в БД `SUBMISSION_UNKNOWN`, у брокера ордер с нашим `order_id` (`idempotency_key`)
   существует (проверено `GetSandboxOrderState`), ровно **1** сетевой `PostOrder` (авто-retry отсутствует,
   `classify_retry` для `PostOrder` `DEADLINE_EXCEEDED` возвращает `should_retry = False`), последующий стрим
   `OrderState` (`NEW`) переводит `SUBMISSION_UNKNOWN → ACKED` по законной дуге FSM.
3. **30057**: бизнес-код `30057` в ответе `ALREADY_EXISTS` на повторной подаче `PostOrder` →
   `post_result_requires_submission_unknown` равен `True`, `ev_57.to_status == SUBMISSION_UNKNOWN`,
   `reason_code == "BROKER_POST_UNKNOWN:ALREADY_EXISTS"`, число уникальных ордеров у брокера не выросло (дубликат не создан).
4. **Обрыв после PostOrder**: `disconnect_after_ms = 120` мс на выделенном subchannel-пуле канале при задержке ответа
   `0.7` с → клиент получил `UNAVAILABLE`, ордер в БД и в памяти EMS приведён в `SUBMISSION_UNKNOWN` при том, что брокер
   ордер принял и хранит (`str(idempotency_key) in by_request_id` и подтверждён `GetSandboxOrderState`). После снятия
   правил прокси канал восстанавливает связь (heal и проверка `GetSandboxOrderState`).
5. **Ошибка записи аудита/диска до сети**: инжекция `broken_audit` в `PostgresWalStore` бросает `RuntimeError("audit disk full")`
   внутри транзакции → исключение выходит наружу, строка `order_intents` в БД отсутствует (полный откат) и **число сетевых
   `PostOrder` не увеличилось ни на один** (без WAL в сеть не уходит ни одного байта).
6. **Дедуп, лотность, комиссии, ID-история и внешние ордера**: проверены кратность штук (`TRADE_QTY_NOT_WHOLE_LOTS` без
   побочных записей), перевод 10 штук в 1 лот по PIT `lot_size=10`, дельта комиссий `15.00 + 7.50 = 22.50` (`cash_ledger`
   сумма `-22.50`), подавление повторного кадра и протухшего статуса `NEW` после `PARTIALLY_FILLED`, правила истории
   `PROVISIONAL_INTERNAL`/`EXCHANGE` и reissue, 2 уникальных fill и `pos_net == 2` без дублей от повторов, терминальный
   статус не откатывается, неизвестный внешний ордер даёт `known_internal_order=False`, `0` созданных внутренних ордеров
   с его `exchange_id` и **1** запись аудита `external_order_stream_observed` на повторы, `StreamSeqGate` отклоняет
   немонотонные `source_seq` и корректно сбрасывается на reconnect.
7. **Fill до ACK, reconnect, скачок wall clock, внешняя сделка**: кадр сделок по `order_id` приходит **до** `ACK` от
   RPC (`hold_ack_event` держит ответ сервера): кадр сначала буферизуется ожиданием привязки `order_id`, затем приходит
   `OrderStateStream` с привязкой `order_request_id` и `order_id`, буфер сбрасывается и fill проводится в `fills` и
   позицию — ордер в БД становится `PARTIALLY_FILLED` ещё до того, как ответ RPC отпущен. После `hold_ack_event.set()`
   запоздалый ответ RPC (`ACKED`) через `record_broker_rpc_outcome` не откатывает статус обратно. Reconnect стрима с
   повторной доставкой тех же `trade_id` не создаёт дублей fills и не меняет позицию повторно. Скачок `VirtualClock.jump_wall`
   на часы не меняет `quote_age_ms`, рассчитанный по монотонным часам (`quote_age_ms` по монотонным часам не зависит от
   `jump_wall`), L2 consume идёт по серверному `clock_timestamp()` БД и проходит независимо от сдвига `VirtualClock`,
   `verify_audit_chain` валидна. Внешняя сделка на счёте (несовпадение внутренней позиции и позиции брокера) через сверку
   выявляется как инцидент (`EXTERNAL_TRADE`/`CRITICAL`) и переводит `kill_switch` в `HALT_NEW` с сохранением исходных
   записей `position_ledger` (перезаписи леджера нет — append-only).

### 7.4 Чем эти испытания НЕ являются

- Это не живой sandbox T-Invest: сервер локальный (`127.0.0.1`), его сценарии отказов управляемы. Живая проверка
  sandbox-контура `sandbox-invest-public-api.tbank.ru:443` с токеном оператора (настройка песочницы, реальные очереди
  `OrdersStreamService`/`TradesStream`, реальные тарифы и квоты) остаётся внешним пунктом и не засчитывается этим ADR.
- Для оценки PnL стратегии потоковые и replay данные не смешиваются: в `analytics` потоковые `fills` из стримов несут
  `commission_rub = 0` (комиссии потока учитываются отдельными дельтами в `cash_ledger`), что следует учитывать при
  чтении суммы `fills.commission_rub` против `cash_ledger` (в ежедневном отчёте пакета E обе суммы выведены отдельными
  подписанными полями).
