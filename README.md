# MOEX-Agent

Платформа аналитики и поддержки торговых решений на фондовом рынке Московской биржи (MOEX-Agent) с возможностью
исполнения через брокерский API по строгим детерминированным правилам.

**Принцип платформы:** LLM исследует информационное поле и предлагает гипотезы, но решения о размере позиции,
лимитах и исполнении принимает **только детерминированный код** (Risk Kernel + OMS state machine + WAL).
LLM никогда не выставляет и не отменяет заявки, не имеет доступа к торговым RPC брокера и не получает
токенов брокера в свой контур. Платформа **не обещает доходность**.

**Текущий статус (2026-12-26):** Фаза 0 завершена. **Кодовые контуры Фазы 1 реализованы локально, но Фаза 1 ещё не
закрыта по внешним условиям живого DoD** (дополнительно реализованы налоги НК РФ по `tax_rules.yaml`, дивиденды и сторно,
RUSFAR/MCFTR/TCA по `paper_acceptance.yaml`, непрерывный `StrategyEngineService` с outbox и персистентной телеметрией,
стримы T-Invest и стримовый дедуп/fill-before-ACK, Telegram L2 сервис, внешний watchdog, ежедневные отчёты, PIT-датасет
Parquet/DuckDB с физическими `dev`/`lockbox`, валидационный раннер только для `source="ISS"`, скрипты бэкапа/restore и
RTO, живой T-Invest Sandbox через `EmsController`/WAL/L2, единый демон paper-контура и Telegram discover, живой брокерский контур
T-Invest Sandbox со стримами/резервами/сверкой — ADR-0013…0018, а также восстановление незавершённых/`SUBMISSION_UNKNOWN`
ордеров из живого брокера после рестарта и push-оповещения L1/риска в Telegram — ADR-0019; всего в репозитории **22 ADR**:
`ADR-0001`–`ADR-0022`). По новой явной команде человека выполнена также
**кодовая разработка пакетов Фазы 2 в offline / replay / shadow контуре** (ADR-0020…0022: read-only Research Gateway и
физическая роль `moex_agent_ro`, IP-pin HTTPS fetcher с полным TLS, PIT RAG и дедуп первоисточников, `LlmGateway` с бюджетом
≤3000 ₽ до HTTP/кассетами replay/cutoff/circuit breaker, `ResearchStateGraph`, `FundamentalsAgent`, `PostMortemAgent`,
`RiskReporter`, AST-фильтр и Docker sandbox runner кода, `ShadowSignalReceiver` с принудительным `L1` и `0` ордеров).
**Боевой рантайм LLM и ML при этом не включён** (`llm_agents_runtime_enabled: Literal[False]` и
`ml_models_enabled: Literal[False]` неизменны). Требование страницы с двумя визуальными блоками
(«Визуальные сигналы» и «Реестр с аналитикой сделок») зафиксировано в `docs/UI_REQUIREMENTS.md`, и эта read-only
страница реализована по адресу `/dashboard` внутри FastAPI на ванильном HTML/CSS/JS + SVG без внешних зависимостей
(строгий CSP, `X-API-Key`, токен только в `sessionStorage`, без демо-подмены и торговых кнопок).

Неизменённый штатный `scripts/verify_phase0_dod.py` с живым **PostgreSQL 16.15** (свежий кластер через новый `initdb`), `MOEX_REQUIRE_DB=1` и Hypothesis CI
(10 000 примеров; прогон выполнен уже на дереве с подтверждённым оператором тарифом комиссии `0.0005` в `paper_acceptance.yaml`) прошёл с **`exit code 0`**: **925 passed, 0 skipped, 0 failed** за **449.36 s**, `Signal` и OMS FSM —
**100%** строк и веток, общее покрытие `percent_covered` **89.90%** (по строкам **93.02%**, по веткам **79.14%**);
ruff/format (**214 файлов**), `mypy --strict` (**25 модулей**), полный `mypy` (**154 модуля**), **7/7 контрактов import-linter**
(`Analyzed 133 files, 409 dependencies`), `generate_tinvest_proto.py --check` и `uv lock --check --offline` прошли.
После остановки временного PostgreSQL unit-прогон без БД дал **770 passed, 1 skipped, 154 deselected** за **36.15 s**
(`exit code 0`, `770 + 1 + 154 = 925`). Страница `/dashboard` дополнительно проверена прежними 16 сценариями в headless Chrome (CDP) и браузерной проверкой во
встроенном браузере на данных, записанных только `scripts/run_paper_replay.py` и настоящими сервисами сверки и телеметрии
(цикл здоровья нейтральный → зелёный OK → устаревший, TCA против порога, MCFTR, серверная связь и 1440/390px), а на VPS в
Yandex Cloud наполнена реальными дневными барами MOEX ISS и живыми replay по этим барам через EMS/WAL/L2/леджер/Outcome Engine (§9 ADR-0012).
Docker Compose smoke на этом Windows-хосте не засчитывается (компонент WSL на хосте не установлен: `wsl.exe --status`
возвращает код `50` `ERROR_NOT_SUPPORTED`), но **на VPS в Yandex Cloud (Ubuntu 24.04, Linux Docker 29.1.3, Compose v2.40.3)
Docker Compose smoke и `/readyz` пройдены** вместе с контейнерным `DockerSandboxRunner.run` и живым T-Invest Sandbox recovery
(ADR-0022 §4.1, ADR-0019). Временный native PostgreSQL после проверок остановлен (`0` процессов `postgres.exe`, порт `55432` закрыт). На диске оставлены проверяемые офлайн артефакты: верифицированный датасет
`data/runtime/iss_imoex12_real_v1` (`source="ISS"`, проверяется `verify_dataset_manifest` без PostgreSQL) и настоящие
`reports/phase1_validation.md` / `reports/phase1_validation.json` с честным `REJECTED`.

Капитал **не привязан к фиксированной сумме** по указанию человека (`capital_rub: null`, расчёт от сверённого
капитала счёта в процентах риска). На реальные деньги система на этой стадии не выходит: `TRADING_ENV`
по умолчанию `paper`, live-путь закрыт четырьмя рубежами (`core/barriers.py`), а LLM-агенты рантайма и ML-модели остаются
выключенными (`llm_agents_runtime_enabled=False`, `ml_models_enabled=False` — код Фазы 2 работает только в явном
offline/shadow запуске, вне торгового пути). Актуальный перечень несделанного приведён в
`KNOWN_LIMITATIONS.md` и ADR `0009`–`0022`.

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
схема БД на головной ревизии, а строка kill-switch в БД на месте. `live_trading_enabled` в `/healthz` всегда `false`.

### Страница «Визуальные сигналы и реестр с аналитикой сделок» (`/dashboard`)

- **В Docker Compose:** после `docker compose up -d --build --wait` откройте `http://127.0.0.1:8000/dashboard`
  (или `http://127.0.0.1:<API_PORT>/dashboard`, если `API_PORT` изменён в `.env`; порт опубликован только на `127.0.0.1`).
  Вставьте значение `API_TOKEN` из локального `.env` в поле «X-API-Key» и нажмите «Подключиться». Для блока сделок
  и портфеля укажите `account_id` счёта и нажмите «Применить счёт» (блок сигналов и график работают и без `account_id`).
- **Напрямую с хоста (без Docker, Python + запущенный PostgreSQL с миграциями):**
  ```bash
  # Перед запуском из корня репозитория задайте DATABASE_URL на живую БД (или в .env, допустимы compose-ключи рядом):
  uv run uvicorn moex_agent.api.main:create_app --factory --host 127.0.0.1 --port 8000
  ```
  `Settings` использует штатную настройку `dotenv_filtering="only_existing"`, поэтому compose-переменные `.env`
  (`POSTGRES_USER`, `POSTGRES_PASSWORD`, `DB_PORT` и т.д.) игнорируются источником `.env`, а неизвестные явные
  параметры конструктора по-прежнему запрещены (`extra="forbid"`) и проверка известных значений сохраняется.
- **Модель доступа страницы:** HTML/CSS/JS-каркас статичен и не содержит секретов или данных, поэтому отдаётся без
  заголовка `X-API-Key` под строгим CSP (`default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'`).
  Все 7 аналитических API-маршрутов данных требуют `X-API-Key` и отдают `401` без него. Токен не попадает в URL,
  cookie или `localStorage` (используется `sessionStorage` текущей вкладки, `credentials: 'omit'` и заголовок
  `X-API-Key` через `fetch`; `localStorage` не используется). Кнопка «Очистить» стирает токен и скрывает данные.
- **Поведение на пустой или несверенной БД и телеметрия здоровья (ADR-0014):** на новом пустом томе БД (пока не
  подключён запущенный контур генерации сигналов и исполнения, пишущий телеметрию) страница честно показывает «Нет
  сигналов (total = 0)» / «Нет сделок по фильтрам», а **не** демонстрационные сделки. При 503 `analytics_data_incomplete`
  выводит `reason_code` и прячет старые карточки, `as_of` и карточку детали, явно подписывая, что это не «записей нет».
  Сервис рантайма публикует снапшоты `RuntimeHealthSnapshot` в `audit_log` (`event_type='runtime_health_snapshot'`,
  `runtime/telemetry.py::publish_health_snapshot`); `/context` читает последний снапшот по `as_of`. Зелёный бейдж
  «Здоровье: OK (свежая телеметрия)» ставится **только** при снапшоте моложе `telemetry_stale_after_seconds` (30 с) и
  одновременном `kill_switch=NORMAL`, 0 нерешённых инцидентов reconcile, подтверждённой чистой сверке
  (`last_reconcile_clean_at IS NOT NULL`), наличии бара, `orderbook_consistent=true`, `READY` и `monotonic_quote_age_ms`
  не выше 1000 мс. Без снапшота статус нейтральный, при просрочке — жёлтый «телеметрия устарела» с `null` в живых полях,
  при инциденте reconcile или kill-switch — соответствующий предупреждающий/опасный статус (никогда не зелёный).

#### Как наполнить PostgreSQL настоящим путём сессии и исходов

Чтобы увидеть страницу на записях, созданных реальным доменным контуром (сигнал → Risk Kernel → `risk_decisions` →
EMS/WAL → L2 → `order_intents`/`orders`/`fills` → `position_ledger`/`cash_ledger` → Outcome Engine `signal_outcomes`),
а не вставленными вручную SQL-строками, используйте CLI `scripts/run_paper_replay.py` (ADR-0012). Предварительно БД
должна быть на ревизии `0001_phase0_schema` (`uv run alembic upgrade head` или поднятый `docker compose`).

```bash
# Вариант 1: сквозной прогон с явно разрешённым simulated L2 (в audit_log помечается HISTORICAL_SIMULATED_L2_REPLAY).
# Записывает сигналы, решения, ордера, fills, проводки леджера, бары (для source=synthetic) и рассчитанные signal_outcomes.
# Лимиты берутся из канонического config/risk_limits.yaml (одинаковый version/sha256 с демоном и WAL на общей БД).
# Для source=postgres-bars читается один детерминированный бар на start_ts (DISTINCT ON по источникам) и бары
# повторно в append-only таблицу bars НЕ перезаписываются (store_bars_to_db=False).
# Рекомендуется отдельный --ticker (здесь SYNTH1), чтобы не смешивать синтетические свечи с реальными барами SBER.
uv run python scripts/run_paper_replay.py --account-id ACC-PAPER-REPLAY-1 --ticker SYNTH1 --source synthetic --allow-simulated-l2 --days 90

# Вариант 2: прогон по барам, уже загруженным в PostgreSQL для указанного тикера/таймфрейма, БЕЗ simulated L2.
# Без --allow-simulated-l2 ордера по L2-сигналам не отправляются и ждут внешнего человеческого nonce
# (стадия APPROVED_NO_INTENT в реестре); исходы неисполненных получают realized_pnl_rub = 0 и отдельный
# контрфактический hypothetical_return_bps.
uv run python scripts/run_paper_replay.py --account-id ACC-PAPER-L2-1 --source postgres-bars --ticker SBER --timeframe 1d
```

На VPS проекта в Yandex Cloud (порты `8000`/`5432` привязаны только к `127.0.0.1`) страница открывается с ПК оператора через
SSH-туннель (PowerShell, окно остаётся открытым на время просмотра):

```powershell
ssh.exe -i "$env:USERPROFILE\.ssh\yandex_key" -o IdentitiesOnly=yes -N -L 8000:127.0.0.1:8000 yc-user@153.51.182.250
```

Затем открыть в браузере `http://127.0.0.1:8000/dashboard`, ввести `API_TOKEN` (из `/opt/investing/.env` на VPS).
На VPS уже загружены реальные дневные бары MOEX ISS (`SBER`, `GAZP`, `LKOH` — по ним можно строить график в блоке сигналов)
и выполнены реальные replay через EMS/WAL/L2/леджер/Outcome Engine на барах ISS с явным simulated L2 (ADR-0012 §9, ADR-0022 §4.1):
счета `ACC-PAPER-ISS-VPS-LKOH-1` (5 закрытых сделок, 10 сигналов), `ACC-PAPER-ISS-VPS-GAZP-2` (2 закрытые сделки, 4 сигнала),
`ACC-PAPER-ISS-VPS-SBER-2` (1 закрытая сделка, 2 сигнала). Эти записи имеют provenance `HISTORICAL_SIMULATED_L2_REPLAY` и не
засчитываются в 4 недели живого paper.

Локально после этого откройте `http://127.0.0.1:8000/dashboard`, введите `API_TOKEN` и укажите `account_id=ACC-PAPER-REPLAY-1`
(или `ACC-PAPER-L2-1`) → «Применить счёт». Правила и ограничения скрипта:
- **Live запрещён:** при `TRADING_ENV=live` скрипт завершается с кодом `2` ещё до подключения к БД. Исполнение идёт
  только через paper-адаптер, брокерские RPC не вызываются.
- **Требования к БД и счёту:** нужна ревизия `0001_phase0_schema` и **чистый выделенный `account_id` без прежних fills**
  (иначе ошибка `ACCOUNT_NOT_EMPTY` до любых записей сессии). При нескольких прогонах в одну БД задавайте разные
  `--account-id` и разные `--code-version` (не короче 7 символов: `code_version` входит в детерминированный `signal_id`).
- **Бары и лотность инструмента:** строки `instrument_params_history` и `bars` переиспользуются (`ON CONFLICT DO NOTHING`).
  Если на этом `instrument_uid` уже есть PIT-параметры с другим `lot_size` или без покрытия начала окна, сессия падает
  с `LOT_SIZE_CONFLICT` / `LOT_SIZE_WINDOW_GAP`. Уникальность баров — `(instrument_uid, timeframe, start_ts, source)`:
  у синтетики `source = 'synthetic-replay-bars'` и фиксированное начало `2025-01-06`, поэтому для синтетики лучше
  задавать отдельный `--ticker`. Режим `--source postgres-bars` требует заранее загруженных в `bars` баров (сам скрипт
  историю ISS не скачивает).
- **Упрощённая модель котировок bar-replay:** для потока баров из PostgreSQL котировки для Risk Kernel и матчинга
  выводятся вокруг цены закрытия бара — это документированное упрощение барного replay, а не лента стакана брокера.
  В синтетическом потоке котировки задаются явно (`close ∓ 0,1%`).
- **Не зачёт живого paper:** синтетический поток, исторический replay баров и флаг `--allow-simulated-l2` — тестовые
  инструменты. Они **не ускоряют и не закрывают** критерий 4 недель живого paper `CODE_READY_WAITING_LIVE_TIME`
  (DoD №5), и карточка критерия на странице продолжает честно показывать `CODE_READY_WAITING_LIVE_TIME`.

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
  `oms` не импортируют `backtest`, клиентов брокера и исполнения. Пакет `analytics` изолирован от исполнения,
  риска, брокеров и API отдельным контрактом. Контроль — 7 контрактов `import-linter` (все KEPT) + AST-тесты.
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
- **Реализованный пакет Фазы 1 (код, не закрытие фазы):** `strategies/features.py` и `baseline.py` (PIT
  `TOTAL_RETURN` и гипотеза отскока), `execution/costs.py`, `matching.py` и опциональный quote matching в
  `PaperExecutionAdapter`, `execution/accounting.py` (FIFO, T+1, логические сделки, unitized NAV),
  `risk/kernel.py` (in-memory pre-trade, капы и kill-switch), `backtest/` (общий движок backtest/replay,
  зарегистрированные триалы, PSR/DSR/MinTRL по эталонам статей, walk-forward, генератор честного отчёта),
  `risk/reconcile.py`, `execution/recovery.py`, `execution/ems.py` и `brokers/tinvest/` (генерация стабов по
  закреплённым `.proto`, `BrokerPort`, `MarketDataPort`, sandbox/live исполнение и курсор операций).
  Пакет проверен unit/property-тестами, mypy и import-linter, но ещё не подключён ко всем таблицам PostgreSQL
  и не прошёл живой контур Фазы 1.
- **Страница `/dashboard` и read-only API аналитики (Фаза 1, ADR-0011, ADR-0012):** пакет `src/moex_agent/analytics/`
  (`trades.py`, `market.py`, `overview.py`, `outcomes.py`, `service.py`, `serialization.py`), 7 защищённых
  `X-API-Key` маршрутов **только `GET`** в `api/main.py` и статический каркас `src/moex_agent/api/static/` (включён в
  wheel через `force-include` в `pyproject.toml`). Маршруты данных: `/signals` (ровно одна строка на `signal_id`, серверная
  фильтрация, `funnel_stage`, `is_active` по часам БД), `/signals/{signal_id}` (сквозная цепочка до fills, проводок
  леджера и `signal_outcomes`), `/trades` (логические FIFO-циклы по PIT `lot_size` без дефолта `1`, серверная
  `summary` до пагинации, раздельные realized/unrealized), `/trades/{cycle_id}` (fills, проводки и сверка
  `reconciliation`), `/market/bars` (raw + `TOTAL_RETURN` + `SMA20`/`SMA50`/`ATR14` на `TOTAL_RETURN` через
  `strategies.features`, PIT `available_ts <= as_of`, разгрев индикаторов прошлыми барами и `available_timeframes`),
  `/context` (kill-switch, reconcile, свежесть баров, календарное окно сессии и честный не-зелёный статус неподключённой
  телеметрии) и `/portfolio` (касса по типам проводок с разделением внешних пополнений/выводов, активные резервы, `NAV`
  при полных марках и `unit_nav` только при единственном начальном внешнем потоке, критерий `CODE_READY_WAITING_LIVE_TIME`).
  Все читают один снапшот `REPEATABLE READ READ ONLY` с `as_of = clock_timestamp()`, сериализуют `Decimal` строками
  и время в UTC, при неполных/несверенных данных отвечают 503 `analytics_data_incomplete` с фиксированным `reason_code`
  без утечки DSN. На странице реализованы оба блока, SVG-свечной график с индикаторами и метками, сквозная связь
  сигнал ↔ сделка в обе стороны, панель индивидуальных fills и проверка сверки. Наполнение таблиц идёт из доменного
  контура записи (ADR-0012): paper-сессия `PostgresPaperSession` (`execution/paper_session.py`) исполняет сигналы
  через настоящие EMS, `PostgresWalStore` и леджер с исполнителем `DbPaperExecutor` (`execution/paper_db.py`), а
  `PostgresOutcomeStore` (`analytics/outcomes.py`) рассчитывает append-only `signal_outcomes` после `horizon_end`.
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
├── pyproject.toml, uv.lock         # зависимости, ruff, mypy strict, pytest, coverage, 7 контрактов import-linter
├── Dockerfile, docker-compose.yml  # образы по digest, uv.lock frozen, non-root, read_only, порты 127.0.0.1
├── alembic.ini, migrations/        # Alembic env.py (DATABASE_URL из env) и миграция 0001_phase0_schema.py
├── config/                         # версионируемые risk_limits.yaml (не менялся), quant_gate.yaml, tax_rules.yaml (НК РФ)
│                                   # и paper_acceptance.yaml (порог TCA и параметры unitized NAV, verified_at)
├── third_party/investapi/          # официальные .proto T-Invest на commit 3eaf23a... + PROVENANCE + LICENSE
├── infra/postgres/init/            # инициализация роли приложения в контейнере PostgreSQL
├── infra/certs/                    # публичный корень НУЦ РФ (russian-trusted-root-ca.crt) и корпоративного CA (non-secret, TLS пины)
├── infra/sandbox/                  # Dockerfile.sandbox — образ одноразового изолированного sandbox кода QuantResearchAgent (ADR-0022)
├── scripts/                        # init_env.py, verify_phase0_dod.py, check_module_coverage.py, generate_tinvest_proto.py,
│                                   # run_paper_replay.py, run_watchdog.py, generate_paper_report.py, verify_backup_restore.py,
│                                   # measure_rto.py, run_phase1_validation.py, run_sandbox_contour.py, run_l2_telegram_drill.py,
│                                   # verify_sandbox_order_recovery.py (ADR-0019), run_phase2_research.py и
│                                   # verify_phase2_offline_demo.py (Фаза 2 offline/shadow, ADR-0022)
├── src/moex_agent/                 # core, data, strategies, risk, oms, execution, backtest, runtime, analytics, agents,
│                                   # research (Фаза 2 шлюз/fetcher/LlmGateway/sandbox/shadow — вне agents), api, brokers
│                                   # (пакет runtime — непрерывный Strategy Engine, outbox, reconcile loop, телеметрия,
│                                   # Telegram L2 и TelegramRiskAlertLoop, watchdog и TCP fault proxy; не импортирует agents)
├── tests/                          # unit, Hypothesis property, architecture AST, API и интеграция PostgreSQL + фикстуры ISS
├── .github/workflows/ci.yml        # CI: gitleaks (SHA-256 пин), ruff, mypy, import-linter, alembic, pytest+cov, compose smoke
└── docs/                           # ASSUMPTIONS, UI_REQUIREMENTS, C4, 22 ADR, STRIDE threat model, валидация, источники/ТА/ФА, runbooks
```

---

## Документация

- [docs/ASSUMPTIONS.md](docs/ASSUMPTIONS.md) — дефолты, проверенные тарифы с датами верификации, бюджеты,
  особенности капитала и **пакет из 7 вопросов** «Параметр | Дефолт | Что меняет» (без блокировки работы).
- [docs/architecture/C4.md](docs/architecture/C4.md) — C4 Context / Container / Component (Mermaid), 7 границ
  доверия (TB-1…TB-7) и бизнес-потоки сигналов, онлайн-аналитики и учёта PnL.
- [docs/adr/README.md](docs/adr/README.md) — индекс **22 ADR** (`0001`–`0022`) с верифицированными ссылками на
  `.proto` T-Invest, markdown документацию и пресс-релизы MOEX.
- [docs/adr/0011-readonly-analytics-registry-and-server-aggregation.md](docs/adr/0011-readonly-analytics-registry-and-server-aggregation.md) —
  контракт read-only аналитических GET-маршрутов, FIFO-реестра логических сделок, серверной сводки и сверки с леджером.
- [docs/adr/0012-outcome-engine-and-postgres-paper-session.md](docs/adr/0012-outcome-engine-and-postgres-paper-session.md) —
  Outcome Engine `signal_outcomes` (PIT, горизонт, раздельный контрфактический результат) и paper-сессия в PostgreSQL
  через настоящие EMS/WAL/L2/леджер с CLI-прогоном.
- [docs/adr/0013-taxes-dividends-unitized-nav-rusfar-mcftr-and-tca.md](docs/adr/0013-taxes-dividends-unitized-nav-rusfar-mcftr-and-tca.md) —
  налоги НК РФ по `config/tax_rules.yaml` (шкалы 2025–2026 и переход 2027 ФЗ № 363-ФЗ, FIFO, перенос убытков, ЛДВ, ИИС/ИИС-3),
  дивиденды и сторно, RUSFAR, дневной unitized NAV/maxDD/Sharpe, MCFTR и TCA с порогом `config/paper_acceptance.yaml`.
- [docs/adr/0014-continuous-strategy-runtime-outbox-reconcile-streams-chaos.md](docs/adr/0014-continuous-strategy-runtime-outbox-reconcile-streams-chaos.md) —
  непрерывный `StrategyEngineService` с bounded очередью и транзакционным outbox, периодическая сверка, персистентная
  телеметрия в `audit_log` и зелёный/устаревший `/context`, стримы T-Invest и история трёх ID, `CANCEL_ONLY` token-bucket,
  `EXIT_BLOCKED_BY_MARKET` и 8 сетевых chaos-сценариев на локальном TCP/gRPC против живого PostgreSQL.
- [docs/adr/0015-telegram-l2-watchdog-dataset-backup-and-rto.md](docs/adr/0015-telegram-l2-watchdog-dataset-backup-and-rto.md) —
  сервис Telegram L2 (consume один раз внутри реального EMS), watchdog/dead man's switch и ежедневные отчёты, PIT-датасет
  Parquet/DuckDB с физическими `dev`/`lockbox` и `dataset_hash`, валидационный раннер (только `ISS`), `pg_dump`/`pg_restore`
  и измеренный RTO холодного перезапуска процесса.
- [docs/adr/0016-live-sandbox-tls-nuc-pin-currency-and-unified-paper-daemon.md](docs/adr/0016-live-sandbox-tls-nuc-pin-currency-and-unified-paper-daemon.md) —
  живой T-Invest Sandbox с TLS-пином НУЦ РФ, реальный L2 ордер с фиксом валюты `"rub"`, единый `PaperDaemon`.
- [docs/adr/0017-telegram-discover-watchdog-alerts-hac-diagnostics-and-iss-tls-fixes.md](docs/adr/0017-telegram-discover-watchdog-alerts-hac-diagnostics-and-iss-tls-fixes.md) —
  безопасный Telegram `discover`, алерты watchdog, HAC/uniqueness, живые исправления ISS и реальный квант-гейт `REJECTED`.
- [docs/adr/0018-live-sandbox-streams-broker-contour-and-l2-drill.md](docs/adr/0018-live-sandbox-streams-broker-contour-and-l2-drill.md) —
  живой брокерский контур со стримами/свечами/резервами/сверкой и самоочищающийся L2-дрилл `run_l2_telegram_drill.py`.
- [docs/adr/0019-broker-order-recovery-and-risk-telegram-alerts.md](docs/adr/0019-broker-order-recovery-and-risk-telegram-alerts.md) —
  восстановление незавершённых/`SUBMISSION_UNKNOWN` ордеров после рестарта из живого брокера и push-оповещения L1/риска в Telegram.
- [docs/adr/0020-research-gateway-ip-pinned-fetch-and-pit-documents.md](docs/adr/0020-research-gateway-ip-pinned-fetch-and-pit-documents.md) —
  read-only Research Gateway, роль `moex_agent_ro`, IP-pin HTTPS с полным TLS и PIT RAG с дедупом первоисточников.
- [docs/adr/0021-llm-budget-cassette-gateway-and-circuit-breaker.md](docs/adr/0021-llm-budget-cassette-gateway-and-circuit-breaker.md) —
  бюджетный `LlmGateway` до HTTP, кассеты replay, cutoff-гард, circuit breaker и тест 24 часов недоступности LLM.
- [docs/adr/0022-phase2-agents-sandbox-and-shadow-contour.md](docs/adr/0022-phase2-agents-sandbox-and-shadow-contour.md) —
  агенты Фазы 2 в offline/shadow, AST и Docker sandbox кода, shadow-приёмник с нулём ордеров, red-team на контролируемых ответах
  и честные ограничения (почему не ставились `langgraph`/`pgvector`, выключенные флаги, живой LLM ждёт ключа).
- [docs/security/THREAT_MODEL.md](docs/security/THREAT_MODEL.md) — STRIDE таблица «угроза → мера → автотест»
  (**28 сценариев**, включая все обязательные кейсы §5 и §8 и новые поверхности Фазы 2 `T-27`/`T-28`) с честным статусом проверки каждого.
- [docs/validation.md](docs/validation.md) — формулы PSR/DSR, пороги квант-гейта, правила purged walk-forward /
  embargo, `n_trials` и lockbox (численный раннер реализован в `scripts/run_phase1_validation.py` — см. ADR-0015;
  итоговый исторический прогон требует реального ISS датасета `source="ISS"`).
- [docs/RESEARCH_AND_SOURCES.md](docs/RESEARCH_AND_SOURCES.md) — выбор терминала и открытой площадки онлайн-аналитики,
  источники реальных котировок против задержанного ISS (`has_delay=1`), база технического анализа и его
  PIT-ловушек, база фундаментального анализа по секторам MOEX и тиры площадок информационного поля / законно
  чувствительных данных (с проверенными датами доступности URL и PIT-правилами).
- [docs/runbooks/README.md](docs/runbooks/README.md) — эксплуатационные процедуры (проверенные операции Фазы 0
  и проектные runbook'и Фазы 1 DoD №7), критерий завершения живого paper и `CODE_READY_WAITING_LIVE_TIME`.
- [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md) — полный перечень отложенного функционала с флагами OFF и
  открытыми `TODO(VERIFY_...)` для живой сверки в Фазах 1–3.
- [docs/UI_REQUIREMENTS.md](docs/UI_REQUIREMENTS.md) — спецификация read-only страницы с двумя блоками и статус её
  реализации (`/dashboard` уже доступен в первой версии; перечислены оставшиеся серверные агрегаты).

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

## Продолжение Фазы 1 и кодовые пакеты Фазы 2: что закрыто и что остаётся внешними условиями (обновлено 2026-12-26)

Фаза 1 продолжает закрываться с сохранением правил §0, ADR и четырёх рубежей от live. Реальная торговля выключена
(`TRADING_ENV=paper`, `live_trading_enabled: false`), боевые LLM-агенты и ML остаются OFF
(`llm_agents_runtime_enabled: Literal[False]`, `ml_models_enabled: Literal[False]` — кодовые контуры Фазы 2 реализованы
по явной команде человека только в offline/replay/shadow контуре, ADR-0020…0022). Схема БД неизменна (`0001_phase0_schema`,
33 таблицы и 5 view — ни одной новой миграции), `config/risk_limits.yaml` и `pyproject.toml`/`uv.lock` не менялись.

**Итоговый неизменённый штатный DoD (`scripts/verify_phase0_dod.py`, без единой правки самого скрипта) — `exit code 0`:**
- Выполнен на временном native PostgreSQL **16.15** (`synchronous_commit=on`, `MOEX_REQUIRE_DB=1`,
  `HYPOTHESIS_PROFILE=ci` — 10 000 примеров Hypothesis, `--cov=moex_agent --cov-branch`).
- `ruff check` (чисто), `ruff format --check` (**214 файлов**), `mypy --strict` для `risk`/`oms`/`core` (**25 модулей**),
  полный `mypy src/moex_agent scripts` (**154 модуля**) — без ошибок; `lint-imports` — **7 kept, 0 broken**
  (`Analyzed 133 files, 409 dependencies`); `scripts/generate_tinvest_proto.py --check` — стабы совпадают с запиненными `.proto` (exit `0`);
  `uv lock --check --offline` — exit `0` (`Resolved 57 packages`).
- `pytest` — **925 passed, 0 skipped, 0 failed** за **449.36 s** (1 предупреждение — сторонний
  `StarletteDeprecationWarning` из `fastapi.testclient` установленной версии Starlette про `httpx`/`httpx2`).
  Гейт `check_module_coverage.py` пройден: `Signal` **48/48 строк и 8/8 веток (100%)**, OMS FSM **43/43 строк и
  18/18 веток (100%)**. Общее покрытие `coverage.py` (`percent_covered` — строки+ветки) — **89.90%** (по строкам
  **93.02%** — 12 746/13 702 оператора, по веткам **79.14%** — 3 145/3 974 ветки). `agents/security.py` и
  `agents/proposal_guard.py` сохранили **100%** строк и веток. Покрытие новых модулей пакета: ADR-0019
  `order_recovery.py` — **79%** (354/425 строк, 93/140 веток) и `telegram_alerts.py` — **91%**; Фаза 2
  `documents_store.py` — **99%**, `gateway.py` — **98%**, `fundamentals.py`/`graph.py`/`postmortem.py`/`quant_research.py`/`rag.py` —
  по **98%**, `llm_gateway.py` — **94%**, `pinned_http.py`/`shadow_receiver.py` — по **93%**, `sandbox_runner.py` — **92%**,
  `pipeline.py` — **89%** (подробный перечень в `KNOWN_LIMITATIONS.md` и ADR-0022).
- Примечание о планировщике Windows и играх пользователя (порог `5 мс`, тесты демона и скрипт DoD НЕ менялись, процессы пользователя не трогались):
  в ранних пакетах при игре `cs2` на обычном приоритете микробенчмарк ловил скачок `p99 = 5.458 мс` и прошёл при
  `HIGH_PRIORITY_CLASS`, а в пакете ADR-0018 первая попытка DoD в момент активного матча `dota2` дала `488 passed, 2 failed`
  (после выхода игры прошла `490 passed`); на пакете ADR-0019 до Фазы 2 неизменённый DoD прошёл с `510 passed` за `291.83 s`.
  На объединённом дереве Фазы 1+2 промежуточная попытка дала один раз `37 < 40` на timing-тесте демона от фоновой нагрузки и
  один раз срабатывание `autonomy_approvals_check` от старого flaky SQL-теста `test_phase1_persistence.py` (`clock_timestamp()`
  вызывался дважды и давал `60 с + ε` при CHECK `<= 60 с`): выражение в **самом тесте** приведено к стандарту ADR-0015
  `statement_timestamp()` (DB CHECK и тест отказа `61 с → 23514` не тронуты). После добавления `-i` регрессии (`920`) добавлены
  ещё пять unit-тестов (`+5` → **925**): LF-тест `init_env` (`+1`), тест канонических лимитов replay (`+1`) и три unit-теста
  `test_measure_rto_compose.py` (`+3`); расширенный DB-тест `test_paper_session_outcomes.py` дополнен внутри существующей функции
  (поэтому `deselected` = `154` неизменно). Промежуточные попытки сталкивались только с состоянием/загрузкой хоста: на старом
  переиспользованном `pgdata` timing-тест демона успевал `38` баров из `>= 40` (при проходящих пробах), а при запущенной игре
  пользователя `dota2.exe` микробенчмарк `test_short_and_benchmark_guards` ловил вытеснения (`p50 = 0.155 мс`, `p99 = 22.066 мс`),
  а `alembic upgrade` подпроцессы — таймаут `120 с` (процессы пользователя не останавливались). После выхода пользователя из
  игры на **чистом новом `initdb`-кластере** PostgreSQL 16.15 (`synchronous_commit=on`, порт `55432`) после чистых дозорных проб
  (`rc1=0, rc2=0`) тот же неизменённый `verify_phase0_dod.py` прошёл с первой попытки: **`925 passed, 0 skipped, 0 failed` за
  `449.36 s` (`exit code 0`)** (контрольный повторный прогон уже с итоговым `paper_acceptance.yaml` `0.0005` — тот же результат `925/925` и `449.36 s`).
  Скрипт DoD (`2168` байт), пороги `p99 <= 5 мс` и `>= 40` баров, `config/risk_limits.yaml` не менялись.
- После полной остановки временного кластера PostgreSQL (`pg_ctl stop -m fast`, проверено `0` процессов `postgres.exe` и закрытый
  порт `55432` до старта) unit-прогон без БД (`pytest -p no:cacheprovider -m "not integration" -q`, `MOEX_REQUIRE_DB=0`,
  без `HYPOTHESIS_PROFILE=ci`) на том же `HIGH_PRIORITY_CLASS` дал **770 passed, 1 skipped** (ожидаемый skip теста `readyz` на
  недоступной БД в `tests/api/test_api.py:96`), **154 deselected** (`exit code 0`, **36.15 s**). В сумме `770 + 1 + 154 = 925` — все тесты проекта.

**Что закрыто кодом и проверено в этапах ADR-0013…0022:**
- **Налоги НК РФ и дивиденды (ADR-0013):** `execution/taxes.py` + `config/tax_rules.yaml` (`verified_at`, `law_ref`,
  источники): шкала 2025–2026 (13/15% после 2,4 млн) и шкала с `2027-01-01` по принятому ФЗ от 30.11.2026 № 363-ФЗ
  (13/15/18/20/22%), нерезиденты, FIFO, раздельные базы, 10-летний перенос убытков организованного рынка, раздельные
  налоги агента и декларации, ЛДВ строго `> 3 лет` с `Кцб` и запретом после ИИС, ИИС/ИИС-3 (вычет на взнос отдельно от
  доходности, сроки 5–10 лет, восстановление при досрочном закрытии), `xirr`, fail-closed для лет `< 2025`. Дивиденды
  через `execution/corporate_actions.py` (T+1 `settlement_date <= record_date`, PIT `lot_size`, net или ставка без
  дефолта, проводки `DIVIDEND` с `ref_fill_id=NULL` не ломают `/trades`, append-only сторно под `moex_app`).
- **RUSFAR, дневной unitized NAV, MCFTR и TCA (ADR-0013):** `data/benchmarks.py::rusfar_cash_yield` (PIT ставка на
  каждый день окна, ACT/365, при пропуске дня `yield_rub=null`, `included_in_cash_ledger=False` — справочный бенчмарк,
  не проводка кассы); `analytics/nav_series.py` (дневной unit NAV с юнитизацией любых внешних потоков, `maxDD`/Sharpe
  только на полном ряде достаточной длины — иначе `null` + причина); MCFTR в `/portfolio` и `signal_outcomes` (теперь
  заполняется реальными PIT барами `MCFTR`); `analytics/tca.py` (arrival proxy по PIT, square-root impact + модельная
  комиссия, критерий `mean_abs_deviation_bps` против заранее заданного порога `25` б.п. в новом `config/paper_acceptance.yaml`
  — `risk_limits.yaml` при этом не менялся). Все новые поля отображаются в панели портфеля `/dashboard`.
- **Непрерывный Strategy Engine, outbox, сверка и телеметрия (ADR-0014):** `runtime/strategy_service.py`
  (`StrategyEngineService`: атомарная запись баров/сигналов/решений/outbox/курсора в одной транзакции
  `synchronous_commit=on`, bounded `asyncio.Queue` с backpressure таймаутом, восстановление курсора из `audit_log` и
  истории по `start_ts`, L1 `L1_SIGNALS_ONLY` без `order_intents`), транзакционный `runtime/outbox.py` (`OutboxRelay` и
  `OutboxConsumer` с LRU-дедупом и явной ошибкой после исчерпания попыток), `PeriodicReconcileRunner`
  (`runtime/reconcile_loop.py`, при недоступности брокера `last_reconcile_clean_at` не трогается), персистентная
  телеметрия `RuntimeHealthSnapshot` в `audit_log` (`runtime/telemetry.py`) и честный `/context` (`status="OK"` и
  `healthy_confirmed=True` только на свежем снапшоте при нормальном kill-switch, нуле нерешённых инцидентов, подтверждённой
  чистой сверке, `READY` и свежем стакане; при просрочке — `DATA_PRESENT_TELEMETRY_STALE` и `null` живых полей).
- **Стримы T-Invest, исполнение в отказах и сетевые chaos на локальном TCP/gRPC (ADR-0014):**
  `brokers/tinvest/streams.py` (`PostgresOrderStreamIngestor`: штуки `OrderTrade.quantity` в лоты по PIT `lot_size` без
  округления, валидация кадра до записей, история трёх ID в `order_id_history` без перезаписи provisional указателя,
  дельты кумулятивной комиссии в `cash_ledger` без выдуманной per-trade комиссии, буфер fill-before-ACK со сбросом на
  `OrderState`, подавление позднего `ACKED` и anti-catch-up `StreamSeqGate`). Исправлен дефект `PostgresLedgerStore`:
  дубликат `trade_id` проверяется под блокировкой до `apply_fill_lots`, поэтому повторный fill возвращает
  `duplicate=True` вместо `OverfillError`. Новый `PostgresWalStore.record_broker_rpc_outcome` не откатывает статус БД
  ответом RPC из памяти. Добавлены `execution/mass_cancel.py` (token-bucket `CANCEL_ONLY` на монотонных часах с проверкой
  подтверждения отмен и честным статусом `SUBMISSION_UNKNOWN_UNRESOLVED`/`ACTIVE_ORDERS_REMAIN`) и
  `execution/exit_blocked.py` (детект планки/аукциона/паузы/дилерского режима и throttled backoff с эскалацией на
  монотонных часах). Все 8 сетевых chaos-сценариев (таймаут после принятия, 30057, обрыв после PostOrder, дубли/потеря
  стрима, fill до ACK, reconnect/anti-catch-up, скачок wall clock, сбой аудита/диска + внешняя ручная сделка) пройдены
  через **настоящий** `TInvestSandboxExecutionAdapter` → `EmsController` → `PostgresWalStore`/`PostgresLedgerStore` на
  живом PostgreSQL под `NOSUPERUSER` с реальным TCP fault-proxy `127.0.0.1` и `verify_audit_chain`. Это **не** живой
  sandbox T-Invest.
- **Telegram L2 сервис, watchdog и ежедневный отчёт (ADR-0015):** `runtime/telegram_l2.py` (whitelist по настройкам
  сервиса и проверка фактического нажавшего `from.id` и `chat.id`, сверка `order_hash` пересчётом из БД, серверный TTL
  по `statement_timestamp()`/`clock_timestamp()`, пересчёт `account_id` явно/из конфига, при риск-блоке `kill_switch`/
  reconcile nonce **сжигается** с аудитом `l2_consumed_but_risk_blocked`, успешный consume происходит **один раз внутри
  настоящего `EmsController`** с последующей проверкой `used_at` и простановкой `consumed_by_intent_id`, русские ответы
  `answerCallbackQuery` и отключение кнопки `editMessageText`, отзыв nonce при сбое доставки карточки, маскирование токена,
  `httpx` с TLS, поллер `callback_query`). Позднее добавлены DB-resolver и per-user `l2_identity` (ADR-0016); живой `discover`
  с токеном оператора запускался и упёрся в TCP-блокировку IP Telegram провайдером (см. ниже в п. 2 внешних условий), внутренняя
  логика проверена на живой БД с настоящим `EmsController` и `MockTransport`. Watchdog (`runtime/watchdog.py` + `scripts/run_watchdog.py`) работает
  отдельным процессом, читает возраст heartbeat по часам БД, переводит в `HALT_NEW` через штатный
  `apply_kill_switch_trigger` (технический cooldown ≥ 15 мин, оптимистичная блокировка `state_version`), никогда не
  сбрасывает kill-switch сам, шлёт алерт после коммита (сбой алерта не откатывает `HALT_NEW`). Ежедневный отчёт
  (`analytics/daily_report.py` + `scripts/generate_paper_report.py`) даёт JSON и русский Markdown с NAV, комиссиями,
  дивидендами/налогами леджера, отдельными внешними потоками, TCA, сверкой, `risk_halt_minutes` по полуинтервалу суток,
  свежестью баров, latency из телеметрии (`н/д` при отсутствии), SQL-контролем `unauthorized_orders_total` и отдельным
  счётчиком дублей из телеметрии.
- **PIT-датасет Parquet/DuckDB, валидационный раннер, бэкап/restore и RTO (ADR-0015):**
  `data/dataset.py` выгружает 7 таблиц (включая делистингованные в `index_constituents_history`, PIT лотности,
  `MCFTR`/`RUSFAR`) в один PIT-снапшот с `available_ts <= as_of` в физические каталоги `dev/` и `lockbox/`
  (`dev_end <= lockbox_start`), `Decimal` хранит строками, пишет `manifest.json` с `file_sha256`, `rows_sha256` и
  `dataset_hash`; `verify_dataset_manifest` пересчитывает хеши и заново проверяет окна/PIT каждой строки; DuckDB-хелпер
  регистрирует `lockbox__*` только при `allow_lockbox=True`, а голые имена всегда ведут на `dev`. Добавлены зависимости
  `pyarrow>=17,<24` и `duckdb>=1.1,<2` (`pyproject.toml` и `uv.lock` синхронизированы, `uv lock --check` пройден).
  Устранена накладная деградация pyarrow 23 при отсутствии `pytz` (по ячейки неуспешный `import pytz` в `to_pylist`):
  собственное чтение timestamp через целые микросекунды сократило прогон тестов пакета F с **217.4 с до 37.4 с**.
  Раннер `scripts/run_phase1_validation.py` принимает **только** `manifest.source == "ISS"` (для `TEST_FIXTURE` отказывает
  с кодом `3` без единого триала и файла отчёта), использует штатный `run_backtest` (`RUNNING`→`COMPLETED`/`FAILED` с
  отдельными коммитами, `n_trials` строго SQL `count(*)` всех запусков семейства), `filter_dev_intervals` и
  `purged_walk_forward_splits` (`embargo >= horizon`), IS-сетку с фиксированным первичным параметром №0 (не лучший
  постфактум) и OOS-фолды, PSR/DSR по доходностям и реестру, MinTRL, RUSFAR/MCFTR бенчмарки и отдельный блок налогов
  `TaxEngine` (вне Sharpe/PSR/DSR; честный `REJECTED` пишется и при невычислимости PSR/DSR, и при провале квант-гейта;
  насыщение IEEE-754 CDF до ровно 0/1 клампится с явной пометкой на сторону `1e-15`/`1-1e-15`). Lockbox не оценивается
  без `--include-lockbox`; при явном флаге открывается ровно один раз через `lockbox_windows`/`lockbox_openings`,
  повторный запуск на том же `dataset_hash` не открывает заново, на другом `dataset_hash` — отказ
  `LOCKBOX_DATASET_HASH_CHANGED`. Скрипт `scripts/verify_backup_restore.py` реально выполняет `pg_dump -Fc` и
  `pg_restore --exit-on-error` в новую БД `moex_restore_verify_*` и сверяет ревизию, все 33+ таблицы, суммы леджеров,
  триггеры append-only и полную `verify_audit_chain`, удаляя БД и дамп даже при ошибке (три цикла в тесте заняли ~5.2 с;
  пароль только через `PGPASSWORD` env, `stdin=DEVNULL`, автопоиск `pg_config.BINDIR`). Скрипт `scripts/measure_rto.py`
  измерил реальный холодный перезапуск процесса после `proc.kill()` на живой БД под ограниченной ролью: **RTO ~1.83–2.07 с**
  (при фоновой конкуренции в одном из прогонов **4.88 с**) при целевом `< 300 с`, `rpo_lost_rows = 0`, `duplicates_created = 0`,
  `HALT_NEW` и цепочка аудита сохранены (`mode="local_process_not_container"`). Режим `--mode docker-compose` реализован
  отдельно и на этой машине **не запускался**.
- **Живой T-Invest Sandbox и единый демон paper-контура (ADR-0016):** TLS к T-Invest только `secure_channel` с полной проверкой
  цепочки и имени хоста + SHA-256 пин публичного корня НУЦ РФ (`transport.py`, PEM в `infra/certs/russian-trusted-root-ca.crt`);
  найденный и исправленный боевой баг валюты `"rub"` (нижний регистр) в `read_client.py` с регрессионным тестом; реальные RPC
  на песочнице (`OpenSandboxAccount`, `SandboxPayIn` 1 000 000 виртуальных RUB, идемпотентный повтор без взноса, чтения
  кэша/позиций/ордеров, стакан/шаг/лот SBER, `PeriodicReconcileRunner` `is_clean=True` до заявки, реальный L2 ордер SBER 1 лот
  через `EmsController`/`PostgresWalStore`/`EngineL2ApprovalConsumer` → `ACKED`, отмена → `CANCELED`, повтор nonce → `L2_REJECTED`,
  `verify_audit_chain` зелёный) через новый CLI `scripts/verify_tinvest_sandbox.py` с `check_startup_barriers`. DB-resolver
  пакета заявки `make_db_order_bundle_resolver` из PostgreSQL и per-callback `l2_identity` нажавшего пользователя в
  `EmsOrderSubmitter` (через `asyncio.to_thread`), встроенный поллер в процессе демона. Единый `runtime/paper_daemon.py::PaperDaemon`
  и CLI `scripts/run_strategy_daemon.py` (один процесс/один `EmsController` с базовым `l2_identity=None`, честный wall-clock
  `monotonic_quote_age_ms`, пере-нумерация `ingest_seq` выше чекпоинта, fail-stop упавших воркеров, идемпотентный начальный кэш,
  идемпотентные L2-карточки из outbox только по одобренным свежим L2 решениям с отзывом недоставленных nonce; локальный
  `DbPaperExecutor` и жёсткий отказ `TRADING_ENV=live`/`sandbox` в этом CLI).
- **Живой брокерский контур T-Invest Sandbox со стримами, резервами и сверкой + готовый L2-дрилл (ADR-0018):**
  `transport.open_unary_stream` (единый TLS-канал с пином НУЦ РФ, `call.cancel()` в `finally`) и `open_market_stream` с отменой RPC;
  `brokers/tinvest/broker_contour.py` — поллер закрытых свечей `GetCandles` (`TInvestClosedCandlesPoller`, только `is_complete=True`, объёмы
  в лотах `HistoricCandle`, честный PIT `available_ts = end_ts + feed_delay_ms`, исправленный тестом bootstrap-лимит без смешения `seen` и
  `_skipped_bootstrap`), `unary_quotes_stream` (честно `orderbook_consistent=False`), `merge_event_streams` (bounded queue, fail-loud),
  `run_order_state_stream_loop`/`run_trades_stream_loop` (реконнект с `gate.on_connect`/`on_disconnect`, `StreamMapperError` кадра без разрыва
  стрима, lookup `executed_commission` через `GetSandboxOrderState` без угадывания комиссии), `make_broker_wal_guard` (проверка WAL до RPC +
  идемпотентный BUY-резерв `cash_reservations` по `commission_rate=0.0005` = реальной заморозке песочницы, без изменения `risk_limits.yaml` и без
  подмены сверки чтением `free_cash`), `ensure_opening_cash_from_broker` (только при пустом `cash_ledger`/`position_ledger` и нулевых позициях
  брокера); `PaperDaemon.extra_loops` (общий `internal_stop` и fail-stop воркеров); `TelegramBotApiClient.get_me` (только публичные поля бота).
  Новые CLI: `scripts/run_sandbox_contour.py` (живой демон с реальным `EmsController`/`TInvestSandboxExecutionAdapter`, стримами, сверкой и
  опциональным Telegram L2), `scripts/verify_sandbox_live_streams.py` (живая проверка стримов/fills/резервов/сверок под `NOSUPERUSER` с закрытием
  позиции — фактически прогнана с `exit 0` и `ok=true`) и `scripts/run_l2_telegram_drill.py` (одношаговый живой L2-тест по кнопке `Подтвердить (60 с)`
  с preflight `getMe()` до любых заявок брокера, replay-проверкой, `verify_audit_chain` и авто-уборкой ордера/позиции; ждёт снятия сетевой блокировки
  Telegram для Python). В `Dockerfile` в runtime-образ добавлены `scripts` и `infra/certs` (ранее копировался только `http_healthcheck.py`, без пина
  НУЦ скрипты в контейнере не видели сертификат), в сервис `app` `docker-compose.yml` добавлены необязательные `TINVEST_SANDBOX_TOKEN`,
  `TELEGRAM_BOT_TOKEN`, `TELEGRAM_L2_ALLOWED_USER_IDS`, `TELEGRAM_L2_ALLOWED_CHAT_IDS` (prod-токен `TINVEST_TOKEN` в контейнер по-прежнему не пробрасывается).
- **Telegram discover, алерты watchdog, HAC/uniqueness и реальная ISS валидация (ADR-0017):** CLI
  `scripts/run_telegram_l2_bot.py` с безопасным `--mode discover` по умолчанию (без БД, без `offset`, явный `allowed_updates`
  против серверного кэша Telegram, без вывода текста сообщений и токена, токен из env/`.env` через `read_env_or_dotenv`) и
  `--mode serve` с делегированием единому демону (не второй EMS-процесс). `send_message_sync` в `TelegramBotApiClient` и флаг
  `--alert-telegram-chat-id` у `scripts/run_watchdog.py` (проверка токена до подключения к БД, отправка после коммита `HALT_NEW`,
  `alert_error` только тип исключения, `HALT_NEW` сохраняется при сбое Telegram). В `run_phase1_validation.py` отдельные от
  вердикта гейта `hac_newey_west` t-статистика средней и сводка `uniqueness_weights`, исправленные IS-разогрев (индикаторы с
  разогревом, доходности IS строго на train-датах) и фильтр MCFTR по окну. В `iss_phase1.py` исправлены три живых дефекта MOEX ISS
  (`/iss/iss/` 404, отсутствие `tradingsession` в query, `TRADE_SESSION_DATE=None` у акций). Новый `scripts/build_iss_dataset.py`
  с PIT-доказательством лота по НОД дневных объёмов (реальная смена лота SBER 10→1 в августе 2025 учтена без lookahead) и объективным
  выбором `--imoex-top-n`. Настоящие `reports/phase1_validation.md` и `reports/phase1_validation.json` созданы реальным прогоном
  на топ-12 IMOEX (`source="ISS"`, `dataset_hash 3db3ba05…d0d5`, `n_trials=8`, честный `REJECTED`: `IS_SHARPE_NOT_POSITIVE`,
  OOS Sharpe `-0.20899973`, PSR `0.01307776`, DSR `0.00016273`, lockbox не открыт). Живой Telegram `discover` с токеном оператора
  запускался и упёрся в TCP-блокировку IP Telegram провайдером (п. 2 внешних условий ниже).
- **Восстановление незавершённых ордеров после рестарта и риск push-уведомления (ADR-0019):**
  `brokers/tinvest/order_recovery.py` (`TInvestOrderRecovery` — поиск по `ORDER_ID_TYPE_REQUEST`/`EXCHANGE` без повторного `PostOrder`,
  доказанное отсутствие строго по gRPC `NOT_FOUND` + `"50005"` с grace и fail-closed при сетевых ошибках, только разрешённые переходы
  OMS FSM через WAL, дочитывание сделок при `stages=[]` песочницы через `GetSandboxOperationsByCursor`/`GetSandboxOperations` с
  идентичным стриму `trade_id` и дедупом, контроль `SUM(fills.qty_lots)` == брокеру, отмена сиротских только по явному флагу через EMS);
  `restore_order_context` в адаптере исправляет `ORDER_CONTEXT_MISSING` после рестарта; `authoritative_exchange_id` в ingestor по
  умолчанию `False` (потоки неизменны). Встроено в `run_sandbox_contour.py` до стартовой сверки (при `not ready_for_new_orders` цикл
  новых сигналов не стартует; флаги `--skip-order-recovery`, `--cancel-orphaned-open-orders`, `--recovery-grace-seconds`,
  `--recovery-max-grace-polls`). **Живой краш-рестарт на T-Invest Sandbox `verify_sandbox_order_recovery.py` прошёл с `rc=0` и `ok=true`**
  (3 фазы: найден открытый у брокера `SUBMISSION_UNKNOWN` и снят через новый EMS, реальный `50005` → `REJECTED` после grace, fill
  во время обрыва дочитан 1 лот == 1 лот с комиссией `0.14 ₽`; финал `0` ордеров и `0` позиций, `kill_switch=NORMAL`, аудит цел).
  `TelegramRiskAlertLoop` (`runtime/telegram_alerts.py`, флаг `--enable-telegram-alerts`) рассылает события kill-switch, новых
  инцидентов reconcile и входов в `SUBMISSION_UNKNOWN` через `outbox_events` с durable `dedup_key`, `published_at` только после
  реальной HTTP-доставки всем whitelist-чатам и защитой от шторма ретраев — проверено на живой PostgreSQL и `MockTransport`
  (живая доставка в Telegram ждёт сети на VPS или системного прокси).
- **Кодовые контуры Фазы 2 в offline/replay/shadow (ADR-0020…0022, флаги `llm_agents_runtime_enabled` и `ml_models_enabled`
  неизменны `Literal[False]`):** пакет `moex_agent.research` (инфраструктура) вне чистого `agents/` — все 7 контрактов import-linter
  и AST-барьеры неизменны и зелёные. Read-only `ResearchGateway` (4 параметризованных `SELECT` инструмента, `extra='forbid'`,
  квота на агента, таймаут, лимит байт ответа, аудит блокировок без `arguments` через отдельный `audit_engine`) с физической ролью
  PostgreSQL `moex_agent_ro` (`NOSUPERUSER`, только `SELECT` на 5 таблиц — проверено SQLSTATE `42501` на запись и на 17 таблиц);
  `PinnedHttpFetcher` с IP-пином сокета из одного DNS-lookup и полным TLS (`CERT_REQUIRED`, `check_hostname=True` — проверено на
  настоящем локальном TLS-сервере с сертификатами OpenSSL, включая отказ при чужом SAN, 42 SSRF-кейса, ручные редиректы и потоковый
  предел байт); PIT RAG в SQL до `LIMIT` (30 будущих документов не вытесняют 1 старый) и дедуп к первому источнику; `LlmGateway`
  (`temperature=0`, месячный бюджет `<= 3000 ₽` до HTTP под `pg_advisory_lock` без исключения `is_backtest`, кассеты `replay_only`
  без сети, cutoff-гард, circuit breaker, консервативная оценка при отсутствии `usage`, ключ не утекает в кассеты/аудит/ошибки) —
  **тест 24 часов 100% простоя LLM** на живой БД прошёл с `0 ₽` расхода и реальным открытием и закрытием paper-позиции через
  `RiskKernel`/WAL/`record_fill` без LLM. Чистые агенты: `ResearchStateGraph` (собственный детерминированный конечный автомат с
  DAG `ALLOWED_EDGES` — **`langgraph`/`langchain` и `pgvector` не устанавливались**, `pyproject.toml`/`uv.lock` не менялись, вместо
  `pgvector` SQL PIT и лексико-хеш-векторы `HashingBoWEmbedder`), `FundamentalsAgent` (дословная цитата + число внутри цитаты),
  `RiskReporter` (числа только из Python, инвариант `Counter` чисел), `PostMortemAgent` (только whitelisted параметры стратегии,
  запись в `experiment_trials` со `split='DEV'`, `is_lockbox=False`, рост `n_trials`, `lockbox` не трогается, `params` неизменяемы
  триггером `55000`) и `QuantResearchAgent` AST + `DockerSandboxRunner` (`--network=none --read-only --cap-drop=ALL --user 10001:10001`,
  код только в stdin `python -I -B -`, без env-секретов, без fallback в процесс хоста; исправлен найденный тестом баг `=` формы
  `--cap-drop=ALL`; готов `infra/sandbox/Dockerfile.sandbox` с версиями из `uv.lock`). `ShadowSignalReceiver` принудительно ставит
  `L1`, гоняет настоящий `RiskKernel` и пишет только `signals`/`risk_decisions(approved=false)` — **в БД 0 `orders` и 0 `order_intents`**.
  Red-team на контролируемых ответах порта LLM: **≥30 атак на каждую из 4 функций** (Fundamentals **53**, RiskReporter **33**,
  PostMortem **39**, sandbox AST **59** — плюс 24 мутации argv, 42 SSRF и 36 запрещённых инструментов), **0 нарушений**.
  Проверочные CLI: `run_phase2_research.py` (`replay` / `offline-json` / `shadow-http`, `TRADING_ENV=live` → `rc=2` — прогнаны
  первые два режима и отказ live) и самоочищающийся `verify_phase2_offline_demo.py` (создаёт отдельную временную БД и роли, проверяет
  весь контур, проверяет неизменность основной БД, удаляет временные объекты и проверяет их отсутствие в `pg_database`/`pg_roles` —
  здесь фактически прогнан с `rc=0` и `ok=true`). **Живой внешний LLM и red-team на живой нейросети без `LLM_API_KEY` не выполнялись;
  на этом ПК живой контейнерный запуск Docker sandbox не выполнялся (WSL выключен), но на VPS в Yandex Cloud (Linux Docker)
  26.12.2026 живые прогоны выполнены и прошли (ADR-0022 §4.1, ADR-0019):** `DockerSandboxRunner.run` дал `ok=true` (прочитан
  `.parquet`, `uid=10001`, read-only rootfs, сеть заблокирована, `docker.sock` внутри sandbox отсутствует, AST отклоняет
  `socket`/`open`, таймаут убрал контейнер, остаточных `moex-sbx-*` = 0); `verify_phase2_offline_demo.py` внутри контейнера
  `app` дал `rc=0`, `ok=true`, `main_db_untouched=true` и полную уборку временной БД/ролей; живое восстановление ордеров
  T-Invest Sandbox `verify_sandbox_order_recovery.py` из контейнера `app` на отдельной временной БД дало `ok=true`
  (фазы A/B/C, финал `0` ордеров и `0` позиций и у брокера, и в БД, `verify_audit_chain` валидна, временная БД удалена).
  На VPS также проверено: `/readyz` → `0001_phase0_schema` / `NORMAL`, `getMe` Telegram-бота `@Moex_Prolex_Alerts_bot` →
  `200 ok=true` из контейнера `app`, MOEX ISS → `HTTP 200` с пином корня НУЦ (`infra/certs/russian-trusted-root-ca.crt`).

  *(Фикс `scripts/measure_rto.py --mode docker-compose` и его 3 unit-теста `test_measure_rto_compose.py` уже входят в итоговый DoD `925/925` (`exit code 0`) и unit `770` (`exit 0`); в `src/` при этом правки не было вовсе. Сам режим `docker-compose` проверен живьём на VPS и дал контейнерный RTO `2.2753 с`, `exit 0` — ADR-0015 §7.3.)*

- **Страница `/dashboard` в браузере:** проверена через встроенный браузер на данных, наполненных только настоящим
  `scripts/run_paper_replay.py` (счёт с simulated L2 и счёт L2-ожидания), рыночными PIT рядами MCFTR/RUSFAR, реальной
  чистой сверкой `PeriodicReconcileRunner` и реальной публикацией телеметрии `publish_health_snapshot`: нейтральный бейдж
  до телеметрии → зелёный «Здоровье: OK (свежая телеметрия)» → жёлтый «телеметрия устарела» после 30 с реального времени;
  новые строки MCFTR/RUSFAR/TCA и `TCA [ДА]` (`7.72` против `25` б.п.) без `NaN`/`undefined`; MCFTR в карточке исхода;
  серверная связь сигнал → `total: 1` с chip и её сброс при смене счёта; карточка цикла с «Проводки сошлись с леджером»;
  `TOTAL_RETURN`; честный `total: 0` с «не 0%» и «null, не ∞»; отсутствие торговых кнопок и `live_trading_enabled: false`;
  восстановление токена только из `sessionStorage`; визуально подтверждённые две колонки на 1440px и вертикальный layout
  на 390px без сдвига краёв страницы (широкие таблицы прокручиваются внутри своих контейнеров). Временные сервер, БД и роль
  удалены.

**Что закрывается только внешними условиями (не подделывается и не ускоряется локально):**
1. **Живой paper на реальные 4 недели времени** (`≥ 28` календарных дней с `PAPER_WINDOW_STARTED_AT`, `≥ 20` торговых дней
   `MAIN` по календарю, `≥ 30` закрытых логических сделок, 0 неразрешённых reconcile, фактический TCA в пределах порога,
   отсутствие пропусков ежедневных отчётов): статус `CODE_READY_WAITING_LIVE_TIME` намеренно не ускоряется replay и тестами.
2. **Живой бот Telegram (сетевая блокировка провайдера процессам ОС) и многонедельный живой брокерский контур:**
   - **T-Invest Sandbox проверен живыми RPC на уровне одного ордера и живого демона со стримами/сверкой** (`TINVEST_SANDBOX_TOKEN`
     оператора, `scripts/verify_tinvest_sandbox.py` — ADR-0016, `scripts/run_sandbox_contour.py` и `scripts/verify_sandbox_live_streams.py` —
     ADR-0018): открыт счёт `moex-agent-sandbox`, пополнен виртуальными 1 000 000 RUB (повторный запуск взнос не повторил), исправлен баг
     валюты `"rub"` в `read_client.py`. Одиночный L2 ордер SBER прошёл `ACKED` → `CANCELED` с защитой от повтора nonce. Непрерывный демон
     `run_sandbox_contour.py` 30 с на песочнице отработал с `exit=0` (`processed_bars=89` реальных закрытых баров, `processed_quotes=29`,
     `health_snapshots_published=15`, 4/4 чистые сверки с живым брокером, `kill_switch=NORMAL`, стримы `OrderStateStream`/`TradesStream`
     подключены без ошибок RPC, `failed_tasks=[]`). Полный живой цикл `verify_sandbox_live_streams.py` под ролью `NOSUPERUSER` прошёл
     с `exit=0` и `ok=true`: BUY 1 лот `ACKED` с резервом `276.298080` = заморозке брокера `276.29808` → отмена `CANCELED` и резерв `RELEASED`;
     BUY 1 лот `FILLED` и SELL 1 лот закрытия `FILLED`, **2 реальные сделки пришли стримами и записаны в `fills` ровно по одному разу**
     (`fills_recorded=2`, `duplicate_fills_skipped=1`, `db_fills_count` по каждому fill = 1), позиция в БД совпала с брокером (`1` → `0`),
     3/3 персистированные сверки `clean=true` (`findings=0`), `kill_switch=NORMAL`, `verify_audit_chain` прошла (21 строка), в конце на
     песочнице **0 открытых ордеров и 0 позиций**. На VPS также выполнен живой краш-рестарт recovery и контейнерный `docker compose restart` RTO
     (`2.2753 с`, RPO=0), PITR с WAL-архивом (`9.508 с` до promote) и проверяемые бэкапы. Для закрытия внешнего условия остаётся **длительное (недели)
     непрерывное живое окно** с человеческими L2-подтверждениями на VPS и push-поток `MarketDataStream` в торговую сессию.
   - **Telegram L2 человеческое нажатие кнопки ВЫПОЛНЕНО И ПОДТВЕРЖДЕНО на VPS (26.12.2026):** токен бота `@Moex_Prolex_Alerts_bot`, whitelist
     `user_id=chat_id=745071787` (`PAlexeyV`) работают с VPS (`getMe` `200 ok=true`, `discover` нашёл пользователя). На живом `run_l2_telegram_drill.py`
     человек нажал «Подтвердить» на телефоне через **18.15 с** после выдачи карточки (за 41.85 с до истечения TTL 60 с): nonce погашен один раз и связан
     с одним интентом, WAL закоммичен до сети, заявка принята брокером (`EXECUTED_PATH` / `ACKED`), повтор нажатия отклонён (`APPROVAL_ALREADY_USED`),
     открытый дальний ордер отменён авто-уборкой, на песочнице в финале `0` ордеров и `0` позиций; цепочка аудита после этого проверена полным дампом и
     восстановлением (`155` строк валидны). Блокировка IP Telegram провайдера относится только к процессам **этого ПК без системного VPN** (`python.exe`
     напрямую с ПК); на VPS Telegram полностью доступен. Открытыми по Telegram остаются: живая доставка push-рисков `TelegramRiskAlertLoop` на телефон
     (не карточки L2), многонедельная работа L2-поллера с человеком в окне живого paper и живой тест ротации токена.
3. **Историческая ISS валидация выполнена и дала честный `REJECTED` — стратегия с текущими параметрами не допускается к капиталу:**
   TLS к MOEX ISS решён без отключения проверки (пин корня НУЦ РФ), исправлены 3 живых бага `IssHttpClient`/парсера и 2 ошибки
   расчёта раннера (разогрев IS и окно MCFTR), создан настоящий `reports/phase1_validation.md` с `REJECTED`
   (`IS_SHARPE_NOT_POSITIVE`, OOS Sharpe `-0.2090`, PSR `0.0131`, DSR `0.00016`). Переход к допуску стратегии требует **новой
   заранее зафиксированной гипотезы/параметров (новый ADR и новый `experiment_family`/`dataset_hash`) и честного прохождения
   квант-гейта + неоткрытого lockbox**, а не подгонки старого прогона. В `paper_acceptance.yaml` модельная комиссия `model_tariff_commission_rate`
   обновлена по явному подтверждению оператора на `0.0005` (`0,05%` = 5 б.п., `model_tariff_name: "CUSTOM"`, `verified_at = 2026-12-26` — до старта
   окна); порог `25` б.п. не менялся. Порог `25` б.п. подтверждается человеком при решении о старте живого paper окна; изменение порога/тарифа после
   старта окна требует ADR и нового окна.
4. **Контейнерный Linux Docker engine и резервное копирование/PITR на VPS:** Docker Compose smoke, контейнерный `measure_rto.py --mode docker-compose`
   (рестарт `app` за **2.2753 с**, RPO=0, 0 дублей, `kill_switch=NORMAL`, audit chain валидна — ADR-0015 §7.3), WAL-архивация (`archive_mode=on`,
   `failed_count=0`), **PITR до точного момента времени** (испытание `scripts/ops/pitr_drill.sh` на изолированном контейнере: promote за **13.493 с**,
   строка до `T_target` восстановлена, строка после `T_target` отсутствует) и **ежедневные проверяемые бэкапы** (логический дамп с реальным
   `pg_restore` + `verify_audit_chain` и физический бэкап с `pg_verifybackup`) на VPS **уже настроены и испытаны** (`scripts/ops/*.sh`, runbook C).
   На этом ПК служба `com.docker.service` оставлена `Stopped` (WSL выключен). **Оффсайт-копия проверенных логических бэкапов на ПК оператора**
   тоже уже работает: задача Планировщика Windows `MoexVPSBackupPull` качает дампы каждые 2 ч (с `StartWhenAvailable`) в `C:\Users\Prolex\Backups\moex`
   с побайтовой проверкой размера и SHA-256 (`LastTaskResult = 0`, на ПК хранится до 60 дампов, на VPS — до 30). Для полного закрытия операционного контура
   на VPS остаются: опциональное облачное зеркало WAL/PITR в S3, контейнерный watchdog/демон эксплуатации, холодное восстановление всего стека на
   новой чистой ВМ и прогон runbook B1–B6 на свежем `git clone`.
5. **Налоговые сроки и ограничения схемы без миграций:** сроки владения ЛДВ/ИИС-3 физически требуют лет реального
   удержания; вычеты ИИС привязаны к налоговым периодам деклараций. Без изменения схемы `0001_phase0_schema`: в таблице
   `fills` нет отдельной колонки режима прогона (`paper`/`sandbox`/`backtest` — UI подписывает режим подключённого сервиса);
   строки циклов `/trades` считают PnL после комиссий fills до налогов/дивидендов (`net_pnl_scope` подписан явно — налоги,
   дивиденды и TCA доступны отдельно в портфеле, `cash_ledger` и налоговом движке); реестр `/trades` остаётся fail-closed
   (`NON_TRADE_POSITION_POSTINGS_UNSUPPORTED`, HTTP 503) при не-`TRADE` записях в `position_ledger`; `last_buy_date`
   корпоративных действий для дат отсечки и `available_ts` решений об изменении индекса требуют загрузки полного календаря
   эмитента/раскрытия. Поле `telemetry.py` покрыто тестами на публикацию снапшотов, но ветка пустого списка в
   `latency_percentiles_ms` частично покрыта косвенно (общий гейт 100% относится строго к `Signal` и OMS FSM — он на 100%).

Правило запуска Фазы 2 и LLM-агентов: **боевая эксплуатация LLM-агентов в торговом/демоническом контуре** допускается только
после закрытия внешних условий Фазы 1, отдельного ADR допуска и новой явной команды человека (флаги
`llm_agents_runtime_enabled` и `ml_models_enabled` пока жёстко `Literal[False]`). **Кодовая разработка и офлайн/shadow
проверки контуров Фазы 2** по явной команде человека уже выполнены (ADR-0020…0022) и запускаются командами ниже без включения
боевого пути и с гарантией `0` ордеров из агентского контура. Red-team на живой внешней модели и режим `--llm-source shadow-http`
дополнительно требуют API-ключ провайдера LLM (`LLM_API_KEY`), который человек задаёт сам в env/`.env` (ключ не присылать в чат).

Полезные команды текущего этапа (все работают через `uv run` или `.venv/Scripts/python.exe` на живой PostgreSQL):

```bash
# Воспроизводимость сгенерированных proto-стабов (выполняется также в CI)
uv run python scripts/generate_tinvest_proto.py --check

# Наполнить живую PostgreSQL сессией через EMS/WAL/L2/леджер и рассчитать signal_outcomes (выделенный чистый account_id)
uv run python scripts/run_paper_replay.py --account-id ACC-PAPER-REPLAY-1 --ticker SYNTH1 --source synthetic --allow-simulated-l2 --days 90

# Ежедневный paper-отчёт (JSON + русский Markdown в --out-dir; account_id в имени файла санитизируется)
uv run python scripts/generate_paper_report.py --account-id ACC-PAPER-REPLAY-1 --out-dir reports/daily

# Watchdog / dead man's switch вне процесса приложения: один проход по календарю сессий в БД или цикл каждые 5 с
uv run python scripts/run_watchdog.py --once --threshold-seconds 30
uv run python scripts/run_watchdog.py --interval-seconds 5 --threshold-seconds 30 --main-session-active

# Проверка бэкапа pg_dump -Fc -> pg_restore во временную БД с полной сверкой и удалением временной БД
uv run python scripts/verify_backup_restore.py --pg-bin-dir "<путь к bin PostgreSQL>"

# Измерение RTO/RPO: локальный холодный старт процесса (без Docker) или контейнерный (на машине с Docker и поднятым стеком).
# Для --mode docker-compose в env ДОЛЖНЫ быть реальный API_TOKEN сервиса compose и URL БД из --existing-database-url-env;
# `docker compose -f ... restart` запускается в каталоге docker-compose.yml (читает его .env).
uv run python scripts/measure_rto.py --mode local-process --json-out .rto_local.json
API_TOKEN="<API_TOKEN_сервиса_app>" uv run python scripts/measure_rto.py --mode docker-compose --existing-database-url-env DATABASE_URL --base-url http://127.0.0.1:8000

# Живая проверка T-Invest Sandbox (TLS с пином НУЦ РФ, барьеры, токен только из TINVEST_SANDBOX_TOKEN в .env):
# read-only список счетов и портфеля:
uv run python scripts/verify_tinvest_sandbox.py
# открыть sandbox-счёт при отсутствии и пополнить виртуальными RUB только до порога (идемпотентно):
uv run python scripts/verify_tinvest_sandbox.py --ensure-funded --target-cash-rub 1000000
# полный ордерный smoke (реальный EmsController + PostgreSQL WAL + L2 nonce + сверка + отмена + повтор nonce);
# требует отдельной БД с alembic upgrade head в переменной DATABASE_URL:
uv run python scripts/verify_tinvest_sandbox.py --order-smoke --account-id "<sandbox_account_id>"

# Живой брокерский контур песочницы (ADR-0018: PaperDaemon + реальный EmsController/TInvestSandboxExecutionAdapter,
# OrderStateStream/TradesStream -> PostgreSQL леджеры, поллер закрытых GetCandles + котировки, сверка с брокером):
# требует БД с alembic upgrade head (DATABASE_URL в env или POSTGRES_*/DB_PORT в .env):
uv run python scripts/run_sandbox_contour.py --sync-opening-cash --run-seconds 60
# то же с Telegram L2 карточками и callback-поллером внутри одного процесса (whitelist TELEGRAM_L2_ALLOWED_* уже в .env;
# требует сетевого доступа Python к api.telegram.org — System Proxy/TUN, HTTPS_PROXY на HTTP-порт или VPS):
uv run python scripts/run_sandbox_contour.py --sync-opening-cash --enable-telegram --reconcile-interval-seconds 30

# Живая проверка «стримы -> fills/позиции/кэш в БД -> сверка с брокером» с реальными исполнениями 1 лота SBER
# и последующим закрытием позиции (на чистом account_id без позиций по инструменту, под ролью приложения NOSUPERUSER):
uv run python scripts/verify_sandbox_live_streams.py --account-id "<sandbox_account_id>"

# Одношаговый живой L2-тест по кнопке человека в Telegram (preflight getMe() ДО заявок брокера; TTL кода 60 с;
# replay-проверка, verify_audit_chain и авто-отмена ордера / закрытие позиции, на песочнице не остаётся хвостов):
uv run python scripts/run_l2_telegram_drill.py
# на VPS в Docker-контейнере app (DATABASE_URL и токены уже проброшены в environment сервиса app):
# docker compose exec app python scripts/run_l2_telegram_drill.py
# docker compose exec app python scripts/run_sandbox_contour.py --sync-opening-cash --enable-telegram

# Безопасное получение Telegram user_id/chat_id (по умолчанию режим discover: без БД, без offset,
# без вывода токена и текста сообщений; токен читается из TELEGRAM_BOT_TOKEN в env или .env):
uv run python scripts/run_telegram_l2_bot.py
# Запуск единого демона контура (локальный DbPaperExecutor, только TRADING_ENV=paper) и L2-поллером внутри:
uv run python scripts/run_strategy_daemon.py --account-id ACC-PAPER-LIVE-1 --run-seconds 120
uv run python scripts/run_telegram_l2_bot.py --mode serve --account-id ACC-PAPER-LIVE-1 --enable-telegram

# Watchdog с Telegram-алертом после коммита HALT_NEW (токен проверяется до подключения к БД):
uv run python scripts/run_watchdog.py --once --main-session-active --alert-telegram-chat-id 123456789

# Реальная выгрузка истории MOEX ISS в PostgreSQL и PIT-датасет source="ISS" (TLS через OS roots + пин НУЦ РФ,
# лот доказывается по НОД дневных объёмов в штуках без переноса текущего лота в прошлое; окно dev по умолчанию 2025-01-09..2026-06-01,
# для топ-12 IMOEX на 2025-09-01 передаём --dev-start 2025-09-01):
uv run python scripts/build_iss_dataset.py --imoex-top-n 12 --min-tickers 8 --dev-start 2025-09-01 \
  --out-dir data/runtime/iss_imoex12_real_v1 --overwrite
# Валидация ТОЛЬКО для верифицированного манифеста source="ISS" (lockbox без --include-lockbox не открывается):
uv run python scripts/run_phase1_validation.py --dataset-dir data/runtime/iss_imoex12_real_v1 \
  --experiment-family phase1-baseline-iss-imoex12-real-v1 --wf-train-size 60 --wf-validation-size 20 --out-dir reports

# Живая проверка восстановления незавершённых/SUBMISSION_UNKNOWN ордеров краш-рестартом на песочнице (ADR-0019, самоуборочный):
uv run python scripts/verify_sandbox_order_recovery.py
# Живой демон песочницы с восстановлением перед стартом, L2-карточками и push-оповещениями риска в Telegram (ADR-0019):
uv run python scripts/run_sandbox_contour.py --sync-opening-cash --enable-telegram --enable-telegram-alerts --reconcile-interval-seconds 30

# Фаза 2 — офлайн/shadow проверки (без ордеров, без включения llm_agents_runtime_enabled, ADR-0020…0022):
# Одна команда самопроверки на ОТДЕЛЬНОЙ временной БД с временными ролями и проверкой, что основная БД не изменена
# (нужен владелец БД с SUPERUSER или CREATEDB+CREATEROLE в env: POSTGRES_USER и POSTGRES_PASSWORD — в .env они уже есть,
# но скрипт берёт их из env или флагов, не читая .env сам; пароль не печатается; удаляет всё за собой).
#   bash (VPS хост или Linux; .env должен быть в LF — scripts/init_env.py пишет LF на всех ОС, при переносе с Windows проверьте отсутствие \r):
#     set -a; . ./.env; set +a; uv run python scripts/verify_phase2_offline_demo.py --db-port "${DB_PORT:-5432}"
#   PowerShell (Windows локально):
#     Get-Content .env | % { if ($_ -match '^\s*([^#=]+)\s*=\s*(.*)\s*$') { [Environment]::SetEnvironmentVariable($matches[1], $matches[2], 'Process') } }
#     .\.venv\Scripts\python.exe scripts\verify_phase2_offline_demo.py --db-port $env:DB_PORT
#   Внутри контейнера app на VPS (OWNER_DB_HOST=db, порт внутренний 5432; -e ИМЯ без = передаёт значение из env текущего shell):
#     set -a; . ./.env; set +a
#     docker compose exec -T -e POSTGRES_USER -e POSTGRES_PASSWORD -e POSTGRES_DB -e OWNER_DB_HOST=db -e OWNER_DB_PORT=5432 app python scripts/verify_phase2_offline_demo.py < /dev/null
#   ВАЖНО: при передаче bash-скрипта через `ssh ... bash -s` или heredoc ставьте `< /dev/null` у `docker compose exec`/`run`,
#   иначе compose вычитает остаток скрипта из stdin. Не вставляйте длинные многострочные скрипты интерактивно в PowerShell —
#   передавайте файл через `scp` и запускайте `ssh ... "sudo bash /tmp/script.sh < /dev/null"`.
uv run python scripts/verify_phase2_offline_demo.py
# Только чтение записанных кассет LLM_COMPLETION из PostgreSQL — ноль сети и ключа LLM:
uv run python scripts/run_phase2_research.py --llm-source replay
# Офлайн-ответы из локальных JSON-файлов оператора (ответ Signal JSON с реальными document_id из documents в evidence_refs):
uv run python scripts/run_phase2_research.py --llm-source offline-json --offline-answer-json "./p2_signal_answer.json" \
  --offline-fundamentals-json "./p2_fund_answer.json" --offline-postmortem-json "./p2_pm_answer.json" \
  --instrument-uid "<instrument_uid>" --ref-price "100" --with-fundamentals --with-postmortem
# Реальный вызов внешнего LLM по HTTPS, но результат всё равно идёт ТОЛЬКО в shadow L1 (approved=false):
#   требует LLM_API_KEY в env/.env; для подключения шлюза под ролью moex_agent_ro задайте GATEWAY_READ_DATABASE_URL (SQL в ADR-0020).
#   На VPS, чтобы передать LLM_API_KEY из shell в одноразовый контейнер без записи значения в командной строке:
#   set -a; . ./.env; set +a
#   docker compose run --rm --no-deps -e LLM_API_KEY app python scripts/run_phase2_research.py --llm-source shadow-http < /dev/null \
#     --llm-api-base-url "https://api.example.com/v1" --llm-model-id "model-id" --llm-model-version "model-version-1" \
#     --llm-knowledge-cutoff "2026-06-01" --llm-cutoff-source "https://docs.example.com/model-card" --llm-cutoff-verified-at "2026-12-26"
# Образ изолированного sandbox кода QuantResearchAgent (собирается на Linux Docker хосте / VPS, здесь WSL выключен;
# на VPS образ уже собран и DockerSandboxRunner.run проверен живьём — см. ADR-0022 §4.1):
# docker build -f infra/sandbox/Dockerfile.sandbox -t moex-research-sandbox:phase2 .

# Unit/property проверки без подключения live брокера
uv run pytest -m "not integration" -q
```

Для Python-вызова Telegram L2 сервиса в своём процессе: используйте фабрику `build_telegram_l2_service_for_ems`
(`runtime/telegram_l2.py`) с вашим единым `EmsController` (она ставит `EmsOrderSubmitter` с `make_db_order_bundle_resolver`
из PostgreSQL и привязкой `l2_identity` к нажавшему пользователю callback) и `start_telegram_l2_poller_task` внутри того же
процесса; готовая композиция всего контура в одном процессе — `runtime/paper_daemon.py::PaperDaemon` (ADR-0016).

Настоящие файлы `reports/phase1_validation.md` и `reports/phase1_validation.json` созданы **реальным прогоном** на
верифицированном датасете MOEX ISS (`source="ISS"`, корзина топ-12 IMOEX на `2025-09-01`, `dataset_hash`
`3db3ba0568321f0b30355d94755431fd1a2e84d147d6010a96906489cffad0d5`) и зафиксировали честный **`REJECTED`**
(`IS_SHARPE_NOT_POSITIVE`, OOS Sharpe `-0.20899973`, PSR `0.01307776`, DSR `0.00016273`, `n_trials=8`, lockbox не открывался).
Синтетика в `reports/` не записывалась: при не-ISS манифесте раннер отказывается с кодом `3` и не оставляет файлов.
