# ADR-0015 — Telegram L2 сервис, watchdog/dead man's switch, PIT-датасет с lockbox, валидационный раннер, бэкап и RTO

- Статус: Принято (Фаза 1, 2026-12-25). Реализует эксплуатационные сервисы и скрипты Фазы 1 (Telegram L2 подтверждения,
  внешний watchdog, ежедневный paper-отчёт, исторический датасет Parquet/DuckDB с `dev`/`lockbox` и `dataset_hash`,
  валидационный раннер квант-гейта, реальные проверки `pg_dump`/`pg_restore` и холодного RTO). Схема БД остаётся
  `0001_phase0_schema` (все сервисы укладываются в существующие 33 таблицы и их триггеры/CHECK), `config/risk_limits.yaml`
  и `config/quant_gate.yaml` не менялись. Live-торговля и LLM-агенты выключены. Внешние проверки с живыми токенами
  Telegram/T-Invest, полным настоящим ISS датасетом и контейнерным Linux Docker здесь не подменяются и честно перечислены
  в `KNOWN_LIMITATIONS.md` как остающиеся внешние условия.

## 1. Сервис Telegram L2 (`runtime/telegram_l2.py`)

### 1.1 Модель и хранение токена

- `TelegramL2Config` (`extra="forbid"`, `frozen=True`): `allowed_user_ids` (`frozenset[int]`, непустой, все ID `> 0`) и
  `allowed_chat_ids` (`frozenset[int]`, непустой) берутся **из настроек сервиса**, а не из доверенного содержимого
  callback; `bot_token: SecretStr | None`, `api_base_url` с обязательным `https://` и `risk_warning_ru` (по умолчанию
  `DEFAULT_RISK_WARNING_RU` с явным предупреждением о риске частичной/полной потери средств).
- Без непустого `bot_token` клиент Telegram (`TelegramBotApiClient`) отказывается создаваться
  (`TelegramL2Error("TELEGRAM_BOT_TOKEN_REQUIRED")`) — polling и отправка сообщений в Telegram не стартуют «молча»
  без токена. TLS-проверка `httpx` остаётся включённой (нигде нет `verify=False`).
- Токен никогда не пишется в логи, аудит или тексты исключений: `__repr__` маскирует токен, URL строится с токеном только
  внутри метода `_call`, а при `httpx.HTTPError` и при отказе API (`ok: false` или HTTP >= 400) любые тексты ошибок и
  `description` от Telegram пропускаются через `_mask` (замена точного значения токена на `***`). Тест с
  `httpx.MockTransport` проверяет, что даже когда Telegram возвращает в `description` сам токен, ни `str(exc)` ни `repr`
  клиента его не содержат.

### 1.2 Выпуск nonce и карточка с одноразовой кнопкой

- `issue_approval(card, user_id, chat_id, ttl_seconds=60)`:
  - Проверяет `user_id` и `chat_id` по whitelist сервиса (`TG_USER_NOT_WHITELISTED`/`TG_CHAT_NOT_WHITELISTED`) и
    `1 <= ttl_seconds <= 60` (`APPROVAL_TTL_INVALID` — ни секундой больше лимита CHECK схемы `<= 60 seconds`).
  - Проверяет в БД существование `signal_id` в `signals` (`L2_SIGNAL_NOT_FOUND`) и совпадение `instrument_uid` и
    `direction` карточки с сохранённым сигналом (`L2_SIGNAL_MISMATCH` — до вставки, транзакция откатывается).
  - Генерирует непредсказуемый `nonce = uuid4()`, вычисляет `order_hash` самим сервисом через
    `compute_order_approval_hash` (`instrument_uid`, `direction`, `qty_lots`, `limit_price`, `account_id`, `signal_id`).
  - Вставляет запись в `autonomy_approvals` внутри `engine.begin()` с `SET LOCAL synchronous_commit = on` и метками
    `statement_timestamp()` и `statement_timestamp() + make_interval(secs => :ttl)` — используется **стабильная в
    пределах оператора вставки** `statement_timestamp()`, а не два вызова `clock_timestamp()`, между которыми
    проходит микросекунда и `expires_at - created_at` превращается в `60.00000x` секунд с нарушением CHECK (та же ловушка,
    что описана в ADR-0012 — здесь исключена конструктивно и проверена на равенство ровно `timedelta(seconds=60)`).
    В той же транзакции пишется аудит `l2_approval_issued` в хеш-цепочку `audit_log`.
- Компактный `callback_data`: `encode_l2_callback(nonce)` даёт строку `"l2:" + nonce.hex` — ровно **35 байт** ASCII
  (жёсткий лимит Telegram 64 байта соблюдён с запасом, проверяется в `encode_l2_callback`). `decode_l2_callback`
  строго проверяет префикс, длину hex и формат UUID, отклоняя мусор `L2_CALLBACK_DATA_INVALID`.
- Текст карточки (`build_l2_card_text`): явные параметры ордера (тикер и UID, направление, тип действия
  открытие/закрытие, лоты и цена в RUB, счёт, префикс nonce и хеша, TTL в секундах по серверным часам БД) и текст
  предупреждения о риске. Inline-кнопка имеет текст `«Подтвердить (N с)»`.
- `issue_and_send` отправляет карточку через инжектируемый `send_card_fn` (или `TelegramBotApiClient.send_card`).
  Если доставка карточки упала, уже выпущенный nonce **немедленно аннулируется** в БД (`used_at = clock_timestamp()`,
  `UPDATE` разрешён для `moex_app` на `autonomy_approvals`) с аудитом `l2_approval_revoked_send_failed`, и выбрасывается
  `TelegramL2Error("TELEGRAM_CARD_SEND_FAILED")` — живой секретный код, который человек никогда не увидел, не остаётся
  валидным.

### 1.3 Обработка `callback_query` — строгие проверки и связь с EMS без двойного consume

Ключевое архитектурное решение: **nonce на успешном пути потребляется ровно один раз и только внутри `EmsController`**
через его штатный `approval_consumer` (`EngineL2ApprovalConsumer` или `PostgresL2ApprovalConsumer`). Если бы сервис
Telegram сам ставил `used_at` до передачи заявки в EMS, `EmsController.submit` получил бы от своего consumer `False`
(`L2_REJECTED`) и никогда не исполнил бы одобренную человеком заявку. Поэтому:

1. Проверка типа update: всё, кроме `callback_query`, возвращает `L2CallbackOutcome(status="IGNORED",
   code="IGNORED_UPDATE_TYPE")` без обращений к БД и без отправки ответов. Битая структура `callback_query` или невалидный
   `callback_data` дают `REJECTED` с аудитом `l2_callback_rejected`.
2. Дедуп конкурентных нажатий внутри процесса: per-nonce `asyncio.Lock` сериализует одновременные нажатия одной кнопки
   в одном процессе (с ограниченной очисткой словаря свободных замков).
3. Проверки в одной транзакции `engine.begin()` (`synchronous_commit=on`, время `db_now = clock_timestamp()`):
   - **Whitelist фактического нажавшего и чата**: `from_id` из `callback_query.from.id` обязан входить в
     `config.allowed_user_ids` (`TG_USER_NOT_WHITELISTED`), `chat_id` из `message.chat.id` — в
     `config.allowed_chat_ids` (`TG_CHAT_NOT_WHITELISTED`).
   - **Привязка к записи выдачи**: читаем запись `autonomy_approvals` по `nonce` (`L2_NONCE_UNKNOWN`, если её нет).
     Проверяем `from_id == record.user_id` (`TG_USER_MISMATCH` — даже если нажавший `USER_2` сам входит в общий
     whitelist сервиса, нажать чужую карточку `USER_1` он не может) и `chat_id == record.chat_id`
     (`TG_CHAT_MISMATCH`).
   - При всех этих отказах nonce **не сжигается** (`used_at` остаётся `NULL`): чужой/атакующий нажавший не может
     уничтожить валидную заявку жертвы, а легитимный пользователь сможет подтвердить её позже. Каждый отказ пишется в
     аудит `l2_callback_rejected` с конкретным `code` в той же транзакции.
   - **`order_hash` против истины в БД**: по `signal_id` запрашивается последнее одобренное решение
     `risk_decisions` (`approved = TRUE`, `ORDER BY decided_at DESC, ingested_at DESC LIMIT 1`) вместе с `signals`.
     Если одобренного решения нет — `L2_NO_APPROVED_DECISION` (отказ). Иначе `order_hash` пересчитывается заново через
     `compute_order_approval_hash` по полям из БД и переданному `account_id` и сравнивается с `record.order_hash`
     через `hmac.compare_digest`, а также (если передан) с `expected_order_hash` вызывающего. При расхождении —
     `APPROVAL_HASH_MISMATCH` (защита от подмены цены/объёма/счёта или неверного хеша — проверено и явным неверным
     хешем, и карточкой, чья `limit_price` отличается от хранимой `risk_decisions.limit_price`).
   - **Счёт `account_id`**: на момент L2-одобрения строки `order_intents` в БД **ещё нет** (интент попадает в WAL только
     внутри `EmsController.submit` после одобрения L2 — наш интеграционный тест поймал `L2_ACCOUNT_UNKNOWN` при попытке
     искать счёт только в `order_intents`). Поэтому `process_callback` принимает `account_id` явно, сервис имеет
     параметр конфигурации `default_account_id`, а fallback-запрос к `order_intents` используется только для уже
     закоммиченных ордеров (`TelegramL2Poller` также принимает `account_id` и передаёт его в `process_callback`).
     Сам `account_id` криптографически связан с `order_hash` (входит в `compute_order_approval_hash`), поэтому чужой
     `account_id` даст `APPROVAL_HASH_MISMATCH`, а не пройдёт незамеченным.
   - **TTL и одноразовость по серверным часам БД**: `used_at IS NOT NULL` → `APPROVAL_ALREADY_USED`; `db_now >= expires_at`
     → `APPROVAL_EXPIRED`; `db_now < created_at` → `APPROVAL_NOT_YET_VALID` (защита при аномалии времени). Consume в EMS
     дополнительно повторяет атомарный SQL `UPDATE ... SET used_at = clock_timestamp() WHERE used_at IS NULL AND
     expires_at > clock_timestamp() ... RETURNING nonce` по часам БД.
4. **Риск-гейт перед вызовом исполнителя и сжигание кода при риск-блоке**:
   Проверяются `kill_switch_state.mode == 'NORMAL'` (для singleton `id = 1`) и отсутствие нерешённых инцидентов счёта
   (`COUNT(*) FROM reconcile_incidents WHERE account_id = :acc AND status <> 'RESOLVED' == 0`).
   Если условия нарушены (`KILL_SWITCH_NOT_NORMAL` или `RECONCILE_UNRESOLVED`), сервис **атомарно сжигает nonce**
   (`UPDATE autonomy_approvals SET used_at = clock_timestamp() WHERE nonce = :nonce AND used_at IS NULL RETURNING nonce`),
   пишет аудит `l2_consumed_but_risk_blocked` в той же транзакции и возвращает `CONSUMED_BUT_RISK_BLOCKED` —
   `order_submitter` **не вызывается**, заявка не уходит. Смысл сжигания: человек нажал «Подтвердить», значит намерение
   относилось к конкретному моменту — оставлять живой одобрительный код, который внезапно сработает позже после сброса
   kill-switch, небезопасно. Тест подтверждает, что после возврата `kill_switch` в `NORMAL` повтор того же nonce отклоняется
   `APPROVAL_ALREADY_USED` (сгоревший код не оживает).
5. **Передача в `order_submitter` и пост-контроль фактического consume**:
   На безопасном пути выполняется `await self._order_submitter(request)` (вне транзакции БД — сетевой/EMS вызов).
   - Штатный адаптер `EmsOrderSubmitter(ems, resolver)` разрешает `EmsOrderBundle` (`signal`, `intent`, `decision`,
     `lineage`) по `(signal_id, order_hash)`, сверяет `hmac.compare_digest` хеша ордера, `signal_id` и `account_id`
     (`ORDER_BUNDLE_UNKNOWN`/`ORDER_BUNDLE_MISMATCH` при несовпадении) и вызывает настоящий
     `EmsController.submit(..., approval_nonce=request.nonce)`. Внутри EMS выполняется атомарный consume `nonce`
     в БД (`used_at IS NULL`) — поэтому при гонке двух процессов/инстансов (где per-process `asyncio.Lock` не помогает)
     **ровно один** запрос потребит nonce в БД, а остальные получат `L2_REJECTED` до вызова брокера. Дальше работают
     все штатные проверки EMS (`_validate_intent_matches_decision`, `commit_intent` в WAL, журналирование `SENT` до RPC,
     запрет повторов и FSM).
   - В `_finalize_sync` сервис проверяет по БД, что `used_at` действительно стал `NOT NULL`:
     - Если `accepted_for_submission=True` и nonce потреблён — проставляется `consumed_by_intent_id` (связь nonce с
       конкретным интентом для аудиторского следа), пишется аудит `l2_order_submitted`, возвращается
       `APPROVED_AND_SUBMITTED` с итоговым статусом ордера. Тест с реальным `EmsController` подтверждает ровно 1 вызов
       executor (`len(exec_stub.calls) == 1`), `used_at` установлен, `consumed_by_intent_id == intent.intent_id`, а
       параллельные `asyncio.gather` двух одинаковых callback дают ровно один `APPROVED_AND_SUBMITTED` и один `REJECTED`,
       и последующие нажатия дают `APPROVAL_ALREADY_USED` с тем же `len(exec_stub.calls) == 1`.
     - Если submitter вернул `accepted_for_submission=True`, но `used_at` в БД остался `NULL` (неисправная кастомная
       реализация submitter, обошедшая consume) — сервис **аннулирует** nonce, пишет аудит
       `l2_nonce_not_consumed_by_submitter` и возвращает `REJECTED` с кодом `L2_NONCE_NOT_CONSUMED_BY_SUBMITTER`.
       Непотреблённый живой код после «успешного» ответа не остаётся.
     - Если submitter вернул `False` после фактического consume (например сработал риск-гейт внутри `commit_intent` после
       consume) — пишется аудит `l2_consumed_not_submitted` (код сгорел, наружу ничего не ушло — безопасная сторона);
       если consume не состоялся (`L2_REJECTED` проигравшего гонку / истёкший nonce) — аудит
       `l2_order_rejected_after_callback` и понятное русское сообщение «код уже использован или истёк».
6. **Ответ пользователю в Telegram** (`_deliver` и `TelegramCallbackAnswer`):
   - Всегда формируется русский `answerCallbackQuery` (`text` ограничен лимитом Telegram 200 символов, `show_alert=True`
     для всех отказов и риск-блоков и `False` при успешной отправке).
   - При наличии `chat_id`/`message_id` также формируется `editMessageText` с текстом итогового статуса и временем МСК и
     **пустой клавиатурой** `reply_markup={"inline_keyboard": []}` — кнопка исчезает с карточки после нажатия.
   - Сбой доставки `answerCallbackQuery` логируется только классом исключения и отражается флагом `notified=False` — он
     никогда не отменяет уже выполненную отправку ордера и не вызывает повторного consume.

### 1.4 HTTP-клиент и поллер

- `TelegramBotApiClient` выполняет POST JSON к `https://api.telegram.org/bot<token>/<method>` (`_call`): методы
  `answer_callback` (`answerCallbackQuery` + опциональный `editMessageText` с пустой клавиатурой), `send_card`
  (`sendMessage`) и `get_updates` (`getUpdates` с жёстко ограниченным `allowed_updates=["callback_query"]` — текстовые
  сообщения или чужие команды боту даже не приходят в обработчик!). Тест проверяет состав вызванных методов и JSON-тела
  через `httpx.MockTransport`, включая `reply_markup={"inline_keyboard": []}` в `editMessageText`.
- `TelegramL2Poller` поддерживает шаг `run_once(offset, poll_timeout_s)` (обрабатывает пачку `callback_query` через
  `service.process_callback(..., send_fn=client.answer_callback)` и возвращает следующий `offset = max(update_id) + 1`)
  и цикл `run_forever(stop_event, poll_timeout_s)` с backoff 3 с при `TelegramL2Error` и мягким выходом по `stop_event`
  (`asyncio.wait_for(stop_event.wait(), timeout=3.0)`). Тест проверяет сдвиг `offset` с `40` до `42` на пачке `update_id`
  40 и 41 и передачу `account_id` сервису.
- **Граница приёмки**: живой бот в Telegram с реальным токеном оператора здесь не запускался (токена нет в среде, и
  подставлять выдуманный токен нельзя). Проверена вся внутренняя логика на живой PostgreSQL под `NOSUPERUSER` ролью:
  whitelist/replay/expiry/hash/риск-гейты, связь с настоящим `EmsController`, HTTP-контракты Telegram и `verify_audit_chain`
  всей цепочки после тестов. Отзыв/ротация токена бота — эксплуатационная процедура оператора в BotFather (при смене токена
  старый `SecretStr` перезапуском сервиса перестаёт использоваться; старый токен перестаёт принимать вызовы у Telegram).

## 2. Watchdog / dead man's switch (`runtime/watchdog.py` и `scripts/run_watchdog.py`)

### 2.1 Чистая политика `evaluate_watchdog` и `WatchdogConfig`

- `WatchdogConfig` (`extra="forbid"`, `frozen=True`): `threshold_seconds > 0`, `tech_cooldown_minutes >= 15` (меньше 15
  минут cooldown запрещён валидатором — выбрасывает `ValueError`), `trigger_code` **строго из `TECH_HALT_TRIGGERS`**
  (`risk/kill_switch.py`; по умолчанию `TECH_STREAM_STALE` — нетехнические или убыточные триггеры вроде `RISK_DD_KILL`
  отклоняются валидацией, чтобы watchdog не менял класс риска и правила сброса `LOSS_OR_DD`), `heartbeat_event_type`
  (по умолчанию `runtime_health_snapshot`), `future_tolerance_seconds >= 0` (по умолчанию 5 с).
- Решение чистое (не обращается к БД, детерминировано):
  1. `current_mode != NORMAL` → `should_trigger=False`, `reason_code="WATCHDOG_ALREADY_NON_NORMAL"` (идемпотентность,
     никаких повторных записей и продлений cooldown; никакого автоматического сброса в `NORMAL` — сброс остаётся только
     через правила `reset_kill_switch` с человеком и чистой сверкой).
  2. `main_session_active == False` → `False`, `"WATCHDOG_OUTSIDE_MAIN_SESSION"` (вне `MAIN` dead man's switch не хлопает).
  3. `heartbeat_age_seconds is None` (ни одного heartbeat нет): при явно переданном `service_started_age_seconds <= threshold`
     → `False`, `"WATCHDOG_BOOT_GRACE"` (окно старта); иначе → `True`, `"WATCHDOG_HEARTBEAT_MISSING"` (fail-closed).
  4. `heartbeat_age_seconds < -future_tolerance_seconds` (метка heartbeat ушла в будущее относительно серверного времени
     дальше допуска — аномалия часов) → `True`, `"WATCHDOG_HEARTBEAT_FUTURE_TIMESTAMP"`.
  5. `heartbeat_age_seconds > threshold_seconds` (строго больше: возраст ровно равный порогу ещё считается свежим —
     проверено граничным тестом `30` против `30.001`) → `True`, `"WATCHDOG_HEARTBEAT_STALE"`. Иначе `"WATCHDOG_HEARTBEAT_FRESH"`.

### 2.2 Применение в PostgreSQL под ролью `moex_app` и внешний CLI

- `PostgresWatchdog` работает под ограниченной ролью приложения (все используемые таблицы — `kill_switch_state` и
  `kill_switch_events` и `audit_log` — имеют нужные `SELECT`/`INSERT`/`UPDATE` права миграции `0001_phase0_schema`; это
  проверено тестом на отдельной роли с правами ровно как `moex_app`).
- В одной транзакции `synchronous_commit=on` берётся строка `kill_switch_state` `FOR UPDATE` и серверное время
  `db_now = clock_timestamp()`, возраст последнего heartbeat вычисляется SQL-ем на **серверных часах БД**
  (`clock_timestamp() - MAX(occurred_at)` по `heartbeat_event_type`) — скачок локальных часов сервера приложения не
  обманывает watchdog. `main_session_active` либо передан параметром, либо определяется по PIT таблице `session_intervals`
  (`session_profile = 'main'`, `available_ts <= now`, `start_ts <= now < end_ts`: при наличии строк календаря смотрим
  наличие активного окна; если календарных строк в БД нет — документированный fallback пн–пт 10:00–18:40 МСК).
- При решении `should_trigger=True` переход строится штатной функцией риска `apply_kill_switch_trigger(current,
  trigger_code=..., occurred_at=db_now, tech_cooldown_minutes=...)` (`HALT_NEW`, `trigger_class='TECHNICAL'`,
  cooldown = `triggered_at + >=15 мин`, повторные технические триггеры не продлевают cooldown бесконечно), затем:
  - оптимистичный `UPDATE kill_switch_state ... WHERE id = 1 AND state_version = :old_v` — при `rowcount != 1` выбрасывается
    `WatchdogError("KS_OPTIMISTIC_LOCK_CONFLICT")` и вся транзакция откатывается;
  - `INSERT INTO kill_switch_events` с `kill_event_id = deterministic_uuid("incident", f"ks:{new_version}:{trigger_code}")`
    — **та же формула ключа**, что в `ReconcileService` (единый пространственный формат ключей событий, без коллизий
    идентификаторов);
  - запись аудита `watchdog_halt_new` в хеш-цепочке `audit_log` с `reason_code` причины watchdog, возрастом heartbeat,
    порогом и версиями режима — в той же транзакции. Тест проверяет, что `verify_audit_chain` проходит после серии
    срабатываний и сбросов.
- **Алерт только после коммита**: инжектируемый синхронный `alert_fn(alert_text)` вызывается уже после успешного
  `engine.begin()` выхода из блока транзакции. Если канал алерта падает (`RuntimeError`), `HALT_NEW` **остаётся в БД**
  (не откатывается!), результат содержит `alert_delivered=False` и `alert_error="RuntimeError"`. Без `alert_fn` поле
  `alert_delivered = None`.
- Повторный проход при уже `HALT_NEW` не пишет новых событий `kill_switch_events` и не меняет `state_version` (проверено
  сравнением счётчиков строк и `state_version` до и после).
- Внешний CLI `scripts/run_watchdog.py` — отдельный процесс вне приложения:
  - `--database-url-env` (по умолчанию `DATABASE_URL` — имя переменной окружения, DSN с паролем никогда не попадает в argv
    процесса и не печатается; SQLAlchemy `create_engine(..., hide_parameters=True)` скрывает параметры SQL в ошибках);
  - `--once` (один проход и выход) или непрерывный цикл с `--interval-seconds` (>0);
  - `--threshold-seconds` (валидация `> 0` через `parser.error` до подключения), `--cooldown-minutes`;
  - явные флаги `--main-session-active` или `--outside-main-session` (без флагов — определение сессии по БД).
  - Код выхода `2` при пустом DSN в указанной env-переменной с русским сообщением в stderr без значения DSN. Вывод каждого
    прохода — одна строка JSON без секретов. Проверен реальным `subprocess` запуском в тесте на `app_sa_url` ограниченной
    роли (оба режима `--once`).

## 3. Ежедневный paper-отчёт (`analytics/daily_report.py` и `scripts/generate_paper_report.py`)

Сохраняет 7-й контракт `import-linter` (`analytics` не импортирует `execution`, `risk`, `oms` и др.): весь сбор из БД
идёт через SQL в снапшоте `REPEATABLE READ READ ONLY` (контекст `service._snapshot()` из того же пакета `analytics` +
публичный `service.get_portfolio(account_id=...)`), налоговые суммы берутся по фактическим проводкам `cash_ledger`, а
полный расчёт налоговой базы остаётся вне `analytics` (явно описано в тексте Markdown).

- **Чистая функция `risk_halt_minutes`** (`compute_halt_intervals` и `compute_non_normal_minutes`):
  - События `kill_switch_events` сортируются по `(triggered_at, recorded_at)` и приводятся к UTC. Для восстановления
    режима на начало окна берутся все события с `triggered_at <= window_start` (последнее задаёт режим на старте суток;
    если его нет — стартовый `NORMAL` схемы). Это корректно обрабатывает остановку, начавшуюся вчера.
  - Окно суток — строгий полуинтервал `[day_start, day_end)` в UTC (`day_bounds_utc(report_date, timezone_name)` через
    `zoneinfo.ZoneInfo`, по умолчанию `"Europe/Moscow"`): событие ровно в `window_start` учитывается с начала окна,
    событие ровно в `window_end` попадает уже в следующие сутки (граница полуночи проверена тестом двух соседних окон).
  - Любые последовательные режимы `!= NORMAL` (`HALT_NEW → CANCEL_ONLY → HALT_NEW`) сливаются в **один непрерывный**
    интервал остановки без двойного счёта; разрывом служит только переход в `NORMAL`. Незакрытый к концу суток интервал
    обрезается ровно по `window_end`, открытый на момент конца суток режим не выдаётся за бесконечную остановку.
    Сумма минут считается в `Decimal` точными секундами из целых дней/секунд/микросекунд (`_seconds_between`, без
    `float` погрешностей). В отчёт JSON кладутся и `risk_halt_minutes` (строка с 6 знаками), и список самих интервалов UTC
    с минутами для прозрачной ручной проверки.
  - Проверено как юнит-тестами границ (пустой день, до и после полуночи, открытые интервалы, касание границ, ничья по
    `triggered_at` с разным `recorded_at`, отказ naive datetime и обратного окна), так и на живой БД в тесте пакета E:
    сидированная комбинация даёт ровно `105.000000` минут и ровно 2 интервала в отчёте за день.
- **Содержимое суточного блока (внутри `[day_start, day_end)`)**:
  - `day_cash_flows_rub` из `cash_ledger` по `effective_ts`: комиссии брокера (положительная величина уплаченного) и
    биржевой сбор, дивиденды (`DIVIDEND`), проведённые налоги (`TAX`), оборот сделок (`SUM(ABS(amount_rub))` по
    `TRADE_PRINCIPAL`), изменение кассы по всем проводкам, а **отдельно от торгового результата** внешние взносы
    (`CASH_DEPOSIT`), выводы (`CASH_WITHDRAWAL` со знаком) и их нетто-поток (`external_net_flow_rub`), плюс разложение
    по всем типам `entry_type` с количествами и суммами. Правило сверки указано прямо в JSON.
  - `day_execution`: число `fills` дня по `trade_ts` и отдельное примечание про `fills.commission_rub` (из стрима может
    быть 0 — авторитетный расход комиссии указан в `commission_paid_positive_rub` из `cash_ledger`), число не-`TRADE`
    записей `position_ledger` и число созданных `orders` за день.
  - `risk`: `risk_halt_minutes`, интервалы, число событий kill-switch в сутках, режим kill-switch сейчас, сводка
    `reconcile_incidents` по статусу и тяжести за день и число нерешённых (`status <> 'RESOLVED'`) прямо сейчас по счёту.
  - `unauthorized_orders_total`: точный SQL-счётчик ордеров `orders` (по `orders.created_at` внутри окна, `JOIN
    order_intents` и `LEFT JOIN risk_decisions`), у которых нет одобренного `risk_decisions` (`approved IS TRUE`) или
    `OPEN`-ордер создан при решении с `kill_switch != 'NORMAL'`. Полное определение сохранено строкой
    `unauthorized_orders_definition` в JSON и Markdown. В здоровом контуре всегда `0`, причём жёсткую защиту даёт и
    триггер БД `enforce_order_intent_approved_risk` на `order_intents` — тест подтверждает одновременно `0` в отчёте и
    `IntegrityError` (`23514`) при попытке вставить интент с отклонённым решением.
  - `bars_freshness`: последний `end_ts` по инструментам счёта и по всем барам, их возраст к моменту `generated_at`
    снапшота и флаг свежести `<= bars_stale_after_seconds` (`null` при отсутствии баров).
  - `telemetry`: последний `runtime_health_snapshot` из `audit_log` — latency `p50/p95/p99`, `duplicate_orders_total`
    из телеметрии (назван с суффиксом `_from_telemetry`, чтобы не путать с SQL), возраст снапшота, `telemetry_present` и
    `telemetry_fresh_at_eval` (порог подписан как параметр оформления отчёта `report_telemetry_stale_after_seconds`).
    Если снапшотов нет — все числа `null` и явное `note`, что они `null`, а **не `0`**.
  - Портфельный блок `nav_and_portfolio` встраивается целиком из публичного `get_portfolio` (NAV, серия unitized NAV,
    maxDD/Sharpe или причины их отсутствия, MCFTR, RUSFAR, TCA и `paper_criterion` с `CODE_READY_WAITING_LIVE_TIME`).
    Все числа `Decimal` проходят через `api_dict`/`api_safe` — в JSON остаются точными строками без потери точности.
- **Markdown** (`render_daily_report_markdown`): русские разделы с таблицами, все `None` форматируются как «н/д»
  (функция `_fmt` — в том числе при отсутствующих полях note/definition, чтобы на странице никогда не появлялось слово
  `"None"`), символ `|` внутри ячеек таблиц экранируется (`\|`). В Markdown явно подписано, что колонка циклов PnL до
  налогов/дивидендов, налоговые льготы ИИС не смешиваются с alpha, а `live_trading_enabled` выключен.
- **CLI `scripts/generate_paper_report.py`**: `--account-id` (обязателен), `--date YYYY-MM-DD` (по умолчанию вчерашний
  день в `--timezone`), `--timezone` (дефолт `Europe/Moscow`), `--out-dir` (дефолт `reports/daily`, тесты передают
  только `tmp_path`), `--database-url-env` (дефолт `DATABASE_URL`, проверка непустого значения с выходом `2`), имя файла
  `<date>_<safe_account_slug>.json` и `.md` — `safe_account_slug` пропускает только `[A-Za-z0-9_.-]` (никакого path
  traversal через `account_id`). Создаёт `out_dir` рекурсивно. Интеграционный тест запускал реальный скрипт подпроцессом
  с `cwd` во временном каталоге и проверял наличие ровно одного `.json` и одного `.md` в `tmp_path` и отсутствие записей
  в каталоге репозитория.

## 4. Исторический PIT-датасет Parquet/DuckDB (`data/dataset.py`)

### 4.1 Состав и PIT-фильтры выгрузки

- `export_pit_dataset(engine, out_dir, *, source, as_of, dev_start, dev_end, lockbox_start, lockbox_end, ...)` выполняет
  все 14 запросов (7 таблиц × 2 партиции) в одной транзакции `REPEATABLE READ READ ONLY`. Работает под ограниченной
  ролью приложения (`SELECT` достаточно — проверено под ролью с правами `moex_app`).
- Выгружаемые таблицы (ровно существующие в `0001_phase0_schema`):
  - `bars` — окно по `business_date = COALESCE(trade_session_date, (start_ts AT TIME ZONE 'UTC')::date)`, `available_ts <= as_of`,
    с присоединёнными `ticker`, `class_code`, `asset_type` и PIT-параметрами бара `lot_size_at_bar`/`tick_at_bar` через
    `LEFT JOIN LATERAL` (`h.valid_from <= b.start_ts < h.valid_to`, `h.available_ts <= as_of` и `<= b.end_ts`,
    `ORDER BY h.valid_from DESC, h.id DESC LIMIT 1` — последняя известная на момент бара версия параметров, без `1` вместо
    неизвестного лота: при отсутствии известного лота поле остаётся `NULL`, а потребитель обязан отказать явно).
    `include_mcftr_bars=True` включает бары индекса `MCFTR` в общую таблицу для бенчмарка (движок бэктеста пропускает
    инструменты вне своего словаря `instruments`, поэтому `MCFTR` не торгуется как бумага, но доступен для бенчмарка).
  - `price_adjustments` — по `ex_date` в окне и `available_ts <= as_of` (никакого `record_date - 1 день`; отдельный ряд
    от сырых цен для расчёта `TOTAL_RETURN`).
  - `corporate_actions` — по `COALESCE(ex_date, record_date, payment_date)` в окне и `available_ts <= as_of` (статус
    `ACTIVE`/`CANCELLED`/`ESTIMATED` сохраняется как в БД).
  - `macro_observations` — по `observation_date` в окне и `available_ts <= as_of` (с опциональным фильтром
    `macro_series_codes`, например `['RUSFAR']` — хранятся `value`, `unit`, `source` без подмены единиц).
  - `instrument_params_history` — все версии параметров, чей интервал `[valid_from, valid_to)` пересекается с окном
    партиции, и `available_ts <= as_of` (PIT лотности/шага цены на любую историческую дату окна, без потери старых версий).
  - `index_constituents_history` — все членства индекса с `[effective_from, effective_to)`, пересекающимся с окном, и
    `available_ts <= as_of` — **делистингованные бумаги включаются** (не фильтруются по списку сегодняшних тикеров;
    `available_ts` фиксирует, когда решение о составе стало известно, что исключает заглядывание в будущее по дате
    изменения индекса).
  - `instruments` — мастер-справочник инструментов (`instrument_uid`, `figi`, `ticker`, `class_code`, `exchange`, `isin`,
    `currency`, `asset_type`, `sector` и т.д.). В DDL `instruments` колонки `available_ts` **нет** — это явно задокументировано
    в спецификации таблицы (`requires_available_ts=False`), все остальные 6 выгружаемых таблиц обязаны иметь `available_ts`
    и проверяются на `<= as_of` по каждой строке.
- Защита от случайного перезаписывания: если `manifest.json` уже существует в `out_dir` и не передан `overwrite=True`,
  выгрузка отказывается с `DatasetError("DATASET_MANIFEST_EXISTS")`. При `overwrite=True` (только для одноразовых
  каталогов выгрузки) удаляются старые `*.parquet` строго внутри подкаталогов `dev/` и `lockbox/` этого `out_dir`.

### 4.2 Физические `dev/` и `lockbox/` и точность данных

- Файлы пишутся в физически разные каталоги `<out_dir>/dev/<table>.parquet` и `<out_dir>/lockbox/<table>.parquet`.
- Окна задаются полуинтервалами `[start_date, end_date)` и проверяются на строгую непересекаемость:
  `dev_window.end_date <= lockbox_window.start_date` (нарушение — `DatasetError("LOCKBOX_OVERLAP_WITH_DEV")` до записи
  или `ValueError` при валидации модели `DatasetManifest`).
- Перед записью каждая строка дополнительно проверяется в Python (`_row_passes_partition_checks`): для датных рядов
  `start_date <= business_date < end_date` и `available_ts <= as_of`; для интервальных — пересечение интервала с окном и
  `available_ts <= as_of`. Строка, попытавшаяся выйти за свою партию, вызывает `DatasetError` и не пишется.
  Результат: в `dev/bars.parquet` физически отсутствуют любые строки за даты lockbox — разделение не сводится к флагу
  внутри общего файла.
- Числовые `Decimal` пишутся в Parquet как **точные строки** (`decimal_encoding="string"`), а не `float64` — цены,
  коэффициенты корректировок и ставки не теряют точность. Метки `datetime` приводятся к UTC, даты — к `date`. Файлы
  пишутся атомарно: сначала `*.parquet.tmp`, затем `replace` в конечное имя (читатель не увидит полузаписанный файл).

### 4.3 `manifest.json`, `dataset_hash` и строгая проверка

- `DatasetManifest` (`extra="forbid"`, `frozen=True`) содержит `version=1`, `source` (строка источника: `"ISS"` только для
  реальных данных ISS, тестовые данные маркируются `"TEST_FIXTURE"`/`"SYNTHETIC"`), `as_of`, окна `dev_window` и
  `lockbox_window`, `decimal_encoding="string"`, список `files` (`PartitionTableInfo` с `partition`, `table`,
  `relative_path`, `row_count`, `file_sha256`, `rows_sha256`) и `dataset_hash`.
- `file_sha256` — SHA-256 точных байтов Parquet файла; `rows_sha256` — `canonical_sha256` по каноническому JSON всех
  строк после сериализации в ячейки Parquet (единый `_hash_cell` для `datetime`/`date`/`Decimal` применяется и при
  записи, и при чтении). Для пустой таблицы (`row_count == 0`) файл не создаётся (`file_sha256 = None`), а `rows_sha256`
  считается хешом пустого списка.
- `dataset_hash = manifest.compute_hash()` — `canonical_sha256` от `manifest.model_dump(mode="json", exclude={"dataset_hash"})`.
  Он детерминированно воспроизводится из любой JSON-формы записи дат (проверяется через пересчёт на поле модели), входит
  в `experiment_trials.dataset_hash` всех триалов и в `lockbox_openings.dataset_hash` и служит внешним криптографическим
  якорем неизменности набора данных.
- `verify_dataset_manifest(root)` выполняет многоуровневую проверку, не ограничиваясь проверкой одного хеша:
  1. Чтение и валидация `manifest.json` схемой `DatasetManifest` (`extra="forbid"` ловит посторонние поля); проверка
     `manifest.dataset_hash == manifest.compute_hash()` (`DATASET_MANIFEST_HASH_MISMATCH` при правке любого поля без
     пересчёта) и непересечение окон.
  2. Безопасность путей `_safe_part_file`: `relative_path` не абсолютный, без `..`, первая часть пути равна `partition`
     (`dev` или `lockbox`), resolved-путь обязан лежать внутри `root.resolve()` — иначе `DATASET_PATH_UNSAFE` /
     `DATASET_PATH_OUTSIDE_ROOT` (проверено тестом с пересчитанным `dataset_hash`).
  3. Согласованность пустых файлов (`row_count == 0` требует отсутствия файла и `file_sha256 is None`), наличие файла и
     совпадение пересчитанного `file_sha256` на диске (`DATASET_FILE_SHA_MISMATCH`).
  4. Чтение Parquet, сверка `row_count` (`DATASET_ROW_COUNT_MISMATCH`), пересчёт `rows_sha256` по фактическому содержимому
     (`DATASET_ROWS_HASH_MISMATCH`) и **повторная проверка каждой строки на PIT `available_ts <= as_of` и окно партиции**
     (`DATASET_PIT_OR_WINDOW_VIOLATION_ON_READ`). Тест специально строит файл, в который вшита дата из lockbox внутри
     `dev/bars.parquet` или `available_ts > as_of`, и пересчитывает все хеши правильно — проверка всё равно ловит такую
     подмену на этапе семантических ограничений окна и PIT.

### 4.4 DuckDB view-хелпер и оптимизация чтения Parquet

- `open_dataset_duckdb(root, allow_lockbox=False, database=":memory:")` сначала вызывает `verify_dataset_manifest(root)`
  (битый датасет не открывается вообще), затем подключается к DuckDB и регистрирует представления через Python-API
  `con.register(view_name, con.read_parquet(str(full)))` — **без** f-строк SQL (`S608` отсутствует, инъекции путей нет):
  - `dev/` файлы доступны под именами `<table>` (голое имя) и `dev__<table>`;
  - `lockbox/` файлы регистрируются **только** как `lockbox__<table>` и только при явном `allow_lockbox=True`;
  - голые имена `<table>` никогда не переназначаются на lockbox — при `allow_lockbox=True` `SELECT ... FROM bars` всё
    равно читает только `dev/` (проверено тестом).
  - Тест на дефолтной сессии проверяет, что запрос к `lockbox__bars` вызывает `duckdb.CatalogException`, а `count(*)` из
    `bars` в точности равен числу строк `dev` и ни одна цена `lockbox` в него не попадает. Интеграционный тест сравнивает
    `count(*)` в DuckDB с точным числом строк Parquet `dev` из манифеста.
- **Производительность чтения Arrow → Python (важная находка)**: в окружение не входит пакет `pytz`. В pyarrow 23 вызов
  `Table.to_pylist()` на каждую ячейку типа `timestamp[tz=UTC]` в C-коде пытается импортировать `pytz`, получает
  `ModuleNotFoundError` и лишь затем использует `zoneinfo` — на Windows каждый неуспешный импорт сканирует все каталоги
  `sys.path` через `nt.stat`. На 3000 datetime-ячеек одиночный `to_pylist()` занимал **3.5 с** (в много-колоночных
  таблицах датасета — **7.7 с** на один `verify_dataset_manifest` без профилировщика и до **40 с** в pytest с проверками).
  Написана собственная `_arrow_rows_to_pylist`: колонки `pa.types.is_timestamp` кастятся в `int64` (целые единицы эпохи в
  единицах шкалы Arrow `s`/`ms`/`us`/`ns`), переводятся в целое число микросекунд и складываются с `_EPOCH_UTC` через
  `timedelta(microseconds=...)` — точная целочисленная арифметика без плавающей точки и без единого вызова импорта. Остальные
  колонки читаются штатным `col.to_pylist()`. В результате полный прогон тестов пакета F ускорился с **217.4 с до 37.4 с**
  без добавления лишних зависимостей и без потери точности `Decimal`/микросекунд.
- В `pyproject.toml` добавлены запланированные ТЗ зависимости `pyarrow>=17,<24` (фактически установлено `23.0.1`) и
  `duckdb>=1.1,<2` (установлено `1.5.6`); `uv.lock` пересчитан и проверен `uv lock --check`. Установка выполнялась с
  системным хранилищем корневых сертификатов Windows (`UV_NATIVE_TLS=1`, полная проверка TLS включена — никакого
  отключения проверки сертификатов). Так как у `pyarrow` нет маркера `py.typed`, в `pyproject.toml` добавлен узкий
  `[[tool.mypy.overrides]] module = ["pyarrow.*"] ignore_missing_imports = true` — наши модули проходят полный
  `mypy` strict без единой ошибки.

## 5. Валидационный раннер `scripts/run_phase1_validation.py`

### 5.1 Допуск данных (`source == "ISS"`) и никаких подмен исторической валидации

- Первым делом выполняется `verify_dataset_manifest(dataset_dir)` (проверяются все хеши, PIT и разделение окон), затем
  проверяется `manifest.source == "ISS"`. Для любого другого значения выбрасывается `ValidationRunError(
  "DATASET_SOURCE_NOT_ISS")` **до** открытия транзакций на запись, регистрации хотя бы одного триала или создания файлов
  отчёта. CLI возвращает код `3` с сообщением `ОТКАЗ валидации: ... DATASET_SOURCE_NOT_ISS` в stderr.
- Тесты проверяют оба пути: на датасете `source="TEST_FIXTURE"` и `run_phase1_validation`, и CLI подпроцесс отклоняются,
  `phase1_validation.md` и `.json` не появляются в `out_dir`, SQL `count(*)` по `experiment_trials` для этого семейства
  остаётся равен `0`. Отдельный тест ветки `ISS` передаёт `source="ISS"` контролируемой временной выгрузке **только** для
  проверки механики ветки в изолированной тестовой папке `tmp_path` — он никогда не пишет в `reports/` репозитория и не
  выдаётся за историческую валидацию стратегии.
- **В репозитории сейчас намеренно нет файла `reports/phase1_validation.md`**: живой ISS HTTPS с этого хоста
  не проходит проверку TLS-сертификата (`curl` с включённой проверкой сертификата через системную цепочку Windows
  возвращает ошибку `SEC_E_UNTRUSTED_ROOT (0x80090325)` — не установлен доверенный корень цепочки MOEX на машине).
  Отключать проверку TLS (`-k`/`verify=False`) запрещено. Поэтому настоящий исторический датасет ISS и настоящий
  `reports/phase1_validation.md` по нему остаются внешним пунктом приёмки, требующим установки доверенного корня цепочки
  MOEX оператором по регламенту безопасности и выгрузки реальной истории (с `bars.source='ISS'`, историческим составом
  индекса и RUSFAR). Это прямо зафиксировано в `KNOWN_LIMITATIONS.md`.

### 5.2 Использование штатного движка, реестра триалов и метрик (не параллельный движок)

- Для каждого прогона вызывается существующая функция `backtest.runner.run_backtest(conn, ...)` — она использует
  `run_registered_experiment`:
  - `register_trial` вставляет строку `experiment_trials` со `status='RUNNING'`, `params` и `params_sha256`,
    `dataset_hash`, `split` (`IS`/`OOS`/`LOCKBOX`/`DEV`), `is_lockbox` (`CHECK ((split='LOCKBOX') = is_lockbox)`),
    `code_version` и `created_by` и **коммитит отдельно до начала вычислений**;
  - успешный прогон завершается `complete_trial` (`status='COMPLETED'`, `metrics`, `finished_at`, отдельный commit);
    при исключении в `compute` `fail_trial` записывает `status='FAILED'`, `failure_reason` (до 2000 символов) и
    `finished_at` отдельным коммитом и перебрасывает исключение (триггер `protect_experiment_trials_identity` запрещает
    менять идентичность/параметры уже записанного триала — можно закрыть только `RUNNING` статус в `COMPLETED`/`FAILED`).
  - `n_trials` в отчёте и DSR берётся **строго** `fetch_n_trials(conn, experiment_family)` — SQL
    `SELECT count(*) FROM experiment_trials WHERE experiment_family = %(family)s` **без** фильтра по статусу (все
    реальные запуски: и `COMPLETED`, и `FAILED`, и любые ручные/сеточные). Тест в реальной БД проверяет, что добавление
    намеренно упавшего `run_registered_experiment` увеличивает `n_trials` на `+1`, а незакрытых `RUNNING` после штатных
    прогонов в тесте не остаётся, и что `res1.n_trials == n_sql` и равен сумме числа IS и OOS `trial_id`.
- Движок — `StrategyBacktestEngine` с `RiskLimits` из `load_risk_limits(ROOT / "config" / "risk_limits.yaml")`
  (читается по абсолютному пути от расположения скрипта — независимо от текущего каталога запуска; `limits_sha256`
  записывается в JSON отчёта), `MatchingInstrumentContext` с дефолтным тарифом `investor_tariff` (`INVESTOR`), реальной
  комиссией за fill и impact моделью `matching.py`, `initial_cash_rub` (параметр симуляции бэктеста, по умолчанию
  `1 000 000` ₽ — не меняет `capital_rub=None` в `risk_limits.yaml`), `allow_simulated_l2_approvals=True` **только**
  как флаг симуляции внутри бэктест-движка (отражён явной строкой в Markdown отчёта).
- `code_version` никогда не выдумывается случайной строкой: явный `--code-version` → `MOEX_CODE_VERSION` → чтение файла
  `.git/HEAD` и ref/packed-refs без внешнего бинарника `git` → при отсутствии `.git` детерминированный SHA-256 канонического
  JSON всех хешей исходников `src/moex_agent/**/*.py`. Источник значения фиксируется в `code_version_source` JSON и MD
  (`git_head_ref_file` / `source_tree_sha256_fallback_not_git_sha` и т.д.), минимальная длина `>= 7` проверяется.

### 5.3 IS-сетка, purge + embargo walk-forward и защита от cherry-picking

- По датам `business_date` дневных баров торгуемого юниверсума строятся `LabelInterval` и список `available_timestamps`
  (минимальный `available_ts` дня). Функция `filter_dev_intervals` из `backtest/walkforward.py` пропускает только те
  индексы dev, у которых и `available_ts < lockbox_start_utc`, и `label_end + horizon <= lockbox_start_utc` — ни один
  dev-лейбл или его горизонт не пересекает начало lockbox. Если ни одна метка не прошла — `NO_DEV_LABELS_BEFORE_LOCKBOX`.
- Окна строятся функцией `purged_walk_forward_splits` (`train_size`, `validation_size` параметры CLI, по умолчанию 40 и 20
  дней; `horizon` по умолчанию 5 дней = горизонту `BaselineParams.horizon_trading_days`, `embargo >= horizon` проверяется
  явно до вызова и самой функцией — иначе `EMBARGO_BELOW_HORIZON`/`ValidationRunError`). Параметры `purge` и `embargo`,
  число дней и число фолдов записываются в отчёт. Если окна пусты — `WALK_FORWARD_NO_FOLDS` с указанием размеров (ни
  фиктивного OOS не синтезируется).
- IS запускается на purged/embargo train-днях первого окна (`w0.train_indices`) для `>= 2` различных параметрических наборов
  `BaselineParams` (по умолчанию 3 набора с разными `pullback_rsi_max`/`trend_sma_window`/`exit_sma_window`, каждый
  заранее валидируется `_strategy_from_params` до регистрации первого триала — невалидный набор отклоняется сразу).
  Результаты `IS` trials с `metrics.sharpe_periodic` записываются в `experiment_trials`, что даёт реестру дисперсию
  Sharpe для DSR (`_fetch_trial_sharpe_variance` требует `>= 2` значений — обеспечено сеткой `>= 2`).
- OOS запускается по валидационным окнам walk-forward (`split="OOS"`, отдельный триал на каждый фолд с `fold_index`,
  границами окна и числом purged `train_indices` в `params`) с **первичным набором параметров `param_grid[0]`** — индекс 0
  фиксирован заранее в коде и не выбирается по лучшему IS результату (исключение cherry-picking, явно указано в отчёте).
  Для окон фолда в движок подаются бары разгрева индикаторов до начала валидационного окна (`warmup_cal_days` от окон SMA
  и ATR), а сами доходности OOS извлекаются из `result.nav_points` функцией `_nav_returns_between` **только для дат `d1`
  внутри `[val_min_d, val_max_d]`** своего фолда (доходность от последней цены разгрева к первому дню фолда — легитимная
  дневная доходность первого дня OOS). Склеенные в хронологическом порядке фолдов доходности образуют единый `oos_returns`,
  а `maxDD OOS` считается на кривой единичного капитала из этих доходностей (`_max_dd_from_returns` через `max_drawdown`).
- Периодичность и безрисковая ставка Sharpe: `sharpe_ratio` на дневных доходностях RUB NAV с `risk_free_per_period = 0`
  (неаннуализированный — тот же конвенция и подпись, что в `backtest/runner.py` и `ValidationReportData`, в MD подписано
  «неаннуализированный, после издержек»). Доход кэша RUSFAR и бенчмарки выводятся отдельными полями и не подменяют rf в
  Sharpe скрытно.

### 5.4 PSR, DSR, MinTRL и честная обработка границ

- PSR — `psr_from_returns(oos_returns)` (моменты skew/kurt и реальный период `T` из выборки OOS, эталон `benchmark_sr = 0`),
  DSR — `deflated_sharpe_ratio_from_registry(conn, experiment_family, oos_returns)` (ожидаемый максимум Sharpe по
  дисперсии Sharpe триалов реестра с поправкой Эйлера–Маскарони и `n_trials` из SQL реестра, далее PSR против этого
  порога). Оба значения идут в штатный `build_validation_report` → `evaluate_quant_gate_metrics` с порогами из
  `config/quant_gate.yaml` (`oos_sharpe_min = 1.0`, `oos_is_ratio_min = 0.5`, `psr_min = 0.95`, `dsr_min = 0.95`,
  `is_sharpe_strictly_positive`).
- При `is_sharpe` из нулевой дисперсии IS доходностей (`MetricsInputError`) `is_sharpe` ставится `0` с явным флагом
  `is_sharpe_zero_var=True` — `evaluate_quant_gate_metrics` законно даёт `REJECTED` (`IS_SHARPE_NOT_POSITIVE`,
  `oos_is_ratio = None` без деления).
- **Граничный случай насыщения CDF (`PSR_PROBABILITY_BOUNDARY`)**: проектная функция `probabilistic_sharpe_ratio`
  вычисляет `Decimal(str(NormalDist().cdf(z)))` и требует строго `0 < probability < 1` (отвергает ровно `0` или `1`).
  В IEEE-754 `double` при большом `z` (например высоком ежедневном Sharpe на нескольких сотнях доходностей, `z > 8.3`)
  `cdf(z)` округляется до `1.0` (или `0.0` в нижнем хвосте), хотя истинная вероятность близка к 1 (или 0), но не равна
  ей математически. В этом случае раннер **не меняет знак и не ставит 0/1**, а ставит направленное внутреннее значение
  `0.999999999999999` (`1 - 1e-15`) при `sr_hat >= benchmark_sr` (строго ниже истинной вероятности, поэтому консервативно
  по отношению к прохождению верхнего порога) или `0.000000000000001` (`1e-15`) при отрицательном `z` (для порога
  `0.95` вердикт неизменен). Для DSR порог `benchmark_sr = _expected_maximum_sharpe(variance_trials, n_trials)`
  вычисляется теми же функциями реестра, чтобы определить сторону насыщения точно. Факты клампа и их флаги
  (`psr_clamped`/`dsr_clamped`) и объяснение явно пишутся в `psr_dsr_note` отчёта. Вердикт квант-гейта от такого клампа
  математически не меняется.
- Если PSR/DSR математически не определены не из-за IEEE-округления, а по сути (`ZERO_VARIANCE`, `RETURN_SAMPLE_INVALID`
  менее 2 доходностей, недостаточно дисперсии триалов и т.п.), раннер **не подсовывает вероятность `0.5`**: строится
  честный `ValidationReportData` с `verdict="REJECTED"`, `rule_codes=["OOS_PSR_DSR_UNCOMPUTABLE", ...]`, `psr=0`,
  `dsr=0`, `oos_is_ratio=None`, `n_trials=fetch_n_trials(...)`, а в JSON и MD фиксируется `psr_dsr_computed=false` и
  точный код причины `MetricsInputError`. Файл `phase1_validation.md` при этом **записывается** (честный `REJECTED`).
- MinTRL (`minimum_track_record_length` при `confidence=0.95` и `benchmark_sr=0`) вычисляется только если
  `psr_dsr_computed` и `oos_sharpe > 0` и моменты корректны; в остальных случаях возвращается `None` с явным текстом
  причины (`min_trl_note`).

### 5.5 Модель котировок баров и монотонные метки времени

Как и в paper replay (ADR-0012), из дневных баров датасета для работы движка строится производная котировка верхнего
уровня на `available_ts + 100 мс` (`stream_id = "dataset-derived-quote"`, узкий спред `max(tick/2, close*5 б.п.)` вокруг
`close`, достаточный объём bid/ask, `orderbook_consistent=True`, `session_profile=MAIN`). Это модель исполнения барного
бэктеста, а не реальная очередь стакана — подписано в отчёте.

Метки `mono_ns` в `_reindex_events` вычисляются как `int((event_ts - base_t).total_seconds() * 1e9) + idx` относительно
первого по времени события (и `ingest_seq` переназначается строго возрастающими целыми `1..N` после сортировки). Первый
вариант `mono_ns = idx * 1e6` вместе с прыжками `available_ts` на сутки развёл `VirtualClock` (`_advance_clock` двигает
монотонное время на величину дельты `available_ts` = сутки, тогда как `mono_ns` рос на миллисекунды) — `_quote_age_ms`
считал возраст котировки почти сутками и Risk Kernel выдавал вето `QUOTE_STALE` на все 63 решения. Реальный прогон
поймал этот дефект (0 fills, `veto_counts={"QUOTE_STALE": ...}`); после привязки `mono_ns` к реальному прошедшему времени
(тот же принцип, что в `run_paper_replay.py`) котировки перестали быть `QUOTE_STALE` и сделки реально исполнились.

### 5.6 Бенчмарки и отдельный налоговый блок

- В каждом окне (IS, OOS и lockbox при открытии) считаются:
  - `mcftr_return_bps` по PIT-барам `MCFTR` окна (`window_return_bps` от первого к последнему `close` доступных в окне
    баров, с указанием числа баров и базиса `mcftr_basis`); при отсутствии баров — `None`;
  - справочный денежный бенчмарк `rusfar_cash_yield` на `initial_cash_rub` свободного кэша по каждому календарному дню окна
    (ставки из `macro_observations` `series_code='RUSFAR'`; строки с единицами `PERCENT_ANNUAL`/`PERCENT`/`%` нормализуются
    к `PERCENT_ANNUAL`, любые другие единицы не приводятся силой и законно дают `available=False` в `rusfar_cash_yield`).
    `RusfarCashYieldResult` выводится целиком (`included_in_cash_ledger=False` виден в JSON) вместе с
    `reference_cash_rub` — пользователь видит, на какую сумму остатка считался этот справочный доход.

- Налоговый расчёт `_compute_taxes_for_result` использует `TaxEngine` из `execution/taxes.py` и правила
  `config/tax_rules.yaml` для обычного брокерского счёта налогового резидента (`TaxAccountSpec(is_iis=False)`), чтобы в
  одном прогоне база и налог агента не смешивались с ИИС:
  - события строятся из **реальных `result.fills`** бэктеста: `qty_shares = fill.qty_lots * lot_size` с лотностью из PIT
    `_lot_size_at` на `fill.trade_ts` (требует `available_ts <= trade_ts` и `<= as_of` — отсутствие истории лотности
    отклоняется `LOT_SIZE_PIT_MISSING`, а не `1`), `price_rub = fill.price`, `fee_rub = fill.commission_rub` (реальная
    комиссия из `matching.py`), `recognition_date = fill.settlement_date` (расчётная дата T+1);
  - отдельно ставится начальный `CashFlowTaxEvent` пополнения `initial_cash_rub` (не является налогооблагаемой сделкой и
    задаёт базу для XIRR);
  - результат даёт `total_agent_tax_rub`, `total_taxpayer_tax_after_loss_carryforward_rub`,
    `dividend_tax_assessed_total_rub`, `total_contribution_tax_benefit_rub` (`0` для брокерского счёта), посчитанный до
    налогов итоговый `final_nav_rub_pre_nk_tax` и оценку `tax_adjusted_final_nav_estimate_rub`, плюс `xirr_pre_nk_tax` и
    `xirr_after_tax_estimate` (в `None`, если корня нет, с `xirr_note`).
  - Для OOS фолдов приводится сумма независимых налогов по каждому фолду с явным текстом `basis`: межфолдовый перенос
    убытков между отдельными прогонами не применялся, и этот блок не выдаётся за единую декларацию склеенного OOS.
  - В MD и JSON прямо указано: Sharpe/PSR/DSR квант-гейта посчитаны **до налога НК РФ** (после комиссий и импакта), а
    налоги — отдельная оценка `TaxEngine`; вычеты на взнос ИИС в доходность не включены. Тесты пакета F проверили реальный
    расчёт `TaxEngine` на сделках 2025–2026 годов (непустые `events_processed`/`closed_lots_count`, валидные строки
    налогов) и отказ налогового движка на годах вне верифицированных шкал.

### 5.7 Одноразовое открытие lockbox (триггеры БД + проверка хеша)

- По умолчанию `include_lockbox=False`: раннер вообще не запускает backtest на `lockbox` барах и не создаёт ни строк
  `lockbox_windows`/`lockbox_openings`, ни триалов с `split='LOCKBOX'`. Интеграционный тест после полного IS/OOS прогона
  проверяет в БД: `lockbox_openings` = 0, триалов `is_lockbox=TRUE` = 0, `opened_at` окна не проставлено.
- При `include_lockbox=True`:
  1. В одной транзакции вставляется `lockbox_windows` `ON CONFLICT (experiment_family) DO NOTHING` с датами
     `start_date = lockbox_window.start_date` и `end_date = lockbox_window.end_date - 1 день` (перевод полуинтервала
     манифеста в закрытый диапазон дат БД). Длительность **6–12 месяцев** контролируется точным CHECK самой БД
     (`end_date >= (start_date + interval '6 months')::date` и `<= ... '12 months'`), никаких приблизительных
     «182 дней» (шесть календарных месяцев бывают 181–184 дня); при `CheckViolation` откат и явный
     `ValidationRunError("LOCKBOX_DB_CONSTRAINT_VIOLATION")`.
  2. Читается обратно строка окна: если существовавшие ранее даты окна отличаются от манифеста — `LOCKBOX_WINDOW_MISMATCH`
     (а триггер `protect_lockbox_window_immutability` сам запрещает менять даты и `frozen_at` после создания).
  3. Вставляется `lockbox_openings` `ON CONFLICT (experiment_family) DO NOTHING`: уникальный индекс на `experiment_family`
     допускает **ровно одну** запись открытия за всю жизнь. Триггер `mark_lockbox_opened` фиксирует `opened_at` окна, а
     триггер `protect_lockbox_window_immutability` запрещает его сброс или изменение (lockbox нельзя «сделать чистым»
     задним числом), а таблица `lockbox_openings` append-only (UPDATE/DELETE запрещены триггерами). Триггер
     `enforce_lockbox_opening_for_trials` физически не даст вставить триал `is_lockbox=TRUE` без записи в `lockbox_openings`.
  4. Сразу после `ON CONFLICT` читается строка `lockbox_openings` и сверяется её `dataset_hash` с `manifest.dataset_hash`:
     при несовпадении — `LOCKBOX_DATASET_HASH_CHANGED` и полный откат новых вставок. Повторный запуск на **том же**
     `dataset_hash` проходит без создания второй записи открытия (`lockbox_openings` остаётся `1` — проверено SQL тестом
     после двух запусков подряд).
  5. Lockbox backtest запускается через тот же `run_backtest(..., split="LOCKBOX")` с первичными параметрами IS/OOS
     (`role = "LOCKBOX_SINGLE_OPENING"`), триал получает `is_lockbox=TRUE` и проходит триггер БД. Его Sharpe (или `None`
     при вырожденной дисперсии), `max_drawdown`, `cash_drag_bps`, число fills и отдельный налоговый блок выводятся в
     `lockbox_metrics` и `lockbox_window` бенчмарков — **отдельно** от `verdict` квант-гейта `ValidationReportData`
     (который по-прежнему считается по IS/OOS, а в MD и JSON добавлена явная пометка, что чистый lockbox обязателен
     для решения о капитале и его метрики не подгоняли параметры).
- Тест пакета F на живом PostgreSQL проверил весь этот сценарий: `res1` без lockbox (`0` открытий), `res2` с lockbox
  (1 открытие, `lockbox_trial_id` выставлен, 1 lockbox-триал), повторный прогон с тем же датасетом (по-прежнему ровно 1
  строка `lockbox_openings` и `opened_at IS NOT NULL`), попытка открыть/оценить lockbox на другом `dataset_hash`
  (`as_of + 1 час` → другой хеш манифеста) — отказ `LOCKBOX_DATASET_HASH_CHANGED`.

## 6. Реальная проверка бэкапа и восстановления (`scripts/verify_backup_restore.py`)

### 6.1 Процедура без упрощений

`run_backup_restore_verification(admin_database_url, *, pg_bin_dir=None, expected_revision="0001_phase0_schema", ...)`:

1. Бинарники `pg_dump` и `pg_restore` ищутся сначала в явном `pg_bin_dir` / env `PG_BIN_DIR` (оба имени — с `.exe` и без),
   затем через `shutil.which` в `PATH`, а при их отсутствии — через запрос к серверу PostgreSQL
   `SELECT setting FROM pg_config WHERE name = 'BINDIR'` и повторный поиск в каталоге `bin` самого сервера. На Windows
   `BINDIR` может быть возвращён в коротком формате `8.3` (`INVEST~1/...`) — пути проверяются через `.is_file()` и
   `.resolve()`, что работает корректно. Тест удаляет `PG_BIN_DIR` из окружения и подтверждает, что автопоиск через
   `pg_config` находит рабочие бинарники сервера 16.15. Пути бинарников (`binary_paths`) записываются в результат.
2. Параметры подключения разбираются из DSN (`urlsplit`); пароль **никогда не передаётся в argv** и никогда не печатается:
   - для `pg_dump`/`pg_restore` пароль передаётся только через переменную окружения `PGPASSWORD` в `child_env`
     (если в URL пароля нет — `PGPASSWORD` удаляется из дочернего окружения), дополнительно `PGCLIENTENCODING=UTF8`;
   - `subprocess.run` вызывается со `shell=False`, списком аргументов с **абсолютным** путём бинарника (нет `S607`),
     `stdin=subprocess.DEVNULL` (утилиты никогда не блокируются ожиданием ввода пароля с терминала), `encoding="utf-8"`,
     жёсткими таймаутами `dump_timeout_s`/`restore_timeout_s` и перехватом `TimeoutExpired` в явный код ошибки
     (`PG_DUMP_TIMEOUT`/`PG_RESTORE_TIMEOUT`);
   - при ненулевом коде возврата текст ошибки берётся из конца stderr/stdout и маскируется `.replace(password, "***")`
     (`_mask`) — пароль не утекает даже если `pg_dump` напечатает строку подключения в ошибке. TLS-настройки DSN не
     отключаются и не меняются.
3. Дамп снимается в отдельную временную папку `tempfile.TemporaryDirectory` командой
   `pg_dump --format=custom --no-owner --file=<tmp>/backup.dump` (формат custom архива `-Fc`).
4. На том же кластере через psycopg `autocommit=True` создаётся чистая база с уникальным именем
   `moex_restore_verify_<10 hex>` (`sql.Identifier` с проверкой regex `^[a-z0-9_]{1,63}$`). База создаётся пустой — миграции
   в неё **не запускаются**, чтобы вся схема, триггеры, функции и ограничения восстановились исключительно из резервной копии.
5. Восстановление выполняется командой `pg_restore --no-owner --exit-on-error` с флагами подключения и позиционным путём
   файла дампа (`--exit-on-error` гарантирует остановку и ненулевой код при любой ошибке SQL восстановления, а не частичное
   тихое восстановление). Файл дампа передаётся именно позиционным аргументом в конце argv (проверено — без него
   `pg_restore` читал бы stdin).

### 6.2 Что сверяется на восстановленной БД

Восстановленная БД подключается отдельным psycopg соединением и сравнивается с исходной БД (на тех же живых подключениях
`autocommit=True`):

- `alembic_version.version_num` в исходной и восстановленной БД равен `expected_revision` (`0001_phase0_schema`) — иначе
  `ALEMBIC_REVISION_MISMATCH`.
- Полные списки публичных таблиц из `pg_tables WHERE schemaname='public'` и точный `COUNT(*)::bigint` **каждой** таблицы
  через `sql.Identifier` (`public_tables_compared` — 33+ таблиц) обязаны совпасть один в один (`TABLE_ROW_COUNT_MISMATCH`
  с перечнем отличающихся таблиц при любом расхождении).
- Точные суммы леджеров: `COUNT(*)` и `COALESCE(SUM(amount_rub), 0)` в `cash_ledger`, `COUNT(*)` и
  `COALESCE(SUM(qty_lots_delta), 0)` в `position_ledger` сравниваются как `Decimal` (`LEDGER_SUMS_MISMATCH` при любой
  копеечной или лотовой разнице).
- Аудит: читаются все строки `audit_log` восстановленной БД в порядке `audit_seq` (`occurred_at.isoformat()`, `actor`,
  `event_type`, `trace_id`, `payload`, `prev_hash`, `entry_hash`) и прогоняются через настоящую `verify_audit_chain`
  (`RESTORED_AUDIT_CHAIN_INVALID` при разрыве хеш-цепочки). Дополнительно сравниваются число строк аудита и head-хеш
  (`entry_hash` последней записи) с исходной БД (`AUDIT_HEAD_MISMATCH`).
- Триггеры append-only: счётчик `pg_trigger` с `tgname LIKE 'trg_append_only_%'` в восстановленной БД обязан быть `> 0`
  (`RESTORED_TRIGGERS_MISSING`) — копия не должна превращать неизменяемые журналы в редактируемые таблицы.

### 6.3 Уборка в `finally` (даже при ошибке проверки) и замеры времени

- В `finally` закрываются все открытые psycopg соединения к исходной и временной БД (обязательно до `DROP DATABASE`),
  затем через отдельное `autocommit=True` админ-соединение выполняется `DROP DATABASE IF EXISTS "<target_db>" WITH (FORCE)`
  и делается контрольный запрос `SELECT 1 FROM pg_database WHERE datname = %s` — результат записывается в поля
  `temp_db_dropped` и `temp_db_absent_in_pg_database` (если БД осталась видимой — выбрасывается `TEMP_DB_STILL_PRESENT`).
- Выход из `TemporaryDirectory` удаляет файл дампа, после чего проверяется `not Path(tmp_dir).exists()` и выставляется
  `dump_file_deleted=True` в результате.
- Измеряются реальные длительности `time.perf_counter()` фаз: `dump_seconds`, `create_db_seconds`, `restore_seconds`,
  `verify_seconds`, `total_seconds` (в секундах с 4 знаками). В тесте пакета F четыре полных цикла дамп+восстановление+
  сверка+удаление (включая намеренный сбой ревизии, реальный CLI подпроцесс и проверку цепочки на БД с сотнями баров и
  сотнями строк аудита) заняли около **5 с суммарно** — то есть один реальный цикл `pg_dump`/`pg_restore` на этом хосте
  идёт примерно **1–2 с**.
- Тест доказывает очистку не только на успехе: при вызове с `expected_revision="bogus_revision_000"` бросается
  `BackupVerifyError("ALEMBIC_REVISION_MISMATCH")`, но в `pg_database` запросом `WHERE datname LIKE 'moex_restore_verify_%'`
  находится **0** оставшихся проверочных БД. Тестируются и прямой вызов функции, и CLI `scripts/verify_backup_restore.py`
  подпроцессом с `--json-out` в `tmp_path` (код возврата `0`, валидный JSON с `temp_db_dropped=true`).

## 7. Измерение RTO/RPO холодного перезапуска (`scripts/measure_rto.py`)

### 7.1 Почему и как измеряется `local-process` на машине без Docker

На этой машине нет рабочего Linux Docker engine (нет WSL, служба `com.docker.service` должна оставаться `Stopped`).
Выдумывать «контейнерный RTO» или считать его измеренным нельзя. Поэтому:

- В отчёте жёстко различаются два режима (`mode` — Literal): `local_process_not_container` (честно: процессный краш и
  холодный старт процесса на хосте, не перезапуск контейнера) и `docker_compose_container_restart` (запускается только
  при явном `--mode docker-compose` на машине с Docker). Поле `requested_mode` также сохраняется.
- В режиме `local-process` скрипт делает полный изолированный эксперимент на живом PostgreSQL:
  1. Создаёт временную БД `moex_rto_<hex>` и отдельную роль приложения `moex_rtoapp_<hex>` с `LOGIN NOSUPERUSER NOCREATEDB
     NOCREATEROLE` и случайным паролем. Alembic `command.upgrade(cfg, "head")` выполняется на временную БД (URL передаётся
     через `os.environ["DATABASE_URL"]` внутри `try/finally` с точным восстановлением прежних значений env — `migrations/env.py`
     читает именно этот ключ, а роль грантов задаётся через `APP_DB_USER`).
  2. Сидирует базу **настоящими сервисными классами** под ролью приложения: `PostgresWalStore` (`save_signal_and_decision`,
     `commit_intent`, `record_event` по дугам `WAL_WRITTEN → SENT → ACKED`) и `PostgresLedgerStore` (`record_fill` с
     реальной комиссией) — создаются реальные `signals`, `risk_decisions`, `order_intents`, `orders`, `order_events`,
     `fills`, `position_ledger`, `cash_ledger`, `outbox_events` и записи хеш-цепочки `audit_log`. Тикер каждого сида
     уникален (первоначальный фиксированный тикер `RTO` упирался в `UNIQUE(ticker, class_code)` при втором сиде — поймано
     тестом и исправлено на случайный уникальный тикер).
  3. Запускает реальный дочерний процесс uvicorn точно с командой Dockerfile: `python -m uvicorn
     moex_agent.api.main:create_app --factory --host 127.0.0.1 --port <свободный loopback порт> --workers 1`
     (на этом хосте `moex_agent.api.main` предоставляет фабрику `create_app`, а не глобальный `app` — первая попытка
     `moex_agent.api.main:app` честно вернула `exit=3` и была исправлена по `Dockerfile` с проверкой флага `--factory`).
     Дочерний процесс получает `DATABASE_URL` ограниченной `NOSUPERUSER` роли, случайный `API_TOKEN` через env (никогда
     в argv), `APP_DB_USER` этой роли, `TRADING_ENV=paper`, `LIVE_TRADING_ACK=false`, `PYTHONPATH` на `<repo>/src` и
     работает с `cwd` во временном каталоге без `.env` (файл `.env` репозитория в него не подмешивается). На Windows
     передаётся `CREATE_NO_WINDOW`, чтобы не мигало консольное окно. `stdout/stderr` пишутся во временный лог-файл.
  4. Ждёт `GET /readyz` (`httpx.Client` с `trust_env=False`, чтобы системный прокси не перехватывал loopback, таймаут
     опроса 2 с, шаг опроса 50 мс) до HTTP 200 и `status == "ready"` (проверяется ревизия схемы и `kill_switch` синглтон).
     Засекает `initial_cold_start_seconds` первого холодного старта. Проверяет read-only эндпоинты `/healthz` и
     защищённый `X-API-Key` маршрут `/internal/v1/analytics/context` (`200` и `live_trading_enabled == False`).
  5. **Прямо перед падением** коммитит ещё один полный цикл ордера с fill (`synchronous_commit=on` на каждой транзакции
     WAL/леджера), вставляет дополнительную проверочную проводку `CASH_DEPOSIT` в `cash_ledger` и переводит `kill_switch`
     в `HALT_NEW` (`TECH_STREAM_STALE` + запись `kill_switch_events`). Затем снимает полный baseline в БД
     (`_capture_baseline` свежим psycopg соединением): счётчики **всех** публичных таблиц, точные суммы `cash_ledger` и
     `position_ledger`, максимальный `audit_seq` и его `entry_hash` (head хеш-цепочки), `kill_switch.mode` и `alembic_version`.
  6. Делает **жёсткое убийство** процесса `p1.kill()` (`TerminateProcess` на Windows — не мягкий shutdown, а крах) и
     ждёт `p1.wait(timeout=15)` до подтверждения смерти процесса. Засекает `t_crash_begin` до `kill()` и сразу поднимает
     **новый холодный процесс** `p2` той же команды на том же порту и той же БД.
  7. **RTO** измеряется как wall time `time.perf_counter()` от начала убийства (`t_crash_begin`) до момента первого
     ответа `/readyz` со `status == "ready"` у нового процесса. В это время входит само завершение старого процесса, полный
     запуск интерпретатора Python и импортов приложения, создание FastAPI app и пула SQLAlchemy и первое успешное
     обращение `readyz` к PostgreSQL.

### 7.2 Критерии приёмки RTO/RPO и уборка

После `readyz` на новом процессе вычисляются и проверяются (`_assert_rto_result_passes` — при любом нарушении скрипт
бросает `RtoMeasurementError("RTO_ACCEPTANCE_CHECKS_FAILED")` и CLI возвращает `1`, а не отдаёт «успешный» отчёт):

- `within_rto_target` (`rto_seconds < rto_limit_seconds`, лимит по умолчанию `300.0` с — RTO `< 5 мин` из ТЗ).
- **RPO**: `rpo_lost_rows = sum(max(0, baseline_count - after_count))` по всем таблицам — обязан быть `0`. Дополнительно
  проверяются точные разности сумм кассы (`cash_sum_delta_rub == "0"`) и сумм позиций (`position_sum_delta_lots == "0"`).
  Все строки, закоммиченные за мгновения до `kill()` с `synchronous_commit=on`, обязаны присутствовать после холодного
  старта.
- **Ноль дублей и никакой «отправки заново» от рестарта**: `duplicates_created` складывается из положительных приращений
  количества `orders`, `fills` и `order_intents` (сам рестарт не создал ни одного нового ордера, интента или сделки) и
  числа дублей пар `(account_id, trade_id)` в `fills` (отдельный SQL `GROUP BY ... HAVING count(*) > 1` →
  `duplicate_trade_id_rows == 0`).
- **Аудит и схема**: `entry_hash` строки `audit_log` с `audit_seq == before.audit_max_seq` после рестарта побайтно равен
  исходному head-хешу (`audit_prefix_intact == True` — прежняя цепочка не переписана), полная `verify_audit_chain` по
  всей таблице после рестарта проходит (`audit_chain_valid_after_restart == True`), `alembic_version` остался
  `0001_phase0_schema`.
- **Персистентность kill-switch**: `kill_switch_after_restart == kill_switch_before` (`HALT_NEW` не сбрасывается рестартом
  — `kill_switch_preserved_across_restart == True`, и в ответе `/readyz` поле `kill_switch_mode` тоже `HALT_NEW`).
- **Read-only работоспособность**: `/healthz` и защищённый `/internal/v1/analytics/context` отвечают `200`,
  `live_trading_enabled_after_restart == False` (приложение не имеет включённого живого торгового контура и не отправляет
  брокерских заявок после восстановления — `0` повторных сетевых отправок).
- **Уборка в `finally`**: останавливаются все запущенные `Popen` процессы (`terminate` с таймаутом и fallback `kill`),
  проверяется `poll() is not None` у всех (`child_processes_all_stopped=True`), закрываются файловые дескрипторы логов
  **до** удаления каталога (на Windows `rmtree` по открытому файлу лога даёт `WinError 32` — порядок уборки это учитывает),
  освобождается `seed_engine`, удаляется временная БД `DROP DATABASE ... WITH (FORCE)` (проверяется отсутствие в
  `pg_database` — `temp_db_absent_after_cleanup=True`) и удаляется созданная роль (`DROP ROLE IF EXISTS`), удаляется
  временный рабочий каталог. Тест дополнительно проверяет после двух вызовов (функция + CLI), что в кластере осталось
  **0** БД `moex_rto_%` и **0** ролей `moex_rtoapp_%`.

**Измеренные значения на временном PostgreSQL 16.15 (Windows, `synchronous_commit=on`)**:
- `rto_seconds` (холодный перезапуск после `kill()`) — **1.83–2.07 с** в обычных прогонах (в прогоне при фоновой нагрузке
  зафиксировано **4.88 с** — во всех случаях менее **5 с** при целевом лимите **300 с**);
- первичный холодный старт процесса `initial_cold_start_seconds` — **~1.93–3.04 с**;
- `rpo_lost_rows = 0`, `duplicates_created = 0`, `duplicate_trade_id_rows = 0`, `orders_delta = 0`, `fills_delta = 0`;
  `HALT_NEW` и вся цепочка аудита сохранены. Это честный процессный RTO/RPO на живом PostgreSQL с дисковым WAL; он **не**
  заменяет контейнерный `docker compose restart` RTO.

### 7.3 Режим `docker-compose` — реализован и фактически прогнан на Linux VPS (2026-12-26)

`--mode docker-compose` (`_run_docker_compose_mode`) рассчитан на Linux-хост с рабочим Docker engine и уже запущенным
стеком `docker-compose.yml`:
- Использует переданный `existing_database_url` (DSN базы стека) только для чтения baseline и контрольных сумм — **не**
  создаёт таблиц, не меняет `kill_switch` и не вставляет тестовых ордеров в рабочую базу.
- Выполняет реальный `docker compose -f <compose_file> restart <compose_service>` (дефолт сервиса `app` из
  `docker-compose.yml`) с `cwd = <каталог compose_file>`, `shell=False` и таймаутом, засекает время от начала restart до
  `readyz` `ready` по `--base-url`.
- Проверяет те же критерии `rpo_lost_rows == 0`, `duplicates_created == 0` (неизменность счётчиков `orders`/`fills`/
  `order_intents` от самого рестарта), неизменность сумм леджеров и `kill_switch`, полную `verify_audit_chain` и
  сохранность префикса по `audit_seq`, ревизию схемы и read-only эндпоинты (`/healthz` и защищённый `/context` с `X-API-Key`).
- Поле результата — `mode = "docker_compose_container_restart"`.

**Два дефекта, найденных и исправленных перед живым прогоном на настоящем compose (2026-12-26):**
1. Прежний `run_rto_measurement` генерировал случайный `api_token = secrets.token_urlsafe(32)` и для режима `docker-compose`:
   после рестарта `_check_read_endpoints` шёл с этим случайным `X-API-Key` в `/internal/v1/analytics/context`, получал `401`
   от настоящего compose-сервиса (у которого `API_TOKEN` свой) и гарантированно падал в `_assert_rto_result_passes` с
   `RTO_ACCEPTANCE_CHECKS_FAILED (post-restart read endpoints/live flag failed)`. Исправлено: для `docker-compose` берётся
   реальный `API_TOKEN` из `os.environ` (контракт скрипта «секреты только через env»); при пустом `API_TOKEN` выбрасывается
   `RtoMeasurementError("API_TOKEN_REQUIRED_FOR_DOCKER_COMPOSE", ...)` до всякого рестарта. Для `local-process` случайный
   токен сохранён — там скрипт сам поднимает uvicorn с этим токеном в env.
2. `_run_docker_compose_mode` вызывал `docker compose -f <compose_file> ...` с `cwd = ROOT` (каталог скрипта `/app` в
   контейнере): если `docker-compose.yml` лежит в другом каталоге (на VPS — `/opt/investing/docker-compose.yml`), Compose
   искал `.env` не там и падал на `POSTGRES_PASSWORD`/`APP_DB_PASSWORD` interpolation либо не читал `.env` (в нашем прогоне
   также вскрылась проверка прав `.env` `0600 root` при запуске от `uid=10001`). Исправлено: `compose_path` приводится через
   `.resolve()`, а `docker compose` запускается с `cwd = str(compose_path.parent)` — `.env` всегда читается рядом с
   `docker-compose.yml`.

Регрессионные unit-тесты `tests/scripts/test_measure_rto_compose.py` (3 теста, без Docker и БД, зелёные, `ruff`/`mypy` чисты):
- `run_rto_measurement(mode="docker-compose")` передаёт в `_run_docker_compose_mode` ровно токен из env `API_TOKEN`, а не случайный;
- без `API_TOKEN` в env выбрасывается `RtoMeasurementError` с `code == "API_TOKEN_REQUIRED_FOR_DOCKER_COMPOSE"` (без вызова docker);
- `_run_docker_compose_mode` вызывает `docker compose -f ... restart <service>` с `cwd == compose_file.parent.resolve()` и
  проверяет `/context` ровно с переданным реальным `api_token` (`_check_read_endpoints` получает его без подмены), все критерии
  `_assert_rto_result_passes` проходят.

**Фактический живой результат на VPS в Yandex Cloud (Ubuntu 24.04.5 LTS, Docker Engine 29.1.3, Docker Compose v2.40.3, стек `/opt/investing`):**
- Запуск из одноразового операторского контейнера `investing-app` с `--user 0:0` (для чтения `.env` `0600 root` и доступа к
  `docker.sock`), подключённого к сети `investing_default`, со статическим `docker` из `docker:cli` и плагином хоста
  `/usr/libexec/docker/cli-plugins/docker-compose`, смонтированными read-only только на время измерения; после выхода
  временные файлы и каталоги удалены. Параметры: `--mode docker-compose --compose-file /opt/investing/docker-compose.yml
  --existing-database-url-env EXISTING_DATABASE_URL --base-url http://app:8000 --rto-limit-seconds 300` (в `env` переданы
  настоящие `API_TOKEN` и `EXISTING_DATABASE_URL` к `db:5432/moex` через `--env-file` `0600`, значения секретов в argv не попадали).
- **`RTO_EXIT_CODE = 0`**, `mode = "docker_compose_container_restart"`, **`rto_seconds = 2.2753`** (`rto_limit_seconds = 300.0`,
  `within_rto_target = true`), **`rpo_lost_rows = 0`**, **`duplicates_created = 0`**, `orders_delta_after_restart = 0`,
  `fills_delta_after_restart = 0`, `cash_sum_delta_rub = "0.000000"`, `position_sum_delta_lots = "0"`,
  `audit_prefix_intact = true`, `audit_chain_valid_after_restart = true` (полная `verify_audit_chain` на основной БД `moex`
  после рестарта), `kill_switch_before = "NORMAL"`, `kill_switch_after_restart = "NORMAL"`
  (`kill_switch_preserved_across_restart = true`), `schema_revision_after_restart = "0001_phase0_schema"`,
  `post_restart_read_endpoints_ok = true`, `live_trading_enabled_after_restart = false`, `child_processes_all_stopped = true`,
  `temp_db_created = false`. Сразу после измерения `docker compose ps` и `/readyz` подтвердили работающий стек и
  `{"status":"ready","schema_revision":"0001_phase0_schema","kill_switch_mode":"NORMAL"}`.
- Это честно измеренный рестарт контейнера API `app` через `docker compose restart` (не процессный `local-process` и не холодный
  рестарт всего кластера ОС+VPS с пустым томом — для последнего отдельно нужен прогон runbook B5 с реальным восстановлением
  из `pg_dump`/`pg_restore` бэкапа на чистой ВМ).

### 7.4 WAL-архивация, PITR и ежедневные проверяемые бэкапы на VPS (добавлено 2026-12-26)

Архитектурное решение эксплуатации бэкапов на одном VPS с PostgreSQL 16 в Docker Compose:
- `archive_mode=on`, `archive_timeout=5min` и атомарный сжатый `archive_command` (`test ! -f /wal_archive/%f.gz && gzip -c %p > /wal_archive/.%f.gz.tmp && mv ...`)
  в серверном `docker-compose.yml` (`db`), bind-mount архива вне тома `pgdata` (`/opt/backups/moex/wal:/wal_archive`). Сжатие обязательно: без него пустые 16 МБ сегменты каждые 5 минут дали бы ~4,6 ГБ/сутки (проверено замером `21` файл = `257 МБ` за <30 минут; после gzip-перепаковки с проверкой SHA-256 распакованных байтов каталог сократился до `6.1 МБ`).
- **Физические базовые бэкапы** снимаются в **plain-формате `-Fp`** с `-X stream` и `--checkpoint=fast` через локальный Unix-сокет
  внутри `db` (штатный `local replication all trust` в `pg_hba.conf` образа — без открытия TCP-репликации и без пароля по сети).
  Plain-формат выбран, чтобы обязательная проверка `pg_verifybackup` (SHA-256 манифеста и `pg_waldump`) выполнялась напрямую без
  предварительного `tar -x` (для `-Ft` `pg_verifybackup` требует распакованного каталога — подтверждено опытом). Ротация — 3 базы и
  7 дней WAL только после успешного бэкапа и `pg_verifybackup`; недостроенный каталог удаляется `trap` и ротацию не запускает.
- **Логические бэкапы** (`pg_dump -Fc`) делаются не «в папку для галочки», а с ежедневным реальным `pg_restore --exit-on-error` во
  временную изолированную БД, сверкой ревизии/счётчиков/сумм кассы и лотов и полной `verify_audit_chain` во временной БД, затем
  удалением временной БД с проверкой отсутствия в `pg_database` и ротацией 30 дампов (`KEEP_DUMPS=30` по умолчанию).
- **PITR** проверяется только воспроизводимым изолированным испытанием (`scripts/ops/pitr_drill.sh`) в отдельной тестовой БД и
  временном контейнере `--network=none` (Unix-сокет, `/wal_archive` `:ro`) — рабочий том `pgdata` и бизнес-таблицы не перезаписываются.
  Фактические результаты первого прогона на VPS (26.12.2026): логический цикл `ok=true` (дамп `0.307 s`, restore `1.149 s`, 148 строк
  аудита валидны), базовый бэкап `ok=true` с `pg_verifybackup`, PITR до `T_target = 2026-12-26 12:53:20.162678+00` завершился `promote`
  (`pg_is_in_recovery() = false`) с метками `IN_BASE,BEFORE_TARGET` (`AFTER_TARGET` отсутствует), уборка `0` остатков: `13.493 s` в первом прогоне и **`9.508 s` в финальном контрольном прогоне на gzip WAL-архиве** (`T_target = 2026-12-26 13:16:49.627982+00`, `failed_count = 0`, `rc = 0`, `ok = true`). Дополнительно настроена и проверена автоматическая копия проверенных логических дампов на ПК оператора (задача Планировщика Windows `MoexVPSBackupPull` каждые 2 часа с `StartWhenAvailable` и проверкой SHA-256, скрипт `scripts/ops/pull_backups_to_windows.ps1` — реальный вызов из планировщика завершился `LastTaskResult = 0`).
- Ежедневный `cron` на VPS: календарь `23:35` МСК, логический дамп с проверкой restore `00:10` МСК, физический бэкап `00:30` МСК.
- Скрипты `scripts/ops/*.sh` хранятся в Git (bash, LF; `bash -n` пройден, SHA-256 на VPS совпадают с локальными) и не являются
  `.py`-модулями, поэтому итоговый штатный DoD `925 passed` и unit `770 passed` на них не зависят и не требуют пересчёта.
- **Остаётся открытым:** хранение копий бэкапов на **другом физическом носителе вне этой ВМ** (сейчас `/opt/backups/moex` на том же
  диске, что и БД) и полный холодный перенос/восстановление на новой чистой ВМ из `git clone` с `git_sha` (runbook B5, раздел C.3/C.4).

## 8. Итог проверок пакетов E и F

- **Пакет E**: `tests/analytics/test_daily_report_math.py` (8 чистых unit-тестов математики `risk_halt_minutes`,
  полуинтервалов, полуночи и форматирования Markdown) и `tests/db/test_package_e_services.py` (интеграционные тесты
  Telegram L2 на живой БД с настоящим `EmsController`, whitelist/hash/expiry/риск-блоками, `MockTransport` HTTP-клиента,
  watchdog чистых границ и БД с алертом/идемпотентностью/`session_intervals`, а также SQL и реальных CLI ежедневного
  отчёта и watchdog) — зелёные вместе с регрессиями пакетов A–C (`54 passed` в объединённом прогоне) и в общем DoD.
- **Пакет F**: `tests/data/test_dataset_unit.py` (офлайн unit-тесты манифеста, SHA-256, подмен байтов/JSON, path traversal
  и физической изоляции lockbox в DuckDB) и `tests/db/test_package_f_integration.py` (PIT-экспорт 7 таблиц под ролью
  `moex_app` с отсечением будущих `available_ts` и включением делистингованных, отказ не-ISS без единой записи/файла,
  ветка ISS в `tmp_path` с реальными триалами/PSR/DSR/налогами/RUSFAR/MCFTR и одноразовым lockbox, настоящий
  `pg_dump`/`pg_restore` с проверкой цепочки и уборкой при сбое, настоящий холодный перезапуск процесса после `kill()` с
  измеренным RTO) — **10 passed за 37.4 с** (после оптимизации `_arrow_rows_to_pylist`). Итоговые точные цифры полного
  `scripts/verify_phase0_dod.py` и очистки среды зафиксированы в `KNOWN_LIMITATIONS.md` и `README.md`.
