# ADR-0002 — Единый доменный путь сигнала и ports & adapters (с изоляцией LLM от ордеров)

- Статус: Принято (Фаза 0, 2026-12-24)
- Контекст: §2 и §5 ТЗ v2. Классы стратегии, риск-ядра и OMS state machine должны быть **одними и теми же** в
  backtest, replay, paper и live; меняются только порты `MarketDataPort`, `ExecutionPort`, `ClockPort`,
  `BrokerPort`. LLM исследует, но никогда не выставляет/не отменяет заявки и не имеет торговых токенов.

## Решение

### 1. Единый поток решений и порты

Единый путь:

`MarketData Gateway (порт MarketDataPort) → нормализация/дедуп/контроль дыр → append-only события в PostgreSQL`
`→ транзакционный outbox + asyncio.Queue с backpressure → Online Feature Engine → Strategy Engine →`
`Signal (core/signal.py) → Risk Kernel (детерминированный код, память, право veto) → RiskDecision →`
`OMS state machine (core/enums OrderStatus + oms/state_machine.py) → WAL (order_intents, synchronous_commit) →`
`ExecutionPort (PaperExecutionAdapter | TInvestSandboxAdapter | TInvestLive за EMS)`.

В `src/moex_agent/core/ports.py` объявлены Protocol-интерфейсы (без кода адаптеров и без `pass`):

- **`ClockPort`**: `now() -> datetime` (aware UTC) и `monotonic_ns() -> int`. Реализации `SystemClock` (боевое
  время) и `VirtualClock` (replay/тесты) в `core/time.py`. Домен и риск никогда не вызывают `datetime.now()`
  напрямую (на горячем пути решений время только через `ClockPort`).
- **`MarketDataPort`**: `stream_quotes(instrument_uids) -> AsyncIterator[QuoteEvent]` и
  `async get_latest_quote(instrument_uid, class_code) -> QuoteEvent | None`. Стратегии/риск получают
  нормализованный `QuoteEvent` (поля `recv_ts`, `mono_ns`, `trading_status`, `venue`, `session_profile`,
  `orderbook_consistent`), а не сырой `MarketDataResponse` брокера или словарь ISS.
- **`ExecutionPort`**: `async submit_order(intent: OrderIntent) -> OrderEvent` и
  `async cancel_order(*, account_id, order_uuid, exchange_order_id) -> OrderEvent`.
  `PaperExecutionAdapter` явно наследует `ExecutionPort` (статическая проверка сигнатур mypy), а live/sandbox
  адаптеры в Фазе 1 будут реализовывать тот же порт **только через OMS** (вызывающий никогда не минует риск и WAL).
- **`BrokerPort` (read-only для сверки и справочников):** `fetch_positions`, `fetch_cash`, `fetch_open_orders`.
  Чтение состояния брокера разделено с записью ордеров: сервис сверки (Reconciliation) имеет `BrokerPort` и
  `ExecutionPort` отмены, но LLM-агенты и стратегии **не получают ни один из этих портов с правом записи**.
  `PaperExecutionAdapter` не имеет доступа ни к `BrokerPort` ордеров, ни к торговым RPC брокера вообще.
- **`AuditPort`**: `append_audit(record)` — запись аудита в append-only `audit_log` (сбой записи → стоп новых
  заявок, см. ADR-0005).

### 2. Структура каталогов и контроль зависимостей

`src/` содержит пакет `moex_agent`, внутри которого ровно требуемые §2 подпакеты:
`core`, `data`, `strategies`, `risk`, `oms`, `execution`, `backtest`, `agents`, `api` (плюс `brokers` для
изоляции клиентов брокера от `execution/policy.py` и `PaperExecutionAdapter`). Имя верхнего пакета `moex_agent`
выбрано вместо глобальных имён верхнего уровня `core`/`data`/`api`, чтобы исключить коллизии имён с пакетами из
PyPI при установке `.venv` и Docker. Зафиксировано в `pyproject.toml` (`hatch` `packages = ["src/moex_agent"]`).

Контроль границ двойной: `import-linter` (`grimp` анализирует граф модулей) **и** AST-тесты в
`tests/architecture/test_imports.py` (не зависят от конкретного инструмента):

1. `strategies`, `risk`, `oms` **не импортируют** `moex_agent.backtest`, `moex_agent.brokers`,
   `moex_agent.execution`, `moex_agent.data`, `moex_agent.agents`, `moex_agent.api` (контракт `forbidden` +
   AST-тест на каждый `.py` файл этих пакетов). Их единственная точка связи — объекты контрактов `core`.
2. `strategies`, `risk`, `oms` **независимы друг от друга** (контракт `independence`): риск не знает класс
   стратегии (видит `Signal` из `core`), стратегия не знает внутренностей риска/OMS, OMS получает решение и
   интент через типы `core` (`RiskDecision`/`OrderIntent`), а не через импорт модуля `risk`.
3. `core` полностью автономен (контракт `core is standalone` — `core` не импортирует ни один другой внутренний
   пакет). Поэтому `Signal` и общие enum живут в `core/signal.py` и `core/enums.py`, а `OrderEvent` в
   `core/messages.py` не импортирует `oms.state_machine` (проверка FSM принадлежит OMS).
4. **`PaperExecutionAdapter` изолирован:** контракт `Paper execution never imports broker clients` запрещает
   `moex_agent.execution.paper` импортировать `moex_agent.brokers`. AST-тест дополнительно запрещает импорты
   `grpc`/`tinkoff` и присутствие имён/параметров `token`, `api_token`, `password` в `paper.py`, а
   `inspect.signature(PaperExecutionAdapter.__init__)` проверяет ровно `self, quote_matching_enabled`.
   Никакого `if is_paper:` внутри боевого клиента брокера: боевой клиент в Фазе 1 будет физически отдельным
   классом в `brokers/tinvest/`, живущим только в отдельном адаптере исполнения и смонтированным с prod-токеном
   исключительно в live-контейнере.
5. **`agents` физически не видят типа ордера:** `moex_agent.agents` запрещено импортировать `moex_agent.oms`,
   `moex_agent.execution`, `moex_agent.brokers`, `moex_agent.risk`, **`moex_agent.core.messages`** (где объявлен
   `OrderIntent`) и `moex_agent.backtest`. `agents` импортирует только `core.signal` (`Signal`) и
   `core.enums` (`AutonomyLevel`). AST-тест проверяет отсутствие идентификаторов `OrderIntent`, `PostOrder`,
   `submit_order` во всём коде `agents`. Результат прохождения `validate_llm_proposal` — объект `Signal`,
   который передаётся наружу вызывающему сервису (стратегическому пайплайну Фазы 2) и попадает на вход
   детерминированного Risk Kernel, но никогда — прямо в OMS или адаптер исполнения.

### 3. Два контура исполнения и четвёртый путь backtest — не смешивать

- **`PaperExecutionAdapter` (`execution/paper.py`)**: наши заявки поверх нашей БД/котировок (в Фазе 0 — учёт
  заявок и состояний FSM с дедупом `idempotency_key` и `fills`, без рыночного матчинга по котировкам — флаг
  `paper_quote_matching_enabled` жёстко `False`; модель исполнения по реальным bid/ask с лимитом участия,
  haircut, impact, комиссиями, выплатами и налогами добавляется в Фазе 1 **общим кодом с бэктестом**).
- **Песочница брокера (`TInvestSandboxAdapter` — Фаза 1):** только проверка транспорта, proto, ошибок, квот,
  state machine и reconcile. Её PnL/Sharpe ничего не доказывают (правила песочницы в ADR-0004 и
  `ASSUMPTIONS.md` — плечо 2, исполнение по last/best без очереди, нет выплат и налогов).
- **Backtest / Replay:** тот же доменный `core` + `VirtualClock` (`ClockPort`) + та же модель исполнения и
  издержек Фазы 1. Тест Фазы 1 DoD №1 «backtest == replay live-engine» сравнивает последовательности
  `RiskDecision` и `OrderIntent` на одном записанном потоке с идентичными хешами (детерминированные UUID
  описаны в ADR-0003).
- **Live (Фаза 3 по явной команде человека):** `TInvestLive` адаптер за EMS, отдельный контейнер, единственное
  место в ФС/окружении, где существует prod full-access токен на выделенный счёт. Перед стартом вызывается
  `check_startup_barriers` (уже реализовано и протестировано — `core/barriers.py`).

### 4. Graceful degradation при сбое LLM и бюджета

- Таблица `llm_usage_ledger` (append-only, `cost_rub NUMERIC >= 0`, `is_backtest BOOLEAN`, `called_at TIMESTAMPTZ`,
  индекс `(is_backtest, called_at)`) уже в миграции Фазы 0, SQL-сумма расхода за месяц протестирована на Postgres.
- Правило каскада (сервис LLM-шлюза в Фазе 2): перед каждым LLM-вызовом читается сумма `cost_rub` за текущий
  календарный месяц по `is_backtest = FALSE` и учитываются зарезервированные параллельные запросы; если
  `spent + estimated_next_call_cost > llm.monthly_budget_rub` (`3000` по умолчанию) — новый LLM-вызов не
  отправляется (стоп генерации новых LLM-сигналов, событие алерта `LLM_BUDGET_STOP`). При таймауте/недоступности
  LLM API или исчерпании бюджета квант-стратегии, работающие независимо от LLM, продолжают исполнять правила
  входа (с учётом их квант-гейта и флагов), а **выходы уже открытых позиций (`position_effect=CLOSE` и управление
  открытыми ордерами через OMS/EMS) работают всегда** — `LlmBudget` никогда не блокирует снижение риска.
- Для `LLM_AGENT` сигналов на горизонте 30 мин отсутствие новых LLM-ответов означает только останов новых
  LLM-идей: открытые по ранее подтверждённым сигналам позиции сопровождаются детерминированными правилами
  выхода/инвалидации и стопами риска, а не «ждут LLM, пока рынок движется».

### 5. Связь с терминалами и внешними аналитическими платформами

Внешние визуальные терминалы (Веб-терминал Т-Банк, QUIK, CScalp, TradingView — обзор и ограничения в
`docs/RESEARCH_AND_SOURCES.md`) находятся **вне** пути сигнала. Их цель — интерактивный контроль глазами человека.
Внешний webhook или файл с идеей, если используется в исследованиях, попадает только как документ/гипотеза в
read-only контур (через входную очередь исследований с `content_hash` и `ingested_ts`), а не как вызов
`ExecutionPort`. Ручные сделки на счёте `DEDICATED_ACCOUNT` запрещены и при сверке приводят к
`reconcile_incidents(kind='EXTERNAL_TRADE')` и `HALT_NEW`.
