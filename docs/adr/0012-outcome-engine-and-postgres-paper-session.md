# ADR-0012 — Outcome Engine для `signal_outcomes` и paper-сессия с персистентностью в PostgreSQL

- Статус: Принято (Фаза 1, 2026-12-25). Реализует доменный расчёт исходов сигналов после горизонта и событийную
  paper-сессию, которая проходит настоящий путь `BaselineStrategy → Risk Kernel → EmsController → PostgresWalStore →
  PostgresLedgerStore → PostgresOutcomeStore`. Не открывает live-торговлю, не добавляет торговых HTTP-маршрутов,
  не включает LLM-агентов и не считает Фазу 1 закрытой. Результаты приёмки этого пакета (380 тестов) являются итоговыми
  на 2026-12-25 и обновляют промежуточные счётчики предыдущих ADR.

## 1. Почему отдельный `DbPaperExecutor`, а не прямое соединение `PaperExecutionAdapter` с WAL-хранилищем

`PaperExecutionAdapter` (`execution/paper.py`) хранит внутренний журнал заявок в памяти и назначает `order_uuid`
через `uuid4()`. `PostgresWalStore.commit_intent` создаёт в БД `orders.order_uuid` детерминированно как
`deterministic_uuid("paper", f"order:{intent.intent_id}")`, а `PostgresWalStore.record_event` ищет строку `orders`
строго по `event.order_uuid`. Прямая передача событий `PaperExecutionAdapter` в `PostgresWalStore` завершилась бы
ошибкой `ORDER_NOT_FOUND` из-за разных UUID одного ордера.

Мы не меняем `PaperExecutionAdapter` (его публичная сигнатура и поведение закреплены тестами и AST-контрактами), а
добавляем `DbPaperExecutor` (`execution/paper_db.py`, реализует `ExecutionPort`):

- `order_uuid` всегда `db_paper_order_uuid(intent_id) = deterministic_uuid("paper", f"order:{intent_id}")` — совпадает
  с первичным ключом `orders` в `PostgresWalStore`;
- `submit_order` моделирует принятие заявки биржей асинхронно: возвращает событие `SENT → ACKED` с детерминированным
  `event_id` (`db-paper-ack:{intent_id}`), биржевым идентификатором `PGPAPER-{intent_id_hex16}` и временем от `ClockPort`.
  Повторный `submit_order` для того же `OrderIntent` возвращает то же событие идемпотентно; с другим `OrderIntent` —
  `ValueError`;
- фактические исполнения не происходят мгновенно внутри `submit_order`, а считаются отдельным вызовом `match_quote`
  на потоке котировок через **ту же функцию `match_limit_order`**, что и backtest (`execution/matching.py`: комиссии по
  тарифу за fill, импакт цены с округлением к tick, участие в объёме, haircut ликвидности, проверка планок, пассивная
  лимитная цена без исполнения «по касанию», TTL заявки, состояние торгов и `orderbook_consistent`). Это исключает
  расхождение модели исполнения между backtest и paper;
- `match_quote` обновляет внутренний FSM статуса адаптера через `apply_fill_lots`/`status_for_fill_progression` и
  возвращает пары `(FillEvent, OrderEvent)` в детерминированном порядке. Сессия персистит каждую пару строго в порядке:
  сначала `await wal.record_event(order_event)` (добавляет переход в `order_events`, outbox, аудит и обновляет
  `orders.status`), затем `await ledger_store.record_fill(fill, lot_size=...)`. `PostgresLedgerStore` специально
  поддерживает случай, когда статус уже выставлен потоком событий: при `current_status == target_status` повторная
  FSM-дуга не создаётся, а заполнение ордера считывается из `orders` до вставки fill (с учётом AFTER INSERT триггера
  `sync_order_filled_from_fills`, ADR-0010);
- `expire_due(at)` переводит просроченные активные ордера в `EXPIRED` с детерминированными событиями (`... → EXPIRED`),
  которые сессия записывает через `wal.record_event` (при этом БД атомарно снимает активные резервы по стандартному коду
  `PostgresWalStore`). `cancel_order` допускает отмену только не-терминальных заявок и проверяет дугу FSM.

Изоляция проверена расширением контракта `import-linter` «Paper execution never imports broker clients»: в его
`source_modules` теперь входят `moex_agent.execution.paper`, `moex_agent.execution.paper_db` и
`moex_agent.execution.paper_session`. Автоматический AST-тест репозитория `glob("paper*.py")` также проверяет все эти
файлы на отсутствие импортов брокера/gRPC и идентификаторов `token`/`password` — 7 контрактов KEPT, AST-тесты зелёные.

## 2. Порядок записи L2 и потребление nonce в БД

ADR-0010 требует сохранять сигнал и решение до L2 (чтобы воронка включала отказы L2 и veto) и требует внешнего ключа
`autonomy_approvals.signal_id → signals.signal_id`. Поэтому в `PostgresPaperSession` порядок такой:

1. Неодобренное `RiskDecision` (`decision.approved == False`, включая режим `L1` с `rule_codes=['L1_SIGNALS_ONLY', ...]`)
   сохраняется через `wal.save_signal_and_decision` и **не порождает** `OrderIntent`, `orders` или сетевых вызовов.
2. Одобренное решение при `L1` не возникает (схема `RiskDecision` запрещает `approved=True` в `L1`). Для `L2` сначала
   выполняется `await wal.save_signal_and_decision(signal, decision)` — **до** любой вставки в `autonomy_approvals` или
   вызова внешнего `nonce_provider`. Это гарантирует FK на `signals` и наличие карточки сигнала в БД для будущего
   Telegram-сервиса.
3. `EngineL2ApprovalConsumer` (`execution/approvals_db.py`) — аналог `PostgresL2ApprovalConsumer` для SQLAlchemy
   `Engine`: выполняет атомарный `UPDATE autonomy_approvals SET used_at = clock_timestamp() ... WHERE used_at IS NULL
   AND expires_at > clock_timestamp() AND created_at <= clock_timestamp() AND (expires_at - created_at) <= interval '60 seconds'`
   внутри `engine.begin()` (`SET LOCAL synchronous_commit = on`, коммит при выходе из блока). Параметр `now` из
   Python игнорируется — TTL считается строго по серверным часам БД, поэтому `VirtualClock` исторического replay не
   конфликтует с реальным TTL записи approval в БД.
4. Режимы L2 в сессии разделены явно:
   - `allow_simulated_l2_approvals=True` (только вместе с `autonomy=L2`, иначе `SIMULATED_L2_ONLY_FOR_L2`):
     разрешено **только** для исторической симуляции/replay (концепция ADR-0009, но здесь идёт через настоящий EMS и
     настоящий одноразовый consume БД). Сессия вставляет `autonomy_approvals` с детерминированным `nonce` и точным
     `order_hash` (`compute_order_approval_hash`) и передаёт этот nonce в `EmsController.submit`. Старт сессии пишет в
     `audit_log` событие `paper_session_started` с `provenance = "HISTORICAL_SIMULATED_L2_REPLAY"` и флагом
     `allow_simulated_l2_approvals`. Живой сервис без этого флага никогда не подделывает одобрение человека.
   - `allow_simulated_l2_approvals=False` (дефолт): nonce берётся из внешнего `nonce_provider` (будущий мост от
     Telegram callback). Если nonce или consumer отсутствует — интент не создаётся, в воронке остаётся сигнал с
     одобренным решением (`APPROVED_NO_INTENT`), а счётчик `l2_awaiting_human_approvals` и `veto_counts["L2_AWAITING_HUMAN_APPROVAL"]`
     отражают ожидание человека. При переданном nonce EMS выполняет реальный атомарный consume в БД: если hash не
     совпал или nonce уже использован/истёк, consume возвращает `False`, EMS возвращает `L2_REJECTED` без коммита
     интента и без сетевого вызова. Чужой/несовпадающий nonce при этом **не сжигается** (`used_at` остаётся `NULL`).

Два `clock_timestamp()` в одном `INSERT` дают значения с разницей в микросекунды, из-за чего `expires_at - created_at`
получается `60.00000x` секунд и нарушает CHECK `autonomy_approvals_check` (`<= interval '60 seconds'`) — интеграционный
тест реально поймал этот дефект. Все новые вставки approvals (и в тестах) используют стабильный в пределах оператора
`statement_timestamp()` и `statement_timestamp() + interval '60 seconds'`, давая точную разность 60 секунд.

## 3. Выделенный счёт сессии и запрет «машины времени»

`PostgresPaperSession` работает с зеркалом учёта в памяти (`AccountLedger`) для `PortfolioRiskState`/NAV и одновременно
с PostgreSQL-леджером (`PostgresLedgerStore`). Зеркало должно на каждый момент виртуального времени отражать состояние
именно этого момента. Поэтому:

- До **любой** записи в БД (`_assert_dedicated_empty_account`) сессия проверяет, что у `account_id` нет ни строк в
  `fills`, ни строк в `position_ledger`. При наличии прежних записей выбрасывается `PaperSessionError("ACCOUNT_NOT_EMPTY")`
  с полным отсутствием побочных записей. Перекрывающийся повтор исторического потока на том же счёте запрещён, а не
  маскируется.
- Почему не делаем «загрузку прежних fills в зеркало»: на интеграционном тесте проверялся вариант предзагрузки итоговых
  fills перед стартом исторического цикла — он подменял `position_lots` на ранних исторических барах будущей позицией и
  менял решения стратегии (`PositionContext` влияет на выброс сигналов), порождая новые сигналы. Этот вариант явно
  отклонён и удалён как логическая ошибка time-travel. Повторяемость replay обеспечивается запуском на чистом выделенном
  `account_id` (или в чистой БД).
- `signals` append-only (`signal_hash UNIQUE`, UPDATE/DELETE запрещены триггерами): перезапись ранее выпущенного
  `signal_id` другим содержимым блокируется хранилищем (`SIGNAL_IMMUTABLE_CONFLICT`). При нескольких независимых
  replay-прогонах в одну общую БД оператор задаёт разные `--code-version` и разные выделенные `--account-id`, чтобы
  не смешивать пространства UUID интентов (`intent_id` детерминирован от `decision_id`).
- На каждом баре сессия сверяет суммы `position_ledger` в БД с зеркальными позициями (`_reconcile_clean` в
  `PortfolioRiskState`); при расхождении сессия падает с `RECONCILE_BROKEN` (не торгует при расхождении). В конце `run()`
  обязательно проверяется равенство позиций БД и зеркала, а также суммы `cash_ledger` в БД и суммы проводок в зеркале
  (`db_cash_total_rub == mirror_cash_total_rub`) — иначе `LEDGER_DB_MISMATCH`. При успехе `res.db_position_reconciles`
  и `res.db_cash_reconciles` равны `True`.
- Бары событий сохраняются в таблицу `bars` с `ON CONFLICT DO NOTHING` (исходный `bar.stream_id` в поле `source`,
  PIT `available_ts` сохраняется), поэтому Outcome Engine и график `/dashboard` читают одни и те же рыночные строки.
  Параметры `instruments`/`instrument_params_history` создаются, только если отсутствуют и не пересекаются
  (`LOT_SIZE_CONFLICT` при другом `lot_size`, `LOT_SIZE_WINDOW_GAP` если строки есть, но не покрывают старт потока —
  сессия отказывается угадывать или перекрывать историю лотности).

## 4. Контракт расчёта `signal_outcomes` (Outcome Engine)

Модуль `analytics/outcomes.py` состоит из чистой функции `compute_signal_outcome` и хранилища `PostgresOutcomeStore`.
Хранилище не импортирует `execution` (7-й контракт `import-linter` соблюдён); оно использует SQLAlchemy SQL,
`append_audit_sqlalchemy` из `core` и `total_return_price_factors` из `strategies.features`.

### 4.1 Когда исход считается и какие бары берутся

- `horizon_end_ts = signal.generated_at + signal.horizon_seconds секунд` (приводится к UTC). Результат вычисляется
  только при `as_of >= horizon_end_ts` и наличии хотя бы одного подходящего бара. Если горизонт ещё не наступил или
  баров нет — возвращается `None`, строка в `signal_outcomes` **не создаётся** (никаких предварительных нулей или
  «предсказанного» исхода).
- `timeframe` задаётся явно и фильтруется в SQL (`b.timeframe = :tf`): дневные и минутные бары никогда не смешиваются.
- PIT-отсечка на момент конца горизонта строгая: учитываются только бары, для которых одновременно
  `end_ts > signal.generated_at`, `end_ts <= horizon_end_ts`, `available_ts <= horizon_end_ts` и `available_ts <= as_of`.
  Даже если запрос выполняется много позже горизонта, бар, закрывшийся после `horizon_end_ts` или доставленный в БД
  позже `horizon_end_ts`, не может повлиять ни на цену закрытия горизонта, ни на MFE/MAE. Ценой закрытия горизонта
  служит `close` последнего по `end_ts` доступного PIT-бара. Для устранения дублей от нескольких источников одного
  `start_ts` в SQL используется `DISTINCT ON (b.start_ts) ... ORDER BY b.start_ts DESC, b.source ASC`.
- Лотность каждого fill берётся строго из PIT `instrument_params_history` на `trade_ts` (`available_ts <= trade_ts`),
  при отсутствии — `LOT_SIZE_HISTORY_MISSING` (дефолт `1` запрещён).
- Процентные величины (контрфактическая доходность, MFE/MAE) считаются на `TOTAL_RETURN`-шкале через переиспользованную
  `total_return_price_factors` (`strategies.features`): цена референса на момент входа/сигнала приводится к шкале
  конца горизонта множителем `factor(t_ref) / factor(horizon_end)` — скачок цены от сплита или дивидендной отсечки внутри
  горизонта не искажает процентный результат. Денежный результат исполненного сигнала считается в рублях по сырым ценам
  fills, чтобы при полном закрытии он точно сходился с проводками `cash_ledger`.

### 4.2 Реальный результат и контрфактический результат — полное разделение

Пусть `buy_principal`, `sell_principal` — суммы `qty_lots * lot_size * price` по BUY и SELL fills данного сигнала,
`commissions` — сумма `commission_rub` этих fills, `net_shares = buy_shares - sell_shares`.

- **Неисполненный сигнал** (fills этого сигнала нет; `was_executed = False`):
  - `realized_pnl_rub = 0` (строгое нулевое значение, подкреплённое валидатором `SignalOutcome` и DB CHECK), `costs_rub = 0`;
  - `entry_vwap = NULL`, `exit_vwap = NULL` — фактических цен исполнения не было и они не выдумываются;
  - `hypothetical_return_bps` (только для `LONG`/`SHORT`, для `FLAT` — `NULL`, поскольку контрфактический возврат
    сигнала выхода без контекста открытой позиции не определён) равен направленной доходности от `ref_price` до
    PIT-закрытия конца горизонта на шкале `TOTAL_RETURN` в б.п. минус `roundtrip_cost_bps` (дефолт `60` б.п. — консервативный
    тариф `INVESTOR` 0,3% × 2 из ADR/ASSUMPTIONS, передаётся параметром явно). Для `SHORT` возврат знакопеременный
    в сторону шорта (падение цены даёт плюс);
  - MFE/MAE — направленные отклонения от TR-приведённого `ref_price` по максимуму high / минимуму low оконных баров
    (`LONG`: `(max_high - ref)/ref` и `(min_low - ref)/ref`; `SHORT`: `(ref - min_low)/ref` и `(ref - max_high)/ref`).

- **Исполненный сигнал** (есть хотя бы один fill этого сигнала; `was_executed = True`):
  - `hypothetical_return_bps = NULL` — контрфактическая оценка никогда не присваивается исполненному сигналу;
  - `costs_rub` = сумма комиссий fills (`>= 0`);
  - `entry_vwap` = VWAP BUY fills (если покупок нет — VWAP SELL fills);
  - при `net_shares == 0` (сигнал сам открыл и сам закрыл позицию к концу горизонта): `exit_vwap` = VWAP SELL fills, а
    `realized_pnl_rub = sell_principal - buy_principal - commissions` — **точно сходится** с суммой проводок
    `cash_ledger` типов `TRADE_PRINCIPAL` и `COMMISSION` по fills этого сигнала;
  - при `net_shares != 0` (к концу горизонта у сигнала остаётся незакрытый нетто-остаток): `exit_vwap` = PIT-закрытие
    последнего бара на конец горизонта, а `realized_pnl_rub = sell_principal - buy_principal - commissions +
    net_shares * horizon_close` — результат горизонта сигнала с переоценкой остатка на конец горизонта. Это поле таблицы
    `signal_outcomes` (результат горизонта сигнала), и оно **не подменяет** реестр открытых позиций портфеля: на странице
    `/dashboard` карточка сигнала названа «Результат горизонта сигнала (signal_outcomes)» с явным пояснением «незакрытый
    на конец горизонта остаток — по PIT-цене», а портфельная нереализованная прибыль открытых позиций по-прежнему выводится
    отдельно в блоке 2 и не смешивается с реализованным PnL сделок. Закрытие реальной позиции при этом может быть
    исполнено другим сигналом (`FLAT`) — тогда его fills учитываются в исходе того сигнала (либо в его цикле в `/trades`),
    а исход первоначального сигнала по своим fills поясняется правилом выше;
  - MFE/MAE для `LONG`/`SHORT` считаются относительно TR-приведённого `entry_vwap` (фактор на время первого fill), для
    `FLAT` возвращаются `NULL`.

- `benchmark_mcftr_return_bps`: в чистой функции поддержан параметр `benchmark_prices=(start, end)` с точным расчётом
  `(end - start) / start * 10000`; `PostgresOutcomeStore` пока передаёт `None` (до загрузки ряда MCFTR в БД — поле
  возвращается `null`, а не подменяется доходностью бумаги).

### 4.3 Неизменность, идемпотентность и аудит записи

- `outcome_id` детерминирован (`deterministic_uuid("ledger", f"signal-outcome:{signal_id}")`), в `signal_outcomes`
  `UNIQUE(signal_id)`. Перед вставкой в транзакции `SELECT ... WHERE NOT EXISTS` отсекает уже рассчитанные строки, сама
  вставка использует `ON CONFLICT (signal_id) DO NOTHING` с `SET LOCAL synchronous_commit = on`. Существующие строки
  **никогда не обновляются** (таблица append-only, триггеры БД блокируют `UPDATE`/`DELETE` даже владельцу таблицы — проверено
  SQLSTATE `55000`). При гонке двух писателей проигравший получает `rowcount == 0` и возвращает статус `already_existed`
  без дублирующей записи аудита.
- Каждая новая строка исхода вставляется **в одной транзакции** с записью в хеш-цепочку `audit_log`
  (`event_type = "signal_outcome_computed"`, `actor = "outcome-engine"`, payload с `outcome_id`, `signal_id`,
  `was_executed` и суммами в строковом виде). Интеграционный тест проверяет всю цепочку `verify_audit_chain` от
  `GENESIS_PREV_HASH` после полного прогона сессии (WAL, леджер, старт сессии, исходы — одна непрерывная верифицируемая цепь).
- `compute_due_outcomes` выбирает пачкой до `limit` сигналов без строки исхода, у которых
  `generated_at + horizon_seconds * interval '1 second' <= as_of`, в стабильном порядке `generated_at ASC, signal_id ASC`,
  и обрабатывает каждый сигнал в своей транзакции. Повторный вызов не создаёт дублей и не трогает уже рассчитанные исходы.

## 5. CLI-скрипт `scripts/run_paper_replay.py` и модель котировок replay

Скрипт позволяет оператору наполнить реальную PostgreSQL-БД настоящим путём сессии (не SQL-заглушками) для проверки
и для страницы `/dashboard`:

```bash
# 1. С реальной L2-обработкой nonce в БД в режиме явно помеченной симуляции L2 (для replay):
python scripts/run_paper_replay.py --account-id ACC-PAPER-REPLAY-1 --source synthetic --allow-simulated-l2 --days 90

# 2. Replay реальных баров, уже загруженных в PostgreSQL (без --allow-simulated-l2 ордера ждут живого nonce -> APPROVED_NO_INTENT):
python scripts/run_paper_replay.py --account-id ACC-PAPER-BARS-1 --source postgres-bars --ticker SBER --timeframe 1d

# Повторный независимый прогон в ту же БД без пересечения UUID — с другим account_id и code_version:
python scripts/run_paper_replay.py --account-id ACC-PAPER-REPLAY-2 --source synthetic --code-version replay-v2 --allow-simulated-l2
```

Предохранители и свойства:

- Скрипт отказывается запускаться при `TRADING_ENV=live` (проверяется сырая переменная окружения до `Settings()` и
  `Settings.trading_env` после — возвращает код `2` или поднимает `ValueError` из `run_replay_job` до любой работы с БД).
- Проверяется `alembic_version == 0001_phase0_schema` (при несовпадении — явная ошибка с указанием запустить
  `alembic upgrade head` до прогона).
- `--account-id` обязателен и должен быть чистым выделенным счётом (сессия проверяет отсутствие прежних fills).
- Источник `synthetic` — детерминированный генератор потока внутри скрипта (чистый `Decimal`, фазовая волна цены,
  `ingest_seq` строго монотонный, бары `1d` и котировки через 1 с после доступности бара, никакого импорта из `tests`).
- Источник `postgres-bars` читает `bars` из PostgreSQL по `instrument_uid`/`timeframe` (или по `(ticker, class_code)`)
  и PIT `lot_size`/`min_price_increment` из `instrument_params_history` (при отсутствии лотности отказывается работать,
  не подставляя `1`). Если синтетический прогон находит уже существующую запись `(ticker, class_code)` в `instruments`,
  используется её `instrument_uid`, чтобы не нарушить `UNIQUE(ticker, class_code)`.
- **Модель котировок при bar-replay (явное ограничение):** из исторических баров выводится упрощённый стакан верхнего
  уровня вокруг закрытия бара (`bid = close * 0.999`, `ask = close * 1.001`, объёмы bid/ask из объёма бара). Это модель
  барного replay, а не реальная лента котировок брокера — в `QuoteEvent.stream_id` записано
  `synthetic-replay-quotes` или `postgres-replay-derived-quotes` (различимо в БД). Полноценный replay реальной очереди
  котировок остаётся через поток `QuoteEvent` с кассетами/шины. Монотонные метки `mono_ns` в `postgres-bars` вычисляются
  от реального прошедшего времени между барами: начальный вариант `mono_ns = seq * 1e9` приводил к отставанию меток
  котировок от `VirtualClock` и законному вето `QUOTE_STALE` от Risk Kernel — поймано тестом и исправлено на
  `int((available_ts - base_available).total_seconds() * 1e9)`.
- Вывод CLI — JSON-объект (`json.dumps` без секретов) со счётчиками решений, одобренных решений, интентов, fills,
  `veto_counts`, `l2_awaiting_human_approvals`, числа исходов за этот прогон, общего числа `signal_outcomes` в БД и
  флагами сходимости учёта.

## 6. Доработки чтения для графика и UX страницы (совместно с пакетом)

- `GET /internal/v1/analytics/market/bars` дополнительно возвращает `available_timeframes` — список различных таймфреймов
  этого инструмента, доступных в БД на `as_of` (по PIT `available_ts <= as_of`, без учёта выбранного фильтра `timeframe`).
  Если на графике выбран таймфрейм без единого бара (например `1m`), а в БД для инструмента есть дневные бары `1d`,
  страница один раз автоматически переключает селектор таймфрейма на доступный (предпочитая `1d` или первый доступный) и
  перезагружает график (флаг `allowTimeframeFallback` исключает циклы; новый таймфрейм при отсутствии добавляется в
  `<select>` через безопасный DOM `option.textContent`). Пользователь видит выбранный таймфрейм явно в селекторе.
- При смене `account_id` («Применить счёт» или Enter) очищаются не только выбранная деталь сделки, но и прежний
  `linkedSignalFilter`/`linkedSignalIds` с скрытием chip связи — чтобы фильтр, относящийся к сделке другого счёта, не
  сужал новый счёт до пустого списка без объяснимой причины. Кнопка «Показать все сделки счёта» также сбрасывает фильтр.
- В строковом форматировщике `%` на клиенте исправлен случай целого результата сдвига запятой (`"0"` + сдвиг давал `"0."`,
  отображалось `"0. %"`): теперь `0` корректно отображается как `"0 %"`.
- Подписи ценовых уровней на графике компактны (`fmtDecShort` до 2 знаков), полное значение остаётся в карточке сигнала
  и в данных API.

## 7. Фактический результат приёмки (финальный прогон 2026-12-25)

Проверки выполнены на временном native PostgreSQL 16.15 (порт `55432`, бинарники с проверкой SHA-256 из PyPI JSON,
`MOEX_REQUIRE_DB=1`, `HYPOTHESIS_PROFILE=ci` — 10 000 примеров на стандартные property-инварианты).

1. **Неизменённый штатный `scripts/verify_phase0_dod.py` — `exit code 0`:**
   - `ruff check` и `ruff format --check` — **125 файлов**, чисто;
   - `mypy --strict` (`risk`, `oms`, `core`) — **25 модулей**, полный `mypy src/moex_agent scripts` — **100 модулей**, без ошибок;
   - `lint-imports` — **7 kept, 0 broken** (контракт изоляции paper от брокеров расширен на новые модули и остаётся KEPT);
   - pytest — **380 passed, 0 skipped, 0 failed** за **192.40 s** (предыдущий базис 367 + 13 новых тестов: 6 unit исходов
     в `tests/analytics/test_outcomes.py`, 2 unit адаптера в `tests/execution/test_paper_db_executor.py` и 5 интеграционных
     в `tests/db/test_paper_session_outcomes.py` — все прошли, включая штатный микробенчмарк латентности);
   - branch coverage пакета — **90%** (6492 statements). Покрытие новых модулей: `analytics/outcomes.py` — **88%** строк
     (193/211) и веток (39/54), `execution/paper_session.py` — **88%** строк (394/425) и веток (81/114),
     `execution/paper_db.py` — **80%** строк, `execution/approvals_db.py` — **95%**, `analytics/service.py` — **92%**.
     Гейт `check_module_coverage.py` пройден: `Signal` 48/48 строк и 8/8 веток (100%), OMS FSM 43/43 и 18/18 (100%);
   - `scripts/generate_tinvest_proto.py --check` — прошёл (`Generated T-Invest stubs match pinned sources`);
   - после остановки и удаления временного PostgreSQL, бинарников и всех кэшей unit-прогон без БД (`-m "not integration"`)
     дал **347 passed, 1 skipped (ожидаемый skip теста `readyz` при недоступной БД), 32 deselected** с `exit code 0`.

2. **Ключевые доказательства на живом PostgreSQL под ограниченной ролью (`NOSUPERUSER`):**
   - **Паритет с backtest:** на одном потоке `BarEvent`/`QuoteEvent` `PostgresPaperSession` (через реальные EMS, WAL в БД,
     L2 consume в БД и `PostgresLedgerStore`) дал **полное равенство** с `StrategyBacktestEngine` по объектам
     `decisions`, `intents`, `fills`, `closed_trades` и `nav_points` (и равенство `decisions_sha256()`/`intents_sha256()`).
     В БД `signals` = все уникальные `signal_id` решений, `risk_decisions` = все решения без дублей, `order_intents` и
     `orders` = числу интентов, `fills` = числу fills (`trade_id` множества совпадают); позиции и касса сходятся с зеркалом.
   - **Исходы и append-only:** `PostgresOutcomeStore` рассчитал строки `signal_outcomes` (исполненные и неисполненные);
     у неисполненных `realized_pnl_rub = 0`, `costs_rub = 0`, `entry_vwap/exit_vwap IS NULL`; у исполненных
     `hypothetical_return_bps IS NULL`; `UPDATE` и `DELETE` по `signal_outcomes` отклонены триггером с SQLSTATE `55000`;
     `verify_audit_chain` по всей `audit_log` прошёл без ошибок; повторный вызов `compute_due_outcomes` дал `computed_count = 0`.
   - **Чтение страницы по HTTP без ручных вставок:** реальный `TestClient` (`create_app`) под URL ограниченной роли отдал
     200 на `/trades` (`summary.closed_count == len(bt.closed_trades)`), `/trades/{cycle_id}` (`reconciliation.reconciles
     is True` для всех циклов), `/signals` (`outcome_available == True` ровно у числа вычисленных исходов; у неисполненных
     в карточке `/signals/{id}` `outcome.realized_pnl_rub == 0`) и `/context` (`kill_switch.mode == "NORMAL"`).
   - **L2/L1 и nonce:** `L2` без подтверждения сохранил сигналы и решения в БД, дал `l2_awaiting > 0` и **0** строк в
     `order_intents`/`orders`/`fills` (воронка `APPROVED_NO_INTENT`), а Outcome Engine посчитал контрфактические исходы с
     нулевым реальным PnL. Режим `L1` дал все решения `approved=False` с `L1_SIGNALS_ONLY` и 0 ордеров. Внешний человеческий
     nonce потреблён в БД ровно один раз (1 верный nonce → 1 ордер); nonce с другим `order_hash` отклонён (`L2_REJECTED`),
     не исполнен и его `used_at` остался `NULL`; отсутствие nonce отдельного сигнала учтено как ожидание человека.
   - **Защита счёта от перекрывающегося повтора:** повторный запуск на счёте с прежними fills отклонён `ACCOUNT_NOT_EMPTY`
     до записей, все счётчики `order_intents`/`orders`/`fills`/`risk_decisions` остались побайтно прежними.
   - **CLI-скрипт:** интеграционный тест прогнал `run_replay_job` с обоими источниками (`synthetic` с fills/исходами и
     `postgres-bars` с баров из PostgreSQL) и саму функцию `main()` с переменными окружения на URL ограниченной роли —
     код возврата `0`, валидный JSON stdout с `fills_count > 0`; `main` с `TRADING_ENV=live` вернул `2` без работы с БД.

3. **Сквозная проверка браузера на странице, наполненной ТОЛЬКО CLI-скриптом:**
   Создана отдельная временная БД и ограниченная роль `NOSUPERUSER`, миграции выполнены штатным `alembic upgrade head`, и
   далее **без единой ручной SQL-вставки данных** БД наполнена двумя запусками подпроцесса `python scripts/run_paper_replay.py`
   под URL ограниченной роли:
   - `--account-id ACC-REAL-PIPE --source synthetic --allow-simulated-l2 --days 90 --lot-size 10 --code-version pipe-exec-v1`:
     4 ордера, 4 fills, 4 исхода вычислены движком;
   - `--account-id ACC-REAL-L2WAIT --source synthetic --days 90 --lot-size 10 --code-version pipe-wait-v1` (без
     simulated L2): 0 ордеров, 0 fills, `l2_awaiting = 3`, 3 контрфактических исхода движка.

   Сервер `uvicorn` работал под URL ограниченной роли на `127.0.0.1:18086`. Проверка в headless Chrome (CDP) прошла:
   - вход по токену и `ACC-REAL-PIPE`: сводные карточки загрузились; авто-переключение таймфрейма с пустого `1m` на `1d`
     сработало (селектор показал `1d`, на графике отрисовалось 90 свечей, >20 SVG-элементов свечей, линии SMA, маркеры и
     метки fills); клик по сигналу открыл карточку с «Результат горизонта сигнала» и раздельной карточкой контрфактической
     оценки; не встречается `NaN`/`undefined`/`Infinity`/`". %"`, в `summary` честный `win rate = 0 %` (при нуле прибыльных
     закрытых сделок) и `profit factor = 0`; портфельный `NAV` и `unit_nav` совпали с точным ожидаемым отношением к
     начальному внешнему пополнению (на скриншоте `NAV = 997 223.92 ₽`, `unit_nav = 0.99722392`);
   - переключение на `ACC-REAL-L2WAIT` очистило chip связанного фильтра, показало честный `total: 0` сделок, `win rate —`
     («нет закрытых сделок (не 0%)») и `profit factor —` («null, не ∞»), а в реестре сигналов присутствуют
     `контрфакт. ... б.п. (не PnL)` и `реал.: 0 ₽` из настоящего Outcome Engine;
   - **0 необработанных JS-исключений**. Скриншоты обоих состояний просмотрены визуально.

4. **Очистка и неизменные границы:** все серверы превью остановлены строго по PID процессов, слушающих наши тестовые порты;
   временные БД и временные роли удалены; временный PostgreSQL 16.15 остановлен через `pg_ctl stop -m fast`, каталоги
   `.tools`, `.verify_tmp`, `coverage.json`, `.coverage*` и кэши инструментов удалены. Служба `com.docker.service` осталась
   `Stopped`, процессов `postgres.exe` нет, `.env` не менялся, коммиты не делались.

## 8. Что пакет не закрывает (оставшееся в Фазе 1)

- Это **пакетный/сессионный прогон** по потоку событий (replay или сессия вызванная оператором), а не круглосуточный
  фоновый демон Strategy Engine с bounded `asyncio.Queue` и транзакционным outbox-релеем из событийной шины: постоянный
  онлайн-контур сбора рыночных данных → генерация сигналов → запись в PostgreSQL без ручного запуска скрипта ещё нужно
  подключить как долгоживущий сервис. Потоковая телеметрия стакана и `RecoveryCoordinator` в БД по-прежнему не персистится.
- `quote` при replay баров выводится из закрытия бара (см. §5) — это не реальный стакан и не заменяет 8 сетевых
  chaos-сценариев, живой T-Invest sandbox и реальный стрим ордеров/сделок брокера. `SUBMISSION_UNKNOWN` сетевая ветка
  EMS проверена ранее unit/фейками, но в `PostgresPaperSession` с `DbPaperExecutor` исключение сети не инжектировалось.
- В исходе сигнала при `net_shares != 0` на конец горизонта используется переоценка остатка по PIT-закрытию (см. §4.2):
  это результат горизонта сигнала в таблице `signal_outcomes`, а не бухгалтерский «чистый реализованный PnL закрытой
  сделки» (последний считается реестром `/trades` только по возврату позиции в 0). Если позиция сигнала закрывается
  **другим** сигналом (`FLAT`), её фактические выручки относятся к fills закрывающего сигнала — распределение
  реализованного PnL закрытия по исходному сигналу входа (lot-level attribution по тегу открытия или связанным интентам)
  может быть усилено отдельной миграцией/ADR позже; сейчас для этого есть честный FIFO-реестр логических циклов в блоке 2.
- `benchmark_mcftr_return_bps` в БД пока `NULL` до загрузки ряда MCFTR; доходность денежного рынка/RUSFAR в `signal_outcomes`
  отдельной колонкой не предусмотрена схемой Фазы 0 (не хранится, чтобы не перепутать с колонками).
- Исторический Parquet/DuckDB датасет, квант-гейт и `reports/phase1_validation.md`, налоги/дивиденды/TCA-порог YAML,
  4 недели реального живого paper (`CODE_READY_WAITING_LIVE_TIME` не ускоряется прогоном `run_paper_replay.py`!) остаются
  обязательными несделанными пунктами DoD Фазы 1. Записи, созданные скриптом `run_paper_replay.py` с
  `--allow-simulated-l2` или из синтетического источника, **не должны** засчитываться в окно живого paper человека.

## 9. Исправления при живой приёмке на общей непустой БД VPS (2026-12-26)

При запуске `scripts/run_paper_replay.py --source postgres-bars` на VPS (Yandex Cloud, PostgreSQL в контейнере `db`, основная БД `moex` уже содержала записи sandbox/WAL) обнаружены и исправлены два дефекта в самом скрипте replay (доменное ядро `src/moex_agent`, схема `0001_phase0_schema` и алгоритм `compute_limits_sha256` при этом **не менялись**):

1. **Расхождение `risk_limits_versions` на одной `version=1` (`UniqueViolation`).**
   - `run_paper_replay.py` брал `default_risk_limits()`, тогда как боевой `run_strategy_daemon.py`, `PostgresWalStore` (через вызывающие CLI), `verify_sandbox_order_recovery.py` и др. грузят `config/risk_limits.yaml`. Модели отличаются **только текстовым `notes`** (`None` в `default_risk_limits()` против строки описания в YAML), но `compute_limits_sha256` считает `canonical_sha256(limits.model_dump(mode="json"))` по всей модели, включая `notes` → получались два разных `sha256` (`c8fe5b06…` у `default_risk_limits()` и `dc0987d9…` у YAML) при одном `version=1`.
   - Так как `risk_limits_versions` имеет `UNIQUE(kind, version)` и `UNIQUE(sha256)` (ADR-0010/миграция `0001`), вставка `ON CONFLICT (sha256) DO NOTHING` проходила мимо конфликта по `sha256` и падала на `(kind, version)=(RISK_LIMITS, 1)` — причём в любую сторону (после `run_paper_replay` падали бы боевой демон и sandbox CLI на той же БД).
   - Исправление: `run_paper_replay.py` использует хелпер `load_replay_limits()` — `load_risk_limits(ROOT / "config" / "risk_limits.yaml")`, если файл существует, и `default_risk_limits()` только как fallback (тот же паттерн, что в `run_phase2_research.py` и `verify_phase2_offline_demo.py`). Хеш и `notes` не переписывались — `version=1` снова имеет один канонический контент во всех точках входа.

2. **Дубли `start_ts` в append-only `bars` при нескольких `source` и обратная запись баров (`bars must be ordered by strictly increasing start_ts`).**
   - Таблица `bars` имеет `UNIQUE(instrument_uid, timeframe, start_ts, source)` и входит в `_APPEND_ONLY_TABLES` (триггеры запрещают `UPDATE`/`DELETE`/`TRUNCATE`): по одному `start_ts` законно существуют строки разных `source`.
   - Прежний SQL `load_postgres_bars_stream` читал `WHERE instrument_uid = :uid AND timeframe = :tf ORDER BY start_ts ASC, end_ts ASC` без учёта `source`, а `PostgresPaperSession` создавался с дефолтным `store_bars_to_db=True` и перезаписывал прочитанные бары обратно в append-only `bars` с `stream_id`/`source` реплея. На общей БД это плодило вторую строку на каждый `start_ts`, и сортировка по `start_ts` давала равные соседние `start_ts` → `total_return_price_factors` справедливо отклонял поток (`bars must be ordered by strictly increasing start_ts`).
   - Исправление: SQL читает ровно одну детерминированную строку на `start_ts` через подзапрос `SELECT DISTINCT ON (start_ts) ... ORDER BY start_ts ASC, end_ts ASC, source ASC, available_ts ASC` с внешним `ORDER BY start_ts ASC, end_ts ASC`; для `source="postgres-bars"` `PostgresPaperSession` создаётся с `store_bars_to_db=False` (бары уже в БД, повторная запись не нужна и не раздувает append-only таблицу). Для `source="synthetic"` запись баров сохранена (`store_bars_to_db=True`), чтобы график имел эти синтетические бары.
   - Уже записанные до исправления строки `source='postgres-bars-replay'` в `bars` на VPS **не удалялись** (таблица append-only, триггеры это запрещают — соблюдено); детерминированный `DISTINCT ON` стабильно выбирает `source='ISS'` (`'ISS' < 'postgres-bars-replay'` по `source ASC`).

**Регрессионные тесты (прогнаны локально перед финальным DoD, `exit 0`):**
- Новый unit-тест `tests/risk/test_limits.py::test_run_paper_replay_limits_match_canonical_yaml_version_and_hash` (`version` и `model_dump` и `compute_limits_sha256` у `load_replay_limits()` совпадают с `load_risk_limits(config/risk_limits.yaml)`).
- Расширен существующий DB-тест `tests/db/test_paper_session_outcomes.py::test_replay_cli_script_both_sources_and_live_refusal` (без добавления новых тест-функций в этом файле):
  - перед первым `run_replay_job` в `risk_limits_versions` предзаписана каноническая YAML-строка `(version=1, sha256=yaml_sha)` ровно в формате `PostgresWalStore` (воспроизводит непустую общую БД VPS; до исправления это давало `UniqueViolation`);
  - в `bars` для `postgres-bars` добавлены строки второго `source` с теми же `start_ts`, и проверено, что replay не падает и число строк в `bars` по инструменту **не изменилось** (`bars_n_before == bars_n_after`);
  - в конце проверено, что в `risk_limits_versions` ровно одна строка `kind='RISK_LIMITS'` с каноническим YAML-хешом и все `risk_decisions.limits_sha256` равны `yaml_sha`.

**Фактический результат на VPS после пересборки `app` (2026-12-26, внутри контейнера `app` под ролью `moex_app`):**
- Сначала `scripts/build_iss_dataset.py --tickers SBER,GAZP,LKOH --out-dir /tmp/iss_dataset_vps1 --overwrite` → `rc=0`, `source="ISS"`, `manifest_verified_by_rehash_and_pit=true`, `fetched_counts = {SBER: 354, GAZP: 500, LKOH: 500, MCFTR: 500, RUSFAR: 488}`, окна `dev=[2025-01-09, 2026-06-01)`, `lockbox=[2026-06-01, 2026-12-25)` (префикс `dataset_hash`: `16667054f2ab07c4…`), запись в основную БД `moex` под `moex_app`. Для SBER недостающий исторический интервал `instrument_params_history` был дополнен чистым append-only `INSERT` интервала `[first_day, valid_from_ранее_существующей)` без пересечения полуоткрытых интервалов `tstzrange(..., '[)')` (существующая строка sandbox-прогона не изменялась; `lot_size=1`, `tick=0.01`, `proof_day=2025-08-05`, покрыто все 354 бара).
- Затем три чистых прогона `run_paper_replay.py --source postgres-bars --timeframe 1d --allow-simulated-l2` на новых `account_id` (реальные дневные бары MOEX ISS, модель котировки из закрытия бара по ADR-0012 §5, simulated L2 — в `audit_log` provenance `HISTORICAL_SIMULATED_L2_REPLAY`, на `/dashboard` виден признак simulated L2, это **не** живой брокерский стрим и **не** засчитывается в окно 4 недель живого paper):
  - `ACC-PAPER-ISS-VPS-SBER-2` (SBER): `rc=0`, `decisions_count=2`, `fills_count=2`, `closed_trades_in_memory=1`, `outcome_computed_this_run=2`, `db_position_reconciles=true`, `db_cash_reconciles=true`; API `/analytics/trades` → `total=1`, `/analytics/portfolio` → NAV-ряд непустой.
  - `ACC-PAPER-ISS-VPS-GAZP-2` (GAZP): `rc=0`, `decisions_count=4`, `fills_count=4`, `closed_trades_in_memory=2`, `outcome_computed_this_run=4`, сверки `true`/`true`; API `/analytics/trades` → `total=2`, NAV-ряд непустой.
  - `ACC-PAPER-ISS-VPS-LKOH-1` (LKOH): `rc=0`, `decisions_count=10`, `fills_count=10`, `closed_trades_in_memory=5`, `outcome_computed_this_run=10`, сверки `true`/`true`; API `/analytics/trades` → `total=5`, NAV-ряд непустой.
  - `/internal/v1/analytics/signals` → `total=22`; `/dashboard` → HTTP `200` с блоками «Визуальные сигналы» и «Реестр», строгий CSP; без `X-API-Key` API → `401`.
