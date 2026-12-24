# MOEX-Agent

Платформа аналитики и поддержки торговых решений на фондовом рынке Московской биржи (MOEX-Agent) с возможностью
исполнения через брокерский API по строгим детерминированным правилам.

**Принцип платформы:** LLM исследует информационное поле и предлагает гипотезы, но решения о размере позиции,
лимитах и исполнении принимает **только детерминированный код** (Risk Kernel + OMS state machine + WAL).
LLM никогда не выставляет и не отменяет заявки, не имеет доступа к торговым RPC брокера и не получает
токенов брокера в свой контур. Платформа **не обещает доходность**.

**Текущий статус:** **Фаза 0 завершена (каркас, контракты, защиты, DDL, 8 ADR, threat model STRIDE, тесты,
Docker Compose)** → **СТОП до явной команды человека «продолжай Фазу 1»** (протокол §0 и §10 ТЗ v2).
Капитал **не привязан к фиксированной сумме** по указанию человека (`capital_rub: null`, расчёт от сверённого
капитала счёта в процентах риска). На реальные деньги система на этой стадии не выходит никогда: `TRADING_ENV`
по умолчанию `paper`, live-путь исполнения физически не подключён и закрыт четырьмя рубежами (`core/barriers.py`).

---

## Быстрый старт (Windows / Linux с Docker Compose)

Требования: Docker Desktop (или Docker Engine с Compose v2) с запущенным демоном, Python **3.12**, `uv`
(`python -m pip install --user uv`).

```bash
# 1. Генерация локального .env со случайными паролями БД и токеном API (никогда не коммитится)
python scripts/init_env.py

# 2. Синхронизация окружения разработки по lock-файлу (Python 3.12+)
uv sync --frozen

# 3. Подъём стека на чистом томе БД: PostgreSQL 16 -> alembic upgrade head -> FastAPI app (healthy)
docker compose up -d --build --wait
docker compose ps -a

# 4. Проверки живых внутренних эндпоинтов (опубликованы только на 127.0.0.1)
curl -sS http://127.0.0.1:8000/healthz
curl -sS http://127.0.0.1:8000/readyz
```

`readyz` вернёт `{"status":"ready","schema_revision":"0001_phase0_schema","kill_switch_mode":"NORMAL"}` —
это значит, что `app` подключается к PostgreSQL под **ограниченной ролью приложения** `moex_app` (не суперпользователем),
схема БД на головной ревизии, а строка kill-switch в БД на месте. `live_trading_enabled` в `/healthz` всегда `false` в Фазе 0.

### Проверка `alembic upgrade head` вручную (на пустой или текущей БД)

В контейнере миграций/приложения (использует `DATABASE_URL` владельца для `migrate`):

```bash
docker compose run --rm migrate alembic upgrade head
docker compose exec -T app alembic current   # запускается под ролью moex_app: 0001_phase0_schema (head)
```

Или с хоста через локальный `.venv` (нужен `.env` с `POSTGRES_*` и доступный `127.0.0.1:5432`):

```bash
# PowerShell (пример; значения паролей берутся из локального .env, не хранятся в командной строке README):
# $env:DATABASE_URL = "postgresql+psycopg://<user>:<password>@127.0.0.1:5432/moex"
# uv run alembic upgrade head
```

Миграция также проверена на полный цикл `upgrade head → downgrade base → upgrade head` на отдельной
новой пустой базе (`test_alembic_upgrade_downgrade_on_brand_new_empty_db`). При `downgrade base` удаляются
все созданные таблицы (штатная служебная таблица `alembic_version` самого Alembic остаётся пустой с 0 строк).

---

## Команды проверки качества (все команды DoD Фазы 0 реально прогоняются)

Единый скрипт полного прогона статики, контрактов архитектуры и тестов на живом PostgreSQL с профилем
`Hypothesis` **10 000 примеров на каждый инвариант** (`HYPOTHESIS_PROFILE=ci`) и гейтом **100% строк и веток**
для `Signal` и OMS state machine:

```bash
uv run python scripts/verify_phase0_dod.py
```

Отдельные команды (используются и в `.github/workflows/ci.yml`):

```bash
uv run ruff check src scripts tests migrations/env.py
uv run ruff format --check src scripts tests migrations/env.py
uv run mypy --strict src/moex_agent/risk src/moex_agent/oms src/moex_agent/core
uv run mypy src/moex_agent scripts
uv run lint-imports pyproject.toml
MOEX_REQUIRE_DB=1 HYPOTHESIS_PROFILE=ci uv run pytest --cov=moex_agent --cov-branch --cov-report=json --cov-report=term
uv run python scripts/check_module_coverage.py coverage.json
```

Переменная `MOEX_REQUIRE_DB=1` гарантирует, что интеграционные тесты PostgreSQL **не будут пропущены** при
недоступной БД — в этом режиме недоступность БД считается ошибкой запуска проверок. Тесты поднимают
собственную временную базу данных и собственную временную роль приложения в контейнерном PostgreSQL и удаляют
их после прогона; каждый тест внутри общих таблиц изолирован транзакцией с откатом (`ROLLBACK` или `SAVEPOINT`).
`.env` хоста в unit-тестах изолирован автоматически фикстурой `conftest.py` (рабочий каталог теста меняется на
временную папку `tmp_path`, переменные окружения очищаются).

Проверка секретов `gitleaks 8.30.1` (закреплена версией и SHA-256 официального архива):

```bash
# В CI скачивается официальный Linux tar.gz и проверяется SHA256:
# 551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb (gitleaks_8.30.1_linux_x64.tar.gz)
gitleaks protect --staged --verbose --redact   # перед коммитом: проверка проиндексированных файлов
gitleaks detect --source . --verbose --redact  # после коммитов: проверка истории коммитов
```

`.pre-commit-config.yaml` содержит локальные хуки (`repo: local`, `language: system`), не требующие загрузки
непроверенных внешних репозиториев хуков. В CI гейты выполняются независимо от наличия локального pre-commit.

---

## Архитектура и безопасность (что уже реализовано и проверено в Фазе 0)

- **Единый доменный путь (ports & adapters):** пакет `src/moex_agent/` с подпакетами `core`, `data`,
  `strategies`, `risk`, `oms`, `execution`, `backtest`, `agents`, `api` (и изолированный `brokers/` для
  клиентов брокера Фазы 1). `core` не импортирует ничего из других внутренних пакетов; `strategies`, `risk`,
  `oms` не импортируют `backtest`, клиентов брокера и исполнения. Контроль — 6 контрактов `import-linter`
  (все KEPT) + AST-тесты.
- **Жёсткий контракт `Signal`:** `src/moex_agent/core/signal.py` — точные поля и валидаторы из §5 ТЗ
  (`extra="forbid"`, `Decimal`, aware datetime, `data_asof <= generated_at < valid_until`, TTL по источнику
  30 мин / 4 ч / 24 ч, обязательный `max_entry_price` для `LONG` и `min_entry_price` для `SHORT`).
  **100% покрытие строк и веток** тестами (включая naive datetime, все ветки валидаторов, `extra="forbid"`,
  граничные TTL и property-тесты на 10 000 примеров).
- **Схемы всех сообщений шины:** `src/moex_agent/core/messages.py` (`extra="forbid"`, `Decimal` для денег/цен,
  `UtcDatetime` для меток UTC, `EventMeta` с полями `event_ts` nullable, `recv_ts`, `mono_ns`, `stream_id`,
  локальным `source_seq` и `ingest_seq`): `QuoteEvent`, `BarEvent` (бар без сделок обязан быть `is_stale=True`),
  `SignalEnvelope` (обёртка дискриминатора шины вокруг неизменного `Signal`), `RiskDecision` (запрет `approve`
  в `L1` и OPEN вне `NORMAL`), `OrderIntent` (`idempotency_key: UUID`, защита `confirm_margin_trade` и
  `PRICE_TYPE_POINT`), `OrderEvent`, `FillEvent`, `KillSwitchEvent`, `CashLedgerEntry` (ненулевые проводки),
  `SignalOutcome` (запрет ненулевого реального PnL у неисполненного сигнала). Проверены точным round-trip и
  `extra="forbid"` для каждого типа.
- **Время и PIT:** монотонные часы для `quote_age` и длительностей (прыжки wall clock на ±5–10 часов не меняют
  `quote_age_ms` — проверено тестом); replay только по `ingest_seq` (`backtest/replay_order.py`, сортировка
  по `event_ts` отвергается проверкой монотонности `ingest_seq`); `available_ts` бара не раньше
  `end_ts + feed_delay`; PIT SQL фильтры `available_ts <= t` и `ingested_ts <= t` проверены на PostgreSQL.
- **Риск-контур и защита лимитов:** `config/risk_limits.yaml` и `config/quant_gate.yaml` со схемами Pydantic
  `extra="forbid"`. Ослабление лимитов/порогов через YAML запрещено без `HumanAdrApproval`
  (`assert_config_change_permitted` — разрешено только доказуемое ужесточение с обязательным ростом `version`,
  неизвестные поля/метаданные меняются по явному ADR). Чистые правила kill-switch (`risk/kill_switch.py`),
  атомарное одноразовое L2 подтверждение TTL 60 с по хешу ордера (`risk/approvals.py`, проверено гонкой 6 потоков
  в PostgreSQL), пороговый квант-гейт с запретом деления при `IS Sharpe <= 0` и чтение `n_trials` **только**
  SQL `count(*)` из `experiment_trials` без параметра `n_trials` (`risk/quant_gate.py`).
- **OMS и трёх ID:** `oms/state_machine.py` (12 статусов, терминальные без выходов, `SUBMISSION_UNKNOWN → SENT`
  запрещён, **100% строк и веток**, исчерпывающая матрица 12×12 и Hypothesis); `oms/ids.py` (`OrderIdBook` с
  историей биржевых ID, отдельными предварительными внутренними ID первого сообщения стрима по документации
  `orders_state_stream.md` и переносом `trade_order_id` при клиринговой перевыставке); `oms/wal.py`
  (`synchronous_commit`, защита отправки до WAL) и `oms/recovery.py` (anti-catch-up после рестарта);
  `PaperExecutionAdapter` (`execution/paper.py`) без импорта/атрибутов брокерского клиента и токенов, с
  идемпотентностью ордеров и дедупом fills.
- **Защиты агентов (с Фазы 0, агентов рантайма ещё нет):** пакет `moex_agent.agents` физически не импортирует
  `OrderIntent`, OMS, исполнение, риск или брокеров; `exec`/`eval` запрещены во всём `src/` AST-тестом.
  Реализованы SSRF/доменный/редиректный/размерный фильтры (включая `169.254.169.254` и IPv4-mapped IPv6),
  изоляция внешнего текста с нейтрализацией делимитера, PIT-проверка `evidence_refs`, проверка дословной цитаты
  (`verify_fundamental_quote` с `ingested_ts <= data_asof`), фильтр вывода LLM в `Signal` (защита от подмены
  `source=QUANT_RULE`, шорта, `L3`, фейковых дат и цитат; лимиты 6/час и риск ≤25%; проверка `knowledge_cutoff`
  для исторических LLM бэктестов). Модули `agents/security.py` и `agents/proposal_guard.py` имеют **100%**
  покрытие строк и веток.
- **Четыре рубежа от прода:** `core/barriers.py` проверяет несовпадение `TRADING_ENV` ↔ endpoint ↔ тип/наличие
  токена ↔ `DEDICATED_ACCOUNT`, отсутствие prod-токена вне live и в окружении агентов, `kill_switch=NORMAL`,
  полный reconcile, `LIVE_TRADING_ACK` и автономию не выше `L2` на старте. ИИС-3: частичный вывод кэша после
  kill-switch запрещён функцией `partial_cash_withdrawal_allowed_after_kill_switch`.
- **База данных (Alembic `0001_phase0_schema`):** 33 таблицы и 5 view — все группы §9 (временные справочники
  с exclusion-ограничениями непересечения интервалов, календарь дат и окон с аукционами/клирингами, исторический
  состав индекса, сырые `bars` и отдельные `price_adjustments`, корп. действия, макро, `documents` с `content_hash`
  UNIQUE и индексом по `ingested_ts`, бинарные кассеты ответов без токенов, полный контур `signals` →
  `risk_decisions` → `order_intents`/`orders`/`order_id_history`/`order_events`/`fills` → `position_ledger`/
  `cash_ledger`/`cash_reservations`, `autonomy_approvals`, персистентный singleton `kill_switch_state`,
  `reconcile_incidents`, хеш-цепочка `audit_log`, `experiment_trials` и lockbox окна/одноразовые открытия,
  `outbox_events`, `llm_usage_ledger`, аналитические `signal_outcomes` и view воронки/PnL сигналов).
  - **Привилегии БД:** роль приложения имеет **только `INSERT`/`SELECT`** на `audit_log`, `order_events`,
    `cash_ledger` (и все остальные append-only таблицы) и **ни одной привилегии `DELETE` или `TRUNCATE`** на
    всю схему. Append-only триггеры на уровне statement блокируют `UPDATE`/`DELETE`/`TRUNCATE` даже владельцу
    таблицы (проверено тестами). Триггер БД запрещает вставку `order_intents` без одобренного `RiskDecision`
    (и блокирует `L1`, не-`NORMAL` kill-switch для `OPEN`, чужой `signal_id`/`limits_sha256` и просроченный
    сигнал). Lockbox ограничен датами 6–12 мес. и **одним необратимым открытием на уровне БД**.

---

## Структура репозитория

```
├── pyproject.toml, uv.lock         # зависимости, ruff, mypy strict, pytest, coverage, 6 контрактов import-linter
├── Dockerfile, docker-compose.yml  # образы по digest, uv.lock frozen, non-root, read_only, порты 127.0.0.1
├── alembic.ini, migrations/        # Alembic env.py (DATABASE_URL из env) и миграция 0001_phase0_schema.py
├── config/                         # версионируемые risk_limits.yaml и quant_gate.yaml
├── third_party/investapi/          # официальные .proto T-Invest на commit 3eaf23a... + PROVENANCE + LICENSE
├── infra/postgres/init/            # инициализация роли приложения в контейнере PostgreSQL
├── infra/certs/                    # публичный корень корпоративного CA (non-secret, для проверки TLS в контейнере)
├── scripts/                        # init_env.py, export_corporate_ca.ps1, verify_phase0_dod.py, check_module_coverage.py
├── src/moex_agent/                 # core, data, strategies, risk, oms, execution, backtest, agents, api, brokers
├── tests/                          # unit, Hypothesis property, architecture AST, API и интеграция PostgreSQL + фикстуры ISS
├── .github/workflows/ci.yml        # CI: gitleaks (SHA-256 пин), ruff, mypy, import-linter, alembic, pytest+cov, compose smoke
└── docs/                           # ASSUMPTIONS, C4, 8 ADR, STRIDE threat model, валидация, источники/ТА/ФА, runbooks
```

---

## Документация

- [docs/ASSUMPTIONS.md](docs/ASSUMPTIONS.md) — дефолты, проверенные тарифы с датами верификации, бюджеты,
  особенности капитала и **пакет из 7 вопросов** «Параметр | Дефолт | Что меняет» (без блокировки работы).
- [docs/architecture/C4.md](docs/architecture/C4.md) — C4 Context / Container / Component (Mermaid), 7 границ
  доверия (TB-1…TB-7) и бизнес-потоки сигналов, онлайн-аналитики и учёта PnL.
- [docs/adr/README.md](docs/adr/README.md) — индекс **8 ADR** (`0001`–`0008`) с верифицированными ссылками на
  `.proto` T-Invest, markdown документацию и пресс-релизы MOEX.
- [docs/security/THREAT_MODEL.md](docs/security/THREAT_MODEL.md) — STRIDE таблица «угроза → мера → автотест»
  (26 сценариев, включая все обязательные кейсы §5 и §8) с честным статусом проверки каждого.
- [docs/validation.md](docs/validation.md) — формулы PSR/DSR, пороги квант-гейта, правила purged walk-forward /
  embargo, `n_trials` и lockbox (численная реализация по рядам — Фаза 1 DoD №4).
- [docs/RESEARCH_AND_SOURCES.md](docs/RESEARCH_AND_SOURCES.md) — выбор терминала и открытой площадки онлайн-аналитики,
  источники реальных котировок против задержанного ISS (`has_delay=1`), база технического анализа и его
  PIT-ловушек, база фундаментального анализа по секторам MOEX и тиры площадок информационного поля / законно
  чувствительных данных (с проверенными датами доступности URL и PIT-правилами).
- [docs/runbooks/README.md](docs/runbooks/README.md) — эксплуатационные процедуры (проверенные операции Фазы 0
  и проектные runbook'и Фазы 1 DoD №7), критерий завершения живого paper и `CODE_READY_WAITING_LIVE_TIME`.
- [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md) — полный перечень отложенного функционала с флагами OFF и
  открытыми `TODO(VERIFY_...)` для живой сверки в Фазах 1–3.

## Правила эксплуатации и безопасности

- Никогда не коммитить `.env`, токены брокера, пароли БД, приватные ключи или session-файлы Telegram.
  `gitleaks` в CI и pre-commit проверяет это автоматически.
- Секреты БД в `docker-compose.yml` задаются через обязательные переменные (`${VAR:?...}` — compose падает,
  если они не заданы, дефолтных паролей нет). Порты `5432` и `8000` публикуются только на `127.0.0.1` хоста.
- Не выставлять `TRADING_ENV=live` и не выпускать/подкладывать prod-токен на машину разработки или в контейнеры
  агентов: в Фазе 0 live-торговый клиент физически отсутствует, а в будущих фазах его запуск возможен только
  при выполнении всех 4 рубежей, квант-гейта на чистом lockbox, набранного живого paper и явной команды человека.
- Ручные сделки на выделенном счёте робота (`DEDICATED_ACCOUNT`) запрещены — на этапе подключения сверки они
  вызывают инцидент `EXTERNAL_TRADE` и режим `HALT_NEW`.

## Переход к Фазе 1

Протокол §0: Фаза 0 завершается **СТОПом на ревью человека**. Следующие действия выполняются только после
явной команды **«продолжай Фазу 1»** (или сначала ответа/корректировки на 7 вопросов из `docs/ASSUMPTIONS.md`
— поздний ответ фиксируется в `ASSUMPTIONS.md` и, при изменении лимитов/архитектуры, через ADR).
