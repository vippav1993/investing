# ADR-0004 — OMS: state machine, WAL, `SUBMISSION_UNKNOWN`, три ID и специфика T-Invest / MOEX

- Статус: Принято (Фаза 0, 2026-12-24). **Самые важные факты сверены с первоисточниками в этот день.**
- Контекст: §6, §7, §8 ТЗ v2. Приоритет №1 — **ноль несанкционированных заявок и ноль дублей ордеров**;
  приоритет №2 — точность позиций, кассы, маржи и сверка с брокером.

## Источники и даты проверки (никаких выдуманных методов/полей)

Основной источник по T-Invest — официальный репозиторий `RussianInvestments/investAPI`:
- `.proto` из `src/docs/contracts/` на commit **`3eaf23a25f598fe483c913184acdbd9132bc68d2`** (commit даты
  `2025-11-07T10:15:50Z`), вендорены в `third_party/investapi/proto/`. **Прочитаны и сверены 2026-12-24.**
- Markdown-исходники документации `src/docs/*.md` на **том же commit**, скачаны и прочитаны **2026-12-24**
  (сайт `https://developer.tbank.ru` отдаёт SPA-оболочку на `.md` пути и `llms-full.txt`, поэтому первичные
  тексты взяты из официального git-источника тех же документов; актуальные публичные URL страниц портала
  подтверждены через его `https://developer.tbank.ru/sitemap.xml`, полученный 2026-12-24 — например
  `https://developer.tbank.ru/invest/services/orders/head-orders`, `.../orders_state_stream`, `.../faq_orders`,
  `.../api/orders-service-post-order`, `https://developer.tbank.ru/invest/intro/developer/sandbox/`,
  `https://developer.tbank.ru/invest/intro/intro/limits`, `.../token`).
  Относительные ссылки `/investAPI/<name>` в цитатах ниже соответствуют этим страницам портала
  `https://developer.tbank.ru/invest/...` и git-файлам `https://github.com/RussianInvestments/investAPI/blob/3eaf23a25f598fe483c913184acdbd9132bc68d2/src/docs/<file>.md` (`verified: 2026-12-24`).

## 1. Статусная модель OMS (`oms/state_machine.py` — 100% строк и 100% веток)

Статусы (12, enum `OrderStatus` в `core/enums.py`): `CREATED`, `RISK_APPROVED`, `WAL_WRITTEN`, `SENT`, `ACKED`,
`PARTIALLY_FILLED`, `FILLED`, `CANCELED`, `REJECTED`, `EXPIRED`, `SUBMISSION_UNKNOWN`, `REPLACING`.

Матрица переходов (проверена исчерпывающим тестом `12 × 12 = 144` пар + Hypothesis):
- `CREATED → {RISK_APPROVED, REJECTED, CANCELED, EXPIRED}`
- `RISK_APPROVED → {WAL_WRITTEN, REJECTED, CANCELED, EXPIRED}`
- `WAL_WRITTEN → {SENT, CANCELED, EXPIRED}` — на сеть нельзя уйти напрямую из `CREATED` или `RISK_APPROVED`
  без коммита WAL.
- `SENT → {ACKED, PARTIALLY_FILLED, FILLED, CANCELED, REJECTED, EXPIRED, SUBMISSION_UNKNOWN}` — прямые переходы
  к fills/cancel/reject из `SENT` разрешены сознательно: событие стрима `OrderStateStream`/`TradesStream` может
  прийти **раньше** ответа unary `PostOrder` (гонка каналов), и потерять fill нельзя.
- `SUBMISSION_UNKNOWN → {ACKED, PARTIALLY_FILLED, FILLED, CANCELED, REJECTED, EXPIRED}` — **только по
  результатам сверки**. Переход `SUBMISSION_UNKNOWN → SENT` **запрещён** (проверено тестами в т.ч. Hypothesis):
  пересылка слепо на ту же заявку невозможна. Повторная отправка после *подтверждённого* отсутствия заявки в
  брокере и валидного сигнала оформляется новой попыткой с **новым `idempotency_key`** под той же логической
  группой намерения.
- `ACKED → {PARTIALLY_FILLED, FILLED, CANCELED, REJECTED, EXPIRED, REPLACING}`
- `PARTIALLY_FILLED → {PARTIALLY_FILLED, FILLED, CANCELED, REJECTED, EXPIRED, REPLACING}` (`PARTIALLY_FILLED →
  PARTIALLY_FILLED` — следующая частичная сделка; количество лотов контролируется отдельно `apply_fill_lots` и
  DB CHECK `filled_qty_lots <= qty_lots`).
- `REPLACING → {ACKED, PARTIALLY_FILLED, FILLED, CANCELED, REJECTED, EXPIRED, SUBMISSION_UNKNOWN}` (`ReplaceOrder`
  — тоже торговый POST: при таймауте/обрыве переходит в `SUBMISSION_UNKNOWN`, никогда не ретраится слепо).
- Терминальные `FILLED`, `CANCELED`, `REJECTED`, `EXPIRED` не имеют **ни одного** исходящего перехода (даже в
  самих себя). Запоздалое событие статуса/отмены после `FILLED` или `CANCELED` не «воскрешает» заявку:
  оно обрабатывается отдельным правилом учёта запоздалого fill и reconcile-инцидента (см. §6).

Защита от overfill: `apply_fill_lots` бросает `OverfillError` при сумме исполненных > заказанного; дедуп сделок
на уровне домена по `(account_id, trade_id)` и в PostgreSQL `fills` `UNIQUE (account_id, trade_id)`
(проверено тестами), плюс `UNIQUE (fill_id)` в `position_ledger` (один fill не может дать две записи позиции).

## 2. WAL и резерв кэша (RPO = 0 по подтверждённым намерениям)

- Перед вызовом брокера в **одной транзакции PostgreSQL** выполняется `SET LOCAL synchronous_commit = on`
  (`oms/wal.py` константа `WAL_SYNCHRONOUS_COMMIT_SQL`, проверена в `engine.begin()` с реальным коммитом
  в интеграционном тесте — заявка видна с нового соединения до отправки в сеть), пишутся:
  1. строка `order_intents` (`idempotency_key UUID UNIQUE`, `risk_decision_id` FK, `limits_sha256`,
     `wal_committed_at`, `trace_id`);
  2. запись в `outbox_events` (транзакционный outbox для передачи намерения исполнителю без потери между БД и
     памятью);
  3. резерв свободного кэша под заявку в `cash_reservations` (`status='ACTIVE'`, `UNIQUE` активной резервации на
     `order_uuid` через частичный уникальный индекс `uq_active_reservation_per_order` — один ордер не может
     зарезервировать кэш дважды).
- Триггер БД `enforce_order_intent_approved_risk` (`BEFORE INSERT ON order_intents`) проверяет, что существует
  `risk_decisions` с `approved = TRUE`, тем же `signal_id` и той же `limits_sha256`, `autonomy <> 'L1'`, и при
  `position_effect='OPEN'` требует `kill_switch = 'NORMAL'`, а также `NEW.created_at < signals.valid_until`.
  Даже ошибка/обход кода приложения, прямой SQL или инъекция, дошедшая до соединения с правами INSERT, не
  создаст `order_intents` без одобренного детерминированного риск-решения. Проверено 7 сценариями в
  `test_order_intent_db_trigger_blocks_unapproved_l1_wrong_signal_expired`.
- Сбой записи аудита/диска или невозможность закоммитить WAL → **стоп новых заявок** (брокер вообще не вызывается).
- `assert_wal_written_before_network_send(status)` разрешает переход к сетевой отправке только из статуса
  `WAL_WRITTEN` (тестировано для всех 12 статусов). Отмена до отправки (`WAL_WRITTEN → CANCELED`) освобождает
  локальный резерв `cash_reservations` (`RELEASED`) в той же транзакции и не порождает сетевой `CancelOrder`
  (на бирже этой заявки ещё никогда не было).

## 3. Идентификаторы T-Invest: точные поля из `.proto` (verified 2026-12-24)

В `third_party/investapi/proto/orders.proto` и `common.proto`:

- **`PostOrderRequest`** (сообщение `PostOrderRequest`):
  - `quantity` (поле 2, `int64`) — **«Количество лотов»** (подтверждено также `faq_orders.md`: «Требуемое
    количество лотов... лотность не равна единице — учитывайте»; ошибки `30015`/`30016` по `quantity`).
  - `price` (`optional Quotation`, поле 3) — **«Цена за 1 инструмент. Для получения стоимости лота требуется
    умножить на лотность инструмента»**. Наша цена лимитки — за 1 бумагу (не за лот!), округлённая по
    `min_price_increment` с проверкой `max_entry_price`/`min_entry_price` (`execution/policy.py`).
  - `direction` — `OrderDirection`: `ORDER_DIRECTION_BUY = 1`, `ORDER_DIRECTION_SELL = 2`.
  - `order_type` — `OrderType`: `ORDER_TYPE_LIMIT = 1`, `ORDER_TYPE_MARKET = 2`, `ORDER_TYPE_BESTPRICE = 3`.
  - `order_id` (поле 7, строка) — **«Идентификатор запроса выставления поручения для целей идемпотентности
    в формате UID. Максимальная длина 36 символов»** (ошибки `30027`/`30028` UUID формат).
  - `instrument_id` (поле 8) — принимает `figi` или `instrument_uid`; поле `figi` (поле 1) помечено
    `[deprecated = true]` — используем `instrument_uid` через `instrument_id`.
  - `time_in_force` — `TimeInForceType`: `TIME_IN_FORCE_DAY = 1` («до конца торгового дня. Значение по
    умолчанию»), `TIME_IN_FORCE_FILL_AND_KILL = 2` (частичное исполнение и отмена остатка — это **IOC**, в
    комментарии «исполнена или отменена сразу»), `TIME_IN_FORCE_FILL_OR_KILL = 3` (**FOK**, прямо в комментарии
    proto: **«недоступно для срочного рынка и торговли по выходным»**). Наш доменный enum `TimeInForceKind` =
    `{DAY, IOC, FOK}` маппится в `execution/policy.py` словарём `TINVEST_TIME_IN_FORCE_NAME` с тестом полноты
    и точных имён — важно не перепутать `FILL_AND_KILL` (IOC) с `FILL_OR_KILL` (FOK)!
  - `price_type` — `PriceType` в `common.proto`: `PRICE_TYPE_POINT = 1` («Цена в пунктах (только для фьючерсов
    и облигаций)»), `PRICE_TYPE_CURRENCY = 2` («Цена в валюте расчетов по инструменту»); ошибка `30104`
    `price_type is invalid`. На `OrderIntent` Pydantic валидатор пропускает `POINT` только для `FUTURE`/`BOND`.
  - `confirm_margin_trade` (поле 11, `bool`, по умолчанию `false`) — «Согласие на выставление заявки, которая
    может привести к непокрытой позиции, по умолчанию false». `OrderIntent` разрешает `True` только если
    `margin_trading_verified=True`. Ошибка **`30051`** (`INVALID_ARGUMENT`, «Account margin status is disabled»,
    `errors.md`) — для договора недоступна маржа (для срочного рынка её нужно включить в приложении и
    терминале); ошибка **`30240`** — `Confirmation required for specified instrument` (нужен
    `confirm_margin_trade`) — мы **не ставим флаг автоматически** для его обхода, а отклоняем (`REJECTED`) и
    уведомляем риск/человека.

- **Три ID и их связка (`head-orders.md`, `faq_orders.md`, `orders.proto`, verified 2026-12-24):**
  1. **Ключ идемпотентности клиента:** во входе `PostOrder` = `order_id`, в ответах `PostOrderResponse`
     (`order_request_id` поле 20 — «Идентификатор ключа идемпотентности, переданный клиентом»),
     `OrderState` (`order_request_id` поле 20), `OrderStateStreamResponse.OrderState` (`order_request_id`
     поле 2) и других методах = `order_request_id`. Ошибки `30029`/`30030` — `idempotency_key` при `ReplaceOrder`.
  2. **Биржевой ID заявки:** `PostOrderResponse.order_id` (поле 1 — «Биржевой идентификатор заявки») и
     `OrderState.order_id` (поле 1). Используется для `GetOrderState`, `CancelOrder`, `ReplaceOrder` по
     умолчанию (и при `order_id_type = ORDER_ID_TYPE_EXCHANGE`).
  3. **`OrderIdType` (`orders.proto` verified):** `ORDER_ID_TYPE_UNSPECIFIED = 0`, `ORDER_ID_TYPE_EXCHANGE = 1`
     («Биржевой идентификатор»), `ORDER_ID_TYPE_REQUEST = 2` («Ключ идемпотентности, переданный клиентом»).
     Он передаётся в `CancelOrderRequest.order_id_type` (поле 3) и `GetOrderStateRequest.order_id_type`
     (поле 4) — это даёт официальный способ спросить брокера о заявке по **нашему ключу идемпотентности**
     при `SUBMISSION_UNKNOWN`, даже если ответ `PostOrder` потерялся. Используем `ORDER_ID_TYPE_REQUEST`
     с нашим `idempotency_key` как первый прямой запрос в сверке, плюс сверка по истории ID.
  4. **ID поручения (`trade_order_id` / `trade_intent_id`):** в `PostOrderAsyncResponse` поле 3
     `trade_intent_id` («Идентификатор торгового поручения»). В синхронном `PostOrderResponse` и `OrderState`
     поля `trade_order_id` **нет** (проверено чтением сообщений — не выдумываем его наличие там!): связку с
     `trade_order_id` / поручением строим по потоку поручений/сделок и данным reconcile, когда поле доступно,
     сохраняя в `orders.trade_order_id` и `order_id_history.trade_order_id` (nullable до получения).
  5. **`ReplaceOrderRequest` (`orders.proto` verified):** `order_id` (поле 6 — **биржевой ID** заявки) и
     **отдельное поле `idempotency_key`** (поле 7 — «Новый идентификатор запроса выставления поручения для
     целей идемпотентности. Максимальная длина 36 символов. **Перезатирает старый ключ**»). У `ReplaceOrder`
     ключ называется `idempotency_key`, а не `order_id` как в `PostOrderRequest` — не путать при codegen!
     При `ReplaceOrder` `idempotency_key` — **новый UUID**, отличный от прежнего ключа, фиксируется в
     `order_id_history` и истории ключей `OrderIdBook`.
  6. **Окно памяти ключа брокера и формат UID в стриме:**
     - `head-orders.md` и `faq_orders.md` (verified): уникальность `order_id` отслеживается **только за
       последний месяц**, и в `faq_orders.md` прямо: «ключ хранится один месяц, но пока мы не можем дать
       гарантию его сохранности» → **на свой брокерский дедуп месяца нельзя полагаться для защиты истории**;
       наша БД хранит `UNIQUE(idempotency_key)` бессрочно.
     - `orders_state_stream.md` (verified): «Чтобы поддержать клиентский идентификатор в стриме ключ
       идемпотентности должен быть передан в формате UID... если в `PostOrderRequest` передать значение в
       другом формате, оно будет подменено в сообщениях стрима на сгенерированный API UID. Однозначно связать
       выставленное поручение не получится». Поэтому наш `OrderIntent.idempotency_key` имеет тип **`UUID`** —
       всегда валидный UUID-строка 36 символов (ошибка `30221` — `order_request_id` не UUID формат).

## 4. Смена `order_id` в стриме и клиринг FORTS, квоты стримов

- **`orders_state_stream.md` (`verified: 2026-12-24`) прямо фиксирует три критических особенности стрима:**
  1. «Первое сообщение по поручению в стриме соответствует получению заявки брокером. На этом этапе ещё не
     определён биржевой номер заявки, **в `order_id` передаётся внутренний номер**». → В `OrderIdBook` есть
     отдельный список `provisional_stream_ids`, а в таблице `order_id_history` колонка `id_kind` имеет
     значения `'EXCHANGE'` и `'PROVISIONAL_INTERNAL'` (`CHECK`), чтобы внутренний номер брокера не попал в
     запросы как биржевой `order_id` с типом `ORDER_ID_TYPE_EXCHANGE`. Поиск в стриме идёт в первую очередь по
     `order_request_id` (при UID ключе), а затем по истории всех ID через `exchange_order_ids_history`.
  2. «В методе `ReplaceOrder` пока не поддерживается новая маршрутизация» → события `ReplaceOrder` могут не
     приходить/маршрутизироваться штатно в стриме. Правило OMS: после вызова `ReplaceOrder` обязательна сверка
     unary `GetOrderState` (`deadline` + token-bucket) и `GetOrders` + наблюдение стрима; переход в
     `REPLACING` завершается только подтверждением состояния, при таймауте — `SUBMISSION_UNKNOWN` (FSM это
     разрешает и тестирует).
  3. «Некоторые параметры ответа, например, список сделок и маркер, **опциональные и ориентированы на будущее
     развитие метода**». → В `MarkerType` (`orders.proto` verified) существуют `MARKER_UNKNOWN = 0`,
     `MARKER_BROKER = 1` («сделки брокера»), `MARKER_CHAT = 2`, `MARKER_PAPER = 3` («на бумаге»),
     `MARKER_MARGIN = 4` («принудительное закрытие позиций»), `MARKER_SPECMM = 7` и др. Используем `marker`
     как *дополнительный* признак ручного/внешнего/принудительного события (например маркер `MARKER_CHAT`,
     `MARKER_PAPER`, `MARKER_BROKER` или `MARKER_MARGIN` → инцидент `EXTERNAL_TRADE`/`RECONCILE`), **но не как
     единственную защиту от ручных сделок** (`# TODO(VERIFY_API)` значение `marker` для наших API-ордеров).
     Основная защита `DEDICATED_ACCOUNT` — ежедневная/5-минутная сверка позиций (`GetPositions`), сделок и
     операций против нашего `fills`/`position_ledger`/`cash_ledger` независимо от наличия `marker`.

- **FORTS клиринг и смена биржевого `order_id`:** по ТЗ v2 §6.1 после вечернего клиринга на FORTS заявки
  перевыставляются — биржевой `order_id` меняется, `trade_order_id` остаётся тем же. Подтверждённое сегодня
  время клирингов в расписании FORTS из `markets.md` (verified 2026-12-24): дневной клиринг `14:00 — 14:05`
  и вечерний клиринг `18:50 — 19:05` (МСК); в `instruments.proto` `TradingDay` есть поля
  `clearing_start_time` (поле 12) и `clearing_end_time` (поле 13) — расписание клирингов берётся из
  `TradingSchedules`, а не хардкодом.
  - Прямой строки о смене `order_id` именно на FORTS в прочитанных `.md` `investAPI` не нашлось (нашлось
    общее документированное свидетельство смены смысла `order_id` в `orders_state_stream.md`). Поэтому
    FORTS-правило помечаем `# TODO(VERIFY_API)` (проверить живым вызовом `PostOrder` на FORTS через клиринг с
    песочным/тестовым контрактом в Фазе 2 перед ADR на FORTS — FORTS на MVP **OFF**), но **механизм
    `order_id_history` и `OrderIdBook.record_clearing_or_exchange_reissue` уже реализован в Фазе 0 и
    протестирован**: новый `exchange_order_id` дописывается в `exchange_order_ids_history`, старые ID
    сохраняются для поиска (`exchange_lookup_ids()`), а `trade_order_id` сохраняется прежним, если не передан
    новый явно. Для `DAY` заявок на акциях конец торгового дня/сессии штатно ведёт к `EXPIRED` (или отмене
    биржей — учитывается подтверждённый финальный статус с запоздалыми fills).

## 5. Запрет авто-retry торговых POST, таймауты, квоты и `SUBMISSION_UNKNOWN`

### Запрет авто-retry и чтение с backoff+jitter

- **Никаких авто-retry на торговых POST** (`PostOrder`, `PostOrderAsync`, `CancelOrder`, `ReplaceOrder`,
  `PostStopOrder`, `CancelStopOrder` — множество `TRADING_POST_METHODS` в `execution/retry_policy.py`):
  `classify_retry` возвращает `should_retry=False`, `reason_code='TRADING_POST_NO_AUTO_RETRY'` **при любом**
  статусе (`UNAVAILABLE`, `RESOURCE_EXHAUSTED`, `DEADLINE_EXCEEDED`, `INTERNAL`, HTTP `5xx`) — проверено
  параметризованным тестом на все методы × статусы.
- Backoff + jitter **только** на чтение котировок/справочников при `5xx` HTTP / `UNAVAILABLE` /
  `RESOURCE_EXHAUSTED` (строго список из §6 ТЗ): показательный backoff `min(30, 0.5 * 2^(attempt-1))` с
  джиттером и учётом `Retry-After` (`delay = max(jittered_backoff, retry_after_seconds)`), ограничение
  `max_attempts` (по умолчанию 4). Код `DEADLINE_EXCEEDED` в список авто-retry чтения по тексту §6 не входит —
  обрабатывается повторным чтением по верхнеуровневому расписанию, а не скрытым ретраем внутри RPC.
  В метаданных ответов брокера читаются верифицированные заголовки (`grpc.md`, verified 2026-12-24):
  `x-tracking-id` (UUID запроса для техподдержки — пишется в наш аудит/логи по `trace_id`), `x-ratelimit-limit`,
  `x-ratelimit-remaining`, `x-ratelimit-reset` (секунды до обнуления минутного счётчика — используются для
  подстройки token-bucket и ожидания `Retry-After`).

### Рекомендованные `deadline` (ms) — `deadlines.md` (`verified: 2026-12-24`)

Каждый unary RPC вызывается с явным `deadline`. Верифицированные значения (минимальные рекомендованные
брокером): `PostOrder = 1500`, `CancelOrder = 1500`, `PostStopOrder = 1500`, `CancelStopOrder = 1500`,
`GetOrderState = 300`, `GetOrders = 500`, `GetAccounts = 300`, `GetMarginAttributes = 300`, `GetUserTariff = 300`,
`TradingSchedules = 300`, `ShareBy = 300`, `Shares = 500`, `GetInstrumentBy = 300`, `GetOperations = 1500`,
`GetPortfolio = 1500`, `GetPositions = 1000`, `GetCandles = 500`, `GetLastPrices = 500`, `GetOrderBook = 500`,
`GetTradingStatus = 500`. В таблице `deadlines.md` **отсутствуют** `ReplaceOrder` и `GetOperationsByCursor` →
в `config/risk_limits.yaml` `rpc_deadlines` для них стоят консервативные `1500` мс с пометкой `TODO(VERIFY_API)`
(замер реального распределения p99 времени ответа в Фазе 1; снижать `deadline` ниже реального времени
обработки опасно тем, что создаст `SUBMISSION_UNKNOWN` при исправно принятой заявке).

### Квоты `limits.md` (`verified: 2026-12-24`) и запас 20–30%

- Документация: «лимит конкретного сервиса включает в себя суммарное количество допустимых запросов по всем
  методам этого сервиса» и «лимитная политика распространяется на все аккаунты (счета) пользователя».
  Рекомендованный потолок с одного IP — **не более 50 запросов в секунду** суммарно по всем счетам/токенам
  (и отдельно упомянут порог **1000 запросов/мин с IP**, ниже которого исключено бан-ограничение при
  превышении; считаем IP-лимит по более строгому 50/с). Минутные табличные квоты:
  Instruments 200/мин, Users 100/мин, Operations 200/мин (отчёты в сервисе операций 5/мин), MarketData 600/мин,
  StopOrders 50/мин, Sandbox 200/мин, **OrdersService 100/мин суммарно**, и отдельно в таблице методы
  `getOrders` 200/мин, `postOrder` 300/мин, `cancelOrder` 100/мин, `postOrderAsync` 450/мин, `getHistory`
  REST 30/мин. Поскольку точное пересечение «сервисный потолок 100/мин» и отдельные «методные 300/мин» требует
  живой проверки, наша конфигурация в `BrokerApiQuotas` (`risk_limits.yaml`, `verified_at` = дата `2026-12-24`)
  ставит **один комбинированный бакет на весь `OrdersService` = 70 запросов/мин** (70% от минимального 100/мин,
  запас **30%**): он гарантированно укладывается и в сервисный 100/мин, и в методные лимиты `cancelOrder` 100/мин,
  и с огромным запасом в `postOrder` 300/мин. Для отмен при kill-switch используется тот же дисциплинированный
  token-bucket с троттлингом (приоритет закрывающих/отменяющих вызовов над чтением не даётся ценой превышения
  лимитов; сверх квоты заявки на отмену ставятся в очередь отмены с эскалацией, а не шторм запросов `80002`).
- Остальные бакеты в `BrokerApiQuotas` (все с ~30% запасом): IP `35 req/s` (70% от 50), MarketData unary
  `420/мин` (70% от 600), Instruments `140/мин` (70% от 200), Users `70/мин` (70% от 100), Operations
  `140/мин` (70% от 200), формирование отчётов `4/мин` (80% от 5 — единственное значение целое с запасом
  20%: `5 * 0.8 = 4`), StopOrders `35/мин` (70% от 50). Тест и код: `TokenBucket` в `core/ratelimit.py`
  пополняется строго по монотонным часам (тест `clock.jump_wall(+2h)` показывает, что прыжок wall clock не
  создаёт бесплатные токены).
- Стрим-лимиты `limits.md`: грейды 1–5 (MarketData stream connections `16` для грейдов 1–4 и `64` для 5;
  Orders stream per method `10` для грейдов 1–3, `16` для 4–5; Operations stream per method `2`). Новый
  пользователь без истории заявок — **грейд 1** (расчёт грейда раз в сутки по 30 дням исполненных заявок с
  весом процента исполнения; счётчик стримов обновляется раз в 2 минуты; `GetUserTariff` может вернуть
  значения «на 1 больше», чтобы клиент мог переподключить стрим — максимумом лимита пользоваться нельзя по
  прямому предупреждению документации). В нашем конфиге консервативные потолки: `max_marketdata_streams = 11`
  (< 16 грейда 1 с запасом на переподключение), `max_orders_streams_per_method = 7` (< 10), и
  `max_operations_streams_per_method = 1` (< 2 — фактически один поток операций). На одно MarketData
  stream-соединение суммарно на свечи + стаканы + обезличенные сделки ≤ **300** одновременных подписок (на
  Info-подписки на торговые статусы лимит не распространяется) → наш `max_marketdata_subscriptions_per_stream`
  = **210** (70% от 300, запас 30%). При запуске читаем реальный `GetUserTariff` (`UsersService.GetUserTariff`
  — `users.proto` verified) и берём минимум из YAML-потолка и `тариф - 1` (правило кода Фазы 1).
- Ограничение доставки стримов в пики (`limits.md` таблица «Ограничения по доставке данных в стримах»):
  `Trades` — без ограничений интервала, `LastPrice` — без ограничений, `Info` — без ограничений,
  **`Orderbook` — 100 мс**, **`Candles` — 100 мс** (не чаще одного сообщения на подписку в интервал). Значит
  мгновенный «скальперский» стакан с частотой <100 мс по этому API недоступен — отсюда наш дефолт
  `max_quote_age_ms` для `MAIN` = 1000 мс (не доли миллисекунды), а p99 бюджет pre-trade 5 мс относится к
  скорости принятия решения после получения свежей котировки, а не к биржевому интервалу публикации.
- Коды ошибок квот и стримов (`errors.md`, verified): `80001` (`RESOURCE_EXHAUSTED` — лимит открытых стримов),
  `80002` (`RESOURCE_EXHAUSTED` — превышен лимит запросов в минуту), `80003` (лимит отправки СМС — только
  информационно, мы не инициируем СМС), `80004` (`No active subscriptions`), `80005` (`Stream lifetime too
  long` — штатное завершение по времени жизни: переподключение + **обязательный полный reconcile до новых
  входов**), `40003` (`UNAUTHENTICATED` — токен отсутствует/неактивен; торговля немедленно `HALT_NEW`, автоматическое
  «угадывание» токена запрещено, повтор только после переподключения и сверки — перегенерацию токена делает человек).
  Коды валидации/риска брокера (`errors.md`): `30051` (маржа выключена), `30057` (дубль), `30079` (`Instrument is
  not available for trading` — недоступен для торгов → veto бумаги), `30099` (`The price is outside the limits`
  — цена вне лимитов инструмента), `30042` (`Not enough assets for a margin trade`), `30101` (`Pass the test
  to trade this financial instrument` — не пройден тест → для `NON_QUAL` бумага под veto ещё до выставления!),
  `90002` (`FAILED_PRECONDITION: Only for qualified investors` — только для квалов → жёсткое veto при `NON_QUAL`),
  `30103` (`Only best price is allowed` — разрешены только заявки «лучшая цена» → наш MVP их не использует →
  бумага исключается из торгуемого набора через veto/фильтр режима до сигнала), `30109` (`Maximum transaction
  amount has been exceeded` — в тексте рекомендация «разделите ордер», но **наша система не дробит ради
  обхода лимитов**: `REJECTED` + алерт человеку).

### `SUBMISSION_UNKNOWN` и сверка (почему нельзя верить ни одной строке документации в одиночку)

В официальной документации на одном и том же commit (`3eaf23a`) **противоречат друг другу два описания повтора
`PostOrder` с тем же `order_id`** (`verified: 2026-12-24` цитаты):
1. `head-orders.md`: «Все последующие запросы с одним `order_id` будут возвращать ошибку выставления `30057`».
2. `faq_orders.md`: «Если связка уже есть... — метод `PostOrder` вернёт статус уже выставленного торгового
   поручения, то есть отработает согласно логике метода `GetOrderState`» (там же ниже: «Повторное
   использование... приведёт к ошибке, если уже существует успешно размещённая заявка»).
3. `errors.md` к коду `30057`: текст `The order is a duplicate, but the order report was not found`
   («Заявка является дублем, но отчет по заявке не найден») — то есть код `30057` возникает и тогда, когда
   дубль уже принят системой, но отчёт по нему ещё не сформировался в хранилище!

Вывод архитектуры (согласуется с §6 ТЗ и не зависит от расхождения доков):
- Повтор с тем же `order_id` **никогда** не выполняется как способ «узнать статус» (не используем `PostOrder`
  как чтение!). Статус читается только читающими методами и стримами.
- Любой исход отправки с неопределённостью — таймаут `deadline` (`DEADLINE_EXCEEDED`), обрыв TCP/gRPC без
  ответа, `UNAVAILABLE`, сетевая ошибка `INTERNAL` (`70001/70002/70003` в `errors.md` относятся к внутренним
  ошибкам — на торговом POST считаем их потенциально неопределёнными), а также получение **`30057`** —
  переводит заявку через FSM из `SENT` в **`SUBMISSION_UNKNOWN`** (`post_result_requires_submission_unknown`
  реализован и протестирован для всех этих кодов и `30057`) и ставит kill-switch на новые входы до reconcile.
- Процедура разрешения `SUBMISSION_UNKNOWN` (по `GetOperationsByCursor` и стримам, а не одним списком ордеров):
  1. Стрим заявок `OrdersStreamService.OrderStateStream` и стрим сделок `TradesStream` (оба RPC verified в
     `orders.proto`; в песочнице есть `TradesStream` — `url_difference.md`; на них — подписка в пределах
     квот грейда). Фильтр по `order_request_id == idempotency_key` и/или истории ID.
  2. Unary `GetOrderState` с `order_id` = наш `idempotency_key` и `order_id_type = ORDER_ID_TYPE_REQUEST`
     (проверить живым вызовом работу `ORDER_ID_TYPE_REQUEST` на нашем контуре в Фазе 1 `# TODO(VERIFY_API)`),
     а при наличии известного биржевого ID — и по `ORDER_ID_TYPE_EXCHANGE` по каждому ID из
     `exchange_order_ids_history`. Учитываем ограничение `head-orders.md`: `GetOrderState` «может не
     возвращать информацию по поручениям, которым больше одного дня» (для интрадей-логики в пределах дня окно
     достаточно, для давних — история через операции/отчёты).
  3. `GetOrders` — в `GetOrdersRequest` (`orders.proto`) есть `advanced_filters.from`/`to` с комментарием
     **«Параметр применим только к ордерам, созданным сегодня»** (verified proto, хотя `faq_orders.md` говорит
     только про активные заявки) → используем `GetOrders` только для проверки **активных** заявок сегодняшнего
     дня, никогда как полный источник исполненных заявок (`faq_orders.md` подтверждает: «`GetOrders` возвращает
     только список активных торговых поручений»).
  4. Курсор операций `OperationsService.GetOperationsByCursor` (`operations.proto` verified):
     `GetOperationsByCursorRequest` (`account_id` обязателен, `from`/`to` UTC, `cursor`, `limit` — «по
     умолчанию 100, максимальное значение 1000», `operation_types`, `state`, `without_commissions`,
     `without_trades`, `without_overnights`), ответ `GetOperationsByCursorResponse` (`has_next`,
     `next_cursor`, `items`). В `operations_problems.md` (`verified: 2026-12-24`) зафиксированы критические
     правила, прямо влияющие на сверку PnL:
     - «ID операций могут меняться со временем. Не стоит ориентироваться на ID операций как на первичный ключ» →
       в `fills` у нас НЕТ PK по `broker_operation_id` (`broker_operation_id` — информационная колонка).
     - «В ряде случаев `trade_id` в операциях может отличаться от `trade_id` сервиса заявок» → наш ключ дедупа
       `fills` `UNIQUE(account_id, trade_id)` использует `trade_id` **сервиса заявок** (`OrderStage.trade_id` /
       `OrderTrade.trade_id` — сделки), а операции кассы (комиссии с `parent_operation_id` — пункт 4
       `operations_problems.md`, налоги, дивиденды) сопоставляются по кэш-ledger правилам отдельно.
       Пункт 2 `operations_problems.md` предлагает передавать `id` операции в `GetOrderState` как `order_id` —
       это выглядит несоответствием типов (ID операции vs ID заявки): **не реализуем слепо**, помечено
       `# TODO(VERIFY_API)` проверки живым вызовом в Фазе 1.
     - «По инструментам, прошедшим корпоративные действия, история операций может быть не полной» → для
       исторической сверки полного цикла используется **брокерский отчёт `GetBrokerReport`** (доступен в
       проде, **не доступен в песочнице** — `url_difference.md` verified; лимит формирования отчётов 5/мин,
       наш бакет 4/мин).
     - «При `getOperationsByCursor` используйте **`limit > 2`**, чтобы избежать проблем с задублированными
       операциями и невозможностью перемещаться по cursor» → в клиенте Фазы 1 `limit` по умолчанию **500**
       (в диапазоне `3..1000`) и с проверкой продвижения `next_cursor != current_cursor` (стоп цикла и алерт
       при зацикливании курсора).
  5. Повторная подача разрешена **только** если: сверка по всем каналам убедительно подтвердила отсутствие
     заявки/исполнения по нашим ключам, сигнал **всё ещё валиден** (`now < valid_until`, цена/стакан свежие и
     проходят pre-trade заново), kill-switch `NORMAL` и создан **новый `idempotency_key`**. В БД `order_intents`
     `intent_id` — PK каждой попытки, поэтому повторная попытка создаёт новую строку с новым `intent_id` и
     новым `idempotency_key`, сохраняя **`root_intent_id`** (FK на первоначальный корневой `intent_id` группы
     `root_intent_id = intent_id` для первой попытки) и `parent_intent_id` с уникальной парой
     `(root_intent_id, retry_seq)`. Так обеспечено и «новый `idempotency_key` под тем же логическим намерением
     `intent_id`» (группировка по `root_intent_id`), и уникальность первичного ключа `intent_id`, и сквозная
     цепочка аудита.

### Единицы количества в сделках стрима — верифицированная ловушка `.proto`

В `orders.proto` (`verified: 2026-12-24`):
- `PostOrderRequest.quantity` — «Количество лотов».
- `OrderStage.quantity` (в `OrderState.stages` от `GetOrderState`) — «Количество лотов» (`price` — цена за 1
  инструмент, `trade_id` — ID сделки, `execution_time` — время исполнения сделки).
- `OrderTrade.quantity` (в `OrderStateStreamResponse.OrderState.trades` — список `OrderTrade`) — комментарий
  proto гласит **«Количество штук в сделке»** (`quantity` поле 3, `price` `Quotation` цена за 1 инструмент,
  `trade_id` поле 4, `date_time` UTC поле 1)!
Правило: при приёме `OrderTrade` из стрима мы обязаны знать исторический `lot_size` инструмента на дату и
переводить штуки в целые лоты с проверкой делимости на `lot_size` (при неделимости или неподтверждённой
`lot_size` — блок сделки и reconcile-инцидент, а не округление!). Перед запуском Фазы 1 провести живой тест на
бумаге с `lot_size > 1` (например бумага с лотом 10) `# TODO(VERIFY_API)`, чтобы подтвердить фактическую
единицу поля `OrderTrade.quantity` в бою — в схеме `fills.qty_lots` всегда хранятся **лоты**, а цена в
`PostOrder` передаётся за 1 штуку (подтверждено `orders.proto`).

## 6. Чтение ордеров, отмена и «запоздалые fills»

- `DAY` действует до конца торгового дня (`TimeInForceType` комментарий `TIME_IN_FORCE_DAY` — значение по
  умолчанию). Истечение сессии даёт штатное завершение `EXPIRED` (при ненулевом исполнении до экспирации часть
  лотов уже учтена через `PARTIALLY_FILLED`/fills, остаток экспирируется).
- **Отмена засчитывается только по подтверждённому финальному статусу** с учётом запоздалых fills: вызов
  `CancelOrder` отправляет намерение отменить, но **не переводит** внутреннюю заявку мгновенно в `CANCELED`.
  Статус `CANCELED` выставляется только по событию `EXECUTION_REPORT_STATUS_CANCELLED` стрима или
  подтверждённому `GetOrderState` / операции. Событие сделки, пришедшее с `trade_ts` до подтверждённого
  времени отмены (или запоздалое сообщение стрима о fill до момента фактической отмены биржей), обязано быть
  учтено в `fills` (`UNIQUE(account_id, trade_id)` идемпотентно при повторной доставке) и в позиции/кассе;
  если локальный FSM уже переведён в терминальный статус по ошибке приложения — FSM не «откатывается» задним
  числом, а создаётся `reconcile_incidents(kind='MISSING_FILL' или 'ORDER_MISMATCH')` и проводится учёт через
  `position_ledger`/`cash_ledger` с обязательным `incident_id` (DB CHECK `entry_type <> 'INCIDENT_RESOLUTION'
  OR incident_id IS NOT NULL` — молчаливая перезапись позиции невозможна). В нормальной FSM `CANCELED` ставится
  только после приёма финального статуса брокера и сверки fills, поэтому гонка fill/cancel разрешается
  данными брокера, а не догадкой нашего таймера.

## 7. Маржа, планки, цены и выходные/внебиржевые режимы (верифицировано)

- **`GetMarginAttributesResponse` (`users.proto`, verified 2026-12-24):** `liquid_portfolio` (ликвидная
  стоимость портфеля), `starting_margin` (начальная маржа — для новых сделок), `minimal_margin` (минимальная
  маржа — для поддержания позиции), `funds_sufficiency_level` (`Quotation` — «Уровень достаточности средств.
  Соотношение стоимости ликвидного портфеля к начальной марже»), `amount_of_missing_funds` (объём недостающих
  средств), `corrected_margin` (начальная маржа с учётом активных заявок на покупку/продажу — полезно для
  учёта наших pending orders!).
  **Шкала `funds_sufficiency_level` не угадывается:** в комментарии proto это *отношение* (в единицах 1.0 =
  100%), в песочнице `head-sandbox.md` возвращается `funds_sufficiency_level = 2`, а страница помощи по марже
  (`https://www.tbank.ru/invest/help/brokerage/account/margin/about/` — ссылка прямо из `.proto` на поля
  `liquid_portfolio`/`starting_margin`) оперирует процентами и порогами предупреждения/принудительного
  закрытия. Поэтому `broker_force_close_sufficiency_ratio` в YAML = **`null` (fail-closed)** и формула
  запаса до принудительного закрытия строится через `required = force_close_ratio * min_margin_buffer_mult`
  (`1.5`) с warn при `+ margin_warn_extra_buffer_ratio` только после верификации шкалы на живом вызове и
  странице помощи (`# TODO(VERIFY_MARGIN_SCALE)`). Не хардкодим шкалу `0..1` против `0..100`.
  В песочнице упрощённое плечо = **2 в обе стороны** (`head-sandbox.md` verified: с балансом 1000 ₽ можно
  купить или продать на 2000 ₽, не увеличивая начальный баланс) → наш собственный `gross_leverage_max <= 1.0`
  в риск-ядре обязателен и не зависит от «плеча песочницы».
- **Стакан (`OrderBook` в `marketdata.proto`, verified 2026-12-24):** поля `depth`, `is_consistent` (поле 3 —
  «Флаг консистентности стакана. **false** — не все заявки попали в стакан из-за сетевых задержек или
  нарушения порядка доставки»), `bids` (4), `asks` (5), `time` (6, UTC по бирже), `limit_up` (7 — «Верхний
  лимит цены за 1 инструмент»), `limit_down` (8 — «Нижний лимит цены за 1 инструмент»), `order_book_type`
  (10 — `OrderBookType`: `ORDERBOOK_TYPE_UNSPECIFIED=0`, `ORDERBOOK_TYPE_EXCHANGE=1` биржевой, `2` дилера,
  `3` биржевой и дилера).
  - Неконсистентный стакан (`is_consistent = false`) или `order_book_type` не `EXCHANGE` в основной биржевой
    сессии **не допускаются к pre-trade решению** (в `QuoteEvent` поле `orderbook_consistent: bool` и
    `venue` передают это в риск-ядро; правило pre-trade проверки Фазы 1 — риск по памяти отклоняет
    `orderbook_consistent=False` и `venue='DEALER'` при дефолте). `# TODO(VERIFY_API)` проверка в Фазе 1:
    комментарии русского текста в proto для `bids`/`asks` написаны как «Массив предложений»/«Массив спроса» —
    сверить фактические стороны массивов живым `GetOrderBook` на тестовом стакане, не полагаясь на перевод
    комментария.
  - Про `limit_up`/`limit_down`: в `orders_details.md` написано «`limitDown` может быть больше `limitUp`.
    Это нормально, потому что `limitUp` ограничивает покупку, а `limitDown` — продажу», тогда как `OrderBook`
    proto называет их «Верхний» и «Нижний» лимит цены. Расхождение текстов зафиксировано; в нашем
    `execution/policy.py` принята консервативная двусторонняя проверка `limit_down <= price <= limit_up` и при
    `limit_down > limit_up` **fail-closed** (`PRICE_BAND_INVERTED` veto + алерт, протестировано), без
    самодельного перестановочного «исправления» планок. Ошибка `30099` цены вне лимитов дополнительно обрабатывается
    как reject риска без повторной отправки по той же цене. Проверка смысла полей в живом вызове Фазы 1 —
    `TODO(VERIFY_API)`.
- **Дивиденды и НКД при выставлении заявок:** в `PostOrderResponse` поле `aci_value` (поле 10 — НКД).
  `head-orders.md` (verified) уточняет: «в параметре `aci_value` возвращается размер НКД в валюте расчётов
  **за 1 лот**... при покупке облигаций к стоимости сделки будет добавлено произведение НКД на количество лотов
  (`aci_value` * `quantity`), при продаже — уменьшена» (при Фазе 2 проверка живым вызовом `# TODO(VERIFY_API)`).
  ОФЗ стоят Фазой 2+ по отдельному ADR: цена в % от номинала + НКД, пересчёт стоимости лота и PnL против
  ошибки «98.5% как 98.5 ₽» (тесты на явный множитель номинала/100), купоны и амортизация в `cash_ledger`
  (`CashEntryType` уже содержит `COUPON`, `COUPON_AMORTIZATION`, `BOND_REDEMPTION`), стресс ставки через
  дюрацию и выпуклость (`StressLimits.ofz_rate_shock_bp = 300` в YAML уже валидируется, калькулятор Фаза 2).
- **Доступность рыночных заявок и типов по режимам:** `OrderType` содержит `LIMIT`, `MARKET`, `BESTPRICE`
  («Лучшая цена» — защитный механизм ~0.3%: по `orders_details.md` брокер дополнительно блокирует ~0.3% суммы,
  лимитка отступает на 0.3% от Last и не стоит в стакане). Наш MVP по умолчанию использует **только `LIMIT`**
  (дефолт одиночных лимиток §4), `MARKET` требует явного `allow_market_orders=True` в политике и запрещён в
  выходном дилерском режиме, `BESTPRICE` отключён `ExecutionPolicyError("BESTPRICE_DISABLED")` — всё покрыто
  тестами `execution/policy.py`.
- **Песочница — точные правила (`head-sandbox.md`, `url_difference.md`, `sandbox.proto`, verified 2026-12-24):**
  - URL песочницы `sandbox-invest-public-api.tbank.ru:443` / `sandbox-invest-public-api.tinkoff.ru:443` или
    сервис `SandboxService` (`OpenSandboxAccount`, `GetSandboxAccounts`, `CloseSandboxAccount`, `SandboxPayIn`,
    `PostSandboxOrder`, `PostSandboxOrderAsync`, `ReplaceSandboxOrder`, `GetSandboxOrders`,
    `CancelSandboxOrder`, `GetSandboxOrderState`, `GetSandboxOrderPrice`, `GetSandboxPositions`,
    `GetSandboxOperations`, `GetSandboxOperationsByCursor`, `GetSandboxPortfolio`, `SandboxPayIn`,
    `GetSandboxMaxLots` — перечень RPC сверен по `sandbox.proto`). Рекомендуемый брокером способ №1 — отдельный
    URL песочницы с теми же методами.
  - **Sandbox token** работает только с песочницей; при использовании в обычных боевых методах/стримах вернёт
    ошибку (`token.md` verified) — наш `check_startup_barriers` проверяет пару URL↔тип токена на старте.
  - Счета песочницы виртуальные, **хранятся 3 месяца с даты последнего использования и могут быть удалены в
    любой момент** («Если созданный ранее счёт не найден, создайте новый») → на ошибку «счёт не найден»
    адаптер пересоздаёт счёт и **полностью сбрасывает маппинг ID** внутренних `order_uuid` ↔ брокерских ID
    песочницы (не переносит маппинг со старого `account_id`). Пополнение `SandboxPayIn` — только в рублях
    (для другой валюты — покупка валюты через `PostOrder`).
  - Нет стоп-заявок в песочнице (`url_difference.md` — сервис стоп-ордеров «Прод: Да, Песочница: Нет») и нет
    `GetBrokerReport` в песочнице; в `GetSandboxOperations`/`GetSandboxOperationsByCursor` фильтр
    `OperationType` поддерживает только `OPERATION_TYPE_BUY` и `OPERATION_TYPE_SELL`. На MVP выходами управляет
    наш EMS, а не брокерские стопы (`stop_order_id` не смешиваются с обычными заявками — §6 ТЗ).
  - Маржа/ГО: в `head-sandbox.md` «нет стоп-заявок и маржинальных показателей... не рассчитываются ставки риска,
    ГО и ликвидность портфеля», а в `GetMarginAttributes` песочницы `liquid_portfolio = стоимость портфеля`,
    `starting_margin = corrected_margin = minimal_margin = amount_of_missing_funds = 0`, а
    **`funds_sufficiency_level = 2` (не 0!)**. Маржин-коллы/квал (`90002`), нехватку кэша/маржи (`30042`,
    `30051`) проверяем в Фазе 1 моками ошибок (`fault-injection`), а не надеждой на песочницу.
  - Исполнение песочницы: market ордеры исполняются по **last price** без ограничения объёмом стакана
    (заявки на 1 и 10 000 лотов исполняются по одной цене — заявки не влияют на рынок); лимитный ордер при
    наличии встречного предложения хотя бы на **1 лот** **полностью** исполняется по цене лучшего встречного
    предложения; если не исполнился мгновенно — ждёт вне видимого стакана (сам стакан не формирует) и
    исполняется по своей лимитной цене, когда цена последней сделки с биржи достигнет её (покупка при last ≤
    лимита, продажа при last ≥ лимита); блокировка активов при продаже и денег при покупке; операции появляются
    только при исполнении; все неисполненные заявки **отменяются после окончания торговой сессии** (заблокированное
    возвращается); комиссия фиксированно **0,05%** от объёма сделки; нет купонов/дивидендов, налогов, вариационной
    маржи, экспирационной поставки (фьючерсы списываются/начисляются по полной стоимости). **Вывод: PnL/Sharpe
    песочницы не оценивают стратегию** — только тест транспорта, proto, ошибок, квот, state machine и reconcile.
- **Торговые статусы инструмента:** `SecurityTradingStatus` (`common.proto` — `PriceType` и этот enum
  находятся в `common.proto`; проверено скриптом поиска по всем `.proto` — `enum PriceType` в `common.proto`,
  `SecurityTradingStatus` в `common.proto`) содержит 17 значений от `0` до `16`, в т.ч. `1` NOT_AVAILABLE_FOR_TRADING,
  `2` OPENING_PERIOD, `3` CLOSING_PERIOD, `4` BREAK_IN_TRADING, **`5` `SECURITY_TRADING_STATUS_NORMAL_TRADING`**,
  `6` CLOSING_AUCTION, `7` DARK_POOL_AUCTION, `8` DISCRETE_AUCTION, `9` OPENING_AUCTION_PERIOD,
  `10` TRADING_AT_CLOSING_AUCTION_PRICE, `14` **`DEALER_NORMAL_TRADING`** (торговля внутренней ликвидности
  брокера — не биржа!), `15`/`16` пауза/недоступность дилерского режима. Окно разрешения новых входов в MVP:
  `MAIN` по календарю и внутри непрерывного торгового интервала `TradingDay.intervals` (вне аукционов
  `opening_auction_*`, `closing_auction_*` и клирингов `clearing_*` из `TradingDay` — все эти поля verified в
  `instruments.proto`) И при статусе `SECURITY_TRADING_STATUS_NORMAL_TRADING` (не дилерский `14`).
  Дискретные аукционы/остановки/планки в kill-switch → не спамить ордерами, выставить
  `EXIT_BLOCKED_BY_MARKET` и эскалировать человеку позицию, причину и стакан (политика и параметры режимов в
  ADR-0005, сервисный обработчик состояний EMS — Фаза 1).

## Проверка

- Кодовая база: `src/moex_agent/oms/state_machine.py`, `ids.py`, `wal.py`, `recovery.py`,
  `execution/policy.py`, `execution/retry_policy.py`, `execution/paper.py`, `core/barriers.py`.
- Тесты: `tests/oms/`, `tests/execution/`, `tests/core/test_config_and_barriers.py` и интеграционные
  `tests/db/test_postgres_schema.py` на PostgreSQL 16.16 — все зелёные; `state_machine.py` 100% строк/веток.
- Моки клиентов в Фазе 1 помечаются в тестах явной строкой «мок не подтверждён живым API» (§11), а каждый
  `TODO(VERIFY_API)` выше закрывается живым вызовом (с read-only токеном или в песочнице по назначению) с
  фиксацией результата и даты в ADR-0004 и `KNOWN_LIMITATIONS.md`.
