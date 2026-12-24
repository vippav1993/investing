# ADR-0003 — Время, point-in-time доступность, replay по `ingest_seq` и детерминизм

- Статус: Принято (Фаза 0, 2026-12-24)
- Контекст: §1 (календарь, T+1, два ряда цен, разломы рынка), §3 (время, point-in-time, replay) и §8 (aware UTC,
  monotonic для длительностей, chrony) ТЗ v2. Нарушение этих правил создаёт несуществующую доходность
  (look-ahead) и делает backtest невоспроизводимым относительно paper/live.

## Решение

### 1. Пять временных полей события + идентификатор потока

Все рыночные и биржевые события шины (`EventMeta` в `core/messages.py`) и таблицы событий БД содержат:

- `event_ts` (`TIMESTAMPTZ`, **nullable**) — время источника (биржи/сообщения), когда известно; если источник
  его не сообщил или поле не применимо — `NULL`, а не догадка `recv_ts`. Проверено `QuoteEvent(event_ts=None)`
  в тестах. Комментарий в БД и схема допускают `NULL` (`order_events.event_ts TIMESTAMPTZ`).
- `recv_ts` (`TIMESTAMPTZ NOT NULL`, `UtcDatetime` в Pydantic — проверка `utcoffset() == timedelta(0)`) — время
  фактического получения нами от источника в UTC. Время в локальной зоне источника (например ISS `SYSTIME`
  вида `'2026-12-24 16:42:19'` без таймзоны — `verified` в fixture `sber_tqbr_securities.json`) переводится в
  aware через `ZoneInfo("Europe/Moscow")` (с учётом исторического правила перехода часового пояса `zoneinfo`,
  без фиксированного `+03:00` хардкода для старых дат — MSK зона задаётся через `zoneinfo.ZoneInfo`).
- `mono_ns` (`BIGINT >= 0`) — значение `time.monotonic_ns()` на момент получения нами; используется для всех
  длительностей, `quote_age` и TTL сессионных/сетевых ожиданий.
- `source_seq` (`BIGINT NULL`, nullable) — номер последовательности источника **в рамках канала/соединения**
  (`stream_id` обязательный рядом: строка-идентификатор подписки/соединения/потока). **Глобального sequence
  всей биржи нет.** Пропуск `source_seq` внутри одного `stream_id` — сигнал разрыва/дыры потока → фиксация
  `gap/resync` (для стримов брокера — переподключение и **полный reconcile до разрешения новых входов**, §6/§7;
  `source_seq` разных `stream_id` никогда не сравниваются между собой).
- `ingest_seq` (`BIGINT` sequence PostgreSQL `GENERATED ALWAYS AS IDENTITY UNIQUE`) — порядковый номер
  поступления события в наш журнал БД. Таблицы `order_events`, `fills`, `cash_ledger` имеют `ingest_seq`
  `BIGINT GENERATED ALWAYS AS IDENTITY NOT NULL UNIQUE`. Для сырого потока рыночных событий (поток котировок
  Фазы 1) DDL событий рынка/дедуп хранится в append-only журнале с тем же `ingest_seq` и фиксированным
  `stream_id`/`source_seq` (таблица журнала рыночного потока `market_events` добавляется миграцией Фазы 1
  вместе с MarketData Gateway — в Фазе 0 готовы `EventMeta` контракт шины и `bars`/`order_events`).
- Время записи в БД (`ingested_at TIMESTAMPTZ DEFAULT now()`) хранится отдельно от `recv_ts` и не используется
  как замена `recv_ts` при расчёте задержки получения (разрыв между `recv_ts` в памяти и коммитом — техническая
  задержка записи, а не задержка доставки котировки).

Правило часов: только aware UTC (`TIMESTAMPTZ` в PostgreSQL возвращает aware datetime; в DDL включён
`timezone=UTC` у сервера Postgres — проверено в команде `postgres -c timezone=UTC` и миграциями). Naive
`datetime` отвергается Pydantic (`AwareDatetime` в `Signal`, `UtcDatetime` в сообщениях) и проверяется в
функциях домена (`ensure_utc`, `quote_age_ms`, `bar_available_for_decision`, `signal_not_expired`, `approvals`).

### 2. Monotonic часы против скачков wall clock и TTL

- Любая длительность (`quote_age`, `valid_until` проверка в живом OMS через оставшийся интервал, таймауты
  in-flight RPC, cooldown kill-switch, token-bucket пополнение) измеряется по `ClockPort.monotonic_ns()` или
  разностям моментов `now` с защитой от NTP-скачка для межсессионных интервалов.
- `quote_age_ms(quote_mono_ns, clock)` вычисляет `(clock.monotonic_ns() - quote_mono_ns) // 1_000_000` с
  нижней границей `0`. Тест `test_virtual_clock_monotonic_independence_from_wall_jumps` прыгает wall clock на
  `+5 часов` и `-10 часов` — возраст котировки по `quote_age_ms` **не меняется**, пока не прошло монотонное
  время. Это прямо закрывает сценарий chaos №6 §8 (монотонные таймауты целы при скачке wall clock).
- При этом TTL сигнала (`now < valid_until`) и право сравнения дат публикации документов с UTC-точкой проверяются
  по `ClockPort.now()` (UTC); контроль `ntp_max_offset_ms` (дефолт `100 мс` в YAML `risk_limits.yaml`) на
  хосте с chrony отслеживает сдвиг часов хоста (сервис проверки `chronyc` в Фазе 1 → триггер
  `TECH_CLOCK_NTP_JUMP` в kill-switch, `HALT_NEW` — уже поддержан в `TECH_HALT_TRIGGERS` и покрыт тестом).

### 3. Replay строго в порядке фактического поступления `ingest_seq`

- Порядок событий при replay — **по возрастанию `ingest_seq`** (порядок, в котором события реально поступили в
  нашу систему), на виртуальном `ClockPort` (`VirtualClock` с временем, выставляемым в `recv_ts` текущего
  воспроизводимого события по мере его доставки). Сортировать события по `event_ts` **запрещено**:
  задержанный сетью пакет мог быть сформирован биржей раньше (`event_ts` старый), но прийти к нам только
  сейчас; сортировка по `event_ts` «вернёт» его в прошлое и покажет стратегии информацию раньше `recv_ts`
  (классический packet-arrival look-ahead).
- Код принуждения уже реализован и протестирован (`backtest/replay_order.py`): `replay_order_key` возвращает
  только `ingest_seq` (при `None` бросает `INGEST_SEQ_MISSING`), а `validate_ingest_seq_strictly_increasing`
  проверяет строгий рост `seq > prev` и бросает `INGEST_SEQ_NOT_MONOTONIC` на переставленном потоке (тест
  на примере `[10, 3, 11]`). Любой поток, отсортированный по `event_ts` и нарушивший порядок фактического
  прибытия, падает с ошибкой вместо тихого неверного прогона.
- Время внутри одного пакета событий, обработанного атомарно в батче при записи, сохраняет порядок вставки
  (`ingest_seq`). Сервис-владелец записи в `ingest_seq` в горячем контуре один (MarketData Gateway пишет события
  последовательно одним писателем с `synchronous_commit` до подачи в `asyncio.Queue`), поэтому `ingest_seq`
  отражает реальный порядок подачи в движок без гонок транзакций. Для параллельных потоков брокера/ISS порядок
  мерджа определяется порядком их поступления в Gateway (`recv_ts`/`mono_ns` фиксируются при чтении из сокета
  до enqueue), а при replay они подаются в том же порядке слияния, что записан в `ingest_seq`.
- Кассеты ответов внешних сервисов (ISS HTTP, HTTP документов, ответы LLM при replay, чтения брокера) хранятся в
  таблице `response_cassettes` (`cassette_set`, `kind`, `request_key_hash`, `response_body BYTEA` — точные
  байты ответа, `response_status`, `response_content_type`, `recorded_at`). Канонический ключ запроса хешируется
  без секретов, а в `request_meta` DB CHECK запрещает наличие ключей `Authorization`/`authorization`/`token`/
  `password` — токены не попадают в кассеты и Git/дампы. На повторе запроса в replay с тем же
  `(cassette_set, kind, request_key_hash)` возвращается сохранённая кассета, сеть не вызывается; отсутствие
  кассеты — явный `REPLAY_CASSETTE_MISS` (запрет незаписанного живого обращения внутри replay).

### 4. Детерминизм повторного replay (`identical RiskDecision and OrderIntent`)

Требование §3: повторный replay на том же `git_sha` даёт **идентичные `RiskDecision` и `OrderIntent`**. Для
этого недостаточно использовать одинаковые цены — недетерминированными были бы `uuid4()` и `datetime.now()`:

1. В режимах `backtest`/`replay` все идентификаторы сообщений вычисляются детерминированно **UUIDv5**
   от фиксированного пространства имён стратегии/сессии и канонического ключа причины:
   `signal_id = uuid5(NS_STRATEGY, f"{git_sha}:{strategy_id}:{instrument_uid}:{ingest_seq_trigger}")`,
   `decision_id = uuid5(NS_RISK, str(signal_id))`, `intent_id = uuid5(NS_OMS, str(decision_id))`,
   `idempotency_key = uuid5(NS_IDEMPOTENCY, str(intent_id) + ":attempt:" + str(retry_seq))`.
   В живом режиме (`paper`/`live` реальное время) `signal_id`/`intent_id` — новые `uuid4` на новое намерение
   (при сетевом повторе по решению reconcile — `idempotency_key` валидированный UUID строго через `ids.py`).
   `code_version` = точный `git_sha` коммита (длина ≥ 7 — `Field(min_length=7)` в `Signal`, проверяется тестом).
2. В домене запрещены вызовы глобального `random`/`uuid4` в `strategies`/`risk`/`oms` (правило Фазы 1 для
   Strategy/Feature Engine; проверка реестрами детерминированных хешей — тест Фазы 1 DoD №1). Любой сэмплинг
   валидации использует фиксированные seed с детерминированным преобразованием `dataset_hash`.
3. При повторном replay сравниваются списки `RiskDecision` и `OrderIntent` после канонической сериализации
   (`Decimal` → `format(d, "f")`, `datetime` → ISO UTC, поля с `msg_type` детерминированы — `BUS_ADAPTER` тест
   сериализации уже проверяет точный round-trip без потери Decimal). Сравнивается канонический sha256 каждого
   объекта и полная последовательность `rule_codes` (порядок `rule_codes` фиксирован кодом риск-ядра).

### 5. Доступность баров, спреда и PIT внешних данных

- **Бары:** `BarEvent` валидирует `start_ts < end_ts`, `available_ts >= end_ts + timedelta(milliseconds=feed_delay_ms)`
  и OHLC инварианты. В БД `bars` действует `CHECK (available_ts >= end_ts)` и `UNIQUE(instrument_uid, timeframe,
  start_ts, source)` — сырые бары append-only (`test_temporal_exclusion_and_bars_stale_and_raw_immutable`
  проверяет и запрет UPDATE бара триггером).
- Бар без сделок (`volume_lots == 0`) обязан иметь `is_stale=True` — иначе ошибка и в Pydantic `BarEvent`, и
  `CHECK (volume_lots > 0 OR is_stale = TRUE)` в PostgreSQL (протестировано). Такой бар **не** считается
  «нулевой доходностью с ликвидностью»: функция `bar_available_for_decision` возвращает `False` для `is_stale`
  (тест). Пропуск бара из-за остановки/нулевой ликвидности обрабатывается стратегией по правилу stale/отказа от
  решения (abstain на этой бумаге), а не интерполяцией внутридневной ликвидности.
- Решение по бару `[start_ts, end_ts)` доступно стратегии **не раньше `available_ts`** (`end_ts + feed_delay`).
  Исполнение решения по бару `t` — **не раньше следующего рыночного события со спредом**: модель исполнения
  Фазы 1 допускает покупку не ниже `ask` и продажу не выше `bid` на моменте после `available_ts` решения,
  исполнение по `close[t]` без проверки следующего события запрещено (реализуется в движке Фазы 1, правило
  зафиксировано здесь и в `backtest/replay_order.py`).
- **Фундаментал, макро, новости и RAG:** доступны с `available_ts` (или `ingested_ts` для `documents` в фильтре
  RAG §5), **никогда** с `period_end` / `observation_date` / `date` сделки инсайдера. SQL-запросы состояния
  должны содержать `WHERE available_ts <= :t` (для `macro_observations`, `corporate_actions`, параметров
  инструментов, `index_constituents_history` `effective_from` с учётом даты публикации) и `WHERE ingested_ts <= :t`
  (для `documents` и `evidence_refs` — §5).
  - Подтверждено интеграционным тестом `test_point_in_time_sql_filter_available_ts_and_ingested_ts` на живом
    PostgreSQL: макро-наблюдение с `observation_date = 2026-09-30`, опубликованное `2026-10-28`, не возвращается
    запросом с `t = 2026-10-01` и возвращается при `t = 2026-11-01`; документ с `ingested_ts = 2026-10-28 07:05`
    аналогично невидим на `2026-10-01`.
  - Валютные курсы ЦБ: у `macro_observations` есть **оба** поля `available_ts` (момент публикации ЦБ, когда курс
    стал известен) и `effective_from` (`TIMESTAMPTZ` — момент вступления курса в силу, который ЦБ объявляет
    заранее, §1). Расчёт P&L/валютной переоценки на дату расчётов использует вступивший в силу курс
    (`effective_from <= t`), а фичи/сигналы — информацию, известную на момент решения (`available_ts <= t`).
  - Курсы USD/EUR на бирже MOEX отменены с **13.06.2024** (<https://www.moex.com/n70156>, `verified: 2026-12-24`) —
    с этой даты не запрашивать биржевые котировки спота USD/RUB и EUR/RUB как живые MOEX пары (использовать
    курсы ЦБ и биржевую пару `CNY/RUB` по расписанию валютного рынка). До этой даты и после хранятся режимные
    теги рынка (см. §1 и таблицу режимов/тегов в модели инцидентов и сессий; нормализованный справочник режимных
    периодов добавляется вместе с датасетом режимов Фазы 1).

### 6. Два ряда цен, T+1 и корпоративные действия в модели времени

- Сырые цены (`bars`) не перезаписываются (append-only триггер); факторы корректировки (`price_adjustments`:
  `adjustment_factor`, `ex_date`, `available_ts`) хранятся отдельно. Total-return скорректированные ряды
  строятся на лету (DuckDB/Feature Engine) только для фич и доходностей сигналов и фильтруются
  `available_ts <= t` факторов, известных на момент `t` (факт будущего дивиденда не должен быть виден в
  скорректированных ценах до его объявления — правило построения total-return индекса на исторических факторах:
  фактор ex-даты применяется при скорректировании прошлых цен относительно `t_now`, но дивиденд, объявленный
  **после** исторического момента расчёта `t`, учитывается в доходности только если удержание реально пересекло
  ex-date при торговле; при сквозном пересчёте всей истории на сегодняшнюю дату корректировка в прошлом
  эквивалентна total-return индексу при отсутствии выбора состава по будущей величине дивиденда — правило и
  формула фиксируются в модели доходностей Фазы 1; тест на дивидендный гэп проверяет, что `r_total ≈ r_price + div/y` в
  ex-date и `Signal` фичи не скачут на мнимом крахе `-D/P`).
- Позиции и касса различают дату торгов (`trade_ts`), дату расчётов `settlement_date` (T+1, вычисляемую по
  календарю расчётных дней биржи ISS `/iss/rms/engines/stock/objects/settlementscalendar.json` — колонки
  `tradedate, currencyid, currency_market, stock_market` verified 2026-12-24, и `SETTLEDATE` из спецификации
  ISS — у SBER `SETTLEDATE = 2026-12-25` при дате 24.12.2026 — verified fixture, а также `TradingDay` расписание
  брокера) и свободный/зарезервированный под активные заявки кэш (`cash_reservations` со статусом `ACTIVE`).

## Проверка

- `tests/core/test_time_and_replay.py`, `tests/core/test_messages.py`, `tests/db/test_postgres_schema.py`,
  `tests/data/test_iss.py` — 276+ тестов общего прогона зелёные, включая покрытие `core/time.py` 100% строк и
  веток и `core/messages.py` 100% строк и веток.
- Тест идентичности `RiskDecision`/`OrderIntent` повторного replay на живом Strategy Engine (DoD Фазы 1 №1) —
  следующий шаг Фазы 1 на реализованных здесь правилах UUIDv5, `VirtualClock` и кассетах.
