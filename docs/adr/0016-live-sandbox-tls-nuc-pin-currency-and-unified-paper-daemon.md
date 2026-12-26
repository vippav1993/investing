# ADR-0016: Живой sandbox T-Invest (TLS с пином корня НУЦ РФ, исправление валюты) и единый демон paper-контура

- Статус: принято (реализация проверена живыми вызовами T-Invest Sandbox и интеграционными тестами PostgreSQL)
- Дата: 2026-12-25
- Связанные ADR: ADR-0004 (WAL/SUBMISSION_UNKNOWN), ADR-0005 (L2/kill-switch), ADR-0010 (PostgreSQL WAL/леджеры), ADR-0012 (DbPaperExecutor/PostgresWalStore), ADR-0014 (StrategyEngineService/Outbox/Reconcile/телеметрия), ADR-0015 (Telegram L2/watchdog)

## Контекст

До этого пакета живые вызовы T-Invest Sandbox не выполнялись из-за отсутствия `TINVEST_SANDBOX_TOKEN` в окружении, а интеграционные тесты брокерского транспорта использовали локальный gRPC-стаб и фикстуры с `currency="RUB"` в верхнем регистре. Дополнительно `StrategyEngineService` писал сигналы/решения/телеметрию-строитель и outbox, но не существовало единого долгоживущего процесса, который удерживает вместе цикл стратегии, периодическую телеметрию, периодическую сверку, outbox-доставку L2-карточек и L2 callback-поллер на одном `EmsController`.

## Решение

### 1. TLS к T-Invest только с полной проверкой цепочки и имени хоста; пин корня НУЦ РФ по SHA-256

На этом хосте сервер `sandbox-invest-public-api.tbank.ru:443` предъявляет цепочку `*.tbank.ru → Russian Trusted Sub CA → Russian Trusted Root CA` (НУЦ Минцифры России). Этого корня нет ни в системном хранилище Windows данного ПК, ни во встроенном `roots.pem` gRPC (`CERTIFICATE_VERIFY_FAILED: self signed certificate in certificate chain`).

- `GrpcAioTransport` получает опциональный параметр `root_certificates: bytes | None`. Канал всегда строится через `grpc.aio.secure_channel` + `grpc.ssl_channel_credentials(...)`: `insecure_channel`, отключение проверки сертификата или имени хоста не добавлялись и не допускаются.
- Доверие корню НУЦ РФ задаётся **не слепым доверием сетевому ответу**, а криптографическим пином конкретного публичного сертификата: `RUSSIAN_TRUSTED_ROOT_SHA256 = D26D2D0231B7C39F92CC738512BA54103519E4405D68B5BD703E9788CA8ECF31` (SHA-1 `8FF915CCAB7BC16F8C5C8099D53E0E115B3AEC2F`, срок действия до 2032-02-27). Значение сверено по независимым публичным источникам и с живой цепочкой `tbank.ru`.
- PEM хранится в `infra/certs/russian-trusted-root-ca.crt` (расширение `.crt`, а не `.pem`, поскольку `.gitignore` игнорирует `*.pem`). `pinned_root_certificate_pem` принимает только PEM, чей DER SHA-256 совпадает с пином; `default_grpc_root_certificates` объединяет корни ОС (`ssl.create_default_context` + `load_default_certs`) и только проверенные пином сертификаты.

### 2. Найденный живой проверкой баг валюты `"rub"`

Боевой `SandboxService/GetSandboxPositions` возвращает валюту в нижнем регистре (`currency: "rub"`), тогда как `_BrokerReader.fetch_cash` сравнивал `m.currency == "RUB"` и возвращал `free_cash_rub = 0` при фактических 1 000 000 RUB на счёте (`GetSandboxPortfolio.total_amount_portfolio` при этом показывал `1000000`). `streams.py` уже нормализовал регистр, `read_client.py` — нет.

Исправлено на `m.currency.strip().upper() == "RUB"` и в `positions.money`, и в `positions.blocked` (внутри RUB-суммирования не-RUB валюты по-прежнему не прибавляются к RUB напрямую). Добавлен регрессионный тест с `"rub"`, `"rUb"` и посторонней `"USD"` для обоих клиентов (`TInvestSandboxBrokerClient` и `TInvestBrokerClient`).

### 3. Фактический результат живой проверки T-Invest Sandbox (2026-12-25)

Скрипт `scripts/verify_tinvest_sandbox.py` (токен только из env/`.env` по имени переменной; endpoint строго из `SANDBOX_GRPC_ENDPOINTS`; `check_startup_barriers` для `TradingEnv.SANDBOX`, проверка отсутствия `TINVEST_TOKEN` в окружении):

1. Read-only `GetSandboxAccounts` вернул 0 счетов; флаг `--ensure-funded` открыл sandbox-счёт через `OpenSandboxAccount` (`moex-agent-sandbox`, `account_id` `76ad9f6c-39fe-4716-9dfb-00925d66677a`, статус `ACCOUNT_STATUS_OPEN`) и пополнил его виртуальными рублями через `SandboxPayIn` на 1 000 000 RUB. Повторный запуск с `--target-cash-rub 1000000` взнос **не повторил** (`top_up_skipped_free_cash_already_at_or_above_target`, `paid_in_rub=0`).
2. Полный ордерный smoke (`--order-smoke`) на отдельной временной БД PostgreSQL 16.15 с ревизией `0001_phase0_schema`:
   - Параметры инструмента SBER получены живыми RPC `InstrumentsService/Shares` (`uid e6123145-9665-43e0-8413-cd61b8aa9b13`, лот `1`, шаг `0.01`) и `MarketDataService/GetOrderBook` (`bid 276.92`, `ask 276.94`, коридор `250.99..298.77`). Лимит BUY 1 лот выставлен на `276.87` (ниже лучшего бид, внутри ценового коридора, кратно шагу через `build_compliant_limit_price`).
   - `PeriodicReconcileRunner` против живого `TInvestSandboxBrokerClient` (`BrokerPort`) перед заявкой: `is_clean=True`, `findings_count=0`, `last_reconcile_clean_at` обновлён реальной сверкой (начальный `cash_ledger` синхронизирован с проверенным чтением кэша брокера один раз с пометкой в аудите).
   - Реальный `EmsController` с `PostgresWalStore`, `EngineL2ApprovalConsumer` и `TInvestSandboxExecutionAdapter` (с синхронным `wal_guard`, проверяющим строку `orders` и `order_intents.wal_committed_at` в БД до RPC): nonce из `autonomy_approvals` потреблён атомарно по серверному времени БД, ордер прошёл `EXECUTED_PATH` → `ACKED` на песочнице (`exchange_order_id 45d00c7e-8228-4acd-a802-471da8385504`, `order_request_id` совпал с `idempotency_key`).
   - Брокер подтвердил ордер через `GetSandboxOrders` (`ACKED`, 1 открытый ордер) и резерв денег (`free_cash` снизился с `1000000` до `999722.99`, заблокировано `277.01 RUB`).
   - Отмена через `EmsController.cancel` → `CANCELED` и в БД (`orders.status='CANCELED'`), и на брокере (`open_orders.count=0`, резерв `0`, `free_cash` вернулся к `1000000`).
   - Повторная отправка с тем же nonce (`replay`) отклонена `L2_REJECTED`; в БД осталась ровно **1 строка** `order_intents` и **1** `risk_decisions`. Цепочка `audit_log` проверена `verify_audit_chain` без ошибок. Временная БД после проверки удалена; на sandbox-счёте оставлены 0 открытых ордеров и 0 позиций, 1 000 000 виртуальных RUB.

Живой скрипт намеренно **не входит в pytest CI/DoD** (внешние сетевые вызовы и побочные эффекты на внешнем sandbox должны запускаться человеком явно); его логика проверяется мок-тестами и задокументированным живым прогоном.

### 4. Восстановление пакета заявки для L2 из PostgreSQL и единый `EmsController` в процессе

- `make_db_order_bundle_resolver(engine, account_id=...)` восстанавливает `EmsOrderBundle` строго из БД: строка `signals` + последнее одобренное `risk_decisions` (`ORDER BY decided_at DESC, ingested_at DESC`) + `instruments.asset_type` + текущая сумма `position_ledger.qty_lots_delta` по счёту + серверное время `clock_timestamp()` БД. `Signal` и `RiskDecision` собираются только по полям своих моделей (без колонок `signal_hash`/`trace_id` сигнала).
- `OrderIntent` и `lineage` строятся только через `build_order_intent_submission` с текущим `position_lots`: если позиция изменилась так, что `side_and_effect` даёт другой `position_effect`, функция бросает `ValueError` — resolver возвращает `None`, а не подменяет эффект задним числом. Просроченный интент (`expires_at <= clock_timestamp()`) или просроченный сигнал также отклоняются (`None`). Сверка `order_hash` внутри resolver и повторно в `EmsOrderSubmitter`.
- В `EmsOrderSubmitter`:
  - синхронный `resolver` вызывается через `await asyncio.to_thread(...)`, чтобы короткие SQL-чтения не блокировали event loop;
  - `EmsController` привязывает `l2_identity` к `(request.user_id, request.chat_id)` конкретного нажавшего пользователя (лёгкий новый экземпляр `EmsController` с теми же `executor/wal_store/approval_consumer/clock` и без собственного изменяемого состояния — безопасно при конкурентных callback разных пользователей). Раньше `EmsController` передавал в `approval_consumer` фиксированный `self.l2_identity` из конструктора, из-за чего второй пользователь из whitelist получал бы `L2_REJECTED` при атомарном `UPDATE autonomy_approvals ... WHERE user_id = ...`.
- `TelegramL2Poller.run_forever` помимо `TelegramL2Error` переживает непредвиденные `Exception` с backoff 3 с (ожидание прерывается `stop_event`), не перехватывает `CancelledError`/`BaseException` и делает `await asyncio.sleep(0)` после каждого цикла, чтобы мгновенно отвечающий транспорт не устраивал busy-loop, вытесняя остальные задачи цикла.

### 5. Единый демон paper-контура (`runtime/paper_daemon.py` + `scripts/run_strategy_daemon.py`)

`PaperDaemon` в одном процессе координирует:

- `StrategyEngineService.run` (bounded queue, атомарный коммит баров, сигналов, решений, outbox и курсора).
- Цикл телеметрии (`health_interval_seconds`, по умолчанию 5 с, валидация `0 < x <= 25` — строго ниже порога устаревания 30 с): берёт `build_health_snapshot` через `asyncio.to_thread`, **не трогает** `orderbook_consistent` и `recovery_coordinator_state` и подставляет консервативный `monotonic_quote_age_ms = max(engine_delta_ms, wall_ms_since_last_processed_quote)`. Поэтому остановка потока реально увеличивает возраст котировки и убирает зелёный статус на `/dashboard`, а не замораживается на `VirtualClock`.
- Пере-нумерацию входящего потока `ingest_seq` выше восстановленного из чекпоинта `last_ingest_seq` (`max(strategy_service.last_ingest_seq, initial_ingest_seq)` + монотонный счётчик), чтобы перезапуск демона на потоке с локальными счётчиками не отбрасывал все события как дубликаты `seq <= last_ingest_seq`.
- `PeriodicReconcileRunner` (опционально, только при явно переданном `BrokerPort`): запускает `reconcile_once` сразу и далее по интервалу; `PeriodicReconcileError('BROKER_UNAVAILABLE_RECONCILE_SKIPPED')` логируется и не убивает демон (сверка не помечается чистой, `last_reconcile_clean_at` не трогается, пишется аудит `reconcile_broker_unavailable`). Падение воркера по другой причине (`task_failure`) переводит демон в fail-stop: ставится внутренний `stop_event`, ожидаются воркеры с таймаутом `graceful_stop_timeout_seconds`, зависшие задачи отменяются, результаты всех задач собраны через `gather(..., return_exceptions=True)` (нет незавершённых задач и непрочитанных исключений).
- Outbox L2-карточки (опционально, `l2_card_recipients`): `OutboxRelay` (`topics=[DECISION_OUTBOX_TOPIC]`) + `OutboxConsumer` → `build_l2_outbox_card_handler`. Обработчик пропускает **только** одобренные решения с `autonomy=L2`, `qty_lots >= 1`, `limit_price IS NOT NULL`, `direction != FLAT` и непросроченным `signal.valid_until` (иначе сигналы отклонённых решений, которые `StrategyEngineService` тоже пишет в outbox, порождали бы карточки!). Пара `(user_id, chat_id)` обязана входить в whitelist. Перед выпуском проверяется уже выданная строка `autonomy_approvals` по `(signal_id, order_hash, user_id, chat_id)` — повторная доставка outbox (at-least-once) или перезапуск процесса **не создаёт дубликат карточки**. При ошибке отправки Telegram `TelegramL2Service.issue_and_send` отзывает nonce в БД (`used_at`), обработчик инкрементирует `cards_send_failed` и не роняет весь контур; неотправленная карточка никогда не может быть одобрена. Без `l2_card_recipients` outbox relay не запускается и `published_at` искусственно не проставляется.
- Telegram L2 callback-поллер через `start_telegram_l2_poller_task` внутри того же процесса с тем же `EmsController` — не допускается два независимых процесса с разными `EmsController` на один контур исполнения.

`scripts/run_strategy_daemon.py`:

- Отказывает `TRADING_ENV=live` (exit 2 до чтения БД). Также отказывает `TRADING_ENV=sandbox` и любым значениям кроме `paper` в этом CLI: исполнение здесь локальное `DbPaperExecutor`, и маркировать локальные paper-fills как «брокерский sandbox» было бы подменой provenance. Живой брокерский sandbox проверяется отдельным скриптом `verify_tinvest_sandbox.py` через `TInvestSandboxExecutionAdapter`.
- Базовый `EmsController` строится с `l2_identity=None`: прямой `ems.submit` на L2 в обход `EmsOrderSubmitter` падает с `L2_APPROVAL_REQUIRED` (дополнительный предохранитель). Заявки в контур попадают только через человека по L2 (демон сам заявки не исполняет: `StrategyEngineService` не вызывает EMS).
- Начальный кэш записывается один раз на `account_id` детерминированным `entry_id` (`daemon-initial-deposit:{account_id}`, `settlement_date` = текущая дата МСК как уже расчитанный остаток открытия) — перезапуск не задваивает кэш (`PostgresLedgerStore` проверяет идентичность записи и возвращает `duplicate=True`). Сделки расчитываются по T+1 через `settlement_date_for`.
- Источники CLI: `synthetic-live` (поток с меткой provenance `synthetic-live-daemon-*`, `timeframe` по умолчанию `1m` — честно маркирован синтетический поток, не выдаётся за рыночную ленту MOEX) и `postgres-bars` (бары из таблицы `bars` через штатный загрузчик). В CLI не подключён внешний `BrokerPort`, поэтому `reconcile_runner=None` и `last_reconcile_clean_at` не выставляется ради зелёного индикатора: локальный paper-контур без независимого брокера честно не получает зелёное «сверено с брокером».

## Последствия и ограничения

- Дашборд зелёный `OK` требует одновременно: свежий снапшот (`<=30 с`), `monotonic_quote_age_ms <= 1000 мс`, `orderbook_consistent=True`, `recovery_coordinator_state=READY`, `kill_switch=NORMAL`, нет открытых инцидентов, `last_reconcile_clean_at IS NOT NULL` и есть бары. Поэтому для живого зелёного контура на длительные 4 недели нужен реальный поток котировок с каденсом `<1 с` и реальный `BrokerPort` для периодической сверки (подключение T-Invest `MarketDataPort` + брокерского `BrokerPort` в демоне — следующий интеграционный шаг после стабилизации VPS/WSL-среды).
- Исторический `postgres-bars` replay в демоне сдвигает `VirtualClock` стратегии на исторические даты; L2-намерения для старых `decided_at` просрочены по настенным часам БД и DB-resolver их честно не исполняет (`expires_at <= clock_timestamp()` → отказ). Для replay предназначен `scripts/run_paper_replay.py`.
