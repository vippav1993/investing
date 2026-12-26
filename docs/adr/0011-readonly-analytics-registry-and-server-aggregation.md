# ADR-0011 — Read-only API аналитики, FIFO-реестр логических сделок и серверная агрегация

- Статус: Принято (Фаза 1, 2026-12-25; расширено вторым пакетом того же дня). Реализует серверный read-only контур
  данных и первую read-only версию страницы `/dashboard` с блоками «Визуальные сигналы» и «Реестр с аналитикой
  сделок» (`docs/UI_REQUIREMENTS.md`). Live-торговля, LLM-агенты и торговые HTTP-маршруты не включаются.

## 1. Контракт маршрутов и причина отказа от прямой пагинации по `v_signal_execution_funnel`

Все маршруты — только `GET`, только под dependency `require_api_token` (`X-API-Key`, `secrets.compare_digest`),
без открытого OpenAPI (`openapi_url=None`, как во всём приложении):

1. `GET /internal/v1/analytics/signals` — страница сигналов (`limit` 1..500 по умолчанию 50, `offset` по умолчанию 0)
   с серверными фильтрами `ticker`, `class_code`, `strategy_id`, `source`, `direction`, `risk_approved`,
   `was_executed` (строго по строке `signal_outcomes`, если она уже вычислена), `signal_id` и `active_only`
   (`valid_until > as_of` по серверным часам БД). Возвращает `items`, `total`, `limit`, `offset`, `has_more`, `as_of`.
2. `GET /internal/v1/analytics/signals/{signal_id}` — карточка сквозной цепочки: `signal`, `is_active`,
   `risk_decisions` (все, по `decided_at`), `order_intents`, `orders`, `order_events` (строго по `ingest_seq`),
   `fills` (с `signal_id` через заявку), `position_postings`, `cash_postings` (по fills сигнала) и `outcome`
   (`null`, если горизонт ещё не закрыт/итог не вычислен). Несуществующий ID — 404 `signal_not_found`.
3. `GET /internal/v1/analytics/trades` — страница логических сделок по обязательному `account_id` с фильтрами
   `ticker`, `class_code`, `status` (`OPEN`/`CLOSED`), `signal_id`, `sort` (`opened_at`/`closed_at`), серверной
   сводкой `summary` за весь отфильтрованный набор до пагинации и `as_of`.
4. `GET /internal/v1/analytics/trades/{cycle_id}?account_id=...` — карточка логической сделки: сам цикл, отдельные
   `fills`, проводки `position_postings` и `cash_postings` и блок `reconciliation` сверки с учётными таблицами.
   Чужой или несуществующий ID — 404 `trade_not_found` (не раскрывается существование цикла на другом счёте).

Для `/signals` НЕ используется пагинация напрямую по `v_signal_execution_funnel`: это view на уровне заявки
(`LEFT JOIN order_intents`), поэтому сигнал с двумя ордерами даёт две строки. Страница строится по базовым `signals`
с LATERAL-агрегатами последнего `risk_decisions`, `order_intents`/`orders`/`fills` и 1:1 `signal_outcomes` — ровно
одна строка на `signal_id`, точный `count(*)` и отсутствие дублей/пропусков при `limit`/`offset`. Дополнительно
вычисляется `funnel_stage`: `NO_RISK_DECISION`, `RISK_REJECTED`, `APPROVED_NO_INTENT`, `ORDER_WITHOUT_FILL`,
`FILLED`, а также `latest_order_status` (например, `EXPIRED` или `SUBMISSION_UNKNOWN` — явная причина/состояние
неисполнения для UI) и `is_active` по серверному `as_of`.

## 2. Построение логических сделок: полный цикл до фильтров, PIT-лотность и FIFO без дрейфа

Чистый построитель `analytics/trades.py::build_logical_trades` принимает fills и словарь марок. Правила:

- Циклы всегда строятся по **полному набору fills счёта** (`WHERE f.account_id = :account_id` в снапшоте), а фильтры
  `ticker`, `class_code`, `status`, `signal_id` применяются **после** построения циклов. Фильтрация fills по
  `signal_id` или `ticker` до агрегации запрещена: она разорвала бы цикл, где открытие исполнял сигнал A, а закрытие —
  сигнал FLAT от сигнала B, и сделала бы FIFO/PnL неверным. На логическом цикле сохраняются все `signal_ids` (в порядке
  первого появления), `order_uuids`, `fill_ids`, `fills_count`.
- Группировка по `(account_id, instrument_uid)`, порядок `(trade_ts, ingest_seq)` независимо от порядка входного списка.
  Повторный `fill_id` во входе — `DUPLICATE_FILL_IN_INPUT`. Цикл открывается покупкой при нулевой позиции и закрывается
  при возврате остатка в 0.
- `cycle_id = deterministic_uuid("ledger", f"logical-cycle:{account_id}:{instrument_uid}:{first_fill_id}")` (UUIDv5).
  Идентификатор цикла не зависит от `limit`/`offset`, сортировки страницы, других инструментов или времени запроса.
- `lot_size` берётся строго из PIT-истории `instrument_params_history` на `trade_ts` fill:
  `valid_from <= trade_ts < valid_to` (`NULL` — открытый интервал) и `available_ts <= trade_ts` (никакого знания
  будущих параметров). **Никакого дефолта `1`:** отсутствие подходящей записи вызывает `LOT_SIZE_HISTORY_MISSING` →
  HTTP 503 `analytics_data_incomplete` (временный честный отказ данных вместо неверной суммы). Произвольный `lot_size<1`
  — `LOT_SIZE_INVALID`.
- Цены и принципал считаются в точных `Decimal` без промежуточного округления до копеек: `principal_per_lot =
  lot_size * price`, `principal = qty_lots * principal_per_lot` — совпадает с формулой `PostgresLedgerStore`.
  `entry_vwap` = сумма рублёвого принципала покупок цикла / сумма купленных штук (`qty_lots * lot_size`), `exit_vwap` =
  сумма выручки продаж / проданные штуки. Это остаётся верным даже если `lot_size` изменился внутри цикла (все встреченные
  значения также перечислены в `lot_sizes`).
- Шорты выключены конфигурацией (`short_enabled=False`). Продажа сверх текущей длинной позиции счёта не превращается в
  отрицательную короткую позицию, а отклоняется `OVERSELL_OR_SHORT_UNSUPPORTED` → 503 `analytics_data_incomplete`.
  Не-RUB fills отклоняются `FX_CONVERSION_REQUIRED` (валютная конвертация не выдумывается).
- Комиссии распределяются по FIFO без потери точности: каждый лот хранит остаток своей комиссии `remaining_fee_rub`;
  при поглощении целого лота списывается весь остаток, при частичном — пропорциональная доля с вычитанием её из остатка.
  Поэтому сумма списанных комиссий по лоту в сумме всегда в точности равна исходной комиссии fill, и на каждом шаге
  выполняется `commission_rub == realized_costs_rub + open_entry_fees_rub`.

## 3. Разделение realized / unrealized и явная область чистого PnL

- Для `CLOSED`: `gross_realized_pnl_rub = exit_principal - entry_principal`, `realized_pnl_rub = gross_realized_pnl_rub
  - realized_costs_rub`, `net_pnl_rub = realized_pnl_rub`, `return_bps = realized_pnl_rub / entry_principal * 10000`.
- Для `OPEN`: `realized_pnl_rub` содержит **только** результат уже проданной части за вычетом приходящихся на неё
  покупочных и продажных комиссий; `open_cost_principal_rub` и `open_entry_fees_rub` — остаток стоимости и входных
  комиссий неспроданных лотов.
- Нереализованный результат отделён и помечен как оценка:
  - `unrealized_pnl_rub = mark_value_rub - open_cost_principal_rub - open_entry_fees_rub` — оценка **после входных
    комиссий и до будущих издержек выхода** (`unrealized_note = ESTIMATE_NET_OF_ENTRY_FEES_BEFORE_EXIT_COSTS`,
    `unrealized_estimated = True`);
  - марка берётся из последнего PIT-доступного бара `bars.close` по `end_ts` с условиями `end_ts <= as_of` и
    `available_ts <= as_of` (`mark_source = "bars"`, `mark_ts` = `end_ts` бара); `mark_is_stale = True`, если у бара
    `is_stale=True` **или** возраст марки (`as_of - mark_ts`) больше `analytics_mark_stale_after_seconds` (дефолт 3600 с,
    настраивается `Settings`, 1..86400 с);
  - если марки нет — `unrealized_pnl_rub = null`, `unrealized_note = MARK_PRICE_UNAVAILABLE` (`mark_is_stale = null`).
    Никакой подмены марки ценой входа или `ref_price` сигнала;
  - `unrealized_pnl_rub` **никогда не складывается** ни с `realized_pnl_rub` позиции, ни с `net_pnl_rub` сводки закрытых
    сделок, ни с `return_bps` закрытых сделок (`return_bps = null` у открытых).
- Граница «чистого» PnL публикуется в самом поле `net_pnl_scope = AFTER_FILL_COMMISSIONS_BEFORE_TAX_AND_DIVIDENDS`:
  вычтены фактические комиссии fills из `fills.commission_rub`. Налоги НК РФ и дивиденды/купоны ещё не распределяются
  по циклам (`taxes_rub = 0`, `dividends_rub = 0` с явным scope), поэтому UI обязан показывать этот PnL как «после
  комиссий, до налогов/дивидендов», а не как итоговый инвесторский результат. Спред/slippage/impact не вычитаются из
  цены повторно: они уже отражены в фактической цене fill относительно рынка; TCA против модели и бенчмарки MCFTR/RUSFAR
  остаются следующим этапом DoD №2/№5 (см. `KNOWN_LIMITATIONS.md`).

## 4. Серверная сводка и детерминированная пагинация

`summarize_trades` вызывается над **всем отфильтрованным списком циклов до среза `limit`/`offset`**. Поэтому смена
размера страницы не меняет `summary` (проверено на живой PostgreSQL точным равенством JSON `summary`).

Поля и правила:

- `total_count`, `closed_count`, `open_count`, `win_count`, `loss_count`, `breakeven_count` (прибыль/убыток — по
  `net_pnl_rub` закрытых циклов строго `>0` / `<0` / `==0`).
- `win_rate` — `null` при `closed_count == 0` (не `0`, чтобы пустая выборка не выглядела 0% побед).
- `net_pnl_rub` — сумма `net_pnl_rub` только **закрытых** сделок выборки; частичный реализованный результат открытых
  позиций выводится отдельно в `open_partial_realized_pnl_rub` и не смешивается со статистикой закрытых сделок.
- Контрольное тождество выборки: `closed_gross_pnl_rub - closed_commissions_rub == net_pnl_rub` (при текущем scope
  нулевых налогов; налоги учитываются в `closed_taxes_rub`).
- `avg_net_pnl_rub`, `median_net_pnl_rub` (для чётного `n` — среднее двух центральных значений отсортированного ряда в
  `Decimal`), `avg_win_rub`, `avg_loss_rub` (знаковый, отрицательный). `expectancy_rub` равен `avg_net_pnl_rub` —
  математическое ожидание случайно выбранной закрытой сделки совпадает с выборочным средним, мы не выдаём тождественную
  формулу за независимую метрику.
- `profit_factor = sum(pnls > 0) / abs(sum(pnls < 0))`: возвращается только при ненулевой сумме убытков. При
  `closed_count == 0` — `profit_factor = null` и `profit_factor_note = "NO_CLOSED_TRADES"`; при отсутствии убыточных
  сделок — `null` и `"NO_LOSING_TRADES"`. Символ `∞` или деление на ноль не допускаются; если прибыли нет при наличии
  убытков, результат корректно `0`.
- По открытым позициям выборки: `unrealized_pnl_rub` сводки = сумма оценок **только если** `unrealized_missing_mark_count
  == 0` (иначе `null`, чтобы частичная сумма не принималась за полную), и `unrealized_complete = True` только когда нет
  ни пропущенных, ни устаревших марок (`unrealized_stale_count == 0`). Сами счётчики всегда возвращаются числами.
- Пагинация: `sort="opened_at"` сортирует по `(opened_at, str(cycle_id)) DESC`; `sort="closed_at"` — сначала закрытые по
  `closed_at DESC`, затем открытые по `opened_at DESC`, всегда с детерминированным тай-брейком `cycle_id`. Ответ содержит
  `total`, `limit`, `offset`, `has_more`, `as_of`.

## 5. Единый снапшот, серверное время и fail-closed сверка с учётными таблицами

Каждый метод `PostgresAnalyticsService` — асинхронная обёртка через `asyncio.to_thread` (блокирующий драйвер БД не
блокирует event loop FastAPI) и исполняется в одной транзакции SQLAlchemy с `isolation_level="REPEATABLE READ"` и
`postgresql_readonly=True`. Внутри этой транзакции один раз читается `as_of = clock_timestamp()` в UTC и все запросы
страницы/сводки/марок/цепочки работают на одном согласованном снимке БД. Часовой пояс сессии БД не влияет на вывод:
все `timestamptz` приводятся к UTC.

Для гарантии согласованности с бухгалтерскими таблицами до показа пользователю:

1. Сумма `TRADE`-дельт `position_ledger` по каждому инструменту счёта сравнивается с нетто-лотами его fills; расхождение —
   `POSITION_LEDGER_MISMATCH`.
2. Наличие **не-`TRADE`** строк `position_ledger` у инструмента счёта (`SPLIT`, `CORPORATE_ACTION`,
   `INCIDENT_RESOLUTION`) вызывает `NON_TRADE_POSITION_POSTINGS_UNSUPPORTED`. Причина: fills-only агрегатор пока не
   учитывает сплиты/корпоративные пересчёты внутри цикла и не имеет права показать неверные остатки или VWAP. Это явное
   временное ограничение пакета, а не скрытое приближение.
3. В карточке `/trades/{cycle_id}` дополнительно проверяется точное тождество проводок `cash_ledger` типов
   `TRADE_PRINCIPAL` и `COMMISSION` по всем fills цикла:
   `sum(amount_rub) == realized_pnl_rub - open_cost_principal_rub - open_entry_fees_rub`
   (для закрытого цикла правая часть равна `realized_pnl_rub`), а нетто-дельта `position_ledger` по fills цикла равна
   `open_lots` открытого цикла (или 0 для закрытого). При расхождении или наличии посторонних типов проводок по fill
   выбрасывается `CASH_LEDGER_MISMATCH`. Блок `reconciliation` с суммами возвращается только при успешной сверке.

Все перечисленные `RegistryDataError` отдаются как HTTP 503 с телом
`{"detail": {"code": "analytics_data_incomplete", "reason_code": "<фиксированный код>"}}`. Поле `reason_code` берётся
только из внутренних констант кодов ошибок, текст свободного сообщения исключения в ответ не попадает.

## 6. Сериализация, безопасность и архитектурные границы

- Свой сериализатор `analytics/serialization.py::api_safe` вызывается **на границе сервиса** до возврата в FastAPI, чтобы
  стандартный `jsonable_encoder` FastAPI не превратил `Decimal` во `float`:
  - `Decimal` → строка `format(value, "f")` без потери точности и экспоненциальной записи;
  - `datetime` → UTC ISO-8601 с `+00:00` (`to_utc`); naive `datetime` вызывает `ValueError` (никогда не уходит на клиент);
  - `date` → `YYYY-MM-DD`, `UUID` → строка, модели Pydantic и вложенные `Mapping`/`list`/`tuple` рекурсируются;
  - относительные/конфигурационные метки UI (`Europe/Moscow` для отображения) делает клиент, храня рядом UTC (`as_of`,
    `trade_ts`, `opened_at`, `closed_at`).
  Глобальный `audit_store.json_safe` не изменялся — формат существующих хеш-цепочек аудита остаётся неизменным.
- Ни один новый маршрут не принимает тело запроса и не изменяет состояние. Добавление аналитических маршрутов не создаёт
  торговых путей: `moex_agent_unauthorized_orders_total` остаётся `0`, `/healthz.live_trading_enabled` остаётся `false`.
- Блокирующие сбои БД (недоступность, `ProgrammingError`, драйверные ошибки): в структурный лог пишутся только
  `trace_id` и `error_type = type(exc).__name__` — без `str(exc)` и без `exc_info` (чтобы DSN с паролем не попал в лог
  через текст драйвера или locals traceback). Ответ клиенту — HTTP 503 `{"detail": {"code": "analytics_unavailable"}}`
  без пароля, имени пользователя и DSN.
- Новый 7-й контракт `import-linter`: пакет `moex_agent.analytics` не импортирует `backtest`, `brokers`, `execution`,
  `risk`, `oms`, `agents`, `api`; `core` также явно запрещает импорт `analytics`. Построитель циклов зависит только от
  `core.determinism` и собственного сериализатора, поэтому вся FIFO-арифметика тестируется чистыми unit-тестами без БД.

## 7. Что остаётся открытым после второго пакета (актуальный перечень, не выдаётся за готовое)

Первоначально открытыми были frontend, свечной ряд, контекст и портфельная сводка — всё это реализовано в §9 ниже.
Остаются открытыми именно следующие части:

- **Потоковая телеметрия и рантайм-запись в БД:** `orderbook_consistent`, монотонный возраст котировки и статус
  `RecoveryCoordinator` (`READY`/`SAFE_WAIT`) пока не персистируются и поэтому в `/context` возвращаются как `null`
  с нейтральным статусом (не зелёным). Также в БД не выгружаются `order_path_latency_ms` p50/p95/p99, `risk_halt_minutes`
  и метрика `duplicate_orders_total`. Непрерывный поток генерации сигналов и исполнения paper в работающем сервисе в
  PostgreSQL ещё не подключён — на пустом томе страница показывает честный `total=0`.
- **Исторический ряд unitized NAV и бенчмарки:** `maxDD` по unitized NAV, Sharpe с заданной rf, бенчмарки MCFTR и
  денежного рынка (RUSFAR), раздельные «доходность кэша» и «доходность позиций», точный `unit_nav` при нескольких внешних
  потоках (требуют марок NAV на момент каждого потока). В `/portfolio` эти поля возвращаются `null` с явным `unit_nav_basis`.
- **Издержки, налоги, дивиденды и корпоративные действия в циклах:** TCA (slippage/impact против модели, среднее
  отклонение и порог YAML — сейчас `tca_threshold_configured = false` в `/portfolio`, поэтому `paper_criterion.status`
  всегда `CODE_READY_WAITING_LIVE_TIME`), налоги НК РФ и `dividend_net`/купоны внутри логических циклов (текущий
  `net_pnl_scope` явно помечает их отсутствие), учёт не-`TRADE` проводок позиции вместо текущего fail-closed 503, шорт
  (после отдельного ADR на `short_enabled`).
- **Режим прогона на уровне записи `fills`:** таблица `fills` не хранит отдельного `paper`/`sandbox`/`backtest` тега
  строки, поэтому UI подписывает показываемый контур как режим подключённого сервиса (`Settings.trading_env`). Поле
  режима источника в учёте требует отдельного изменения схемы/ADR.
- **Оставшиеся точечные сценарии приёмки и CI браузера:** показ `SUBMISSION_UNKNOWN` именно в браузерном сеансе
  (поддержан в API и бейджах), отменённый дивиденд и unresolved incident в браузерной панели (на уровне API `/context`
  и `/portfolio` реакция на открытый CRITICAL-инцидент уже проверена на живой БД), перенос скрипта браузерной приёмки CDP
  в отдельную CI-джобу с установленным Chromium (чтобы не требовать браузер в базовом Python CI-образе).

## 8. Промежуточный результат приёмки первого пакета (до добавления второго пакета, 2026-12-25)

Проверки выполнены на временном native PostgreSQL 16.15 (Windows x64, бинарный wheel `postgresql-binaries` 16.15.0 с
проверкой SHA-256 из PyPI JSON), порт `55432`, `MOEX_REQUIRE_DB=1`, `HYPOTHESIS_PROFILE=ci` (10 000 примеров на
стандартные property-инварианты). Docker Compose не засчитывался: Linux engine на хосте недоступен без WSL (WSL не
устанавливался).

1. **Статика (внутри штатного `scripts/verify_phase0_dod.py`, exit 0 всех этих шагов):**
   - `ruff check` — All checks passed; `ruff format --check` — 114 файлов formatted;
   - `mypy --strict` (`risk`, `oms`, `core`) — 25 модулей без ошибок;
   - полный `mypy src/moex_agent scripts` — 94 модуля без ошибок;
   - `lint-imports` — **7 kept, 0 broken** (89 файлов, 201 зависимость в графе).
2. **Штатный прогон без изменений (`scripts/verify_phase0_dod.py`, одиночный вызов):**
   - pytest: **354 passed, 1 failed, 0 skipped** за 632.30 s из 355 собранных тестов;
   - branch coverage пакета: **89%** (5441 statements); `analytics/serialization.py` — **100%**, `analytics/trades.py`
     — **99%**, `analytics/service.py` — **94%**, `api/main.py` — **96%**;
   - `check_module_coverage.py` по `coverage.json` этого прогона: **пройден** — `Signal` 48/48 строк и 8/8 веток (100%),
     OMS FSM 43/43 строк и 18/18 веток (100%).
3. **Единственное отклонение в штатном одиночном прогоне и его подтверждённая внешняя причина:**
   - Упал только `tests/risk/test_kernel.py::test_short_and_benchmark_guards` на утверждении
     `stats.p99_ms <= Decimal("5")`: измерено `p99_ms = 10.822` (`p50_ms = 0.279`, `p95_ms = 4.854`).
   - Во время проверок на машине работали пользовательские процессы `cs2` (игра Counter-Strike 2, PID 836) и `steam`;
     `Win32_Processor.LoadPercentage` оставался **100%** на 4 логических процессорах (`i7-6700K`) как во время прогона,
     так и при контрольных замерах после него. Полный прогон с coverage под этой нагрузкой шёл ~632–684 с вместо
     ~129 с на свободной машине ранее в тот же день.
   - Изолированные прямые вызовы `measure_pre_trade_latency` (без `pytest` и `coverage`) дали ту же низкую медиану
     `p50 = 0.14–0.20 мс`, но скачущий p99 от `4.845 мс` (один замер прошёл порог) до `8.536 мс` (и до `11.726 мс` в
     последующих запусках pytest при `-p no:cacheprovider`). Отключение GC на тестовый замер картину не изменило.
     Код `risk/kernel.py` и порог `5 мс` пакетом **не менялись**. Процессы пользователя не останавливались и не
     изменялись, порог и тестовый файл не ослаблялись. Дополнительно 3 изолированных повторных запуска pytest этого
     одного теста также превысили порог на внешнем хвосте (`11.726`, `6.110`, `9.068 мс`).
4. **Полный функциональный / property / integration проход на той же живой БД (все 354 остальных теста + отдельные
   функциональные утверждения микробенчмарка):**
   - Запуск: `pytest --cov=moex_agent --cov-branch --cov-report=json --cov-report=term
     --deselect=tests/risk/test_kernel.py::test_short_and_benchmark_guards` с `MOEX_REQUIRE_DB=1`,
     `HYPOTHESIS_PROFILE=ci` — результат **354 passed, 1 deselected, 0 skipped** (exit code `0`), branch coverage
     **89%**, `check_module_coverage.py` снова **пройден** (`Signal` и OMS FSM 100%).
   - Все **16 новых тестов пакета** (9 в `tests/analytics/test_trades.py`, 4 в `tests/api/test_analytics_api.py`,
     3 интеграционных в `tests/db/test_analytics_registry.py`) входят в эти 354 и прошли. Интеграционные тесты
     создают отдельную пустую БД и роль `moex_anapp_*` (NOSUPERUSER) на каждый тест, прогоняют настоящий Alembic
     `upgrade head`, исполняют сигналы/интенты/события через `PostgresWalStore` и fills через `PostgresLedgerStore`,
     вызывают реальный FastAPI `TestClient` под URL ограниченной роли (`readyz` = `ready`), проверяют 401 и рост
     счётчика unauthorized, строковый `Decimal`, UTC ISO, `as_of` с `+00:00`, уникальность `signal_id` в выдаче,
     фильтры, пагинацию без пересечений, неизменность `summary` при `limit=1`, сквозную цепочку с `EXPIRED`-ордером и
     неисполненным `was_executed=false` сигналом (`realized_pnl_rub = 0` рядом с `hypothetical_return_bps`), марки
     открытых позиций, отсутствие марки (`unrealized_pnl_rub = null`), тождество проводок кассы и fail-closed 503 по
     `LOT_SIZE_HISTORY_MISSING` (с последующим восстановлением 200 после вставки истории лотности),
     `OVERSELL_OR_SHORT_UNSUPPORTED` и `NON_TRADE_POSITION_POSTINGS_UNSUPPORTED` — без утечки пароля или строки
     `postgresql` в ответах.
   - Функциональные строки `test_short_and_benchmark_guards` (`SHORT_DISABLED` и `ValueError` из `build_order_intent`
     для отклонённого `L1` решения) выполнены отдельно без изменений — **PASSED**.
   - Контрольный чистый unit-прогон без PostgreSQL (`-m "not integration"`, кластер уже удалён) после всех правок:
     `328 passed, 1 skipped (БД остановлена), 25 deselected integration, 1 failed` — где `failed` снова только тот же
     `test_short_and_benchmark_guards` на внешнем хвосте CPU (`p99 = 8.476 мс`, `p50 = 0.176 мс`); все 13 новых unit
     тестов прошли.

После проверок кластер остановлен через `pg_ctl stop -m fast`; `.tools`, `.verify_tmp`, `.coverage`, `coverage.json`
и кэши инструментов удалены. Служба `com.docker.service` проверена как `Stopped`, процессов `postgres.exe` не осталось.
**Итоговый чистый `exit 0` штатного неизменённого `scripts/verify_phase0_dod.py` получен позже в тот же день (§9 ниже)
при снижении фоновой загрузки CPU, без ослабления теста или порога.**

## 9. Второй пакет: обзорные серверные маршруты и страница `/dashboard` (2026-12-25)

### 9.1 Новые маршруты и точность расчётов

Добавлены модули `analytics/market.py` (чистая сборка серии) и `analytics/overview.py` (чистые сводки кассы,
unit NAV и paper-критерия) и 3 маршрута `GET` в `api/main.py` под `Depends(require_api_token)`:

- `GET /internal/v1/analytics/market/bars` (`instrument_uid` обязателен, `timeframe` по regex `^\d+[smhd]$`, `limit`
  1..2000 по умолчанию 300, необязательный `source`): читает `bars` с PIT-фильтрами `end_ts <= as_of` и `available_ts <= as_of`
  через `DISTINCT ON (instrument_uid, timeframe, start_ts) ... ORDER BY source ASC` (исключает размножение по нескольким
  источникам одного бара и нарушение строгого возрастания `start_ts`), дедуплицирует до единственного `start_ts` и
  запрашивает `limit + 60` последних баров (до 60 прошлых баров — только разгрев прошлого, никакого заглядывания в будущее).
  Коэффициенты `TOTAL_RETURN` и индикаторы считаются переиспользованием `strategies.features` (`total_return_price_factors`,
  `sma_series(50)`, `sma_series(20)`, `atr_wilder_series(14)` — точные дефолты `BaselineParams`), причём OHLC в ряде
  `TOTAL_RETURN` масштабируются общим барным фактором. Строка бара сначала валидируется через `BarEvent`; нарушение
  OHLC/PIT границ даёт fail-closed `BAR_ROW_INVALID`, дубль `start_ts` — `DUPLICATE_BAR_START_TS` (503
  `analytics_data_incomplete`). Добавленная в `analytics` зависимость от `strategies.features` разрешена нашим 7-м
  контрактом `import-linter` (`strategies` не входит в запрещённые для `analytics` пакеты; зависимость чистая, только `core`).
  Сервис также валидирует `timeframe` и границы параметров до запроса к БД.
- `GET /internal/v1/analytics/context`: kill-switch singleton из `kill_switch_state` (`KILL_SWITCH_STATE_MISSING` при
  отсутствии строки), метрики `reconcile_incidents` с `FILTER (WHERE status ...)` (`status <> 'RESOLVED'` считается
  нерешённым — включает `ACKNOWLEDGED`), последний доступный `MAX(end_ts)` по `bars` (`available_ts <= as_of`), активное
  окно `session_intervals` (`start_ts <= as_of < end_ts`, `available_ts <= as_of`; выбираются только реально
  существующие колонки таблицы `exchange`, `session_profile`, `interval_type`, `start_ts`, `end_ts` — `venue_kind`
  находится в `session_calendar`, не в `session_intervals`, что поймано интеграционным тестом до выпуска). Приоритет
  статуса `health.status`: `RISK_HALT` → `RECONCILE_INCIDENTS` → `NO_MARKET_DATA` → `DATA_PRESENT_TELEMETRY_INCOMPLETE`.
  Во всех случаях `healthy_confirmed = false`, потоковые поля `orderbook_consistent`/`monotonic_quote_age_ms`/
  `recovery_coordinator_state` равны `null` и перечислены в `unavailable_telemetry`.
- `GET /internal/v1/analytics/portfolio` (`account_id` обязателен): использует тот же `_load_account_cycles` внутри
  единого снапшота, поэтому проверяет согласованность с `position_ledger` и отсутствие не-`TRADE` корректировок.
  Касса раскладывается по `entry_type` (`summarize_cash_ledger`) с опубликованным на русском правилом сверки
  `cash_ledger_total_rub = external_flows_net_rub + non_external_cash_rub` и внутренним разложением не-внешних проводок
  без остатка (`principal + commission + exchange_fee + dividend/coupon + tax + other == non_external`). Внешние
  пополнения/выводы никогда не входят в торговый PnL. `NAV = cash_ledger_total_rub + positions_market_value_rub`
  (комиссии уже списаны из кассы, поэтому входные комиссии не вычитаются из `NAV` второй раз!), и `nav_rub` равен `null`,
  если хотя бы одна открытая позиция не имеет марки. `unit_nav` вычисляется без исторических марок только при ровно
  одном положительном внешнем пополнении (стартовая цена единицы 1), иначе `null` с машинной причиной `unit_nav_basis`.
  В `paper_criterion` из `overview.py`: чек-лист `MODE_PAPER`, `WINDOW_STARTED`, `REAL_TIME_4_WEEKS` (28 реальных суток
  по часам БД), `MAIN_TRADING_DAYS_20` (по `session_calendar` `session_profile='main'` и `is_trading_day=TRUE` в датах
  окна МСК, дополнительно выводится число дней с `fact_traded IS NULL`), `CLOSED_LOGICAL_TRADES_30` (циклы с `closed_at`
  внутри окна — никаких отдельных fills или исторического replay), `ZERO_UNRESOLVED_RECONCILE` и `TCA_WITHIN_THRESHOLD`.
  Пока порог TCA не задан в `risk_limits.yaml` (`tca_threshold_configured=False`) статус не может перейти даже в
  `ELIGIBLE_FOR_HUMAN_REVIEW`, а всегда остаётся `CODE_READY_WAITING_LIVE_TIME`.

В существующие ответы `/signals`, `/trades`, `/trades/{cycle_id}` добавлено верхнеуровневое поле `trading_env` —
контур текущего подключённого сервиса из `Settings.trading_env`. Сериализатор сериализованных словарей на границе
сервиса унифицирован хелпером `api_dict` (`{str(k): api_safe(v) ...}`), чтобы не зависеть от выбора перегрузки mypy
при `dict[str, Any]` и исключить преобразование `Decimal` во `float` стандартным энкодером FastAPI.

### 9.2 Страница `/dashboard` и её безопасность

Страница собрана без npm/сборщиков на ванильном HTML/CSS/JS и внутреннем SVG-графике, отдаётся из пакета
`src/moex_agent/api/static/` и включена в wheel явно через `force-include` (`src/moex_agent/api/static` →
`moex_agent/api/static` в `pyproject.toml`), поэтому работает как из исходников, так и из установленного wheel
в Docker-образе (в `Dockerfile` есть `COPY src` и сборка wheel `uv sync`, `.dockerignore` статику не исключает).

Модель безопасности:
- Статический каркас (`/dashboard`, `/dashboard/`, `/dashboard/dashboard.js`, `/dashboard/dashboard.css`) не содержит
  секретов и не запрашивает данные сам по себе. Отдаётся с фиксированным набором заголовков: `Content-Security-Policy`
  (`default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; font-src 'self';
  base-uri 'none'; form-action 'none'; frame-ancestors 'none'; object-src 'none'`, без `'unsafe-inline'` и без
  `'unsafe-eval'`), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`,
  `Cache-Control: no-store`, `Cross-Origin-Resource-Policy: same-origin`. Маршруты с фиксированными путями файлов —
  параметр имени файла отсутствует, path traversal невозможен. Для `/favicon.ico` добавлен ответ 204.
- JS получает данные только с `X-API-Key` (пользователь вставляет токен в `type="password"`), сохраняет токен только
  в `sessionStorage` текущей вкладки, не использует `localStorage`, cookie (`credentials: 'omit'`), URL-параметры или
  `console.log` для токена. CORS не включается, CSRF через cookie исключён, а чужой сайт не может прочитать ответы без
  токена (кастомный заголовок требует preflight, которого нет).
- Защита от XSS: в `dashboard.js` запрещены `innerHTML`, `insertAdjacentHTML`, `eval(` и `.style.` — весь текст вставляется
  через `textContent`, стили только через CSS-классы внешнего `dashboard.css`, SVG геометрия через `setAttribute`
  атрибутами (`x`, `y`, `points`, `d` и т.д.), SVG-окраска — через CSS-классы внешнего стиля. Эти инварианты проверяются
  автоматическими тестами в `tests/api/test_analytics_api.py`.
- Денежные значения и `Decimal` строки отображаются без преобразования во `float` (только строковая группировка тысяч,
  знак `+`/`−` и чисто строковый сдвиг запятой для `%` из `win_rate`/`return_bps`); для ценовых уровней/VWAP/ATR с
  периодической дробью в таблице показывается компактная форма с полной точной строкой в `title` и в карточке детали.
  `Number` применяется только к координатам геометрии SVG. Часовой пояс отображения — `Europe/Moscow` через
  `Intl.DateTimeFormat` с явным `timeZone: 'Europe/Moscow'`, исходный UTC доступен в подсказках и карточке.
- При 401 обработчик сравнивает токен запроса (`sentToken`) с текущим `state.token`, чтобы поздний ответ старого запроса
  не стёр новый уже введённый валидный токен; при актуальном 401 очищаются `state.token`, поле ввода и `sessionStorage`.
  При 503/401 старые сводные карточки, старый `as_of` и прежняя карточка детали скрываются, чтобы не оставлять на экране
  устаревшие цифры от другого счёта. Кнопка «Очистить» удаляет токен и немедленно скрывает все показанные данные.

### 9.3 Локальный запуск `Settings` с `.env` хоста

При запуске `uvicorn moex_agent.api.main:create_app --factory` из корня репозитория без Docker выявлен предсуществующий
дефект окружения: штатный `.env` из `scripts/init_env.py` содержит compose-ключи `POSTGRES_USER`, `POSTGRES_PASSWORD`,
`POSTGRES_DB`, `APP_DB_PASSWORD`, `DB_PORT`, `API_PORT`, которых нет среди полей `Settings`, а в установленной версии
`pydantic-settings` при `extra="forbid"` dotenv-источник передавал эти лишние ключи в валидацию и падал с `extra_forbidden`.
В тестах это скрывалось `_env_file=None`, а в Docker `.env` не копируется (`.dockerignore`), поэтому контейнер не падал.

Применено штатное решение библиотеки `pydantic-settings`: в `SettingsConfigDict` добавлено `dotenv_filtering="only_existing"`.
Оно заставляет источник `.env` возвращать только существующие поля `Settings`, при этом:
- явные аргументы `Settings(unknown_setting="x")` по-прежнему вызывают `ValidationError` (`extra="forbid"` сохранён);
- неверные значения известных полей из `.env` (например `EVENING_SESSION_ENABLED=true`) по-прежнему вызывают `ValidationError`;
- приоритет процессного окружения над `.env` и приоритет явных аргументов над окружением не меняются;
- регрессионный тест в `tests/core/test_config_and_barriers.py` проверяет все три свойства на временном `.env` с
  compose-ключами. Сам `.env` пользователя не изменялся и не читался в лог.

### 9.4 Проверки второго пакета и итоговый чистый DoD

Проверки выполнены на временном native PostgreSQL 16.15 (порт `55432`, `MOEX_REQUIRE_DB=1`, `HYPOTHESIS_PROFILE=ci`):

1. **Неизменённый штатный `scripts/verify_phase0_dod.py` — завершился с `exit code 0`:**
   - `ruff check` и `ruff format --check` — 118 файлов, чисто;
   - `mypy --strict` (`risk`, `oms`, `core`) — 25 модулей, полный `mypy src/moex_agent scripts` — **96 модулей**, без ошибок;
   - `lint-imports` — **7 kept, 0 broken** (новых нарушений импорта `analytics` → `strategies.features` нет);
   - pytest — **367 passed, 0 skipped, 0 failed** за 300.27 s (с учётом Hypothesis CI 10 000 примеров на стандартные
     property-инварианты и прохождением штатного `test_short_and_benchmark_guards` — микробенчмарка латентности);
   - общий branch coverage — **90%** (5718 statements). Покрытие новых модулей: `analytics/overview.py` — **100%**
     (65/65 строк, 12/12 веток), `analytics/serialization.py` — **100%** (28/28, 16/16), `analytics/market.py` — **98%**
     (74/76 строк, 8/8 веток), `analytics/trades.py` — **99%** (326/327), `analytics/service.py` — **91%**, `api/main.py` —
     **96%**. Гейт `check_module_coverage.py` пройден: `Signal` 48/48 и 8/8 (100%), OMS FSM 43/43 и 18/18 (100%).
   - `scripts/generate_tinvest_proto.py --check` — прошёл (`Generated T-Invest stubs match pinned sources`).
   - Контрольный unit-прогон после полного удаления PostgreSQL, бинарников, `.verify_tmp` и кэшей (`-m "not integration"`):
     **339 passed, 1 skipped (штатный skip проверки `readyz` при недоступной БД), 27 deselected, exit code 0**.

2. **Браузерная приёмка реальной страницы (headless Google Chrome через CDP по WebSocket):**
   Для проверки намеренно была создана отдельная временная локальная БД `moex_ui_preview` с миграциями Alembic и
   записями, созданными через реальные `PostgresWalStore` и `PostgresLedgerStore` под ограниченной ролью `moex_ui_app`
   (`NOSUPERUSER`) — 13 сигналов, 3 закрытых цикла SBER (+116, +144, −104 ₽; отсюда `win_rate = 66.67 %`, среднее
   `+52 ₽`, медиана `+116 ₽`, `profit factor = 2.5`, комиссии `14 ₽`), открытая позиция SBER с частичным закрытием и
   остатком (+56 ₽ реализовано на закрытой части и отдельная оценка нереализованного PnL), открытая позиция LKOH без
   бара (демонстрация `нет марки` и `— (неполно)`), вето-сигнал с `signal_outcomes` `was_executed=false`, `realized_pnl_rub=0`,
   `hypothetical_return_bps=87.5`, сигнал с `EXPIRED` заявкой, активный сигнал `APPROVED_NO_INTENT`, бары SBER/GAZP с
   `price_adjustments` (поэтому `TOTAL_RETURN` отличается от `RAW` на прошлых барах), интервал сессии `main` и отдельный
   счёт `ACC-BADLOT` без истории `lot_size` для проверки fail-closed 503. Сами страницы не содержат ни одной демо-константы:
   все данные загружены в PostgreSQL через учётные/OMS-репозитории, а тестовая БД после проверки полностью удалена.

   Прогон через CDP (`Page`, `Runtime`, `Emulation.setDeviceMetricsOverride`, `Page.captureScreenshot`) прошёл **16 из 16
   сценариев без единого падения**, включая:
   - начальную оболочку без токена (данные не запрашиваются, пустые подписи честные), двухколоночный layout на 1440px
     по геометрии `getBoundingClientRect()`;
   - 401 по неверному токену: очистка поля токена, удаление из `sessionStorage`, `localStorage.length == 0`;
   - вход по верному токену: загрузка `total: 13` сигналов и `total: 5` циклов, точное отображение всех сводных цифр,
     отсутствие строк `NaN`, `undefined`, `[object Object]`, `Infinity`, отсутствие токена в `outerHTML`;
   - клик на сигнал → серверный фильтр `signal_id` в блоке 2 (`total` стал `1` согласно ответу API), маркеры fills и
     уровни цены на `RAW`, переключатель `TOTAL_RETURN` (ценовые маркеры fills скрыты со шкалы, подпись ряда меняется);
   - клик на сделку → карточка с бейджем «Проводки сошлись с леджером» и точным числом строк fills (2 из 2 по `fills_count`),
     подсветка связанных строк сигналов в блоке 1 (2 строки `.row-linked`);
   - обратный переход по кнопке сигнала из карточки сделки → карточка сигнала открыта в блоке 1 при неизменном фильтре
     блока 2 и с явным баннером-пояснением;
   - фильтр `active_only` на сервере (3 активных из 13, в таблице нет строк `TTL истёк`), фильтр `status=OPEN` (`total: 2`,
     в карточках нет `∞` и нет подмены `win_rate` на 0%);
   - `503 analytics_data_incomplete` (`reason_code: LOT_SIZE_HISTORY_MISSING`) для `ACC-BADLOT`: баннер с текстом
     «Это НЕ «записей нет»», скрытие сводных карточек, примечания со старым `as_of` и прежней карточки детали сделки,
     отображение причины и в портфельной панели; последующее восстановление 200 на основном счёте и реальное пустое
     состояние `total=0` при фильтре несуществующего тикера без баннера ошибки;
   - узкий экран 390×844: блоки складываются вертикально, `document.documentElement.scrollWidth - window.innerWidth <= 0`,
     все кнопки/поля навигации и фильтров внутри ширины окна; затем кнопка «Очистить» удаляет токен и скрывает данные;
   - итоговые гейты: **0 `Runtime.exceptionThrown`, 0 нарушений CSP, 0 неожиданных ошибок консоли JS**, и метрика
     Prometheus `moex_agent_unauthorized_orders_total 0.0`.
   Ключевые скриншоты (desktop, детали сделки, 503-состояние и мобильный 390px) просмотрены визуально. Найденные по
   скриншотам дефекты вёрстки (перенос кнопки «Открыть» по буквам, ширина kv-сетки для UTC-меток, длинная строка ATR,
   оставание старой карточки детали при ошибке 503 на новом счёте) исправлены в коде и повторно проверены полным прогоном
   16 сценариев перед сдачей.

3. **Очистка после всех прогонов:** все временные серверы превью (`uvicorn` на портах 18080–18082) остановлены только
   по их PID слушающих сокетов, headless Chrome закрыт по PID дерева процессов, вкладка панельного браузера закрыта,
   временная превью-БД и её роль удалены. Затем остановлен временный PostgreSQL 16.15 (`pg_ctl stop -m fast`) и удалены
   `.tools`, `.verify_tmp`, `coverage.json`, `.coverage*`, каталоги кэшей инструментов. Служба `com.docker.service`
   осталась `Stopped`, процессов `postgres.exe` не осталось, `.env` пользователя не изменялся.
