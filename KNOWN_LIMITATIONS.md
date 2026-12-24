# KNOWN_LIMITATIONS — осознанно отложенное (флаги OFF, без пустых `pass` в домене)

Формат: каждая отложенная возможность либо защищена флагом OFF / `Literal[False]` в `FeatureFlags` и `Settings`,
либо вынесена за границу реализованного модуля с контрактным портом в `core/ports.py`. Пустых `pass` в
`risk`/`oms`/`core`/`execution`/`agents` нет (контролируется AST-тестом `test_no_empty_pass_stubs_in_domain_modules`).

## Фаза 1 (MVP — следующий шаг после ревью человека, до команды «продолжай Фазу 1» код не пишется)

1. **Торговые/рыночные gRPC-клиенты T-Invest (`MarketDataStream`, `OrdersService`, `OrdersStreamService`,
   `OperationsService`, `InstrumentsService`, `UsersService`) и `TInvestSandboxAdapter`.**
   - Сейчас: официальные `.proto` скопированы и запинены в `third_party/investapi/proto/` (commit
     `3eaf23a25f598fe483c913184acdbd9132bc68d2`), проверены поля и лимиты; реализованы порты `BrokerPort`,
     `ExecutionPort`, `MarketDataPort` (`core/ports.py`), чистые политики ретраев/дедлайнов/FOK/цен в
     `execution/policy.py` и `execution/retry_policy.py`, FSM и ID-модели в `oms/`.
   - Генерация Python-стабов из `.proto` (включая `google/api/field_behavior.proto` зависимость — в
     `grpc.md` указано скачивать `googleapis/google/api/field_behavior.proto`), `deadline`/`token-bucket`
     клиент, стримы с `gap/resync` и полный reconcile — **Фаза 1**.
   - Помечено `TODO(VERIFY_API)` для живых проверок с read-only/песочным токеном в Фазе 1:
     окна глубины `GetOrders`/`GetOrderState` (доки расходятся с комментариями `advanced_filters.from/to`
     «только для ордеров, созданных сегодня»), точные значения `marker` для наших API-ордеров, единицы
     `OrderTrade.quantity` («штуки» в комментарии proto) против `OrderStage.quantity` («лоты»), смысл
     `bids`/`asks` комментариев в `OrderBook`, `limit_up`/`limit_down` (текст `orders_details.md` против
     `marketdata.proto`), единицы и шкала `GetMarginAttributes.funds_sufficiency_level`, фактическая
     свежесть котировок `MarketDataStream` на тарифе пользователя, рекомендованный `deadline` для
     `ReplaceOrder`/`GetOperationsByCursor` (в таблице `deadlines.md` их нет — стоят консервативные 1500 мс).
2. **`PaperExecutionAdapter` на живых котировках (матчинг, очередь, impact, комиссии/налоги/дивиденды).**
   - В `PaperExecutionAdapter` уже реализованы: реестр заявок, идемпотентность по `idempotency_key`,
     переходы через наш OMS FSM, применение внешних `FillEvent` с дедупом `(account_id, trade_id)` и
     проверкой overfill, запрет отмены `FILLED`. Класс физически не импортирует `moex_agent.brokers` и `grpc`
     (import-linter + AST-тест).
   - Матчинг по живым bid/ask, ограничение объёмом с haircut, impact и тарифные модели — **Фаза 1**;
     флаг `FeatureFlags.paper_quote_matching_enabled` жёстко `Literal[False]` (попытка включить → `ValueError`).
3. **Risk Kernel `check_pre_trade` полного цикла 1–6 по памяти (p99 ≤ 5 мс) и OMS/EMS цикл с WAL/outbox.**
   - Уже реализовано и протестировано: YAML лимиты и валидатор `assert_config_change_permitted`, FSM заявок
     (100% branch), kill-switch правила переходов/сбросов и анти-перезакрытие `compute_max_closing_lots`,
     L2 хеш ордера и атомарное одноразовое `consume_approval_once`, DDL-триггеры БД запрета `order_intents`
     без одобренного риск-решения (`L1` и не-`NORMAL` kill-switch запрещены уже в PostgreSQL), резервирование
     кассы (`cash_reservations`, одна активная резервация на ордер), стартовые 4 рубежа (`core/barriers.py`).
   - Полный цикл in-memory pre-trade с синхронизацией состояния по событиям, p99 замером, VAР/CVaR EWMA и
     стресс-калькулятор по параметрам `var`/`stress` из YAML (сами числовые пороги и схемы уже валидируются) —
     **Фаза 1**. Для маржи `broker_force_close_sufficiency_ratio = null` (fail-closed) до сверки шкалы.
4. **Baseline swing 2–10 дней и полный backtest/walk-forward/PSR/DSR/lockbox раннер + `reports/phase1_validation.md`.**
   - Сейчас: контракт `Signal`, PIT-фильтры времени баров/макро/документов и SQL-проверки, replay-порядок по
     `ingest_seq`, реестр жизненного цикла стратегии (`StrategyRecord`, `REJECTED_BY_QUANT_GATE`), таблица
     `experiment_trials` с иммутабельностью параметров триггером, `lockbox_windows`/`lockbox_openings`
     («одно открытие» через `UNIQUE`), `fetch_n_trials` только SQL `count(*)` без параметра `n_trials`,
     пороговая проверка квант-гейта (`evaluate_quant_gate_metrics`, `IS<=0` без деления) и формулы в
     `docs/validation.md`.
   - Сам baseline, историческая выгрузка Parquet, бары без сделок/сессий, модель издержек (комиссии за fill,
     spread, square-root impact, cash drag, доходность кэша RUSFAR, бенчмарки MCFTR и денежный рынок),
     purged walk-forward с embargo, расчёт PSR/DSR по формулам Бейли–Лопеса де Прадо с эталонными тестами из
     статей, чтение lockbox один раз — **Фаза 1 DoD №1–5**.
5. **Живой paper минимум ≥ 4 недель (≥ 20 дней `MAIN`) и ≥ 30 закрытых сделок, Telegram-бот L2 и dead man's switch.**
   - Статус: **`CODE_READY_WAITING_LIVE_TIME`** (время никогда не подделывается и не ускоряется под видом paper).
     До живого времени и явной команды человека система не закрывает критерий живой статистики (§10).
   - Telegram bot (отправка карточек сигналов и обработка callback-кнопок nonce) — **Фаза 1**; чистые проверки
     `user_id`/`chat_id`/TTL 60 с/одноразовости и SQL atomic consume уже реализованы и протестированы.
6. **Chaos-тесты 8 шт. полного контура, `scripts/measure_rto.py` и проверка восстановления из бэкапа на чистом VPS.**
   - Частичные доменные свойства (запрет resend из `SUBMISSION_UNKNOWN`, anti-catch-up при рестарте,
     независимость монотонных часов от скачков wall clock, дедуп fills/approval) уже проверяются в Фазе 0.
   - Полный прогон 8 сценариев с fake/proxy брокером на живом OMS-цикле, замер RTO < 5 мин до `READY` после
     реконсиляции, практическая проверка runbook'ов (токен, длинный обрыв API, расхождение позиций, маржин-риск,
     restore PostgreSQL backup в тестовую БД) — **Фаза 1 DoD №3, №7**.
7. **Исторический состав индекса и корпоративные действия — уточнения источников (`TODO(VERIFY_DATA)`):**
   - Состав IMOEX **доступен бесплатно в ISS** (`analytics/[indexid]` с `date` и `analytics/[indexid]/tickers`),
     включая делистингованные бумаги на дату (`verified: 2026-12-24`). В Фазе 1 подтвердить правило PIT для
     даты вступления изменений индекса в силу (`effective_from` публично известен заранее из решений MOEX;
     сверить даты публикаций решений MOEX для ребалансировок, чтобы не подсовывать будущий состав на дату `t`
     при решениях внутри торгового дня до официального вступления в силу).
   - Анонимный запрос `https://iss.moex.com/iss/cci/corp-actions/dividends` вернул HTTP 200 `text/html`
     (soft-404) при перечислении метода в `iss/reference/921` (`verified: 2026-12-24`) — вероятна необходимость
     авторизации/подписки CCI. Бесплатный CCI анонимно **не** считаем рабочим источником. Источники дивидендов
     Фазы 1: брокерский `GetDividends` (`instruments.proto` verified поля, включая `last_buy_date`,
     `record_date`, `payment_date`, `dividend_type` — осторожно: `dividend_net` уже net от налога, не облагать
     дважды; `last_buy_date` хранить явно, не считать ex-date как `record_date - 1` календарных дня) +
     официальные раскрытия эмитента (e-disclosure / IR) и выплаты через сверку `cash_ledger` / операций
     брокера. Поле НКД облигаций `aci_value` в `head-orders.md` указано за 1 лот (проверить на живом лоте в Фазе 2).
   - Поле точной ставки `RUSFAR` (денежный рынок для доходности свободного кэша): endpoint
     `/iss/statistics/engines/stock/markets/index/rusfar` отвечает 200 и блоками `analytics.columns` и др.,
     а точное имя колонки расчётной ставки RUSFAR в блоке `analytics` (или индекса RUSFAR через ISS candles
     рынка `stock/index`) подтвердить живым чтением перед реализацией кэшевого дохода (`TODO(VERIFY_DATA)`).
   - Стакан без AlgoPack: брокерский стакан разрешён в пределах квот и при `is_consistent=true` (флаг из
     `OrderBook` proto verified); учитывать публикационный throttle стакана/свечей 100 мс в пике из `limits.md`
     при настройке `max_quote_age_ms`. Фичи tick-OFI и очередей L2 **запрещены** без подтверждённой AlgoPack
     (`FeatureFlags`, ошибка валидации при попытке включения). Дополнительно проверить текущие лимиты
     `MarketDataStream` по грейду (`GetUserTariff`) перед подписками (у нового пользователя grade 1).

## Фаза 2+ (по ADR на каждую функцию; флаги OFF уже в схеме)

8. **Нормализованная таблица строк МСФО/РСБУ (`fundamental_facts`), `pgvector`, рантайм агентов/LangGraph.**
   - В DDL Фазы 0 уже есть `documents` (с `content_hash` UNIQUE для дедупа, `published_ts`, `ingested_ts`,
     `available_ts`, индексом по `ingested_ts`, `trust_level='EXTERNAL_UNTRUSTED'`), `macro_observations`
     (`observation_date` + `available_ts` + `effective_from`), `corporate_actions` и `response_cassettes`
     (бинарные ответы для replay без токенов в meta).
   - Таблицу численных строк отчётности `fundamental_facts` с ключом `(issuer, metric, period_end, standard, available_ts)`
     добавим миграцией **вместе с загрузчиком МСФО**, когда будут известны фактические форматы загружаемых
     источников (не проектируем пустую таблицу «вслепую»). `pgvector` — только Фаза 2 по §2/§10.
9. **Программные защиты агентов Фазы 0 сделаны и протестированы, но два сетевых/рантайм-транспорта отложены:**
   - **SSRF IP-pinning на уровне сокета** (привязка TCP-соединения к предварительно проверенному IP-адресу с
     сохранением TLS SNI/проверки имени хоста, чтобы исключить DNS rebinding между `validate_external_url`
     и фактическим connect). В Фазе 0 реализованы и 100% покрыты тестами `validate_external_url`,
     `validate_redirect_chain` (каждый hop), `validate_download_limits`, но HTTP-клиент с кастомным
     IP-pinned транспортом — часть read-only fetcher рантайма агентов **Фазы 2**. До его реализации ни один
     агент не ходит по сети (агентов рантайма в Фазе 0/1 нет вообще — `llm_agents_runtime_enabled: Literal[False]`).
   - **Docker-sandbox для `QuantResearchAgent`** (`--network=none`, `--read-only`, `--cap-drop=ALL`,
     `--security-opt=no-new-privileges`, без `docker.sock` и секретов, read-only Parquet, лимиты CPU/RAM/pids/
     диска/времени) — рантайм **Фазы 2**. В Фазе 0 уже действует и проверяется AST-тестами запрет любых вызовов
     `exec`/`eval` в `src/` (`test_no_exec_or_eval_in_src`) и запрет импорта торговых модулей в `agents`.
   - **`FundamentalsAgent` / `RiskReporter` LLM-рантаймы:** верификатор дословной цитаты `verify_fundamental_quote`
     (пробелы нормализованы, `ingested_ts <= data_asof`, минимальная длина цитаты) реализован и протестирован;
     LLM-агент вызывающий его и шаблонный рендерер чисел `RiskReporter` с тестом числового совпадения после
     перефразирования — **Фаза 2** (red-team ≥ 30 атак по §10 Фазы 2).
   - **ML-модели (GBDT, HMM-режимы, калибровка Platt/isotonic, conformal, PSI/ADWIN, TreeSHAP, CPCV/PBO)** —
     Фаза 2, `ml_models_enabled: Literal[False]`. Перед ними baseline должен пройти путь по §4/§10. Kelly ≤0.25
     поверх OOS-калиброванных вероятностей и под капами риска — только после калибровки (не в MVP).
10. **Вечерняя и выходные сессии, FORTS, ОФЗ, шорт, плечо, `BESTPRICE`, рыночные заявки по умолчанию, L3 автопилот.**
    - Заблокированы конфигом/схемами: `evening_session_enabled` не может быть `True` (Pydantic), `trade_weekends=False`,
      `short_enabled=False`, `llm_short_allowed: Literal[False]`, `gross_leverage_max <= 1.0`, валидация `OrderIntent`
      `PRICE_TYPE_POINT` только FUTURE/BOND и `confirm_margin_trade` только при `margin_trading_verified`, политика
      запрещает FOK на FORTS/выходных и MARKET/DEALER по умолчанию (`execution/policy.py`), L3 никогда для `LLM_AGENT`
      и не стартует при входе в `live` (`check_startup_barriers` допускает только `L1`/`L2`).
    - Включение любого пункта — отдельный ADR с правилами клиринга (`order_id` перевыставление FORTS, запрет FOK,
      вариационная маржа, НКД/номинал/дюрация/выпуклость для ОФЗ, шорт-лист брокера с TTL и плата за перенос
      включая выходные, ограничения ДСВД и дилерского рынка) и property-тестами по §1/§10.

## Инфраструктурные и эксплуатационные оговорки Фазы 0

- **БД суперпользователь контейнера (`POSTGRES_USER`)** технически может отключить триггеры или сменить
  `session_replication_role`; роль приложения `moex_app` в `docker-compose.yml` — НЕ суперпользователь
  (`NOINHERIT NOSUPERUSER`, только `SELECT/INSERT` на append-only таблицы и ноль `DELETE`/`TRUNCATE` прав),
  а `app` подключается строго под ней (`DATABASE_URL` в сервисе `app` использует `APP_DB_USER`, проверено
  `alembic current` и `/readyz` внутри контейнера). В production пароль суперпользователя БД хранится отдельно
  от live-контейнера торгового робота (монтируется только на задачи миграций).
- **Серийная запись хеш-цепочки `audit_log`:** целостность существующей цепочки проверяется `verify_audit_chain`
  и форки блокируются `UNIQUE(prev_hash)` на уровне БД; в Фазе 1 сервис записи аудита будет брать
  `pg_advisory_xact_lock` в транзакции перед вычислением следующего `entry_hash`, чтобы сериализовать
  параллельные писатели без `UNIQUE` ошибок (сбой записи аудита/диска → стоп новых заявок, `TECH_AUDIT_DISK_FAILURE`).
- **Корпоративный CA в образе:** в `infra/certs` добавлен публичный корень `RU KMZ Proxy Root` из доверенного
  Windows-хранилища этого компьютера. На чистом VPS вне корпоративной сети он безвреден (просто дополнительный
  корень), но администратор обязан убедиться, что это именно корпоративный корень организации (thumbprint в
  `ASSUMPTIONS.md`); скрипт экспорта прилагается.
- **CI:** локально на этой машине нет GitHub Actions раннера — workflow `.github/workflows/ci.yml` написан,
  все его команды выполнены локально вручную (ruff, mypy, import-linter, alembic, pytest+coverage+gitleaks,
  docker compose build/up healthy), сам файл workflow здесь не исполнялся на сервере GitHub (`TODO` при
  первом push в GitHub — проверить зелёный запуск Actions). `.pre-commit-config.yaml` использует локальные
  `language: system` команды и путь к `gitleaks` из `PATH` (в CI используется скачивание бинаря по SHA-256,
  поэтому CI от `.pre-commit` не зависит).
